import { describe, expect, it, vi } from "vitest";

import type { Task } from "../api/types";
import { TaskConflictError, TaskVersionConflictError } from "../api/tasksWrite";
import { planMove, recoverFromMoveError, type MoveOp } from "./boardMoves";
import { finalStatus, mergeLoadedTasks, optimisticTask, runMoveOps, type MoveWriters } from "./boardRun";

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
