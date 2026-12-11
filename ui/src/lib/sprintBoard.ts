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
import { BACKLOG_LABEL } from "./sprintChoice";
import { TaskConflictError, TaskForbiddenError, TaskNetworkError, TaskNotFoundError, TaskVersionConflictError } from "../api/tasksWrite";

export const SPRINT_PARAM = "sprint";

const KEY = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

/** A plain sprint key (the server's `KEY_RE`), safe to echo in copy or re-send as a target. */
export function isSprintKey(value: unknown): value is string {
  return typeof value === "string" && KEY.test(value);
}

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

/**
 * `?sprint=*`: the explicit "All tasks" board (BOARDUI-15). With no `?sprint=` the board opens the active
 * sprint, so All tasks needs a URL value of its own. `*` can never be a sprint key (keys start with a letter
 * or digit), unlike `all`, which a project may create. Not a key: {@link parseSprintParam} still says null.
 */
export const ALL_SPRINTS = "*";

/**
 * The sprint a board with no `?sprint=` opens (BOARDUI-15): the project's one active iteration, else null (all
 * tasks). The backlog is always active and is never picked; `closing` is winding down and is not picked; two
 * active iterations (the server allows one) is ambiguous, so none.
 */
export function pickDefaultSprint(sprints: ReadonlyArray<Pick<Sprint, "key" | "kind" | "state">>): string | null {
  const active = sprints.filter((s) => s.kind === "iteration" && s.state === "active" && s.key !== BACKLOG_SPRINT);
  return active.length === 1 && parseSprintParam(active[0].key) === active[0].key ? active[0].key : null;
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

// --- close (SPRINT-9 server; SPRINT-18 board) --------------------------------

/** Close is offered on an iteration that is active, or stuck in `closing` (a resumable close). */
export function canClose(sprint: Pick<Sprint, "kind" | "state">): boolean {
  return sprint.kind !== "backlog" && (sprint.state === "active" || sprint.state === "closing");
}

export interface CloseTarget {
  /** A sprint key or `backlog`. */
  value: string;
  label: string;
}

/**
 * Where a close can send unfinished work: the other PLANNED sprints (the
 * closing sprint's milestone first), then the backlog. `preselect` is the
 * server's own default when it has one (the ONE other planned sprint of the
 * same milestone), else "" (the user must choose).
 */
export function closeTargets(sprint: Pick<Sprint, "key" | "milestone">, sprints: ReadonlyArray<Sprint>): { targets: CloseTarget[]; preselect: string } {
  const planned = sprints.filter((s) => s.kind !== "backlog" && s.state === "planned" && s.key !== sprint.key);
  const same = planned.filter((s) => s.milestone !== null && s.milestone === sprint.milestone);
  const other = planned.filter((s) => !same.includes(s));
  const targets: CloseTarget[] = [
    ...[...same, ...other].map((s) => ({ value: s.key, label: `${s.key} – ${s.name} (planned${s.milestone ? `, milestone ${s.milestone}` : ""})` })),
    { value: BACKLOG_SPRINT, label: BACKLOG_LABEL },
  ];
  return { targets, preselect: same.length === 1 ? same[0].key : "" };
}

/**
 * True when closing `sprint` into `target` leaves its milestone: Backlog, or a
 * sprint of another milestone (an unknown milestone on either side counts as
 * different, as on the server). The close then sends `confirm_cross_milestone`.
 * A target missing from the list (or a list not loaded) is NOT cross-milestone:
 * fail closed, no confirmation is sent and the server's 409 drives the picker.
 */
export function isCrossMilestone(sprint: Pick<Sprint, "milestone">, target: string, sprints: ReadonlyArray<Sprint>): boolean {
  if (target === BACKLOG_SPRINT) return true;
  const t = sprints.find((s) => s.key === target);
  return t !== undefined && (t.kind === "backlog" || sprint.milestone === null || t.milestone === null || t.milestone !== sprint.milestone);
}

/** The line shown before a close that leaves the milestone, or null when it does not. */
export function crossMilestoneNote(sprint: Pick<Sprint, "milestone">, target: string, sprints: ReadonlyArray<Sprint>): string | null {
  if (!isCrossMilestone(sprint, target, sprints)) return null;
  const from = sprint.milestone ? `milestone ${sprint.milestone}` : "its milestone";
  if (target === BACKLOG_SPRINT) return `Leaves ${from}: tasks go to Backlog.`;
  const t = sprints.find((s) => s.key === target);
  if (t === undefined || t.kind === "backlog") return `Leaves ${from}: tasks go to Backlog.`;
  return `Leaves ${from}: ${t.key} is in ${t.milestone ? `milestone ${t.milestone}` : "no milestone"}.`;
}

/**
 * THE decision to send `confirm_cross_milestone`, and the line that must be visible first: one object, so
 * `confirm === (note !== null)` by construction. `chosen` is the target the click will send (undefined: none).
 */
export function closeConfirmation(
  sprint: Pick<Sprint, "milestone">,
  chosen: string | undefined,
  sprints: ReadonlyArray<Sprint>,
): { confirm: boolean; note: string | null } {
  const note = chosen === undefined ? null : crossMilestoneNote(sprint, chosen, sprints);
  return { confirm: note !== null, note };
}

/** The trailing arguments of the header's `onClose` after the sprint: target, then (via the caller) progress, then confirm. */
export function closeCallArgs(
  chosen: string | undefined,
  confirmation: { confirm: boolean },
  progress: (text: string) => void,
): [string | undefined, (text: string) => void, boolean] {
  return [chosen, progress, confirmation.confirm];
}

/** Plain-word count: "1 task", "7 tasks". */
export function tasks(n: number): string {
  return `${n} ${n === 1 ? "task" : "tasks"}`;
}

export interface CloseOutcome {
  kind: "closed" | "need_target" | "refused" | "read_only" | "gone" | "unknown";
  message: string;
  /** The target a close already in progress is using (`close_in_progress`): offer to finish with it. */
  recordedTarget?: string;
  /** Re-read the sprint and decide by its state. */
  reread: boolean;
  /** Reload the sprint list (a target closed meanwhile, or another refusal about the list). */
  reloadList?: boolean;
}

function bodyCode(err: ApiError): string | null {
  const c = typeof err.body === "object" && err.body !== null ? (err.body as Record<string, unknown>).code : null;
  return typeof c === "string" ? c : null;
}

/** A target in copy: "Backlog" for the backlog, else the key; "That sprint" when there is none. */
function targetName(target: string | null | undefined): string {
  return !isSprintKey(target) ? "That sprint" : target === BACKLOG_SPRINT ? "Backlog" : target;
}

/**
 * A failed close request, before any re-read. Transient failures (5xx,
 * network) are re-sent by the caller first. `target` is what was sent.
 */
export function closeFailure(err: unknown, key: string, target?: string): CloseOutcome {
  if (err instanceof TaskConflictError) {
    if (err.code === "close_in_progress") {
      const body = err.body as Record<string, unknown> | null;
      const recorded = typeof body?.carry_over_to === "string" && KEY.test(body.carry_over_to) ? body.carry_over_to : undefined;
      return {
        kind: "refused",
        message: recorded
          ? `${key} is already closing into ${recorded}. Select Finish closing ${key}.`
          : `${key} is already closing into another sprint. Reload and finish that close.`,
        recordedTarget: recorded,
        reread: !recorded,
      };
    }
    if (err.code === "sprint_not_open") {
      return {
        kind: "need_target",
        message: `${targetName(target)} is no longer open. The sprint list has been reloaded: choose another target.`,
        reread: false,
        reloadList: true,
      };
    }
    if (err.code === "carry_over_cross_milestone") {
      // A stale list: the target is now in another milestone. Keep it preselected: the reloaded list shows
      // the "Leaves milestone" line and the next click confirms knowingly.
      const body = err.body as Record<string, unknown> | null;
      const named = target ?? (typeof body?.carry_over_to === "string" && KEY.test(body.carry_over_to) ? body.carry_over_to : undefined);
      return {
        kind: "need_target",
        message: `${targetName(named)} is no longer in ${key}'s milestone. Reloading the sprint list: check the target, then close again.`,
        recordedTarget: named,
        reread: false,
        reloadList: true,
      };
    }
    // sprint_not_active (closed meanwhile, or never started), sprint_is_backlog: decide by the sprint's state.
    return { kind: "refused", message: "", reread: true };
  }
  if (err instanceof TaskVersionConflictError) return { kind: "refused", message: "", reread: true };
  if (err instanceof TaskForbiddenError && !err.blockedByEdge) {
    return { kind: "read_only", message: "Not closed: you don't have write access to this project.", reread: false };
  }
  if (err instanceof TaskNotFoundError) {
    return { kind: "gone", message: `Not closed: sprint ${key} no longer exists, or you can't see it.`, reread: false, reloadList: true };
  }
  if (err instanceof ApiError && err.status === 422) {
    const code = bodyCode(err);
    // A 422 whose body says the sprint DID change (`state: closing`, the race the contract describes): reload the list.
    const st = typeof err.body === "object" && err.body !== null ? (err.body as Record<string, unknown>).state : undefined;
    const changed = st === "closing" || st === "cancelled";
    if (code === "carry_over_target_required") {
      return { kind: "need_target", message: `${key} has unfinished tasks. Choose where they go, then close it.`, reread: false, reloadList: changed || undefined };
    }
    if (code === "carry_over_target_invalid") {
      return { kind: "need_target", message: `${targetName(target)} can't take these tasks. Choose another target.`, reread: false, reloadList: true };
    }
  }
  if (err instanceof TaskNetworkError || (err instanceof ApiError && err.status >= 500)) return { kind: "unknown", message: "", reread: true };
  if (err instanceof ApiError && err.status === 401) return { kind: "refused", message: "Not closed: your session ended. Sign in again.", reread: false };
  if (err instanceof ApiError && err.status === 0) return { kind: "refused", message: "Not closed: no response from the server.", reread: false };
  return { kind: "refused", message: `Not closed: the server refused this (HTTP ${err instanceof ApiError ? err.status : "?"}).`, reread: false };
}

/** After a re-read: decide by the sprint's state now. `lost` = the close's answer never arrived. */
export function closeOutcomeAfterReread(fresh: Sprint, lost: boolean): CloseOutcome {
  const name = fresh.key;
  if (fresh.state === "closed") return { kind: "closed", message: `${name} is closed.`, reread: false };
  if (fresh.state === "closing") {
    const rec = isSprintKey(fresh.carry_over_to) ? fresh.carry_over_to : undefined;
    return {
      kind: "refused",
      message: `${name} is still closing${rec ? `, moving its tasks to ${rec}` : ""}. Select Finish closing ${name}.`,
      recordedTarget: rec,
      reread: false,
    };
  }
  if (fresh.state === "active") {
    return {
      kind: "refused",
      message: lost
        ? `No response from the Spec Server. ${name} is still active: close it again.`
        : `Not closed: ${name} changed since you loaded it. It has been reloaded: check it and close again.`,
      reread: false,
    };
  }
  return { kind: "refused", message: `Not closed: ${name} is now ${stateLabel(fresh.state).toLowerCase()}.`, reread: false };
}

/** The success line: what moved, what stayed. `target` null when nothing had to move. */
export function closedMessage(key: string, carried: number, stayedDone: number, target: string | null): string {
  const moved = carried === 0 ? "No unfinished tasks had to move." : isSprintKey(target) ? `${tasks(carried)} moved to ${targetName(target)}.` : `${tasks(carried)} moved.`;
  const stayed = stayedDone > 0 ? ` ${tasks(stayedDone)} finished stay in ${key}.` : "";
  return `${key} closed. ${moved}${stayed}`;
}

/**
 * The target a close left `closing` resumes with: its recorded `carry_over_to`
 * when that is a plain key and can still take tasks (the backlog, or a
 * planned/active sprint in `sprints`). `stale` names a recorded target that
 * can't (closed or cancelled meanwhile): the user must choose another, and
 * the server then lets the new one replace it.
 */
export function resumeTarget(
  sprint: Pick<Sprint, "state" | "carry_over_to">,
  sprints: ReadonlyArray<Pick<Sprint, "key" | "state">>,
): { recorded: string | null; stale: string | null } {
  const raw = sprint.state === "closing" && isSprintKey(sprint.carry_over_to) ? sprint.carry_over_to : null;
  if (raw === null) return { recorded: null, stale: null };
  const open = raw === BACKLOG_SPRINT || sprints.some((s) => s.key === raw && (s.state === "planned" || s.state === "active"));
  return open ? { recorded: raw, stale: null } : { recorded: null, stale: raw };
}
