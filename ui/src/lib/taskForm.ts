/**
 * The task form's pure logic (BOARDUI-11 create; BOARDUI-12 reuses it to edit).
 * No React, no fetch.
 *
 * - {@link validateTaskDraft}: the server's own limits (`app/schemas.py`
 *   `TaskIn`/`TaskPatch`), checked before anything is sent, so a 422 is rare.
 * - {@link buildCreateBody}: the `POST .../tasks` body. Optional fields left
 *   empty are omitted. It never sends `client_id` (that is BOARDUI-9's editor,
 *   and needs billing), `key` (optional, and unique per project: a keyless task
 *   is shown by its `display_id`), `status` (a new task is `todo`, the Created
 *   column) or `section` (the server's default, `backlog`).
 * - {@link epicBillsElsewhere}: whether placing a task in an epic needs billing.
 * - {@link taskWriteFailure}: a failed write as copy plus what the page does next.
 *
 * Sprint (SPRINT-17): the draft's `sprint` is a sprint key, `"backlog"` or
 * `""` (none). A sprint refusal (409 `sprint_not_open`, 404 `Sprint not
 * found.`, 422 `sprint_required`) becomes a Sprint field error through
 * `sprintFailure` (`lib/sprintChoice.ts`), with recovery `reload_sprints`.
 */
import { ApiError } from "../api/client";
import {
  TaskConflictError,
  TaskForbiddenError,
  TaskNetworkError,
  TaskNotFoundError,
  TaskVersionConflictError,
  type TaskCreateBody,
} from "../api/tasksWrite";
import type { Epic, Priority, Project, Task } from "../api/types";
import { sprintFailure } from "./sprintChoice";

/** `app/schemas.py` `MAX_TITLE_LEN`, in code points (Python `len`). */
export const TITLE_MAX = 512;
/** `app/schemas.py` `MAX_TEXT_LEN`, in code points. */
export const DESCRIPTION_MAX = 16384;
/** The server sets no bound on `component`; this keeps it a short label. */
export const COMPONENT_MAX = 100;

export const PRIORITIES: readonly Priority[] = ["P0", "P1", "P2", "P3"];

/** What the form holds. Every field is the raw text of its control; `""` means "none". */
export interface TaskDraft {
  title: string;
  description: string;
  /** An epic key, or `""` for no epic. */
  epicKey: string;
  /** `"P0"`..`"P3"`, or `""` for no priority. */
  priority: string;
  component: string;
  /** SPRINT-17: a sprint key, `"backlog"`, or `""` for no sprint. */
  sprint: string;
}

export const EMPTY_DRAFT: TaskDraft = { title: "", description: "", epicKey: "", priority: "", component: "", sprint: "" };

export type TaskField = keyof TaskDraft;

/** Field → our own message. Never server text. */
export type FieldErrors = Partial<Record<TaskField, string>>;

/** Length in code points, as the server's Marshmallow `Length` counts. */
export function codePoints(text: string): number {
  let n = 0;
  for (const _ of text) n++;
  return n;
}

export function validateTaskDraft(draft: TaskDraft, epics: ReadonlyArray<Pick<Epic, "key">>): FieldErrors {
  const errors: FieldErrors = {};
  const title = draft.title.trim();
  if (title === "") errors.title = "Enter a title.";
  else if (codePoints(title) > TITLE_MAX) errors.title = `Keep the title to ${TITLE_MAX} characters or fewer.`;
  if (codePoints(draft.description) > DESCRIPTION_MAX) {
    errors.description = `Keep the description to ${DESCRIPTION_MAX.toLocaleString("en-GB")} characters or fewer.`;
  }
  if (draft.epicKey !== "" && !epics.some((e) => e.key === draft.epicKey)) {
    errors.epicKey = "That epic is no longer in this project. Pick another.";
  }
  if (draft.priority !== "" && !PRIORITIES.includes(draft.priority as Priority)) errors.priority = "Pick a priority.";
  if (codePoints(draft.component.trim()) > COMPONENT_MAX) {
    errors.component = `Keep the component to ${COMPONENT_MAX} characters or fewer.`;
  }
  return errors;
}

/** The fields in the order they appear, for focusing the first invalid one. */
export const FIELD_ORDER: readonly TaskField[] = ["title", "description", "epicKey", "sprint", "priority", "component"];

export function firstInvalid(errors: FieldErrors): TaskField | null {
  return FIELD_ORDER.find((f) => errors[f] !== undefined) ?? null;
}

/** The `POST .../tasks` body for a valid draft (call {@link validateTaskDraft} first). */
export function buildCreateBody(draft: TaskDraft): TaskCreateBody {
  const body: TaskCreateBody = { title: draft.title.trim() };
  if (draft.description.trim() !== "") body.description = draft.description;
  if (draft.epicKey !== "") body.epic_key = draft.epicKey;
  if (draft.priority !== "") body.priority = draft.priority as Priority;
  const component = draft.component.trim();
  if (component !== "") body.component = component;
  if (draft.sprint !== "") body.sprint = draft.sprint;
  return body;
}

/** The distinct components already used in the project, sorted, for the field's suggestions. */
export function knownComponents(tasks: ReadonlyArray<Pick<Task, "component">>): string[] {
  const seen = new Set<string>();
  for (const t of tasks) if (typeof t.component === "string" && t.component.trim() !== "") seen.add(t.component.trim());
  return [...seen].sort((a, b) => a.localeCompare(b));
}

function override(value: string | null | undefined): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

/**
 * The client a task in `epic` bills to, when that is NOT the project's own
 * client; otherwise null. The server's rule for a create (decision 6f8752fc,
 * `create_task` in `app/storage/postgres.py`): an epic with no override
 * inherits the project's client, so it never needs billing; an epic whose
 * override names a client other than the project's does.
 */
export function epicBillsElsewhere(
  epic: Pick<Epic, "client_id"> | null | undefined,
  project: Pick<Project, "client_id"> | null | undefined,
): string | null {
  const own = override(epic?.client_id);
  if (own === null) return null;
  return own === override(project?.client_id) ? null : own;
}

/**
 * The exact 403 message the server sends when a write would change which
 * client work is for without billing (`CLIENT_CHANGE_NEEDS_BILLING`,
 * `app/storage/clients.py`). Compared, never rendered: it is how a billing
 * refusal is told apart from "no write access", which is also a JSON 403.
 */
export const BILLING_REFUSAL =
  "Setting or changing which client this work is for needs billing on this project (role manager, or billing: true).";

export type TaskWriteFailureKind =
  /** 422: a field was refused. `fields` says which, when the server named a known one. */
  | "invalid"
  /** JSON 403 with {@link BILLING_REFUSAL}: the epic bills to another client, and the caller has no billing. */
  | "needs_billing"
  /** Any other JSON 403: no write access to this project. */
  | "no_write"
  /** The edge WAF's non-JSON 403: the text was blocked before it reached the server. */
  | "blocked"
  /** 412: the task changed since it was read. */
  | "stale"
  /** 409: another owner holds the task (`lease_not_held`), or another conflict. */
  | "held"
  | "conflict"
  /** 404: the project, the epic or the task is gone. */
  | "gone"
  /** 401: the session ended. */
  | "signed_out"
  /** A refused input before any request: a caller bug. */
  | "refused"
  /** No answer, or a 5xx: the write MAY have landed. */
  | "unknown";

/** What the page does after a failed write. */
export type TaskWriteRecovery =
  /** Keep the form open: the user edits and submits again. */
  | "edit"
  /** Re-read the project's epics (one is gone), keep the form open. */
  | "reload_epics"
  /** Re-read the project's sprints (the chosen one is gone or no longer open), keep the form open. */
  | "reload_sprints"
  /** Stop offering writes on this page (a permission 403). */
  | "read_only"
  /** Re-read and check whether the write landed before offering to send it again. */
  | "reconcile"
  /** Sign in again. */
  | "sign_in";

/** A 422's field errors: the form's fields, plus the edit mode's Owner (BOARDUI-12). */
export type ServerFieldErrors = FieldErrors & { owner?: string };

export interface TaskWriteFailure {
  kind: TaskWriteFailureKind;
  message: string;
  recovery: TaskWriteRecovery;
  fields: ServerFieldErrors;
}

const SERVER_FIELDS: ReadonlyMap<string, TaskField | "owner"> = new Map<string, TaskField | "owner">([
  ["owner", "owner"],
  ["title", "title"],
  ["description", "description"],
  ["epic_key", "epicKey"],
  ["priority", "priority"],
  ["component", "component"],
  ["sprint", "sprint"],
]);

/**
 * The fields a 422 names (`{"errors": {"json": {"title": [...]}}}`), each with
 * OUR message: the server's text is never shown. A field the form does not have
 * is ignored here (the summary message still says the server refused it).
 */
export function fieldErrorsOf(body: unknown): ServerFieldErrors {
  const errors: ServerFieldErrors = {};
  if (typeof body !== "object" || body === null) return errors;
  const json = (body as { errors?: { json?: unknown } }).errors?.json;
  if (typeof json !== "object" || json === null) return errors;
  for (const name of Object.keys(json)) {
    const field = SERVER_FIELDS.get(name);
    if (field) errors[field] = "The server refused this value. Change it and try again.";
  }
  return errors;
}

/**
 * Copy for a failed task write. `action` is "created" or "saved" (what did not
 * happen). Every message says whether anything was written.
 */
export function taskWriteFailure(err: unknown, action: "created" | "saved"): TaskWriteFailure {
  const none = action === "created" ? "Nothing was created." : "Nothing was saved.";
  const fail = (kind: TaskWriteFailureKind, message: string, recovery: TaskWriteRecovery, fields: ServerFieldErrors = {}) => ({
    kind,
    message,
    recovery,
    fields,
  });
  if (err instanceof TaskForbiddenError) {
    if (err.blockedByEdge) {
      return fail(
        "blocked",
        `The site's firewall blocked this text before it reached the Spec Server. It blocks some text that looks like shell commands or code. Edit the title or description and retry. ${none}`,
        "edit",
      );
    }
    if (err.message === BILLING_REFUSAL) {
      return fail(
        "needs_billing",
        `This epic bills to a different client from the project's. ${action === "created" ? "Adding a task to it" : "Moving the task there"} needs billing access (manager or billing member). Pick another epic or ask a manager. ${none}`,
        "edit",
        { epicKey: "Needs billing access: this epic bills to a different client." },
      );
    }
    return fail("no_write", `You don't have write access to this project. ${none}`, "read_only");
  }
  const sprint = sprintFailure(err, none);
  if (sprint) return fail("invalid", sprint.message, sprint.kind === "sprint_required" ? "edit" : "reload_sprints", { sprint: sprint.field });
  if (err instanceof TaskVersionConflictError) {
    return fail("stale", `This task changed since you opened it. It has been reloaded: check it and edit again. ${none}`, "edit");
  }
  if (err instanceof TaskConflictError) {
    if (err.code === "lease_not_held") {
      return fail("held", `An agent holds this task, so only its owner or a project manager can change it. ${none}`, "edit");
    }
    return fail("conflict", `The server refused this as a conflict. Reload and try again. ${none}`, "edit");
  }
  if (err instanceof TaskNotFoundError) {
    return fail(
      "gone",
      action === "created"
        ? `The project or the chosen epic no longer exists. The epic list has been reloaded: check the epic and try again. ${none}`
        : `This task, or the epic you chose, no longer exists or you can't see it. The epic list has been reloaded. ${none}`,
      "reload_epics",
    );
  }
  const maybe = action === "created" ? "The task may have been created." : "The change may have been saved.";
  if (err instanceof TaskNetworkError) {
    return fail("unknown", `No response from the Spec Server. ${maybe}`, "reconcile");
  }
  if (err instanceof ApiError) {
    if (err.status === 401) return fail("signed_out", `Your session ended. Sign in again. ${none}`, "sign_in");
    if (err.status === 422) {
      const fields = fieldErrorsOf(err.body);
      return Object.keys(fields).length > 0
        ? fail("invalid", `The server refused a value. Check the marked fields and try again. ${none}`, "edit", fields)
        : fail("invalid", `The Spec Server refused this request (HTTP 422). ${none}`, "edit");
    }
    // A 2xx whose body could not be read (`send` throws on a non-JSON success): the write happened.
    if (err.status >= 200 && err.status < 300) {
      return fail("unknown", `The Spec Server's answer (HTTP ${err.status}) could not be read. ${maybe}`, "reconcile");
    }
    if (err.status === 0) return fail("refused", `This couldn't be sent. Reload the page and try again. ${none}`, "edit");
    if (err.status >= 500) {
      return fail("unknown", `Spec Server error (HTTP ${err.status}). ${maybe}`, "reconcile");
    }
    return fail("conflict", `The server refused this (HTTP ${err.status}). ${none}`, "edit");
  }
  return fail("unknown", `Unexpected error. ${maybe}`, "reconcile");
}

/**
 * After a create whose outcome is unknown: the new task, if a re-read shows
 * one. A task create has no idempotency key, so sending it again could make a
 * second task; instead the page re-lists the tasks (narrowed to the epic and
 * title, `{ epic, q }`) and looks for one that was not there before
 * (`before`: the public ids the page held when the form opened, plus every
 * task this page has created, shown or not), with every field the form sent
 * equal, created at or after `since` (when the form opened, less a margin for
 * clock skew).
 *
 * - A `Task`: exactly one match. It is ours.
 * - `null`: no match in a complete list. Probably not created (a list can lag
 *   a moment on DynamoDB, so the copy warns about a duplicate).
 * - `undefined`: can't tell. Two or more match (someone else made the same
 *   task in the window), the list may be truncated (`truncated`), or none
 *   matched a title with a backslash (see below).
 */
export function findCreatedTask(
  before: ReadonlySet<string>,
  after: ReadonlyArray<Task>,
  body: TaskCreateBody,
  since: number,
  truncated = false,
): Task | null | undefined {
  const same = (a: string | null | undefined, b: string | null | undefined) => (a ?? null) === (b ?? null);
  const fresh = after.filter((t) => {
    if (before.has(t.public_id) || t.title !== body.title) return false;
    if (!same(t.epic_key, body.epic_key) || !same(t.description, body.description)) return false;
    if (!same(t.priority, body.priority) || !same(t.component, body.component)) return false;
    // A server from before SPRINT-5 has no `sprint` on the row: do not let that hide our task.
    if (t.sprint !== undefined && !same(t.sprint, body.sprint)) return false;
    const created = Date.parse(t.created_at);
    return Number.isFinite(created) && created >= since;
  });
  if (fresh.length === 1) return fresh[0];
  // A backslash: Postgres's `q` (an unescaped LIKE pattern) treats it as an escape, so the re-list can miss
  // the very task we look for. Absence then proves nothing.
  if (fresh.length > 1 || truncated || body.title.includes("\\")) return undefined;
  return null;
}

/** The reconcile's list query: the epic and the title, so one page holds the candidates. */
export function reconcileQuery(body: TaskCreateBody, limit: number): { q: string; epic?: string; limit: number } {
  return body.epic_key ? { q: body.title, epic: body.epic_key, limit } : { q: body.title, limit };
}

/** Clock-skew margin for {@link findCreatedTask}'s `since`. */
export const RECONCILE_SKEW_MS = 5 * 60_000;
