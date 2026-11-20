/**
 * The caller's one running timer (H9: one per person, deployment-wide), shared
 * by the header pill, the Boards cards and modal, and the My time page, so a
 * start or stop in one place shows everywhere at once (TIME-7).
 *
 * The state is read from `GET /me/timer` only: on mount of the pill, on its
 * slow poll, once per Boards refresh (task 027b57a5: once per refresh, never
 * per card) and after every board move, because moves start and stop timers
 * server-side (TIME-5). A start or stop sets it straight from the response.
 *
 * "off" is the quiet state. Most callers who hit it are fine:
 * - `not_person` (403): the account is not a `spec-humans` person. Agents always
 *   land here, and so does every human until the `spec-humans` backfill runs.
 * - `no_person` (401): nobody verified (auth off locally, `API_KEYS` mode).
 * - `unavailable` (404, or the edge blocked it): the server has no timer routes.
 * Nothing timer-related renders in "off" except an explanation on My time.
 *
 * The pure parts (`timerReducer`, `describeTimer`, `timerControlFor`, the
 * formatters) are exported for tests; the store is a tiny external store for
 * `useSyncExternalStore`.
 */
import { getMyTimer, isTimeError, type MyTimer, type TimeEntry } from "../api/timers";

export type TimerOffReason = "not_person" | "no_person" | "unavailable";

export type MyTimerState =
  | { phase: "idle" }
  | { phase: "off"; reason: TimerOffReason }
  | {
      phase: "ready";
      /** Your running entry, or null. */
      running: TimeEntry | null;
      /** A timer runs in a project you can no longer see (`running` is null). */
      hidden: boolean;
      /** The last refresh failed: this is what was read before it. */
      stale: boolean;
    };

export type TimerEvent =
  | { type: "loaded"; timer: MyTimer }
  | { type: "failed"; error: unknown }
  | { type: "started"; entry: TimeEntry }
  | { type: "stopped" }
  | { type: "reset" };

/** The next state for an event. Pure. */
export function timerReducer(prev: MyTimerState, event: TimerEvent): MyTimerState {
  switch (event.type) {
    case "reset":
      return { phase: "idle" };
    case "loaded":
      return {
        phase: "ready",
        running: event.timer.running,
        hidden: event.timer.running === null && event.timer.hidden === true,
        stale: false,
      };
    case "started":
      return { phase: "ready", running: event.entry, hidden: false, stale: false };
    case "stopped":
      return { phase: "ready", running: null, hidden: false, stale: false };
    case "failed": {
      const reason = offReasonFor(event.error);
      if (reason) return { phase: "off", reason };
      // A transient failure (network, 5xx): keep what we knew, marked stale.
      return prev.phase === "ready" ? { ...prev, stale: true } : prev;
    }
  }
}

/** The off reason a failed `GET /me/timer` means, or null for a transient failure. */
export function offReasonFor(error: unknown): TimerOffReason | null {
  if (isTimeError(error, "not_person")) return "not_person";
  if (isTimeError(error, "no_person")) return "no_person";
  if (isTimeError(error, "not_found", "blocked")) return "unavailable";
  return null;
}

/** True once the entry is shown ended at the 12-hour cap (it still holds your timer until stopped). */
export function isCapped(entry: TimeEntry): boolean {
  return entry.ended_at !== null;
}

/**
 * True when a failed timer WRITE means time tracking is off for the account
 * (not a person, or nobody signed in). A 404 or the edge's block on a project
 * route says nothing about the account (a lost membership, a WAF hit), so it
 * must never switch timers off everywhere.
 */
export function writeFailureTurnsOff(error: unknown): boolean {
  return isTimeError(error, "not_person", "no_person");
}

/** True when the entry is on this task in this project. */
export function isOnTask(entry: TimeEntry | null, slug: string, taskId: string): boolean {
  return entry !== null && entry.project === slug && entry.task_id === taskId;
}

// --- formatting ----------------------------------------------------------------

/**
 * A duration for people: "less than a minute", "12 min", "1 h 5 min", "3 h".
 * Minutes only, never seconds, so text that updates does not churn.
 */
export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms < 60_000) return "less than a minute";
  const totalMin = Math.floor(ms / 60_000);
  const h = Math.floor(totalMin / 60);
  const m = totalMin % 60;
  if (h === 0) return `${m} min`;
  return m === 0 ? `${h} h` : `${h} h ${m} min`;
}

/** Elapsed time of an entry at `now` (to its end when it has one). 0 for unreadable times. */
export function entryDurationMs(entry: Pick<TimeEntry, "started_at" | "ended_at">, now: number): number {
  const start = Date.parse(entry.started_at);
  const end = entry.ended_at === null ? now : Date.parse(entry.ended_at);
  if (Number.isNaN(start) || Number.isNaN(end)) return 0;
  return Math.max(0, end - start);
}

/** How an entry was made, in plain words. */
export function sourceLabel(source: string): string {
  switch (source) {
    case "manual":
      return "Timer";
    case "auto":
      return "Started when moved to In progress";
    case "edit":
      return "Added by hand";
    case "cap":
      return "Stopped at the 12-hour limit";
    default:
      return "Other";
  }
}

// --- controls --------------------------------------------------------------------

export type TimerControl =
  | { kind: "stop"; entry: TimeEntry; capped: boolean }
  | { kind: "start"; switchFromOther: boolean };

export interface TimerControlInput {
  state: MyTimerState;
  slug: string;
  task: { public_id: string; status: string };
  /** The caller may write on this project (cosmetic; the server decides). */
  canWrite: boolean;
  /** "card" offers Start only on in-progress cards; "modal" on any open task. */
  variant: "card" | "modal";
}

const FINISHED = new Set(["done", "superseded", "cancelled"]);

/**
 * What a card or the task modal shows for the caller's timer, or null for
 * nothing. Readers see nothing (they cannot start, and the per-entry stop needs
 * write; the header pill stops any timer). Finished tasks offer no start (the
 * server refuses them). Pure.
 */
export function timerControlFor({ state, slug, task, canWrite, variant }: TimerControlInput): TimerControl | null {
  if (state.phase !== "ready" || !canWrite) return null;
  if (state.running && isOnTask(state.running, slug, task.public_id)) {
    return { kind: "stop", entry: state.running, capped: isCapped(state.running) };
  }
  if (FINISHED.has(task.status)) return null;
  if (variant === "card" && task.status !== "in_progress") return null;
  return { kind: "start", switchFromOther: state.running !== null || state.hidden };
}

// --- store -------------------------------------------------------------------------

type Listener = () => void;

let state: MyTimerState = { phase: "idle" };
let owner: string | null = null;
/** Bumped when the signed-in person changes: nothing read or written for the previous one may land. */
let generation = 0;
/**
 * Bumped by every local change (a start, a stop, a fresh re-read). A
 * `GET /me/timer` answer is applied only if no change happened after it was
 * sent, so a read that left before a start or stop can never undo it.
 */
let epoch = 0;
let inFlight: Promise<void> | null = null;
const listeners = new Set<Listener>();

function emit(event: TimerEvent) {
  state = timerReducer(state, event);
  listeners.forEach((l) => l());
}

/** Identifies the signed-in person a write was started for; pass it back with the result. */
export type TimerWriteTicket = number;

export const myTimerStore = {
  getState(): MyTimerState {
    return state;
  },
  subscribe(listener: Listener): () => void {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  /**
   * Tie the state to a signed-in person (their `sub`). A different person, or
   * a sign-out (`null`), drops everything read for the previous one, so one
   * person's timer never shows to the next in the same tab.
   */
  bind(sub: string | null) {
    if (sub === owner) return;
    owner = sub;
    generation += 1;
    epoch += 1;
    inFlight = null;
    emit({ type: "reset" });
  },
  /**
   * Re-read `GET /me/timer`. Concurrent plain calls share one request. Pass
   * `{ fresh: true }` after a write or a board move: it never joins a request
   * that left before the change, and makes any such request's answer stale.
   */
  refresh(options: { fresh?: boolean } = {}): Promise<void> {
    if (options.fresh) {
      epoch += 1;
      inFlight = null;
    }
    if (inFlight) return inFlight;
    const gen = generation;
    const sent = epoch;
    const current = () => gen === generation && sent === epoch;
    const request = getMyTimer().then(
      (timer) => {
        if (current()) emit({ type: "loaded", timer });
      },
      (error: unknown) => {
        if (current()) emit({ type: "failed", error });
      },
    );
    inFlight = request;
    void request.finally(() => {
      if (inFlight === request) inFlight = null;
    });
    return request;
  },
  /** Call before a timer write; hand the ticket to `started`/`stopped`/`failed` with its result. */
  ticket(): TimerWriteTicket {
    return generation;
  },
  /** A start succeeded. Ignored if a different person signed in meanwhile. */
  started(entry: TimeEntry, ticket: TimerWriteTicket) {
    if (ticket !== generation) return;
    epoch += 1;
    inFlight = null;
    emit({ type: "started", entry });
  },
  /** A stop succeeded. Ignored if a different person signed in meanwhile. */
  stopped(ticket: TimerWriteTicket) {
    if (ticket !== generation) return;
    epoch += 1;
    inFlight = null;
    emit({ type: "stopped" });
  },
  /** Apply a failure from a timer write (only the "off" reasons change anything). */
  failed(error: unknown, ticket: TimerWriteTicket) {
    if (ticket !== generation) return;
    if (offReasonFor(error)) emit({ type: "failed", error });
  },
};
