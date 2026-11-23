import { describe, expect, it } from "vitest";

import type { Milestone } from "../api/milestones";
import type { Sprint } from "../api/sprints";
import { ProgressReadLedger, cacheMayBeIncomplete, computeProgress, doneCell, dueLine, orderMilestones, percentDone, progressLine, serverReadKey } from "./milestoneProgress";

const ms = (key: string, o: Partial<Milestone> = {}): Milestone => ({
  public_id: `id-${key}`, key, title: `T ${key}`, description: null, due_date: null, state: "open",
  version: 1, created_at: "", updated_at: "", ...o,
});
const sp = (key: string, milestone: string | null, o: Partial<Sprint> = {}): Sprint => ({
  public_id: `sid-${key}`, key, name: `N ${key}`, goal: null, start_date: null, end_date: null, state: "active",
  kind: "iteration", milestone, carry_over_to: null, closed_at: null, version: 1, created_at: "", updated_at: "", ...o,
});
const t = (status: string, sprint?: string | null) => ({ status, sprint }) as never;

describe("percentDone", () => {
  it("rounds to one decimal", () => {
    expect(percentDone(1, 3, 0)).toBe(33.3);
    expect(percentDone(2, 3, 0)).toBe(66.7);
    expect(percentDone(3, 3, 0)).toBe(100);
    expect(percentDone(0, 4, 0)).toBe(0);
  });
  it("excludes from the denominator and is null at 0", () => {
    expect(percentDone(1, 4, 2)).toBe(50);
    expect(percentDone(0, 0, 0)).toBeNull();
    expect(percentDone(0, 3, 3)).toBeNull();
  });
});

describe("percentDone ties and brute force", () => {
  it.each([
    [1, 16, 6.2], [5, 16, 31.2], [1, 80, 1.2], [3, 16, 18.8], [1, 3, 33.3], [2, 3, 66.7],
  ])("%i/%i -> %f (Python round half-to-even)", (d, n, want) => {
    expect(percentDone(d, n, 0)).toBe(want);
  });
  it("matches an integer half-to-even reference for every 0<=done<=denom<120", () => {
    const ref = (done: number, denom: number): number => {
      const num = 1000 * done;
      let q = Math.trunc(num / denom);
      const r = num - q * denom;
      if (2 * r > denom || (2 * r === denom && q % 2 === 1)) q++;
      return q / 10;
    };
    for (let denom = 1; denom < 120; denom++) {
      for (let done = 0; done <= denom; done++) {
        expect(percentDone(done, denom, 0), `${done}/${denom}`).toBe(ref(done, denom));
      }
    }
  });
});

describe("computeProgress", () => {
  const milestones = [ms("M1"), ms("M2"), ms("M3")];
  const sprints = [sp("S1", "M1"), sp("S2", "M1", { state: "closed" }), sp("S3", "M2"), sp("S-empty", "M1"), sp("backlog", null, { kind: "backlog" })];
  const tasks = [
    t("done", "S1"), t("todo", "S1"), t("in_progress", "S1"), t("blocked", "S2"), t("deferred", "S2"),
    t("cancelled", "S2"), t("superseded", "S1"), t("weird", "S1"), t("done", "S3"),
    t("todo", null), t("todo", undefined), t("todo", "backlog"), t("done", "nope"),
  ];
  const out = computeProgress(milestones, sprints, tasks);

  it("counts a milestone's tasks across sprint states", () => {
    const m = out.get("M1")!;
    expect(m.total).toBe(8);
    expect(m.done).toBe(1);
    expect(m.excluded).toBe(2);
    expect(m.open).toBe(5);
    expect(m.by_status).toEqual({ todo: 1, in_progress: 1, blocked: 1, deferred: 1, other: 1 });
    expect(Object.values(m.by_status).reduce((a, b) => a + b, 0)).toBe(m.open);
    expect(m.percent_done).toBe(16.7);
  });
  it("ignores tasks with no sprint, in the backlog, unknown sprint; another milestone's stay separate", () => {
    const m2 = out.get("M2")!;
    expect(m2.total).toBe(1);
    expect(m2.percent_done).toBe(100);
    const m3 = out.get("M3")!;
    expect(m3.total).toBe(0);
    expect(m3.percent_done).toBeNull();
    expect(m3.by_sprint).toEqual([]);
  });
  it("lists every sprint incl. empty ones, in list order, never the backlog", () => {
    const m = out.get("M1")!;
    expect(m.by_sprint.map((r) => r.sprint)).toEqual(["S1", "S2", "S-empty"]);
    const empty = m.by_sprint[2];
    expect(empty.total).toBe(0);
    expect(empty.percent_done).toBeNull();
    expect(m.by_sprint[0]).toMatchObject({ total: 5, done: 1, excluded: 1, open: 3, percent_done: 25 });
    expect(m.by_sprint[1]).toMatchObject({ total: 3, excluded: 1, open: 2, state: "closed", sprint_id: "sid-S2", name: "N S2" });
  });
  it("carries milestone metadata", () => {
    expect(out.get("M1")).toMatchObject({ milestone: "M1", milestone_id: "id-M1", title: "T M1", state: "open", due_date: null });
  });
  it("sprint targeting an unlisted milestone is dropped without throwing", () => {
    const r = computeProgress([ms("A")], [sp("X", "GHOST")], [t("todo", "X")]);
    expect(r.get("A")!.total).toBe(0);
  });
});

describe("cacheMayBeIncomplete", () => {
  it("true at or above the limit", () => {
    expect(cacheMayBeIncomplete([{ sprint: "a" }, { sprint: "a" }], 2)).toBe(true);
    expect(cacheMayBeIncomplete([{ sprint: "a" }], 2)).toBe(false);
  });
  it("true when every sprint is undefined (old server)", () => {
    expect(cacheMayBeIncomplete([{}, {}], 100)).toBe(true);
    expect(cacheMayBeIncomplete([{}, { sprint: null }], 100)).toBe(false);
  });
  it("false for an empty list", () => {
    expect(cacheMayBeIncomplete([], 100)).toBe(false);
  });
});

describe("progressLine", () => {
  it("covers no tasks, all excluded, normal", () => {
    expect(progressLine({ done: 0, total: 0, excluded: 0, percent_done: null })).toBe("No tasks");
    expect(progressLine({ done: 0, total: 3, excluded: 3, percent_done: null })).toBe("All 3 cancelled/superseded");
    expect(progressLine({ done: 30, total: 42, excluded: 2, percent_done: 75 })).toBe("75% · 30/40 done");
  });
});

describe("doneCell", () => {
  it("shows done/denominator (percent), or a dash when nothing is countable", () => {
    expect(doneCell({ done: 2, total: 4, excluded: 0, percent_done: 50 })).toBe("2/4 (50%)");
    expect(doneCell({ done: 0, total: 0, excluded: 0, percent_done: null })).toBe("—");
    expect(doneCell({ done: 0, total: 2, excluded: 2, percent_done: null })).toBe("—");
  });
});

describe("serverReadKey", () => {
  const ordered = [{ key: "c", state: "closed" }, { key: "a", state: "open" }, { key: "b", state: "open" }];
  it("null when the loaded list is complete", () => {
    expect(serverReadKey(false, "b", ordered)).toBeNull();
  });
  it("the chosen key when it exists", () => {
    expect(serverReadKey(true, "c", ordered)).toBe("c");
  });
  it("else the first open one (unknown or no choice)", () => {
    expect(serverReadKey(true, null, ordered)).toBe("a");
    expect(serverReadKey(true, "ghost", ordered)).toBe("a");
  });
  it("null when none is open and none chosen", () => {
    expect(serverReadKey(true, null, [{ key: "c", state: "closed" }])).toBeNull();
    expect(serverReadKey(true, null, [])).toBeNull();
  });
});

describe("ProgressReadLedger (at most once per milestone per page load)", () => {
  it("allows the first ask only; another slug or key is a new ask; force re-asks", () => {
    const l = new ProgressReadLedger();
    expect(l.begin("p", "a")).toBe(true);
    expect(l.begin("p", "a")).toBe(false);
    expect(l.begin("p", "a")).toBe(false);
    expect(l.begin("q", "a")).toBe(true);
    expect(l.begin("p", "b")).toBe(true);
    expect(l.begin("p", "a", true)).toBe(true);
    expect(l.begin("p", "a")).toBe(false);
  });
  it("does not confuse slug/key boundaries", () => {
    const l = new ProgressReadLedger();
    expect(l.begin("a", "bc")).toBe(true);
    expect(l.begin("ab", "c")).toBe(true);
  });
});

describe("dueLine", () => {
  it("open past due is Overdue", () => {
    expect(dueLine("2026-03-31", "open", "2026-11-23")).toBe("Overdue 237d · due 31 Mar 2026");
    expect(dueLine("2026-11-15", "open", "2026-11-23")).toBe("Overdue 8d · due 15 Nov 2026");
  });
  it("closed past due reads Was due; future reads Due", () => {
    expect(dueLine("2026-03-31", "closed", "2026-11-23")).toBe("Was due 31 Mar 2026");
    expect(dueLine("2026-11-15", "closed", "2026-11-23")).toBe("Was due 15 Nov 2026");
    expect(dueLine("2027-03-31", "open", "2026-11-23")).toBe("Due 31 Mar 2027");
    expect(dueLine("2026-11-23", "open", "2026-11-23")).toBe("Due 23 Nov 2026");
  });
  it("none or garbage is null", () => {
    expect(dueLine(null, "open", "2026-11-23")).toBeNull();
    expect(dueLine("", "open", "2026-11-23")).toBeNull();
    expect(dueLine("not-a-date", "open", "2026-11-23")).toBeNull();
  });
});

describe("orderMilestones", () => {
  it("open first by due (undated last), closed after, key tiebreak; does not mutate", () => {
    const input = [
      ms("c", { state: "closed", due_date: "2026-01-01" }),
      ms("b", { due_date: null }),
      ms("a2", { due_date: "2026-05-01" }),
      ms("a1", { due_date: "2026-05-01" }),
      ms("z", { due_date: "2026-02-01" }),
    ];
    const copy = [...input];
    expect(orderMilestones(input).map((m) => m.key)).toEqual(["z", "a1", "a2", "b", "c"]);
    expect(input).toEqual(copy);
  });
});
