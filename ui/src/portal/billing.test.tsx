/**
 * PORTAL-5: the billing summary bound to PORTAL-3. Nothing shows unless the
 * server says hours are shared; amounts never render unless amounts are shared
 * with a valid currency and exponent; money is formatted from integer minor
 * units without floats; rates and people never survive the allow-list; the
 * request is path-locked to the portal and never cached.
 */
import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/AuthContext", () => ({
  useAuth: () => ({ status: "signed-in", user: { groups: ["spec-clients"] }, pendingPasskeyOffer: false, signOut: vi.fn() }),
}));

import {
  NOT_SHARED,
  anyPartlyPriced,
  billingLinkLabel,
  formatDay,
  formatHours,
  formatMoney,
  isDay,
  portalBillingSource,
  rangeProblem,
  toBillingSummary,
  todayUtc,
  type BillingSummary,
  type SharedBillingSummary,
} from "./billing";
import { BillingView, billingTitle, type SummaryState } from "./PortalBillingPage";

const ID = "5749115e-8de1-464e-8a3a-01a062d546cf";
const ID2 = "0b1c2d3e-0000-4000-8000-000000000002";
const project = { slug: "acme", name: "Acme site", description: null };
const r = (node: ReactNode) =>
  renderToStaticMarkup(
    <MemoryRouter initialEntries={["/portal/projects/acme/billing"]}>
      <Routes>
        <Route path="/portal/projects/:slug/billing" element={node} />
      </Routes>
    </MemoryRouter>,
  );
const ready = (summary: BillingSummary): SummaryState => ({ phase: "ready", summary });
const shared = (raw: unknown): SharedBillingSummary => {
  const s = toBillingSummary(raw);
  if (!s.shared) throw new Error("expected shared");
  return s;
};

/** The PORTAL-3 not-shared body, verbatim. */
const DISABLED = {
  hours_enabled: false,
  amounts_enabled: false,
  currency: null,
  currency_exponent: null,
  totals: null,
  epics: [],
  tasks: [],
  from: "2026-08-25",
  to: "2026-11-22",
};

const WIRE = {
  hours_enabled: true,
  amounts_enabled: true,
  currency: "GBP",
  currency_exponent: 2,
  from: "2026-08-25",
  to: "2026-11-22",
  totals: { hours: 12.5, amount_minor: 125000, fully_priced: true, rate: 10000 },
  epics: [{ epic_key: "WEB", title: "Website", hours: 12.5, amount_minor: 125000, fully_priced: true, people: [{ name: "Jane Staff" }] }],
  tasks: [
    { public_id: ID.toUpperCase(), title: "Hero <b>image</b>", epic_key: "WEB", hours: 1, amount_minor: 10000, fully_priced: true, rate_minor: 10000, principal_label: "Jane Staff" },
    { public_id: ID2, title: "Copy", epic_key: "WEB", hours: 11.5, amount_minor: 115000, fully_priced: true },
    { public_id: "LH-4", title: "No id", hours: 2, amount_minor: 20000 },
  ],
  rates: [{ name: "Jane Staff", rate: "100.00" }],
};

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

describe("portalBillingSource", () => {
  const ok = (body: unknown) =>
    vi.fn().mockImplementation(async () => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }));

  it("GETs the portal billing route with the range, never cached", async () => {
    const fetchMock = ok(WIRE);
    (globalThis as unknown as { fetch: typeof fetchMock }).fetch = fetchMock;
    const s = await portalBillingSource.summary("acme", { from: "2026-01-01", to: "2026-03-31" });
    expect(s.shared).toBe(true);
    const [url, init] = fetchMock.mock.calls[0];
    const u = new URL(String(url));
    expect(u.pathname).toBe("/api/v1/portal/projects/acme/billing");
    expect(Object.fromEntries(u.searchParams)).toEqual({ from: "2026-01-01", to: "2026-03-31" });
    expect(init.cache).toBe("no-store");
    expect(init.method).toBe("GET");
  });

  it("sends no range by default, and drops malformed dates", async () => {
    const fetchMock = ok(DISABLED);
    (globalThis as unknown as { fetch: typeof fetchMock }).fetch = fetchMock;
    await expect(portalBillingSource.summary("acme")).resolves.toEqual(NOT_SHARED);
    await portalBillingSource.summary("acme", { from: "2026-1-1&x=1", to: "../x" });
    for (const [url] of fetchMock.mock.calls) expect(new URL(String(url)).search).toBe("");
  });

  it("refuses a malformed slug before any request, as a 404", async () => {
    const fetchMock = vi.fn();
    (globalThis as unknown as { fetch: typeof fetchMock }).fetch = fetchMock;
    await expect(portalBillingSource.summary("../admin")).rejects.toMatchObject({ status: 404 });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects with the status on a refused range or a busy server", async () => {
    for (const status of [422, 429, 404]) {
      const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ message: "x" }), { status }));
      (globalThis as unknown as { fetch: typeof fetchMock }).fetch = fetchMock;
      await expect(portalBillingSource.summary("acme")).rejects.toMatchObject({ status });
    }
  });
});

describe("toBillingSummary", () => {
  it("is not shared unless hours_enabled is exactly true (the PORTAL-3 disabled body included)", () => {
    for (const raw of [null, [], {}, DISABLED, { hours_enabled: "true" }, { ...WIRE, hours_enabled: false }, { ...WIRE, hours_enabled: 1 }]) {
      expect(toBillingSummary(raw)).toEqual(NOT_SHARED);
    }
  });

  it("keeps totals per project, workstream and work only, dropping rates and people", () => {
    const s = toBillingSummary(WIRE);
    expect(s).toEqual({
      shared: true,
      showAmounts: true,
      currency: "GBP",
      exponent: 2,
      from: "2026-08-25",
      to: "2026-11-22",
      totals: { hundredths: 1250, amountMinor: 125000, fullyPriced: true },
      epics: [{ title: "Website", hundredths: 1250, amountMinor: 125000, fullyPriced: true }],
      tasks: [
        { public_id: ID, title: "Hero <b>image</b>", hundredths: 100, amountMinor: 10000, fullyPriced: true },
        { public_id: ID2, title: "Copy", hundredths: 1150, amountMinor: 115000, fullyPriced: true },
      ],
    });
    expect(JSON.stringify(s)).not.toMatch(/rate|Jane|people|principal|WEB/);
  });

  it("drops every amount unless amounts are shared with a valid currency AND exponent", () => {
    for (const raw of [
      { ...WIRE, amounts_enabled: false },
      { ...WIRE, amounts_enabled: "true" },
      { ...WIRE, currency: "pounds" },
      { ...WIRE, currency: null },
      { ...WIRE, currency_exponent: null },
      { ...WIRE, currency_exponent: 2.5 },
      { ...WIRE, currency_exponent: 9 },
      { ...WIRE, currency_exponent: -1 },
    ]) {
      const s = shared(raw);
      expect(s.showAmounts).toBe(false);
      expect(s.currency).toBeNull();
      expect(s.exponent).toBeNull();
      expect([s.totals, ...s.epics, ...s.tasks].every((x) => x.amountMinor === null && x.fullyPriced === null)).toBe(true);
    }
  });

  it("reads hours_hundredths first, and falls back to hours rounded to hundredths", () => {
    expect(shared({ hours_enabled: true, totals: { hours: 99, hours_hundredths: 1234 } }).totals.hundredths).toBe(1234);
    // 0.29 * 100 is 28.999999999999996 in floating point.
    expect(shared({ hours_enabled: true, totals: { hours: 0.29 } }).totals.hundredths).toBe(29);
    expect(shared({ hours_enabled: true, totals: { hours: 1.5, hours_hundredths: 1.5 } }).totals.hundredths).toBe(150);
    expect(shared({ hours_enabled: true, totals: { hours: -1 } }).totals.hundredths).toBeNull();
    expect(shared({ hours_enabled: true, totals: { hours: "3" } }).totals.hundredths).toBeNull();
  });

  it("refuses an amount that is not a safe integer (a float, a string, too big)", () => {
    for (const amount_minor of [1.5, "100", 2 ** 60, Number.NaN, null]) {
      expect(shared({ ...WIRE, totals: { hours: 1, amount_minor } }).totals.amountMinor).toBeNull();
    }
    expect(shared({ ...WIRE, totals: { hours: 1, amount_minor: -250 } }).totals.amountMinor).toBe(-250);
  });

  it("names epics with no visible epic, keeps the first of a repeated task id, and drops bad range dates", () => {
    const s = shared({
      ...WIRE,
      from: "2026-02-30",
      to: 5,
      epics: [{ epic_key: null, title: null, hours: 1 }, { epic_key: "X", title: "", hours: 1 }],
      tasks: [
        { public_id: ID, title: "First", hours: 1 },
        { public_id: ID, title: "Again", hours: 2 },
      ],
    });
    expect(s.epics.map((e) => e.title)).toEqual(["Other work", "Untitled workstream"]);
    expect(s.tasks.map((t) => t.title)).toEqual(["First"]);
    expect([s.from, s.to]).toEqual([null, null]);
  });
});

describe("formatMoney (integer-safe)", () => {
  it("lays out minor units in the currency's exponent", () => {
    expect(formatMoney(125000, 2, "GBP")).toBe("£1,250.00");
    expect(formatMoney(5, 2, "GBP")).toBe("£0.05");
    expect(formatMoney(0, 2, "EUR")).toMatch(/0\.00/);
    expect(formatMoney(1500, 0, "JPY")).toMatch(/^¥1,500$|^￥1,500$/);
    expect(formatMoney(1234, 3, "BHD")).toMatch(/1\.234/);
  });

  it("keeps the sign of a credit, including under one unit", () => {
    expect(formatMoney(-5, 2, "GBP")).toBe("-£0.05");
    expect(formatMoney(-125000, 2, "GBP")).toBe("-£1,250.00");
  });

  it("is exact where a float would not be", () => {
    expect(formatMoney(Number.MAX_SAFE_INTEGER, 2, "USD")).toBe("$90,071,992,547,409.91");
    // 0.1 + 0.2 style noise cannot happen: 30 minor units are exactly 0.30.
    expect(formatMoney(30, 2, "USD")).toBe("$0.30");
  });

  it("matches Intl's exact decimal formatting in every locale, non-Latin numerals included", () => {
    // Reference: Intl formats a decimal STRING exactly (Intl.NumberFormat v3), no float involved.
    const exact = (minor: number, exp: number, cur: string, loc: string) => {
      const abs = BigInt(Math.abs(minor));
      const base = BigInt(10) ** BigInt(exp);
      const frac = (abs % base).toString().padStart(exp, "0");
      const str = `${minor < 0 ? "-" : ""}${abs / base}${exp ? "." + frac : ""}`;
      const nf = new Intl.NumberFormat(loc, { style: "currency", currency: cur, minimumFractionDigits: exp, maximumFractionDigits: exp });
      return (nf.format as unknown as (v: string) => string)(str);
    };
    const locales = ["en-GB", "de-DE", "fr-FR", "ja-JP", "en-IN", "ar-EG", "ar-SA", "fa-IR", "bn-BD", "mr-IN", "my-MM", "hi-IN-u-nu-deva", "th-TH-u-nu-thai", "en-US-u-cf-account"];
    const cases: [number, number, string][] = [
      [125000, 2, "GBP"], [-5, 2, "GBP"], [-123456, 2, "EUR"], [1500, 0, "JPY"], [1234, 3, "BHD"], [98765, 4, "CLF"], [Number.MAX_SAFE_INTEGER, 2, "USD"], [-Number.MAX_SAFE_INTEGER, 2, "USD"],
    ];
    for (const loc of locales) for (const [m, e, c] of cases) expect([loc, formatMoney(m, e, c, loc)]).toEqual([loc, exact(m, e, c, loc)]);
    expect(formatMoney(125000, 2, "GBP", "ar-EG")).not.toMatch(/[0-9]/);
  });

  it("says Not available for anything missing or malformed", () => {
    expect(formatMoney(null, 2, "GBP")).toBe("Not available");
    expect(formatMoney(100, null, "GBP")).toBe("Not available");
    expect(formatMoney(100, 2, null)).toBe("Not available");
    expect(formatMoney(1.5, 2, "GBP")).toBe("Not available");
    expect(formatMoney(100, 2, "NOPE")).toBe("Not available");
  });
});

describe("hours and dates", () => {
  it("formats hundredths of an hour", () => {
    expect(formatHours(100)).toBe("1 hour");
    expect(formatHours(1225)).toBe("12.25 hours");
    expect(formatHours(1250)).toBe("12.5 hours");
    expect(formatHours(1)).toBe("0.01 hours");
    expect(formatHours(0)).toBe("0 hours");
    expect(formatHours(null)).toBe("Not available");
    expect(formatHours(1050, true)).toBe("10.50 hours");
    expect(formatHours(100, true)).toBe("1.00 hours");
  });

  it("checks days and ranges the way the server does", () => {
    expect(isDay("2028-02-29")).toBe(true);
    for (const d of ["2026-02-30", "1999-12-31", "3000-01-01", "2026-1-01", "", null]) expect(isDay(d)).toBe(false);
    expect(rangeProblem("2028-01-01", "2028-12-31")).toBeNull(); // 366 days, a leap year
    expect(rangeProblem("2026-01-01", "2027-01-02")).toBe("Choose dates no more than 366 days apart.");
    expect(rangeProblem("2026-02-02", "2026-02-01")).toBe("The end date must be on or after the start date.");
    expect(rangeProblem("", "2026-02-01")).toBe("Enter a start date and an end date.");
    expect(rangeProblem("2026-02-01", "2026-02-01")).toBeNull();
  });

  it("reads a day as a UTC day, and today in UTC", () => {
    expect(formatDay("2026-11-01")).toMatch(/1/);
    expect(formatDay("2026-11-01")).toMatch(/Nov/);
    expect(formatDay("nope")).toBeNull();
    expect(todayUtc(new Date("2026-11-22T23:30:00-05:00"))).toBe("2026-11-23");
  });
});

describe("billing page", () => {
  it("not shared: one friendly state, no figures, no date picker", () => {
    const html = r(<BillingView project={project} state={ready(toBillingSummary(DISABLED))} />);
    expect(html).toContain(">Hours and costs</h1>");
    expect(html).toContain("We haven&#x27;t shared hours or costs for this project.");
    expect(html).toContain("If you&#x27;d like to see them, ask your project contact.");
    expect(html).toContain('href="/portal/projects/acme"');
    expect(html).not.toMatch(/<table|<input|Total time|\d hours?\b|Period/);
  });

  it("loading on first visit shows no picker and no figures; an hours-only page never says costs", () => {
    const html = r(<BillingView project={project} state={{ phase: "loading" }} />);
    expect(html).toContain("Loading hours and costs…");
    expect(r(<BillingView project={project} state={{ phase: "loading" }} last={shared({ ...WIRE, amounts_enabled: false })} />)).toContain("Loading hours…");
    expect(html).not.toMatch(/<input|<table|Total time/);
  });

  it("hours only: time columns, never a cost column or a currency", () => {
    const html = r(<BillingView project={project} state={ready(toBillingSummary({ ...WIRE, amounts_enabled: false }))} />);
    expect(html).toContain(">Hours</h1>");
    expect(html).toContain("Total time");
    expect(html).toContain("12.5 hours");
    expect(html).not.toMatch(/Cost|Total cost|£|1,250|1250|Excludes time/);
  });

  it("hours and amounts: totals, by workstream, by work, linked by lowercase id, as text", () => {
    const s = toBillingSummary(WIRE);
    const html = r(<BillingView project={project} state={ready(s)} />);
    expect(billingTitle(s)).toBe("Hours and costs");
    expect(html).toContain("Total cost");
    expect(html).toContain("£1,250.00");
    expect(html).toContain("£1,150.00");
    expect(html).toContain('<th scope="col" class="portal__num">Cost</th>');
    expect(html).toContain(`href="/portal/projects/acme/tasks/${ID}"`);
    expect(html).toContain("Hero &lt;b&gt;image&lt;/b&gt;");
    expect(html).not.toMatch(/Jane|rate|LH-4|No id|£200/i);
    // Table cells always show two places, so the decimal points line up; totals do not.
    expect(html).toContain(">1.00 hours</td>");
    expect(html).toContain(">11.50 hours</td>");
    expect(html).toContain("<dd>12.5 hours</dd>");
    // The totals have their own (visually hidden) heading, not "Period".
    expect(html).toContain('<h2 id="portal-billing-totals" class="sr-only">Totals</h2>');
    expect(html).toContain('<div class="portal__table-wrap" role="region" aria-labelledby="portal-billing-tasks" tabindex="0">');
  });

  it("the date picker: labelled UTC dates within the server's limits, showing the range used", () => {
    const html = r(<BillingView project={project} state={ready(toBillingSummary(WIRE))} />);
    expect(html).toContain('<label for="portal-billing-from">From</label>');
    expect(html).toContain('<label for="portal-billing-to">To</label>');
    expect(html).toMatch(/id="portal-billing-from"[^>]*type="date"[^>]*min="2000-01-01"[^>]*max="2999-12-31"[^>]*value="2026-08-25"/);
    expect(html).toMatch(/id="portal-billing-to"[^>]*value="2026-11-22"/);
    expect(html).toContain("Each day runs midnight to midnight UTC (Greenwich Mean Time).");
    expect(html).toContain(">Show</button>");
    expect(html).not.toContain("Last 90 days"); // only offered once a custom range is chosen
    expect(r(<BillingView project={project} state={ready(toBillingSummary(WIRE))} range={{ from: "2026-01-01", to: "2026-01-31" }} />)).toContain(
      "Last 90 days",
    );
  });

  it("partial pricing: says in plain words that the cost covers only the priced time", () => {
    const raw = {
      ...WIRE,
      totals: { hours: 12.5, amount_minor: 10000, fully_priced: false },
      tasks: [WIRE.tasks[0], { ...WIRE.tasks[1], amount_minor: 0, fully_priced: false }],
    };
    const s = shared(raw);
    expect(anyPartlyPriced(s)).toBe(true);
    const html = r(<BillingView project={project} state={ready(s)} />);
    expect(html).toContain("Some of this time has no rate, so it isn&#x27;t counted in the costs. It is still counted in the hours.");
    expect(html).toContain("cover only the time that has a rate. If you have questions, ask your project contact.");
    expect(html).not.toMatch(/yet|Partly priced/);
    // The marker is spaced from the amount, so assistive tech reads them as two words.
    expect(html.match(/ <span class="portal__partial">Excludes time with no rate<\/span>/g)).toHaveLength(2);
    expect(anyPartlyPriced(shared({ ...raw, amounts_enabled: false }))).toBe(false);
  });

  it("opted in with no time: zero totals and a plain empty message", () => {
    const s = toBillingSummary({ ...WIRE, totals: { hours: 0, amount_minor: 0, fully_priced: true }, epics: [], tasks: [] });
    const html = r(<BillingView project={project} state={ready(s)} />);
    expect(html).toContain("0 hours");
    expect(html).toContain("£0.00");
    expect(html).toContain("No time recorded in this period.");
    // Said once, not three times: no empty tables under it.
    expect(html).not.toMatch(/No time recorded against|By workstream|<table/);
  });

  it("a refused range keeps the picker; a busy server offers a retry; neither shows the server's text", () => {
    const last = shared(WIRE);
    const bad = r(<BillingView project={project} state={{ phase: "range" }} range={{ from: "2020-01-01", to: "2026-01-01" }} />);
    expect(bad).toContain("We can&#x27;t show those dates.");
    expect(bad).toContain("Choose an end date on or after the start date, no more than 366 days later.");
    expect(bad).toContain("<input");
    expect(bad).toContain('role="alert"');
    const busy = r(<BillingView project={project} state={{ phase: "busy" }} last={last} />);
    expect(busy).toContain("This page has been refreshed a lot in a short time.");
    expect(busy).toContain("Wait a minute, then try again.");
    expect(busy).toContain(">Try again</button>");
    const err = r(<BillingView project={project} state={{ phase: "error" }} last={last} />);
    expect(err).toContain("We couldn&#x27;t load hours and costs.");
    for (const html of [bad, busy, err]) expect(html).not.toMatch(/<table|INTERNAL|message/);
  });

  it("while the default range loads after a custom one, the picker does not announce the old range", () => {
    const html = r(<BillingView project={project} state={{ phase: "loading" }} last={shared(WIRE)} range={{}} />);
    expect(html).toMatch(/id="portal-billing-from"[^>]*value=""/);
    expect(html).not.toContain("Showing");
  });

  it("while a new range loads, the previous figures are not shown under it", () => {
    const html = r(<BillingView project={project} state={{ phase: "loading" }} last={shared(WIRE)} range={{ from: "2026-01-01", to: "2026-01-31" }} />);
    expect(html).toContain("Loading hours and costs…");
    expect(html).toMatch(/id="portal-billing-from"[^>]*value="2026-01-01"/);
    expect(html).not.toMatch(/<table|£1,250/);
  });
});

describe("billingLinkLabel", () => {
  it("is null unless shared, and names what is shared", () => {
    expect(billingLinkLabel(toBillingSummary(DISABLED))).toBeNull();
    expect(billingLinkLabel(toBillingSummary(WIRE))).toBe("Hours and costs on this project");
    expect(billingLinkLabel(toBillingSummary({ ...WIRE, amounts_enabled: false }))).toBe("Hours on this project");
  });
});
