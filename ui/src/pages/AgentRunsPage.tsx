/**
 * Agent runs: the spec-keeper plugin's run telemetry for one project, at
 * `/projects/:slug/agent-runs`. Totals from `GET .../agent-runs/summary`
 * (grouped by agent) and a paged, filterable list from `GET .../agent-runs`,
 * each run linked to its task (`api/agentRuns.ts`, `AGENTS_API.md` → "Read
 * runs and the summary (CCPLUGIN-12/13)").
 *
 * WHY A PAGE OF ITS OWN, not a section of Reports: Reports is tracked time and
 * money over `/reports`, gated on a `spec-humans` person (`useMyTimer`), with
 * its own 422 and CSV. Agent runs are a different resource with a different
 * gate (any human member; agents and API_KEYS mode 403) and a different 422
 * (`too_many_runs`), so the two failure models stay apart.
 *
 * WHAT IT SHOWS. Durations, counts, models and errors for every member;
 * tokens, cost and time waiting on a person only when the server sent them
 * (billing on the project). Nothing is computed into money here. The filters
 * (UTC days, agent, model, offset) live in the URL; the data lives in component
 * state only, every request is `no-store`, and a page restored from the
 * back/forward cache asks again. Server messages are never rendered.
 */
import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";

import {
  fetchAgentRunSummary,
  fetchAgentRuns,
  isAgentRunError,
  MAX_RUN_OFFSET,
  RUN_PAGE_SIZE,
  type AgentRun,
  type AgentRunCost,
  type AgentRunPage,
  type AgentRunSummary,
} from "../api/agentRuns";
import { useAuth } from "../auth/AuthContext";
import { Card } from "../components/Card";
import {
  filterProblem,
  filterProblemMessage,
  filtersFromSearch,
  formatCount,
  summaryProblem,
  problemField,
  rangeInstants,
  runQuery,
  runStatusLabel,
  searchFromFilters,
  type FilterProblem,
  type RunFilters,
} from "../lib/agentRuns";
import { formatInstant, formatMinor, localTimeZoneName } from "../lib/rates";
import { RANGE_PRESETS, formatSeconds, formatUtcDay, presetRange, utcDayHint, utcMidnightLocalTime } from "../lib/reports";
import { TASK_PARAM } from "../lib/taskDetail";
import "./AgentRunsPage.css";

/** `/projects/:slug/agent-runs`. Keyed, so nothing survives a slug change. */
export function AgentRunsPage() {
  const { slug = "" } = useParams<{ slug: string }>();
  return <AgentRunsView key={slug} slug={slug} />;
}

type Load<T> =
  /** `previous`: the last result of THIS view, shown dimmed while the next one loads. */
  | { status: "loading"; previous: T | null }
  | { status: "ready"; value: T }
  | { status: "error"; error: unknown }
  /** Not asked: the filters in the URL cannot be sent. Shows nothing, never a stale result. */
  | { status: "idle" };

/** Answers no filter can change: the page shows only the notice. */
const FATAL_KINDS = ["forbidden", "denied", "signed_out"] as const;

function shownOf<T>(s: Load<T>): T | null {
  return s.status === "ready" ? s.value : s.status === "loading" ? s.previous : null;
}

function loadingFrom<T>(prev: Load<T>): Load<T> {
  return { status: "loading", previous: shownOf(prev) };
}

function AgentRunsView({ slug }: { slug: string }) {
  const [searchParams, setSearchParams] = useSearchParams();
  const [now] = useState(() => Date.now());
  const applied = filtersFromSearch(searchParams, now);
  const appliedKey = searchFromFilters(applied).toString();
  const rangeKey = `${applied.from}/${applied.to}`;
  const [draft, setDraft] = useState<RunFilters>(applied);
  const [problem, setProblem] = useState<FilterProblem | null>(() => filterProblem(applied));
  const [run, setRun] = useState(0);
  const [summary, setSummary] = useState<Load<AgentRunSummary>>({ status: "loading", previous: null });
  const [page, setPage] = useState<Load<AgentRunPage>>({ status: "loading", previous: null });
  const [announcement, setAnnouncement] = useState("");
  const refs = {
    from: useRef<HTMLInputElement>(null),
    to: useRef<HTMLInputElement>(null),
    agent: useRef<HTMLInputElement>(null),
    model: useRef<HTMLInputElement>(null),
  };
  const runsHeadingRef = useRef<HTMLHeadingElement>(null);
  const ids = useId();
  const { signOut } = useAuth();

  // Restored from the back/forward cache: drop what was on screen and ask again.
  useEffect(() => {
    const onShow = (event: PageTransitionEvent) => {
      if (!event.persisted) return;
      setSummary({ status: "loading", previous: null });
      setPage({ status: "loading", previous: null });
      setRun((n) => n + 1);
    };
    window.addEventListener("pageshow", onShow);
    return () => window.removeEventListener("pageshow", onShow);
  }, []);

  // Keep the form in step with the URL (back/forward, a pasted link).
  useEffect(() => {
    const next = filtersFromSearch(new URLSearchParams(appliedKey), now);
    setDraft(next);
    setProblem(filterProblem(next));
  }, [appliedKey, now]);

  // The totals depend on the range only: paging or an agent/model filter does not refetch them.
  useEffect(() => {
    const f = filtersFromSearch(new URLSearchParams(appliedKey), now);
    if (summaryProblem(f)) {
      setSummary({ status: "idle" });
      return;
    }
    const controller = new AbortController();
    setSummary(loadingFrom);
    fetchAgentRunSummary(slug, rangeInstants(f.from, f.to), controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setSummary({ status: "ready", value });
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        setSummary({ status: "error", error });
        setAnnouncement(runErrorCopy(error, "summary", slug).title);
      });
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, rangeKey, run, now]);

  useEffect(() => {
    const f = filtersFromSearch(new URLSearchParams(appliedKey), now);
    const bad = filterProblem(f);
    if (bad) {
      setPage({ status: "idle" });
      setAnnouncement(filterProblemMessage(bad));
      return;
    }
    const controller = new AbortController();
    setPage(loadingFrom);
    setAnnouncement("Loading agent runs…");
    fetchAgentRuns(slug, runQuery(f), controller.signal)
      .then((value) => {
        if (controller.signal.aborted) return;
        setPage({ status: "ready", value });
        setAnnouncement(
          value.runs.length === 0
            ? "No agent runs to show."
            : `Showing runs ${f.offset + 1} to ${f.offset + value.runs.length}.`,
        );
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        // A failure drops the previous page too: nothing from before stays on screen.
        setPage({ status: "error", error });
        setAnnouncement(runErrorCopy(error, "list", slug).title);
      });
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, appliedKey, run, now]);

  function apply(next: RunFilters) {
    setSearchParams(searchFromFilters(next));
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const cleaned = { ...draft, agent: draft.agent.trim(), model: draft.model.trim(), offset: 0 };
    const bad = filterProblem(cleaned);
    setProblem(bad);
    if (bad) {
      // Announced too: focus alone says nothing when the field already has it (Enter to submit).
      setAnnouncement(filterProblemMessage(bad));
      refs[problemField(bad)].current?.focus();
      return;
    }
    apply(cleaned);
  }

  function goToOffset(offset: number) {
    apply({ ...applied, offset });
    runsHeadingRef.current?.focus();
  }

  const fatal = [summary, page]
    .map((s) => (s.status === "error" ? s.error : null))
    .find((e) => isAgentRunError(e, ...FATAL_KINDS));
  const projectHref = `/projects/${encodeURIComponent(slug)}`;
  const problemId = `${ids}-problem`;
  const field = problem ? problemField(problem) : null;
  const describe = (name: "from" | "to" | "agent" | "model", base?: string) =>
    [base, field === name ? problemId : undefined].filter(Boolean).join(" ") || undefined;
  const summaryShown = shownOf(summary);
  const pageShown = shownOf(page);
  const filtered = Boolean(applied.agent || applied.model);
  // No runs at all in the range (not just none matching a filter): one empty state for the page.
  const emptyRange = summary.status === "ready" && summary.value.totals.runs === 0;
  // Filters in the URL that cannot be sent: the section shows nothing (the form says why), never stale data.
  const totalsBlocked = summaryProblem(applied) !== null;
  const listBlocked = filterProblem(applied) !== null;
  const midnight = utcMidnightLocalTime(now);
  const rangeText = `${formatUtcDay(applied.from)} to ${formatUtcDay(applied.to)} (UTC)`;

  return (
    <section className="agent-runs">
      <p className="agent-runs__back">
        <Link to={projectHref}>
          <span aria-hidden="true">&larr;</span> Back to {slug}
        </Link>
      </p>
      <h1 className="agent-runs__title">Agent runs: {slug}</h1>

      <p className="agent-runs__sr-only" role="status" aria-live="polite">
        {fatal ? runErrorCopy(fatal, "list", slug).title : announcement}
      </p>

      {fatal ? (
        <RunErrorNotice error={fatal} part="list" slug={slug} level={2} onSignIn={() => void signOut()} />
      ) : (
        <>
          <form className="agent-runs__controls" onSubmit={submit} noValidate aria-label="Agent run filters">
            <fieldset className="agent-runs__fieldset">
              <legend className="agent-runs__legend">Dates</legend>
              <p className="agent-runs__hint" id={`${ids}-utc`}>
                {utcDayHint(midnight, localTimeZoneName())} Runs are counted on the day they started.
              </p>
              <div className="agent-runs__row">
                {RANGE_PRESETS.map(([preset, label]) => (
                  <button
                    key={preset}
                    type="button"
                    className="agent-runs__button agent-runs__button--small"
                    onClick={() => apply({ ...applied, ...presetRange(preset, Date.now()), offset: 0 })}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <div className="agent-runs__row">
                <div className="agent-runs__field">
                  <label htmlFor={`${ids}-from`}>From</label>
                  <input
                    id={`${ids}-from`}
                    ref={refs.from}
                    type="date"
                    min="2000-01-01"
                    max="2999-12-30"
                    value={draft.from}
                    onChange={(e) => setDraft((d) => ({ ...d, from: e.target.value }))}
                    aria-invalid={field === "from" || undefined}
                    aria-describedby={describe("from", `${ids}-utc`)}
                  />
                </div>
                <div className="agent-runs__field">
                  <label htmlFor={`${ids}-to`}>To (included)</label>
                  <input
                    id={`${ids}-to`}
                    ref={refs.to}
                    type="date"
                    min="2000-01-01"
                    max="2999-12-30"
                    value={draft.to}
                    onChange={(e) => setDraft((d) => ({ ...d, to: e.target.value }))}
                    aria-invalid={field === "to" || undefined}
                    aria-describedby={describe("to", `${ids}-utc`)}
                  />
                </div>
              </div>
            </fieldset>
            <div className="agent-runs__row">
              <div className="agent-runs__field">
                <label htmlFor={`${ids}-agent`}>Agent</label>
                <input
                  id={`${ids}-agent`}
                  ref={refs.agent}
                  type="text"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="Any agent"
                  value={draft.agent}
                  onChange={(e) => setDraft((d) => ({ ...d, agent: e.target.value }))}
                  aria-invalid={field === "agent" || undefined}
                  aria-describedby={describe("agent")}
                />
              </div>
              <div className="agent-runs__field">
                <label htmlFor={`${ids}-model`}>Model</label>
                <input
                  id={`${ids}-model`}
                  ref={refs.model}
                  type="text"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="Any model"
                  value={draft.model}
                  onChange={(e) => setDraft((d) => ({ ...d, model: e.target.value }))}
                  aria-invalid={field === "model" || undefined}
                  aria-describedby={describe("model")}
                />
              </div>
            </div>
            <p className="agent-runs__message agent-runs__message--error" id={problemId}>
              {problem ? filterProblemMessage(problem) : ""}
            </p>
            <div className="agent-runs__row">
              <button type="submit" className="agent-runs__button agent-runs__button--primary">
                Apply filters
              </button>
              {filtered && (
                <button type="button" className="agent-runs__button" onClick={() => apply({ ...applied, agent: "", model: "", offset: 0 })}>
                  Clear agent and model
                </button>
              )}
            </div>
          </form>

          {emptyRange ? (
            <EmptyRuns rangeText={rangeText} />
          ) : (
            <>
              {!totalsBlocked && (
              <section className="agent-runs__section" aria-labelledby={`${ids}-totals`}>
                <h2 className="agent-runs__heading" id={`${ids}-totals`}>
                  Totals, {rangeText}
                </h2>
                {filtered && (
                  <p className="agent-runs__hint">Totals include all agents and models. The agent and model filters apply to the run list only.</p>
                )}
                <div
                  className={summary.status === "loading" && summaryShown ? "agent-runs__output agent-runs__output--stale" : "agent-runs__output"}
                  aria-busy={summary.status === "loading"}
                >
                  {summary.status === "loading" && !summaryShown && <p className="agent-runs__muted">Loading totals&hellip;</p>}
                  {summary.status === "error" && (
                    <RunErrorNotice error={summary.error} part="summary" slug={slug} onRetry={() => setRun((n) => n + 1)} />
                  )}
                  {summaryShown && <SummaryPanel summary={summaryShown} slug={slug} filters={applied} />}
                </div>
              </section>
              )}

              {!listBlocked && (
              <section className="agent-runs__section" aria-labelledby={`${ids}-runs`}>
                <h2 className="agent-runs__heading" id={`${ids}-runs`} ref={runsHeadingRef} tabIndex={-1}>
                  Runs, newest first
                </h2>
                <div
                  className={page.status === "loading" && pageShown ? "agent-runs__output agent-runs__output--stale" : "agent-runs__output"}
                  aria-busy={page.status === "loading"}
                >
                  {page.status === "loading" && !pageShown && <p className="agent-runs__muted">Loading runs&hellip;</p>}
                  {page.status === "error" && (
                    <RunErrorNotice
                      error={page.error}
                      part="list"
                      slug={slug}
                      onRetry={() => setRun((n) => n + 1)}
                      onBack={applied.offset > 0 ? () => goToOffset(0) : undefined}
                    />
                  )}
                  {pageShown && (
                    <RunList
                      page={pageShown}
                      slug={slug}
                      offset={applied.offset}
                      filtered={filtered}
                      onOffset={goToOffset}
                    />
                  )}
                </div>
              </section>
              )}
            </>
          )}
        </>
      )}
    </section>
  );
}

// --- errors ----------------------------------------------------------------------

export interface RunErrorCopy {
  title: string;
  body?: string;
  retry?: boolean;
  signIn?: boolean;
  /** Offer "Back to the newest runs" (a deep page of a list that is too large). */
  back?: boolean;
}

/** Fixed copy for a failed read; `part` is which read failed. Exported for tests. */
export function runErrorCopy(error: unknown, part: "summary" | "list", slug: string): RunErrorCopy {
  if (isAgentRunError(error, "forbidden")) {
    return {
      title: "You can’t read agent runs here",
      body: "Run telemetry is readable by people on the project with read access. Agent accounts and shared API-key mode can’t read it.",
    };
  }
  if (isAgentRunError(error, "denied")) {
    return {
      title: `No agent runs for ${slug}`,
      body: "The project doesn’t exist, or you’re not a member. Ask a project manager to add you.",
    };
  }
  if (isAgentRunError(error, "signed_out")) return { title: "You’re signed out", body: "Sign in again to see agent runs.", signIn: true };
  if (isAgentRunError(error, "too_many_runs")) {
    return part === "summary"
      ? {
          title: "Too many runs to total",
          body: "Totals cover at most 5,000 runs; there are no partial totals. Choose a shorter date range.",
        }
      : {
          title: "Too many runs to list",
          body: "A page reads at most 5,000 runs, including the ones a filter skips. Choose a shorter date range.",
          back: true,
        };
  }
  if (isAgentRunError(error, "invalid")) return { title: "The server rejected these filters", body: "Check the dates, agent and model." };
  if (isAgentRunError(error, "blocked")) {
    return { title: "Blocked before reaching the server", body: "Try again. If it repeats, tell an administrator.", retry: true };
  }
  if (isAgentRunError(error, "unavailable")) return { title: "The server is busy", body: "Wait a few seconds, then try again.", retry: true };
  if (isAgentRunError(error, "network")) return { title: "The server couldn’t be reached", body: "Check your connection and try again.", retry: true };
  return {
    title: part === "summary" ? "Totals failed to load" : "Runs failed to load",
    body: "Server error. Try again.",
    retry: true,
  };
}

export function RunErrorNotice({
  error,
  part,
  slug,
  level = 3,
  onRetry,
  onSignIn,
  onBack,
}: {
  error: unknown;
  part: "summary" | "list";
  slug: string;
  /** 2 for the page-level notice (under the h1), 3 inside a section. */
  level?: 2 | 3;
  onRetry?: () => void;
  onSignIn?: () => void;
  /** Only passed past the first page. */
  onBack?: () => void;
}) {
  const copy = runErrorCopy(error, part, slug);
  const Heading = level === 2 ? "h2" : "h3";
  return (
    <Card className="agent-runs__notice">
      <Heading className="agent-runs__notice-title">{copy.title}</Heading>
      {copy.body && <p>{copy.body}</p>}
      {copy.signIn && onSignIn && (
        <button type="button" className="agent-runs__button" onClick={onSignIn}>
          Sign in
        </button>
      )}
      {copy.back && onBack && (
        <button type="button" className="agent-runs__button" onClick={onBack}>
          Back to the newest runs
        </button>
      )}
      {copy.retry && onRetry && (
        <button type="button" className="agent-runs__button" onClick={onRetry}>
          Try again
        </button>
      )}
    </Card>
  );
}

// --- empty -----------------------------------------------------------------------

export function EmptyRuns({ rangeText }: { rangeText: string }) {
  return (
    <Card className="agent-runs__notice">
      <h2 className="agent-runs__notice-title">No agent runs in this range</h2>
      <p>
        No runs started {rangeText}. Runs are reported by the spec-keeper Claude Code plugin. Try a longer date
        range.
      </p>
    </Card>
  );
}

// --- the totals --------------------------------------------------------------------

/** Money in each currency, or why there is none. Never a float. */
function CostText({ cost }: { cost: AgentRunCost }): ReactNode {
  const parts = Object.keys(cost.costs)
    .sort()
    .map((cur) => formatMinor(cost.costs[cur], cur));
  if (parts.length === 0) return cost.unpriced.length ? <>Not priced</> : <NoValue />;
  return (
    <>
      {parts.join(" + ")}
      {cost.unpriced.length > 0 && <span className="agent-runs__sub">some usage not priced</span>}
    </>
  );
}

/** An empty cell: a dash to the eye, "none" to a screen reader. */
function NoValue(): ReactNode {
  return (
    <>
      <span aria-hidden="true">—</span>
      <span className="agent-runs__sr-only">none</span>
    </>
  );
}

function billingColumns(rows: Array<{ tokens?: number; cost?: AgentRunCost }>): { tokens: boolean; cost: boolean } {
  return { tokens: rows.some((r) => r.tokens !== undefined), cost: rows.some((r) => r.cost !== undefined) };
}

/** The totals and the per-agent rows. Exported for render tests. */
export function SummaryPanel({ summary, slug, filters }: { summary: AgentRunSummary; slug: string; filters: RunFilters }) {
  const t = summary.totals;
  const stats: [string, ReactNode][] = [
    ["Runs", formatCount(t.runs)],
    ["Active time", formatSeconds(t.active_seconds)],
    ["Wall time", formatSeconds(t.wall_seconds)],
    ["Human prompts", formatCount(t.human_prompts)],
    ["Marked corrections", formatCount(t.marked_corrections)],
    ["Interrupts", formatCount(t.interrupts)],
    ["Tool denials", formatCount(t.tool_denials)],
    ["Errors", formatCount(t.error_count)],
  ];
  if (t.human_wait_seconds !== undefined) stats.push(["Waiting on a person", formatSeconds(t.human_wait_seconds)]);
  if (t.tokens !== undefined) stats.push(["Tokens", formatCount(t.tokens)]);
  if (t.cost !== undefined) stats.push(["Cost", <CostText cost={t.cost} />]);
  const billing = billingColumns([t, ...summary.rows]);
  const captionId = useId();
  const rows = [...summary.rows].sort((a, b) => b.runs - a.runs || String(a.key ?? "").localeCompare(String(b.key ?? "")));
  return (
    <div className="agent-runs__summary">
      <dl className="agent-runs__stats">
        {stats.map(([label, value]) => (
          <div key={label} className="agent-runs__stat">
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      {t.models.length > 0 && (
        <p className="agent-runs__muted">
          Models: {t.models.join(", ")}
        </p>
      )}
      {t.tokens === undefined && (
        <p className="agent-runs__muted">Tokens and cost need billing access on the project.</p>
      )}
      {rows.length > 0 && (
        <div className="agent-runs__table-wrap" role="region" aria-labelledby={captionId} tabIndex={0}>
          <table className="agent-runs__table" role="table">
            <caption className="agent-runs__caption" id={captionId}>
              By agent
            </caption>
            <thead role="rowgroup">
              <tr role="row">
                <th scope="col" role="columnheader">Agent</th>
                <th scope="col" role="columnheader" className="agent-runs__num">Runs</th>
                <th scope="col" role="columnheader" className="agent-runs__num">Active</th>
                <th scope="col" role="columnheader" className="agent-runs__num">Prompts</th>
                <th scope="col" role="columnheader" className="agent-runs__num">Errors</th>
                {billing.tokens && <th scope="col" role="columnheader" className="agent-runs__num">Tokens</th>}
                {billing.cost && <th scope="col" role="columnheader" className="agent-runs__num">Cost</th>}
              </tr>
            </thead>
            <tbody role="rowgroup">
              {rows.map((r) => (
                <tr role="row" key={r.key ?? "\u0000none"}>
                  <th scope="row" role="rowheader" data-label="Agent" className="agent-runs__name">
                    <span className="agent-runs__cell">
                      {r.key ? (
                        <Link
                          to={`/projects/${encodeURIComponent(slug)}/agent-runs?${searchFromFilters({ ...filters, agent: r.key, offset: 0 }).toString()}`}
                          aria-label={`${r.key}: list its runs`}
                        >
                          {r.key}
                        </Link>
                      ) : (
                        "No agent label"
                      )}
                    </span>
                  </th>
                  <td role="cell" data-label="Runs" className="agent-runs__num"><span className="agent-runs__cell">{formatCount(r.runs)}</span></td>
                  <td role="cell" data-label="Active" className="agent-runs__num"><span className="agent-runs__cell">{formatSeconds(r.active_seconds)}</span></td>
                  <td role="cell" data-label="Prompts" className="agent-runs__num"><span className="agent-runs__cell">{formatCount(r.human_prompts)}</span></td>
                  <td role="cell" data-label="Errors" className="agent-runs__num"><span className="agent-runs__cell">{formatCount(r.error_count)}</span></td>
                  {billing.tokens && (
                    <td role="cell" data-label="Tokens" className="agent-runs__num">
                      <span className="agent-runs__cell">{r.tokens !== undefined ? formatCount(r.tokens) : <NoValue />}</span>
                    </td>
                  )}
                  {billing.cost && (
                    <td role="cell" data-label="Cost" className="agent-runs__num">
                      <span className="agent-runs__cell">{r.cost ? <CostText cost={r.cost} /> : <NoValue />}</span>
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

// --- the list ----------------------------------------------------------------------

/** The first cell a run's task gets: a link, or why there is none. Exported for tests. */
export function RunTask({ run, slug }: { run: AgentRun; slug: string }) {
  if (!run.task_id) return <>No task</>;
  const short = run.task_id.slice(0, 8);
  if (run.task_missing) return <>Task {short} (not found)</>;
  const href = `/projects/${encodeURIComponent(slug)}?${new URLSearchParams({ [TASK_PARAM]: run.task_id }).toString()}`;
  return (
    <Link to={href} aria-label={`Task ${short}, open details`}>
      Task {short}
    </Link>
  );
}

/** One page of runs and its paging. Exported for render tests. */
export function RunList({
  page,
  slug,
  offset,
  filtered,
  onOffset,
}: {
  page: AgentRunPage;
  slug: string;
  offset: number;
  filtered: boolean;
  onOffset: (offset: number) => void;
}) {
  const captionId = useId();
  if (page.runs.length === 0) {
    return (
      <Card className="agent-runs__notice">
        <h3 className="agent-runs__notice-title">{offset > 0 ? "No more runs" : filtered ? "No runs match these filters" : "No runs to list"}</h3>
        {offset > 0 ? (
          <button type="button" className="agent-runs__button" onClick={() => onOffset(0)}>
            Back to the newest runs
          </button>
        ) : (
          filtered && <p>Clear the agent or model filter, or choose another date range.</p>
        )}
      </Card>
    );
  }
  const billing = billingColumns(page.runs);
  const newer = Math.max(0, offset - RUN_PAGE_SIZE);
  return (
    <>
      <div className="agent-runs__table-wrap" role="region" aria-labelledby={captionId} tabIndex={0}>
        <table className="agent-runs__table" role="table">
          <caption className="agent-runs__caption" id={captionId}>
            Runs {formatCount(offset + 1)} to {formatCount(offset + page.runs.length)}
          </caption>
          <thead role="rowgroup">
            <tr role="row">
              <th scope="col" role="columnheader">Started</th>
              <th scope="col" role="columnheader">Agent</th>
              <th scope="col" role="columnheader">Task</th>
              <th scope="col" role="columnheader">Status</th>
              <th scope="col" role="columnheader" className="agent-runs__num">Active</th>
              <th scope="col" role="columnheader" className="agent-runs__num">Wall</th>
              <th scope="col" role="columnheader" className="agent-runs__num">Prompts</th>
              <th scope="col" role="columnheader" className="agent-runs__num">Errors</th>
              <th scope="col" role="columnheader">Models</th>
              {billing.tokens && <th scope="col" role="columnheader" className="agent-runs__num">Tokens</th>}
              {billing.cost && <th scope="col" role="columnheader" className="agent-runs__num">Cost</th>}
            </tr>
          </thead>
          <tbody role="rowgroup">
            {page.runs.map((r) => (
              <tr role="row" key={r.run_id}>
                <th scope="row" role="rowheader" data-label="Started" className="agent-runs__name">
                  <span className="agent-runs__cell">
                    <time dateTime={r.started_at}>{formatInstant(r.started_at)}</time>
                  </span>
                </th>
                <td role="cell" data-label="Agent"><span className="agent-runs__cell">{r.agent_label ?? <NoValue />}</span></td>
                <td role="cell" data-label="Task"><span className="agent-runs__cell"><RunTask run={r} slug={slug} /></span></td>
                <td role="cell" data-label="Status">
                  <span className="agent-runs__cell">
                    <span className={`agent-runs__status agent-runs__status--${r.status.replace(/[^a-z_]/g, "")}`}>{runStatusLabel(r.status)}</span>
                  </span>
                </td>
                <td role="cell" data-label="Active" className="agent-runs__num">
                  <span className="agent-runs__cell">{r.active_seconds === null ? <NoValue /> : formatSeconds(r.active_seconds)}</span>
                </td>
                <td role="cell" data-label="Wall" className="agent-runs__num">
                  <span className="agent-runs__cell">{r.wall_seconds === null ? <NoValue /> : formatSeconds(r.wall_seconds)}</span>
                </td>
                <td role="cell" data-label="Prompts" className="agent-runs__num">
                  <span className="agent-runs__cell">{r.prompt_count === null ? <NoValue /> : formatCount(r.prompt_count)}</span>
                </td>
                <td role="cell" data-label="Errors" className="agent-runs__num"><span className="agent-runs__cell">{formatCount(r.error_count)}</span></td>
                <td role="cell" data-label="Models"><span className="agent-runs__cell">{r.models.length ? r.models.join(", ") : <NoValue />}</span></td>
                {billing.tokens && (
                  <td role="cell" data-label="Tokens" className="agent-runs__num">
                    <span className="agent-runs__cell">{r.tokens !== undefined ? formatCount(r.tokens) : <NoValue />}</span>
                  </td>
                )}
                {billing.cost && (
                  <td role="cell" data-label="Cost" className="agent-runs__num">
                    <span className="agent-runs__cell">{r.cost ? <CostText cost={r.cost} /> : <NoValue />}</span>
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {(offset > 0 || page.nextOffset !== null) && (
        <nav className="agent-runs__paging" aria-label="Run pages">
          {offset > 0 && (
            <button type="button" className="agent-runs__button" onClick={() => onOffset(newer)}>
              Newer runs
            </button>
          )}
          {page.nextOffset !== null && page.nextOffset <= MAX_RUN_OFFSET && (
            <button type="button" className="agent-runs__button" onClick={() => onOffset(page.nextOffset as number)}>
              Older runs
            </button>
          )}
        </nav>
      )}
      {page.hasMore && page.nextOffset === null && (
        <p className="agent-runs__muted">Paging stops at 5,000 runs. Choose a shorter date range to see older runs.</p>
      )}
    </>
  );
}
