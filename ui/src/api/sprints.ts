/**
 * Sprints for the dashboard (SPRINT-17; `AGENTS_API.md` → "Sprints — versioned,
 * one active per project", `SPRINTS_DEEPDIVE.md` §5, §8).
 *
 * Reads go through `requestWithHeaders` (they need `Link`/`X-Has-More`); writes
 * go through the task-write transport (`writeJson`), so failures are the same
 * typed errors (`TaskConflictError` with the server's string `code`, 403, 404,
 * network) and `taskWriteFailure`/`sprintWriteFailure` map them to copy.
 *
 * `GET /sprints` is paged. {@link listSprints} follows the `Link: rel="next"`
 * header until `X-Has-More` is false (never `offset + limit`), only to a URL on
 * the same API origin and the same project's `/sprints` route, and stops after
 * {@link SPRINT_PAGE_CAP} pages (then `truncated` is true).
 */
import { ApiError, requestWithHeaders } from "./client";
import { ifMatchFor, writeJson } from "./tasksWrite";
import type { Epic } from "./types";

const API_BASE = import.meta.env.VITE_API_BASE ?? "http://localhost:8080";

/** `planned → active → closing → closed`, or `planned → cancelled`. The backlog sprint is always `active`. */
export type SprintState = "planned" | "active" | "closing" | "closed" | "cancelled";

/** `app/schemas.py` `SprintOut`. */
export interface Sprint {
  public_id: string;
  key: string;
  name: string;
  goal: string | null;
  /** `YYYY-MM-DD`; null for the backlog sprint. */
  start_date: string | null;
  end_date: string | null;
  state: SprintState | (string & {});
  kind: "iteration" | "backlog" | (string & {});
  /** The target milestone's key; null for the backlog sprint. */
  milestone: string | null;
  carry_over_to: string | null;
  closed_at: string | null;
  version: number;
  created_at: string;
  updated_at: string;
}

/** The backlog sprint's reserved key: sendable as a task's `sprint` before it exists (created on first use). */
export const BACKLOG_SPRINT = "backlog";

/** Most pages {@link listSprints} reads (200 rows each). */
export const SPRINT_PAGE_CAP = 10;
const PAGE_LIMIT = 200;

export interface SprintListQuery {
  state?: SprintState;
  kind?: "iteration" | "backlog";
  milestone?: string;
}

export interface SprintList {
  sprints: Sprint[];
  /** More pages remained after {@link SPRINT_PAGE_CAP}, or a `next` link was refused. */
  truncated: boolean;
}

function segment(part: string): string {
  if (/^\.*$/.test(part) || /[/\\]/.test(part)) {
    throw new ApiError(0, "Refusing an empty, dot-only or slash-containing path segment.", { part });
  }
  return encodeURIComponent(part);
}

/** The `rel="next"` target of a `Link` header, or null. */
export function nextLink(header: string | null | undefined): string | null {
  if (!header) return null;
  for (const part of header.split(",")) {
    const m = /^\s*<([^>]*)>\s*;(.*)$/.exec(part);
    if (m && /(^|;)\s*rel="?next"?\s*(;|$)/i.test(m[2])) return m[1];
  }
  return null;
}

/**
 * A `next` link as a path + query to request, or null when it leaves the API
 * origin or this project's `/sprints` route (never followed: a header is not
 * a licence to send the bearer token anywhere).
 */
export function safeNextPath(link: string, slug: string, base = API_BASE, resource: "sprints" | "milestones" = "sprints"): string | null {
  let url: URL;
  let origin: URL;
  try {
    origin = new URL(base);
    url = new URL(link, origin);
  } catch {
    return null;
  }
  if (url.origin !== origin.origin) return null;
  if (url.pathname !== `/api/v1/projects/${encodeURIComponent(slug)}/${resource}`) return null;
  return `${url.pathname}${url.search}`;
}

function matchesQuery(s: Sprint, query: SprintListQuery): boolean {
  if (typeof s !== "object" || s === null) return false;
  if (query.state !== undefined && s.state !== query.state) return false;
  if (query.kind !== undefined && s.kind !== query.kind) return false;
  if (query.milestone !== undefined && s.milestone !== query.milestone) return false;
  return true;
}

/** `GET .../sprints` (every page): the backlog sprint first, then by `start_date`, then key. */
export async function listSprints(slug: string, query: SprintListQuery = {}): Promise<SprintList> {
  const sprints: Sprint[] = [];
  let path = `/api/v1/projects/${segment(slug)}/sprints`;
  let params: object | undefined = { ...query, limit: PAGE_LIMIT };
  for (let page = 0; page < SPRINT_PAGE_CAP; page++) {
    const { data, headers } = await requestWithHeaders<Sprint[]>(path, { params });
    // Re-apply the filter: a `next` link is the server's URL, and a page that lost the query must not mix states in.
    if (Array.isArray(data)) sprints.push(...data.filter((s) => matchesQuery(s, query)));
    if (headers?.get?.("X-Has-More") !== "true") return { sprints, truncated: false };
    const link = nextLink(headers?.get?.("Link"));
    if (link === null) return { sprints, truncated: true };
    const next = safeNextPath(link, slug);
    if (next === null) return { sprints, truncated: true };
    path = next;
    params = undefined;
  }
  return { sprints, truncated: true };
}

/**
 * The sprints a task or epic can JOIN: planned and active (the backlog
 * included), in the server's order. Two reads, in parallel.
 */
export async function listOpenSprints(slug: string): Promise<SprintList> {
  const [active, planned] = await Promise.all([listSprints(slug, { state: "active" }), listSprints(slug, { state: "planned" })]);
  return { sprints: [...active.sprints, ...planned.sprints], truncated: active.truncated || planned.truncated };
}

/** `POST .../sprints` body for an iteration (`app/schemas.py` `SprintIn`); `kind` is omitted (iteration). */
export interface SprintCreateBody {
  key: string;
  name: string;
  goal?: string;
  /** `YYYY-MM-DD` calendar dates, sent as typed (no time zone). */
  start_date: string;
  end_date: string;
  /** An OPEN milestone's key. */
  milestone: string;
}

/** `PATCH .../sprints/{key}` body (`SprintPatch`): `key`, `kind`, `state` or anything else is 422. */
export interface SprintPatchBody {
  name?: string;
  goal?: string | null;
  start_date?: string;
  end_date?: string;
  milestone?: string;
}

/**
 * `POST .../sprints` (SPRINT-22): 201, `state: planned`. 404 `Milestone not
 * found.`, 409 `milestone_closed`, 409 numeric-`code` for a duplicate key, 422
 * for a reserved key (`backlog`, `none`, `active`) or `end_date` before
 * `start_date`.
 */
export async function createSprint(slug: string, body: SprintCreateBody): Promise<Sprint> {
  return writeJson<Sprint>("POST", `/api/v1/projects/${segment(slug)}/sprints`, body);
}

/**
 * `PATCH .../sprints/{key}` (SPRINT-22) with `If-Match` from the version read,
 * always. 412 stale; 409 `sprint_not_open` (dates once closing, closed or
 * cancelled), `sprint_not_planned` (milestone once started), `sprint_is_backlog`
 * (the backlog's dates or milestone), `milestone_closed`; 422 bad dates.
 */
export async function updateSprint(slug: string, seen: Pick<Sprint, "key" | "version">, patch: SprintPatchBody): Promise<Sprint> {
  return writeJson<Sprint>("PATCH", `/api/v1/projects/${segment(slug)}/sprints/${segment(seen.key)}`, patch, ifMatchFor(seen.version));
}

/** `POST .../epics/{key}/sprints {"sprint"}`: idempotent; resolves to the epic with its new `sprints`. */
export function addEpicSprint(slug: string, epicKey: string, sprint: string): Promise<Epic> {
  return writeJson<Epic>("POST", `/api/v1/projects/${segment(slug)}/epics/${segment(epicKey)}/sprints`, { sprint });
}

/** `DELETE .../epics/{key}/sprints/{sprint}`: idempotent; resolves to the epic with its new `sprints`. */
export function removeEpicSprint(slug: string, epicKey: string, sprint: string): Promise<Epic> {
  return writeJson<Epic>("DELETE", `/api/v1/projects/${segment(slug)}/epics/${segment(epicKey)}/sprints/${segment(sprint)}`, undefined);
}

/** `GET .../sprints/{key}`. */
export async function getSprint(slug: string, key: string): Promise<Sprint> {
  const { data } = await requestWithHeaders<Sprint>(`/api/v1/projects/${segment(slug)}/sprints/${segment(key)}`);
  return data;
}

/**
 * `POST .../sprints/{key}/start` (SPRINT-18): `planned → active`, with
 * `If-Match` from the version read (always: without it a retried start is a
 * 409 whether or not the first landed). No body. Refusals are typed like task
 * writes: 409 `TaskConflictError` with `code` `sprint_active_exists` (body
 * `active_sprint`), `sprint_not_planned` or `sprint_is_backlog`; 412 stale.
 * A start cannot be undone until closing exists (SPRINT-9).
 */
export async function startSprint(slug: string, sprint: Pick<Sprint, "key" | "version">): Promise<Sprint> {
  const path = `/api/v1/projects/${segment(slug)}/sprints/${segment(sprint.key)}/start`;
  return writeJson<Sprint>("POST", path, undefined, ifMatchFor(sprint.version));
}

/** `POST .../sprints/{key}/close` answer: the sprint plus this request's sweep counts. */
export interface SprintCloseResult extends Sprint {
  /** Tasks THIS request moved to `carry_over_to`. */
  carried: number;
  stayed_done: number;
  stayed_excluded: number;
  /** false (HTTP 202): out of time, re-send the SAME request. */
  complete: boolean;
}

/**
 * `POST .../sprints/{key}/close` (SPRINT-9): `active → closing → closed`,
 * moving every unfinished task to `carryOverTo` (a sprint key or `backlog`).
 * Omitted: the server picks the milestone's ONE other planned sprint, or
 * answers 422 `carry_over_target_required` when there is unfinished work and
 * no such sprint. Resumable: `complete: false` (202), a 503 or a timeout means
 * re-send the SAME request (same target, same `If-Match`; a resume does not
 * check it). Refusals are typed like task writes: 409 `TaskConflictError`
 * (`sprint_not_active`, `close_in_progress` with `carry_over_to`,
 * `sprint_not_open`, `sprint_is_backlog`, `carry_over_cross_milestone`), 422 `ApiError` with a string
 * `code` (`carry_over_target_required`, `carry_over_target_invalid`), 412.
 */
export async function closeSprint(
  slug: string,
  sprint: Pick<Sprint, "key" | "version">,
  carryOverTo?: string,
  confirmCrossMilestone?: boolean,
): Promise<SprintCloseResult> {
  const path = `/api/v1/projects/${segment(slug)}/sprints/${segment(sprint.key)}/close`;
  // A target in another milestone (or Backlog) is 409 `carry_over_cross_milestone` unless confirmed on this send.
  const body =
    carryOverTo === undefined && !confirmCrossMilestone
      ? undefined
      : { ...(carryOverTo === undefined ? {} : { carry_over_to: carryOverTo }), ...(confirmCrossMilestone ? { confirm_cross_milestone: true } : {}) };
  return writeJson<SprintCloseResult>("POST", path, body, ifMatchFor(sprint.version));
}

/** The sprint fields of a close answer, without this request's counts (to store in the sprint list). */
export function sprintOf(result: SprintCloseResult): Sprint {
  const { carried: _c, stayed_done: _d, stayed_excluded: _e, complete: _x, ...sprint } = result;
  return sprint;
}
