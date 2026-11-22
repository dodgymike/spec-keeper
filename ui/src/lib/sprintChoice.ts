/**
 * The sprint picker's pure logic (SPRINT-17). No React, no fetch.
 *
 * - {@link sprintOptions}: the task form's Sprint select: No sprint, Backlog,
 *   then the open iterations (active first, then planned, in the server's
 *   order), plus the task's current sprint when it is no longer open (a
 *   closed or cancelled sprint stays shown, never silently swapped).
 * - {@link sprintLabel}: how a sprint key reads on a card or in the modal.
 * - {@link sprintFailure}: the sprint-specific refusals of a task or epic
 *   write (409 `sprint_not_open`, 404 `Sprint not found.`, 422
 *   `sprint_required`) as our copy plus a field error. Server text is
 *   compared, never rendered.
 */
import { ApiError } from "../api/client";
import { BACKLOG_SPRINT, type Sprint } from "../api/sprints";
import { TaskConflictError, TaskNotFoundError } from "../api/tasksWrite";

/** What the page knows about the project's joinable sprints (`useSprints`). */
export type SprintChoices =
  | { status: "loading" }
  | { status: "ready"; sprints: ReadonlyArray<Sprint>; truncated: boolean }
  | { status: "error" };

export interface SprintOption {
  /** `""` = no sprint; `"backlog"`; else a sprint key. */
  value: string;
  label: string;
}

/** The joinable iterations: active, then planned (the server's order within each). */
export function openIterations(sprints: ReadonlyArray<Sprint>): Sprint[] {
  const its = sprints.filter((s) => s.kind !== "backlog" && s.key !== BACKLOG_SPRINT);
  return [...its.filter((s) => s.state === "active"), ...its.filter((s) => s.state === "planned")];
}

export function stateWord(state: string): string {
  switch (state) {
    case "active":
      return "active";
    case "planned":
      return "planned";
    case "closing":
      return "closing";
    case "closed":
      return "closed";
    case "cancelled":
      return "cancelled";
    default:
      return state;
  }
}

/**
 * The Sprint select's options. `current` is the task's sprint as read (or the
 * draft's value): if the list does not have it, it is kept as an option so
 * the select shows what is chosen, marked as not open once the list is known.
 */
export function sprintOptions(choices: SprintChoices, current: string, own = ""): SprintOption[] {
  const options: SprintOption[] = [
    { value: "", label: "No sprint" },
    { value: BACKLOG_SPRINT, label: BACKLOG_LABEL },
  ];
  const its = choices.status === "ready" ? openIterations(choices.sprints) : [];
  for (const s of its) options.push({ value: s.key, label: `${s.key} – ${s.name} (${stateWord(s.state)})` });
  // The task's own sprint, then the draft's: each stays selectable even when the list lacks it.
  for (const keep of [current, own]) {
    if (keep !== "" && !options.some((o) => o.value === keep)) {
      options.splice(2, 0, { value: keep, label: choices.status === "ready" ? `${keep} (not open)` : keep });
    }
  }
  return options;
}

/** The backlog sprint as a choice (and on an epic card, where "Backlog" alone would clash with the Backlog column). */
export const BACKLOG_LABEL = "Backlog (unscheduled)";

/** `S12 – Sprint 12`, `Backlog`, or the bare key when the list does not have it. */
export function sprintLabel(key: string | null | undefined, sprints: ReadonlyArray<Sprint> = []): string {
  if (!key) return "No sprint";
  if (key === BACKLOG_SPRINT) return "Backlog";
  const s = sprints.find((x) => x.key === key);
  return s ? `${s.key} – ${s.name}` : key;
}

/** The server's exact 404 text for an unknown sprint (`app/blueprints/sprints.py`). Compared, never rendered. */
export const SPRINT_NOT_FOUND = "Sprint not found.";

export interface SprintFailure {
  kind: "sprint_closed" | "sprint_gone" | "sprint_required";
  /** For the summary line. Ends by saying nothing was written. */
  message: string;
  /** For the Sprint field itself. */
  field: string;
}

/** The sprint key a 409 names (`{"code": "sprint_not_open", "sprint": "S12"}`), when it is a plain key. */
function namedSprint(body: unknown): string | null {
  const v = typeof body === "object" && body !== null ? (body as Record<string, unknown>).sprint : undefined;
  return typeof v === "string" && /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(v) ? v : null;
}

/**
 * A sprint refusal, or null when `err` is not one. `none` is what did not
 * happen ("Nothing was saved."); `entity` words the 422.
 */
export function sprintFailure(err: unknown, none: string, entity: "task" | "epic" = "task", leaving = false): SprintFailure | null {
  if (err instanceof TaskConflictError && err.code === "sprint_not_open") {
    const key = namedSprint(err.body);
    const which = key ? `Sprint ${key}` : "That sprint";
    return {
      kind: "sprint_closed",
      message: leaving
        ? `${which} is no longer open, so its members can't be changed. The sprint list has been reloaded. ${none}`
        : `${which} is no longer open. The sprint list has been reloaded: pick another sprint, or Backlog. ${none}`,
      field: `${which} is no longer open. Pick another.`,
    };
  }
  if (err instanceof TaskNotFoundError && err.message === SPRINT_NOT_FOUND) {
    return {
      kind: "sprint_gone",
      message: `That sprint no longer exists. The sprint list has been reloaded: pick another sprint, or Backlog. ${none}`,
      field: "This sprint no longer exists. Pick another.",
    };
  }
  if (err instanceof ApiError && err.status === 422) {
    const code = typeof err.body === "object" && err.body !== null ? (err.body as Record<string, unknown>).code : undefined;
    if (code === "sprint_required") {
      return {
        kind: "sprint_required",
        message:
          entity === "task"
            ? `This project requires a sprint on every open task: pick one, or Backlog. ${none}`
            : `This project requires every open epic to be in a sprint: add one, or Backlog. ${none}`,
        field: entity === "task" ? "Pick a sprint, or Backlog." : "Add a sprint, or Backlog.",
      };
    }
  }
  return null;
}
