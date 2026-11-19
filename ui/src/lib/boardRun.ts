/**
 * Running a board move plan (BOARDUI-7). `planMove` in `boardMoves.ts` decides
 * WHAT to send; this runs those ops in order and computes the optimistic card
 * the page shows while they run. No React, so vitest covers it in the node env.
 *
 * Rules (from `boardMoves.ts`, "Running a plan"):
 * - Send the ops in order; stop at the first failure.
 * - Each step uses the `Task` the previous step returned, so it sends the new
 *   `version` as `If-Match` and never 412s against our own first write.
 * - Report which ops COMMITTED before a failure: after a committed release the
 *   pre-drag snapshot is wrong, so the page re-reads the task instead.
 */
import type { Task, TaskStatus } from "../api/types";
import type { TaskRef } from "../api/tasksWrite";
import type { MoveOp, MoveRecoveryAction, OpenBoardStatus } from "./boardMoves";

/** The task writes a plan needs; the page passes the `tasksWrite.ts` helpers bound to its slug. */
export interface MoveWriters {
  release: (task: TaskRef, resetTo: OpenBoardStatus) => Promise<Task>;
  complete: (task: TaskRef) => Promise<Task>;
  setStatus: (task: TaskRef, status: TaskStatus, reopen: boolean) => Promise<Task>;
}

export type MoveRunResult =
  | { ok: true; task: Task; committed: MoveOp[] }
  | { ok: false; error: unknown; committed: MoveOp[] };

/** Run `ops` against `task` in order, chaining each returned version into the next write. */
export async function runMoveOps(task: Task, ops: ReadonlyArray<MoveOp>, writers: MoveWriters): Promise<MoveRunResult> {
  const committed: MoveOp[] = [];
  let current = task;
  for (const op of ops) {
    try {
      current = await runOp(current, op, writers);
    } catch (error) {
      return { ok: false, error, committed };
    }
    committed.push(op);
  }
  return { ok: true, task: current, committed };
}

function runOp(task: Task, op: MoveOp, writers: MoveWriters): Promise<Task> {
  switch (op.kind) {
    case "release":
      return writers.release(task, op.resetTo);
    case "complete":
      return writers.complete(task);
    case "set_status":
      return writers.setStatus(task, op.status, op.reopen);
  }
}

/** The status a plan ends in: the last op decides. */
export function finalStatus(ops: ReadonlyArray<MoveOp>): OpenBoardStatus | null {
  const last = ops[ops.length - 1];
  if (!last) return null;
  if (last.kind === "complete") return "done";
  if (last.kind === "release") return last.resetTo;
  return last.status;
}

/**
 * The card as the page shows it while `ops` run: the final status, and no
 * owner or lease when the plan releases or completes (both clear them). The
 * `version` is unchanged: it is still the version the next write must send.
 */
export function optimisticTask(task: Task, ops: ReadonlyArray<MoveOp>): Task {
  const status = finalStatus(ops);
  if (status === null) return task;
  const clears = ops.some((op) => op.kind === "release" || op.kind === "complete");
  return clears ? { ...task, status, owner: null, lease_expires_at: null } : { ...task, status };
}

/**
 * Merge a freshly loaded task list into the board's current one. A card with
 * a write in flight (`busy`) keeps its local copy, and so does any card whose
 * local `version` is NEWER than the loaded one (a background refresh that
 * started before our write landed). Everything else, including deletions and
 * new tasks, comes from `loaded`.
 */
export function mergeLoadedTasks(current: ReadonlyArray<Task>, loaded: ReadonlyArray<Task>, busy: ReadonlySet<string>): Task[] {
  const local = new Map(current.map((t) => [t.public_id, t]));
  return loaded.map((incoming) => {
    const mine = local.get(incoming.public_id);
    if (!mine) return incoming;
    if (busy.has(incoming.public_id) || mine.version > incoming.version) return mine;
    return incoming;
  });
}


/**
 * What the board does with a card after a move failed, given the recovery
 * action (`recoverFromMoveError`) and the ops that committed first:
 * - `remove`: the task is gone (404); drop the card.
 * - `restore`: nothing committed and the failure is a definite "no"
 *   (`retry`, `bug`, `sign_in`, `read_only`): put back the pre-move card.
 * - `reread`: re-read the task (`getTask`) because the server state is not the
 *   snapshot: it changed elsewhere (`reload`), the outcome is unknown
 *   (`reconcile`), or an earlier op committed. If the re-read fails (other
 *   than 404, which removes), show `fallback`: the snapshot when nothing
 *   committed, otherwise the state after the committed ops only (e.g. taken
 *   over but still in its column), never the full optimistic card.
 */
export type FailedMoveSettlement =
  | { kind: "remove" }
  | { kind: "restore"; task: Task }
  | { kind: "reread"; fallback: Task };

export function settleFailedMove(
  snapshot: Task,
  committed: ReadonlyArray<MoveOp>,
  action: MoveRecoveryAction,
): FailedMoveSettlement {
  if (action === "remove") return { kind: "remove" };
  if (action === "reload" || action === "reconcile" || committed.length > 0) {
    return { kind: "reread", fallback: committed.length > 0 ? optimisticTask(snapshot, committed) : snapshot };
  }
  return { kind: "restore", task: snapshot };
}
