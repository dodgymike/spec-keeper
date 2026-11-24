/**
 * Milestones for the dashboard (SPRINT-19; `AGENTS_API.md` → "Milestones —
 * versioned, unlike epics" and "Read progress (SPRINT-10)").
 *
 * `listMilestones` follows `Link: rel="next"` exactly as `listSprints` does
 * (same origin, this project's `/milestones` path only, page cap).
 *
 * `getMilestoneProgress` is EXPENSIVE on the server (about one read unit per
 * task in scope) and rate-limited per person (30 a minute, shared with sprint
 * progress): call it at most once per milestone per page load, never on a
 * timer. The view
 * computes progress from the delta-synced task list instead, and asks the
 * server only when that list may be incomplete (`lib/milestoneProgress.ts`).
 */
import { ApiError, requestWithHeaders } from "./client";
import { nextLink, safeNextPath } from "./sprints";
import { ifMatchFor, writeJson } from "./tasksWrite";

/** `app/schemas.py` `MilestoneOut`. */
export interface Milestone {
  public_id: string;
  key: string;
  title: string;
  description: string | null;
  /** `YYYY-MM-DD` or null; informational. */
  due_date: string | null;
  state: "open" | "closed" | (string & {});
  version: number;
  created_at: string;
  updated_at: string;
}

/** The open-work split every progress body carries (`by_status`); always sums to `open`. */
export interface ProgressByStatus {
  todo: number;
  in_progress: number;
  blocked: number;
  deferred: number;
  other: number;
}

/** Counts shared by a milestone's progress and each of its sprint rows. */
export interface ProgressCounts {
  total: number;
  done: number;
  /** cancelled + superseded: out of the denominator. */
  excluded: number;
  open: number;
  by_status: ProgressByStatus;
  /** 100 * done / (total - excluded), one decimal; null when nothing is countable. */
  percent_done: number | null;
}

export interface SprintProgressRow extends ProgressCounts {
  sprint: string;
  sprint_id: string | null;
  name: string;
  state: string;
  start_date: string | null;
  end_date: string | null;
}

/** `GET .../milestones/{key}/progress`. */
export interface MilestoneProgress extends ProgressCounts {
  milestone: string;
  milestone_id: string | null;
  title: string;
  state: string;
  due_date: string | null;
  by_sprint: SprintProgressRow[];
}

export const MILESTONE_PAGE_CAP = 10;
const PAGE_LIMIT = 200;

function segment(part: string): string {
  if (/^\.*$/.test(part) || /[/\\]/.test(part)) {
    throw new ApiError(0, "Refusing an empty, dot-only or slash-containing path segment.", { part });
  }
  return encodeURIComponent(part);
}

/** `GET .../milestones` (every page), by key. */
export async function listMilestones(slug: string): Promise<{ milestones: Milestone[]; truncated: boolean }> {
  const milestones: Milestone[] = [];
  let path = `/api/v1/projects/${segment(slug)}/milestones`;
  let params: object | undefined = { limit: PAGE_LIMIT };
  for (let page = 0; page < MILESTONE_PAGE_CAP; page++) {
    const { data, headers } = await requestWithHeaders<Milestone[]>(path, { params });
    if (Array.isArray(data)) milestones.push(...data.filter((m) => typeof m === "object" && m !== null && typeof m.key === "string"));
    if (headers?.get?.("X-Has-More") !== "true") return { milestones, truncated: false };
    const link = nextLink(headers?.get?.("Link"));
    const next = link === null ? null : safeNextPath(link, slug, undefined, "milestones");
    if (next === null) return { milestones, truncated: true };
    path = next;
    params = undefined;
  }
  return { milestones, truncated: true };
}

function isCounts(v: unknown): boolean {
  if (typeof v !== "object" || v === null) return false;
  const c = v as Record<string, unknown>;
  const n = (x: unknown) => typeof x === "number" && Number.isFinite(x);
  const bs = c.by_status as Record<string, unknown> | null;
  return (
    n(c.total) && n(c.done) && n(c.excluded) && n(c.open) &&
    (c.percent_done === null || n(c.percent_done)) &&
    typeof bs === "object" && bs !== null &&
    ["todo", "in_progress", "blocked", "deferred", "other"].every((k) => n(bs[k]))
  );
}

/** True when `v` has the shape the page renders (a malformed body must never blank the page). */
export function isMilestoneProgress(v: unknown): v is MilestoneProgress {
  if (!isCounts(v)) return false;
  const p = v as Record<string, unknown>;
  return (
    typeof p.milestone === "string" &&
    typeof p.title === "string" &&
    Array.isArray(p.by_sprint) &&
    p.by_sprint.every((r) => {
      const row = r as Record<string, unknown>;
      const day = (v: unknown) => v === null || typeof v === "string";
      return (
        isCounts(r) &&
        typeof row.sprint === "string" &&
        typeof row.name === "string" &&
        typeof row.state === "string" &&
        day(row.start_date) &&
        day(row.end_date)
      );
    })
  );
}

/**
 * `GET .../milestones/{key}/progress`: at most once per milestone per page
 * load. 429 (rate limit) and 503 (retry) arrive as `ApiError`; a body of the
 * wrong shape is an `ApiError` too (status 200), never rendered.
 */
export async function getMilestoneProgress(slug: string, key: string): Promise<MilestoneProgress> {
  const { data } = await requestWithHeaders<unknown>(`/api/v1/projects/${segment(slug)}/milestones/${segment(key)}/progress`);
  if (!isMilestoneProgress(data)) throw new ApiError(200, "Malformed progress response.", undefined);
  return data;
}

/** `POST .../milestones` body (`app/schemas.py` `MilestoneIn`); the dashboard never sends `state` on create. */
export interface MilestoneCreateBody {
  key: string;
  title: string;
  description?: string;
  due_date?: string;
}

/** `PATCH .../milestones/{key}` body (`MilestonePatch`): any other field is 422. */
export interface MilestonePatchBody {
  title?: string;
  description?: string | null;
  due_date?: string | null;
  state?: "open" | "closed";
}

/** `GET .../milestones/{key}`. */
export async function getMilestone(slug: string, key: string): Promise<Milestone> {
  const { data } = await requestWithHeaders<Milestone>(`/api/v1/projects/${segment(slug)}/milestones/${segment(key)}`);
  return data;
}

/** `POST .../milestones` (SPRINT-22): 201; a duplicate key is a 409 with the numeric `code`. */
export async function createMilestone(slug: string, body: MilestoneCreateBody): Promise<Milestone> {
  return writeJson<Milestone>("POST", `/api/v1/projects/${segment(slug)}/milestones`, body);
}

/**
 * `PATCH .../milestones/{key}` (SPRINT-22) with `If-Match` from the version
 * read, ALWAYS (without it the server skips the check). 412 stale; 409
 * `milestone_has_open_sprints` when closing a milestone a planned, active or
 * closing sprint still targets.
 */
export async function updateMilestone(slug: string, seen: Pick<Milestone, "key" | "version">, patch: MilestonePatchBody): Promise<Milestone> {
  const path = `/api/v1/projects/${segment(slug)}/milestones/${segment(seen.key)}`;
  return writeJson<Milestone>("PATCH", path, patch, ifMatchFor(seen.version));
}
