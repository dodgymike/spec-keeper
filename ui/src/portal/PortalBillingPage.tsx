/**
 * PORTAL-5: `/portal/projects/:slug/billing`, the hours (and, if shared, money)
 * behind a project's work. Totals for the project, per workstream and per piece
 * of work only: never rates, never who spent the time (H3).
 *
 * The data comes through `useBillingSource()` (billing.ts). Until PORTAL-3
 * exists the default source answers "not shared", so this page shows the
 * not-shared state and makes no billing request. The project is loaded first:
 * an unknown or unshared project is the usual not-found, never "not shared".
 */
import { Link, useParams } from "react-router-dom";
import { getPortalProject, type PortalProject } from "./api";
import { formatAmount, formatHours, useBillingSource, type BillingSummary } from "./billing";
import { Crumbs, LoadError, Loading, NotFound, PageHeading, useDocumentTitle, useLoad } from "./common";

interface BillingData {
  project: PortalProject;
  summary: BillingSummary;
}

export function PortalBillingPage() {
  const { slug = "" } = useParams();
  const source = useBillingSource();
  const { state, reload } = useLoad(async (): Promise<BillingData> => {
    const project = await getPortalProject(slug);
    return { project, summary: await source.summary(project.slug) };
  }, slug);
  useDocumentTitle(state.phase === "ready" ? `${billingTitle(state.data.summary)} · ${state.data.project.name}` : null);

  if (state.phase === "not-found") return <NotFound />;
  if (state.phase === "loading") return <Loading label="Loading hours and costs…" />;
  if (state.phase === "error") return <LoadError what="this page" onRetry={reload} page />;
  return <BillingView project={state.data.project} summary={state.data.summary} />;
}

/** "Hours and costs" when money is shared, "Hours" when only time is, "Hours and costs" when nothing is. */
export function billingTitle(summary: BillingSummary): string {
  return summary.shared && !summary.showAmounts ? "Hours" : "Hours and costs";
}

export function BillingView({ project, summary }: BillingData) {
  const projectHref = `/portal/projects/${encodeURIComponent(project.slug)}`;
  const title = billingTitle(summary);
  return (
    <section aria-labelledby="portal-billing-title">
      <Crumbs items={[{ label: "Your projects", to: "/portal" }, { label: project.name, to: projectHref }, { label: title }]} />
      <PageHeading id="portal-billing-title">{title}</PageHeading>
      {!summary.shared ? (
        <div className="portal__empty">
          <p className="portal__state-title">We haven&apos;t shared hours or costs for this project.</p>
          <p>If you&apos;d like to see them, ask your project contact.</p>
          <p>
            <Link to={projectHref}>Back to {project.name}</Link>
          </p>
        </div>
      ) : (
        <BillingTables summary={summary} slug={project.slug} />
      )}
    </section>
  );
}

function BillingTables({ summary, slug }: { summary: Extract<BillingSummary, { shared: true }>; slug: string }) {
  const money = summary.showAmounts;
  const cur = summary.currency;
  return (
    <>
      <p className="portal__lede">
        {money
          ? "The time we've recorded on your work so far, and what it comes to, as totals for each workstream and piece of work."
          : "The time we've recorded on your work so far, as totals for each workstream and piece of work."}
      </p>
      <dl className="portal__facts portal__billing-totals">
        <div>
          <dt>Total time</dt>
          <dd>{formatHours(summary.totals.hours)}</dd>
        </div>
        {money ? (
          <div>
            <dt>Total cost</dt>
            <dd>{formatAmount(summary.totals.amount, cur)}</dd>
          </div>
        ) : null}
      </dl>

      <BillingTable
        id="portal-billing-epics"
        slug={slug}
        caption="By workstream"
        firstHeader="Workstream"
        money={money}
        currency={cur}
        empty="No time recorded against a workstream yet."
        rows={summary.epics.map((e, i) => ({ key: `e${i}`, label: e.title, hours: e.hours, amount: e.amount }))}
      />
      <BillingTable
        id="portal-billing-tasks"
        slug={slug}
        caption="By piece of work"
        firstHeader="Work"
        money={money}
        currency={cur}
        empty="No time recorded against a piece of work yet."
        rows={summary.tasks.map((t) => ({ key: t.public_id, label: t.title, hours: t.hours, amount: t.amount, publicId: t.public_id }))}
      />
    </>
  );
}

interface Row {
  key: string;
  label: string;
  hours: number | null;
  amount: string | null;
  publicId?: string;
}

function BillingTable({
  id,
  slug,
  caption,
  firstHeader,
  money,
  currency,
  rows,
  empty,
}: {
  id: string;
  slug: string;
  caption: string;
  firstHeader: string;
  money: boolean;
  currency: string | null;
  rows: Row[];
  empty: string;
}) {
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
                <td className="portal__num">{formatHours(r.hours)}</td>
                {money ? <td className="portal__num">{formatAmount(r.amount, currency)}</td> : null}
              </tr>
            ))}
          </tbody>
        </table>
        </div>
      )}
    </section>
  );
}
