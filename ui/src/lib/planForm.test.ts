import { describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => false),
  getAccessToken: vi.fn(() => Promise.resolve(undefined)),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { ApiError } from "../api/client";
import type { Milestone } from "../api/milestones";
import type { Sprint } from "../api/sprints";
import { TaskConflictError, TaskForbiddenError, TaskNetworkError, TaskNotFoundError, TaskVersionConflictError } from "../api/tasksWrite";
import {
  blockingSprints,
  conflictingPlanFields,
  formatDay,
  hasBadNameChars,
  isIsoDate,
  milestoneChoices,
  milestoneSpec,
  milestoneStateFailure,
  planWriteFailure,
  rebasePlanDraft,
  sprintLocks,
  sprintSpec,
  startHint,
} from "./planForm";

const ms = (o: Partial<Milestone> = {}): Milestone => ({
  public_id: "m1", key: "v1", title: "Launch", description: null, due_date: null, state: "open", version: 3, created_at: "", updated_at: "", ...o,
});
const sp = (o: Partial<Sprint> = {}): Sprint => ({
  public_id: "s1", key: "S1", name: "One", goal: null, start_date: "2027-01-04", end_date: "2027-01-15", state: "planned", kind: "iteration",
  milestone: "v1", carry_over_to: null, closed_at: null, version: 2, created_at: "", updated_at: "", ...o,
});

describe("dates", () => {
  it("accepts real days only, in any year 0001-9999", () => {
    for (const d of ["2027-01-04", "2024-02-29", "2000-02-29", "0001-01-01", "0099-12-31", "9999-12-31"]) expect(isIsoDate(d), d).toBe(true);
    for (const d of ["2027-02-29", "1900-02-29", "2027-13-01", "2027-00-10", "2027-01-32", "0000-01-01", "27-01-04", "2027-1-4", "", "2027-01-04T00:00"]) {
      expect(isIsoDate(d), d).toBe(false);
    }
  });
  it("formats in UTC so a day never shifts with the browser's time zone", () => {
    expect(formatDay("2027-01-04")).toBe("4 Jan 2027");
    expect(formatDay("2026-12-31")).toBe("31 Dec 2026");
    expect(formatDay(null)).toBe("None");
    expect(formatDay("junk")).toBe("junk");
  });
});

describe("name characters", () => {
  it("refuses control, format, separators and private use; allows ZWJ, emoji tags and plain text", () => {
    for (const t of ["a\tb", "a\nb", "a‮b", "a​b", "a b", "ab", "a\uD800b"]) expect(hasBadNameChars(t), JSON.stringify(t)).toBe(true);
    for (const t of ["Sprint 12 — café 🚀", "👩‍💻", "\u{1F3F4}\u{E0067}\u{E0062}\u{E007F}"]) expect(hasBadNameChars(t), t).toBe(false);
  });
});

describe("milestone form", () => {
  it("validates key, title, due date and description on create", () => {
    expect(milestoneSpec.validate(milestoneSpec.empty(), undefined, [])).toEqual({ key: "Enter a key, e.g. v1.", title: "Enter a title." });
    const bad = milestoneSpec.validate({ key: "-x", title: "a\tb", description: "", due_date: "2027-02-30" }, undefined, []);
    expect(Object.keys(bad).sort()).toEqual(["due_date", "key", "title"]);
    expect(milestoneSpec.validate({ key: "v1", title: "T", description: "", due_date: "" }, undefined, ["v1"]).key).toBe("Milestone v1 already exists. Pick another key.");
    // Keys are case-sensitive: V1 is not v1.
    expect(milestoneSpec.validate({ key: "V1", title: "T", description: "", due_date: "" }, undefined, ["v1"])).toEqual({});
    expect(milestoneSpec.validate({ key: "k", title: "x".repeat(501), description: "", due_date: "" }, undefined, []).title).toContain("500");
    expect(milestoneSpec.validate({ key: "k", title: "😀".repeat(500), description: "", due_date: "" }, undefined, [])).toEqual({});
  });
  it("does not check the key on edit", () => {
    expect(milestoneSpec.validate({ key: "", title: "T", description: "", due_date: "" }, ms(), [])).toEqual({});
  });
  it("builds a create body without empty optionals and a patch of only what changed", () => {
    expect(milestoneSpec.buildCreate({ key: " v2 ", title: " T ", description: "  ", due_date: "" })).toEqual({ key: "v2", title: "T" });
    expect(milestoneSpec.buildCreate({ key: "v2", title: "T", description: "  code\nmore  \n", due_date: "2027-03-31" })).toEqual({
      key: "v2", title: "T", description: "  code\nmore", due_date: "2027-03-31",
    });
    const base = ms({ description: "D", due_date: "2027-03-31" });
    expect(milestoneSpec.buildPatch(base, milestoneSpec.draftOf(base))).toEqual({});
    expect(milestoneSpec.buildPatch(base, { ...milestoneSpec.draftOf(base), due_date: "", description: "" })).toEqual({ due_date: null, description: null });
    expect(milestoneSpec.describe(base, { ...milestoneSpec.draftOf(base), due_date: "" })).toEqual([{ label: "Due date", from: "31 Mar 2027", to: "None (cleared)" }]);
  });
  it("an untouched field is never sent, even when the server's text has padding", () => {
    const base = ms({ title: " Launch ", description: "Body\n" });
    expect(milestoneSpec.buildPatch(base, milestoneSpec.draftOf(base))).toEqual({});
    expect(milestoneSpec.describe(base, milestoneSpec.draftOf(base))).toEqual([]);
    expect(milestoneSpec.buildPatch(base, { ...milestoneSpec.draftOf(base), due_date: "2027-01-01" })).toEqual({ due_date: "2027-01-01" });
    // Touched: normalised and sent.
    expect(milestoneSpec.buildPatch(base, { ...milestoneSpec.draftOf(base), title: " Launch 2 " })).toEqual({ title: "Launch 2" });
  });
  it("recognises its own lost create and a landed patch", () => {
    expect(milestoneSpec.sameAsSent(ms({ key: "v2", title: "T", version: 1 }), { key: "v2", title: "T" })).toBe(true);
    // Edited since (version > 1): never claimed as ours.
    expect(milestoneSpec.sameAsSent(ms({ key: "v2", title: "T", version: 2 }), { key: "v2", title: "T" })).toBe(false);
    expect(milestoneSpec.sameAsSent(ms({ key: "v2", title: "T", due_date: "2027-01-01" }), { key: "v2", title: "T" })).toBe(false);
    expect(milestoneSpec.patchLanded(ms({ due_date: null }), { due_date: null })).toBe(true);
    expect(milestoneSpec.patchLanded(ms({ title: "Old" }), { title: "New" })).toBe(false);
  });
});

describe("sprint form", () => {
  const good = { key: "S9", name: "Nine", goal: "", start_date: "2027-01-04", end_date: "2027-01-04", milestone: "v1" };
  it("validates a create, reserved keys in any case, and dates", () => {
    expect(sprintSpec.validate(good, undefined, [])).toEqual({});
    for (const k of ["backlog", "Backlog", "NONE", "active"]) expect(sprintSpec.validate({ ...good, key: k }, undefined, []).key).toContain("reserved");
    expect(sprintSpec.validate({ ...good, end_date: "2027-01-03" }, undefined, []).end_date).toBe("The end date must be on or after the start date.");
    expect(sprintSpec.validate({ ...good, start_date: "", end_date: "", milestone: "" }, undefined, [])).toEqual({
      start_date: "Enter a start date.", end_date: "Enter an end date.", milestone: "Pick a milestone.",
    });
    expect(sprintSpec.validate({ ...good, start_date: "04/01/2027" }, undefined, []).start_date).toContain("YYYY-MM-DD");
    expect(sprintSpec.validate({ ...good, key: "S1" }, undefined, ["S1"]).key).toBe("Sprint S1 already exists. Pick another key.");
  });
  it("sends dates exactly as typed", () => {
    expect(sprintSpec.buildCreate({ ...good, goal: " g " })).toEqual({ key: "S9", name: "Nine", start_date: "2027-01-04", end_date: "2027-01-04", milestone: "v1", goal: " g" });
  });
  it("locks dates unless planned/active and the milestone unless planned (the server's rules)", () => {
    expect(sprintLocks(sp())).toEqual({});
    expect(Object.keys(sprintLocks(sp({ state: "active" })))).toEqual(["milestone"]);
    for (const state of ["closing", "closed", "cancelled"]) expect(Object.keys(sprintLocks(sp({ state }))).sort()).toEqual(["end_date", "milestone", "start_date"]);
    expect(Object.keys(sprintLocks(sp({ kind: "backlog", key: "backlog" }))).sort()).toEqual(["end_date", "milestone", "start_date"]);
  });
  it("never patches a locked field, and does not validate it", () => {
    const base = sp({ state: "closed" });
    const draft = { ...sprintSpec.draftOf(base), name: "New", start_date: "2030-01-01", milestone: "v9" };
    expect(sprintSpec.buildPatch(base, draft)).toEqual({ name: "New" });
    expect(sprintSpec.validate({ ...draft, start_date: "", end_date: "" }, base, [])).toEqual({});
    const active = sp({ state: "active" });
    expect(sprintSpec.buildPatch(active, { ...sprintSpec.draftOf(active), end_date: "2027-01-20", milestone: "v2" })).toEqual({ end_date: "2027-01-20" });
  });
  it("an untouched padded name or goal is never sent", () => {
    const base = sp({ name: "One ", goal: "Goal\n\n" });
    expect(sprintSpec.buildPatch(base, sprintSpec.draftOf(base))).toEqual({});
    expect(sprintSpec.buildPatch(base, { ...sprintSpec.draftOf(base), end_date: "2027-01-20" })).toEqual({ end_date: "2027-01-20" });
  });
  it("describes changes with UTC days", () => {
    const base = sp();
    expect(sprintSpec.describe(base, { ...sprintSpec.draftOf(base), end_date: "2027-01-22" })).toEqual([{ label: "End date", from: "15 Jan 2027", to: "22 Jan 2027" }]);
  });
  it("matches a lost create on every field it sent", () => {
    const body = sprintSpec.buildCreate({ ...good, key: "S1", start_date: "2027-01-04", end_date: "2027-01-15" });
    expect(sprintSpec.sameAsSent(sp({ name: "Nine", version: 1 }), body)).toBe(true);
    expect(sprintSpec.sameAsSent(sp({ name: "Nine", version: 1, milestone: "v2" }), body)).toBe(false);
    expect(sprintSpec.sameAsSent(sp({ name: "Nine", version: 2 }), body)).toBe(false);
  });
});

describe("after a stale save", () => {
  it("keeps the user's edits, takes the rest, and shows only fields both changed", () => {
    const before = { key: "S1", name: "A", goal: "g", start_date: "2027-01-04" };
    const draft = { ...before, name: "Mine", goal: "g" };
    const now = { ...before, name: "Theirs", goal: "theirs", start_date: "2027-01-05" };
    expect(rebasePlanDraft(draft, before, now)).toEqual({ key: "S1", name: "Mine", goal: "theirs", start_date: "2027-01-05" });
    expect(conflictingPlanFields(draft, before, now)).toEqual({ name: "Theirs" });
  });
});

describe("planWriteFailure", () => {
  const S = sprintSpec;
  const M = milestoneSpec;
  it("maps the sprint 409 codes", () => {
    const c = (code: string | null) => new TaskConflictError("x", { code }, code);
    expect(planWriteFailure(c("sprint_not_open"), S, "saved", "S1")).toMatchObject({ kind: "locked", reread: true, fields: { start_date: expect.any(String) } });
    expect(planWriteFailure(c("sprint_not_planned"), S, "saved", "S1")).toMatchObject({ kind: "locked", reread: true, fields: { milestone: expect.any(String) } });
    expect(planWriteFailure(c("sprint_is_backlog"), S, "saved", "backlog").message).toContain("backlog sprint");
    expect(planWriteFailure(c("milestone_closed"), S, "created", "S1", "v0")).toMatchObject({ reloadMilestones: true, fields: { milestone: expect.any(String) } });
    expect(planWriteFailure(c("milestone_closed"), S, "created", "S1", "v0").message).toContain("Milestone v0 is closed");
    expect(planWriteFailure(c(null), S, "created", "S1")).toMatchObject({ kind: "exists", fields: { key: "Sprint S1 already exists." } });
  });
  it("tells a firewall block from a permission 403", () => {
    expect(planWriteFailure(new TaskForbiddenError("x", undefined, true), S, "created", "S1")).toMatchObject({ kind: "blocked" });
    expect(planWriteFailure(new TaskForbiddenError("x", undefined, true), S, "created", "S1").message).toContain("name or goal");
    expect(planWriteFailure(new TaskForbiddenError("x", undefined, true), M, "created", "v1").message).toContain("title or description");
    expect(planWriteFailure(new TaskForbiddenError("x", {}, false), M, "saved", "v1")).toMatchObject({ kind: "read_only" });
  });
  it("412 rereads; 404 milestone vs gone; lost answers are unknown", () => {
    expect(planWriteFailure(new TaskVersionConflictError("x", {}), M, "saved", "v1")).toMatchObject({ kind: "stale", reread: true });
    expect(planWriteFailure(new TaskNotFoundError("Milestone not found.", {}), S, "created", "S1")).toMatchObject({ kind: "invalid", reloadMilestones: true });
    expect(planWriteFailure(new TaskNotFoundError("Sprint not found.", {}), S, "saved", "S1")).toMatchObject({ kind: "gone" });
    expect(planWriteFailure(new TaskNetworkError(null), S, "created", "S1")).toMatchObject({ kind: "unknown" });
    expect(planWriteFailure(new ApiError(503, "x", {}), S, "created", "S1")).toMatchObject({ kind: "unknown" });
    expect(planWriteFailure(new ApiError(401, "x", {}), S, "created", "S1")).toMatchObject({ kind: "signed_out" });
  });
  it("422: bad dates, reserved key, field errors and an unknown field; never renders server text", () => {
    expect(planWriteFailure(new ApiError(422, "end_date must not be before start_date.", {}), S, "saved", "S1").fields).toEqual({ end_date: expect.any(String) });
    expect(planWriteFailure(new ApiError(422, "The keys 'backlog', 'none' and 'active' are reserved.", {}), S, "created", "none").fields).toEqual({ key: expect.stringContaining("reserved") });
    expect(planWriteFailure(new ApiError(422, "x", { errors: { json: { start_date: ["Not a valid date."] } } }), S, "created", "S1").fields).toEqual({ start_date: expect.any(String) });
    const unknown = planWriteFailure(new ApiError(422, "<b>srv</b>", { errors: { json: { velocity: ["Unknown field."] } } }), S, "created", "S1");
    expect(unknown.message).toContain("didn't accept a field");
    expect(unknown.message).not.toContain("velocity");
    expect(unknown.message).not.toContain("srv");
  });
  it("every message says what was not written", () => {
    for (const e of [new TaskConflictError("x", {}, "sprint_not_open"), new ApiError(422, "x", {}), new ApiError(418, "x", {})]) {
      expect(planWriteFailure(e, S, "saved", "S1").message).toContain("Nothing was saved.");
      expect(planWriteFailure(e, S, "saved", "S1").message).not.toMatch(/^Not saved:.*Nothing was saved/);
    }
  });
});

describe("milestone close", () => {
  const list = [sp({ key: "S1", state: "active" }), sp({ key: "S2", state: "planned" }), sp({ key: "S0", state: "closed" }), sp({ key: "S3", milestone: "v2" })];
  it("names the sprints in the way", () => {
    expect(blockingSprints("v1", list)).toEqual(["S1 (active)", "S2 (planned)"]);
    const o = milestoneStateFailure(new TaskConflictError("x", {}, "milestone_has_open_sprints"), "v1", "closed", blockingSprints("v1", list));
    expect(o).toEqual({ kind: "refused", message: expect.stringContaining("S1 (active), S2 (planned)") });
  });
  it("412 rereads, 403 is read-only, lost answers are unknown", () => {
    expect(milestoneStateFailure(new TaskVersionConflictError("x", {}), "v1", "closed", []).kind).toBe("reread");
    expect(milestoneStateFailure(new TaskForbiddenError("x", {}, false), "v1", "open", []).kind).toBe("read_only");
    expect(milestoneStateFailure(new TaskNetworkError(null), "v1", "closed", []).kind).toBe("unknown");
    expect(milestoneStateFailure(new TaskForbiddenError("x", undefined, true), "v1", "closed", []).message).toContain("firewall");
    expect(milestoneStateFailure(new Error("boom"), "v1", "closed", []).message).toBe("Not closed: unexpected error. Reload the page and check v1.");
  });
});

describe("choices and hints", () => {
  it("offers open milestones only", () => {
    expect(milestoneChoices([ms(), ms({ key: "v0", state: "closed" }), ms({ key: "v3", title: "Three", due_date: "2027-03-31" })])).toEqual([
      { value: "v1", label: "v1 – Launch" },
      { value: "v3", label: "v3 – Three (due 31 Mar 2027)" },
    ]);
  });
  it("explains the single active slot after a create", () => {
    expect(startHint({ key: "S4" }, [sp({ key: "S4" })])).toBe("S4 is planned.");
    expect(startHint({ key: "S4" }, [sp({ key: "S1", state: "active" }), sp({ key: "backlog", kind: "backlog", state: "active" })])).toContain(
      "S1 is active, and only one sprint can be active: close S1 before starting S4.",
    );
  });
});
