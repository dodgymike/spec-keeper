import { describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => false),
  getAccessToken: vi.fn(() => Promise.resolve(undefined)),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { ApiError } from "../api/client";
import type { Sprint } from "../api/sprints";
import { TaskConflictError, TaskForbiddenError, TaskNetworkError, TaskNotFoundError, TaskVersionConflictError } from "../api/tasksWrite";
import { canStart, parseSprintParam, pickerGroups, sprintDates, startFailure, startOutcomeAfterReread, stateLabel } from "./sprintBoard";

const sp = (key: string, state: string, extra: Partial<Sprint> = {}) =>
  ({ key, name: key, state, kind: "iteration", start_date: null, end_date: null, ...extra }) as unknown as Sprint;

describe("parseSprintParam", () => {
  it("accepts a plain key", () => {
    expect(parseSprintParam("S-2026.11_a")).toBe("S-2026.11_a");
    expect(parseSprintParam("a".repeat(64))).toBe("a".repeat(64));
    expect(parseSprintParam("backlog")).toBe("backlog");
  });
  it("refuses everything else", () => {
    for (const bad of [null, "", "../x", "a b", " a", "a".repeat(65), "<b>", "a/b", "-a", ".a", "a\n"]) {
      expect(parseSprintParam(bad)).toBeNull();
    }
  });
});

describe("pickerGroups", () => {
  const all = [
    sp("backlog", "active", { kind: "backlog" }),
    sp("S1", "closed"),
    sp("S2", "cancelled"),
    sp("S3", "active"),
    sp("S4", "planned"),
    sp("S5", "closing"),
  ];
  const g = pickerGroups(all);
  it("separates the backlog and keeps it out of current", () => {
    expect(g.backlog?.key).toBe("backlog");
    expect(g.current.map((s) => s.key)).toEqual(["S3", "S5"]);
  });
  it("groups planned and puts past newest first", () => {
    expect(g.planned.map((s) => s.key)).toEqual(["S4"]);
    expect(g.past.map((s) => s.key)).toEqual(["S2", "S1"]);
  });
  it("copes with no backlog and an empty list", () => {
    expect(pickerGroups([]).backlog).toBeNull();
    expect(pickerGroups([sp("S1", "planned")]).backlog).toBeNull();
  });
});

describe("sprintDates", () => {
  it("shows the year once when shared", () => {
    expect(sprintDates({ start_date: "2026-11-16", end_date: "2026-11-27" })).toBe("16 Nov – 27 Nov 2026");
  });
  it("shows both years across a year boundary", () => {
    expect(sprintDates({ start_date: "2026-12-28", end_date: "2027-01-08" })).toBe("28 Dec 2026 – 8 Jan 2027");
  });
  it("is null without both dates or with garbage", () => {
    expect(sprintDates({ start_date: null, end_date: null })).toBeNull();
    expect(sprintDates({ start_date: "2026-11-16", end_date: null })).toBeNull();
    expect(sprintDates({ start_date: "nope", end_date: "also" })).toBeNull();
  });
});

describe("stateLabel / canStart", () => {
  it("labels states", () => {
    expect(stateLabel("planned")).toBe("Planned");
    expect(stateLabel("closing")).toBe("Closing");
    expect(stateLabel("weird")).toBe("weird");
  });
  it("starts a planned iteration only", () => {
    expect(canStart({ kind: "iteration", state: "planned" })).toBe(true);
    expect(canStart({ kind: "iteration", state: "active" })).toBe(false);
    expect(canStart({ kind: "iteration", state: "closed" })).toBe(false);
    expect(canStart({ kind: "backlog", state: "planned" })).toBe(false);
  });
});

describe("startFailure", () => {
  it("409 sprint_active_exists with a plain active_sprint names and links it", () => {
    const o = startFailure(new TaskConflictError("x", { active_sprint: "S9" }, "sprint_active_exists"), "S1");
    expect(o.kind).toBe("refused");
    expect(o.activeSprint).toBe("S9");
    expect(o.message).toContain("S9");
    expect(o.reread).toBe(false);
  });
  it("409 sprint_active_exists with a non-plain or missing active_sprint is not echoed or linked", () => {
    for (const body of [{ active_sprint: "<b>x</b>" }, { active_sprint: "../x" }, { active_sprint: 5 }, {}, null]) {
      const o = startFailure(new TaskConflictError("x", body, "sprint_active_exists"), "S1");
      expect(o.activeSprint).toBeUndefined();
      expect(o.message).not.toContain("<b>");
      expect(o.message).toContain("another sprint is already active");
      expect(o.reread).toBe(false);
    }
  });
  it("409 sprint_not_planned and 412 ask for a re-read", () => {
    expect(startFailure(new TaskConflictError("x", {}, "sprint_not_planned"), "S1").reread).toBe(true);
    expect(startFailure(new TaskVersionConflictError("x", {}), "S1").reread).toBe(true);
  });
  it("403 JSON is read_only; the edge's 403 is not", () => {
    const ro = startFailure(new TaskForbiddenError("x", {}, false), "S1");
    expect(ro.kind).toBe("read_only");
    expect(ro.reread).toBe(false);
    const edge = startFailure(new TaskForbiddenError("x", undefined, true), "S1");
    expect(edge.kind).not.toBe("read_only");
    expect(edge.reread).toBe(false);
    expect(edge.message).not.toBe("");
  });
  it("404 is gone", () => {
    const o = startFailure(new TaskNotFoundError("x", {}), "S1");
    expect(o.kind).toBe("gone");
    expect(o.message).toContain("S1");
  });
  it("network and 5xx are unknown and re-read", () => {
    for (const e of [new TaskNetworkError(new Error("down")), new ApiError(503, "x", {}), new ApiError(500, "x", {})]) {
      const o = startFailure(e, "S1");
      expect(o.kind).toBe("unknown");
      expect(o.reread).toBe(true);
    }
  });
  it("401 and other statuses are refused with copy", () => {
    expect(startFailure(new ApiError(401, "x", {}), "S1").message).toContain("Sign in");
    expect(startFailure(new ApiError(422, "x", {}), "S1").message).toContain("422");
    expect(startFailure(new Error("boom"), "S1").kind).toBe("refused");
  });
});

describe("startOutcomeAfterReread", () => {
  it("active (or closing) means started, lost or not", () => {
    for (const lost of [true, false]) {
      expect(startOutcomeAfterReread(sp("S1", "active"), lost).kind).toBe("started");
    }
    expect(startOutcomeAfterReread(sp("S1", "closing"), false).kind).toBe("started");
  });
  it("planned: lost vs changed copy differ and neither is started", () => {
    const lost = startOutcomeAfterReread(sp("S1", "planned"), true);
    const changed = startOutcomeAfterReread(sp("S1", "planned"), false);
    expect(lost.kind).toBe("refused");
    expect(changed.kind).toBe("refused");
    expect(lost.message).toContain("No response");
    expect(changed.message).toContain("changed since you loaded it");
    expect(lost.message).not.toBe(changed.message);
  });
  it("cancelled/closed stops", () => {
    const o = startOutcomeAfterReread(sp("S1", "cancelled"), false);
    expect(o.kind).toBe("refused");
    expect(o.message).toContain("cancelled");
    expect(startOutcomeAfterReread(sp("S1", "closed"), true).message).toContain("closed");
  });
});

describe("SPRINT-18 reviewer P2 fixes", () => {
  it("drops the filter keywords active/none from ?sprint= (any case)", () => {
    for (const k of ["active", "none", "ACTIVE", "None"]) expect(parseSprintParam(k)).toBeNull();
    expect(parseSprintParam("backlog")).toBe("backlog");
  });
  it("sprint_active_exists naming THIS sprint re-reads instead of refusing", () => {
    const err = new TaskConflictError("x", { code: "sprint_active_exists", active_sprint: "S2" }, "sprint_active_exists");
    expect(startFailure(err, "S2")).toEqual({ kind: "refused", message: "", reread: true });
  });
  it("a backlog re-read is never reported as started", () => {
    const backlog = { key: "backlog", kind: "backlog", state: "active" } as unknown as Sprint;
    expect(startOutcomeAfterReread(backlog, false).kind).toBe("refused");
  });
});
