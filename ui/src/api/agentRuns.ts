/**
 * Agent-run reads for the dashboard, over the CCPLUGIN-12/13 routes
 * (`app/blueprints/telemetry.py`, `AGENTS_API.md` → "Read runs and the summary
 * (CCPLUGIN-12/13)"):
 *
 * - `GET /projects/<slug>/agent-runs/summary?group_by=agent&from&to`: totals.
 * - `GET /projects/<slug>/agent-runs?agent&model&from&to&limit&offset`: a page
 *   of runs, newest first, with `X-Has-More` and a `Link` (rel="next").
 *
 * WHO MAY READ. Human members of the project. An agent token, or the shared
 * `API_KEYS` mode, gets a JSON 403 (`forbidden`); a non-member or a missing
 * project the 404 (`denied`), which does not say which.
 *
 * MONEY HYGIENE. Tokens, cost and human-wait time are ABSENT from a body when
 * the caller has no billing on the project; the parsers below copy them only
 * when they are there and well-formed, never invent them. Every request is
 * `cache: "no-store"`, nothing is written to storage, nothing logs a token or a
 * body. Failures are {@link AgentRunRequestError}s: map `kind` to copy, never
 * render `message`.
 */
import { ApiError } from "./client";

import { getAccessToken, isCognitoConfigured, recoverFromUnauthorized } from "../auth/session";

const API_BASE = import.meta.env.VITE_API_BASE ?? "http://localhost:8080";

/** The page size the dashboard asks for (the server allows 1-200). */
export const RUN_PAGE_SIZE = 50;
/** The deepest `offset` the server accepts (`telemetry.MAX_RUNS_READ`). */
export const MAX_RUN_OFFSET = 5000;

/** Token counts (not request counts) that make up a "tokens" total. */
export const TOKEN_KEYS = ["input", "output", "thinking", "cache_write_5m", "cache_write_1h", "cache_read"] as const;

/** Server-priced cost (`AgentRunCostOut`). Billing only. */
export interface AgentRunCost {
  /** Integer minor units per ISO 4217 currency. */
  costs: Record<string, number>;
  /** Price classes with no price in force: not counted, NOT priced at 0. */
  unpriced: string[];
}

/** One run (`AgentRunOut`), the fields the page shows. */
export interface AgentRun {
  run_id: string;
  task_id: string | null;
  task_missing: boolean;
  agent_label: string | null;
  status: string;
  started_at: string;
  ended_at: string | null;
  wall_seconds: number | null;
  active_seconds: number | null;
  models: string[];
  prompt_count: number | null;
  /** Tool errors (all tools) + API errors + refusals + test failures + hook errors + dropped spool entries. */
  error_count: number;
  /** Billing only: the token total over {@link TOKEN_KEYS}, every price class. */
  tokens?: number;
  /** Billing only. */
  cost?: AgentRunCost;
}

/** A summary row or the totals (`AgentRunSummaryRowOut`). */
export interface AgentRunTotals {
  /** The group value; null is the unattributed row; absent on totals. */
  key?: string | null;
  runs: number;
  wall_seconds: number;
  active_seconds: number;
  human_prompts: number;
  marked_corrections: number;
  interrupts: number;
  tool_denials: number;
  error_count: number;
  models: string[];
  /** Billing only. */
  human_wait_seconds?: number;
  /** Billing only: the token total over {@link TOKEN_KEYS}, every model. */
  tokens?: number;
  /** Billing only. */
  cost?: AgentRunCost;
}

export interface AgentRunSummary {
  rows: AgentRunTotals[];
  totals: AgentRunTotals;
  runs_read: number;
}

export interface AgentRunPage {
  runs: AgentRun[];
  hasMore: boolean;
  /** The next page's offset from the `Link` header, or null when there is none to follow. */
  nextOffset: number | null;
}

/** The run-list filters, as the API takes them (`from`/`to` are ISO instants). */
export interface AgentRunQuery {
  from: string;
  to: string;
  agent?: string;
  model?: string;
  offset?: number;
}

export type AgentRunErrorKind =
  /** JSON 403: an agent token, or shared API_KEYS mode. Reads are for people. */
  | "forbidden"
  /** The edge WAF's non-JSON 403 page. */
  | "blocked"
  /** 404: no such project, or not a member; the server does not say which. */
  | "denied"
  /** 401: not signed in, or a session that could not be refreshed. */
  | "signed_out"
  /** 422 `code: too_many_runs`: over 5,000 runs to read; narrow the range. Never a partial result. */
  | "too_many_runs"
  /** Any other 422: filters the server refused. */
  | "invalid"
  /** 503: storage busy or the read deadline; retry. */
  | "unavailable"
  /** No HTTP answer. */
  | "network"
  /** 5xx, a body of the wrong shape, or anything else. */
  | "server";

export class AgentRunRequestError extends ApiError {
  readonly kind: AgentRunErrorKind;

  constructor(status: number, message: string, kind: AgentRunErrorKind) {
    // The body is deliberately not kept.
    super(status, message, undefined);
    this.name = "AgentRunRequestError";
    this.kind = kind;
  }
}

export function isAgentRunError(err: unknown, ...kinds: AgentRunErrorKind[]): err is AgentRunRequestError {
  return err instanceof AgentRunRequestError && (kinds.length === 0 || kinds.includes(err.kind));
}

/** The `group_by` values the summary route accepts (`AgentRunSummaryQuery`). */
export type AgentRunGroupBy = "task" | "epic" | "agent" | "model" | "day";

/** The totals for runs that started in `[from, to)`, grouped by agent unless `groupBy` says otherwise. */
export async function fetchAgentRunSummary(
  slug: string,
  range: { from: string; to: string },
  signal?: AbortSignal,
  groupBy: AgentRunGroupBy = "agent",
): Promise<AgentRunSummary> {
  const res = await send(runsUrl(slug, "/summary", { group_by: groupBy, from: range.from, to: range.to }), signal);
  const summary = parseSummary(await json(res));
  if (!summary) throw new AgentRunRequestError(res.status, "Unexpected summary shape.", "server");
  return summary;
}

/** One page of runs, newest first. */
export async function fetchAgentRuns(slug: string, q: AgentRunQuery, signal?: AbortSignal): Promise<AgentRunPage> {
  const params: Record<string, string> = { from: q.from, to: q.to, limit: String(RUN_PAGE_SIZE), offset: String(q.offset ?? 0) };
  if (q.agent) params.agent = q.agent;
  if (q.model) params.model = q.model;
  const res = await send(runsUrl(slug, "", params), signal);
  const data = await json(res);
  if (!Array.isArray(data)) throw new AgentRunRequestError(res.status, "Unexpected run list shape.", "server");
  const runs = data.map(parseRun).filter((r): r is AgentRun => r !== null);
  const hasMore = (res.headers.get("X-Has-More") ?? "").trim().toLowerCase() === "true";
  return { runs, hasMore, nextOffset: hasMore ? nextOffsetFromLink(res.headers.get("Link")) : null };
}

export function runsUrl(slug: string, suffix: "" | "/summary", params: Record<string, string>): string {
  if (!slug || /^\.*$/.test(slug) || /[/\\]/.test(slug)) {
    throw new AgentRunRequestError(0, "Refusing an empty, dot-only or slash-containing slug.", "invalid");
  }
  const url = new URL(`api/v1/projects/${encodeURIComponent(slug)}/agent-runs${suffix}`, API_BASE.replace(/\/?$/, "/"));
  url.search = new URLSearchParams(params).toString();
  return url.toString();
}

/**
 * The `offset` of the `rel="next"` target of a `Link` header, or null. The
 * server's next page is followed, never computed as offset + limit
 * (`AGENTS_API.md` → "Paging").
 */
export function nextOffsetFromLink(header: string | null): number | null {
  if (!header) return null;
  for (const part of header.split(",")) {
    const m = /^\s*<([^>]*)>\s*;(.*)$/.exec(part);
    if (!m || !/(^|;)\s*rel\s*=\s*"?next"?\s*(;|$)/i.test(m[2])) continue;
    try {
      const raw = new URL(m[1], "http://link.invalid/").searchParams.get("offset");
      if (raw === null || !/^\d{1,5}$/.test(raw)) return null;
      const n = Number(raw);
      return n <= MAX_RUN_OFFSET ? n : null;
    } catch {
      return null;
    }
  }
  return null;
}

// --- parsing -------------------------------------------------------------------

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function count(value: unknown): number {
  return isCount(value) ? value : 0;
}

function optCount(value: unknown): number | null {
  return isCount(value) ? value : null;
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

function optString(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

/** The sum of {@link TOKEN_KEYS} over a `{class-or-model: {count-name: n}}` map, or undefined when absent. */
export function tokenTotal(value: unknown): number | undefined {
  if (!isObject(value)) return undefined;
  let total = 0;
  for (const counts of Object.values(value)) {
    if (!isObject(counts)) continue;
    for (const k of TOKEN_KEYS) total += count(counts[k]);
  }
  return total;
}

function parseCost(value: unknown): AgentRunCost | undefined {
  if (!isObject(value) || !isObject(value.costs)) return undefined;
  const costs: Record<string, number> = {};
  for (const [cur, minor] of Object.entries(value.costs)) {
    if (/^[A-Z]{3}$/.test(cur) && typeof minor === "number" && Number.isSafeInteger(minor)) costs[cur] = minor;
  }
  return { costs, unpriced: strings(value.unpriced) };
}

function runErrorCount(value: unknown): number {
  if (!isObject(value)) return 0;
  let total = 0;
  if (isObject(value.tool_errors)) for (const n of Object.values(value.tool_errors)) total += count(n);
  for (const k of ["api_errors", "refusals", "test_failures", "hook_errors", "spool_dropped"]) total += count(value[k]);
  return total;
}

/** A run body as an {@link AgentRun}, or null when it is not one. */
export function parseRun(data: unknown): AgentRun | null {
  if (!isObject(data) || typeof data.run_id !== "string" || typeof data.started_at !== "string") return null;
  const human = isObject(data.human) ? data.human : null;
  const run: AgentRun = {
    run_id: data.run_id,
    task_id: optString(data.task_id),
    task_missing: data.task_missing === true,
    agent_label: optString(data.agent_label),
    status: typeof data.status === "string" ? data.status : "unknown",
    started_at: data.started_at,
    ended_at: optString(data.ended_at),
    wall_seconds: optCount(data.wall_seconds),
    active_seconds: optCount(data.active_seconds),
    models: strings(data.models),
    prompt_count: human ? optCount(human.prompt_count) : null,
    error_count: runErrorCount(data.errors),
  };
  const tokens = tokenTotal(data.usage);
  if (tokens !== undefined) run.tokens = tokens;
  const cost = parseCost(data.cost);
  if (cost) run.cost = cost;
  return run;
}

function parseTotals(data: unknown): AgentRunTotals | null {
  if (!isObject(data)) return null;
  const errors = isObject(data.errors) ? Object.values(data.errors).reduce<number>((n, v) => n + count(v), 0) : 0;
  const row: AgentRunTotals = {
    runs: count(data.runs),
    wall_seconds: count(data.wall_seconds),
    active_seconds: count(data.active_seconds),
    human_prompts: count(data.human_prompts),
    marked_corrections: count(data.marked_corrections),
    interrupts: count(data.interrupts),
    tool_denials: count(data.tool_denials),
    error_count: errors,
    models: strings(data.models),
  };
  if ("key" in data) row.key = optString(data.key);
  if (isCount(data.human_wait_seconds)) row.human_wait_seconds = data.human_wait_seconds;
  const tokens = tokenTotal(data.tokens);
  if (tokens !== undefined) row.tokens = tokens;
  const cost = parseCost(data.cost);
  if (cost) row.cost = cost;
  return row;
}

/** A summary body, or null when it is not one. */
export function parseSummary(data: unknown): AgentRunSummary | null {
  if (!isObject(data) || !Array.isArray(data.rows)) return null;
  const totals = parseTotals(data.totals);
  if (!totals) return null;
  const rows = data.rows.map(parseTotals).filter((r): r is AgentRunTotals => r !== null);
  return { rows, totals, runs_read: count(data.runs_read) };
}

// --- transport -----------------------------------------------------------------

async function getToken(): Promise<string | undefined> {
  if (isCognitoConfigured()) return getAccessToken();
  return import.meta.env.VITE_DEV_TOKEN || undefined;
}

async function json(res: Response): Promise<unknown> {
  try {
    return JSON.parse(await res.text());
  } catch {
    throw new AgentRunRequestError(res.status, "Non-JSON response.", "server");
  }
}

async function send(url: string, signal?: AbortSignal, retried = false): Promise<Response> {
  const headers: Record<string, string> = { Accept: "application/json" };
  const token = await getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  let response: Response;
  try {
    response = await fetch(url, { method: "GET", headers, cache: "no-store", signal });
  } catch (cause) {
    if ((cause as { name?: string })?.name === "AbortError") throw cause;
    throw new AgentRunRequestError(0, "Network error contacting the Spec Server API.", "network");
  }
  if (response.status === 401 && !retried && isCognitoConfigured()) {
    if (await recoverFromUnauthorized()) return send(url, signal, true);
  }
  if (response.ok) return response;

  const text = await response.text().catch(() => "");
  let data: unknown;
  let parsed = true;
  try {
    data = text ? JSON.parse(text) : undefined;
  } catch {
    parsed = false;
  }
  const obj = isObject(data) ? data : {};
  const status = response.status;
  // A fixed message, never the server's: nothing that renders an error by accident can show server text.
  const message = `Agent-run read failed with status ${status}`;
  if (status === 401) throw new AgentRunRequestError(status, message, "signed_out");
  if (status === 403) throw new AgentRunRequestError(status, message, parsed && text ? "forbidden" : "blocked");
  if (status === 404) throw new AgentRunRequestError(status, message, "denied");
  if (status === 422) throw new AgentRunRequestError(status, message, obj.code === "too_many_runs" ? "too_many_runs" : "invalid");
  if (status === 503) throw new AgentRunRequestError(status, message, "unavailable");
  throw new AgentRunRequestError(status, message, "server");
}
