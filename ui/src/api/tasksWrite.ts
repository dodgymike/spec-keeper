/**
 * Task WRITE calls for the board UI (BOARDUI-1, `BOARDS_DEEPDIVE.md` §12):
 * `setTaskStatus`, `releaseTask`, `completeTask` and `patchTask`.
 *
 * Every helper takes the task as it was last read (`public_id` + `version`) and
 * sends `If-Match: "v<version>"` built from that version, so a write against a
 * stale copy fails with a 412 instead of silently overwriting someone else's
 * change. The server treats a MISSING `If-Match` as "skip the check"
 * (`app/helpers.py:expected_version_from_request`), which is why these helpers
 * never omit it. That includes `POST .../release`: since BOARDS-PRE-6 the
 * server honours `If-Match` there too, so a stale release is rejected with 412
 * like every other helper here.
 *
 * Failures surface as typed subclasses of {@link ApiError}, so `instanceof
 * ApiError` still catches everything and callers can branch on the type:
 * - 412 -> {@link TaskVersionConflictError}: re-read the task and retry.
 * - 409 -> {@link TaskConflictError}, carrying the server's string `code`
 *   (`lease_not_held` / `already_complete`; `sprint_not_open` for a sprint that
 *   can't be joined, SPRINT-17), or `null` when the body has none.
 * - A 2xx may carry `advisories` (SPRINT-1): `send` takes them off the record
 *   and files them beside it; read them with `advisoriesOf(result)`
 *   (`lib/advisories.ts`).
 * - 403 -> {@link TaskForbiddenError}. `blockedByEdge` is `false` for a
 *   permission denial (no write access to this project) and `true` for the edge
 *   WAF's non-JSON 403 page, which blocks the request BODY (e.g. shell-shaped
 *   text in a note) and so calls for "edit and retry", not "read-only".
 * - 404 -> {@link TaskNotFoundError}: the task was deleted (or is not visible).
 * - fetch failed -> {@link TaskNetworkError} (status 0). Together with a 5xx,
 *   the outcome is UNKNOWN: the write may have committed. Re-read the task
 *   (`getTask`) before deciding to roll back an optimistic update.
 * A refused input (bad version; empty, dot-only or slashed id) is a plain `ApiError`
 * with status 0, thrown before any request: a caller bug, not a server answer.
 *
 * `message` is diagnostic (server text or transport detail). Never render it;
 * map the error class and `code` to UI copy.
 *
 * Each helper resolves to the updated `Task`. Use ITS `version` for the next
 * write, and serialise writes per card: a second write sent with the old
 * version gets a 412 against your own first write.
 *
 * Lives in its own module, apart from `client.ts`/`types.ts`, so it does not
 * collide with in-flight work on those files. `request()` in `client.ts` is
 * module-private and drops response headers, so this file carries a small
 * write-only transport that mirrors its behaviour: the same base URL, the same
 * auth seam, one silent refresh and retry on a 401, and an `ApiError` (never a
 * raw `SyntaxError`) on a non-JSON body.
 *
 * Gating the UI on these calls (`isWriterUser`) is cosmetic. The server enforces
 * write permission on every call.
 */
import { ApiError } from "./client";
import type { Priority, Task, TaskStatus } from "./types";
import { readAdvisories, rememberAdvisories } from "../lib/advisories";

import { getAccessToken, isCognitoConfigured, recoverFromUnauthorized } from "../auth/session";

const API_BASE = import.meta.env.VITE_API_BASE ?? "http://localhost:8080";

/** The two fields of a task every write needs: which task, and which version you read. */
export type TaskRef = Pick<Task, "public_id" | "version">;

/** The string codes the server sends on a task 409 (`app/storage/errors.py`). */
export type TaskConflictCode = "lease_not_held" | "already_complete" | "sprint_not_open";

/** 412: the task changed since you read it (`If-Match` did not match). */
export class TaskVersionConflictError extends ApiError {
  constructor(message: string, body: unknown) {
    super(412, message, body);
    this.name = "TaskVersionConflictError";
  }
}

/**
 * 409: the write conflicts with the task's state. `code` is the server's
 * machine-readable discriminator: `lease_not_held` (another agent owns the
 * task), `already_complete` (the task is already done, superseded or
 * cancelled) or `sprint_not_open` (the chosen sprint is closing, closed or
 * cancelled; the body names it in `sprint`). It is `null` when the body has no string `code` (the generic 409
 * envelope carries the number 409 there instead).
 */
export class TaskConflictError extends ApiError {
  code: TaskConflictCode | (string & {}) | null;

  constructor(message: string, body: unknown, code: TaskConflictCode | (string & {}) | null) {
    super(409, message, body);
    this.name = "TaskConflictError";
    this.code = code;
  }
}

/** 403: the caller may not write to this project, or the edge WAF blocked the body. */
export class TaskForbiddenError extends ApiError {
  /** True for the edge WAF's non-JSON 403 (request body blocked), not a permission denial. */
  readonly blockedByEdge: boolean;

  constructor(message: string, body: unknown, blockedByEdge: boolean) {
    super(403, message, body);
    this.name = "TaskForbiddenError";
    this.blockedByEdge = blockedByEdge;
  }
}

/** 404: the task no longer exists (or the caller cannot see it). */
export class TaskNotFoundError extends ApiError {
  constructor(message: string, body: unknown) {
    super(404, message, body);
    this.name = "TaskNotFoundError";
  }
}

/** The request never got an HTTP answer. The write MAY have committed; re-read before rolling back. */
export class TaskNetworkError extends ApiError {
  constructor(cause: unknown) {
    super(0, "Network error contacting the Spec Server API.", cause);
    this.name = "TaskNetworkError";
  }
}

/** `If-Match` value for a task version: `"v<version>"`, quotes included. */
export function ifMatchFor(version: number): string {
  if (!Number.isSafeInteger(version) || version < 1) {
    throw new ApiError(0, "Refusing to write a task without a valid version to send as If-Match.", { version });
  }
  return `"v${version}"`;
}

/** Fields `PATCH .../tasks/<id>` accepts (`app/schemas.py` `TaskPatch`). */
export interface TaskPatchBody {
  title?: string;
  description?: string | null;
  status?: TaskStatus;
  status_note?: string | null;
  priority?: Priority | null;
  component?: string | null;
  proof_cmd?: string | null;
  section?: string;
  position?: number;
  owner?: string | null;
  epic_key?: string | null;
  /**
   * The task's client override (CLIENT-4): an attached client's `public_id`, or
   * `null` to inherit. Setting, changing or clearing an override needs billing
   * (403 otherwise); see `setTaskClient` in `clients.ts`.
   */
  client_id?: string | null;
  /**
   * SPRINT-5: a sprint key, `"backlog"`, or `null` to take the task out of its
   * sprint. 409 `sprint_not_open` for a closing, closed or cancelled sprint; 404
   * `Sprint not found.` for an unknown one.
   */
  sprint?: string | null;
}

/** Body of `POST .../complete` (`app/schemas.py` `CompleteIn`). Every field is optional. */
export interface CompleteTaskBody {
  commit_sha?: string | null;
  repo?: string | null;
  test_summary?: string | null;
  proof_cmd?: string | null;
  /** The agent asserted to own the task; checked against the stored owner (409 `lease_not_held`). */
  agent?: string | null;
  /** Complete another agent's claimed work deliberately; must match the stored owner. */
  on_behalf_of?: string | null;
}

/** Options for {@link setTaskStatus}. */
export interface SetTaskStatusOptions {
  /**
   * Send `reopen: true` when moving a finished task (done, superseded, cancelled)
   * back to an open status (BOARDUI-5). The server accepts it now and will require
   * it later. Omitted from the body unless given.
   */
  reopen?: boolean;
}

/** `POST .../status`: set an explicit status, optionally with a note (stored as `status_note`). */
export function setTaskStatus(
  slug: string,
  task: TaskRef,
  status: TaskStatus,
  note?: string | null,
  options: SetTaskStatusOptions = {},
): Promise<Task> {
  const body: { status: TaskStatus; note?: string | null; reopen?: boolean } = { status };
  if (note !== undefined) body.note = note;
  if (options.reopen !== undefined) body.reopen = options.reopen;
  return writeTask("POST", slug, task, "/status", body);
}

/** `POST .../release`: drop the claim; the task goes back to `resetTo` (server default `todo`). */
export function releaseTask(slug: string, task: TaskRef, resetTo?: TaskStatus): Promise<Task> {
  return writeTask("POST", slug, task, "/release", resetTo === undefined ? {} : { reset_to: resetTo });
}

/** `POST .../complete`: flip to done, close the lease, record commit/proof. */
export function completeTask(slug: string, task: TaskRef, body: CompleteTaskBody = {}): Promise<Task> {
  return writeTask("POST", slug, task, "/complete", body);
}

/** `PATCH .../tasks/<id>`: update task fields. */
export function patchTask(slug: string, task: TaskRef, patch: TaskPatchBody): Promise<Task> {
  return writeTask("PATCH", slug, task, "", patch);
}

/**
 * Body of `POST .../tasks` (`app/schemas.py` `TaskIn`) as the dashboard sends
 * it (BOARDUI-11). Only `title` is required. The dashboard does not send `key`,
 * `status`, `section`, `position`, `tags` or `client_id`.
 */
export interface TaskCreateBody {
  title: string;
  description?: string | null;
  /** Create under this epic. An epic whose effective client is not the project's needs billing (403). */
  epic_key?: string | null;
  priority?: Priority | null;
  component?: string | null;
  /** SPRINT-5: a sprint key or `"backlog"`. Omitted for "no sprint". */
  sprint?: string;
}

/**
 * `POST .../tasks`: create a task (BOARDUI-11). There is no version to send
 * yet, so this is the one task write without `If-Match`; it goes straight to
 * the transport (`writeJson` refuses every task route without one). Task
 * create has NO idempotency key: after a {@link TaskNetworkError} or a 5xx the
 * task may exist, and sending it again can make a second one. Re-read first
 * (`findCreatedTask` in `lib/taskForm.ts`).
 */
export function createTask(slug: string, body: TaskCreateBody): Promise<Task> {
  if (/^\.*$/.test(slug) || /[/\\]/.test(slug)) {
    return Promise.reject(new ApiError(0, "Refusing to address a project with an empty, dot-only or slash-containing slug.", { slug }));
  }
  return send<Task>("POST", `/api/v1/projects/${encodeURIComponent(slug)}/tasks`, body, undefined, false);
}

/**
 * `/api/v1/projects/<slug>/tasks/<id>`, each part one encoded segment. A
 * dot-only part is refused: `new URL()` folds `.`/`..` away, which would walk a
 * write off the task route (the same guard as `taskItemPath` in `client.ts`).
 * A part containing `/` or `\` is refused too: neither appears in a real slug
 * or task id, and a proxy that decodes `%2F` before routing would otherwise
 * route the write on real slashes.
 */
function taskWritePath(slug: string, publicId: string, suffix: string): string {
  for (const part of [slug, publicId]) {
    if (/^\.*$/.test(part) || /[/\\]/.test(part)) {
      throw new ApiError(0, "Refusing to address a task with an empty, dot-only or slash-containing path segment.", { slug, publicId });
    }
  }
  return `/api/v1/projects/${encodeURIComponent(slug)}/tasks/${encodeURIComponent(publicId)}${suffix}`;
}

async function writeTask(method: "POST" | "PATCH", slug: string, task: TaskRef, suffix: string, body: object): Promise<Task> {
  // Build both before any network call, so a bad ref rejects without a request.
  const path = taskWritePath(slug, task.public_id, suffix);
  const ifMatch = ifMatchFor(task.version);
  return send<Task>(method, path, body, ifMatch, false);
}

/**
 * A JSON write to any API path, with the same transport and typed errors as
 * the task helpers (BOARDUI-9: the project and epic client overrides). The
 * status-named classes apply as for tasks (403 {@link TaskForbiddenError}, 404
 * {@link TaskNotFoundError}, 0 {@link TaskNetworkError}, ...). `ifMatch` is
 * sent only when given: projects and epics carry no version, so there is
 * nothing to send for them. `path` must already be encoded segment by segment.
 */
export function writeJson<T>(method: "PATCH" | "POST" | "DELETE", path: string, body: object | undefined, ifMatch?: string): Promise<T> {
  // Task writes always carry If-Match (this module's invariant): never let this helper bypass it.
  if (ifMatch === undefined && /\/projects\/[^/]+\/tasks(\/|$)/.test(path)) {
    return Promise.reject(new ApiError(0, "Refusing a task write without If-Match; use the task helpers.", { path }));
  }
  return send<T>(method, path, body, ifMatch, false);
}

async function getToken(): Promise<string | undefined> {
  if (isCognitoConfigured()) {
    return getAccessToken();
  }
  return import.meta.env.VITE_DEV_TOKEN || undefined;
}

async function send<T>(method: string, path: string, body: object | undefined, ifMatch: string | undefined, retried: boolean): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  // A DELETE carries no body (`writeJson("DELETE", path, undefined)`): no Content-Type either.
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (ifMatch !== undefined) headers["If-Match"] = ifMatch;
  const token = await getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;

  const url = new URL(path.replace(/^\//, ""), API_BASE.replace(/\/?$/, "/")).toString();
  let response: Response;
  try {
    response = await fetch(url, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), cache: "no-store" });
  } catch (cause) {
    throw new TaskNetworkError(cause);
  }

  if (response.status === 401 && !retried && isCognitoConfigured()) {
    if (await recoverFromUnauthorized()) {
      return send<T>(method, path, body, ifMatch, true);
    }
  }

  const text = await response.text();
  let data: unknown;
  let parsed = true;
  try {
    data = text ? JSON.parse(text) : undefined;
  } catch {
    parsed = false;
    data = undefined;
  }

  if (response.ok) {
    if (!parsed) {
      throw new ApiError(response.status, `Non-JSON response from the Spec Server API (HTTP ${response.status}).`, undefined);
    }
    // SPRINT-1: a 2xx write may carry `advisories`. Taken OFF the record (so it never sticks to a task or
    // epic the page stores) and kept beside it: `advisoriesOf(result)` in `lib/advisories.ts`.
    if (typeof data === "object" && data !== null && !Array.isArray(data) && "advisories" in data) {
      const { advisories, ...rest } = data as Record<string, unknown>;
      rememberAdvisories(rest, readAdvisories(advisories));
      return rest as T;
    }
    return data as T;
  }
  throw toTypedError(response.status, data, parsed);
}

function toTypedError(status: number, data: unknown, parsed: boolean): ApiError {
  const record = typeof data === "object" && data !== null ? (data as Record<string, unknown>) : null;
  // Same rule as `request()` in client.ts: any truthy `message`, stringified.
  const serverMessage = record && "message" in record && record.message ? String(record.message) : null;
  const message = serverMessage ?? (parsed ? `Request failed with status ${status}` : `HTTP ${status} (non-JSON response).`);
  switch (status) {
    case 412:
      return new TaskVersionConflictError(message, data);
    case 409:
      return new TaskConflictError(message, data, record && typeof record.code === "string" ? record.code : null);
    case 403:
      return new TaskForbiddenError(message, data, !parsed);
    case 404:
      return new TaskNotFoundError(message, data);
    default:
      return new ApiError(status, message, data);
  }
}
