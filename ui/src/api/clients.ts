/**
 * Clients for the dashboard: names for the read-only "which client is this work
 * for" display (CLIENT-8), and the override writes (BOARDUI-9).
 *
 * Names come ONLY from `GET /projects/{slug}/clients`, which needs `read` on
 * that project and lists only the clients attached to it. The global
 * `GET /clients` list (admin only, every client) is never called here, so a page
 * can only ever show names of clients attached to the project being viewed.
 * The request is `cache: "no-store"` (it goes through the rates module's
 * sender), and nothing is written to web storage.
 *
 * WRITES (BOARDUI-9, `AGENTS_API.md` → "Clients and project attachments"). A
 * project, an epic and a task each carry a `client_id` override; `null` means
 * "inherit" (on a project: "no client"). Setting, changing or clearing a task or
 * epic override needs billing on the project (decisions 6f8752fc, 90788b5e); a
 * project change is judged by its effect. Without billing the server answers
 * 403 and writes nothing. The UI offers these calls only to a billing holder
 * (`useRateAccess`), but that is cosmetic: the server decides every write.
 *
 * - A task write sends `If-Match` from the version the caller read (412 when it
 *   moved).
 * - Projects and epics have no version and no ETag, so there is nothing to send
 *   as `If-Match`. Instead each write first RE-READS the project or epic and
 *   refuses (`kind: "stale"`, no write) when its override is no longer the one
 *   the caller saw and confirmed. That narrows the lost-update window to the
 *   moment between the read and the PATCH; it is not a lock. On DynamoDB the
 *   re-read is itself eventually consistent, so a change made a moment earlier
 *   can still be missed and overwritten. Only a server-side precondition (a
 *   version, or an expected client checked in the write) would close that.
 *
 * Every failure is a {@link ClientWriteError} with a `kind`; `message` is
 * diagnostic. Map `kind` to copy (`clientWriteFailure` in
 * `lib/clientOverride.ts`), never render `message`.
 */
import { ApiError, getEpic, getProject } from "./client";
import { listProjectClients } from "./rates";
import {
  TaskConflictError,
  TaskForbiddenError,
  TaskNetworkError,
  TaskNotFoundError,
  TaskVersionConflictError,
  patchTask,
  writeJson,
  type TaskRef,
} from "./tasksWrite";
import type { Epic, Project, Task } from "./types";
import type { ClientLabel } from "../lib/clientCascade";

/** `public_id` → name and archived flag, for the clients attached to `slug`. */
export async function loadClientNames(slug: string): Promise<ReadonlyMap<string, ClientLabel>> {
  const rows = await listProjectClients(slug);
  const byId = new Map<string, ClientLabel>();
  for (const row of rows) byId.set(row.public_id, { name: row.name, archived: typeof row.archived_at === "string" });
  return byId;
}

/** A canonical client id: a lower-case uuid. The server answers anything else with a 422 (or the filter with `errors.query.client`). */
export const CLIENT_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

export function isClientId(value: unknown): value is string {
  return typeof value === "string" && CLIENT_ID_RE.test(value);
}

export type ClientWriteErrorKind =
  /** JSON 403: the caller does not hold billing on this project (or lacks write). Nothing was written. */
  | "no_billing"
  /** The edge WAF's non-JSON 403 page. Nothing reached the server. */
  | "blocked"
  /** 412 on a task, or the project/epic re-read showed a different override: someone changed it first. */
  | "stale"
  /** 422 `Client not found.`: the client is not attached to this project (any more), or is being detached. */
  | "not_attached"
  /** 409 on a task: another owner holds it and you may not change it. */
  | "held"
  /** 404: the project, epic or task is gone (or not visible). */
  | "gone"
  /** 401: the session ended. */
  | "signed_out"
  /** A refused input (bad id or path) before any request: a caller bug. */
  | "invalid"
  /** No answer, or a 5xx: the outcome is UNKNOWN (a 5xx here writes nothing, but a lost answer may have). Re-read. */
  | "unknown";

export class ClientWriteError extends ApiError {
  readonly kind: ClientWriteErrorKind;

  constructor(status: number, message: string, body: unknown, kind: ClientWriteErrorKind) {
    super(status, message, body);
    this.name = "ClientWriteError";
    this.kind = kind;
  }
}

/** The `ClientWriteError` for any failure of the write helpers below. */
export function toClientWriteError(err: unknown): ClientWriteError {
  if (err instanceof ClientWriteError) return err;
  if (err instanceof TaskVersionConflictError) return new ClientWriteError(412, err.message, err.body, "stale");
  if (err instanceof TaskConflictError) return new ClientWriteError(409, err.message, err.body, "held");
  if (err instanceof TaskForbiddenError) return new ClientWriteError(403, err.message, err.body, err.blockedByEdge ? "blocked" : "no_billing");
  if (err instanceof TaskNotFoundError) return new ClientWriteError(404, err.message, err.body, "gone");
  if (err instanceof TaskNetworkError) return new ClientWriteError(0, err.message, err.body, "unknown");
  if (err instanceof ApiError) {
    if (err.status === 401) return new ClientWriteError(401, err.message, err.body, "signed_out");
    if (err.status === 404) return new ClientWriteError(404, err.message, err.body, "gone");
    if (err.status === 422) {
      return new ClientWriteError(422, err.message, err.body, err.message === "Client not found." ? "not_attached" : "invalid");
    }
    // A refused input from the task helpers (status 0, thrown before any request).
    if (err.status === 0) return new ClientWriteError(0, err.message, err.body, "invalid");
    return new ClientWriteError(err.status, err.message, err.body, "unknown");
  }
  return new ClientWriteError(0, "Unexpected error.", err, "unknown");
}

/** The override as stored: a missing field reads as `null` (inherit). */
function overrideOf(row: { client_id?: string | null }): string | null {
  return typeof row.client_id === "string" && row.client_id !== "" ? row.client_id : null;
}

function checkTarget(next: string | null): void {
  if (next !== null && !isClientId(next)) {
    throw new ClientWriteError(0, "Refusing a client id that is not a lower-case uuid.", { next }, "invalid");
  }
}

/** One encoded path segment; empty, dot-only or slash-containing parts are refused (the `taskWritePath` rule). */
function segment(part: string): string {
  if (/^\.*$/.test(part) || /[/\\]/.test(part)) {
    throw new ClientWriteError(0, "Refusing an empty, dot-only or slash-containing path segment.", { part }, "invalid");
  }
  return encodeURIComponent(part);
}

/** `PATCH .../tasks/{id}` `{client_id}` with `If-Match` from the version read. */
export async function setTaskClient(slug: string, task: TaskRef, next: string | null): Promise<Task> {
  try {
    checkTarget(next);
    return await patchTask(slug, task, { client_id: next });
  } catch (err) {
    throw toClientWriteError(err);
  }
}

/**
 * `PATCH .../epics/{key}` `{client_id}`, after re-reading the epic: when its
 * override is no longer `expected` (what the caller saw and confirmed), nothing
 * is written and this rejects with `kind: "stale"`.
 */
export async function setEpicClient(slug: string, key: string, expected: string | null, next: string | null): Promise<Epic> {
  try {
    checkTarget(next);
    const path = `/api/v1/projects/${segment(slug)}/epics/${segment(key)}`;
    const current = await getEpic(slug, key);
    if (overrideOf(current) !== expected) {
      throw new ClientWriteError(412, "The epic's client changed since it was read.", undefined, "stale");
    }
    return await writeJson<Epic>("PATCH", path, { client_id: next });
  } catch (err) {
    throw toClientWriteError(err);
  }
}

/** `PATCH /projects/{slug}` `{client_id}`, after the same re-read as {@link setEpicClient}. */
export async function setProjectClient(slug: string, expected: string | null, next: string | null): Promise<Project> {
  try {
    checkTarget(next);
    const path = `/api/v1/projects/${segment(slug)}`;
    const current = await getProject(slug);
    if (overrideOf(current) !== expected) {
      throw new ClientWriteError(412, "The project's client changed since it was read.", undefined, "stale");
    }
    return await writeJson<Project>("PATCH", path, { client_id: next });
  } catch (err) {
    throw toClientWriteError(err);
  }
}
