/**
 * Reports (BILLING-6): tracked time, time in each status, and money per client,
 * project, epic, task or person, over the BILLING-5 routes. Routes `/reports`
 * (across your projects) and `/projects/:slug/reports` (one project).
 *
 * TWO VIEWS, BOTH FIRST-CLASS. The server decides from your membership:
 * - `own` (no billing on the project): your own tracked time. This is what
 *   everyone sees in production until the `spec-humans` backfill grants billing,
 *   so it is a complete page, not an error or an upsell.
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
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";

import {
  fetchReport,
  fetchReportCsv,
  isReportError,
  type Report,
  type ReportAmount,
  type ReportRow,
  type ReportScope,
} from "../api/reports";
import { Card } from "../components/Card";
import { formatInstant, formatMinor, localTimeZoneName } from "../lib/rates";
import {
  GROUP_LABEL,
  RANGE_PRESETS,
  STATUS_LABEL,
  flagCopy,
  formatSeconds,
  formatUtcDay,
  needsBilling,
  paramsFromSearch,
  presetRange,
  rangeProblem,
  rangeProblemMessage,
  searchFromParams,
  statusColumns,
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
  | { status: "loading" }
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
  const [state, setState] = useState<LoadState>({ status: "loading" });
  // Billing-only controls appear once the server has answered with the billing view (or the URL already asks).
  const [billingSeen, setBillingSeen] = useState(false);
  const [announcement, setAnnouncement] = useState("");
  const fromRef = useRef<HTMLInputElement>(null);
  const toRef = useRef<HTMLInputElement>(null);
  const ids = useId();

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
    setState({ status: "loading" });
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
        setState({ status: "error", error, params });
        setAnnouncement(reportErrorCopy(error, scope).title);
      });
    return () => controller.abort();
    // `scope` is fixed for this keyed view.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [appliedKey, run, now]);

  function submit(event: FormEvent) {
    event.preventDefault();
    const bad = rangeProblem(draft.from, draft.to);
    setProblem(bad);
    if (bad) {
      (bad === "to_invalid" || bad === "reversed" || bad === "too_long" ? toRef : fromRef).current?.focus();
      return;
    }
    const next = { ...draft, status: draft.status && draft.groupBy !== "principal" };
    setSearchParams(searchFromParams(next));
    setRun((n) => n + 1);
  }

  function dropBillingOnly() {
    const next: ReportParams = { ...applied, status: false, groupBy: applied.groupBy === "principal" ? "client" : applied.groupBy };
    setSearchParams(searchFromParams(next));
  }

  const showBillingControls = billingSeen || needsBilling(applied);
  const projectHref = scope.kind === "project" ? `/projects/${encodeURIComponent(scope.slug)}` : null;
  const report = state.status === "ready" ? state.report : null;
  const problemId = `${ids}-range-problem`;
  const tz = localTimeZoneName();

  return (
    <section className="reports" aria-busy={state.status === "loading"}>
      {projectHref && (
        <p className="reports__back">
          <Link to={projectHref}>&larr; Back to {scope.kind === "project" ? scope.slug : ""}</Link>
        </p>
      )}
      <div className="reports__head">
        <h1 className="reports__title">{scope.kind === "project" ? `Reports: ${scope.slug}` : "Reports"}</h1>
        {projectHref && report?.view === "billing" && (
          <Link className="reports__head-link" to={`${projectHref}/rates`}>
            Rates
          </Link>
        )}
      </div>

      <form className="reports__controls" onSubmit={submit} noValidate aria-label="Report settings">
        <fieldset className="reports__fieldset">
          <legend className="reports__legend">Dates</legend>
          <p className="reports__hint" id={`${ids}-utc`}>
            Days run midnight to midnight UTC, not in your time zone ({tz}). The end day is included.
          </p>
          <div className="reports__presets">
            {RANGE_PRESETS.map(([preset, label]) => (
              <button
                key={preset}
                type="button"
                className="reports__button reports__button--small"
                onClick={() => {
                  const range = presetRange(preset, Date.now());
                  setDraft((d) => ({ ...d, ...range }));
                  setProblem(null);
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
                aria-invalid={problem === "from_invalid" || problem === "out_of_bounds" ? true : undefined}
                aria-describedby={`${ids}-utc${problem ? ` ${problemId}` : ""}`}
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
                aria-invalid={problem && problem !== "from_invalid" ? true : undefined}
                aria-describedby={`${ids}-utc${problem ? ` ${problemId}` : ""}`}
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
                  checked={draft.status && draft.groupBy !== "principal"}
                  disabled={draft.groupBy === "principal"}
                  aria-describedby={draft.groupBy === "principal" ? `${ids}-status-hint` : undefined}
                  onChange={(e) => setDraft((d) => ({ ...d, status: e.target.checked }))}
                />
                Time in each status
              </label>
              {draft.groupBy === "principal" && (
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
          {report && <CsvButton scope={scope} params={applied} />}
        </div>
      </form>

      <p className="reports__sr-only" role="status" aria-live="polite">
        {announcement}
      </p>

      {state.status === "loading" && <p className="reports__muted">Building report&hellip;</p>}
      {state.status === "error" && state.error !== null && (
        <ReportErrorNotice
          error={state.error}
          scope={scope}
          onRetry={() => setRun((n) => n + 1)}
          onDropBillingOnly={dropBillingOnly}
        />
      )}
      {report && <ReportResult report={report} scope={scope} />}
    </section>
  );
}

// --- the CSV download ------------------------------------------------------------

function CsvButton({ scope, params }: { scope: ReportScope; params: ReportParams }) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  async function download() {
    if (busy) return;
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
      setMessage(`CSV not downloaded. ${reportErrorCopy(error, scope).title}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button
        type="button"
        className="reports__button"
        aria-disabled={busy || undefined}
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
}

/** Fixed copy for a failed report. Exported for tests. */
export function reportErrorCopy(error: unknown, scope: ReportScope): ErrorCopy {
  if (isReportError(error, "denied")) {
    return {
      title: scope.kind === "project" ? `Reports for ${scope.slug} are for its members` : "Reports are for project members",
      body: "Reports show time to the people who are members of the project. Administrators and agents are not included. To get access, ask a manager of this project.",
    };
  }
  if (isReportError(error, "needs_billing")) {
    return {
      title: "Time in each status and per-person totals need billing access",
      body: "Without billing access a report shows only your own tracked time.",
      dropBillingOnly: true,
    };
  }
  if (isReportError(error, "forbidden")) {
    return { title: "This account can't run reports", body: "Reports are for people. Agent accounts can't run them." };
  }
  if (isReportError(error, "signed_out")) return { title: "You're signed out", body: "Sign in again to run a report." };
  if (isReportError(error, "blocked")) {
    return { title: "The request was blocked before it reached the server", body: "Try again. If it keeps happening, tell an administrator.", retry: true };
  }
  if (isReportError(error, "too_many_projects")) {
    return {
      title: "This report covers too many projects",
      body: "A report across projects can cover at most 20. Open a project and run its report there.",
    };
  }
  if (isReportError(error, "too_large")) {
    return {
      title: "This report is too large to build",
      body: "Nothing was cut off: the server builds a whole report or none. Shorten the date range, or group by client, project or epic.",
    };
  }
  if (isReportError(error, "invalid")) return { title: "The server didn't accept these settings", body: "Check the dates and try again." };
  if (isReportError(error, "rate_limited")) {
    const wait = error.retryAfter ?? 60;
    return {
      title: "Too many reports in a short time",
      body: `Wait ${wait >= 90 ? `about ${Math.round(wait / 60)} minutes` : wait > 50 ? "about a minute" : `${wait} seconds`}, then run it again.`,
      retry: true,
    };
  }
  if (isReportError(error, "network")) return { title: "The server couldn't be reached", body: "Check your connection and try again.", retry: true };
  return { title: "The report couldn't be loaded", body: "The server had a problem. Try again.", retry: true };
}

export function ReportErrorNotice({
  error,
  scope,
  onRetry,
  onDropBillingOnly,
}: {
  error: unknown;
  scope: ReportScope;
  onRetry?: () => void;
  onDropBillingOnly?: () => void;
}) {
  const copy = reportErrorCopy(error, scope);
  return (
    <Card className="reports__notice">
      <h2 className="reports__notice-title">{copy.title}</h2>
      {copy.body && <p>{copy.body}</p>}
      {copy.dropBillingOnly && onDropBillingOnly && (
        <button type="button" className="reports__button" onClick={onDropBillingOnly}>
          Show my tracked time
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
      <ReportSummary report={report} scope={scope} />
      {report.rows.length === 0 ? (
        <EmptyReport report={report} scope={scope} />
      ) : (
        <ReportTable report={report} scope={scope} />
      )}
      {billing && report.rows.length > 0 && (
        <ul className="reports__notes">
          <li>Money is rounded once per row and once for each total, so rows can differ from the total by a few minor units.</li>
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
        <strong>{billing ? "Everyone's time and money" : "Your tracked time"}</strong>, {days}.
        {report.range.start && report.range.end && (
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
          Money and other people&rsquo;s time are shown only to people who handle billing on a project.
        </p>
      )}
      {billing && scope.kind === "all" && (
        <p className="reports__muted">
          This covers only the projects where you handle billing. For your own time on other projects, open that
          project&rsquo;s report.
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
        Try a longer range.{" "}
        {report.view === "own" && (
          <>
            Time you track with a task timer, or add on <Link to="/time">My time</Link>, appears here.
          </>
        )}
      </p>
    </Card>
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
  return (
    <>
      <table className="reports__table" role="table">
        <caption className="reports__sr-only">
          {billing ? "Time and money" : "Your tracked time"} by {nameHeader.toLowerCase()}
        </caption>
        <thead role="rowgroup">
          <tr role="row">
            <th scope="col" role="columnheader">{nameHeader}</th>
            <th scope="col" role="columnheader" className="reports__num">Tracked</th>
            {statuses.map((s) => (
              <th key={s} scope="col" role="columnheader" className="reports__num">
                {`In ${STATUS_LABEL[s] ?? s}`}
              </th>
            ))}
            {currencies.map((c) => (
              <th key={c} scope="col" role="columnheader" className="reports__num">{`Amount (${c})`}</th>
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
              {statuses.map((s) => (
                <td key={s} role="cell" data-label={`In ${STATUS_LABEL[s] ?? s}`} className="reports__num">
                  <span className="reports__cell">{formatSeconds(row.status_seconds?.[s] ?? 0)}</span>
                </td>
              ))}
              {currencies.map((c) => {
                const a = amountIn(row.amounts, c);
                return (
                  <td key={c} role="cell" data-label={`Amount (${c})`} className="reports__num reports__amount">
                    <span className="reports__cell">{a ? formatMinor(a.amount_minor, c) : "—"}</span>
                  </td>
                );
              })}
              {showFlags && (
                <td role="cell" data-label="Notes">
                  <span className="reports__cell">
                    <RowFlags flags={[...row.flags, ...(billing ? row.price_flags ?? [] : [])]} billing={billing} />
                  </span>
                </td>
              )}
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
            {statuses.map((s) => (
              <td key={s} role="cell" data-label={`In ${STATUS_LABEL[s] ?? s}`} className="reports__num">
                <span className="reports__cell">{formatSeconds(report.totals.status_seconds?.[s] ?? 0)}</span>
              </td>
            ))}
            {currencies.map((c) => {
              const a = amountIn(report.currency_totals, c);
              return (
                <td key={c} role="cell" data-label={`Amount (${c})`} className="reports__num reports__amount">
                  <span className="reports__cell">{a ? formatMinor(a.amount_minor, c) : "—"}</span>
                </td>
              );
            })}
            {showFlags && <td role="cell" data-label="" className="reports__empty-cell" />}
          </tr>
        </tfoot>
      </table>
      {anyNoRate && (
        <p className="reports__muted">
          Rows marked &ldquo;No rate set&rdquo; found no rate in their client&rsquo;s currency, so they&rsquo;re priced
          at 0.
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

function RowFlags({ flags, billing }: { flags: string[]; billing: boolean }) {
  if (flags.length === 0) return null;
  return (
    <ul className="reports__flags">
      {flags.map((f) => (
        <li key={f} className={`reports__flag reports__flag--${f.replace(/[^a-z_]/g, "")}`}>
          {flagCopy(f, billing)}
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
