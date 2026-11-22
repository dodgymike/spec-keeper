/**
 * PORTAL-5: the client's view of hours and money, and the ONE seam where it gets
 * its data: `GET /api/v1/portal/projects/{slug}/billing` (PORTAL-3).
 *
 * The wire shape (PORTAL-3, final):
 *   `{ hours_enabled, amounts_enabled, currency, currency_exponent, from, to,
 *      totals: null | {hours, amount_minor, fully_priced},
 *      epics: [{epic_key, title, hours, amount_minor, fully_priced}],
 *      tasks: [{public_id, title, epic_key, hours, amount_minor, fully_priced}] }`
 * - Not shared is `hours_enabled: false` with null currency/totals and empty
 *   lists: one fixed body whatever time exists (H3, oracle-safe).
 * - `hours` is a number with two decimals; the integer `hours_hundredths`
 *   (follow-up f85121a6) is read first when present.
 * - `amount_minor` is an integer in the currency's minor units; the amount is
 *   `amount_minor / 10**currency_exponent`. It is never turned into a float:
 *   `formatMoney` splits it with BigInt and lets `Intl` lay it out.
 * - `fully_priced: false` means some (possibly all) of the hours had no rate,
 *   so the amount covers only the rest. The page says so in plain words and
 *   marks such a cost "Excludes time with no rate" (not "partly priced": the
 *   wire cannot tell some from none).
 * - Task rows are rounded once on the server; epic rows and totals are sums of
 *   the rounded task rows, so the page adds up. Nothing is summed here.
 *
 * `toBillingSummary` is an allow-list: rates, people, notes and anything else
 * are dropped, hours are dropped unless `hours_enabled` is exactly true, and
 * amounts are dropped unless `amounts_enabled` is exactly true AND the currency
 * and exponent are valid, so money can never render by accident. Task ids are
 * normalised to lowercase and must then be a UUID; a repeated id keeps its first row.
 *
 * Nothing is cached: every summary is fetched with `cache: "no-store"` (the
 * server also sends `Cache-Control: private, no-store`) and lives only in the
 * state of the component that asked for it.
 */
import { createContext, useContext } from "react";
import { getPortalBilling, isPublicId } from "./api";

export interface BillingFigures {
  /** Hours in hundredths (an integer), or null when not given. */
  hundredths: number | null;
  /** Integer minor units of the currency, or null. Always null when amounts are not shared. */
  amountMinor: number | null;
  /** False when some of the hours have no rate (the amount covers only the rest); null when unknown or not shared. */
  fullyPriced: boolean | null;
}

export interface BillingEpicLine extends BillingFigures {
  title: string;
}

export interface BillingTaskLine extends BillingFigures {
  public_id: string;
  title: string;
}

export type SharedBillingSummary = {
  shared: true;
  /** True only when the manager shared amounts too, and a valid currency and exponent came with them. */
  showAmounts: boolean;
  currency: string | null;
  exponent: number | null;
  /** The range the server used (`YYYY-MM-DD`, `to` inclusive), or null if it sent none. */
  from: string | null;
  to: string | null;
  totals: BillingFigures;
  epics: BillingEpicLine[];
  tasks: BillingTaskLine[];
};

export type BillingSummary = { shared: false } | SharedBillingSummary;

/** A date range to ask for. Either end may be left to the server's default. */
export interface BillingRange {
  from?: string;
  to?: string;
}

export interface BillingSource {
  /**
   * The summary for one project and range. Resolves `{ shared: false }` when the
   * client is not opted in. Rejects with the `ApiError` on any failure (404, 422, 429, ...).
   */
  summary(slug: string, range?: BillingRange): Promise<BillingSummary>;
}

export const NOT_SHARED: BillingSummary = { shared: false };

/** The real source: the PORTAL-3 endpoint, through the allow-list. */
export const portalBillingSource: BillingSource = {
  summary: async (slug, range = {}) => toBillingSummary(await getPortalBilling(slug, range)),
};

const BillingSourceContext = createContext<BillingSource>(portalBillingSource);

/** Tests (and only tests) swap the source with this. */
export const BillingSourceProvider = BillingSourceContext.Provider;

export function useBillingSource(): BillingSource {
  return useContext(BillingSourceContext);
}

// ---- dates ------------------------------------------------------------------------

const DAY_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
/** The server's limits (PORTAL-3): years 2000-2999, at most 366 days, `to` inclusive. */
export const MIN_DAY = "2000-01-01";
export const MAX_DAY = "2999-12-31";
export const MAX_RANGE_DAYS = 366;

/** Milliseconds at UTC midnight of a real `YYYY-MM-DD` day in 2000-2999, else null. */
function dayMs(value: string | null | undefined): number | null {
  const m = value ? DAY_RE.exec(value) : null;
  if (!m) return null;
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  if (y < 2000 || y > 2999) return null;
  const ms = Date.UTC(y, mo - 1, d);
  const back = new Date(ms);
  return back.getUTCFullYear() === y && back.getUTCMonth() === mo - 1 && back.getUTCDate() === d ? ms : null;
}

export function isDay(value: string | null | undefined): value is string {
  return dayMs(value) !== null;
}

/** Today as a UTC `YYYY-MM-DD`. */
export function todayUtc(now: Date = new Date()): string {
  return now.toISOString().slice(0, 10);
}

/** Why a range cannot be asked for, in the client's words, or null when it can. */
export function rangeProblem(from: string, to: string): string | null {
  const a = dayMs(from);
  const b = dayMs(to);
  if (a === null || b === null) return "Enter a start date and an end date.";
  if (b < a) return "The end date must be on or after the start date.";
  if ((b - a) / 86_400_000 + 1 > MAX_RANGE_DAYS) return `Choose dates no more than ${MAX_RANGE_DAYS} days apart.`;
  return null;
}

const DAY_FMT = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });

/** A `YYYY-MM-DD` day in the reader's locale, read as a UTC day (never shifted by the local zone). */
export function formatDay(value: string | null | undefined): string | null {
  const ms = dayMs(value);
  return ms === null ? null : DAY_FMT.format(new Date(ms));
}

// ---- normaliser (allow-list) --------------------------------------------------

const CURRENCY_RE = /^[A-Z]{3}$/;
/** ISO 4217 minor-unit exponents run 0-4. */
const MAX_EXPONENT = 4;

function obj(v: unknown): Record<string, unknown> | null {
  return typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function hundredthsOf(o: Record<string, unknown> | null): number | null {
  const exact = o?.hours_hundredths;
  if (typeof exact === "number" && Number.isSafeInteger(exact) && exact >= 0) return exact;
  const hours = o?.hours;
  if (typeof hours !== "number" || !Number.isFinite(hours) || hours < 0) return null;
  const n = Math.round(hours * 100);
  return Number.isSafeInteger(n) ? n : null;
}

function minorOf(v: unknown): number | null {
  return typeof v === "number" && Number.isSafeInteger(v) ? v : null;
}

function figuresOf(o: Record<string, unknown> | null, withAmounts: boolean): BillingFigures {
  return {
    hundredths: hundredthsOf(o),
    amountMinor: withAmounts ? minorOf(o?.amount_minor) : null,
    fullyPriced: withAmounts && typeof o?.fully_priced === "boolean" ? o.fully_priced : null,
  };
}

function currencyOk(currency: string, exponent: number): boolean {
  try {
    new Intl.NumberFormat(undefined, { style: "currency", currency, minimumFractionDigits: exponent, maximumFractionDigits: exponent });
    return true;
  } catch {
    return false;
  }
}

export function toBillingSummary(raw: unknown): BillingSummary {
  const o = obj(raw);
  if (!o || o.hours_enabled !== true) return NOT_SHARED;
  const currency = typeof o.currency === "string" && CURRENCY_RE.test(o.currency) ? o.currency : null;
  const e = o.currency_exponent;
  const exponent = typeof e === "number" && Number.isInteger(e) && e >= 0 && e <= MAX_EXPONENT ? e : null;
  const showAmounts = o.amounts_enabled === true && currency !== null && exponent !== null && currencyOk(currency, exponent);
  const list = (v: unknown) => (Array.isArray(v) ? v.map(obj).filter((x): x is Record<string, unknown> => x !== null) : []);
  const text = (v: unknown) => (typeof v === "string" && v.trim() ? v : null);
  return {
    shared: true,
    showAmounts,
    currency: showAmounts ? currency : null,
    exponent: showAmounts ? exponent : null,
    from: isDay(o.from as string) ? (o.from as string) : null,
    to: isDay(o.to as string) ? (o.to as string) : null,
    totals: figuresOf(obj(o.totals), showAmounts),
    epics: list(o.epics).map((ep) => ({
      // A null epic_key groups the client's work in no epic it can see.
      title: text(ep.title) ?? (ep.epic_key == null ? "Other work" : "Untitled workstream"),
      ...figuresOf(ep, showAmounts),
    })),
    tasks: list(o.tasks)
      .map((t) => {
        const id = typeof t.public_id === "string" ? t.public_id.toLowerCase() : "";
        if (!isPublicId(id)) return null;
        return { public_id: id, title: text(t.title) ?? "Untitled", ...figuresOf(t, showAmounts) };
      })
      .filter((t): t is BillingTaskLine => t !== null)
      .filter((t, i, all) => all.findIndex((x) => x.public_id === t.public_id) === i),
  };
}

/** The project page's link text: null (no link) unless something is shared. */
export function billingLinkLabel(summary: BillingSummary): string | null {
  if (!summary.shared) return null;
  return summary.showAmounts ? "Hours and costs on this project" : "Hours on this project";
}

/** True when any figure on the page is partly priced (some hours had no rate). */
export function anyPartlyPriced(summary: SharedBillingSummary): boolean {
  return summary.showAmounts && [summary.totals, ...summary.epics, ...summary.tasks].some((f) => f.fullyPriced === false);
}

// ---- formatting -----------------------------------------------------------------

const HOURS_OPTS = { style: "unit", unit: "hour", unitDisplay: "long", maximumFractionDigits: 2 } as const;
const HOURS_FMT = new Intl.NumberFormat(undefined, HOURS_OPTS);
/** Two places always, so a table column's decimal points line up ("10.50 hours" over "2.25 hours"). */
const HOURS_FIXED_FMT = new Intl.NumberFormat(undefined, { ...HOURS_OPTS, minimumFractionDigits: 2 });

/**
 * "12.25 hours", "1 hour", "0 hours", or "Not available" (a missing figure is not
 * "no time"). `fixed` always shows two places, for table cells.
 */
export function formatHours(hundredths: number | null, fixed = false): string {
  // Hours are not money: hundredths / 100 is exact to the two places shown.
  if (hundredths === null) return "Not available";
  return (fixed ? HOURS_FIXED_FMT : HOURS_FMT).format(hundredths / 100);
}

const NUMERIC_PARTS = new Set(["integer", "group", "decimal", "fraction"]);

/**
 * "£1,250.00" from (125000, 2, "GBP"), integer-safe: the whole and fractional
 * parts are split with BigInt and never pass through a float. `Intl` lays out
 * the digits, grouping, separators, sign and symbol for the reader's locale,
 * and the fraction is written in the formatter's own numerals (so "١٬٢٥٠٫٠٠"
 * in ar-EG, never a mix of Arabic-Indic and Latin digits).
 * "Not available" for anything missing or malformed. `locale` is for tests.
 */
export function formatMoney(minor: number | null, exponent: number | null, currency: string | null, locale?: string): string {
  if (minor === null || exponent === null || currency === null || !Number.isSafeInteger(minor)) return "Not available";
  try {
    const nf = new Intl.NumberFormat(locale, {
      style: "currency",
      currency,
      minimumFractionDigits: exponent,
      maximumFractionDigits: exponent,
    });
    // The formatter's own glyph for each digit 0-9 (its numbering system, whatever the locale).
    const glyph = (d: number) => nf.formatToParts(BigInt(d)).find((p) => p.type === "integer")?.value ?? String(d);
    const glyphs = Array.from({ length: 10 }, (_, d) => glyph(d));
    const abs = BigInt(Math.abs(minor));
    const base = BigInt(10) ** BigInt(exponent);
    const fraction = (abs % base)
      .toString()
      .padStart(exponent, "0")
      .replace(/[0-9]/g, (c) => glyphs[Number(c)]);
    // The digits of |amount|: the whole part formatted by Intl, the fraction swapped in exactly.
    const digits = nf
      .formatToParts(abs / base)
      .filter((p) => NUMERIC_PARTS.has(p.type))
      .map((p) => (p.type === "fraction" ? fraction : p.value))
      .join("");
    // Sign, symbol and spacing from the same formatter, with the digits dropped into place.
    let out = "";
    let placed = false;
    for (const p of nf.formatToParts(minor < 0 ? -1 : 1)) {
      if (!NUMERIC_PARTS.has(p.type)) out += p.value;
      else if (!placed) {
        out += digits;
        placed = true;
      }
    }
    return out;
  } catch {
    return "Not available";
  }
}
