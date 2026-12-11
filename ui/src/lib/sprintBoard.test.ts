import { describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => false),
  getAccessToken: vi.fn(() => Promise.resolve(undefined)),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { ApiError } from "../api/client";
import type { Sprint } from "../api/sprints";
import { TaskConflictError, TaskForbiddenError, TaskNetworkError, TaskNotFoundError, TaskVersionConflictError } from "../api/tasksWrite";
import { closeCallArgs, closeConfirmation, crossMilestoneNote, isCrossMilestone, resumeTarget, canClose, canStart, closeFailure, closeOutcomeAfterReread, closedMessage, closeTargets, tasks, ALL_SPRINTS, pickDefaultSprint, parseSprintParam, pickerGroups, sprintDates, startFailure, startOutcomeAfterReread, stateLabel } from "./sprintBoard";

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

describe("canClose", () => {
  it("only active or closing iterations", () => {
    expect(canClose(sp("S1", "active"))).toBe(true);
    expect(canClose(sp("S1", "closing"))).toBe(true);
    for (const st of ["planned", "closed", "cancelled"]) expect(canClose(sp("S1", st))).toBe(false);
    expect(canClose(sp("backlog", "active", { kind: "backlog" }))).toBe(false);
  });
});

describe("closeTargets", () => {
  const cur = sp("A", "active", { milestone: "M1" });
  it("orders same-milestone planned, other planned, backlog; excludes self/active/closed", () => {
    const list = [
      cur,
      sp("Z", "planned", { milestone: "M2" }),
      sp("B", "planned", { milestone: "M1" }),
      sp("C", "closed", { milestone: "M1" }),
      sp("D", "active", { milestone: "M1" }),
      sp("E", "planned", { milestone: null }),
      sp("backlog", "active", { kind: "backlog" }),
    ];
    const { targets, preselect } = closeTargets(cur, list);
    expect(targets.map((t) => t.value)).toEqual(["B", "Z", "E", "backlog"]);
    expect(targets[0].label).toContain("(planned, milestone M1)");
    expect(targets[1].label).toContain("milestone M2");
    expect(preselect).toBe("B");
  });
  it("preselects only with exactly one same-milestone planned sprint", () => {
    expect(closeTargets(cur, [cur, sp("B", "planned", { milestone: "M1" }), sp("B2", "planned", { milestone: "M1" })]).preselect).toBe("");
    expect(closeTargets(cur, [cur, sp("Z", "planned", { milestone: "M2" })]).preselect).toBe("");
    expect(closeTargets(cur, [cur]).targets.map((t) => t.value)).toEqual(["backlog"]);
    const none = sp("N", "active", { milestone: null });
    expect(closeTargets(none, [none, sp("E", "planned", { milestone: null })]).preselect).toBe("");
  });
});

describe("isCrossMilestone", () => {
  const cur = sp("A", "active", { milestone: "M1" });
  const list = [cur, sp("B", "planned", { milestone: "M1" }), sp("Z", "planned", { milestone: "M2" }), sp("E", "planned", { milestone: null })];
  it("is false only for a planned sprint of the same known milestone", () => {
    expect(isCrossMilestone(cur, "B", list)).toBe(false);
    expect(isCrossMilestone(cur, "Z", list)).toBe(true);
    expect(isCrossMilestone(cur, "E", list)).toBe(true);
    expect(isCrossMilestone(cur, "backlog", list)).toBe(true);
  });
  it("fails closed for a target missing from the list, or a list not loaded", () => {
    expect(isCrossMilestone(cur, "gone", list)).toBe(false);
    expect(isCrossMilestone(cur, "B", [])).toBe(false);
    expect(isCrossMilestone(cur, "backlog", [])).toBe(true);
  });
  it("treats two unknown milestones as different", () => {
    const none = sp("N", "active", { milestone: null });
    expect(isCrossMilestone(none, "E", [none, ...list])).toBe(true);
  });
});

describe("crossMilestoneNote", () => {
  const cur = sp("S1", "closing", { milestone: "M1", carry_over_to: "S2" });
  it("names the milestone a resume into a moved sprint now leaves", () => {
    // S1 closing into S2; S2 was then PATCHed into M2: the resume view must say so before the click.
    expect(crossMilestoneNote(cur, "S2", [cur, sp("S2", "planned", { milestone: "M2" })])).toBe("Leaves milestone M1: S2 is in milestone M2.");
  });
  it("says Backlog for the backlog, and nothing for a same-milestone or unknown target", () => {
    expect(crossMilestoneNote(cur, "backlog", [cur])).toBe("Leaves milestone M1: tasks go to Backlog.");
    expect(crossMilestoneNote(cur, "S2", [cur, sp("S2", "planned", { milestone: "M1" })])).toBeNull();
    expect(crossMilestoneNote(cur, "S9", [cur])).toBeNull();
  });
});

describe("closeConfirmation", () => {
  const cur = sp("A", "active", { milestone: "M1" });
  const list = [cur, sp("B", "planned", { milestone: "M1" }), sp("Z", "planned", { milestone: "M2" })];
  const cases: Array<[string, string | undefined, ReadonlyArray<ReturnType<typeof sp>>, boolean]> = [
    ["backlog", "backlog", list, true],
    ["other milestone", "Z", list, true],
    ["same milestone", "B", list, false],
    ["unknown target", "gone", list, false],
    ["unloaded list", "B", [], false],
    ["backlog with unloaded list", "backlog", [], true],
    ["undefined chosen", undefined, list, false],
  ];
  for (const [name, chosen, sprints, confirm] of cases) {
    it(`${name}: confirm=${confirm}, and confirm === (note !== null)`, () => {
      const c = closeConfirmation(cur, chosen, sprints);
      expect(c.confirm).toBe(confirm);
      expect(c.confirm).toBe(c.note !== null);
    });
  }
  it("undefined chosen is exactly {false, null}; a cross target carries the line", () => {
    expect(closeConfirmation(cur, undefined, list)).toEqual({ confirm: false, note: null });
    expect(closeConfirmation(cur, "Z", list).note).toBe("Leaves milestone M1: Z is in milestone M2.");
  });
  it("closeCallArgs forwards target, progress and the confirm flag", () => {
    const progress = () => undefined;
    expect(closeCallArgs("Z", closeConfirmation(cur, "Z", list), progress)).toEqual(["Z", progress, true]);
    expect(closeCallArgs("B", closeConfirmation(cur, "B", list), progress)).toEqual(["B", progress, false]);
    expect(closeCallArgs(undefined, closeConfirmation(cur, undefined, list), progress)[2]).toBe(false);
  });
});

describe("tasks", () => {
  it("pluralises", () => {
    expect(tasks(1)).toBe("1 task");
    expect(tasks(0)).toBe("0 tasks");
    expect(tasks(7)).toBe("7 tasks");
  });
});

describe("closeFailure", () => {
  it("close_in_progress with a plain carry_over_to offers to finish with it", () => {
    const o = closeFailure(new TaskConflictError("x", { carry_over_to: "S2" }, "close_in_progress"), "S1");
    expect(o.recordedTarget).toBe("S2");
    expect(o.message).toContain("S2");
    expect(o.reread).toBe(false);
  });
  it("close_in_progress with a non-plain or missing carry_over_to is not echoed and re-reads", () => {
    for (const body of [{ carry_over_to: "<b>x</b>" }, { carry_over_to: "../x" }, { carry_over_to: 5 }, {}, null]) {
      const o = closeFailure(new TaskConflictError("x", body, "close_in_progress"), "S1");
      expect(o.recordedTarget).toBeUndefined();
      expect(o.message).not.toContain("<b>");
      expect(o.reread).toBe(true);
    }
  });
  it("sprint_not_open reloads the list", () => {
    const o = closeFailure(new TaskConflictError("x", {}, "sprint_not_open"), "S1");
    expect(o.reloadList).toBe(true);
    expect(o.reread).toBe(false);
  });
  it("carry_over_cross_milestone asks for a target again and reloads the list", () => {
    const o = closeFailure(new TaskConflictError("x", { carry_over_to: "S2" }, "carry_over_cross_milestone"), "S1", "S2");
    expect(o.kind).toBe("need_target");
    expect(o.reloadList).toBe(true);
    expect(o.reread).toBe(false);
    expect(o.message).toBe("S2 is no longer in S1's milestone. Reloading the sprint list: check the target, then close again.");
    expect(o.recordedTarget).toBe("S2");
  });
  it("carry_over_cross_milestone names the target from the body when none was sent, and keeps it", () => {
    const o = closeFailure(new TaskConflictError("x", { carry_over_to: "S2" }, "carry_over_cross_milestone"), "S1");
    expect(o.message).toContain("S2 is no longer in S1's milestone");
    expect(o.recordedTarget).toBe("S2");
  });
  it("sprint_not_active, sprint_is_backlog and 412 re-read", () => {
    expect(closeFailure(new TaskConflictError("x", {}, "sprint_not_active"), "S1").reread).toBe(true);
    expect(closeFailure(new TaskConflictError("x", {}, "sprint_is_backlog"), "S1").reread).toBe(true);
    expect(closeFailure(new TaskVersionConflictError("x", {}), "S1").reread).toBe(true);
  });
  it("403 JSON is read_only; the edge's 403 is not", () => {
    expect(closeFailure(new TaskForbiddenError("x", {}, false), "S1").kind).toBe("read_only");
    const edge = closeFailure(new TaskForbiddenError("x", undefined, true), "S1");
    expect(edge.kind).not.toBe("read_only");
    expect(edge.message).not.toBe("");
  });
  it("404 is gone and reloads the list", () => {
    const o = closeFailure(new TaskNotFoundError("x", {}), "S1");
    expect(o.kind).toBe("gone");
    expect(o.reloadList).toBe(true);
  });
  it("422 codes ask for a target", () => {
    const req = closeFailure(new ApiError(422, "x", { code: "carry_over_target_required" }), "S1");
    expect(req.kind).toBe("need_target");
    expect(req.reloadList).toBeUndefined();
    const inv = closeFailure(new ApiError(422, "x", { code: "carry_over_target_invalid" }), "S1");
    expect(inv.kind).toBe("need_target");
    expect(inv.reloadList).toBe(true);
    expect(closeFailure(new ApiError(422, "x", { code: "other" }), "S1").kind).toBe("refused");
    expect(closeFailure(new ApiError(422, "x", null), "S1").message).toContain("422");
  });
  it("network and 5xx are unknown and re-read", () => {
    for (const e of [new TaskNetworkError(new Error("down")), new ApiError(503, "x", {}), new ApiError(500, "x", {})]) {
      const o = closeFailure(e, "S1");
      expect(o.kind).toBe("unknown");
      expect(o.reread).toBe(true);
    }
  });
  it("401 and unknown errors are refused with copy", () => {
    expect(closeFailure(new ApiError(401, "x", {}), "S1").message).toContain("Sign in");
    expect(closeFailure(new Error("boom"), "S1").kind).toBe("refused");
  });
});

describe("closeOutcomeAfterReread", () => {
  it("closed", () => {
    for (const lost of [true, false]) expect(closeOutcomeAfterReread(sp("S1", "closed"), lost).kind).toBe("closed");
  });
  it("closing with and without a recorded target", () => {
    const w = closeOutcomeAfterReread(sp("S1", "closing", { carry_over_to: "S2" }), false);
    expect(w.kind).toBe("refused");
    expect(w.recordedTarget).toBe("S2");
    expect(w.message).toContain("S2");
    const wo = closeOutcomeAfterReread(sp("S1", "closing", { carry_over_to: null }), false);
    expect(wo.recordedTarget).toBeUndefined();
    expect(wo.message).not.toContain("moving its tasks");
  });
  it("active: lost vs changed copy differ", () => {
    const lost = closeOutcomeAfterReread(sp("S1", "active"), true);
    const changed = closeOutcomeAfterReread(sp("S1", "active"), false);
    expect(lost.kind).toBe("refused");
    expect(changed.kind).toBe("refused");
    expect(lost.message).toContain("No response");
    expect(changed.message).toContain("changed");
  });
  it("cancelled / planned name the state", () => {
    expect(closeOutcomeAfterReread(sp("S1", "cancelled"), false).message).toContain("cancelled");
    expect(closeOutcomeAfterReread(sp("S1", "planned"), true).message).toContain("planned");
  });
});

describe("closedMessage", () => {
  it("nothing carried", () => {
    expect(closedMessage("S1", 0, 0, null)).toBe("S1 closed. No unfinished tasks had to move.");
  });
  it("names a sprint target and the stayed_done count", () => {
    const m = closedMessage("S1", 1, 3, "S2");
    expect(m).toContain("1 task moved to S2.");
    expect(m).toContain("3 tasks finished stay in S1.");
  });
  it("words the backlog target", () => {
    expect(closedMessage("S1", 2, 0, "backlog")).toContain("2 tasks moved to Backlog.");
    expect(closedMessage("S1", 2, 0, "backlog")).not.toContain("stay in");
  });
});

describe("security P2 (close): carry_over_to echoes are gated", () => {
  it("a re-read closing sprint with a non-plain carry_over_to is not echoed or re-sent", () => {
    const fresh = { key: "S1", kind: "iteration", state: "closing", carry_over_to: "S2\u202e<b>" } as unknown as Sprint;
    const o = closeOutcomeAfterReread(fresh, false);
    expect(o.recordedTarget).toBeUndefined();
    expect(o.message).toBe("S1 is still closing. Select Finish closing S1.");
  });
});

describe("ui-reviewer/reviewer close copy and P3s", () => {
  it("sprint_not_open names the target and returns to the target select", () => {
    const o = closeFailure(new TaskConflictError("x", {}, "sprint_not_open"), "S1", "S3");
    expect(o).toMatchObject({ kind: "need_target", reloadList: true, message: "S3 is no longer open. The sprint list has been reloaded: choose another target." });
  });
  it("a 422 target_required whose body says the sprint is now closing reloads the list", () => {
    const err = new ApiError(422, "x", { code: "carry_over_target_required", state: "closing" });
    expect(closeFailure(err, "S1").reloadList).toBe(true);
    expect(closeFailure(new ApiError(422, "x", { code: "carry_over_target_required" }), "S1").reloadList).toBeUndefined();
  });
  it("a close with no recorded target does not claim 'the next sprint'", () => {
    expect(closedMessage("S1", 2, 0, null)).toBe("S1 closed. 2 tasks moved.");
  });
});

describe("resumeTarget (reviewer blocker: stale recorded target)", () => {
  const list = [
    { key: "S2", state: "planned" },
    { key: "S3", state: "cancelled" },
  ];
  it("resumes with an open recorded target", () => {
    expect(resumeTarget({ state: "closing", carry_over_to: "S2" }, list)).toEqual({ recorded: "S2", stale: null });
    expect(resumeTarget({ state: "closing", carry_over_to: "backlog" }, list)).toEqual({ recorded: "backlog", stale: null });
  });
  it("a recorded target that closed meanwhile is stale: the user chooses again", () => {
    expect(resumeTarget({ state: "closing", carry_over_to: "S3" }, list)).toEqual({ recorded: null, stale: "S3" });
    expect(resumeTarget({ state: "closing", carry_over_to: "GONE" }, list)).toEqual({ recorded: null, stale: "GONE" });
  });
  it("nothing recorded, a non-plain value, or not closing: no resume target", () => {
    expect(resumeTarget({ state: "active", carry_over_to: "S2" }, list)).toEqual({ recorded: null, stale: null });
    expect(resumeTarget({ state: "closing", carry_over_to: "S2<b>" }, list)).toEqual({ recorded: null, stale: null });
    expect(resumeTarget({ state: "closing", carry_over_to: null }, list)).toEqual({ recorded: null, stale: null });
  });
  it("closedMessage never echoes a non-plain target", () => {
    expect(closedMessage("S1", 2, 0, "S2\u202e")).toBe("S1 closed. 2 tasks moved.");
  });
  it("a status-0 failure reads as no response", () => {
    expect(closeFailure(new ApiError(0, "x", undefined), "S1").message).toBe("Not closed: no response from the server.");
  });
});

describe("pickDefaultSprint (BOARDUI-15)", () => {
  const backlog = sp("backlog", "active", { kind: "backlog" });
  it("picks the one active iteration", () => {
    expect(pickDefaultSprint([backlog, sp("S1", "closed"), sp("S2", "active"), sp("S3", "planned")])).toBe("S2");
  });
  it("ignores the always-active backlog", () => {
    expect(pickDefaultSprint([backlog, sp("S3", "planned")])).toBeNull();
    expect(pickDefaultSprint([sp("backlog", "active")])).toBeNull();
  });
  it("does not pick a closing sprint, nothing, or an ambiguous pair", () => {
    expect(pickDefaultSprint([backlog, sp("S1", "closing")])).toBeNull();
    expect(pickDefaultSprint([])).toBeNull();
    expect(pickDefaultSprint([sp("S1", "active"), sp("S2", "active")])).toBeNull();
  });
  it("never picks a key the board could not use", () => {
    expect(pickDefaultSprint([sp("a b", "active")])).toBeNull();
    expect(pickDefaultSprint([sp("active", "active")])).toBeNull();
  });
});

describe("ALL_SPRINTS", () => {
  it("is not a sprint key, so no project's sprint (even one named all) collides with it", () => {
    expect(parseSprintParam(ALL_SPRINTS)).toBeNull();
    expect(parseSprintParam("all")).toBe("all");
  });
});
