/**
 * The sprint board's pure logic (SPRINT-18; `SPRINTS_DEEPDIVE.md` §8: the
 * BOARDUI status board filtered to one sprint, a sprint picker, the sprint
 * header and Start). No React, no fetch.
 *
 * - {@link parseSprintParam}: `?sprint=` is used only when it is a plain key.
 * - {@link pickerGroups}: the picker's sections (current, planned, backlog, past).
 * - {@link sprintDates}: "16 Nov – 27 Nov 2026".
 * - {@link startOutcome}: a start's failure (or lost answer) as copy, decided
 *   by the sprint's state on a re-read, never by who did it
 *   (`AGENTS_API.md` → "Retrying a start").
 */
import { ApiError } from "../api/client";
import { BACKLOG_SPRINT, type Sprint } from "../api/sprints";
import { TaskConflictError, TaskForbiddenError, TaskNetworkError, TaskNotFoundError, TaskVersionConflictError } from "../api/tasksWrite";

export const SPRINT_PARAM = "sprint";

const KEY = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

/** Keywords the task filter takes that name no sprint the board can head (`active`, `none`). */
const FILTER_KEYWORDS = new Set(["active", "none"]);

/**
 * The `?sprint=` value as a sprint key, or null (absent, not a plain key, or
 * the filter keywords `active`/`none`: dropped from the URL). The board
 * heads ONE sprint, so it takes a key (or `backlog`), never a keyword.
 */
export function parseSprintParam(raw: string | null): string | null {
  return raw !== null && KEY.test(raw) && !FILTER_KEYWORDS.has(raw.toLowerCase()) ? raw : null;
}

export interface PickerGroups {
  /** The active (or closing) iteration: at most one, but tolerate more. */
  current: Sprint[];
  planned: Sprint[];
  backlog: Sprint | null;
  /** Closed and cancelled, most recent first. */
  past: Sprint[];
}

/** The picker's sections. The server orders by start date then key; past sprints read newest first. */
export function pickerGroups(sprints: ReadonlyArray<Sprint>): PickerGroups {
  const its = sprints.filter((s) => s.kind !== "backlog" && s.key !== BACKLOG_SPRINT);
  return {
    current: its.filter((s) => s.state === "active" || s.state === "closing"),
    planned: its.filter((s) => s.state === "planned"),
    backlog: sprints.find((s) => s.kind === "backlog" || s.key === BACKLOG_SPRINT) ?? null,
    past: its.filter((s) => s.state === "closed" || s.state === "cancelled").reverse(),
  };
}

function day(iso: string, withYear: boolean): string | null {
  const d = new Date(`${iso.slice(0, 10)}T00:00:00Z`);
  if (Number.isNaN(d.getTime())) return null;
  return d.toLocaleDateString("en-GB", { day: "numeric", month: "short", ...(withYear ? { year: "numeric" } : {}), timeZone: "UTC" });
}

/** "16 Nov – 27 Nov 2026" (the year once when both share it), or null without dates. */
export function sprintDates(sprint: Pick<Sprint, "start_date" | "end_date">): string | null {
  if (!sprint.start_date || !sprint.end_date) return null;
  const sameYear = sprint.start_date.slice(0, 4) === sprint.end_date.slice(0, 4);
  const a = day(sprint.start_date, !sameYear);
  const b = day(sprint.end_date, true);
  return a && b ? `${a} – ${b}` : null;
}

/** Plain words for a sprint state. */
export function stateLabel(state: string): string {
  switch (state) {
    case "planned":
      return "Planned";
    case "active":
      return "Active";
    case "closing":
      return "Closing";
    case "closed":
      return "Closed";
    case "cancelled":
      return "Cancelled";
    default:
      return state;
  }
}

/** Start is offered on a planned iteration only. */
export function canStart(sprint: Pick<Sprint, "kind" | "state">): boolean {
  return sprint.kind !== "backlog" && sprint.state === "planned";
}

export interface StartOutcome {
  /** `started`: the sprint is active now (this start, or an earlier one that landed). */
  kind: "started" | "refused" | "read_only" | "gone" | "unknown";
  message: string;
  /** The other sprint already active (`sprint_active_exists`), to link to. */
  activeSprint?: string;
  /** Re-read the sprint before deciding (412, `sprint_not_planned`, lost answer). */
  reread: boolean;
}

/**
 * A failed start, before any re-read. `reread` asks the page to GET the
 * sprint and call {@link startOutcomeAfterReread}.
 */
export function startFailure(err: unknown, key: string): StartOutcome {
  if (err instanceof TaskConflictError) {
    if (err.code === "sprint_active_exists") {
      const body = err.body as Record<string, unknown> | null;
      const other = typeof body?.active_sprint === "string" && KEY.test(body.active_sprint) ? body.active_sprint : undefined;
      // The active one is this sprint (an earlier start landed): decide by re-reading it.
      if (other === key) return { kind: "refused", message: "", reread: true };
      return {
        kind: "refused",
        message: other
          ? `Not started: ${other} is already active. Only one sprint can be active at a time.`
          : "Not started: another sprint is already active. Only one sprint can be active at a time.",
        activeSprint: other,
        reread: false,
      };
    }
    return { kind: "refused", message: "", reread: true };
  }
  if (err instanceof TaskVersionConflictError) return { kind: "refused", message: "", reread: true };
  if (err instanceof TaskForbiddenError && !err.blockedByEdge) {
    return { kind: "read_only", message: "Not started: you don't have write access to this project.", reread: false };
  }
  if (err instanceof TaskNotFoundError) {
    return { kind: "gone", message: `Not started: sprint ${key} no longer exists, or you can't see it.`, reread: false };
  }
  if (err instanceof TaskNetworkError || (err instanceof ApiError && err.status >= 500)) {
    return { kind: "unknown", message: "", reread: true };
  }
  if (err instanceof ApiError && err.status === 401) {
    return { kind: "refused", message: "Not started: your session ended. Sign in again.", reread: false };
  }
  return { kind: "refused", message: `Not started: the server refused this (HTTP ${err instanceof ApiError ? err.status || "no response" : "?"}).`, reread: false };
}

/** After a re-read: decide by the OUTCOME (the sprint's state now). `lost` = the start's answer never arrived. */
export function startOutcomeAfterReread(fresh: Sprint, lost: boolean): StartOutcome {
  const name = fresh.key;
  // The backlog is always "active" but is never started.
  if (fresh.kind === "backlog") return { kind: "refused", message: "Not started: the backlog is not a sprint you can start.", reread: false };
  if (fresh.state === "active" || fresh.state === "closing") {
    return { kind: "started", message: `${name} is the active sprint.`, reread: false };
  }
  if (fresh.state === "planned") {
    return {
      kind: "refused",
      message: lost
        ? `No response from the Spec Server, and ${name} is still planned. Start it again when you're ready.`
        : `Not started: ${name} changed since you loaded it. It has been reloaded: check it and start again.`,
      reread: false,
    };
  }
  return { kind: "refused", message: `Not started: ${name} is now ${stateLabel(fresh.state).toLowerCase()}.`, reread: false };
}
