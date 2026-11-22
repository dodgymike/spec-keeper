import { describe, expect, it } from "vitest";

import { ApiError } from "../api/client";
import type { Sprint } from "../api/sprints";
import { TaskConflictError, TaskForbiddenError, TaskNotFoundError } from "../api/tasksWrite";
import type { Task } from "../api/types";
import { epicWriteFailure } from "./epicWriteFailure";
import { SPRINT_NOT_FOUND, sprintFailure, sprintLabel, sprintOptions } from "./sprintChoice";
import { buildPatch, describeChanges, draftFromTask } from "./taskEdit";
import { EMPTY_DRAFT, buildCreateBody, fieldErrorsOf, findCreatedTask, taskWriteFailure } from "./taskForm";

const sp = (key: string, state: string, kind = "iteration", name = `Name ${key}`) => ({ key, name, state, kind }) as unknown as Sprint;
const ready = (...sprints: Sprint[]) => ({ status: "ready" as const, sprints, truncated: false });

describe("sprintOptions", () => {
  it("starts with No sprint and Backlog; backlog sprint rows are not duplicated", () => {
    const o = sprintOptions(ready(sp("backlog", "active", "backlog")), "");
    expect(o.map((x) => x.value)).toEqual(["", "backlog"]);
  });
  it("lists active before planned, keeping server order within each", () => {
    const o = sprintOptions(ready(sp("P1", "planned"), sp("A1", "active"), sp("P2", "planned"), sp("A2", "active")), "");
    expect(o.map((x) => x.value)).toEqual(["", "backlog", "A1", "A2", "P1", "P2"]);
    expect(o[2].label).toBe("A1 – Name A1 (active)");
  });
  it("keeps a current closed sprint, marked (not open), once the list is known", () => {
    const o = sprintOptions(ready(sp("A1", "active")), "OLD");
    expect(o.find((x) => x.value === "OLD")?.label).toBe("OLD (not open)");
  });
  it("does not claim 'not open' while loading or on error", () => {
    expect(sprintOptions({ status: "loading" }, "OLD").find((x) => x.value === "OLD")?.label).toBe("OLD");
    expect(sprintOptions({ status: "error" }, "OLD").map((x) => x.value)).toEqual(["", "backlog", "OLD"]);
  });
  it("does not add the current sprint twice", () => {
    expect(sprintOptions(ready(sp("A1", "active")), "A1").filter((x) => x.value === "A1")).toHaveLength(1);
    expect(sprintOptions(ready(), "backlog").filter((x) => x.value === "backlog")).toHaveLength(1);
  });
});

describe("sprintLabel", () => {
  it("names none, backlog, a known sprint, and an unknown key", () => {
    expect(sprintLabel(null)).toBe("No sprint");
    expect(sprintLabel("backlog")).toBe("Backlog");
    expect(sprintLabel("S1", [sp("S1", "active")])).toBe("S1 – Name S1");
    expect(sprintLabel("S9", [])).toBe("S9");
  });
});

describe("sprintFailure", () => {
  const none = "Nothing was saved.";
  it("409 sprint_not_open names a plain key", () => {
    const f = sprintFailure(new TaskConflictError("x", { code: "sprint_not_open", sprint: "S12" }, "sprint_not_open"), none);
    expect(f?.kind).toBe("sprint_closed");
    expect(f?.message).toContain("Sprint S12 is no longer open. The sprint list has been reloaded: pick another sprint, or Backlog.");
    expect(f?.message.endsWith(none)).toBe(true);
    expect(f?.field).toContain("Sprint S12");
  });
  it("409 sprint_not_open never shows a non-plain sprint value", () => {
    const f = sprintFailure(new TaskConflictError("x", { code: "sprint_not_open", sprint: "<img src=x onerror=alert(1)>" }, "sprint_not_open"), none);
    expect(f?.message).toContain("That sprint is no longer open");
    expect(f?.message).not.toContain("<");
    expect(f?.field).not.toContain("<");
    expect(sprintFailure(new TaskConflictError("x", { code: "sprint_not_open", sprint: { a: 1 } }, "sprint_not_open"), none)?.message).toContain("That sprint");
  });
  it("404 only for the exact 'Sprint not found.' text", () => {
    expect(sprintFailure(new TaskNotFoundError(SPRINT_NOT_FOUND, {}), none)?.kind).toBe("sprint_gone");
    expect(sprintFailure(new TaskNotFoundError("Task not found.", {}), none)).toBeNull();
  });
  it("422 sprint_required, worded per entity; other 422s and 409 codes are not sprint refusals", () => {
    const e = new ApiError(422, "m", { code: "sprint_required", status: "Unprocessable Entity", field: "sprint" });
    expect(sprintFailure(e, none)?.message).toContain("every open task");
    expect(sprintFailure(e, none, "epic")?.message).toContain("every open epic");
    expect(sprintFailure(new ApiError(422, "m", { code: "other" }), none)).toBeNull();
    expect(sprintFailure(new ApiError(422, "m", undefined), none)).toBeNull();
    expect(sprintFailure(new TaskConflictError("x", {}, "lease_not_held"), none)).toBeNull();
  });
});

describe("taskWriteFailure with sprint refusals", () => {
  it("maps to field `sprint` with reload_sprints (edit for sprint_required)", () => {
    const closed = taskWriteFailure(new TaskConflictError("x", { sprint: "S1" }, "sprint_not_open"), "saved");
    expect(closed).toMatchObject({ kind: "invalid", recovery: "reload_sprints" });
    expect(closed.fields.sprint).toBeTruthy();
    const gone = taskWriteFailure(new TaskNotFoundError(SPRINT_NOT_FOUND, {}), "created");
    expect(gone.recovery).toBe("reload_sprints");
    expect(gone.message.endsWith("Nothing was created.")).toBe(true);
    const req = taskWriteFailure(new ApiError(422, "m", { code: "sprint_required" }), "saved");
    expect(req.recovery).toBe("edit");
    expect(req.fields.sprint).toBeTruthy();
  });
  it("a plain task 404 is not a sprint failure", () => {
    expect(taskWriteFailure(new TaskNotFoundError("Task not found.", {}), "saved").recovery).not.toBe("reload_sprints");
  });
  it("a permission 403 still wins", () => {
    expect(taskWriteFailure(new TaskForbiddenError("x", {}, false), "saved").recovery).toBe("read_only");
  });
  it("fieldErrorsOf maps a server `sprint` field error", () => {
    expect(fieldErrorsOf({ errors: { json: { sprint: ["bad"] } } }).sprint).toBeTruthy();
  });
});

describe("epicWriteFailure sprint", () => {
  it("puts the refusal on the sprint field", () => {
    const f = epicWriteFailure(new TaskConflictError("x", { sprint: "S1" }, "sprint_not_open"), "created", "E1");
    expect(f.sprint).toBeTruthy();
    expect(f.recovery).toBe("reload_sprints");
    expect(epicWriteFailure(new ApiError(422, "m", { code: "sprint_required" }), "created", "E1").recovery).toBe("edit");
  });
});

describe("create body and reconcile", () => {
  it("sends sprint only when chosen", () => {
    expect(buildCreateBody({ ...EMPTY_DRAFT, title: "t" })).not.toHaveProperty("sprint");
    expect(buildCreateBody({ ...EMPTY_DRAFT, title: "t", sprint: "backlog" }).sprint).toBe("backlog");
  });
  it("findCreatedTask compares sprint when the row has one, and ignores rows without it", () => {
    const body = { title: "t", sprint: "S1" };
    const row = (sprint?: string | null) => ({ public_id: "n", title: "t", created_at: new Date().toISOString(), ...(sprint === undefined ? {} : { sprint }) }) as unknown as Task;
    expect(findCreatedTask(new Set(), [row("S1")], body, 0)).toBeTruthy();
    expect(findCreatedTask(new Set(), [row(undefined)], body, 0)).toBeTruthy();
    expect(findCreatedTask(new Set(), [row("S2")], body, 0)).toBeFalsy();
    expect(findCreatedTask(new Set(), [row(null)], body, 0)).toBeFalsy();
  });
});

describe("taskEdit sprint", () => {
  const base = { public_id: "t1", title: "T", description: "d", epic_key: null, priority: null, component: null, owner: null, status: "todo", version: 1 } as unknown as Task;
  it("draftFromTask reads sprint, '' for none/absent", () => {
    expect(draftFromTask({ ...base, sprint: "S1" }).sprint).toBe("S1");
    expect(draftFromTask({ ...base, sprint: null }).sprint).toBe("");
    expect(draftFromTask(base).sprint).toBe("");
  });
  it("sends sprint only when changed", () => {
    const t = { ...base, sprint: "S1" } as Task;
    expect(buildPatch(t, draftFromTask(t))).toEqual({});
    expect(buildPatch(t, { ...draftFromTask(t), sprint: "S2" })).toEqual({ sprint: "S2" });
    expect(buildPatch(base, draftFromTask(base))).toEqual({});
  });
  it("sends null for No sprint, and backlog as a key", () => {
    const t = { ...base, sprint: "S1" } as Task;
    expect(buildPatch(t, { ...draftFromTask(t), sprint: "" })).toEqual({ sprint: null });
    expect(buildPatch(base, { ...draftFromTask(base), sprint: "backlog" })).toEqual({ sprint: "backlog" });
  });
  it("describeChanges has a Sprint line using labels", () => {
    const t = { ...base, sprint: "S1" } as Task;
    const lines = describeChanges(t, { sprint: null }, [], [sp("S1", "active")]);
    expect(lines).toEqual([{ label: "Sprint", from: "S1 – Name S1", to: "No sprint" }]);
    expect(describeChanges(base, { sprint: "backlog" }, [])).toEqual([{ label: "Sprint", from: "No sprint", to: "Backlog" }]);
    expect(describeChanges(base, { title: "x" }, []).some((l) => l.label === "Sprint")).toBe(false);
  });
});

describe("SPRINT-17 gate fixes", () => {
  it("keeps the task's own closed sprint AND the draft's choice in the options (reviewer P2-1)", () => {
    const ready = { status: "ready" as const, sprints: [], truncated: false };
    const o = sprintOptions(ready, "", "OLD").map((x) => x.value);
    expect(o).toContain("OLD");
    expect(sprintOptions(ready, "backlog", "OLD").map((x) => x.value)).toContain("OLD");
  });
  it("a refused remove reads as a remove, not a join (reviewer P2-3)", () => {
    const err = new TaskConflictError("x", { code: "sprint_not_open", sprint: "S9" }, "sprint_not_open");
    const f = sprintFailure(err, "Nothing changed.", "epic", true);
    expect(f?.message).toBe("Sprint S9 is no longer open, so its members can't be changed. The sprint list has been reloaded. Nothing changed.");
  });
});
