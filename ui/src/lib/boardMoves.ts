/**
 * Pure move planner for the Boards page (BOARDUI-6, `BOARDS_DEEPDIVE.md` §12,
 * `DECISIONS.md` 2026-11-15 H4/H5 and Q3).
 *
 * `planMove` maps (task, from column, to column, caller, now) to either an
 * ORDERED list of task writes or a refusal with a reason. `recoverFromMoveError`
 * maps a failed write to what the board should do next. Neither does any I/O:
 * the board (BOARDUI-7) runs the ops with the helpers in `api/tasksWrite.ts`.
 *
 * The rules it encodes:
 * - **H4** Dropping on Done calls `POST .../complete` with NO commit fields.
 *   The board never PATCHes a status. Moving a finished task (done or
 *   cancelled) back to an open column is a reopen: `POST .../status` with
 *   `reopen: true`. The server accepts the flag now and will require it (409
 *   `reopen_required` without it once BOARDUI-5 enforces it). A reopen asks
 *   the human to confirm first.
 * - **H5** A task with an `owner` belongs to an agent. Moving it asks
 *   "take over?" first, then releases the task (with `If-Match`) before the
 *   move. The prompt fires whenever `owner` is set, live lease or not, because
 *   `complete` is guarded on `owner` alone (an expired lease does not let a
 *   non-owner complete) and a human never becomes `owner` in v1.
 *   For an open target the release carries `reset_to: <target>`, so release and
 *   move are ONE write: the task can never be left released but not moved. For
 *   Done the release keeps the task in its current column (`reset_to: <from>`)
 *   and `complete` follows.
 * - **Q3** Columns run Created (todo), In progress, Blocked, Deferred, Done.
 *   Closed (superseded, cancelled, unknown) sits behind a toggle and is never a
 *   drop target.
 *
 * Server answers it plans for (approved 2026-11-16):
 * - Every write sends `If-Match`; a stale version returns 412, release included
 *   (BOARDS-PRE-6, c6216022).
 * - Release on a terminal task (done, superseded, cancelled) returns 409
 *   `already_complete` (3961c535). The planner never releases a finished task.
 * - On DynamoDB, losing a race to `/complete` returns 412, not 409 (BOARDS-PRE-7,
 *   a2a05b89). 412 and 409 both mean "reload" here, so neither is retried
 *   automatically.
 * - Release, `/status` and PATCH refuse a task held by another owner with 409
 *   `lease_not_held` (1db68968, 5d0a60ff); a release WITH `If-Match` is the
 *   take-over and is exempt. The board never sends `agent`: a human is never
 *   the owner, so it only sends `/status` on an ownerless or finished task,
 *   and takes a held task over through that exempt release.
 * - `reopen: true` on `/status`: run a `set_status` op as
 *   `setTaskStatus(slug, task, status, undefined, { reopen: op.reopen })`. The
 *   server accepts the flag (BOARDUI-5 step 1) and will require it on a reopen.
 *
 * Running a plan: send the ops in order and stop at the first failure. Each
 * write bumps the task `version`, so step N+1 MUST use the `Task` returned by
 * step N (its `version`), never the card's original copy, or it 412s against
 * your own first write. A failure after step 0 means earlier steps COMMITTED:
 * reload the task rather than restoring the pre-drag snapshot.
 *
 * Write gating via `isWriterUser` is cosmetic (`auth/session.ts`); the server
 * enforces, and a 403 is handled by `recoverFromMoveError`.
 */
import { ApiError } from "../api/client";
import type { Task, TaskStatus } from "../api/types";
import {
  TaskConflictError,
  TaskForbiddenError,
  TaskNetworkError,
  TaskNotFoundError,
  TaskVersionConflictError,
} from "../api/tasksWrite";
import { isWriterUser, type AuthUser } from "../auth/session";

import type { BoardColumnId } from "./epicBoard";

/** The open columns, in Q3 order. Each maps 1:1 to the status a drop sets. */
export const OPEN_BOARD_STATUSES = ["todo", "in_progress", "blocked", "deferred", "done"] as const;
export type OpenBoardStatus = (typeof OPEN_BOARD_STATUSES)[number];

/** One write. Run with `api/tasksWrite.ts`: `releaseTask`, `completeTask`, `setTaskStatus`. */
export type MoveOp =
  /** `releaseTask(slug, task, resetTo)`: clears `owner` and the lease, sets status `resetTo`. */
  | { kind: "release"; resetTo: OpenBoardStatus }
  /** `completeTask(slug, task, {})`: no commit fields (H4). */
  | { kind: "complete" }
  /** `setTaskStatus(slug, task, status, undefined, { reopen })`; `reopen` is true when moving a finished task back. */
  | { kind: "set_status"; status: Exclude<OpenBoardStatus, "done">; reopen: boolean };

/** Ask the human before running the ops. */
export type MoveConfirmation =
  | {
      kind: "take_over";
      /** The agent slug that holds the task. */
      holder: string;
      /** The lease expiry as sent by the server, or null when there is none. */
      leaseExpiresAt: string | null;
      /** True when the lease runs past `now` (or its expiry cannot be read). */
      leaseLive: boolean;
    }
  | { kind: "reopen"; fromStatus: TaskStatus };

/** Why a move is refused. Each comes with display copy in `message`. */
export type MoveRefusalReason =
  | "read_only" // the caller is not a writer
  | "stale_card" // `from` is not the task's current column: the board is out of date
  | "closed_target" // Closed is not a drop target
  | "superseded" // a superseded task stays closed; its replacement carries the work
  | "unknown_status" // a status this bundle does not know
  | "already_finished"; // a finished task dropped on Done (cancelled -> Done)

/**
 * What the page should do with a refusal, besides showing `message`:
 * `reload_board` re-fetches the board's tasks, `reload_page` reloads the page
 * (a newer bundle may know the status), `none` leaves everything as is.
 */
export type MoveRefusalAction = "reload_board" | "reload_page" | "none";

export type MovePlan =
  | { kind: "noop" }
  | { kind: "refuse"; reason: MoveRefusalReason; message: string; action: MoveRefusalAction }
  | { kind: "ops"; ops: MoveOp[]; confirm: MoveConfirmation | null };

export interface MoveCaller {
  user: AuthUser | null;
  /** True when auth is off (local dev): the local server accepts unauthenticated writes. */
  authDisabled: boolean;
}

export interface MoveInput {
  task: Pick<Task, "status" | "owner" | "lease_expires_at">;
  /** The column the card was dragged from. */
  from: BoardColumnId;
  /** The column it was dropped on (or picked in the "Move to…" menu). */
  to: BoardColumnId;
  caller: MoveCaller;
  /** Current time in ms since the epoch (`Date.now()`), passed in to keep this pure. */
  now: number;
}

const OPEN_SET: ReadonlySet<string> = new Set(OPEN_BOARD_STATUSES);
const KNOWN_STATUSES: ReadonlySet<string> = new Set([...OPEN_BOARD_STATUSES, "superseded", "cancelled"]);

/** The board column a task status sits in (the same rule as `bucketTasksByStatus`). */
export function columnForStatus(status: string): BoardColumnId {
  return OPEN_SET.has(status) ? (status as BoardColumnId) : "closed";
}

/**
 * True when `leaseExpiresAt` is after `now`. No expiry or an unreadable one
 * counts as live, so the take-over prompt never understates the claim.
 */
export function isLeaseLive(leaseExpiresAt: string | null, now: number): boolean {
  if (!leaseExpiresAt) return true;
  const expires = Date.parse(leaseExpiresAt);
  return Number.isNaN(expires) ? true : expires > now;
}

/** Plan a board move. Pure: same input, same plan. */
export function planMove({ task, from, to, caller, now }: MoveInput): MovePlan {
  if (!caller.authDisabled && !isWriterUser(caller.user)) {
    return refuse("read_only", "You can view this board but not move tasks.", "none");
  }
  const status = task.status as string;
  if (columnForStatus(status) !== from) {
    return refuse("stale_card", "This task changed since the board loaded. Reload the board and try again.", "reload_board");
  }
  if (from === to) return { kind: "noop" };
  if (to === "closed") {
    return refuse("closed_target", "Tasks can't be moved to Closed from the board.", "none");
  }
  if (!KNOWN_STATUSES.has(status)) {
    return refuse("unknown_status", "This task has a status the board doesn't recognise. Reload the page.", "reload_page");
  }
  if (status === "superseded") {
    return refuse("superseded", "This task was replaced by another task. Move that one instead.", "none");
  }

  const target = to as OpenBoardStatus;
  const finished = status === "done" || status === "cancelled";

  if (finished) {
    if (target === "done") {
      // cancelled -> Done: complete on a terminal task is a 409 already_complete.
      return refuse("already_finished", "This task was cancelled. Move it to another column first, then to Done.", "none");
    }
    // Never release a finished task: that is a 409 already_complete (3961c535).
    // That holds even if a legacy
    // `/status done` left an owner behind; the next move offers the take-over.
    return {
      kind: "ops",
      ops: [{ kind: "set_status", status: target, reopen: true }],
      confirm: { kind: "reopen", fromStatus: task.status },
    };
  }

  // From an open column.
  const confirm: MoveConfirmation | null = task.owner
    ? {
        kind: "take_over",
        holder: task.owner,
        leaseExpiresAt: task.lease_expires_at,
        leaseLive: isLeaseLive(task.lease_expires_at, now),
      }
    : null;

  if (target === "done") {
    const ops: MoveOp[] = task.owner
      ? [{ kind: "release", resetTo: status as OpenBoardStatus }, { kind: "complete" }]
      : [{ kind: "complete" }];
    return { kind: "ops", ops, confirm };
  }
  if (task.owner) {
    return { kind: "ops", ops: [{ kind: "release", resetTo: target }], confirm };
  }
  return { kind: "ops", ops: [{ kind: "set_status", status: target, reopen: false }], confirm: null };
}

function refuse(reason: MoveRefusalReason, message: string, action: MoveRefusalAction): MovePlan {
  return { kind: "refuse", reason, message, action };
}

/** Display copy for a confirmation. Every value is plain text: render it as React text nodes. */
export interface ConfirmationCopy {
  title: string;
  body: string;
  confirmLabel: string;
  cancelLabel: string;
  /** The holder as shown in `title`/`body` (cleaned by `displayHolder`), or null for a reopen. */
  holder: string | null;
}

/** What `displayHolder` returns when nothing printable is left. */
export const HOLDER_FALLBACK = "an agent";

/** Longest holder name shown in a confirmation, in code points, ellipsis included. */
export const HOLDER_DISPLAY_MAX = 64;

/**
 * An agent slug made safe to place inside a sentence. `owner` is free text
 * that any writer can set (up to 200 characters), so runs of whitespace
 * (newlines and tabs included) collapse to one space, then the remaining
 * control and format characters (bidi overrides such as U+202E, zero-width
 * characters, and blank-looking fillers: Hangul fillers U+115F, U+1160,
 * U+3164, U+FFA0 and the Braille blank U+2800) are removed, spaces collapse
 * again, and the result is cut to `HOLDER_DISPLAY_MAX` code points. An empty
 * result becomes `HOLDER_FALLBACK`. Whitespace is collapsed BEFORE the strip
 * because newline and tab are themselves Cc: stripping first would join words.
 */
export function displayHolder(holder: string): string {
  const cleaned = holder
    .replace(/\s+/gu, " ")
    .replace(/[\p{Cc}\p{Cf}\u115F\u1160\u3164\uFFA0\u2800]/gu, "")
    .replace(/ {2,}/g, " ")
    .trim();
  if (!cleaned) return HOLDER_FALLBACK;
  const chars = Array.from(cleaned);
  return chars.length > HOLDER_DISPLAY_MAX ? `${chars.slice(0, HOLDER_DISPLAY_MAX - 1).join("").trimEnd()}…` : cleaned;
}

/**
 * Copy for a `MoveConfirmation`. `toLabel` is the target column's label
 * (`BOARD_COLUMNS`), `formatTime` turns the server's ISO timestamp into local
 * display text, and `now` re-checks the lease at render time, because the
 * plan's `leaseLive` is a snapshot and a dialog can stay open past expiry.
 * `holder` is an unauthenticated agent slug, so it goes through
 * `displayHolder` before it reaches any string. Show it only as text.
 */
export function confirmationCopy(
  confirm: MoveConfirmation,
  toLabel: string,
  formatTime: (iso: string) => string,
  now: number,
): ConfirmationCopy {
  if (confirm.kind === "reopen") {
    const fromLabel = confirm.fromStatus === "cancelled" ? "cancelled" : "done";
    return {
      title: "Reopen this task?",
      body: `This task is ${fromLabel}. Moving it to ${toLabel} reopens it.`,
      confirmLabel: "Reopen",
      cancelLabel: "Cancel",
      holder: null,
    };
  }
  const holder = displayHolder(confirm.holder);
  // A real slug keeps its case (it is an identifier); the fallback is prose.
  const subject = holder === HOLDER_FALLBACK ? "An agent" : holder;
  const { leaseExpiresAt } = confirm;
  if (!isLeaseLive(leaseExpiresAt, now) && leaseExpiresAt) {
    return {
      title: "Move this task?",
      body: `${subject}'s lease ended at ${formatTime(leaseExpiresAt)}. Moving it removes the agent from the task.`,
      confirmLabel: "Move",
      cancelLabel: "Cancel",
      holder,
    };
  }
  const until = leaseExpiresAt && !Number.isNaN(Date.parse(leaseExpiresAt)) ? ` until ${formatTime(leaseExpiresAt)}` : "";
  return {
    title: `Take over from ${holder}?`,
    body: `${subject} is working on this task${until}. Moving it removes the agent from the task.`,
    confirmLabel: "Take over and move",
    cancelLabel: "Cancel",
    holder,
  };
}

/**
 * What the board does after a failed write.
 * - `reload`: re-read the task and show `message`. Never retried automatically.
 * - `remove`: the task is gone (404); drop the card.
 * - `read_only`: no write access to this project (a permission 403); show the
 *   board read-only.
 * - `retry`: the edge filter blocked the request (WAF 403). Not a permission
 *   verdict, so the board stays writable.
 * - `reconcile`: the outcome is unknown (network failure or 5xx): the write may
 *   have committed. Re-read the task before rolling anything back.
 * - `sign_in`: 401 after the transport's one silent refresh; the session is gone.
 * - `bug`: the client refused before sending (status 0, e.g. a bad version) or
 *   the server rejected the request as malformed (another 4xx, e.g. 422).
 *
 * `committed` is the ops of the plan that succeeded before this one failed.
 * When it holds a `release`, the take-over already happened, so a rollback to
 * the pre-drag snapshot would be wrong: a `retry` becomes a `reload` and the
 * message leads with what did happen. The only plan where a step can fail
 * after a release is release + complete, which is why the prefix names Done.
 */
export type MoveRecoveryAction = "reload" | "remove" | "read_only" | "retry" | "reconcile" | "sign_in" | "bug";

export interface MoveRecovery {
  action: MoveRecoveryAction;
  message: string;
}

export function recoverFromMoveError(error: unknown, committed: ReadonlyArray<MoveOp> = []): MoveRecovery {
  const tookOver = committed.some((op) => op.kind === "release");
  const done = tookOver ? "Taken over from the agent, but not moved to Done. " : "";
  if (error instanceof TaskVersionConflictError) {
    // 412: stale If-Match, including release and a lost /complete race on DynamoDB.
    return { action: "reload", message: `${done}Changed elsewhere — reloaded.` };
  }
  if (error instanceof TaskConflictError) {
    switch (error.code) {
      case "lease_not_held":
        return { action: "reload", message: `${done}${tookOver ? "Another agent" : "An agent"} picked this task up. Reloaded.` };
      case "already_complete":
        return { action: "reload", message: `${done}This task is already done. Reloaded.` };
      case "reopen_required":
        return { action: "reload", message: `${done}This task was moved to Done elsewhere. Reloaded.` };
      default:
        return { action: "reload", message: `${done}This task changed and the move was not made. Reloaded.` };
    }
  }
  if (error instanceof TaskForbiddenError) {
    if (error.blockedByEdge) {
      return tookOver
        ? { action: "reload", message: `${done}The move to Done was blocked before it reached the server. Reloaded.` }
        : {
            action: "retry",
            message: "The move was blocked before it reached the server. Try again. If it keeps happening, tell your admin.",
          };
    }
    return { action: "read_only", message: `${done}You can't change tasks in this project.` };
  }
  if (error instanceof TaskNotFoundError) {
    return { action: "remove", message: "This task was deleted." };
  }
  const unknown = tookOver
    ? "Taken over from the agent. Couldn't confirm the move to Done. Checking the task again."
    : "Couldn't confirm the move. Checking the task again.";
  if (error instanceof TaskNetworkError || (error instanceof ApiError && error.status >= 500)) {
    return { action: "reconcile", message: unknown };
  }
  if (error instanceof ApiError && error.status === 401) {
    // The transport already tried one silent refresh.
    return { action: "sign_in", message: `${done}Your session has ended. Sign in again to move tasks.` };
  }
  if (error instanceof ApiError && (error.status === 0 || (error.status >= 400 && error.status < 500))) {
    // Refused before sending, or rejected as malformed (e.g. 422): retrying sends the same thing.
    return { action: "bug", message: `${done}The move couldn't be made. Reload the page.` };
  }
  return { action: "reconcile", message: unknown };
}
