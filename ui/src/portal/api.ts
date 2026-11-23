/**
 * PORTAL-4: the client portal's API client. It reaches ONLY `/api/v1/portal/...`.
 *
 * Built against the PROPOSED PORTAL-2 contract (not yet merged on the server).
 * Every response passes through an allow-list normalizer: only the fields
 * named below are kept, anything else the server sends is dropped before it
 * can reach a component, and every field is treated as optional. A row that
 * lacks a usable `public_id` is dropped rather than shown half-named.
 *
 * Tasks are addressed only by their lowercase `public_id` (a UUID). A malformed
 * slug or id is refused before any request is made, with the same 404-shaped
 * `ApiError` the server would give, so the UI has exactly one "not found".
 */
import { ApiError, requestWithHeaders } from "../api/client";

const PORTAL_BASE = "/api/v1/portal";

/** Lowercase UUID, the only shape a portal task id takes. */
const PUBLIC_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
/** Project slugs: letters, digits, `-`, `_`, `.`; never dot-only. */
const SLUG_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

/** The task statuses the server knows (`app.models.TaskStatus`). */
export const PORTAL_STATUSES = ["todo", "in_progress", "blocked", "deferred", "done", "superseded", "cancelled"] as const;

export const PAGE_SIZE = 50;
/** Longest search we send; the box also caps typing at this. */
export const QUERY_MAX = 200;
/** Longest comment we send (the server's note body limit is 16384). */
export const COMMENT_MAX = 4000;

export interface PortalProject {
  slug: string;
  name: string;
  description: string | null;
}

export interface PortalEpic {
  key: string;
  title: string;
  description: string | null;
}

export interface PortalTaskRow {
  public_id: string;
  title: string;
  status: string | null;
  epic_key: string | null;
  status_entered_at: string | null;
  updated_at: string | null;
  completed_at: string | null;
}

export interface PortalNote {
  body: string;
  created_at: string | null;
  /** Optional in the contract: true for the client's own comments, false for the studio's, absent when unknown. */
  from_you?: boolean;
}

export interface PortalTask extends PortalTaskRow {
  description: string | null;
  created_at: string | null;
  notes: PortalNote[];
}

export interface PortalRelation {
  direction: "outgoing" | "incoming";
  kind: string;
  task_id: string;
  created_at: string | null;
}

export interface PortalStatusInterval {
  status: string;
  entered_at: string | null;
  left_at: string | null;
}

export type ApprovalDecision = "approve" | "request_changes";

export interface PortalApproval {
  decision: ApprovalDecision;
  created_at: string | null;
  /** True for a sign-off you made, false for another user of your client (never who); absent when unknown. */
  from_you?: boolean;
}

export interface PortalTaskPage {
  tasks: PortalTaskRow[];
  /** The `offset` of the next page, read from the `Link: rel="next"` header; null when there is none. */
  nextOffset: number | null;
  /** `X-Total-Count`, when the server sends a sane one. */
  total: number | null;
}

export interface PortalTaskQuery {
  status?: string;
  epic?: string;
  q?: string;
  offset?: number;
}

// ---- path building -----------------------------------------------------------

function notFound(): ApiError {
  return new ApiError(404, "Not found.", undefined);
}

/** True for a lowercase UUID (the only accepted task id). */
export function isPublicId(value: string): boolean {
  return PUBLIC_ID_RE.test(value);
}

export function isSlug(value: string): boolean {
  return SLUG_RE.test(value) && !/^\.+$/.test(value);
}

function projectPath(slug: string): string {
  if (!isSlug(slug)) throw notFound();
  return `${PORTAL_BASE}/projects/${encodeURIComponent(slug)}`;
}

function taskPath(slug: string, publicId: string): string {
  if (!isPublicId(publicId)) throw notFound();
  return `${projectPath(slug)}/tasks/${publicId}`;
}

// ---- normalizers (allow-lists) -----------------------------------------------

function str(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function obj(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

function list(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

export function toProject(raw: unknown): PortalProject | null {
  const o = obj(raw);
  const slug = str(o?.slug);
  if (!o || !slug || !isSlug(slug)) return null;
  return { slug, name: str(o.name) || slug, description: str(o.description) };
}

export function toEpic(raw: unknown): PortalEpic | null {
  const o = obj(raw);
  const key = str(o?.key);
  if (!o || !key) return null;
  return { key, title: str(o.title) || key, description: str(o.description) };
}

function lowerId(value: unknown): string | null {
  const id = str(value)?.toLowerCase() ?? null;
  return id && isPublicId(id) ? id : null;
}

export function toTaskRow(raw: unknown): PortalTaskRow | null {
  const o = obj(raw);
  const id = lowerId(o?.public_id);
  if (!o || !id) return null;
  return {
    public_id: id,
    title: str(o.title) || "Untitled",
    status: str(o.status),
    epic_key: str(o.epic_key),
    status_entered_at: str(o.status_entered_at),
    updated_at: str(o.updated_at),
    completed_at: str(o.completed_at),
  };
}

export function toNote(raw: unknown): PortalNote | null {
  const o = obj(raw);
  const body = str(o?.body);
  if (!o || body === null) return null;
  const note: PortalNote = { body, created_at: str(o.created_at) };
  if (typeof o.from_you === "boolean") note.from_you = o.from_you;
  return note;
}

export function toTask(raw: unknown): PortalTask | null {
  const row = toTaskRow(raw);
  const o = obj(raw);
  if (!row || !o) return null;
  return {
    ...row,
    description: str(o.description),
    created_at: str(o.created_at),
    notes: list(o.notes).map(toNote).filter((n): n is PortalNote => n !== null),
  };
}

export function toRelation(raw: unknown): PortalRelation | null {
  const o = obj(raw);
  const id = lowerId(o?.task_id);
  const direction = str(o?.direction);
  if (!o || !id || (direction !== "outgoing" && direction !== "incoming")) return null;
  return { direction, kind: str(o.kind) || "relates", task_id: id, created_at: str(o.created_at) };
}

export function toInterval(raw: unknown): PortalStatusInterval | null {
  const o = obj(raw);
  const status = str(o?.status);
  if (!o || !status) return null;
  return { status, entered_at: str(o.entered_at), left_at: str(o.left_at) };
}

export function toApproval(raw: unknown): PortalApproval | null {
  const o = obj(raw);
  const decision = str(o?.decision);
  if (!o || (decision !== "approve" && decision !== "request_changes")) return null;
  const approval: PortalApproval = { decision, created_at: str(o.created_at) };
  if (typeof o.from_you === "boolean") approval.from_you = o.from_you;
  return approval;
}

function keep<T>(rows: unknown, fn: (raw: unknown) => T | null): T[] {
  return list(rows).map(fn).filter((r): r is T => r !== null);
}

// ---- pagination headers ------------------------------------------------------

/**
 * The `offset` of the `rel="next"` entry in a `Link` header, or null. Only the
 * offset is read: the UI never follows the URL itself, so a header pointing
 * anywhere else cannot redirect a request off the portal.
 */
export function nextOffsetFromLink(link: string | null | undefined): number | null {
  if (!link) return null;
  for (const part of link.split(",")) {
    const match = part.match(/<([^>]*)>\s*;(.*)$/);
    if (!match || !/rel="?next"?/i.test(match[2])) continue;
    try {
      const value = new URL(match[1], "https://portal.invalid/").searchParams.get("offset");
      const n = value === null ? NaN : Number(value);
      return Number.isSafeInteger(n) && n >= 0 ? n : null;
    } catch {
      return null;
    }
  }
  return null;
}

function totalFrom(headers: Headers | undefined): number | null {
  const raw = headers?.get?.("X-Total-Count");
  const n = raw == null ? NaN : Number(raw);
  return Number.isSafeInteger(n) && n >= 0 ? n : null;
}

// ---- calls -------------------------------------------------------------------

export async function listPortalProjects(): Promise<PortalProject[]> {
  const { data } = await requestWithHeaders<unknown>(`${PORTAL_BASE}/projects`);
  return keep(data, toProject);
}

export async function getPortalProject(slug: string): Promise<PortalProject> {
  const { data } = await requestWithHeaders<unknown>(projectPath(slug));
  const project = toProject(data);
  if (!project) throw notFound();
  return project;
}

export async function listPortalEpics(slug: string): Promise<PortalEpic[]> {
  const { data } = await requestWithHeaders<unknown>(`${projectPath(slug)}/epics`);
  return keep(data, toEpic);
}

/** Drop filter values the server would reject, so a crafted link degrades to "no filter". */
export function cleanTaskQuery(query: PortalTaskQuery): PortalTaskQuery {
  const out: PortalTaskQuery = {};
  if (query.status && (PORTAL_STATUSES as readonly string[]).includes(query.status)) out.status = query.status;
  if (query.epic && query.epic.length <= 64) out.epic = query.epic;
  const q = query.q?.trim().slice(0, QUERY_MAX);
  if (q) out.q = q;
  if (query.offset && Number.isInteger(query.offset) && query.offset > 0) out.offset = query.offset;
  return out;
}

export async function listPortalTasks(slug: string, query: PortalTaskQuery = {}): Promise<PortalTaskPage> {
  const params = { ...cleanTaskQuery(query), limit: PAGE_SIZE };
  const { data, headers } = await requestWithHeaders<unknown>(`${projectPath(slug)}/tasks`, { params });
  const tasks = keep(data, toTaskRow);
  const hasMore = headers?.get?.("X-Has-More");
  const next = nextOffsetFromLink(headers?.get?.("Link"));
  return {
    tasks,
    // Trust the Link header for the next page; an explicit X-Has-More: false wins.
    nextOffset: hasMore === "false" ? null : next,
    total: totalFrom(headers),
  };
}

export async function getPortalTask(slug: string, publicId: string): Promise<PortalTask> {
  const { data } = await requestWithHeaders<unknown>(taskPath(slug, publicId));
  const task = toTask(data);
  if (!task) throw notFound();
  return task;
}

export async function listPortalRelations(slug: string, publicId: string): Promise<PortalRelation[]> {
  const { data } = await requestWithHeaders<unknown>(`${taskPath(slug, publicId)}/relations`);
  return keep(data, toRelation);
}

export async function listPortalStatusHistory(slug: string, publicId: string): Promise<PortalStatusInterval[]> {
  const { data } = await requestWithHeaders<unknown>(`${taskPath(slug, publicId)}/status-history`);
  return keep(data, toInterval);
}

export async function postPortalComment(slug: string, publicId: string, body: string): Promise<PortalNote> {
  const { data } = await requestWithHeaders<unknown>(`${taskPath(slug, publicId)}/comments`, {
    method: "POST",
    body: { body },
  });
  // The client wrote it, whatever the response says about authorship.
  return { ...(toNote(data) ?? { body, created_at: null }), from_you: true };
}

export async function postPortalApproval(
  slug: string,
  publicId: string,
  decision: ApprovalDecision,
  comment?: string,
): Promise<PortalApproval> {
  const payload: { decision: ApprovalDecision; comment?: string } = { decision };
  const trimmed = comment?.trim();
  if (trimmed) payload.comment = trimmed;
  const { data } = await requestWithHeaders<unknown>(`${taskPath(slug, publicId)}/approvals`, {
    method: "POST",
    body: payload,
  });
  // The client made it, whatever the response says.
  return { ...(toApproval(data) ?? { decision, created_at: null }), from_you: true };
}

/**
 * The latest sign-off on a task made as your client (yours or a colleague's), or
 * null when there is none. The server lists newest first, so one row is enough.
 * Only the decision, its time and `from_you` are kept: never who, never the note.
 */
export async function getLatestPortalApproval(slug: string, publicId: string): Promise<PortalApproval | null> {
  const { data } = await requestWithHeaders<unknown>(`${taskPath(slug, publicId)}/approvals`, { params: { limit: 1 } });
  return keep(data, toApproval)[0] ?? null;
}

const DAY_PARAM_RE = /^\d{4}-\d{2}-\d{2}$/;

/**
 * PORTAL-5: the raw billing summary (PORTAL-3), for `billing.ts` to normalise.
 * Only well-formed `YYYY-MM-DD` dates are sent; anything else is left to the
 * server's default. Fetched with `cache: "no-store"`: client money never goes
 * into the browser's HTTP cache.
 */
export async function getPortalBilling(slug: string, range: { from?: string; to?: string } = {}): Promise<unknown> {
  const params: { from?: string; to?: string } = {};
  if (range.from && DAY_PARAM_RE.test(range.from)) params.from = range.from;
  if (range.to && DAY_PARAM_RE.test(range.to)) params.to = range.to;
  const { data } = await requestWithHeaders<unknown>(`${projectPath(slug)}/billing`, { params, cache: "no-store" });
  return data;
}

/**
 * True when an error should read as "not found": a 404, an id we refused to
 * send, or a 403. A 403 is folded in so that a "this exists but is not yours"
 * refusal can never look different from a missing page (no existence oracle),
 * even if the server ever answered one with 403. The cost: an edge-WAF 403 also
 * reads as "not found" in the portal.
 */
export function isNotFound(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 404 || err.status === 403);
}
