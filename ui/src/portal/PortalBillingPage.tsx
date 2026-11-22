/**
 * PORTAL-5: `/portal/projects/:slug/billing`, the hours (and, if shared, money)
 * behind a project's work over a date range. Totals for the project, per
 * workstream and per piece of work only: never rates, never who spent the time (H3).
 *
 * The project is loaded first: an unknown or unshared project is the usual
 * not-found, never "not shared". Only then is the summary asked for, through
 * `useBillingSource()` (billing.ts), with the range from `?from=&to=` (either
 * may be absent: the server then uses the last 90 days). A billing 404 after
 * the project loaded is the same not-found. Not shared is one fixed state with
 * no figures and no date picker: the server's answer is the same for any range.
 */
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { ApiError } from "../api/client";
import { getPortalProject, isNotFound, type PortalProject } from "./api";
import {
  MAX_DAY,
  MIN_DAY,
  anyPartlyPriced,
  formatDay,
  formatHours,
  formatMoney,
  isDay,
  rangeProblem,
  useBillingSource,
  type BillingFigures,
  type BillingRange,
  type BillingSummary,
  type SharedBillingSummary,
} from "./billing";
import { Crumbs, LoadError, Loading, NotFound, PageHeading, useDocumentTitle, useLoad } from "./common";

/** What the summary request came to. `range` is a 422 (bad or too-large range), `busy` a 429. */
export type SummaryState =
  | { phase: "loading" }
  | { phase: "ready"; summary: BillingSummary }
  | { phase: "not-found" }
  | { phase: "range" }
  | { phase: "busy" }
  | { phase: "error" };

function rangeFrom(params: URLSearchParams): BillingRange {
  const range: BillingRange = {};
  const from = params.get("from");
  const to = params.get("to");
  // A malformed date in a link is dropped (the server default applies), never sent.
  if (isDay(from)) range.from = from;
  if (isDay(to)) range.to = to;
  return range;
}

function useSummary(slug: string | null, range: BillingRange): { state: SummaryState; last: SharedBillingSummary | null; reload: () => void } {
  const source = useBillingSource();
  const key = slug === null ? null : `${slug}|${range.from ?? ""}|${range.to ?? ""}`;
  const [held, setHeld] = useState<{ key: string | null; state: SummaryState }>({ key, state: { phase: "loading" } });
  const [attempt, setAttempt] = useState(0);
  // The last shared summary, so the date picker stays put while a new range loads.
  // Keyed by slug: another project's sharing flags and dates never show under this one.
  const last = useRef<{ slug: string; summary: SharedBillingSummary } | null>(null);
  const rangeRef = useRef(range);
  rangeRef.current = range;

  useEffect(() => {
    if (slug === null) return;
    let live = true;
    setHeld({ key, state: { phase: "loading" } });
    source.summary(slug, rangeRef.current).then(
      (summary) => {
        if (!live) return;
        last.current = summary.shared ? { slug, summary } : null;
        setHeld({ key, state: { phase: "ready", summary } });
      },
      (err) => {
        if (!live) return;
        const status = err instanceof ApiError ? err.status : 0;
        const phase = isNotFound(err) ? "not-found" : status === 422 ? "range" : status === 429 ? "busy" : "error";
        setHeld({ key, state: { phase } });
      },
    );
    return () => {
      live = false;
    };
  }, [source, slug, key, attempt]);

  const reload = useCallback(() => setAttempt((n) => n + 1), []);
  const kept = last.current && last.current.slug === slug ? last.current.summary : null;
  return { state: held.key === key ? held.state : { phase: "loading" }, last: kept, reload };
}

export function PortalBillingPage() {
  const { slug = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const range = rangeFrom(params);
  const { state: project, reload: reloadProject } = useLoad(() => getPortalProject(slug), slug);
  const ready = project.phase === "ready" ? project.data : null;
  const { state: summary, last, reload } = useSummary(ready ? ready.slug : null, range);
  const known = summary.phase === "ready" ? summary.summary : last;
  useDocumentTitle(ready ? `${billingTitle(known)} · ${ready.name}` : null);

  if (project.phase === "not-found" || summary.phase === "not-found") return <NotFound />;
  if (project.phase === "loading") return <Loading label="Loading…" />;
  if (project.phase === "error") return <LoadError what="this page" onRetry={reloadProject} page />;
  const onRange = (next: BillingRange) => {
    const same = next.from === range.from && next.to === range.to;
    if (same) reload();
    else setParams(next.from && next.to ? { from: next.from, to: next.to } : {});
  };
  return <BillingView project={project.data} state={summary} last={last} range={range} onRange={onRange} onRetry={reload} />;
}

/** "Hours" when only time is shared, "Hours and costs" otherwise (including when nothing is, or it is not known yet). */
export function billingTitle(summary: BillingSummary | null): string {
  return summary && summary.shared && !summary.showAmounts ? "Hours" : "Hours and costs";
}

export function BillingView({
  project,
  state,
  last = null,
  range = {},
  onRange = () => undefined,
  onRetry = () => undefined,
}: {
  project: PortalProject;
  state: SummaryState;
  last?: SharedBillingSummary | null;
  range?: BillingRange;
  onRange?: (range: BillingRange) => void;
  onRetry?: () => void;
}) {
  const projectHref = `/portal/projects/${encodeURIComponent(project.slug)}`;
  const current = state.phase === "ready" ? state.summary : null;
  const known = current ?? last;
  const title = billingTitle(known);
  const notShared = current !== null && !current.shared;
  // The picker shows once something is shared, or when the range itself was refused (so another can be chosen).
  const picker = !notShared && (known !== null || state.phase === "range");
  const shown = known && known.shared ? known : null;

  return (
    <section aria-labelledby="portal-billing-title">
      <Crumbs items={[{ label: "Your projects", to: "/portal" }, { label: project.name, to: projectHref }, { label: title }]} />
      <PageHeading id="portal-billing-title">{title}</PageHeading>
      {notShared ? (
        <div className="portal__empty">
          <p className="portal__state-title">We haven&apos;t shared hours or costs for this project.</p>
          <p>If you&apos;d like to see them, ask your project contact.</p>
          <p>
            <Link to={projectHref}>Back to {project.name}</Link>
          </p>
        </div>
      ) : (
        <>
          {shown ? (
            <p className="portal__lede">
              {shown.showAmounts
                ? "The time we've recorded on your work in this period, and what it comes to, as totals for each workstream and piece of work."
                : "The time we've recorded on your work in this period, as totals for each workstream and piece of work."}
            </p>
          ) : null}
          {picker ? (
            <RangePicker
              from={pickerDay("from", state, range, shown)}
              to={pickerDay("to", state, range, shown)}
              custom={Boolean(range.from || range.to)}
              onRange={onRange}
            />
          ) : null}
          <SummaryBody state={state} slug={project.slug} onRetry={onRetry} loading={`Loading ${title.toLowerCase()}…`} />
        </>
      )}
    </section>
  );
}

/**
 * The day a picker input shows: the server's range once it answered, else the
 * one asked for. While the server's DEFAULT range is loading, nothing (so the
 * "Showing" line never announces the previous range).
 */
function pickerDay(end: "from" | "to", state: SummaryState, range: BillingRange, shown: SharedBillingSummary | null): string {
  if (state.phase === "ready" && state.summary.shared) return state.summary[end] ?? range[end] ?? "";
  if (range[end]) return range[end] ?? "";
  // Loading the default range: blank until the server says what it used. After a refusal or error, the last range shown.
  return state.phase === "loading" ? "" : shown?.[end] ?? "";
}

function SummaryBody({ state, slug, onRetry, loading }: { state: SummaryState; slug: string; onRetry: () => void; loading: string }) {
  switch (state.phase) {
    case "loading":
      return <Loading label={loading} />;
    case "range":
      return (
        <div className="portal__state" role="alert">
          <p className="portal__state-title">We can&apos;t show those dates.</p>
          <p>Choose an end date on or after the start date, no more than 366 days later.</p>
        </div>
      );
    case "busy":
      return (
        <div className="portal__state" role="alert">
          <p className="portal__state-title">This page has been refreshed a lot in a short time.</p>
          <p>Wait a minute, then try again.</p>
          <p>
            <button type="button" className="portal__button portal__button--secondary" onClick={onRetry}>
              Try again
            </button>
          </p>
        </div>
      );
    case "error":
      return <LoadError what="hours and costs" onRetry={onRetry} />;
    case "ready":
      return state.summary.shared ? <BillingTables summary={state.summary} slug={slug} /> : null;
    default:
      return null;
  }
}

function RangePicker({ from, to, custom, onRange }: { from: string; to: string; custom: boolean; onRange: (r: BillingRange) => void }) {
  const [start, setStart] = useState(from);
  const [end, setEnd] = useState(to);
  const [problem, setProblem] = useState<string | null>(null);
  // Bumped on every refused submit, so focus moves (and the error is read) each time.
  const [refused, setRefused] = useState(0);
  const startRef = useRef<HTMLInputElement>(null);
  const showRef = useRef<HTMLButtonElement>(null);
  // Follow the range the server actually used (e.g. its default, or after Back/Forward).
  useEffect(() => {
    setStart(from);
    setEnd(to);
    setProblem(null);
  }, [from, to]);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const why = rangeProblem(start, end);
    setProblem(why);
    if (why) {
      setRefused((n) => n + 1);
      return;
    }
    onRange({ from: start, to: end });
  };
  // After the render that ties the error to the inputs (aria-describedby): move focus to From so
  // the error is read with it. If From already had focus (Enter pressed in it), blur first, or
  // nothing would be announced.
  useEffect(() => {
    const el = startRef.current;
    if (!refused || !el) return;
    if (document.activeElement === el) el.blur();
    el.focus();
  }, [refused]);
  const shownFrom = formatDay(from);
  const shownTo = formatDay(to);

  return (
    <form className="portal__range" onSubmit={submit} noValidate aria-labelledby="portal-billing-range">
      <h2 id="portal-billing-range" className="portal__section-title">
        Period
      </h2>
      {shownFrom && shownTo ? (
        <p className="portal__quiet" aria-live="polite">
          Showing {shownFrom} to {shownTo}. Each day runs midnight to midnight UTC (Greenwich Mean Time).
        </p>
      ) : null}
      <div className="portal__filters">
        <div className="portal__field">
          <label htmlFor="portal-billing-from">From</label>
          <input
            id="portal-billing-from"
            ref={startRef}
            type="date"
            min={MIN_DAY}
            max={MAX_DAY}
            value={start}
            onChange={(e) => setStart(e.target.value)}
            aria-invalid={problem ? true : undefined}
            aria-describedby={problem ? "portal-billing-range-error" : undefined}
          />
        </div>
        <div className="portal__field">
          <label htmlFor="portal-billing-to">To</label>
          <input
            id="portal-billing-to"
            type="date"
            min={MIN_DAY}
            max={MAX_DAY}
            value={end}
            onChange={(e) => setEnd(e.target.value)}
            aria-invalid={problem ? true : undefined}
            aria-describedby={problem ? "portal-billing-range-error" : undefined}
          />
        </div>
        <div className="portal__range-actions">
          <button type="submit" className="portal__button" ref={showRef}>
            Show
          </button>
          {custom ? (
            <button type="button" className="portal__button portal__button--secondary" onClick={() => {
                // This button goes away once the range is cleared: keep focus in the form.
                showRef.current?.focus();
                onRange({});
              }}
            >
              Last 90 days
            </button>
          ) : null}
        </div>
      </div>
      {problem ? (
        <p id="portal-billing-range-error" className="portal__error">
          {problem}
        </p>
      ) : null}
    </form>
  );
}

const PARTLY = "Excludes time with no rate";

function Money({ f, summary }: { f: BillingFigures; summary: SharedBillingSummary }) {
  return (
    <>
      {formatMoney(f.amountMinor, summary.exponent, summary.currency)}
      {f.fullyPriced === false ? " " : null}
      {f.fullyPriced === false ? <span className="portal__partial">{PARTLY}</span> : null}
    </>
  );
}

function BillingTables({ summary, slug }: { summary: SharedBillingSummary; slug: string }) {
  const money = summary.showAmounts;
  const empty = summary.totals.hundredths === 0 && summary.epics.length === 0 && summary.tasks.length === 0;
  return (
    <>
      {/* Its own (visually hidden) heading, so the totals do not sit under "Period" in the outline. */}
      <section aria-labelledby="portal-billing-totals">
        <h2 id="portal-billing-totals" className="sr-only">
          Totals
        </h2>
        <dl className="portal__facts portal__billing-totals">
          <div>
            <dt>Total time</dt>
            <dd>{formatHours(summary.totals.hundredths)}</dd>
          </div>
          {money ? (
            <div>
              <dt>Total cost</dt>
              <dd>
                <Money f={summary.totals} summary={summary} />
              </dd>
            </div>
          ) : null}
        </dl>
        {anyPartlyPriced(summary) ? (
          <p className="portal__note-partial">
            Some of this time has no rate, so it isn&apos;t counted in the costs. It is still counted in the hours. Costs marked
            &ldquo;{PARTLY}&rdquo; cover only the time that has a rate. If you have questions, ask your project contact.
          </p>
        ) : null}
      </section>
      {empty ? (
        <p className="portal__quiet">No time recorded in this period.</p>
      ) : (
        <>
          <BillingTable
            id="portal-billing-epics"
            slug={slug}
            caption="By workstream"
            firstHeader="Workstream"
            summary={summary}
            empty="No time recorded against a workstream in this period."
            rows={summary.epics.map((e, i) => ({ key: `e${i}`, label: e.title, f: e }))}
          />
          <BillingTable
            id="portal-billing-tasks"
            slug={slug}
            caption="By piece of work"
            firstHeader="Work"
            summary={summary}
            empty="No time recorded against a piece of work in this period."
            rows={summary.tasks.map((t) => ({ key: t.public_id, label: t.title, f: t, publicId: t.public_id }))}
          />
        </>
      )}
    </>
  );
}

interface Row {
  key: string;
  label: string;
  f: BillingFigures;
  publicId?: string;
}

function BillingTable({
  id,
  slug,
  caption,
  firstHeader,
  summary,
  rows,
  empty,
}: {
  id: string;
  slug: string;
  caption: string;
  firstHeader: string;
  summary: SharedBillingSummary;
  rows: Row[];
  empty: string;
}) {
  const money = summary.showAmounts;
  return (
    <section className="portal__section">
      <h2 id={id} className="portal__section-title">
        {caption}
      </h2>
      {rows.length === 0 ? (
        <p className="portal__quiet">{empty}</p>
      ) : (
        // Scrolls sideways inside itself if a row is ever wider than the screen; focusable so a keyboard can scroll it.
        <div className="portal__table-wrap" role="region" aria-labelledby={id} tabIndex={0}>
          <table className="portal__table" aria-labelledby={id}>
            <thead>
              <tr>
                <th scope="col">{firstHeader}</th>
                <th scope="col" className="portal__num">
                  Time
                </th>
                {money ? (
                  <th scope="col" className="portal__num">
                    Cost
                  </th>
                ) : null}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.key}>
                  <th scope="row">
                    {r.publicId ? (
                      <Link to={`/portal/projects/${encodeURIComponent(slug)}/tasks/${r.publicId}`}>{r.label}</Link>
                    ) : (
                      r.label
                    )}
                  </th>
                  <td className="portal__num">{formatHours(r.f.hundredths, true)}</td>
                  {money ? (
                    <td className="portal__num">
                      <Money f={r.f} summary={summary} />
                    </td>
                  ) : null}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
