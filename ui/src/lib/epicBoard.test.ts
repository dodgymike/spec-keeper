/**
 * Unit tests for the project detail page's epic TL;DR extraction and
 * per-epic status-board bucketing (task 2559f358). Pure logic only — runs
 * under vitest's default node env without jsdom.
 */
import { describe, expect, it } from "vitest";

import type { Epic, Task } from "../api/types";
import {
  NO_EPIC_PARAM,
  bucketTasksByStatus,
  finishedEpicKeys,
  describeEpicSearchResult,
  extractTldr,
  filterEpicsByQuery,
  filterTasksForEpic,
  isEpicFinished,
  normalizeEpicQuery,
  selectVisibleEpics,
} from "./epicBoard";

function task(over: Partial<Task> = {}): Task {
  return {
    public_id: "00000000-0000-0000-0000-000000000000",
    display_id: "t",
    key: null,
    epic_key: "UI",
    title: "A task",
    description: null,
    status: "todo",
    priority: "P2",
    component: null,
    proof_cmd: null,
    status_note: null,
    section: "backlog",
    owner: null,
    lease_expires_at: null,
    position: 0,
    version: 1,
    tags: [],
    commits: [],
    notes: [],
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-01T00:00:00Z",
    completed_at: null,
    ...over,
  };
}

describe("extractTldr", () => {
  it("returns empty for null, undefined and blank descriptions", () => {
    expect(extractTldr(null)).toBe("");
    expect(extractTldr(undefined)).toBe("");
    expect(extractTldr("  \n\n \t")).toBe("");
  });

  it("takes the first sentence of the first paragraph", () => {
    expect(extractTldr("Build the lease. It is advisory.\n\nSecond para.")).toBe("Build the lease.");
  });

  it("joins a multi-line first paragraph and stops at the paragraph break", () => {
    expect(extractTldr("Line one\ncontinues here\n\nOther paragraph.")).toBe("Line one continues here");
  });

  it("does not cut on dots inside file paths or versions", () => {
    expect(extractTldr("Touch app/storage/locks.py for v1.2 support")).toBe(
      "Touch app/storage/locks.py for v1.2 support",
    );
  });

  it("strips heading, bullet and emphasis markers", () => {
    expect(extractTldr("## **Auth** epic\n\nbody")).toBe("Auth epic");
    expect(extractTldr("- first `item`\n- second")).toBe("first item second");
  });

  it("keeps underscores in snake_case identifiers", () => {
    expect(extractTldr("Fix claim_next_task.")).toBe("Fix claim_next_task.");
    expect(extractTldr("Wire `claim_next_task` into SRC_DATABASE_URL handling. More.")).toBe(
      "Wire claim_next_task into SRC_DATABASE_URL handling.",
    );
  });

  it("does not cut on common abbreviations, and cuts after a closing quote", () => {
    expect(extractTldr("Use e.g. the lease. More")).toBe("Use e.g. the lease.");
    expect(extractTldr('Fix "x." then y')).toBe('Fix "x."');
  });

  it("skips leading blank paragraphs", () => {
    expect(extractTldr("\n\n   \n\nReal start. Rest.")).toBe("Real start.");
  });

  it("never splits a surrogate pair when truncating", () => {
    const out = extractTldr(`${"a".repeat(198)}😀😀😀`, 200);
    expect(Array.from(out)).toHaveLength(200);
    expect(out).toBe(`${"a".repeat(198)}😀…`);
  });

  it("normalises CRLF line endings", () => {
    expect(extractTldr("One.\r\n\r\nTwo.")).toBe("One.");
  });

  it("truncates an over-long first sentence with an ellipsis", () => {
    const out = extractTldr("x".repeat(500), 50);
    expect(out.length).toBe(50);
    expect(out.endsWith("…")).toBe(true);
  });

  it("returns markup verbatim as text (rendered as a text node, never HTML)", () => {
    expect(extractTldr("<img src=x onerror=alert(1)> hi")).toBe("<img src=x onerror=alert(1)> hi");
  });
});

describe("bucketTasksByStatus", () => {
  const tasks = [
    task({ public_id: "a", status: "todo", position: 2 }),
    task({ public_id: "b", status: "todo", position: 1 }),
    task({ public_id: "c", status: "in_progress" }),
    task({ public_id: "d", status: "blocked" }),
    task({ public_id: "e", status: "deferred" }),
    task({ public_id: "f", status: "done" }),
    task({ public_id: "g", status: "superseded" }),
    task({ public_id: "h", status: "cancelled" }),
    task({ public_id: "i", status: "archived" as Task["status"] }),
  ];

  it("orders columns Created → In progress → Blocked → Deferred → Done and hides Closed by default", () => {
    const board = bucketTasksByStatus(tasks, false);
    expect(board.columns.map((c) => c.label)).toEqual(["Created", "In progress", "Blocked", "Deferred", "Done"]);
    expect(board.columns.map((c) => c.tasks.length)).toEqual([2, 1, 1, 1, 1]);
  });

  it("counts closed tasks (superseded, cancelled and unknown statuses) even when hidden", () => {
    expect(bucketTasksByStatus(tasks, false).closedCount).toBe(3);
  });

  it("adds a Closed column right of Done when showClosed, holding unknown statuses rather than dropping them", () => {
    const board = bucketTasksByStatus(tasks, true);
    const last = board.columns[board.columns.length - 1];
    expect(board.columns.map((c) => c.id)).toEqual(["todo", "in_progress", "blocked", "deferred", "done", "closed"]);
    expect(last.tasks.map((t) => t.public_id).sort()).toEqual(["g", "h", "i"]);
    const total = board.columns.reduce((n, c) => n + c.tasks.length, 0);
    expect(total).toBe(tasks.length);
  });

  it("keeps backlog order (position) within a column", () => {
    const created = bucketTasksByStatus(tasks, false).columns[0];
    expect(created.tasks.map((t) => t.public_id)).toEqual(["b", "a"]);
  });

  it("returns empty columns for no tasks", () => {
    const board = bucketTasksByStatus([], true);
    expect(board.closedCount).toBe(0);
    expect(board.columns.every((c) => c.tasks.length === 0)).toBe(true);
  });

  it("does not mutate its input", () => {
    const input = [task({ public_id: "z", position: 5 }), task({ public_id: "y", position: 1 })];
    bucketTasksByStatus(input, false);
    expect(input.map((t) => t.public_id)).toEqual(["z", "y"]);
  });
});

describe("filterTasksForEpic", () => {
  const tasks = [task({ public_id: "1", epic_key: "UI" }), task({ public_id: "2", epic_key: null }), task({ public_id: "3", epic_key: "LOCK" })];

  it("filters to one epic key", () => {
    expect(filterTasksForEpic(tasks, "LOCK").map((t) => t.public_id)).toEqual(["3"]);
  });

  it("filters to tasks with no epic for the No-epic sentinel", () => {
    expect(filterTasksForEpic(tasks, NO_EPIC_PARAM).map((t) => t.public_id)).toEqual(["2"]);
  });

  it("returns nothing for an unknown key", () => {
    expect(filterTasksForEpic(tasks, "NOPE")).toEqual([]);
  });
});

describe("filterEpicsByQuery", () => {
  const epics = [
    { key: "LOCK", title: "Resource leases", description: "Advisory TTL locks. Not a mutex." },
    { key: "UI", title: "Dashboard", description: null },
    { key: "SLS", title: "Serverless (Lambda)", description: "Price is $0.20 per 1M [requests]." },
  ];
  const keys = (q: string | null | undefined) => filterEpicsByQuery(epics, q).map((e) => e.key);

  it("returns every epic, in order, for an empty, blank, null or undefined query", () => {
    expect(keys("")).toEqual(["LOCK", "UI", "SLS"]);
    expect(keys("   \t ")).toEqual(["LOCK", "UI", "SLS"]);
    expect(keys(null)).toEqual(["LOCK", "UI", "SLS"]);
    expect(keys(undefined)).toEqual(["LOCK", "UI", "SLS"]);
  });

  it("returns a new array, never the input", () => {
    expect(filterEpicsByQuery(epics, "")).not.toBe(epics);
  });

  it("matches the key, the title and the description", () => {
    expect(keys("ui")).toEqual(["UI"]);
    expect(keys("dashboard")).toEqual(["UI"]);
    expect(keys("mutex")).toEqual(["LOCK"]);
  });

  it("is case-insensitive in both directions", () => {
    expect(keys("LeAsEs")).toEqual(["LOCK"]);
    expect(keys("lock")).toEqual(["LOCK"]);
    expect(keys("MUTEX")).toEqual(["LOCK"]);
  });

  it("trims surrounding whitespace but keeps inner spaces", () => {
    expect(keys("  resource leases  ")).toEqual(["LOCK"]);
    expect(keys("resourceleases")).toEqual([]);
  });

  it("treats regex metacharacters literally", () => {
    expect(keys("(lambda)")).toEqual(["SLS"]);
    expect(keys("$0.20")).toEqual(["SLS"]);
    expect(keys("[requests]")).toEqual(["SLS"]);
    expect(keys(".*")).toEqual([]);
    expect(keys("l.ck")).toEqual([]);
    expect(keys("^LOCK$")).toEqual([]);
  });

  it("still matches the key and title of an epic with a null description", () => {
    // UI has description: null; a throw or an early exclusion would drop it.
    expect(keys("dash")).toEqual(["UI"]);
    expect(keys("zzz")).toEqual([]);
  });
});

describe("normalizeEpicQuery", () => {
  it("trims and lower-cases", () => {
    expect(normalizeEpicQuery("  Lock ")).toBe("lock");
    expect(normalizeEpicQuery(null)).toBe("");
  });
});

describe("describeEpicSearchResult", () => {
  it("summarises counts without echoing the query", () => {
    expect(describeEpicSearchResult(5, 5, "")).toBe("Showing all 5 epics");
    expect(describeEpicSearchResult(1, 1, "  ")).toBe("Showing 1 epic");
    expect(describeEpicSearchResult(0, 5, "secret<b>")).toBe("No epics match");
    expect(describeEpicSearchResult(1, 5, "secret<b>")).toBe("1 of 5 epics matches");
    expect(describeEpicSearchResult(3, 5, "secret<b>")).toBe("3 of 5 epics match");
    expect(describeEpicSearchResult(3, 5, "secret<b>")).not.toContain("secret");
  });
});

describe("isEpicFinished", () => {
  const s = (...statuses: string[]) => statuses.map((status) => ({ status }) as Pick<Task, "status">);

  it("is true when every task is done", () => {
    expect(isEpicFinished(s("done", "done"))).toBe(true);
  });

  it("is true for a mix of done, superseded and cancelled", () => {
    expect(isEpicFinished(s("done", "superseded", "cancelled"))).toBe(true);
  });

  it("is false when any one task is still open", () => {
    for (const open of ["todo", "in_progress", "blocked"]) {
      expect(isEpicFinished(s("done", open, "cancelled"))).toBe(false);
    }
  });

  it("is false for an epic with zero tasks", () => {
    expect(isEpicFinished([])).toBe(false);
  });

  it("counts an unknown status as open, so the epic is never hidden by mistake", () => {
    expect(isEpicFinished(s("done", "archived-by-a-newer-server"))).toBe(false);
  });

  it("counts deferred as open", () => {
    expect(isEpicFinished(s("done", "deferred"))).toBe(false);
  });
});

const ep = (key: string, title = key, description: string | null = null, section: Epic["section"] = "backlog") => ({
  key,
  title,
  description,
  section,
});

describe("finishedEpicKeys", () => {
  it("returns only epics with tasks, all closed; ignores no-epic and unknown-epic tasks", () => {
    const epics = [ep("A"), ep("B"), ep("C")];
    const tasks = [
      task({ epic_key: "A", status: "done" }),
      task({ epic_key: "A", status: "cancelled" }),
      task({ epic_key: "B", status: "done" }),
      task({ epic_key: "B", status: "deferred" }),
      task({ epic_key: null, status: "done" }),
      task({ epic_key: "GONE", status: "done" }),
    ];
    expect([...finishedEpicKeys(epics, tasks)]).toEqual(["A"]);
  });
});

describe("selectVisibleEpics", () => {
  const epics = [
    ep("OPEN", "Open lease work"),
    ep("DONE1", "Finished lease work", null, "completed"),
    ep("DONE2", "Old dashboard", null, "in_progress"),
  ];
  const done = new Set(["DONE1", "DONE2"]);

  it("hides finished epics by default and counts them", () => {
    const v = selectVisibleEpics(epics, done, false, "");
    expect(v.visible.map((e) => e.key)).toEqual(["OPEN"]);
    expect(v.shownCount).toBe(1);
    expect(v.finishedCount).toBe(2);
    expect(v.hiddenMatchCount).toBe(2);
    expect(Object.fromEntries(v.hiddenMatchesBySection)).toEqual({ completed: 1, in_progress: 1 });
  });

  it("shows everything, in order, with the toggle on", () => {
    const v = selectVisibleEpics(epics, done, true, "");
    expect(v.visible.map((e) => e.key)).toEqual(["OPEN", "DONE1", "DONE2"]);
    expect(v.shownCount).toBe(3);
    expect(v.finishedCount).toBe(2);
    expect(v.hiddenMatchCount).toBe(0);
  });

  it("searches only the visible set and counts the hidden matches", () => {
    const v = selectVisibleEpics(epics, done, false, "lease");
    expect(v.visible.map((e) => e.key)).toEqual(["OPEN"]);
    expect(v.hiddenMatchCount).toBe(1);
    expect(Object.fromEntries(v.hiddenMatchesBySection)).toEqual({ completed: 1 });
  });

  it("reports hidden matches when no open epic matches", () => {
    const v = selectVisibleEpics(epics, done, false, "dashboard");
    expect(v.visible).toEqual([]);
    expect(v.hiddenMatchCount).toBe(1);
  });

  it("matches finished epics once the toggle is on", () => {
    const v = selectVisibleEpics(epics, done, true, "dashboard");
    expect(v.visible.map((e) => e.key)).toEqual(["DONE2"]);
    expect(v.hiddenMatchCount).toBe(0);
    expect(v.hiddenMatchesBySection.size).toBe(0);
  });
});

describe("describeEpicSearchResult while finished epics are hidden", () => {
  it("says open epics, and how many hidden finished epics match", () => {
    expect(describeEpicSearchResult(0, 4, "x", 3)).toBe("No open epics match; 3 finished epics match");
    expect(describeEpicSearchResult(0, 4, "x", 1)).toBe("No open epics match; 1 finished epic matches");
    expect(describeEpicSearchResult(0, 4, "x", 0)).toBe("No epics match");
    expect(describeEpicSearchResult(2, 4, "x", 1)).toBe("2 of 4 open epics match");
    expect(describeEpicSearchResult(4, 4, "", 1)).toBe("Showing all 4 open epics");
    // Clear with every epic finished agrees with the empty state, never "all 0".
    expect(describeEpicSearchResult(0, 0, "", 3)).toBe("All 3 epics are finished and hidden");
    expect(describeEpicSearchResult(0, 0, "", 1)).toBe("The only epic is finished and hidden");
  });

  it("keeps the plain wording with the toggle on", () => {
    expect(describeEpicSearchResult(0, 4, "x")).toBe("No epics match");
    expect(describeEpicSearchResult(2, 4, "x")).toBe("2 of 4 epics match");
  });

  it("never echoes the query", () => {
    expect(describeEpicSearchResult(0, 4, "secret-term", 2)).not.toContain("secret-term");
  });
});
