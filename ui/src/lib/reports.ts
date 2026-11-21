/**
 * Pure helpers for the reports page (BILLING-6), kept out of the component so
 * vitest can pin them without a DOM.
 *
 * DATES. A report range is two UTC calendar days, `from` and `to`, and `to` is
 * INCLUSIVE: the server covers `[from 00:00Z, to + 1 day 00:00Z)`, at most 366
 * days, both inside 2000-01-01..2999-12-30 (`app/schemas.py` `ReportQuery`).
 * Every date here is a `YYYY-MM-DD` string handled in UTC, never the browser's
 * local day, so "this month" means the same days for everyone.
 *
 * MONEY goes through `lib/rates.ts` `formatMinor` (integer minor units, `Intl`).
 */
import type { TaskStatus } from "../api/types";

export const REPORT_MAX_DAYS = 366;
export const REPORT_MIN_DATE = "2000-01-01";
export const REPORT_MAX_DATE = "2999-12-30";

export type GroupBy = "client" | "project" | "epic" | "task" | "principal";
export const GROUP_BYS: readonly GroupBy[] = ["client", "project", "epic", "task", "principal"];

/** The query a report page runs, as held in the URL. */
export interface ReportParams {
  from: string;
  to: string;
  groupBy: GroupBy;
  /** Time in each status (billing only). */
  status: boolean;
}

const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
const DAY_MS = 86_400_000;

/** A `YYYY-MM-DD` that is a real calendar day, as its UTC midnight in ms; else null. */
export function parseUtcDate(value: string | null | undefined): number | null {
  if (typeof value !== "string") return null;
  const m = value.match(DATE_RE);
  if (!m) return null;
  const t = Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  const d = new Date(t);
  if (d.getUTCFullYear() !== Number(m[1]) || d.getUTCMonth() !== Number(m[2]) - 1 || d.getUTCDate() !== Number(m[3])) return null;
  return t;
}

/** UTC midnight ms -> `YYYY-MM-DD`. */
export function utcDateString(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

/** Days `from`..`to` inclusive (1 for a single day). */
export function spanDays(fromMs: number, toMs: number): number {
  return Math.round((toMs - fromMs) / DAY_MS) + 1;
}

export type RangePreset = "this_month" | "last_month" | "last_30_days" | "this_year";
export const RANGE_PRESETS: readonly [RangePreset, string][] = [
  ["this_month", "This month"],
  ["last_month", "Last month"],
  ["last_30_days", "Last 30 days"],
  ["this_year", "This year"],
];

/** A preset as UTC days, relative to `now`'s UTC day. */
export function presetRange(preset: RangePreset, now: number): { from: string; to: string } {
  const d = new Date(now);
  const y = d.getUTCFullYear();
  const mo = d.getUTCMonth();
  const today = Date.UTC(y, mo, d.getUTCDate());
  switch (preset) {
    case "last_month":
      return { from: utcDateString(Date.UTC(y, mo - 1, 1)), to: utcDateString(Date.UTC(y, mo, 0)) };
    case "last_30_days":
      return { from: utcDateString(today - 29 * DAY_MS), to: utcDateString(today) };
    case "this_year":
      return { from: utcDateString(Date.UTC(y, 0, 1)), to: utcDateString(today) };
    case "this_month":
    default:
      return { from: utcDateString(Date.UTC(y, mo, 1)), to: utcDateString(today) };
  }
}

export type RangeProblem = "from_invalid" | "to_invalid" | "from_out_of_bounds" | "to_out_of_bounds" | "reversed" | "too_long";

/** True when the problem is with the From field (else it is with To). */
export function problemIsFrom(problem: RangeProblem): boolean {
  return problem === "from_invalid" || problem === "from_out_of_bounds";
}

/** Why the server would refuse this range, or null when it is fine. */
export function rangeProblem(from: string, to: string): RangeProblem | null {
  const f = parseUtcDate(from);
  if (f === null) return "from_invalid";
  const t = parseUtcDate(to);
  if (t === null) return "to_invalid";
  if (from < REPORT_MIN_DATE || from > REPORT_MAX_DATE) return "from_out_of_bounds";
  if (to < REPORT_MIN_DATE || to > REPORT_MAX_DATE) return "to_out_of_bounds";
  if (t < f) return "reversed";
  if (spanDays(f, t) > REPORT_MAX_DAYS) return "too_long";
  return null;
}

/** Copy for a range problem. */
export function rangeProblemMessage(problem: RangeProblem): string {
  switch (problem) {
    case "from_invalid":
      return "Enter a start date.";
    case "to_invalid":
      return "Enter an end date.";
    case "from_out_of_bounds":
    case "to_out_of_bounds":
      return "Dates must be between 1 January 2000 and 30 December 2999.";
    case "reversed":
      return "The end date is before the start date.";
    case "too_long":
      return `A report can cover at most ${REPORT_MAX_DAYS} days. Shorten the range.`;
  }
}

/**
 * The report a page should run for these URL search params. Anything missing
 * or malformed falls back to the default (this UTC month, by client, tracked
 * only), so a hand-edited URL never sends the server a query it would refuse
 * for a reason the form cannot show. A range problem is kept, for the form.
 */
export function paramsFromSearch(search: URLSearchParams, now: number): ReportParams {
  const fallback = presetRange("this_month", now);
  const from = search.get("from");
  const to = search.get("to");
  const range = from !== null && to !== null ? { from, to } : fallback;
  const g = search.get("group_by");
  const groupBy = (GROUP_BYS as readonly string[]).includes(g ?? "") ? (g as GroupBy) : "client";
  const status = (search.get("include") ?? "").split(",").includes("status") && groupBy !== "principal";
  return { ...range, groupBy, status };
}

/** The URL search params for a report, every key explicit so a shared link means the same report. */
export function searchFromParams(p: ReportParams): URLSearchParams {
  const s = new URLSearchParams({ from: p.from, to: p.to, group_by: p.groupBy });
  if (p.status) s.set("include", "tracked,status");
  return s;
}

/** The API query for a report. `group_by=principal` never carries `status` (the server refuses it). */
export function apiQuery(p: ReportParams, format: "json" | "csv" = "json"): URLSearchParams {
  const q = new URLSearchParams({ from: p.from, to: p.to, group_by: p.groupBy });
  q.set("include", p.status && p.groupBy !== "principal" ? "tracked,status" : "tracked");
  if (format === "csv") q.set("format", "csv");
  return q;
}

/** True when this query needs billing (the server answers 403 without it). */
export function needsBilling(p: ReportParams): boolean {
  return p.groupBy === "principal" || p.status;
}

/** A UTC day for people, e.g. `1 Nov 2026`, in the browser's locale but always the UTC day. */
export function formatUtcDay(value: string, locale?: string): string {
  const t = parseUtcDate(value);
  if (t === null) return value;
  return new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }).format(t);
}

/**
 * Tracked seconds for people: `0 min`, `under 1 min`, `45 min`, `3 h 05 min`.
 * Whole minutes, rounded down; hours are not capped at 24.
 */
export function formatSeconds(seconds: unknown): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "—";
  if (seconds === 0) return "0 min";
  if (seconds < 60) return "under 1 min";
  const totalMin = Math.floor(seconds / 60);
  const h = Math.floor(totalMin / 60);
  const m = totalMin % 60;
  if (h === 0) return `${m} min`;
  return `${h} h ${String(m).padStart(2, "0")} min`;
}

/** A status column header, e.g. "Time: In progress". */
export function statusHeader(status: string): string {
  return `Time: ${STATUS_LABEL[status] ?? status.replace(/_/g, " ")}`;
}

/**
 * The hint under the date fields: what a UTC day is where the reader is.
 * `utcMidnightLocal` is the local wall time of a UTC midnight (e.g. "4:00 PM"),
 * or null when the browser is on UTC (offset zero).
 */
export function utcDayHint(utcMidnightLocal: string | null, tz: string): string {
  return utcMidnightLocal ? `Days are UTC calendar days. A UTC day starts at ${utcMidnightLocal} in ${tz}.` : "Days are UTC calendar days.";
}

/** The local wall time of today's UTC midnight, or null when the local offset is zero. */
export function utcMidnightLocalTime(now: number, locale?: string): string | null {
  const d = new Date(now);
  const midnight = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
  if (new Date(midnight).getTimezoneOffset() === 0) return null;
  return new Intl.DateTimeFormat(locale, { hour: "numeric", minute: "2-digit" }).format(midnight);
}

/**
 * The coarser groupings to suggest for a too-large report, or null when none is
 * coarser (client is already the coarsest; project and epic are not coarser than it).
 */
export function coarserGroups(current: GroupBy): string | null {
  if (current === "client") return null;
  const names = (["client", "project", "epic"] as const).filter((g) => g !== current);
  return names.length === 2 ? `${names[0]} or ${names[1]}` : `${names.slice(0, -1).join(", ")} or ${names[names.length - 1]}`;
}

/** Statuses a report can carry time for, in board order (terminal ones are never reported). */
export const REPORT_STATUSES: readonly TaskStatus[] = ["todo", "in_progress", "blocked", "deferred"];

export const STATUS_LABEL: Record<string, string> = {
  todo: "To do",
  in_progress: "In progress",
  blocked: "Blocked",
  deferred: "Deferred",
};

/** The status columns to show: every status any row or the totals carries, board order first. */
export function statusColumns(maps: ReadonlyArray<Record<string, number> | undefined>): string[] {
  const seen = new Set<string>();
  for (const m of maps) if (m) for (const k of Object.keys(m)) seen.add(k);
  const known = REPORT_STATUSES.filter((s) => seen.has(s));
  const other = [...seen].filter((s) => !(REPORT_STATUSES as readonly string[]).includes(s)).sort();
  return [...known, ...other];
}

/** Copy for the row flags the server sends (`flags` and, with billing, `price_flags`). */
export const FLAG_COPY: Record<string, string> = {
  provisional: "Running timer: not priced yet",
  deleted: "Task deleted",
  no_rate: "No rate set: priced at 0",
  unattributed: "No client: not billed",
};

/**
 * A flag's copy; an unknown flag is shown as its plain name. Without billing,
 * nothing mentions pricing. On a client row (`groupBy` client) the row already
 * says "No client", so `unattributed` is just "Not billed".
 */
export function flagCopy(flag: string, billing = true, groupBy?: GroupBy): string {
  if (!billing && flag === "provisional") return "Running timer";
  if (flag === "unattributed" && groupBy === "client") return "Not billed";
  return FLAG_COPY[flag] ?? flag.replace(/_/g, " ");
}

export const GROUP_LABEL: Record<GroupBy, string> = {
  client: "Client",
  project: "Project",
  epic: "Epic",
  task: "Task",
  principal: "Person",
};
