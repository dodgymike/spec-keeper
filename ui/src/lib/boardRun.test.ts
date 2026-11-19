import { describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import type { Task } from "../api/types";
import { TaskConflictError, TaskForbiddenError, TaskNetworkError, TaskNotFoundError, TaskVersionConflictError } from "../api/tasksWrite";
import { planMove, recoverFromMoveError, type MoveOp } from "./boardMoves";
import { finalStatus, mergeLoadedTasks, optimisticTask, runMoveOps, type MoveWriters, settleFailedMove } from "./boardRun";

function task(over: Partial<Task> = {}): Task {
  return {
    public_id: "00000000-0000-4000-8000-000000000001", display_id: "T-1", key: "K-1", epic_key: null,
    title: "Task 1", description: null, status: "todo", priority: null, component: null, proof_cmd: null,
    status_note: null, section: "to_do", owner: null, lease_expires_at: null, position: 1, version: 3,
    tags: [], commits: [], notes: [], created_at: "2026-11-01T00:00:00Z", updated_at: "2026-11-01T00:00:00Z",
    completed_at: null, ...over,
  };
}

/** Writers that bump the version like the server does and record what they were sent. */
function fakeWriters(failAt?: { kind: MoveOp["kind"]; error: unknown }) {
  const calls: Array<{ kind: string; version: number; arg?: unknown }> = [];
  const step = (kind: MoveOp["kind"], t: { version: number }, patch: Partial<Task>, arg?: unknown) => {
    calls.push({ kind, version: t.version, arg });
    if (failAt?.kind === kind) return Promise.reject(failAt.error);
    return Promise.resolve(task({ ...(t as Task), ...patch, version: t.version + 1 }));
  };
  const writers: MoveWriters = {
    release: vi.fn((t, resetTo) => step("release", t, { status: resetTo, owner: null, lease_expires_at: null }, resetTo)),
    complete: vi.fn((t) => step("complete", t, { status: "done" })),
    setStatus: vi.fn((t, status, reopen) => step("set_status", t, { status }, { status, reopen })),
  };
  return { writers, calls };
}

describe("runMoveOps", () => {
  it("chains each returned version into the next write (no 412 against our own write)", async () => {
    const { writers, calls } = fakeWriters();
    const result = await runMoveOps(task({ owner: "agent-x", status: "in_progress" }), [
      { kind: "release", resetTo: "in_progress" },
      { kind: "complete" },
    ], writers);
    expect(calls.map((c) => [c.kind, c.version])).toEqual([["release", 3], ["complete", 4]]);
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.task.status).toBe("done");
      expect(result.task.version).toBe(5);
      expect(result.committed).toHaveLength(2);
    }
  });

  it("stops at the first failure and reports what committed", async () => {
    const error = new TaskConflictError("held", {}, "lease_not_held");
    const { writers, calls } = fakeWriters({ kind: "complete", error });
    const result = await runMoveOps(task({ owner: "a" }), [{ kind: "release", resetTo: "todo" }, { kind: "complete" }], writers);
    expect(result.ok).toBe(false);
    if (!result.ok) {
      expect(result.error).toBe(error);
      expect(result.committed).toEqual([{ kind: "release", resetTo: "todo" }]);
      // After a committed release the board re-reads instead of rolling back.
      expect(recoverFromMoveError(result.error, result.committed).action).toBe("reload");
    }
    expect(calls).toHaveLength(2);
  });

  it("a first-step 412 commits nothing", async () => {
    const { writers } = fakeWriters({ kind: "set_status", error: new TaskVersionConflictError("stale", {}) });
    const result = await runMoveOps(task(), [{ kind: "set_status", status: "blocked", reopen: false }], writers);
    expect(result.ok).toBe(false);
    if (!result.ok) {
      expect(result.committed).toEqual([]);
      expect(recoverFromMoveError(result.error).message).toBe("Changed elsewhere — reloaded.");
    }
  });

  it("passes reopen through for a reopen plan", async () => {
    const { writers, calls } = fakeWriters();
    const plan = planMove({
      task: task({ status: "done" }),
      from: "done",
      to: "todo",
      caller: { user: null, authDisabled: true },
      now: 0,
    });
    expect(plan.kind).toBe("ops");
    if (plan.kind !== "ops") return;
    await runMoveOps(task({ status: "done" }), plan.ops, writers);
    expect(calls).toEqual([{ kind: "set_status", version: 3, arg: { status: "todo", reopen: true } }]);
  });
});

describe("optimisticTask / finalStatus", () => {
  it("shows the final status and keeps the version the next write sends", () => {
    const t = task({ status: "todo" });
    expect(optimisticTask(t, [{ kind: "set_status", status: "blocked", reopen: false }])).toMatchObject({ status: "blocked", version: 3 });
    expect(finalStatus([])).toBeNull();
    expect(optimisticTask(t, [])).toBe(t);
  });

  it("clears owner and lease when the plan releases or completes", () => {
    const t = task({ status: "in_progress", owner: "agent-x", lease_expires_at: "2026-11-19T10:00:00Z" });
    expect(optimisticTask(t, [{ kind: "release", resetTo: "blocked" }])).toMatchObject({ status: "blocked", owner: null, lease_expires_at: null });
    expect(optimisticTask(t, [{ kind: "release", resetTo: "in_progress" }, { kind: "complete" }])).toMatchObject({ status: "done", owner: null });
  });
});

describe("mergeLoadedTasks", () => {
  it("keeps busy cards and newer local versions, takes everything else from the load", () => {
    const busyLocal = task({ public_id: "a", status: "done", version: 3 });
    const newerLocal = task({ public_id: "b", status: "blocked", version: 7 });
    const olderLocal = task({ public_id: "c", status: "todo", version: 1 });
    const gone = task({ public_id: "d" });
    const loaded = [
      task({ public_id: "a", status: "todo", version: 3 }),
      task({ public_id: "b", status: "todo", version: 6 }),
      task({ public_id: "c", status: "deferred", version: 2 }),
      task({ public_id: "e", title: "new" }),
    ];
    const merged = mergeLoadedTasks([busyLocal, newerLocal, olderLocal, gone], loaded, new Set(["a"]));
    expect(merged.map((t) => [t.public_id, t.status])).toEqual([
      ["a", "done"],
      ["b", "blocked"],
      ["c", "deferred"],
      ["e", "todo"],
    ]);
  });
});

describe("planMove + runMoveOps, each plan shape", () => {
  const caller = { user: null, authDisabled: true };
  const NOW = Date.parse("2026-11-19T12:00:00Z");

  async function run(t: Task, from: Parameters<typeof planMove>[0]["from"], to: Parameters<typeof planMove>[0]["to"], failAt?: Parameters<typeof fakeWriters>[0]) {
    const plan = planMove({ task: t, from, to, caller, now: NOW });
    if (plan.kind !== "ops") throw new Error(`expected ops, got ${plan.kind}`);
    const fw = fakeWriters(failAt);
    const result = await runMoveOps(t, plan.ops, fw.writers);
    return { plan, result, ...fw };
  }

  it("plain move: one set_status with reopen false", async () => {
    const { plan, result, calls } = await run(task({ status: "todo" }), "todo", "blocked");
    expect(plan.kind === "ops" && plan.confirm).toBeNull();
    expect(calls).toEqual([{ kind: "set_status", version: 3, arg: { status: "blocked", reopen: false } }]);
    expect(result.ok && result.task.status).toBe("blocked");
  });

  it("Done from an ownerless task: a single complete", async () => {
    const { calls, result } = await run(task({ status: "in_progress" }), "in_progress", "done");
    expect(calls.map((c) => c.kind)).toEqual(["complete"]);
    expect(result.ok && result.task.status).toBe("done");
  });

  it("take-over into an open column: ONE release carrying reset_to the target", async () => {
    const { plan, calls, result } = await run(task({ status: "in_progress", owner: "agent-x" }), "in_progress", "blocked");
    expect(plan.kind === "ops" && plan.confirm?.kind).toBe("take_over");
    expect(calls).toEqual([{ kind: "release", version: 3, arg: "blocked" }]);
    expect(result.ok && result.task).toMatchObject({ status: "blocked", owner: null });
  });

  it("take-over into Done: release resets to the CURRENT column, then complete carries release's version", async () => {
    const { calls, result } = await run(task({ status: "blocked", owner: "agent-x", version: 9 }), "blocked", "done");
    expect(calls).toEqual([
      { kind: "release", version: 9, arg: "blocked" },
      { kind: "complete", version: 10, arg: undefined },
    ]);
    expect(result.ok && result.task.version).toBe(11);
    expect(result.ok && result.committed.map((o) => o.kind)).toEqual(["release", "complete"]);
  });

  it("reopen from done and from cancelled: set_status with reopen true, version passed", async () => {
    for (const status of ["done", "cancelled"] as const) {
      const { plan, calls } = await run(task({ status, version: 5 }), status === "done" ? "done" : "closed", "deferred");
      expect(plan.kind === "ops" && plan.confirm).toEqual({ kind: "reopen", fromStatus: status });
      expect(calls).toEqual([{ kind: "set_status", version: 5, arg: { status: "deferred", reopen: true } }]);
    }
  });

  it("a failed complete after a committed release maps to reload with the Taken over prefix", async () => {
    for (const error of [new TaskVersionConflictError("stale", {}), new TaskConflictError("held", {}, "lease_not_held"), new TaskConflictError("x", {}, "already_complete")]) {
      const { result } = await run(task({ status: "todo", owner: "agent-x" }), "todo", "done", { kind: "complete", error });
      expect(result.ok).toBe(false);
      if (result.ok) continue;
      expect(result.committed).toEqual([{ kind: "release", resetTo: "todo" }]);
      const rec = recoverFromMoveError(result.error, result.committed);
      expect(rec.action).toBe("reload");
      expect(rec.message.startsWith("Taken over from the agent, but not moved to Done. ")).toBe(true);
    }
  });

  it("a failed single-release take-over commits nothing and carries no prefix", async () => {
    const { result } = await run(task({ status: "todo", owner: "agent-x" }), "todo", "blocked", {
      kind: "release",
      error: new TaskVersionConflictError("stale", {}),
    });
    expect(result.ok).toBe(false);
    if (!result.ok) {
      expect(result.committed).toEqual([]);
      expect(recoverFromMoveError(result.error, result.committed).message).toBe("Changed elsewhere — reloaded.");
    }
  });
});

describe("runMoveOps edge cases", () => {
  it("an empty plan returns the same task and commits nothing", async () => {
    const t = task();
    const { writers } = fakeWriters();
    const result = await runMoveOps(t, [], writers);
    expect(result).toEqual({ ok: true, task: t, committed: [] });
    expect(writers.release).not.toHaveBeenCalled();
  });

  it("a rejected first op never calls the later writers", async () => {
    const { writers } = fakeWriters({ kind: "release", error: new Error("boom") });
    const result = await runMoveOps(task({ owner: "a" }), [{ kind: "release", resetTo: "todo" }, { kind: "complete" }], writers);
    expect(result.ok).toBe(false);
    expect(writers.complete).not.toHaveBeenCalled();
  });

  it("a synchronous throw from a writer is caught as a failure", async () => {
    const { writers } = fakeWriters();
    writers.complete = vi.fn(() => {
      throw new Error("sync");
    });
    const result = await runMoveOps(task(), [{ kind: "complete" }], writers);
    expect(result.ok).toBe(false);
  });
});

describe("optimisticTask / finalStatus, more", () => {
  it("finalStatus reads the last op", () => {
    expect(finalStatus([{ kind: "complete" }])).toBe("done");
    expect(finalStatus([{ kind: "release", resetTo: "deferred" }])).toBe("deferred");
    expect(finalStatus([{ kind: "set_status", status: "blocked", reopen: true }])).toBe("blocked");
  });

  it("a plain set_status keeps owner and lease; no mutation of the input", () => {
    const t = task({ owner: "a", lease_expires_at: "2026-11-19T10:00:00Z" });
    const out = optimisticTask(t, [{ kind: "set_status", status: "blocked", reopen: false }]);
    expect(out).toMatchObject({ owner: "a", lease_expires_at: "2026-11-19T10:00:00Z", status: "blocked" });
    expect(t.status).toBe("todo");
  });

  it("a lone complete clears owner and lease", () => {
    expect(optimisticTask(task({ owner: "a", lease_expires_at: "x" }), [{ kind: "complete" }])).toMatchObject({ status: "done", owner: null, lease_expires_at: null });
  });
});

describe("mergeLoadedTasks, more", () => {
  it("equal versions take the load; load order wins; empty load empties the board", () => {
    const mine = task({ public_id: "a", title: "mine", version: 4 });
    const theirs = task({ public_id: "a", title: "theirs", version: 4 });
    expect(mergeLoadedTasks([mine], [theirs], new Set())[0].title).toBe("theirs");
    expect(mergeLoadedTasks([mine], [], new Set(["a"]))).toEqual([]);
  });

  it("a busy card that was deleted server-side is dropped; load order is kept", () => {
    const a = task({ public_id: "a" });
    const b = task({ public_id: "b" });
    const merged = mergeLoadedTasks([a, b], [task({ public_id: "b" }), task({ public_id: "c" })], new Set(["a"]));
    expect(merged.map((t) => t.public_id)).toEqual(["b", "c"]);
  });

  it("a busy card keeps the exact local object", () => {
    const mine = task({ public_id: "a", version: 1 });
    const merged = mergeLoadedTasks([mine], [task({ public_id: "a", version: 99 })], new Set(["a"]));
    expect(merged[0]).toBe(mine);
  });
});

describe("settleFailedMove (what the board does with the card after a failed move)", () => {
  const snapshot = task({ status: "in_progress", owner: "agent-x", lease_expires_at: "2026-11-19T10:00:00Z", version: 4 });
  const release: MoveOp = { kind: "release", resetTo: "in_progress" };
  const plain: MoveOp[] = [];
  const failures: Array<[string, unknown]> = [
    ["412", new TaskVersionConflictError("stale", {})],
    ["409 lease_not_held", new TaskConflictError("held", {}, "lease_not_held")],
    ["403 permission", new TaskForbiddenError("no", {}, false)],
    ["403 edge WAF", new TaskForbiddenError("waf", undefined, true)],
    ["401", new ApiError(401, "expired", {})],
    ["422", new ApiError(422, "bad", {})],
    ["network", new TaskNetworkError(new Error("offline"))],
    ["503", new ApiError(503, "down", {})],
  ];

  it.each(failures)("%s with nothing committed", (_label, error) => {
    const { action } = recoverFromMoveError(error, plain);
    const settle = settleFailedMove(snapshot, plain, action);
    if (action === "reload" || action === "reconcile") {
      // Server state may differ from the snapshot: re-read, falling back to the snapshot.
      expect(settle).toEqual({ kind: "reread", fallback: snapshot });
    } else {
      // A definite "no": put the pre-move card back.
      expect(["retry", "bug", "sign_in", "read_only"]).toContain(action);
      expect(settle).toEqual({ kind: "restore", task: snapshot });
    }
  });

  it("412, 409 and network failures re-read; 403/401/422 restore", () => {
    const action = (e: unknown) => settleFailedMove(snapshot, plain, recoverFromMoveError(e, plain).action).kind;
    expect(action(failures[0][1])).toBe("reread");
    expect(action(failures[1][1])).toBe("reread");
    expect(action(failures[2][1])).toBe("restore");
    expect(action(failures[3][1])).toBe("restore");
    expect(action(failures[4][1])).toBe("restore");
    expect(action(failures[5][1])).toBe("restore");
    expect(action(failures[6][1])).toBe("reread");
  });

  it.each(failures)("%s after a committed release: always re-read, never roll the take-over back", (_label, error) => {
    const { action } = recoverFromMoveError(error, [release]);
    const settle = settleFailedMove(snapshot, [release], action);
    expect(settle.kind).toBe("reread");
    if (settle.kind !== "reread") return;
    // If the re-read fails too, show the state after the release only: still in
    // its column, no owner. Not the snapshot (owner back) and not Done.
    expect(settle.fallback).toMatchObject({ status: "in_progress", owner: null, lease_expires_at: null });
  });

  it("404 removes the card, committed or not", () => {
    const gone = new TaskNotFoundError("gone", {});
    expect(settleFailedMove(snapshot, plain, recoverFromMoveError(gone, plain).action)).toEqual({ kind: "remove" });
    expect(settleFailedMove(snapshot, [release], recoverFromMoveError(gone, [release]).action)).toEqual({ kind: "remove" });
  });
});
