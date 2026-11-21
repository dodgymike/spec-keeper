/**
 * Report calls for the dashboard (BILLING-6), over the BILLING-5 routes
 * (`app/blueprints/reports.py`, `AGENTS_API.md` → "Reports (BILLING-5, people only)"):
 *
 * - `GET /projects/<slug>/reports`: one project.
 * - `GET /reports`: across your projects (the ones you hold billing on, if any;
 *   otherwise every project you are a member of, your own time only).
 *
 * WHO SEES WHAT. With billing the report is `view: "billing"`: everyone's time,
 * time-in-status if asked, and money. Without it the report is `view: "own"`:
 * your own tracked seconds, and the money and status keys are ABSENT. Asking for
 * `status` or `group_by=principal` without billing is a JSON 403 whose message
 * says "need billing" (`needs_billing`).
 *
 * WHO MAY ASK AT ALL. Only a verified PERSON (a token in `spec-humans`), as for
 * timers (`api/timers.ts`). Anyone else gets a JSON 403 from `/reports`
 * (`not_person`) and the missing-project 404 from the project route, the same
 * 404 a non-member gets: so a project 404 must not be shown as "not a member"
 * before the page knows the caller is a person (it reads `useMyTimer()`). No
 * verified person at all (auth off locally) is 401 (`no_person`).
 *
 * MONEY HYGIENE. Every request is `cache: "no-store"` (the server also sends
 * `Cache-Control: private, no-store`), nothing here writes to storage, and
 * {@link parseReport} drops every money and status field from a report whose
 * `view` is not `"billing"`, so a server bug could not put money in front of
 * someone without billing. Nothing logs a token or a body. Failures are
 * {@link ReportRequestError}s: map `kind` to copy, never render `message`.
 */
import { ApiError } from "./client";

import { getAccessToken, isCognitoConfigured, recoverFromUnauthorized } from "../auth/session";
import { apiQuery, type GroupBy, type ReportParams } from "../lib/reports";

const API_BASE = import.meta.env.VITE_API_BASE ?? "http://localhost:8080";

/** Seconds to wait after a 429 whose `Retry-After` the browser cannot read (it is not a CORS-exposed header). */
export const DEFAULT_RETRY_AFTER_S = 60;

/** Money in one currency (`ReportAmountOut`). Billing only. */
export interface ReportAmount {
  currency: string;
  /** Integer minor units of `currency`. */
  amount_minor: number;
  seconds: number;
  no_rate_seconds: number;
}

/** One row (`ReportRowOut`). Only the key fields of the grouping are set. */
export interface ReportRow {
  project?: string;
  client_id?: string | null;
  epic_key?: string | null;
  task_id?: string;
  principal_sub?: string;
  label: string | null;
  tracked_seconds: number;
  flags: string[];
  /** Billing only. */
  status_seconds?: Record<string, number>;
  /** Billing only. */
  amounts?: ReportAmount[];
  /** Billing only. */
  price_flags?: string[];
}

export interface Report {
  range: { from: string; to: string; start: string; end: string };
  generated_at: string;
  view: "billing" | "own";
  group_by: GroupBy;
  include: string[];
  projects: string[];
  rows: ReportRow[];
  totals: { tracked_seconds: number; status_seconds?: Record<string, number> };
  /** Billing only. */
  currency_totals?: ReportAmount[];
}

export type ReportErrorKind =
  /** 404 on the project route: not a (human) member, or no such project; the server does not say which. */
  | "denied"
  /** JSON 403 for a query that needs billing (`status` or `group_by=principal`). */
  | "needs_billing"
  /** JSON 403 from `/reports` that is not about billing: the account is not a `spec-humans` person (agents always). */
  | "not_person"
  /** JSON 403 from the project route that is not about billing: the global group gate. */
  | "forbidden"
  /** 401 with sign-in configured: not signed in, or a session that could not be refreshed. */
  | "signed_out"
  /** 401 with sign-in turned off (local dev): there is no person to report on. */
  | "no_person"
  /** The edge WAF's non-JSON 403 page. */
  | "blocked"
  /** 422 `code: report_too_large`: refused, never truncated. */
  | "too_large"
  /** 422 `code: report_too_large` because it would cover more than 20 projects. */
  | "too_many_projects"
  /** Any other 422: a query the server refused. */
  | "invalid"
  /** 429: the per-person report rate limit; see `retryAfter`. */
  | "rate_limited"
  /** No HTTP answer. */
  | "network"
  /** 5xx, a body that is not a report, or anything else. */
  | "server";

export class ReportRequestError extends ApiError {
  readonly kind: ReportErrorKind;
  /** Seconds to wait, for `rate_limited` (from `Retry-After` when readable). */
  readonly retryAfter: number | null;

  constructor(status: number, message: string, kind: ReportErrorKind, retryAfter: number | null = null) {
    // The body is deliberately not kept: a failure never holds report data.
    super(status, message, undefined);
    this.name = "ReportRequestError";
    this.kind = kind;
    this.retryAfter = retryAfter;
  }
}

export function isReportError(err: unknown, ...kinds: ReportErrorKind[]): err is ReportRequestError {
  return err instanceof ReportRequestError && (kinds.length === 0 || kinds.includes(err.kind));
}

/** Where a report runs: one project, or across your projects. */
export type ReportScope = { kind: "project"; slug: string } | { kind: "all" };

/** The JSON report. */
export async function fetchReport(scope: ReportScope, params: ReportParams, signal?: AbortSignal): Promise<Report> {
  const res = await send(reportUrl(scope, params, "json"), params, signal);
  let data: unknown;
  try {
    data = JSON.parse(await res.text());
  } catch {
    throw new ReportRequestError(res.status, "Non-JSON report.", "server");
  }
  const report = parseReport(data);
  if (!report) throw new ReportRequestError(res.status, "Unexpected report shape.", "server");
  return report;
}

/** The CSV report as a Blob, and a file name for it. */
export async function fetchReportCsv(scope: ReportScope, params: ReportParams): Promise<{ blob: Blob; filename: string }> {
  const res = await send(reportUrl(scope, params, "csv"), params);
  const type = res.headers.get("Content-Type") ?? "";
  if (!/^text\/csv\b/i.test(type)) throw new ReportRequestError(res.status, "Not a CSV response.", "server");
  // The server's bytes, unchanged (no decode/re-encode, so a BOM or any byte survives).
  const blob = new Blob([await res.arrayBuffer()], { type: "text/csv;charset=utf-8" });
  return { blob, filename: csvFilename(scope, params) };
}

/** `report-<slug|all>-<from>-<to>.csv`, as the server names it (its Content-Disposition is not readable cross-origin). */
export function csvFilename(scope: ReportScope, params: Pick<ReportParams, "from" | "to">): string {
  const name = scope.kind === "project" ? scope.slug.replace(/[^A-Za-z0-9._-]/g, "_") : "all";
  return `report-${name}-${params.from}-${params.to}.csv`;
}

export function reportUrl(scope: ReportScope, params: ReportParams, format: "json" | "csv"): string {
  let path = "/api/v1/reports";
  if (scope.kind === "project") {
    if (!scope.slug || /^\.*$/.test(scope.slug) || /[/\\]/.test(scope.slug)) {
      throw new ReportRequestError(0, "Refusing an empty, dot-only or slash-containing slug.", "invalid");
    }
    path = `/api/v1/projects/${encodeURIComponent(scope.slug)}/reports`;
  }
  const url = new URL(path.replace(/^\//, ""), API_BASE.replace(/\/?$/, "/"));
  url.search = apiQuery(params, format).toString();
  return url.toString();
}

// --- parsing -------------------------------------------------------------------

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isInt(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value);
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

function secondsMap(value: unknown): Record<string, number> | undefined {
  if (!isObject(value)) return undefined;
  const out: Record<string, number> = {};
  for (const [k, v] of Object.entries(value)) if (isInt(v)) out[k] = v;
  return out;
}

function amounts(value: unknown): ReportAmount[] | undefined {
  if (!Array.isArray(value)) return undefined;
  return value
    .filter(isObject)
    .filter((a) => typeof a.currency === "string" && /^[A-Z]{3}$/.test(a.currency) && isInt(a.amount_minor))
    .map((a) => ({
      currency: a.currency as string,
      amount_minor: a.amount_minor as number,
      seconds: isInt(a.seconds) ? a.seconds : 0,
      no_rate_seconds: isInt(a.no_rate_seconds) ? a.no_rate_seconds : 0,
    }));
}

function optString(value: unknown): string | null | undefined {
  return typeof value === "string" ? value : value === null ? null : undefined;
}

/**
 * A server body as a {@link Report}, or null when it is not one. Money and
 * status fields are copied ONLY when `view` is `"billing"`: for any other view
 * they are dropped here, whatever the server sent.
 */
export function parseReport(data: unknown): Report | null {
  if (!isObject(data) || !Array.isArray(data.rows) || !isObject(data.range) || !isObject(data.totals)) return null;
  const view = data.view === "billing" ? "billing" : data.view === "own" ? "own" : null;
  if (!view) return null;
  const billing = view === "billing";
  const range = data.range;
  if (typeof range.from !== "string" || typeof range.to !== "string") return null;
  const rows: ReportRow[] = data.rows.filter(isObject).map((r) => {
    const row: ReportRow = {
      label: typeof r.label === "string" ? r.label : null,
      tracked_seconds: isInt(r.tracked_seconds) ? r.tracked_seconds : 0,
      flags: strings(r.flags),
    };
    if (typeof r.project === "string") row.project = r.project;
    const client = optString(r.client_id);
    if (client !== undefined) row.client_id = client;
    const epic = optString(r.epic_key);
    if (epic !== undefined) row.epic_key = epic;
    if (typeof r.task_id === "string") row.task_id = r.task_id;
    if (typeof r.principal_sub === "string") row.principal_sub = r.principal_sub;
    if (billing) {
      row.status_seconds = secondsMap(r.status_seconds);
      row.amounts = amounts(r.amounts);
      row.price_flags = strings(r.price_flags);
    }
    return row;
  });
  const totals: Report["totals"] = { tracked_seconds: isInt(data.totals.tracked_seconds) ? data.totals.tracked_seconds : 0 };
  if (billing) totals.status_seconds = secondsMap(data.totals.status_seconds);
  const groupBy = typeof data.group_by === "string" ? (data.group_by as GroupBy) : "client";
  const report: Report = {
    range: {
      from: range.from,
      to: range.to,
      start: typeof range.start === "string" ? range.start : "",
      end: typeof range.end === "string" ? range.end : "",
    },
    generated_at: typeof data.generated_at === "string" ? data.generated_at : "",
    view,
    group_by: groupBy,
    include: strings(data.include),
    projects: strings(data.projects),
    rows,
    totals,
  };
  if (billing) report.currency_totals = amounts(data.currency_totals) ?? [];
  return report;
}

// --- transport -----------------------------------------------------------------

async function getToken(): Promise<string | undefined> {
  if (isCognitoConfigured()) return getAccessToken();
  return import.meta.env.VITE_DEV_TOKEN || undefined;
}

/** `Retry-After` seconds (delta form only; a date form or an unreadable header gives the default). */
export function retryAfterSeconds(header: string | null): number {
  if (header && /^\d{1,6}$/.test(header.trim())) return Math.max(1, Number(header.trim()));
  return DEFAULT_RETRY_AFTER_S;
}

/** True for `/api/v1/reports` (the only report route whose non-billing 403 means "not a person"). */
function slugless(url: string): boolean {
  try {
    return new URL(url).pathname.endsWith("/api/v1/reports");
  } catch {
    return false;
  }
}

async function send(url: string, params: ReportParams, signal?: AbortSignal, retried = false): Promise<Response> {
  const headers: Record<string, string> = { Accept: "application/json, text/csv" };
  const token = await getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  let response: Response;
  try {
    response = await fetch(url, { method: "GET", headers, cache: "no-store", signal });
  } catch (cause) {
    if ((cause as { name?: string })?.name === "AbortError") throw cause;
    throw new ReportRequestError(0, "Network error contacting the Spec Server API.", "network");
  }
  if (response.status === 401 && !retried && isCognitoConfigured()) {
    if (await recoverFromUnauthorized()) return send(url, params, signal, true);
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
  const message = typeof obj.message === "string" ? obj.message : `Request failed with status ${response.status}`;
  const status = response.status;
  if (status === 401) throw new ReportRequestError(status, message, isCognitoConfigured() ? "signed_out" : "no_person");
  if (status === 403) {
    if (!parsed) throw new ReportRequestError(status, message, "blocked");
    // The server's fixed billing message ("...need billing on the project...") decides; the query is only a fallback.
    if (/need billing/i.test(message)) throw new ReportRequestError(status, message, "needs_billing");
    if (slugless(url)) throw new ReportRequestError(status, message, "not_person");
    const asksBilling = params.groupBy === "principal" || params.status;
    throw new ReportRequestError(status, message, asksBilling ? "needs_billing" : "forbidden");
  }
  if (status === 404) throw new ReportRequestError(status, message, "denied");
  if (status === 422) {
    if (obj.code === "report_too_large") {
      throw new ReportRequestError(status, message, /more than \d+ projects/i.test(message) ? "too_many_projects" : "too_large");
    }
    throw new ReportRequestError(status, message, "invalid");
  }
  if (status === 429) throw new ReportRequestError(status, message, "rate_limited", retryAfterSeconds(response.headers.get("Retry-After")));
  throw new ReportRequestError(status, message, "server");
}
