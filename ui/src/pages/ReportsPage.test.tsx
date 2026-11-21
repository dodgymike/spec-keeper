/** BILLING-6 reports page render tests (SSR): the own view, the billing view, money, flags, empty and error copy. */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import { ReportRequestError, parseReport, type Report } from "../api/reports";
import { ReportErrorNotice, ReportResult, reportErrorCopy } from "./ReportsPage";

const RANGE = { from: "2026-11-01", to: "2026-11-30", start: "2026-11-01T00:00:00+00:00", end: "2026-11-21T12:00:00+00:00" };
const base = { range: RANGE, generated_at: "2026-11-21T12:00:00+00:00", include: ["tracked"], projects: ["lookhere"], rounding: "half_even_per_row", truncated: false };

const billing = (over: Record<string, unknown> = {}): Report =>
  parseReport({
    ...base,
    view: "billing",
    group_by: "client",
    rows: [
      { client_id: "c1", label: "Acme Ltd", tracked_seconds: 9000, flags: [], status_seconds: {}, amounts: [{ currency: "GBP", amount_minor: 23750, seconds: 9000, no_rate_seconds: 0 }, { currency: "JPY", amount_minor: 5000, seconds: 60, no_rate_seconds: 0 }], price_flags: [] },
      { client_id: "c2", label: "Bolt GmbH", tracked_seconds: 1800, flags: ["provisional"], status_seconds: {}, amounts: [{ currency: "EUR", amount_minor: 0, seconds: 1800, no_rate_seconds: 1800 }], price_flags: ["no_rate"] },
      { client_id: null, label: null, tracked_seconds: 600, flags: [], status_seconds: {}, amounts: [], price_flags: ["unattributed"] },
    ],
    totals: { tracked_seconds: 11400, status_seconds: {} },
    currency_totals: [
      { currency: "EUR", amount_minor: 0, seconds: 1800, no_rate_seconds: 1800 },
      { currency: "GBP", amount_minor: 23751, seconds: 9000, no_rate_seconds: 0 },
      { currency: "JPY", amount_minor: 5000, seconds: 60, no_rate_seconds: 0 },
    ],
    ...over,
  })!;

const own = (over: Record<string, unknown> = {}): Report =>
  parseReport({ ...base, view: "own", group_by: "task", rows: [{ project: "lookhere", task_id: "0b1c2d3e-0000-4000-8000-000000000001", epic_key: "BRAND", label: null, tracked_seconds: 3720, flags: ["provisional"] }], totals: { tracked_seconds: 3720 }, ...over })!;

const render = (node: JSX.Element) => renderToStaticMarkup(<MemoryRouter>{node}</MemoryRouter>);
const PROJECT = { kind: "project" as const, slug: "lookhere" };

describe("own view (no billing)", () => {
  it("is a complete page of your own time, with no money anywhere", () => {
    const html = render(<ReportResult report={own()} scope={PROJECT} />);
    expect(html).toContain("Your tracked time");
    expect(html).toMatch(/(1 Nov 2026|Nov 1, 2026) to (30 Nov 2026|Nov 30, 2026) \(UTC\)/);
    expect(html).toContain("1 h 02 min");
    expect(html).toContain("Money and other people’s time are shown only to people who handle billing on a project.");
    expect(html).toContain("Includes a running timer");
    expect(html).not.toMatch(/Amount|£|€|¥|GBP|EUR|priced|invoice|Rates/);
    expect(html).not.toContain("style=");
  });

  it("links a task row to the task, and marks a deleted task without a link", () => {
    const html = render(<ReportResult report={own()} scope={PROJECT} />);
    expect(html).toContain('href="/projects/lookhere?task=0b1c2d3e-0000-4000-8000-000000000001"');
    expect(html).toContain("Task 0b1c2d3e");
    const gone = render(<ReportResult report={own({ rows: [{ project: "lookhere", task_id: "0b1c2d3e-0000-4000-8000-000000000001", label: null, tracked_seconds: 60, flags: ["deleted"] }] })} scope={PROJECT} />);
    expect(gone).toContain("Task deleted");
    expect(gone).not.toContain("?task=");
  });

  it("even a leaky server body shows no money in the own view", () => {
    const leaky = parseReport({ ...base, view: "own", group_by: "client", rows: [{ client_id: "c1", label: "Acme", tracked_seconds: 60, flags: [], amounts: [{ currency: "GBP", amount_minor: 999 }] }], totals: { tracked_seconds: 60 }, currency_totals: [{ currency: "GBP", amount_minor: 999 }] })!;
    expect(render(<ReportResult report={leaky} scope={PROJECT} />)).not.toMatch(/999|9\.99|GBP|£/);
  });

  it("empty: says so, and points at My time", () => {
    const html = render(<ReportResult report={own({ rows: [], totals: { tracked_seconds: 0 } })} scope={PROJECT} />);
    expect(html).toContain("You have no tracked time in this range");
    expect(html).toContain('href="/time"');
    expect(html).not.toContain("<table");
  });

  it("across projects with no memberships", () => {
    const html = render(<ReportResult report={own({ rows: [], projects: [], totals: { tracked_seconds: 0 } })} scope={{ kind: "all" }} />);
    expect(html).toContain("You’re not a member of any project yet");
  });
});

describe("billing view", () => {
  it("shows money per currency with Intl, exact from minor units, and totals", () => {
    const html = render(<ReportResult report={billing()} scope={PROJECT} />);
    expect(html).toContain("Everyone&#x27;s time and money");
    expect(html).toContain(">Amount (GBP)<");
    expect(html).toContain(">Amount (JPY)<");
    expect(html).toContain("£237.50");
    expect(html).toContain("£237.51"); // the total is rounded once from the exact sum
    expect(html).toMatch(/¥5,000|JP¥5,000/);
    expect(html).toContain("€0.00");
    expect(html).toContain("2 h 30 min");
    expect(html).toContain(">Total<");
    expect(html).toContain("<tfoot");
    expect(html).toContain("rows can differ from the total");
  });

  it("labels unattributed time and flags in words", () => {
    const html = render(<ReportResult report={billing()} scope={PROJECT} />);
    expect(html).toContain("No client");
    expect(html).toContain("No client: not billed");
    expect(html).toContain("No rate set: priced at 0");
    expect(html).toContain("Includes running time, not priced until it stops");
    expect(html).toContain('href="/projects/lookhere/rates"');
  });

  it("adds a column per status when asked", () => {
    const r = billing({
      include: ["status", "tracked"],
      rows: [{ client_id: "c1", label: "Acme", tracked_seconds: 0, flags: [], status_seconds: { blocked: 7200, todo: 60 }, amounts: [], price_flags: [] }],
      totals: { tracked_seconds: 0, status_seconds: { blocked: 7200, todo: 60 } },
      currency_totals: [],
    });
    const html = render(<ReportResult report={r} scope={PROJECT} />);
    expect(html.indexOf(">In To do<")).toBeGreaterThan(0);
    expect(html.indexOf(">In Blocked<")).toBeGreaterThan(html.indexOf(">In To do<"));
  });

  it("is a table with headers, row headers and labels for the mobile cards", () => {
    const html = render(<ReportResult report={billing()} scope={PROJECT} />);
    expect(html).toContain("<caption");
    expect(html).toContain('scope="row"');
    expect(html).toContain('data-label="Amount (GBP)"');
    expect(html).not.toContain("style=");
  });

  it("across projects says what is left out", () => {
    const html = render(<ReportResult report={billing({ projects: ["a", "b"] })} scope={{ kind: "all" }} />);
    expect(html).toContain("only the projects where you handle billing");
    expect(html).toContain('href="/projects/a/reports"');
  });
});

describe("error copy", () => {
  const err = (kind: ConstructorParameters<typeof ReportRequestError>[2], retry: number | null = null) => new ReportRequestError(0, "server text <b>", kind, retry);

  it("denied is calm and does not confirm the project exists", () => {
    const html = render(<ReportErrorNotice error={err("denied")} scope={PROJECT} />);
    expect(html).toContain("Reports for lookhere are for its members");
    expect(html).not.toMatch(/404|not found|exist|error/i);
    expect(html).not.toContain("server text");
  });

  it("needs billing offers your own time instead", () => {
    const html = render(<ReportErrorNotice error={err("needs_billing")} scope={PROJECT} onDropBillingOnly={() => {}} />);
    expect(html).toContain("need billing access");
    expect(html).toContain("Show my tracked time");
  });

  it("too large is never 'truncated' and says how to narrow", () => {
    const c = reportErrorCopy(err("too_large"), PROJECT);
    expect(c.title).toBe("This report is too large to build");
    expect(c.body).toContain("Nothing was cut off");
    expect(c.body).toContain("group by client, project or epic");
    expect(reportErrorCopy(err("too_many_projects"), { kind: "all" }).body).toContain("at most 20");
  });

  it("rate limited says how long to wait", () => {
    expect(reportErrorCopy(err("rate_limited", 17), PROJECT).body).toBe("Wait 17 seconds, then run it again.");
    expect(reportErrorCopy(err("rate_limited", 60), PROJECT).body).toBe("Wait about a minute, then run it again.");
    expect(reportErrorCopy(err("rate_limited", 300), PROJECT).body).toBe("Wait about 5 minutes, then run it again.");
  });

  it("never renders the server message", () => {
    for (const kind of ["denied", "needs_billing", "forbidden", "signed_out", "blocked", "too_large", "invalid", "rate_limited", "network", "server"] as const) {
      expect(render(<ReportErrorNotice error={err(kind)} scope={PROJECT} onRetry={() => {}} />)).not.toContain("server text");
    }
  });
});
