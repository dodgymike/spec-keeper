/**
 * Timer and time-entry calls for the dashboard (TIME-7), over the TIME-4 routes
 * (`app/blueprints/timers.py`, `AGENTS_API.md` → "Timers and time entries"):
 *
 * - `GET  /me/timer`, `POST /me/timer/stop`: your one running timer, anywhere.
 * - `POST /projects/<slug>/tasks/<task>/timer`: start (or `switch`) your timer.
 * - `POST /projects/<slug>/time-entries/<id>/stop`: stop that exact entry.
 * - `GET  /projects/<slug>/time-entries`: entries in a date range. Yours only,
 *   unless you hold billing on the project, when it is everyone's (d604a933).
 * - `PATCH`/`DELETE /projects/<slug>/time-entries/<id>`: always with `If-Match`.
 *
 * Who may call them, and what a refusal means here:
 * - Only a verified PERSON (a token in the `spec-humans` group) tracks time.
 *   Anyone else gets 403 from `/me/timer` (`kind: "not_person"`) and the
 *   missing-project 404 from every project route. A JSON 403 from a project
 *   route is the global group gate (`kind: "forbidden"`), not "not a person". So a caller must read
 *   `/me/timer` first and never present a project 404 as "project not found"
 *   before it knows the caller is a person.
 * - No verified person at all (auth off locally, `API_KEYS` mode) is 401
 *   (`kind: "no_person"`).
 *
 * Failures are {@link TimeRequestError}s (an {@link ApiError} subclass) with a
 * `kind`. `message` is diagnostic: never render it; map `kind` (and `code`) to
 * copy. Nothing here logs a token or a response body.
 *
 * The transport mirrors `tasksWrite.ts` (same base URL, same auth seam, one
 * silent refresh and retry on a 401, an `ApiError` rather than a raw
 * `SyntaxError` on a non-JSON body), and also returns the `Link` header, which
 * `request()` in `client.ts` drops.
 */
import { ApiError } from "./client";

import { getAccessToken, isCognitoConfigured, recoverFromUnauthorized } from "../auth/session";

const API_BASE = import.meta.env.VITE_API_BASE ?? "http://localhost:8080";

/** Pages a list follows before it stops and reports `truncated` (200 rows each). */
export const TIME_LIST_MAX_PAGES = 10;

/** Rows per list page (the server default; its maximum is 1000). */
export const TIME_LIST_PAGE_SIZE = 200;

/** `app/schemas.py` `TimeEntryOut`. */
export interface TimeEntry {
  id: string;
  /** The owning project's slug. */
  project: string;
  /** The task's public id (kept after the task is deleted). */
  task_id: string;
  principal_sub: string;
  principal_label: string | null;
  started_at: string;
  /** Null while the timer runs. Set (with `source: "cap"`) once it passed the 12-hour cap. */
  ended_at: string | null;
  /** manual (a timer start), auto (a status change), edit (entered by hand) or cap. */
  source: string;
  note: string | null;
  /** True once invoiced: it can no longer be edited or deleted. */
  locked: boolean;
  version: number;
  created_at: string;
  updated_at: string;
}

/** `GET /me/timer`. `hidden` is present (true) only for a timer in a project you can no longer see. */
export interface MyTimer {
  running: TimeEntry | null;
  hidden?: boolean;
}

/** `POST /me/timer/stop`. */
export interface MyTimerStop {
  stopped: TimeEntry | null;
  hidden?: boolean;
}

export type TimeErrorKind =
  /** JSON 403 from `/me/timer` or `/me/timer/stop`: the account is not a person (agents, or before the backfill). */
  | "not_person"
  /** JSON 403 from a project route: the global group gate (no write access). Not a statement about being a person. */
  | "forbidden"
  /** 401: no verified person (auth off, `API_KEYS` mode, or a session that could not be refreshed). */
  | "no_person"
  /** The edge WAF's non-JSON 403 page: the request was blocked before the API saw it. */
  | "blocked"
  /** 404: missing project or entry, or a project you are not a member of (or, before `/me/timer` said otherwise, not a person). */
  | "not_found"
  /** 409 `timer_running`: your timer runs on another task. See `hidden` / `entry`. */
  | "timer_running"
  /** Any other 409: a finished task, ten people already timing it, an invoiced entry, an edit that would start or stop a timer. */
  | "conflict"
  /** 412: the entry changed since you read it. */
  | "stale"
  /** 422: the server refused the input. */
  | "invalid"
  /** No HTTP answer: the write MAY have committed. */
  | "network"
  /** 5xx or anything else. The outcome of a write is unknown. */
  | "server";

export class TimeRequestError extends ApiError {
  readonly kind: TimeErrorKind;
  /** `timer_running` 409 only: your running entry, when it is in a project you can still see. */
  readonly entry: TimeEntry | null;
  /** `timer_running` 409 only: true when that timer is in a project you can no longer see. */
  readonly hidden: boolean;

  constructor(status: number, message: string, body: unknown, kind: TimeErrorKind) {
    super(status, message, body);
    this.name = "TimeRequestError";
    this.kind = kind;
    const obj = isObject(body) ? body : {};
    this.entry = kind === "timer_running" && isTimeEntry(obj.entry) ? obj.entry : null;
    this.hidden = kind === "timer_running" && obj.hidden === true;
  }
}

/** True when `err` is a {@link TimeRequestError} of one of `kinds`. */
export function isTimeError(err: unknown, ...kinds: TimeErrorKind[]): err is TimeRequestError {
  return err instanceof TimeRequestError && (kinds.length === 0 || kinds.includes(err.kind));
}

/** The pieces of an entry every write needs. */
export type EntryRef = Pick<TimeEntry, "id" | "version">;

/** `If-Match` for an entry version: `"v<version>"`. Refuses a version the server never sends. */
export function entryIfMatch(version: number): string {
  if (!Number.isSafeInteger(version) || version < 1) {
    throw new TimeRequestError(0, "Refusing to write a time entry without a valid version.", { version }, "invalid");
  }
  return `"v${version}"`;
}

// --- calls ---------------------------------------------------------------------

/** `GET /me/timer`. */
export async function getMyTimer(): Promise<MyTimer> {
  const { data } = await send<MyTimer>("GET", "/api/v1/me/timer");
  return { running: isTimeEntry(data?.running) ? data.running : null, ...(data?.hidden === true ? { hidden: true } : {}) };
}

/** `POST /me/timer/stop`: stops whatever timer you have running, in any project. */
export async function stopMyTimer(): Promise<MyTimerStop> {
  const { data } = await send<MyTimerStop>("POST", "/api/v1/me/timer/stop", {});
  return { stopped: isTimeEntry(data?.stopped) ? data.stopped : null, ...(data?.hidden === true ? { hidden: true } : {}) };
}

/**
 * `POST .../tasks/<task>/timer`. `switchTimer: true` stops your timer on any
 * other task and starts this one in one step. Resolves to the running entry
 * (new, or the one already running on this task). Each call sends a fresh
 * `Idempotency-Key`, so the transport's single 401 retry cannot start twice.
 */
export async function startTimer(slug: string, taskId: string, switchTimer: boolean): Promise<TimeEntry> {
  const path = projectPath(slug, "tasks", taskId, "timer");
  const { data } = await send<TimeEntry>("POST", path, { switch: switchTimer }, { "Idempotency-Key": newKey() });
  return requireEntry(data);
}

/** `POST .../time-entries/<id>/stop`: stops exactly that entry of yours (idempotent). */
export async function stopEntry(slug: string, entryId: string): Promise<TimeEntry> {
  const { data } = await send<TimeEntry>("POST", projectPath(slug, "time-entries", entryId, "stop"), {});
  return requireEntry(data);
}

export interface TimeEntryListResult {
  entries: TimeEntry[];
  /** True when more pages exist than {@link TIME_LIST_MAX_PAGES}, or a `Link` could not be followed safely. */
  truncated: boolean;
}

/**
 * `GET .../time-entries?start&end`: every entry that started in the range,
 * following `Link: rel="next"` (never computing offsets) up to
 * {@link TIME_LIST_MAX_PAGES} pages. A `next` link is only followed when it is
 * the same origin and the same list path, so a crafted header cannot send the
 * bearer token elsewhere.
 */
export async function listTimeEntries(slug: string, range: { start: Date; end: Date }): Promise<TimeEntryListResult> {
  const path = projectPath(slug, "time-entries");
  const params = new URLSearchParams({
    start: range.start.toISOString(),
    end: range.end.toISOString(),
    limit: String(TIME_LIST_PAGE_SIZE),
  });
  let url: string | null = `${apiUrl(path)}?${params.toString()}`;
  const entries: TimeEntry[] = [];
  for (let page = 0; url && page < TIME_LIST_MAX_PAGES; page += 1) {
    const res: SendResult<unknown> = await sendUrl<unknown>("GET", url);
    if (Array.isArray(res.data)) entries.push(...res.data.filter(isTimeEntry));
    const hasMore = res.headers?.get("X-Has-More") === "true";
    const next = nextLink(res.headers?.get("Link") ?? null);
    if (!hasMore) return { entries, truncated: false };
    url = next !== null ? resolveListUrl(next, path) : null;
    if (url === null) return { entries, truncated: true };
  }
  return { entries, truncated: url !== null };
}

/** Fields `PATCH .../time-entries/<id>` accepts (`TimeEntryPatchIn`). */
export interface TimeEntryPatch {
  started_at?: string;
  ended_at?: string;
  note?: string | null;
}

/** `PATCH .../time-entries/<id>` with `If-Match` from the version you read. */
export async function patchTimeEntry(slug: string, entry: EntryRef, patch: TimeEntryPatch): Promise<TimeEntry> {
  const path = projectPath(slug, "time-entries", entry.id);
  const ifMatch = entryIfMatch(entry.version);
  const { data } = await send<TimeEntry>("PATCH", path, patch, { "If-Match": ifMatch });
  return requireEntry(data);
}

/** `DELETE .../time-entries/<id>` with `If-Match` from the version you read. */
export async function deleteTimeEntry(slug: string, entry: EntryRef): Promise<void> {
  const path = projectPath(slug, "time-entries", entry.id);
  const ifMatch = entryIfMatch(entry.version);
  await send<void>("DELETE", path, undefined, { "If-Match": ifMatch });
}

// Hook for follow-up 2b70ccec (`GET /me/time-entries`, not built yet): your own
// entries across every project, including projects you have left (human
// decision 2026-11-16). Add `listMyTimeEntries(range)` here, beside
// `listTimeEntries`, and offer it as the "All my projects" source in
// `MyTimePage` (`TimeSource`). Until then a project you have left 404s.

// --- helpers -------------------------------------------------------------------

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Shape check for an entry from the server (the fields the UI reads). */
export function isTimeEntry(value: unknown): value is TimeEntry {
  return (
    isObject(value) &&
    typeof value.id === "string" &&
    typeof value.project === "string" &&
    typeof value.task_id === "string" &&
    typeof value.started_at === "string" &&
    (value.ended_at === null || typeof value.ended_at === "string") &&
    typeof value.version === "number"
  );
}

function requireEntry(data: unknown): TimeEntry {
  if (!isTimeEntry(data)) {
    throw new TimeRequestError(200, "Unexpected time entry shape from the Spec Server API.", undefined, "server");
  }
  return data;
}

/**
 * `/api/v1/projects/<slug>/<parts...>`, each part one encoded segment. An
 * empty, dot-only, or slash-containing part is refused before any request
 * (the same guard as `taskWritePath` in `tasksWrite.ts`).
 */
function projectPath(slug: string, ...parts: string[]): string {
  for (const part of [slug, ...parts]) {
    if (/^\.*$/.test(part) || /[/\\]/.test(part)) {
      throw new TimeRequestError(0, "Refusing an empty, dot-only or slash-containing path segment.", { slug }, "invalid");
    }
  }
  return `/api/v1/projects/${[slug, ...parts].map(encodeURIComponent).join("/")}`;
}

function apiUrl(path: string): string {
  return new URL(path.replace(/^\//, ""), API_BASE.replace(/\/?$/, "/")).toString();
}

/** The `rel="next"` target of a `Link` header, or null. */
export function nextLink(header: string | null): string | null {
  if (!header) return null;
  for (const part of header.split(",")) {
    const match = part.match(/^\s*<([^>]*)>\s*;(.*)$/);
    if (match && /(^|;)\s*rel="?next"?\s*(;|$)/i.test(match[2])) return match[1];
  }
  return null;
}

/**
 * `next` resolved against the API (the server sends a RELATIVE `Link`), as an
 * absolute URL, when it is on the API's origin and the same list path; else
 * null. The resolved URL is what gets fetched: a relative one handed to
 * `fetch` would resolve against the dashboard's origin instead.
 */
function resolveListUrl(next: string, path: string): string | null {
  try {
    const target = new URL(next, apiUrl(path));
    const expected = new URL(apiUrl(path));
    return target.origin === expected.origin && target.pathname === expected.pathname ? target.href : null;
  } catch {
    return null;
  }
}

function newKey(): string {
  const c = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto;
  if (c?.randomUUID) return c.randomUUID();
  return `t-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

async function getToken(): Promise<string | undefined> {
  if (isCognitoConfigured()) return getAccessToken();
  return import.meta.env.VITE_DEV_TOKEN || undefined;
}

interface SendResult<T> {
  data: T;
  headers: Headers | undefined;
}

function send<T>(method: string, path: string, body?: object, extra: Record<string, string> = {}): Promise<SendResult<T>> {
  return sendUrl<T>(method, apiUrl(path), body, extra);
}

async function sendUrl<T>(
  method: string,
  url: string,
  body?: object,
  extra: Record<string, string> = {},
  retried = false,
): Promise<SendResult<T>> {
  const headers: Record<string, string> = { Accept: "application/json", ...extra };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const token = await getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;

  let response: Response;
  try {
    response = await fetch(url, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined });
  } catch (cause) {
    throw new TimeRequestError(0, "Network error contacting the Spec Server API.", cause, "network");
  }

  if (response.status === 401 && !retried && isCognitoConfigured()) {
    if (await recoverFromUnauthorized()) return sendUrl<T>(method, url, body, extra, true);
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
      throw new TimeRequestError(response.status, `Non-JSON response (HTTP ${response.status}).`, undefined, "server");
    }
    return { data: data as T, headers: response.headers };
  }
  throw toTimeError(response.status, data, parsed, isSlugless(url));
}

/** True for `/me/timer` and `/me/timer/stop`: the only routes whose 403 means "not a person". */
function isSlugless(url: string): boolean {
  try {
    return /\/api\/v1\/me\/timer(\/stop)?$/.test(new URL(url).pathname);
  } catch {
    return false;
  }
}

function toTimeError(status: number, data: unknown, parsed: boolean, slugless: boolean): TimeRequestError {
  const obj = isObject(data) ? data : {};
  const message = typeof obj.message === "string" ? obj.message : `Request failed with status ${status}`;
  let kind: TimeErrorKind;
  if (status === 401) kind = "no_person";
  else if (status === 403) kind = !parsed ? "blocked" : slugless ? "not_person" : "forbidden";
  else if (status === 404) kind = "not_found";
  else if (status === 409) kind = obj.code === "timer_running" ? "timer_running" : "conflict";
  else if (status === 412) kind = "stale";
  else if (status === 422) kind = "invalid";
  else kind = "server";
  return new TimeRequestError(status, message, data, kind);
}
