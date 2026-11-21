/**
 * BILLING-6 report client: no-store, the right route and query, money dropped
 * from any non-billing body, and every failure mapped to a kind. Fake fetch.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => true),
  getAccessToken: vi.fn(() => Promise.resolve("tok-1")),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { DEFAULT_RETRY_AFTER_S, ReportRequestError, csvFilename, fetchReport, fetchReportCsv, parseReport, reportUrl } from "./reports";
import type { ReportParams } from "../lib/reports";

type Resp = [number, string, Record<string, string>?];

function stubFetch(...responses: Resp[]) {
  const fn = vi.fn();
  for (const [status, body, headers = {}] of responses) {
    fn.mockResolvedValueOnce({
      status,
      ok: status >= 200 && status < 300,
      text: () => Promise.resolve(body),
      arrayBuffer: () => Promise.resolve(new TextEncoder().encode(body).buffer),
      headers: new Headers(headers),
    } as unknown as Response);
  }
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

const NEEDS = "Time-in-status and per-person reports need billing on the project; without it a report shows only your own tracked time.";
const P: ReportParams = { from: "2026-11-01", to: "2026-11-30", groupBy: "client", status: false };
const RANGE = { from: "2026-11-01", to: "2026-11-30", start: "2026-11-01T00:00:00+00:00", end: "2026-11-21T12:00:00+00:00" };
const BILLING = {
  range: RANGE, generated_at: "2026-11-21T12:00:00+00:00", view: "billing", group_by: "client", include: ["tracked"],
  projects: ["lookhere"], rounding: "half_even_per_row", truncated: false,
  rows: [{ client_id: "c1", label: "Acme", tracked_seconds: 7200, flags: [], status_seconds: {}, amounts: [{ currency: "GBP", amount_minor: 19000, seconds: 7200, no_rate_seconds: 0 }], price_flags: [] }],
  totals: { tracked_seconds: 7200, status_seconds: {} },
  currency_totals: [{ currency: "GBP", amount_minor: 19000, seconds: 7200, no_rate_seconds: 0 }],
};

afterEach(() => vi.restoreAllMocks());

describe("fetchReport", () => {
  it("calls the project route with the query, a bearer token and no-store", async () => {
    const f = stubFetch([200, JSON.stringify(BILLING)]);
    const r = await fetchReport({ kind: "project", slug: "lookhere" }, P);
    expect(r.view).toBe("billing");
    expect(r.currency_totals).toEqual([{ currency: "GBP", amount_minor: 19000, seconds: 7200, no_rate_seconds: 0 }]);
    const [url, init] = f.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/projects\/lookhere\/reports\?from=2026-11-01&to=2026-11-30&group_by=client&include=tracked$/);
    expect(init.cache).toBe("no-store");
    expect(init.headers.Authorization).toBe("Bearer tok-1");
  });

  it("calls /reports for the cross-project scope", async () => {
    const f = stubFetch([200, JSON.stringify({ ...BILLING, view: "own" })]);
    await fetchReport({ kind: "all" }, P);
    expect(f.mock.calls[0][0]).toMatch(/\/api\/v1\/reports\?from=/);
  });

  it("refuses a slug that would change the path", () => {
    expect(() => reportUrl({ kind: "project", slug: "../admin" }, P, "json")).toThrow(ReportRequestError);
    expect(() => reportUrl({ kind: "project", slug: ".." }, P, "json")).toThrow(ReportRequestError);
    expect(reportUrl({ kind: "project", slug: "a b" }, P, "json")).toContain("/projects/a%20b/reports");
  });

  const cases: [string, Resp, ReportParams, string][] = [
    ["404 is denied", [404, JSON.stringify({ message: "Project 'x' not found." })], P, "denied"],
    ["JSON 403 with the server's billing message is needs_billing", [403, JSON.stringify({ message: NEEDS })], P, "needs_billing"],
    ["JSON 403 for status is needs_billing", [403, JSON.stringify({ message: "x" })], { ...P, status: true }, "needs_billing"],
    ["JSON 403 for principal is needs_billing", [403, JSON.stringify({ message: "x" })], { ...P, groupBy: "principal" }, "needs_billing"],
    ["JSON 403 otherwise is forbidden", [403, JSON.stringify({ message: "x" })], P, "forbidden"],
    ["HTML 403 is the WAF", [403, "<html>blocked</html>"], P, "blocked"],
    ["401 is signed out", [401, JSON.stringify({ message: "x" })], P, "signed_out"],
    ["422 report_too_large", [422, JSON.stringify({ code: "report_too_large", message: "This report would have more than 10000 rows." })], P, "too_large"],
    ["422 too many projects", [422, JSON.stringify({ code: "report_too_large", message: "This report would cover more than 20 projects. Report on one project at a time." })], P, "too_many_projects"],
    ["other 422 is invalid", [422, JSON.stringify({ code: 422, errors: { query: { to: ["x"] } } })], P, "invalid"],
    ["503 is server", [503, JSON.stringify({ message: "x" })], P, "server"],
  ];
  for (const [name, resp, params, kind] of cases) {
    it(name, async () => {
      stubFetch(resp);
      await expect(fetchReport({ kind: "project", slug: "lookhere" }, params)).rejects.toMatchObject({ kind });
    });
  }

  it("a non-billing JSON 403 on /reports means not a person, even for a status link", async () => {
    stubFetch([403, JSON.stringify({ message: "Only a person tracks time; agents never do." })]);
    await expect(fetchReport({ kind: "all" }, P)).rejects.toMatchObject({ kind: "not_person" });
    stubFetch([403, JSON.stringify({ message: "Only a person tracks time; agents never do." })]);
    await expect(fetchReport({ kind: "all" }, { ...P, status: true })).rejects.toMatchObject({ kind: "not_person" });
    stubFetch([403, JSON.stringify({ message: NEEDS })]);
    await expect(fetchReport({ kind: "all" }, { ...P, status: true })).rejects.toMatchObject({ kind: "needs_billing" });
  });

  it("401 with sign-in off is no_person", async () => {
    const session = await import("../auth/session");
    vi.mocked(session.isCognitoConfigured).mockReturnValue(false);
    try {
      stubFetch([401, JSON.stringify({ message: "x" })]);
      await expect(fetchReport({ kind: "all" }, P)).rejects.toMatchObject({ kind: "no_person" });
    } finally {
      vi.mocked(session.isCognitoConfigured).mockReturnValue(true);
    }
  });

  it("429 reads Retry-After when the browser can, else waits the default", async () => {
    stubFetch([429, JSON.stringify({ message: "slow" }), { "Retry-After": "17" }]);
    await expect(fetchReport({ kind: "all" }, P)).rejects.toMatchObject({ kind: "rate_limited", retryAfter: 17 });
    stubFetch([429, JSON.stringify({ message: "slow" })]);
    await expect(fetchReport({ kind: "all" }, P)).rejects.toMatchObject({ kind: "rate_limited", retryAfter: DEFAULT_RETRY_AFTER_S });
  });

  it("a network failure is network; a non-report body is server", async () => {
    (globalThis as unknown as { fetch: unknown }).fetch = vi.fn().mockRejectedValue(new TypeError("down"));
    await expect(fetchReport({ kind: "all" }, P)).rejects.toMatchObject({ kind: "network" });
    stubFetch([200, "[]"]);
    await expect(fetchReport({ kind: "all" }, P)).rejects.toMatchObject({ kind: "server" });
  });

  it("an error never carries the response body", async () => {
    stubFetch([403, JSON.stringify({ message: "x", amounts: [1] })]);
    const err = await fetchReport({ kind: "all" }, P).catch((e) => e);
    expect(err.body).toBeUndefined();
  });
});

describe("parseReport", () => {
  it("drops every money and status field unless the view is billing", () => {
    const leaky = { ...BILLING, view: "own" };
    const r = parseReport(leaky)!;
    expect(r.view).toBe("own");
    expect(JSON.stringify(r)).not.toMatch(/amount|currency|status_seconds|price_flags|19000/);
    expect(r.rows[0].tracked_seconds).toBe(7200);
  });

  it("refuses an unknown view or a body that is not a report", () => {
    expect(parseReport({ ...BILLING, view: "admin" })).toBeNull();
    expect(parseReport({ rows: [] })).toBeNull();
    expect(parseReport(null)).toBeNull();
  });

  it("keeps only well-formed integer amounts", () => {
    const r = parseReport({ ...BILLING, currency_totals: [{ currency: "GBP", amount_minor: 1.5 }, { currency: "gbp", amount_minor: 1 }, { currency: "EUR", amount_minor: 5 }] })!;
    expect(r.currency_totals).toEqual([{ currency: "EUR", amount_minor: 5, seconds: 0, no_rate_seconds: 0 }]);
  });
});

describe("fetchReportCsv", () => {
  it("asks for format=csv and returns a blob named like the server's file", async () => {
    const f = stubFetch([200, "client_id,label,tracked_seconds\r\n", { "Content-Type": "text/csv; charset=utf-8" }]);
    const { blob, filename } = await fetchReportCsv({ kind: "project", slug: "lookhere" }, P);
    expect(f.mock.calls[0][0]).toMatch(/format=csv$/);
    expect(f.mock.calls[0][1].cache).toBe("no-store");
    expect(filename).toBe("report-lookhere-2026-11-01-2026-11-30.csv");
    expect(await blob.text()).toBe("client_id,label,tracked_seconds\r\n");
  });

  it("refuses a response that is not CSV", async () => {
    stubFetch([200, "<html>", { "Content-Type": "text/html" }]);
    await expect(fetchReportCsv({ kind: "all" }, P)).rejects.toMatchObject({ kind: "server" });
  });

  it("names the cross-project file report-all, and sanitises a slug", () => {
    expect(csvFilename({ kind: "all" }, P)).toBe("report-all-2026-11-01-2026-11-30.csv");
    expect(csvFilename({ kind: "project", slug: 'a"b' }, P)).toBe("report-a_b-2026-11-01-2026-11-30.csv");
  });
});
