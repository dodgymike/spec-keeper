/**
 * Filters of the agent-run metrics page (`pages/AgentRunsPage.tsx`): what
 * lives in the URL, how it is checked before a request, and how UTC days map
 * to the API's half-open `[from, to)` instants. Pure, so it is unit-tested.
 */
import { MAX_RUN_OFFSET, type AgentRunQuery } from "../api/agentRuns";
import { parseUtcDate, presetRange, rangeProblem, utcDateString, type RangeProblem } from "./reports";

const DAY_MS = 86_400_000;

/** The page's filters. `from`/`to` are UTC days, `to` included. Empty `agent`/`model`: no filter. */
export interface RunFilters {
  from: string;
  to: string;
  agent: string;
  model: string;
  offset: number;
}

/** The server's own rules for `agent` (`_RUN_SLUG`) and `model` (`_RUN_MODEL`), `app/schemas.py`. */
const AGENT_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const MODEL_RE = /^[A-Za-z0-9._:@/-]{1,100}$/;

export type FilterProblem = Exclude<RangeProblem, "too_long"> | "agent_invalid" | "model_invalid";

/** Read the filters from the URL; a missing or malformed range is the last 30 UTC days. */
export function filtersFromSearch(search: URLSearchParams, now: number): RunFilters {
  const fallback = presetRange("last_30_days", now);
  const from = search.get("from") ?? "";
  const to = search.get("to") ?? "";
  const rangeOk = parseUtcDate(from) !== null && parseUtcDate(to) !== null;
  const rawOffset = search.get("offset") ?? "";
  const offset = /^\d{1,5}$/.test(rawOffset) ? Math.min(Number(rawOffset), MAX_RUN_OFFSET) : 0;
  return {
    from: rangeOk ? from : fallback.from,
    to: rangeOk ? to : fallback.to,
    agent: (search.get("agent") ?? "").trim(),
    model: (search.get("model") ?? "").trim(),
    offset,
  };
}

/** The URL form of the filters: empty filters and a zero offset are left out. */
export function searchFromFilters(f: RunFilters): URLSearchParams {
  const s = new URLSearchParams({ from: f.from, to: f.to });
  if (f.agent) s.set("agent", f.agent);
  if (f.model) s.set("model", f.model);
  if (f.offset > 0) s.set("offset", String(f.offset));
  return s;
}

/** Why these filters cannot be sent, or null. (No day cap: the server's limit is runs read, not days.) */
export function filterProblem(f: RunFilters): FilterProblem | null {
  const range = rangeProblem(f.from, f.to);
  if (range && range !== "too_long") return range;
  if (f.agent && !AGENT_RE.test(f.agent)) return "agent_invalid";
  if (f.model && !MODEL_RE.test(f.model)) return "model_invalid";
  return null;
}

/**
 * Whether the TOTALS can be asked for: the summary takes only the date range,
 * so a bad agent or model blocks the list but never the totals.
 */
export function summaryProblem(f: RunFilters): FilterProblem | null {
  const range = rangeProblem(f.from, f.to);
  return range && range !== "too_long" ? range : null;
}

/** The field a problem belongs to. */
export function problemField(p: FilterProblem): "from" | "to" | "agent" | "model" {
  if (p === "agent_invalid") return "agent";
  if (p === "model_invalid") return "model";
  return p === "from_invalid" || p === "from_out_of_bounds" ? "from" : "to";
}

export function filterProblemMessage(p: FilterProblem): string {
  switch (p) {
    case "from_invalid":
      return "Enter a start date.";
    case "to_invalid":
      return "Enter an end date.";
    case "from_out_of_bounds":
    case "to_out_of_bounds":
      return "Dates must be between 1 January 2000 and 30 December 2999.";
    case "reversed":
      return "The end date is before the start date.";
    case "agent_invalid":
      return "An agent label is 1 to 64 letters, digits, dots, dashes or underscores, starting with a letter or digit.";
    case "model_invalid":
      return "A model id is 1 to 100 letters, digits or . _ : @ / -, with no spaces.";
  }
}

/** UTC days (`to` included) as the API's half-open instants: `from` 00:00Z to the day after `to`, 00:00Z. */
export function rangeInstants(from: string, to: string): { from: string; to: string } {
  const t = parseUtcDate(to);
  const end = t === null ? to : utcDateString(t + DAY_MS);
  return { from: `${from}T00:00:00Z`, to: `${end}T00:00:00Z` };
}

/** The list query for these filters. */
export function runQuery(f: RunFilters): AgentRunQuery {
  const q: AgentRunQuery = { ...rangeInstants(f.from, f.to), offset: f.offset };
  if (f.agent) q.agent = f.agent;
  if (f.model) q.model = f.model;
  return q;
}

/** A run's status for people. */
export const RUN_STATUS_LABEL: Record<string, string> = {
  running: "Running",
  blocked: "Blocked",
  completed: "Completed",
  released: "Released",
  aborted: "Aborted",
};

export function runStatusLabel(status: string): string {
  return RUN_STATUS_LABEL[status] ?? status.replace(/_/g, " ");
}

/** A whole count with grouping, e.g. `12,345`. */
export function formatCount(n: number, locale?: string): string {
  return new Intl.NumberFormat(locale, { maximumFractionDigits: 0 }).format(n);
}
