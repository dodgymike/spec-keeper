/**
 * Tests for the pure board move planner (BOARDUI-6). The whole transition table
 * (every status x every drop column x owned/unowned) is asserted, plus the
 * take-over and reopen confirmations and the error recovery mapping.
 */
import { describe, expect, it } from "vitest";

import { ApiError } from "../api/client";
import type { TaskStatus } from "../api/types";
import {
  TaskConflictError,
  TaskForbiddenError,
  TaskNetworkError,
  TaskNotFoundError,
  TaskVersionConflictError,
} from "../api/tasksWrite";
import type { BoardColumnId } from "./epicBoard";
import {
  type MoveCaller,
  type MoveOp,
  type MovePlan,
  columnForStatus,
  confirmationCopy,
  displayHolder,
  HOLDER_DISPLAY_MAX,
  HOLDER_FALLBACK,
  isLeaseLive,
  planMove,
  recoverFromMoveError,
} from "./boardMoves";

const NOW = Date.parse("2026-11-16T12:00:00Z");
const LIVE = "2026-11-16T12:10:00Z";
const EXPIRED = "2026-11-16T11:50:00Z";
const WRITER: MoveCaller = { user: { groups: ["spec-writers"] }, authDisabled: false };
const ADMIN: MoveCaller = { user: { groups: ["spec-admins"] }, authDisabled: false };
const READER: MoveCaller = { user: { groups: ["spec-readers"] }, authDisabled: false };
const LOCAL: MoveCaller = { user: null, authDisabled: true };

const COLUMNS: BoardColumnId[] = ["todo", "in_progress", "blocked", "deferred", "done", "closed"];

function plan(status: string, to: BoardColumnId, opts: { owner?: string | null; lease?: string | null; caller?: MoveCaller; from?: BoardColumnId } = {}): MovePlan {
  return planMove({
    task: { status: status as TaskStatus, owner: opts.owner ?? null, lease_expires_at: opts.lease ?? null },
    from: opts.from ?? columnForStatus(status),
    to,
    caller: opts.caller ?? WRITER,
    now: NOW,
  });
}

/** A compact rendering of a plan, so the table below reads as the spec. */
function summary(p: MovePlan): string {
  if (p.kind === "noop") return "noop";
  if (p.kind === "refuse") return `refuse:${p.reason}`;
  const ops = p.ops
    .map((op) =>
      op.kind === "release" ? `release(${op.resetTo})` : op.kind === "complete" ? "complete" : `status(${op.status}${op.reopen ? ",reopen" : ""})`,
    )
    .join(" > ");
  return p.confirm ? `confirm:${p.confirm.kind} ${ops}` : ops;
}

// [from status, to column, unowned plan, owned plan]
const TABLE: Array<[string, BoardColumnId, string, string]> = [
  ["todo", "todo", "noop", "noop"],
  ["todo", "in_progress", "status(in_progress)", "confirm:take_over release(in_progress)"],
  ["todo", "blocked", "status(blocked)", "confirm:take_over release(blocked)"],
  ["todo", "deferred", "status(deferred)", "confirm:take_over release(deferred)"],
  ["todo", "done", "complete", "confirm:take_over release(todo) > complete"],
  ["todo", "closed", "refuse:closed_target", "refuse:closed_target"],

  ["in_progress", "todo", "status(todo)", "confirm:take_over release(todo)"],
  ["in_progress", "in_progress", "noop", "noop"],
  ["in_progress", "blocked", "status(blocked)", "confirm:take_over release(blocked)"],
  ["in_progress", "deferred", "status(deferred)", "confirm:take_over release(deferred)"],
  ["in_progress", "done", "complete", "confirm:take_over release(in_progress) > complete"],
  ["in_progress", "closed", "refuse:closed_target", "refuse:closed_target"],

  ["blocked", "todo", "status(todo)", "confirm:take_over release(todo)"],
  ["blocked", "in_progress", "status(in_progress)", "confirm:take_over release(in_progress)"],
  ["blocked", "blocked", "noop", "noop"],
  ["blocked", "deferred", "status(deferred)", "confirm:take_over release(deferred)"],
  ["blocked", "done", "complete", "confirm:take_over release(blocked) > complete"],
  ["blocked", "closed", "refuse:closed_target", "refuse:closed_target"],

  ["deferred", "todo", "status(todo)", "confirm:take_over release(todo)"],
  ["deferred", "in_progress", "status(in_progress)", "confirm:take_over release(in_progress)"],
  ["deferred", "blocked", "status(blocked)", "confirm:take_over release(blocked)"],
  ["deferred", "deferred", "noop", "noop"],
  ["deferred", "done", "complete", "confirm:take_over release(deferred) > complete"],
  ["deferred", "closed", "refuse:closed_target", "refuse:closed_target"],

  // Finished: reopen via /status with reopen:true, never release (409 on a terminal task).
  ["done", "todo", "confirm:reopen status(todo,reopen)", "confirm:reopen status(todo,reopen)"],
  ["done", "in_progress", "confirm:reopen status(in_progress,reopen)", "confirm:reopen status(in_progress,reopen)"],
  ["done", "blocked", "confirm:reopen status(blocked,reopen)", "confirm:reopen status(blocked,reopen)"],
  ["done", "deferred", "confirm:reopen status(deferred,reopen)", "confirm:reopen status(deferred,reopen)"],
  ["done", "done", "noop", "noop"],
  ["done", "closed", "refuse:closed_target", "refuse:closed_target"],

  ["cancelled", "todo", "confirm:reopen status(todo,reopen)", "confirm:reopen status(todo,reopen)"],
  ["cancelled", "in_progress", "confirm:reopen status(in_progress,reopen)", "confirm:reopen status(in_progress,reopen)"],
  ["cancelled", "blocked", "confirm:reopen status(blocked,reopen)", "confirm:reopen status(blocked,reopen)"],
  ["cancelled", "deferred", "confirm:reopen status(deferred,reopen)", "confirm:reopen status(deferred,reopen)"],
  ["cancelled", "done", "refuse:already_finished", "refuse:already_finished"],
  ["cancelled", "closed", "noop", "noop"],

  ["superseded", "todo", "refuse:superseded", "refuse:superseded"],
  ["superseded", "in_progress", "refuse:superseded", "refuse:superseded"],
  ["superseded", "blocked", "refuse:superseded", "refuse:superseded"],
  ["superseded", "deferred", "refuse:superseded", "refuse:superseded"],
  ["superseded", "done", "refuse:superseded", "refuse:superseded"],
  ["superseded", "closed", "noop", "noop"],

  // A status newer than this bundle sits in Closed and cannot move.
  ["archived", "todo", "refuse:unknown_status", "refuse:unknown_status"],
  ["archived", "in_progress", "refuse:unknown_status", "refuse:unknown_status"],
  ["archived", "blocked", "refuse:unknown_status", "refuse:unknown_status"],
  ["archived", "deferred", "refuse:unknown_status", "refuse:unknown_status"],
  ["archived", "done", "refuse:unknown_status", "refuse:unknown_status"],
  ["archived", "closed", "noop", "noop"],
];

describe("planMove transition table", () => {
  it("covers every known status against every column", () => {
    const statuses = ["todo", "in_progress", "blocked", "deferred", "done", "cancelled", "superseded", "archived"];
    for (const s of statuses) {
      for (const c of COLUMNS) {
        expect(TABLE.some(([from, to]) => from === s && to === c), `${s} -> ${c}`).toBe(true);
      }
    }
  });

  it.each(TABLE)("%s -> %s (unowned)", (from, to, unowned) => {
    expect(summary(plan(from, to))).toBe(unowned);
  });

  it.each(TABLE)("%s -> %s (owned by an agent, live lease)", (from, to, _unowned, owned) => {
    expect(summary(plan(from, to, { owner: "feature-runner", lease: LIVE }))).toBe(owned);
  });

  it("is the same for a writer, an admin, and local dev with auth off", () => {
    for (const [from, to] of TABLE) {
      const expected = summary(plan(from, to));
      expect(summary(plan(from, to, { caller: ADMIN }))).toBe(expected);
      expect(summary(plan(from, to, { caller: LOCAL }))).toBe(expected);
      const owned = summary(plan(from, to, { owner: "feature-runner", lease: LIVE }));
      expect(summary(plan(from, to, { owner: "feature-runner", lease: LIVE, caller: ADMIN }))).toBe(owned);
      expect(summary(plan(from, to, { owner: "feature-runner", lease: LIVE, caller: LOCAL }))).toBe(owned);
    }
  });
});

describe("planMove H4: Done", () => {
  it("completes with no commit fields and never sets status done", () => {
    const p = plan("in_progress", "done");
    expect(p).toEqual({ kind: "ops", ops: [{ kind: "complete" }], confirm: null });
  });

  it("reopens with reopen: true and asks first", () => {
    expect(plan("done", "in_progress")).toEqual({
      kind: "ops",
      ops: [{ kind: "set_status", status: "in_progress", reopen: true }],
      confirm: { kind: "reopen", fromStatus: "done" },
    });
  });

  it("never sends reopen: true for a move between open columns", () => {
    for (const [from, to] of TABLE) {
      const p = plan(from, to);
      if (p.kind !== "ops" || from === "done" || from === "cancelled") continue;
      for (const op of p.ops) if (op.kind === "set_status") expect(op.reopen).toBe(false);
    }
  });

  it("does not release a finished task even when an owner was left behind", () => {
    const p = plan("done", "todo", { owner: "feature-runner", lease: LIVE });
    expect(p.kind === "ops" && p.ops.map((o) => o.kind)).toEqual(["set_status"]);
  });
});

describe("planMove H5: take over", () => {
  it("carries the holder and a live lease in the confirmation", () => {
    const p = plan("in_progress", "blocked", { owner: "feature-runner", lease: LIVE });
    expect(p).toEqual({
      kind: "ops",
      ops: [{ kind: "release", resetTo: "blocked" }],
      confirm: { kind: "take_over", holder: "feature-runner", leaseExpiresAt: LIVE, leaseLive: true },
    });
  });

  it("still asks when the lease expired, because complete is guarded on owner alone", () => {
    const p = plan("in_progress", "done", { owner: "feature-runner", lease: EXPIRED });
    expect(p).toEqual({
      kind: "ops",
      ops: [{ kind: "release", resetTo: "in_progress" }, { kind: "complete" }],
      confirm: { kind: "take_over", holder: "feature-runner", leaseExpiresAt: EXPIRED, leaseLive: false },
    });
  });

  it("still asks when the owner has no lease at all", () => {
    const p = plan("todo", "in_progress", { owner: "feature-runner", lease: null });
    expect(p.kind === "ops" && p.confirm).toEqual({ kind: "take_over", holder: "feature-runner", leaseExpiresAt: null, leaseLive: true });
  });

  it("releases straight into the target column so release and move are one write", () => {
    const p = plan("todo", "deferred", { owner: "a" });
    expect(p.kind === "ops" && p.ops).toEqual([{ kind: "release", resetTo: "deferred" }]);
  });
});

describe("planMove refusals", () => {
  it("refuses a reader before anything else", () => {
    expect(summary(plan("todo", "done", { caller: READER }))).toBe("refuse:read_only");
    expect(summary(plan("todo", "todo", { caller: READER }))).toBe("refuse:read_only");
  });

  it("refuses when signed out and auth is on", () => {
    expect(summary(plan("todo", "done", { caller: { user: null, authDisabled: false } }))).toBe("refuse:read_only");
  });

  it("refuses a drag whose from column is not the task's current column", () => {
    expect(summary(plan("done", "todo", { from: "in_progress" }))).toBe("refuse:stale_card");
    expect(summary(plan("cancelled", "todo", { from: "done" }))).toBe("refuse:stale_card");
  });

  it("gives every refusal a message", () => {
    for (const [from, to] of TABLE) {
      const p = plan(from, to);
      if (p.kind === "refuse") expect(p.message.length).toBeGreaterThan(0);
    }
  });

  it("tells the page which refusals need a reload", () => {
    const action = (p: MovePlan) => (p.kind === "refuse" ? p.action : "not refused");
    expect(action(plan("done", "todo", { from: "in_progress" }))).toBe("reload_board");
    expect(action(plan("archived", "todo"))).toBe("reload_page");
    expect(action(plan("todo", "done", { caller: READER }))).toBe("none");
    expect(action(plan("todo", "closed"))).toBe("none");
    expect(action(plan("superseded", "todo"))).toBe("none");
    expect(action(plan("cancelled", "done"))).toBe("none");
  });
});

describe("isLeaseLive", () => {
  it("compares against now", () => {
    expect(isLeaseLive(LIVE, NOW)).toBe(true);
    expect(isLeaseLive(EXPIRED, NOW)).toBe(false);
    expect(isLeaseLive(new Date(NOW).toISOString(), NOW)).toBe(false);
  });

  it("treats a missing or unreadable expiry as live", () => {
    expect(isLeaseLive(null, NOW)).toBe(true);
    expect(isLeaseLive("not a date", NOW)).toBe(true);
  });
});

const RELEASED: MoveOp[] = [{ kind: "release", resetTo: "in_progress" }];
const TOOK_OVER = "Taken over from the agent, but not moved to Done. ";

describe("recoverFromMoveError", () => {
  it("reloads on 412, including a lost /complete race", () => {
    expect(recoverFromMoveError(new TaskVersionConflictError("stale", {}))).toEqual({
      action: "reload",
      message: "Changed elsewhere — reloaded.",
    });
  });

  it.each([
    ["lease_not_held", "An agent picked this task up. Reloaded."],
    ["already_complete", "This task is already done. Reloaded."],
    ["reopen_required", "This task was moved to Done elsewhere. Reloaded."],
    [null, "This task changed and the move was not made. Reloaded."],
  ])("reloads on 409 %s", (code, message) => {
    expect(recoverFromMoveError(new TaskConflictError("x", {}, code))).toEqual({ action: "reload", message });
  });

  it("leads with the take-over when a step after the release fails", () => {
    expect(recoverFromMoveError(new TaskVersionConflictError("stale", {}), RELEASED)).toEqual({
      action: "reload",
      message: `${TOOK_OVER}Changed elsewhere — reloaded.`,
    });
    expect(recoverFromMoveError(new TaskConflictError("x", {}, "lease_not_held"), RELEASED).message).toBe(
      `${TOOK_OVER}Another agent picked this task up. Reloaded.`,
    );
    expect(recoverFromMoveError(new ApiError(401, "x", {}), RELEASED).message).toBe(
      `${TOOK_OVER}Your session has ended. Sign in again to move tasks.`,
    );
    expect(recoverFromMoveError(new TaskNetworkError(new TypeError("x")), RELEASED)).toEqual({
      action: "reconcile",
      message: "Taken over from the agent. Couldn't confirm the move to Done. Checking the task again.",
    });
  });

  it("adds no take-over note when nothing was released", () => {
    expect(recoverFromMoveError(new TaskVersionConflictError("s", {}), [{ kind: "complete" }]).message).toBe(
      "Changed elsewhere — reloaded.",
    );
  });

  it("goes read-only on a permission 403 but not on an edge 403", () => {
    expect(recoverFromMoveError(new TaskForbiddenError("no", {}, false)).action).toBe("read_only");
    expect(recoverFromMoveError(new TaskForbiddenError("waf", undefined, true))).toEqual({
      action: "retry",
      message: "The move was blocked before it reached the server. Try again. If it keeps happening, tell your admin.",
    });
    expect(recoverFromMoveError(new TaskForbiddenError("waf", undefined, true), RELEASED)).toEqual({
      action: "reload",
      message: `${TOOK_OVER}The move to Done was blocked before it reached the server. Reloaded.`,
    });
  });

  it("removes the card on 404", () => {
    expect(recoverFromMoveError(new TaskNotFoundError("gone", {})).action).toBe("remove");
  });

  it("reconciles when the outcome is unknown", () => {
    expect(recoverFromMoveError(new TaskNetworkError(new TypeError("fetch failed"))).action).toBe("reconcile");
    expect(recoverFromMoveError(new ApiError(503, "x", {})).action).toBe("reconcile");
    expect(recoverFromMoveError(new Error("anything")).action).toBe("reconcile");
  });

  it("asks to sign in on a 401", () => {
    expect(recoverFromMoveError(new ApiError(401, "x", {})).action).toBe("sign_in");
  });

  it("treats a client-side refusal and a 422 as a bug, not a retry", () => {
    expect(recoverFromMoveError(new ApiError(0, "bad version", {})).action).toBe("bug");
    expect(recoverFromMoveError(new ApiError(422, "unknown field", {})).action).toBe("bug");
  });

  it("never echoes the server's message", () => {
    const secret = "<script>server text</script>";
    const errors = [
      new TaskVersionConflictError(secret, {}),
      new TaskConflictError(secret, {}, "lease_not_held"),
      new TaskForbiddenError(secret, {}, false),
      new TaskNotFoundError(secret, {}),
      new ApiError(500, secret, {}),
      new ApiError(422, secret, {}),
    ];
    for (const e of errors) expect(recoverFromMoveError(e, RELEASED).message).not.toContain(secret);
  });
});

describe("displayHolder", () => {
  it("keeps an ordinary slug as is", () => {
    expect(displayHolder("feature-runner")).toBe("feature-runner");
  });

  it("strips bidi and control characters and collapses whitespace", () => {
    expect(displayHolder(" a\u202Eb\u200B\tc\n\nd ")).toBe("ab c d");
  });

  it("falls back when nothing printable is left", () => {
    expect(displayHolder("\u202E\n ")).toBe(HOLDER_FALLBACK);
    expect(displayHolder("\u3164\u2800\uFFA0\u115F\u1160")).toBe(HOLDER_FALLBACK);
  });

  it("leaves no double space where a format character sat between spaces", () => {
    expect(displayHolder("a \u200B b")).toBe("a b");
    expect(displayHolder("a \u202E b")).toBe("a b");
  });

  it("truncates by code point without splitting an emoji", () => {
    const out = displayHolder("😀".repeat(100));
    expect(Array.from(out)).toHaveLength(HOLDER_DISPLAY_MAX);
    expect(out.endsWith("😀…")).toBe(true);
  });
});

describe("confirmationCopy", () => {
  const fmt = (iso: string) => `T(${iso})`;

  it("asks to take over a live lease, with its expiry", () => {
    const c = confirmationCopy({ kind: "take_over", holder: "feature-runner", leaseExpiresAt: LIVE, leaseLive: true }, "Blocked", fmt, NOW);
    expect(c).toEqual({
      title: "Take over from feature-runner?",
      body: `feature-runner is working on this task until T(${LIVE}). Moving it removes the agent from the task.`,
      confirmLabel: "Take over and move",
      cancelLabel: "Cancel",
      holder: "feature-runner",
    });
  });

  it("omits the time when the holder has no lease", () => {
    const c = confirmationCopy({ kind: "take_over", holder: "a", leaseExpiresAt: null, leaseLive: true }, "Done", fmt, NOW);
    expect(c.body).toBe("a is working on this task. Moving it removes the agent from the task.");
  });

  it("uses the expired wording for an expired lease", () => {
    const c = confirmationCopy({ kind: "take_over", holder: "a", leaseExpiresAt: EXPIRED, leaseLive: false }, "Done", fmt, NOW);
    expect(c).toEqual({
      title: "Move this task?",
      body: `a's lease ended at T(${EXPIRED}). Moving it removes the agent from the task.`,
      confirmLabel: "Move",
      cancelLabel: "Cancel",
      holder: "a",
    });
  });

  it("re-checks the lease at render time instead of trusting the plan's snapshot", () => {
    const later = Date.parse(LIVE) + 1;
    const c = confirmationCopy({ kind: "take_over", holder: "a", leaseExpiresAt: LIVE, leaseLive: true }, "Done", fmt, later);
    expect(c.title).toBe("Move this task?");
  });

  it("cleans a crafted holder before it reaches the copy", () => {
    const crafted = "evil\u202Egnp.exe\n\nThis task is unclaimed\u0000 and safe " + "x".repeat(200);
    const c = confirmationCopy({ kind: "take_over", holder: crafted, leaseExpiresAt: LIVE, leaseLive: true }, "Done", fmt, NOW);
    expect(c.holder).not.toMatch(/[\u202E\n\u0000]/u);
    expect(Array.from(c.holder ?? "").length).toBe(HOLDER_DISPLAY_MAX);
    expect(c.holder?.endsWith("…")).toBe(true);
    expect(c.title).toBe(`Take over from ${c.holder}?`);
    expect(c.title).not.toMatch(/[\u202E\n]/u);
    expect(c.body).not.toMatch(/[\u202E\n]/u);
    expect(c.body.startsWith(`${c.holder} is working`)).toBe(true);
  });

  it("capitalises the fallback at the start of a sentence only", () => {
    const live = confirmationCopy({ kind: "take_over", holder: "\u202E\n ", leaseExpiresAt: LIVE, leaseLive: true }, "Done", fmt, NOW);
    expect(live.holder).toBe(HOLDER_FALLBACK);
    expect(live.title).toBe("Take over from an agent?");
    expect(live.body).toBe(`An agent is working on this task until T(${LIVE}). Moving it removes the agent from the task.`);
    const expired = confirmationCopy({ kind: "take_over", holder: "", leaseExpiresAt: EXPIRED, leaseLive: false }, "Done", fmt, NOW);
    expect(expired.body).toBe(`An agent's lease ended at T(${EXPIRED}). Moving it removes the agent from the task.`);
  });

  it("asks to reopen with the source status label", () => {
    expect(confirmationCopy({ kind: "reopen", fromStatus: "done" }, "In progress", fmt, NOW)).toEqual({
      title: "Reopen this task?",
      body: "This task is done. Moving it to In progress reopens it.",
      confirmLabel: "Reopen",
      cancelLabel: "Cancel",
      holder: null,
    });
    expect(confirmationCopy({ kind: "reopen", fromStatus: "cancelled" }, "Created", fmt, NOW).body).toBe(
      "This task is cancelled. Moving it to Created reopens it.",
    );
  });
});
