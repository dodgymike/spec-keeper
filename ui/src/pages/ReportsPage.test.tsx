/** BILLING-6 reports page render tests (SSR): the own view, the billing view, money, flags, empty and error copy. */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AgentRunRequestError, parseSummary } from "../api/agentRuns";
import { ReportRequestError, fetchReportCsv, parseReport, type Report } from "../api/reports";
import { AgentTimeSection, AgentTimeTable, ReportErrorNotice, ReportResult, ReportTable, agentTimeAnnouncement, agentTimeErrorCopy, agentTimeRequest, reportErrorCopy } from "./ReportsPage";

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
    expect(html).toContain("Money and other people’s time need billing access on the project.");
    expect(html).toContain("Running timer");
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
    expect(html).not.toContain("across the 0 projects");
  });
});

describe("billing view", () => {
  it("shows money per currency with Intl, exact from minor units, and totals", () => {
    const html = render(<ReportResult report={billing()} scope={PROJECT} />);
    expect(html).toContain("Everyone’s time and money");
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
    expect(html).toContain(">Not billed<"); // the row already says "No client"
    expect(html).toContain("No rate set: priced at 0");
    expect(html).toContain("Running timer: not priced yet");
    // An empty amount is a dash to the eye and "none" to a screen reader.
    expect(html).toContain('<span aria-hidden="true">—</span><span class="reports__sr-only">none</span>');
    expect(html).toContain("reports__cell--none");
    expect(html).toContain('href="/projects/lookhere/rates"');
  });

  it("adds a column per status when asked", () => {
    const r = billing({
      include: ["status", "tracked"],
      rows: [{ client_id: "c1", label: "Acme", tracked_seconds: 0, flags: [], status_seconds: { blocked: 7200, todo: 60, in_progress: 120 }, amounts: [], price_flags: [] }],
      totals: { tracked_seconds: 0, status_seconds: { blocked: 7200, todo: 60, in_progress: 120 } },
      currency_totals: [],
    });
    const html = render(<ReportResult report={r} scope={PROJECT} />);
    const order = [">Time: To do<", ">Time: In progress<", ">Time: Blocked<"].map((h) => html.indexOf(h));

    expect(order.every((i, n) => i > 0 && (n === 0 || i > order[n - 1]))).toBe(true);
    expect(html).not.toContain("In In progress");
  });

  it("puts money before time in each status, so a wide table scrolls time out of view, not money", () => {
    const r = billing({
      include: ["status", "tracked"],
      rows: [{ client_id: "c1", label: "Acme", tracked_seconds: 60, flags: [], status_seconds: { todo: 60 }, amounts: [{ currency: "GBP", amount_minor: 100, seconds: 60, no_rate_seconds: 0 }], price_flags: [] }],
      totals: { tracked_seconds: 60, status_seconds: { todo: 60 } },
    });
    const html = render(<ReportResult report={r} scope={PROJECT} />);
    expect(html.indexOf(">Amount (GBP)<")).toBeGreaterThan(0);
    expect(html.indexOf(">Amount (GBP)<")).toBeLessThan(html.indexOf(">Time: To do<"));
  });

  it("on UTC, the summary does not repeat the range in 'your time zone'", () => {
    const html = render(<ReportResult report={billing()} scope={PROJECT} />);
    // The test runs on UTC: one short "Ends ... (now)" instead of the local-time sentence.
    expect(html).not.toContain("In your time zone");
    expect(html).toMatch(/Ends <time dateTime="2026-11-21T12:00:00\+00:00">/);
  });

  it("is a table with headers, row headers and labels for the mobile cards", () => {
    const html = render(<ReportResult report={billing()} scope={PROJECT} />);
    expect(html).toMatch(/<div class="reports__table-wrap" role="region" aria-labelledby="([^"]+)" tabindex="0"><table[^>]*><caption class="reports__sr-only" id="\1">/);
    expect(html).toContain('scope="row"');
    expect(html).toContain('data-label="Amount (GBP)"');
    expect(html).not.toContain("style=");
  });

  it("across projects says what is left out", () => {
    const html = render(<ReportResult report={billing({ projects: ["a", "b"] })} scope={{ kind: "all" }} />);
    expect(html).toContain("Covers only projects where you have billing.");
    expect(html).toContain('href="/projects/a/reports"');
  });
});

describe("error copy", () => {
  const err = (kind: ConstructorParameters<typeof ReportRequestError>[2], retry: number | null = null) => new ReportRequestError(0, "server text <b>", kind, retry);

  it("denied is calm and does not confirm the project exists", () => {
    const html = render(<ReportErrorNotice error={err("denied")} scope={PROJECT} />);
    expect(html).toContain("No report for lookhere");
    expect(html).toContain("The project doesn’t exist, or you’re not a member.");
    expect(html).not.toMatch(/404|not found|error/i);
    expect(html).not.toContain("server text");
  });

  it("a person not yet switched on is told so, never 'not a member' (reviewer P1)", () => {
    const own = reportErrorCopy(err("not_person"), { kind: "all" });
    expect(own.title).toBe("Reports aren’t on for your account yet");
    expect(own.body).toContain("sign out and sign back in");
    expect(own.body).not.toMatch(/agent|member/i);
    // The project route's 404 is the same for a non-person: the timer state decides.
    expect(reportErrorCopy(err("denied"), PROJECT, "client", true).title).toBe("Reports aren’t on for your account yet");
    expect(reportErrorCopy(err("denied"), PROJECT, "client", false).title).toBe("No report for lookhere");
  });

  it("signed out offers Sign in; sign-in turned off says so", () => {
    expect(render(<ReportErrorNotice error={err("signed_out")} scope={PROJECT} onSignIn={() => {}} />)).toContain(">Sign in<");
    expect(reportErrorCopy(err("no_person"), PROJECT).title).toBe("Sign in to see reports");
  });

  it("needs billing offers your own time instead", () => {
    const html = render(<ReportErrorNotice error={err("needs_billing")} scope={PROJECT} onDropBillingOnly={() => {}} />);
    expect(html).toContain("need billing access");
    expect(html).toContain("Show my tracked time");
  });

  it("too large is never 'truncated' and says how to narrow", () => {
    const c = reportErrorCopy(err("too_large"), PROJECT, "task");
    expect(c.title).toBe("Report too large");
    expect(c.body).toBe("The server returns a whole report or none. Shorten the range, or group by client, project or epic.");
    expect(reportErrorCopy(err("too_large"), PROJECT, "epic").body).toContain("group by client or project.");
    expect(reportErrorCopy(err("too_large"), PROJECT, "client").body).toBe("The server returns a whole report or none. Shorten the range.");
    expect(reportErrorCopy(err("too_many_projects"), { kind: "all" }).body).toContain("at most 20");
  });

  it("rate limited says how long to wait", () => {
    expect(reportErrorCopy(err("rate_limited", 17), PROJECT).body).toBe("Wait 17 seconds, then run it again.");
    expect(reportErrorCopy(err("rate_limited", 1), PROJECT).body).toBe("Wait 1 second, then run it again.");
    expect(reportErrorCopy(err("rate_limited", 60), PROJECT).body).toBe("Wait about a minute, then run it again.");
    expect(reportErrorCopy(err("rate_limited", 300), PROJECT).body).toBe("Wait about 5 minutes, then run it again.");
  });

  it("never renders the server message", () => {
    for (const kind of ["denied", "needs_billing", "not_person", "forbidden", "signed_out", "no_person", "blocked", "too_large", "too_many_projects", "invalid", "rate_limited", "network", "server"] as const) {
      expect(render(<ReportErrorNotice error={err(kind)} scope={PROJECT} onRetry={() => {}} />)).not.toContain("server text");
    }
  });
});

// --- agent time ----------------------------------------------------------------------

const AGENT_ROW = { runs: 2, wall_seconds: 3600, active_seconds: 2400, human_prompts: 0, marked_corrections: 0, interrupts: 0, tool_denials: 0, errors: {}, models: ["m"] };
const TASK_A = "0b1c2d3e-0000-4000-8000-0000000000aa";
const agentSummary = (extra: Record<string, unknown> = {}, rows?: unknown[]) =>
  parseSummary({
    group_by: "task",
    runs_read: 3,
    rows: rows ?? [
      { key: TASK_A, ...AGENT_ROW, ...extra },
      { key: null, ...AGENT_ROW, runs: 1, wall_seconds: 60, active_seconds: 30, ...extra },
    ],
    totals: { ...AGENT_ROW, runs: 3, wall_seconds: 3660, active_seconds: 2430, ...extra },
  })!;

describe("agent time", () => {
  it("rows per task with runs, wall and active time; the null key is No task; totals are labelled agent totals", () => {
    const html = render(<AgentTimeTable summary={agentSummary()} slug="lookhere" />);
    expect(html).toContain(`href="/projects/lookhere?task=${TASK_A}"`);
    expect(html).toContain("Task 0b1c2d3e");
    expect(html).toContain("No task");
    expect(html).toContain("1 h 00 min");
    expect(html).toContain("Agent totals");
    expect(html).toContain("<tfoot");
  });

  it("without billing there is no cost column, no money, no dash column", () => {
    const html = render(<AgentTimeTable summary={agentSummary()} slug="lookhere" />);
    expect(html).not.toMatch(/Cost|£|\$|priced/);
    expect(html.match(/<th /g)).toHaveLength(7); // 4 column headers + 2 rows + the totals row
  });

  it("with billing it shows cost per currency, and unpriced is not 0", () => {
    const html = render(
      <AgentTimeTable
        slug="lookhere"
        summary={agentSummary({}, [
          { key: TASK_A, ...AGENT_ROW, cost: { costs: { USD: 1234 }, unpriced: [] } },
          { key: null, ...AGENT_ROW, cost: { costs: {}, unpriced: ["m|a|b|c"] } },
        ])}
      />,
    );
    expect(html).toContain(">Cost<");
    expect(html).toContain("$12.34");
    expect(html).toContain("Not priced");
    expect(html).not.toContain("$0.00");
  });

  it("empty: says so, and renders no table", () => {
    const html = render(<AgentTimeTable summary={agentSummary({}, [])} slug="lookhere" />);
    expect(html).toContain("No agent runs in this range.");
    expect(html).not.toContain("<table");
  });

  it("is a card of its own after the staff table; the staff table and totals are byte-identical with it present", () => {
    const report = billing();
    const staffOnly = render(<ReportTable report={report} scope={PROJECT} />);
    const result = render(<ReportResult report={report} scope={PROJECT} />);
    const section = render(<AgentTimeSection report={report} scope={PROJECT} />);
    const noIds = (h: string) => h.replace(/:R[0-9a-z]+:/g, ":id:");
    expect(noIds(result)).toContain(noIds(staffOnly));
    expect(result).not.toContain("Agent time");
    expect(section).toContain("Agent time");
    expect(section).toContain("Not part of staff hours, totals, invoices or the CSV");
    expect(section).toContain("Agent board moves never start a timer");
    expect(section).not.toContain("H10");
    expect(section).toContain('<p class="reports__sr-only" role="status" aria-live="polite">Loading agent time.</p>');
    // The live region holds a short string only, never the table or the retry button.
    expect(section).not.toMatch(/role="status"[^>]*>[^<]*<(?!\/p>)/);
    const table = render(<AgentTimeTable summary={agentSummary()} slug="lookhere" />);
    expect(table).toMatch(/aria-labelledby="([^"]+)"/);
    const id = /aria-labelledby="([^"]+)"/.exec(table)![1];
    expect(table).toContain(`<caption class="reports__sr-only" id="${id}">Agent time by task</caption>`);
    expect(table).not.toContain("role=\"status\"");
    expect(section).toContain('href="/projects/lookhere/agent-runs"');
    // The staff totals row (11400 s = 3 h 10 min) is the report's own, not summed with agent time.
    expect(staffOnly).toContain("3 h 10 min");
    expect(staffOnly).not.toMatch(/Agent|agent/);
  });

  it("across projects it points at each project", () => {
    const html = render(<AgentTimeSection report={billing()} scope={{ kind: "all" }} />);
    expect(html).toContain("Agent time is per project. Open a project\u2019s report from the list above.");
    expect(render(<ReportResult report={billing()} scope={{ kind: "all" }} />)).toContain('href="/projects/lookhere/reports"');
  });

  it("agentTimeRequest: project scope gives the instants and task, never the date-only range", () => {
    expect(agentTimeRequest(billing(), PROJECT)).toEqual({
      slug: "lookhere",
      from: RANGE.start,
      to: RANGE.end,
      groupBy: "task",
    });
  });

  it("agentTimeRequest: null for all scope, empty start/end, and start == end", () => {
    const withRange = (r: Record<string, string>) => billing({ range: { ...RANGE, ...r } });
    expect(agentTimeRequest(billing(), { kind: "all" })).toBeNull();
    expect(agentTimeRequest(withRange({ start: "" }), PROJECT)).toBeNull();
    expect(agentTimeRequest(withRange({ end: "" }), PROJECT)).toBeNull();
    expect(agentTimeRequest(withRange({ end: RANGE.start }), PROJECT)).toBeNull();
    expect(agentTimeRequest(withRange({ start: RANGE.end, end: RANGE.start }), PROJECT)).toBeNull();
  });

  it("announces a short status, never the table", () => {
    const summary = agentSummary();
    expect(agentTimeAnnouncement(false, { status: "loading" })).toBe("No agent runs in this range.");
    expect(agentTimeAnnouncement(true, { status: "loading" })).toBe("Loading agent time.");
    expect(agentTimeAnnouncement(true, { status: "ready", summary })).toBe(
      `Agent time loaded: ${summary.rows.length} ${summary.rows.length === 1 ? "row" : "rows"}.`,
    );
    const err = new AgentRunRequestError(500, "server text", "server");
    expect(agentTimeAnnouncement(true, { status: "error", error: err })).toBe("Agent time couldn\u2019t be loaded. Try again.");
  });

  it("a future range (start == end) says there are no runs and offers no retry", () => {
    const r = billing({ range: { ...RANGE, end: RANGE.start } });
    const html = render(<AgentTimeSection report={r} scope={PROJECT} />);
    expect(html).toContain("No agent runs in this range.");
    expect(html).not.toContain("Try again");
  });

  it("maps each failure to fixed copy, never the server message", () => {
    const e = (kind: ConstructorParameters<typeof AgentRunRequestError>[2]) => new AgentRunRequestError(500, "server text", kind);
    expect(agentTimeErrorCopy(e("forbidden")).text).toBe("Agent runs are readable by people only, not agent accounts or API-key mode.");
    const inv = agentTimeErrorCopy(e("invalid"));
    expect(inv.text).toBe("Agent time can\u2019t be shown for this range.");
    expect(inv.retry).toBe(false);
    expect(agentTimeErrorCopy(e("denied")).text).toContain("not a member");
    expect(agentTimeErrorCopy(e("too_many_runs")).text).toContain("shorter date range");
    for (const k of ["signed_out", "blocked"] as const) {
      expect(agentTimeErrorCopy(e(k)).retry).toBe(false);
      expect(agentTimeErrorCopy(e(k)).text).not.toContain("server text");
    }
    for (const k of ["unavailable", "network", "server"] as const) {
      const c = agentTimeErrorCopy(e(k));
      expect(c.retry).toBe(true);
      expect(c.text).not.toContain("server text");
    }
  });

  it("the CSV request is the report's own: one call, to the report route, nothing from agent runs", async () => {
    const f = vi.fn(async () => new Response("a,b\r\n", { status: 200, headers: { "Content-Type": "text/csv" } }));
    vi.stubGlobal("fetch", f);
    await fetchReportCsv(PROJECT, { from: "2026-11-01", to: "2026-11-30", groupBy: "client", status: false });
    expect(f).toHaveBeenCalledTimes(1);
    const url = String((f.mock.calls[0] as unknown[])[0]);
    expect(url).toMatch(/format=csv$/);
    expect(url).not.toContain("agent-runs");
  });
});

afterEach(() => vi.unstubAllGlobals());
