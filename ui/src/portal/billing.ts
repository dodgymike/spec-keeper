/**
 * PORTAL-5: the client's view of hours and money, and the ONE seam where it gets
 * its data.
 *
 * The server side (PORTAL-3, the portal billing summary) is not designed yet, so
 * nothing here calls the network. `BillingSource` is the interface the page reads
 * through; the default, `unboundBillingSource`, always answers "not shared", which
 * is also what a client sees by default (H3: hours and money are hidden unless a
 * manager opts the client in). Binding the real endpoint means writing one
 * `BillingSource` that GETs it and passes the body to `toBillingSummary`, then
 * providing it with `BillingSourceProvider` (see ui/README.md, "Client portal").
 *
 * ASSUMPTIONS about PORTAL-3 (to be checked when it is designed):
 * - Wire shape: `{ hours_enabled, amounts_enabled, currency, totals: {hours, amount},
 *   epics: [{epic_key, title, hours, amount}], tasks: [{public_id, title, hours, amount}] }`.
 *   `hours` is a decimal number of hours; `amount` is a decimal string (or number)
 *   in `currency` (ISO 4217).
 * - "Not shared" is either `hours_enabled: false` or a 404 from the endpoint after
 *   the project itself loaded (PORTAL-3 says the disabled response is oracle-safe).
 * - Totals are per task and per epic only (H3): never rates, never per person.
 *
 * `toBillingSummary` is an allow-list: rates, people, notes and anything else are
 * dropped, and amounts are dropped unless `amounts_enabled` is true AND the
 * currency is a valid code, so money can never render by accident.
 */
import { createContext, useContext } from "react";
import { isPublicId } from "./api";

export interface BillingTotals {
  /** Decimal hours, or null when not given. */
  hours: number | null;
  /** Decimal amount as a string, or null. Always null when amounts are not shared. */
  amount: string | null;
}

export interface BillingEpicLine extends BillingTotals {
  epic_key: string | null;
  title: string;
}

export interface BillingTaskLine extends BillingTotals {
  public_id: string;
  title: string;
}

export type BillingSummary =
  | { shared: false }
  | {
      shared: true;
      /** True only when the manager shared amounts too, and a valid currency came with them. */
      showAmounts: boolean;
      currency: string | null;
      totals: BillingTotals;
      epics: BillingEpicLine[];
      tasks: BillingTaskLine[];
    };

export interface BillingSource {
  /**
   * The summary for one project. Resolve `{ shared: false }` when the client is
   * not opted in (including the endpoint's 404). Reject only on a real failure.
   */
  summary(slug: string): Promise<BillingSummary>;
}

export const NOT_SHARED: BillingSummary = { shared: false };

/** The default until PORTAL-3 exists: nothing is shared, and nothing is fetched. */
export const unboundBillingSource: BillingSource = {
  summary: () => Promise.resolve(NOT_SHARED),
};

const BillingSourceContext = createContext<BillingSource>(unboundBillingSource);

export const BillingSourceProvider = BillingSourceContext.Provider;

export function useBillingSource(): BillingSource {
  return useContext(BillingSourceContext);
}

// ---- normaliser (allow-list) --------------------------------------------------

const CURRENCY_RE = /^[A-Z]{3}$/;
const AMOUNT_RE = /^-?\d{1,15}(\.\d{1,6})?$/;

function obj(v: unknown): Record<string, unknown> | null {
  return typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function hoursOf(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null;
}

function amountOf(v: unknown): string | null {
  const s = typeof v === "number" && Number.isFinite(v) ? String(v) : typeof v === "string" ? v.trim() : null;
  return s !== null && AMOUNT_RE.test(s) ? s : null;
}

function totalsOf(o: Record<string, unknown> | null, withAmounts: boolean): BillingTotals {
  return { hours: hoursOf(o?.hours), amount: withAmounts ? amountOf(o?.amount) : null };
}

export function toBillingSummary(raw: unknown): BillingSummary {
  const o = obj(raw);
  if (!o || o.hours_enabled !== true) return NOT_SHARED;
  const currency = typeof o.currency === "string" && CURRENCY_RE.test(o.currency) ? o.currency : null;
  const showAmounts = o.amounts_enabled === true && currency !== null;
  const list = (v: unknown) => (Array.isArray(v) ? v.map(obj).filter((x): x is Record<string, unknown> => x !== null) : []);
  return {
    shared: true,
    showAmounts,
    currency: showAmounts ? currency : null,
    totals: totalsOf(obj(o.totals), showAmounts),
    epics: list(o.epics).map((e) => ({
      epic_key: typeof e.epic_key === "string" ? e.epic_key : null,
      title: typeof e.title === "string" && e.title ? e.title : "Other work",
      ...totalsOf(e, showAmounts),
    })),
    tasks: list(o.tasks)
      .map((t) => {
        const id = typeof t.public_id === "string" ? t.public_id.toLowerCase() : "";
        if (!isPublicId(id)) return null;
        return { public_id: id, title: typeof t.title === "string" && t.title ? t.title : "Untitled", ...totalsOf(t, showAmounts) };
      })
      .filter((t): t is BillingTaskLine => t !== null),
  };
}

// ---- formatting -----------------------------------------------------------------

const HOURS_FMT = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });

/** "12.5 hours", "1 hour", or "Not recorded". */
export function formatHours(hours: number | null): string {
  if (hours === null) return "Not recorded";
  const text = HOURS_FMT.format(hours);
  return `${text} ${text === "1" ? "hour" : "hours"}`;
}

/** "£1,250.00", or "Not available" for a missing amount or currency. */
export function formatAmount(amount: string | null, currency: string | null): string {
  if (amount === null || currency === null) return "Not available";
  try {
    return new Intl.NumberFormat(undefined, { style: "currency", currency }).format(Number(amount));
  } catch {
    return "Not available";
  }
}
