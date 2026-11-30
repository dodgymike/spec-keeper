/**
 * Reports (BILLING-6): tracked time, time in each status, and money per client,
 * project, epic, task or person, over the BILLING-5 routes. Routes `/reports`
 * (across your projects) and `/projects/:slug/reports` (one project).
 *
 * TWO VIEWS, BOTH FIRST-CLASS. The server decides from your membership:
 * - `own` (no billing on the project): your own tracked time. Everyone without
 *   a manager or billing membership sees this (in production, everyone until
 *   those are granted), so it is a complete page, not an error or an upsell.
 * - `billing` (a manager, or a member with billing): everyone's time, time in
 *   each status if asked, and money per currency, with totals.
 * The billing-only controls (time in each status, group by person) appear only
 * once a report has come back as `billing`; the page never probes for billing.
 *
 * MONEY HYGIENE. A report lives in component state only: never in web storage,
 * the URL (which holds only the dates and grouping) or the HTTP cache
 * (`cache: "no-store"`). `api/reports.ts` drops money from any non-billing body,
 * and this page renders money only for `view === "billing"`. The view is keyed
 * by scope, so another project's report never carries over. Server messages are
 * not rendered; failures map to fixed copy.
 */
import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";

import {
  fetchAgentRunSummary,
  isAgentRunError,
  type AgentRunCost,
  type AgentRunSummary,
  type AgentRunTotals,
} from "../api/agentRuns";
import {
  fetchReport,
  fetchReportCsv,
  isReportError,
  type Report,
  type ReportAmount,
  type ReportRow,
  type ReportScope,
} from "../api/reports";
import { useAuth } from "../auth/AuthContext";
import { Card } from "../components/Card";
import { useMyTimer } from "../hooks/useMyTimer";
import { formatInstant, formatMinor, localTimeZoneName } from "../lib/rates";
import {
  GROUP_LABEL,
  RANGE_PRESETS,
  coarserGroups,
  flagCopy,
  formatSeconds,
  formatUtcDay,
  needsBilling,
  paramsFromSearch,
  presetRange,
  problemIsFrom,
  rangeProblem,
  rangeProblemMessage,
  searchFromParams,
  statusColumns,
  statusHeader,
  utcDayHint,
  utcMidnightLocalTime,
  type GroupBy,
  type RangeProblem,
  type ReportParams,
} from "../lib/reports";
import { TASK_PARAM } from "../lib/taskDetail";
import "./ReportsPage.css";

/** `/reports`: across your projects. */
export function ReportsPage() {
  return <ReportsView key="all" scope={{ kind: "all" }} />;
}

/** `/projects/:slug/reports`: one project. Keyed, so nothing survives a slug change. */
export function ProjectReportsPage() {
  const { slug = "" } = useParams<{ slug: string }>();
  return <ReportsView key={`project:${slug}`} scope={{ kind: "project", slug }} />;
}

type LoadState =
  /** `previous`: the last report of THIS view, shown dimmed while the next one builds. */
  | { status: "loading"; previous: Report | null }
  | { status: "ready"; report: Report }
  | { status: "error"; error: unknown; params: ReportParams };

function ReportsView({ scope }: { scope: ReportScope }) {
  const [searchParams, setSearchParams] = useSearchParams();
  const [now] = useState(() => Date.now());
  const applied = paramsFromSearch(searchParams, now);
  const appliedKey = searchFromParams(applied).toString();
  const [draft, setDraft] = useState<ReportParams>(applied);
  const [problem, setProblem] = useState<RangeProblem | null>(() => rangeProblem(applied.from, applied.to));
  const [run, setRun] = useState(0);
  const [state, setState] = useState<LoadState>({ status: "loading", previous: null });
  // Billing-only controls appear once the server has answered with the billing view (or the URL already asks).
  const [billingSeen, setBillingSeen] = useState(false);
  const [announcement, setAnnouncement] = useState("");
  const fromRef = useRef<HTMLInputElement>(null);
  const toRef = useRef<HTMLInputElement>(null);
  const ids = useId();
  const timer = useMyTimer();
  const { signOut } = useAuth();
  const notPerson = timer.phase === "off" && timer.reason === "not_person";

  // Restored from the browser's back/forward cache: drop what was on screen and ask again,
  // so a report is never shown from memory after the page was left.
  useEffect(() => {
    const onShow = (event: PageTransitionEvent) => {
      if (!event.persisted) return;
      setState({ status: "loading", previous: null });
      setRun((n) => n + 1);
    };
    window.addEventListener("pageshow", onShow);
    return () => window.removeEventListener("pageshow", onShow);
  }, []);

  // Keep the form in step with the URL (back/forward, a pasted link).
  useEffect(() => {
    setDraft(paramsFromSearch(new URLSearchParams(appliedKey), now));
  }, [appliedKey, now]);

  useEffect(() => {
    const params = paramsFromSearch(new URLSearchParams(appliedKey), now);
    const bad = rangeProblem(params.from, params.to);
    setProblem(bad);
    if (bad) {
      setState({ status: "error", error: null, params });
      return;
    }
    const controller = new AbortController();
    setState((prev) => ({
      status: "loading",
      previous: prev.status === "ready" ? prev.report : prev.status === "loading" ? prev.previous : null,
    }));
    setAnnouncement("Building report…");
    fetchReport(scope, params, controller.signal)
      .then((report) => {
        if (controller.signal.aborted) return;
        if (report.view === "billing") setBillingSeen(true);
        setState({ status: "ready", report });
        setAnnouncement(
          report.rows.length === 0 ? "Report ready: no time in this range." : `Report ready: ${report.rows.length} ${report.rows.length === 1 ? "row" : "rows"}.`,
        );
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        // A failure drops the previous report too: nothing from before stays on screen.
        setState({ status: "error", error, params });
      });
    return () => controller.abort();
    // `scope` is fixed for this keyed view; the copy inputs only shape the announcement.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [appliedKey, run, now]);

  // The failure announcement follows the notice, including a not-a-person answer that arrives after the fetch failed.
  const errorTitle = state.status === "error" && state.error !== null ? reportErrorCopy(state.error, scope, state.params.groupBy, notPerson).title : null;
  useEffect(() => {
    if (errorTitle) setAnnouncement(errorTitle);
  }, [errorTitle]);

  function apply(next: ReportParams) {
    setSearchParams(searchFromParams({ ...next, status: next.status && next.groupBy !== "principal" }));
    setRun((n) => n + 1);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const bad = rangeProblem(draft.from, draft.to);
    setProblem(bad);
    if (bad) {
      (problemIsFrom(bad) ? fromRef : toRef).current?.focus();
      return;
    }
    apply(draft);
  }

  function dropBillingOnly() {
    apply({ ...applied, status: false, groupBy: applied.groupBy === "principal" ? "client" : applied.groupBy });
  }

  const showBillingControls = billingSeen || needsBilling(applied);
  const projectHref = scope.kind === "project" ? `/projects/${encodeURIComponent(scope.slug)}` : null;
  const shown = state.status === "ready" ? state.report : state.status === "loading" ? state.previous : null;
  const loading = state.status === "loading";
  const dirty = searchFromParams({ ...draft, status: draft.status && draft.groupBy !== "principal" }).toString() !== appliedKey;
  // A denied, not-a-person or signed-out answer: no setting can help, so the form is not offered.
  const hideControls =
    state.status === "error" && isReportError(state.error, "denied", "not_person", "no_person", "signed_out", "forbidden");
  const problemId = `${ids}-range-problem`;
  const midnight = utcMidnightLocalTime(now);
  const statusLocked = draft.groupBy === "principal";

  return (
    <section className="reports">
      {projectHref && (
        <p className="reports__back">
          <Link to={projectHref}>
            <span aria-hidden="true">&larr;</span> Back to {scope.kind === "project" ? scope.slug : ""}
          </Link>
        </p>
      )}
      <div className="reports__head">
        <h1 className="reports__title">{scope.kind === "project" ? `Reports: ${scope.slug}` : "Reports"}</h1>
        {projectHref && shown?.view === "billing" && (
          <Link className="reports__head-link" to={`${projectHref}/rates`}>
            Rates
          </Link>
        )}
      </div>

      {!hideControls && (
        <form className="reports__controls" onSubmit={submit} noValidate aria-label="Report settings">
          <fieldset className="reports__fieldset">
            <legend className="reports__legend">Dates</legend>
            <p className="reports__hint" id={`${ids}-utc`}>
              {utcDayHint(midnight, localTimeZoneName())}
            </p>
            <div className="reports__presets">
              {RANGE_PRESETS.map(([preset, label]) => (
                <button
                  key={preset}
                  type="button"
                  className="reports__button reports__button--small"
                  onClick={() => {
                    // A preset is a whole, valid range: run it at once, so the table and the CSV always match the form.
                    const next = { ...draft, ...presetRange(preset, Date.now()) };
                    setDraft(next);
                    setProblem(null);
                    apply(next);
                  }}
                >
                  {label}
                </button>
              ))}
            </div>
            <div className="reports__row">
              <div className="reports__field">
                <label htmlFor={`${ids}-from`}>From</label>
                <input
                  id={`${ids}-from`}
                  ref={fromRef}
                  type="date"
                  min="2000-01-01"
                  max="2999-12-30"
                  value={draft.from}
                  onChange={(e) => setDraft((d) => ({ ...d, from: e.target.value }))}
                  aria-invalid={problem && problemIsFrom(problem) ? true : undefined}
                  aria-describedby={`${ids}-utc${problem && problemIsFrom(problem) ? ` ${problemId}` : ""}`}
                />
              </div>
              <div className="reports__field">
                <label htmlFor={`${ids}-to`}>To (included)</label>
                <input
                  id={`${ids}-to`}
                  ref={toRef}
                  type="date"
                  min="2000-01-01"
                  max="2999-12-30"
                  value={draft.to}
                  onChange={(e) => setDraft((d) => ({ ...d, to: e.target.value }))}
                  aria-invalid={problem && !problemIsFrom(problem) ? true : undefined}
                  aria-describedby={`${ids}-utc${problem && !problemIsFrom(problem) ? ` ${problemId}` : ""}`}
                />
              </div>
            </div>
            <p className="reports__message reports__message--error" id={problemId}>
              {problem ? rangeProblemMessage(problem) : ""}
            </p>
          </fieldset>
          <div className="reports__row">
            <div className="reports__field">
              <label htmlFor={`${ids}-group`}>Group by</label>
              <select
                id={`${ids}-group`}
                value={draft.groupBy}
                onChange={(e) => setDraft((d) => ({ ...d, groupBy: e.target.value as GroupBy }))}
              >
                <option value="client">Client</option>
                <option value="project">Project</option>
                <option value="epic">Epic</option>
                <option value="task">Task</option>
                {showBillingControls && <option value="principal">Person</option>}
              </select>
            </div>
            {showBillingControls && (
              <div className="reports__field reports__field--check">
                <label className="reports__check">
                  <input
                    type="checkbox"
                    checked={draft.status && !statusLocked}
                    aria-disabled={statusLocked || undefined}
                    aria-describedby={statusLocked ? `${ids}-status-hint` : undefined}
                    onChange={(e) => {
                      if (!statusLocked) setDraft((d) => ({ ...d, status: e.target.checked }));
                    }}
                  />
                  Time in each status
                </label>
                {statusLocked && (
                  <span className="reports__hint" id={`${ids}-status-hint`}>
                    Time in a status belongs to a task, not a person.
                  </span>
                )}
              </div>
            )}
          </div>
          <div className="reports__actions">
            <button type="submit" className="reports__button reports__button--primary">
              Run report
            </button>
            {shown && <CsvButton scope={scope} params={applied} unavailable={loading || dirty} loading={loading} />}
          </div>
          <p className="reports__muted" role="status">
            {dirty ? "Settings changed. Run the report to update the results and the CSV." : ""}
          </p>
        </form>
      )}

      <p className="reports__sr-only" role="status" aria-live="polite">
        {announcement}
      </p>

      <div className={loading && shown ? "reports__output reports__output--stale" : "reports__output"} aria-busy={loading}>
        {loading && !shown && <p className="reports__muted">Building report&hellip;</p>}
        {state.status === "error" && state.error !== null && (
          <ReportErrorNotice
            error={state.error}
            scope={scope}
            groupBy={state.params.groupBy}
            notPerson={notPerson}
            onRetry={() => setRun((n) => n + 1)}
            onDropBillingOnly={dropBillingOnly}
            onSignIn={() => void signOut()}
          />
        )}
        {shown && <ReportResult report={shown} scope={scope} />}
        {/* Its own request and its own failures: the staff report above never waits on, or hides behind, agent runs. */}
        {state.status === "ready" && <AgentTimeSection report={state.report} scope={scope} />}
      </div>
    </section>
  );
}

// --- the CSV download ------------------------------------------------------------

function CsvButton({ scope, params, unavailable, loading }: { scope: ReportScope; params: ReportParams; unavailable: boolean; loading: boolean }) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  async function download() {
    if (busy || unavailable) return;
    setBusy(true);
    setMessage("");
    try {
      const { blob, filename } = await fetchReportCsv(scope, params);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.rel = "noopener";
      document.body.appendChild(a);
      a.click();
      a.remove();
      // Let the download start, then drop the only reference to the data.
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setMessage(`Downloaded ${filename}.`);
    } catch (error) {
      setMessage(`CSV not downloaded. ${reportErrorCopy(error, scope, params.groupBy).title}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button
        type="button"
        className="reports__button"
        aria-disabled={busy || unavailable || undefined}
        title={busy ? undefined : loading ? "Report is building" : unavailable ? "Run the report first" : undefined}
        onClick={() => void download()}
      >
        {busy ? "Preparing CSV…" : "Download CSV"}
      </button>
      <span className="reports__message" role="status" aria-live="polite">
        {message}
      </span>
    </>
  );
}

// --- errors ----------------------------------------------------------------------

export interface ErrorCopy {
  title: string;
  body?: string;
  retry?: boolean;
  dropBillingOnly?: boolean;
  signIn?: boolean;
}

const NOT_PERSON_COPY: ErrorCopy = {
  title: "Reports aren’t on for your account yet",
  body: "Reports come with time tracking, which an administrator switches on for each person. When it’s on, sign out and sign back in.",
};

/**
 * Fixed copy for a failed report. `notPerson`: the shared timer state says this
 * account is not a `spec-humans` person, which turns a project 404 into "not on
 * for your account" rather than "not a member". Exported for tests.
 */
export function reportErrorCopy(error: unknown, scope: ReportScope, groupBy: GroupBy = "client", notPerson = false): ErrorCopy {
  if (isReportError(error, "not_person") || (notPerson && isReportError(error, "denied"))) return NOT_PERSON_COPY;
  if (isReportError(error, "denied")) {
    return {
      title: scope.kind === "project" ? `No report for ${scope.slug}` : "No report",
      body: "The project doesn’t exist, or you’re not a member. Admin and agent accounts have no reports. Ask a project manager to add you.",
    };
  }
  if (isReportError(error, "needs_billing")) {
    return {
      title: "Time in each status and per-person totals need billing access",
      body: "Without billing access a report shows only your own tracked time.",
      dropBillingOnly: true,
    };
  }
  if (isReportError(error, "forbidden")) return { title: "This account can’t run reports" };
  if (isReportError(error, "signed_out")) return { title: "You’re signed out", body: "Sign in again to run a report.", signIn: true };
  if (isReportError(error, "no_person")) return { title: "Sign in to see reports", body: "This dashboard isn’t signed in, so there’s no time to report." };
  if (isReportError(error, "blocked")) {
    return { title: "Blocked before reaching the server", body: "Try again. If it repeats, tell an administrator.", retry: true };
  }
  if (isReportError(error, "too_many_projects")) {
    return {
      title: "Too many projects for one report",
      body: "A report across projects can cover at most 20. Open a project and run its report there.",
    };
  }
  if (isReportError(error, "too_large")) {
    return {
      title: "Report too large",
      body: (() => {
        const coarser = coarserGroups(groupBy);
        return `The server returns a whole report or none. Shorten the range${coarser ? `, or group by ${coarser}` : ""}.`;
      })(),
    };
  }
  if (isReportError(error, "invalid")) return { title: "The server refused these settings", body: "Check the dates and try again." };
  if (isReportError(error, "rate_limited")) {
    const wait = error.retryAfter ?? 60;
    const span = wait >= 90 ? `about ${Math.round(wait / 60)} minutes` : wait > 50 ? "about a minute" : `${wait} ${wait === 1 ? "second" : "seconds"}`;
    return { title: "Too many reports", body: `Wait ${span}, then run it again.`, retry: true };
  }
  if (isReportError(error, "network")) return { title: "The server couldn’t be reached", body: "Check your connection and try again.", retry: true };
  return { title: "Report failed", body: "Server error. Try again.", retry: true };
}

export function ReportErrorNotice({
  error,
  scope,
  groupBy = "client",
  notPerson = false,
  onRetry,
  onDropBillingOnly,
  onSignIn,
}: {
  error: unknown;
  scope: ReportScope;
  groupBy?: GroupBy;
  notPerson?: boolean;
  onRetry?: () => void;
  onDropBillingOnly?: () => void;
  onSignIn?: () => void;
}) {
  const copy = reportErrorCopy(error, scope, groupBy, notPerson);
  return (
    <Card className="reports__notice">
      <h2 className="reports__notice-title">{copy.title}</h2>
      {copy.body && <p>{copy.body}</p>}
      {copy.dropBillingOnly && onDropBillingOnly && (
        <button type="button" className="reports__button" onClick={onDropBillingOnly}>
          Show my tracked time
        </button>
      )}
      {copy.signIn && onSignIn && (
        <button type="button" className="reports__button" onClick={onSignIn}>
          Sign in
        </button>
      )}
      {copy.retry && onRetry && (
        <button type="button" className="reports__button" onClick={onRetry}>
          Try again
        </button>
      )}
    </Card>
  );
}

// --- the result --------------------------------------------------------------------

/** The report: what it covers, the table, and the notes. Exported for render tests. */
export function ReportResult({ report, scope }: { report: Report; scope: ReportScope }) {
  const billing = report.view === "billing";
  const projects = report.projects;
  return (
    <div className="reports__result">
      {!(scope.kind === "all" && report.projects.length === 0) && <ReportSummary report={report} scope={scope} />}
      {report.rows.length === 0 ? (
        <EmptyReport report={report} scope={scope} />
      ) : (
        <ReportTable report={report} scope={scope} />
      )}
      {billing && report.rows.length > 0 && (
        <ul className="reports__notes">
          <li>Rows and totals are rounded separately, so rows can differ from the total by a few minor units.</li>
          <li>Total time counts running and unattributed time too; money counts only stopped, attributed time.</li>
          <li>
            A report isn&rsquo;t an invoice record: running it again uses today&rsquo;s rates and clients. Keep the CSV
            you invoice from.
          </li>
        </ul>
      )}
      {scope.kind === "all" && projects.length > 0 && (
        <p className="reports__muted">
          Projects in this report:{" "}
          {projects.map((slug, i) => (
            <span key={slug}>
              {i > 0 ? ", " : ""}
              <Link to={`/projects/${encodeURIComponent(slug)}/reports`}>{slug}</Link>
            </span>
          ))}
          .
        </p>
      )}
    </div>
  );
}

function ReportSummary({ report, scope }: { report: Report; scope: ReportScope }) {
  const billing = report.view === "billing";
  const days = `${formatUtcDay(report.range.from)} to ${formatUtcDay(report.range.to)} (UTC)`;
  const endsEarly = report.range.end && report.generated_at && report.range.end === report.generated_at;
  return (
    <div className="reports__summary">
      <p>
        <strong>{billing ? "Everyone’s time and money" : "Your tracked time"}</strong>, {days}.
        {report.range.start && report.range.end && utcMidnightLocalTime(Date.parse(report.range.start)) === null && endsEarly && (
          <>
            {" "}
            Ends <time dateTime={report.range.end}>{formatInstant(report.range.end)}</time> (now).
          </>
        )}
        {report.range.start && report.range.end && utcMidnightLocalTime(Date.parse(report.range.start)) !== null && (
          <>
            {" "}
            In your time zone that&rsquo;s <time dateTime={report.range.start}>{formatInstant(report.range.start)}</time> to{" "}
            <time dateTime={report.range.end}>{formatInstant(report.range.end)}</time>
            {endsEarly ? " (now)" : ""}.
          </>
        )}
      </p>
      {!billing && (
        <p className="reports__muted">
          {scope.kind === "all"
            ? `Your own time across the ${report.projects.length === 1 ? "project" : `${report.projects.length} projects`} you're a member of. `
            : ""}
          Money and other people&rsquo;s time need billing access on the project.
        </p>
      )}
      {billing && scope.kind === "all" && (
        <p className="reports__muted">
          Covers only projects where you have billing. For your own time on others, open each project&rsquo;s report.
        </p>
      )}
    </div>
  );
}

function EmptyReport({ report, scope }: { report: Report; scope: ReportScope }) {
  if (scope.kind === "all" && report.projects.length === 0) {
    return (
      <Card className="reports__notice">
        <h2 className="reports__notice-title">You&rsquo;re not a member of any project yet</h2>
        <p>Reports cover the projects you&rsquo;re a member of. Ask a project manager to add you.</p>
      </Card>
    );
  }
  return (
    <Card className="reports__notice">
      <h2 className="reports__notice-title">
        {report.view === "billing" ? "No time recorded in this range" : "You have no tracked time in this range"}
      </h2>
      <p>
        No time from {formatUtcDay(report.range.from)} to {formatUtcDay(report.range.to)} (UTC).{" "}
        {report.view === "own" && (
          <>
            Time you track with a task timer, or add on <Link to="/time">My time</Link>, appears here.
          </>
        )}
      </p>
    </Card>
  );
}

// --- agent time (kept apart from staff hours) --------------------------------------

export type AgentTimeState =
  | { status: "loading" }
  | { status: "ready"; summary: AgentRunSummary }
  | { status: "error"; error: unknown };

/** Fixed copy for a failed agent-runs read; never the server's message. Exported for tests. */
export function agentTimeErrorCopy(error: unknown): { text: string; retry: boolean } {
  if (isAgentRunError(error, "forbidden")) {
    return { text: "Agent runs are readable by people only, not agent accounts or API-key mode.", retry: false };
  }
  if (isAgentRunError(error, "denied")) return { text: "You’re not a member of this project, so its agent runs aren’t shown.", retry: false };
  if (isAgentRunError(error, "invalid")) return { text: "Agent time can’t be shown for this range.", retry: false };
  if (isAgentRunError(error, "signed_out")) return { text: "Your session has ended. Sign in again to see agent time.", retry: false };
  if (isAgentRunError(error, "blocked")) return { text: "Agent time was blocked on the way to the server.", retry: false };
  if (isAgentRunError(error, "too_many_runs")) return { text: "Too many agent runs to total in this range. Choose a shorter date range.", retry: false };
  return { text: "Agent time couldn’t be loaded. Try again.", retry: true };
}

/**
 * Agent time: per-task agent-run duration (and cost, where billing is on) from the
 * agent-runs summary, for the report's own resolved range. It is NEVER added to
 * staff hours, totals, invoices or the CSV: timers are for people (H10), and agent
 * board moves do not start them. Agent runs are per project, so the cross-project
 * report does not fan out; it points at each project's report instead.
 */
export function agentTimeRequest(
  report: Report,
  scope: ReportScope,
): { slug: string; from: string; to: string; groupBy: "task" } | null {
  if (scope.kind !== "project") return null;
  const { start, end } = report.range;
  if (!start || !end) return null;
  if (!(new Date(start).getTime() < new Date(end).getTime())) return null;
  return { slug: scope.slug, from: start, to: end, groupBy: "task" };
}

/** The short live-region text for the agent time card. Exported for tests. */
export function agentTimeAnnouncement(requested: boolean, state: AgentTimeState): string {
  if (!requested) return "No agent runs in this range.";
  if (state.status === "loading") return "Loading agent time.";
  if (state.status === "error") return agentTimeErrorCopy(state.error).text;
  const n = state.summary.rows.length;
  if (n === 0) return "No agent runs in this range.";
  return `Agent time loaded: ${n} ${n === 1 ? "row" : "rows"}.`;
}

export function AgentTimeSection({ report, scope }: { report: Report; scope: ReportScope }) {
  const req = agentTimeRequest(report, scope);
  const slug = req?.slug ?? null;
  const from = req?.from ?? null;
  const to = req?.to ?? null;
  const [state, setState] = useState<AgentTimeState>({ status: "loading" });
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    if (!req) return;
    const controller = new AbortController();
    setState({ status: "loading" });
    fetchAgentRunSummary(req.slug, { from: req.from, to: req.to }, controller.signal, req.groupBy)
      .then((summary) => {
        if (!controller.signal.aborted) setState({ status: "ready", summary });
      })
      .catch((error) => {
        if (!controller.signal.aborted) setState({ status: "error", error });
      });
    return () => controller.abort();
  }, [slug, from, to, report, retry]);

  if (scope.kind === "all") {
    if (report.projects.length === 0) return null;
    return (
      <AgentTimeCard>
        <p className="reports__muted">
          Agent time is per project. Open a project&rsquo;s report from the list above.
        </p>
      </AgentTimeCard>
    );
  }
  if (!report.range.start || !report.range.end) return null;
  return (
    <AgentTimeCard>
      {/* A short string only: a live region around the table would make screen readers read every row. */}
      <p className="reports__sr-only" role="status" aria-live="polite">
        {agentTimeAnnouncement(req !== null, state)}
      </p>
      {!req && <p>No agent runs in this range.</p>}
      {req && state.status === "loading" && <p className="reports__muted">Loading agent time&hellip;</p>}
      {req && state.status === "error" && (
        <AgentTimeError error={state.error} onRetry={() => setRetry((n) => n + 1)} />
      )}
      {req && state.status === "ready" && <AgentTimeTable summary={state.summary} slug={scope.slug} />}
      <p className="reports__muted">
        <Link to={`/projects/${encodeURIComponent(scope.slug)}/agent-runs`}>Agent runs for {scope.slug}</Link>
      </p>
    </AgentTimeCard>
  );
}

function AgentTimeCard({ children }: { children: ReactNode }) {
  return (
    <Card className="reports__agent">
      <h2 className="reports__notice-title">Agent time</h2>
      <p className="reports__muted">
        Agent runs on this project that started in this range, by task. Not part of staff hours, totals, invoices or
        the CSV.
      </p>
      <p className="reports__muted">
        Agent board moves never start a timer. Visible to every project member, not agent accounts. Cost needs
        billing.
      </p>
      {children}
    </Card>
  );
}

function AgentTimeError({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const copy = agentTimeErrorCopy(error);
  return (
    <div>
      <p>{copy.text}</p>
      {copy.retry && (
        <button type="button" className="reports__button" onClick={onRetry}>
          Try again
        </button>
      )}
    </div>
  );
}

/** Money in each currency per the agent-runs page: never a float, and unpriced is not 0. */
function AgentCost({ cost }: { cost: AgentRunCost | undefined }): ReactNode {
  if (!cost) return <NoValue />;
  const parts = Object.keys(cost.costs)
    .sort()
    .map((cur) => formatMinor(cost.costs[cur], cur));
  if (parts.length === 0) return cost.unpriced.length ? <>Not priced</> : <NoValue />;
  return (
    <>
      {parts.join(" + ")}
      {cost.unpriced.length > 0 && <span className="reports__sub">some usage not priced</span>}
    </>
  );
}

/** The agent-run rows and the summary's own totals. Exported for render tests. */
export function AgentTimeTable({ summary, slug }: { summary: AgentRunSummary; slug: string }) {
  const captionId = useId();
  if (summary.rows.length === 0) return <p>No agent runs in this range.</p>;
  // Cost is only shown when the server sent it: no billing, no column.
  const showCost = summary.totals.cost !== undefined || summary.rows.some((r) => r.cost !== undefined);
  const cells = (r: AgentRunTotals) => (
    <>
      <td role="cell" data-label="Runs" className="reports__num">
        <span className="reports__cell">{r.runs}</span>
      </td>
      <td role="cell" data-label="Wall time" className="reports__num">
        <span className="reports__cell">{formatSeconds(r.wall_seconds)}</span>
      </td>
      <td role="cell" data-label="Active time" className="reports__num">
        <span className="reports__cell">{formatSeconds(r.active_seconds)}</span>
      </td>
      {showCost && (
        <td role="cell" data-label="Cost" className="reports__num reports__amount">
          <span className="reports__cell">
            <AgentCost cost={r.cost} />
          </span>
        </td>
      )}
    </>
  );
  return (
    <div className="reports__table-wrap" role="region" aria-labelledby={captionId} tabIndex={0}>
      <table className="reports__table" role="table">
        <caption className="reports__sr-only" id={captionId}>
          Agent time by task
        </caption>
        <thead role="rowgroup">
          <tr role="row">
            <th scope="col" role="columnheader">Task</th>
            <th scope="col" role="columnheader" className="reports__num">Runs</th>
            <th scope="col" role="columnheader" className="reports__num">Wall time</th>
            <th scope="col" role="columnheader" className="reports__num">Active time</th>
            {showCost && <th scope="col" role="columnheader" className="reports__num">Cost</th>}
          </tr>
        </thead>
        <tbody role="rowgroup">
          {summary.rows.map((r, i) => (
            <tr key={`${r.key ?? ""}:${i}`} role="row">
              <th scope="row" role="rowheader" data-label="Task" className="reports__name">
                <span className="reports__cell">
                  {r.key ? (
                    <Link
                      to={`/projects/${encodeURIComponent(slug)}?${new URLSearchParams({ [TASK_PARAM]: r.key }).toString()}`}
                      aria-label={`Task ${r.key.slice(0, 8)}, open details`}
                    >
                      Task {r.key.slice(0, 8)}
                    </Link>
                  ) : (
                    "No task"
                  )}
                </span>
              </th>
              {cells(r)}
            </tr>
          ))}
        </tbody>
        <tfoot role="rowgroup">
          <tr role="row" className="reports__total">
            <th scope="row" role="rowheader" data-label="" className="reports__name">
              <span className="reports__cell">Agent totals</span>
            </th>
            {cells(summary.totals)}
          </tr>
        </tfoot>
      </table>
    </div>
  );
}

function currencyColumns(report: Report): string[] {
  const seen = new Set<string>();
  for (const a of report.currency_totals ?? []) seen.add(a.currency);
  for (const r of report.rows) for (const a of r.amounts ?? []) seen.add(a.currency);
  return [...seen].sort();
}

function amountIn(list: ReportAmount[] | undefined, currency: string): ReportAmount | undefined {
  return list?.find((a) => a.currency === currency);
}

/** The table. Below 640px each row is a labelled card. Exported for render tests. */
export function ReportTable({ report, scope }: { report: Report; scope: ReportScope }) {
  const billing = report.view === "billing";
  const groupBy = report.group_by;
  const statuses = billing && report.include.includes("status")
    ? statusColumns([report.totals.status_seconds, ...report.rows.map((r) => r.status_seconds)])
    : [];
  const currencies = billing ? currencyColumns(report) : [];
  const nameHeader = GROUP_LABEL[groupBy] ?? "Group";
  const anyNoRate = billing && report.rows.some((r) => r.price_flags?.includes("no_rate"));
  const showFlags = report.rows.some((r) => r.flags.length > 0 || (billing && (r.price_flags?.length ?? 0) > 0));
  const captionId = useId();
  return (
    <>
      {/* Wide reports scroll inside this region above 640px (keyboard: focus it, then arrow keys); below, rows are cards. */}
      <div className="reports__table-wrap" role="region" aria-labelledby={captionId} tabIndex={0}>
      <table className="reports__table" role="table">
        <caption className="reports__sr-only" id={captionId}>
          {billing ? "Time and money" : "Your tracked time"} by {nameHeader.toLowerCase()}
        </caption>
        <thead role="rowgroup">
          <tr role="row">
            <th scope="col" role="columnheader">{nameHeader}</th>
            <th scope="col" role="columnheader" className="reports__num">Tracked</th>
            {currencies.map((c) => (
              <th key={c} scope="col" role="columnheader" className="reports__num">{`Amount (${c})`}</th>
            ))}
            {statuses.map((s) => (
              <th key={s} scope="col" role="columnheader" className="reports__num">
                {statusHeader(s)}
              </th>
            ))}
            {showFlags && <th scope="col" role="columnheader">Notes</th>}
          </tr>
        </thead>
        <tbody role="rowgroup">
          {report.rows.map((row, i) => (
            <tr key={rowKey(row, i)} role="row">
              <th scope="row" role="rowheader" data-label={nameHeader} className="reports__name">
                <span className="reports__cell"><RowName row={row} groupBy={groupBy} scope={scope} /></span>
              </th>
              <td role="cell" data-label="Tracked" className="reports__num">
                <span className="reports__cell">{formatSeconds(row.tracked_seconds)}</span>
              </td>
              {currencies.map((c) => {
                const a = amountIn(row.amounts, c);
                return (
                  <td key={c} role="cell" data-label={`Amount (${c})`} className={a ? "reports__num reports__amount" : "reports__num reports__amount reports__cell--none"}>
                    <span className="reports__cell">{a ? formatMinor(a.amount_minor, c) : <NoValue />}</span>
                  </td>
                );
              })}
              {statuses.map((s) => (
                <td key={s} role="cell" data-label={statusHeader(s)} className="reports__num">
                  <span className="reports__cell">{formatSeconds(row.status_seconds?.[s] ?? 0)}</span>
                </td>
              ))}
              {showFlags && (() => {
                const flags = [...row.flags, ...(billing ? row.price_flags ?? [] : [])];
                return (
                  <td role="cell" data-label="Notes" className={flags.length ? undefined : "reports__cell--none"}>
                    <span className="reports__cell">
                      <RowFlags flags={flags} billing={billing} groupBy={groupBy} />
                    </span>
                  </td>
                );
              })()}
            </tr>
          ))}
        </tbody>
        <tfoot role="rowgroup">
          <tr role="row" className="reports__total">
            <th scope="row" role="rowheader" data-label="" className="reports__name">
              <span className="reports__cell">Total</span>
            </th>
            <td role="cell" data-label="Tracked" className="reports__num">
              <span className="reports__cell">{formatSeconds(report.totals.tracked_seconds)}</span>
            </td>
            {currencies.map((c) => {
              const a = amountIn(report.currency_totals, c);
              return (
                <td key={c} role="cell" data-label={`Amount (${c})`} className="reports__num reports__amount">
                  <span className="reports__cell">{a ? formatMinor(a.amount_minor, c) : <NoValue />}</span>
                </td>
              );
            })}
            {statuses.map((s) => (
              <td key={s} role="cell" data-label={statusHeader(s)} className="reports__num">
                <span className="reports__cell">{formatSeconds(report.totals.status_seconds?.[s] ?? 0)}</span>
              </td>
            ))}
            {showFlags && <td role="cell" data-label="" className="reports__cell--none" />}
          </tr>
        </tfoot>
      </table>
      </div>
      {anyNoRate && (
        <p className="reports__muted">
          No rate set: no rate in the client&rsquo;s currency, so priced at 0.
          {scope.kind === "project" && (
            <>
              {" "}
              <Link to={`/projects/${encodeURIComponent(scope.slug)}/rates`}>Set rates</Link>.
            </>
          )}
        </p>
      )}
    </>
  );
}

function rowKey(row: ReportRow, i: number): string {
  return [row.project, row.client_id, row.epic_key, row.task_id, row.principal_sub, i].map((v) => v ?? "").join("\u0000");
}

/** An empty cell: a dash to the eye, "none" to a screen reader. */
function NoValue(): ReactNode {
  return (
    <>
      <span aria-hidden="true">—</span>
      <span className="reports__sr-only">none</span>
    </>
  );
}

function RowFlags({ flags, billing, groupBy }: { flags: string[]; billing: boolean; groupBy: GroupBy }) {
  if (flags.length === 0) return null;
  return (
    <ul className="reports__flags">
      {flags.map((f) => (
        <li key={f} className={`reports__flag reports__flag--${f.replace(/[^a-z_]/g, "")}`}>
          {flagCopy(f, billing, groupBy)}
        </li>
      ))}
    </ul>
  );
}

/** The first cell: what the row is. Exported for tests. */
export function RowName({ row, groupBy, scope }: { row: ReportRow; groupBy: GroupBy; scope: ReportScope }) {
  const showProject = scope.kind === "all" && row.project && (groupBy === "epic" || groupBy === "task");
  const projectNote = showProject ? <span className="reports__sub">{row.project}</span> : null;
  switch (groupBy) {
    case "client":
      return <>{row.client_id ? row.label ?? "Unnamed client" : "No client"}</>;
    case "project":
      return (
        <>
          {row.label ?? row.project ?? "—"}
          {row.project && row.label && row.label !== row.project ? <span className="reports__sub">{row.project}</span> : null}
        </>
      );
    case "epic":
      return (
        <>
          {row.epic_key ? row.label ?? row.epic_key : "No epic"}
          {row.epic_key && row.label ? <span className="reports__sub">{row.epic_key}</span> : null}
          {projectNote}
        </>
      );
    case "task": {
      if (!row.task_id) return <>—</>;
      const short = row.task_id.slice(0, 8);
      if (row.flags.includes("deleted") || !row.project) {
        return (
          <>
            <span>Task {short}</span>
            {row.epic_key ? <span className="reports__sub">{row.epic_key}</span> : null}
            {projectNote}
          </>
        );
      }
      const href = `/projects/${encodeURIComponent(row.project)}?${new URLSearchParams({ [TASK_PARAM]: row.task_id }).toString()}`;
      return (
        <>
          <Link to={href} aria-label={`Task ${short}, open details`}>
            Task {short}
          </Link>
          {row.epic_key ? <span className="reports__sub">{row.epic_key}</span> : null}
          {projectNote}
        </>
      );
    }
    case "principal":
      return <>{row.label ?? "Former member"}</>;
    default:
      return <>{row.label ?? "—"}</>;
  }
}
