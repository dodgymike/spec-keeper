/**
 * Pure helpers for the rates page (BILLING-7): money in integer minor units,
 * and which rate of a history is in force at a moment.
 *
 * Money never goes through a float. The server stores `amount_minor_per_hour`
 * as an integer (pence for GBP). Display builds the decimal STRING from the
 * integer's digits, and input parses the typed decimal string into an integer
 * with string arithmetic. The number of minor digits per currency comes from
 * `Intl` (GBP 2, JPY 0, BHD 3), so a currency is shown as it is invoiced.
 */

/** The server's maximum `amount_minor_per_hour` (`app/schemas.py` `MAX_AMOUNT_MINOR_PER_HOUR`). */
export const MAX_AMOUNT_MINOR = 1_000_000_000_000;

/** Minor-unit digits of an ISO 4217 currency (2 when `Intl` does not know it). */
export function minorDigits(currency: string): number {
  try {
    const digits = new Intl.NumberFormat("en", { style: "currency", currency }).resolvedOptions()
      .maximumFractionDigits;
    return typeof digits === "number" && digits >= 0 && digits <= 4 ? digits : 2;
  } catch {
    return 2;
  }
}

/** `9550, 2` -> `"95.50"`; `500, 0` -> `"500"`. Exact: digit manipulation only. */
export function minorToDecimalString(minor: number, digits: number): string {
  const negative = minor < 0;
  const raw = String(Math.abs(Math.trunc(minor)));
  if (digits === 0) return `${negative ? "-" : ""}${raw}`;
  const padded = raw.padStart(digits + 1, "0");
  return `${negative ? "-" : ""}${padded.slice(0, -digits)}.${padded.slice(-digits)}`;
}

/**
 * An amount in minor units as display money in its own currency, e.g. `£95.50`.
 * `locale` defaults to the browser's. A value the server should never send (not
 * a safe integer, or no currency) is shown as `"—"` rather than guessed at.
 */
export function formatMinor(minor: unknown, currency: unknown, locale?: string): string {
  if (typeof minor !== "number" || !Number.isSafeInteger(minor) || typeof currency !== "string" || !/^[A-Z]{3}$/.test(currency)) {
    return "—";
  }
  const digits = minorDigits(currency);
  const decimal = minorToDecimalString(minor, digits);
  try {
    // A numeric STRING is formatted exactly (Intl.NumberFormat v3); an older
    // engine converts it to a Number, which is still exact below 2^53 for the
    // server's range (at most 13 digits).
    return new Intl.NumberFormat(locale, {
      style: "currency",
      currency,
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    }).format(decimal as unknown as number);
  } catch {
    return `${decimal} ${currency}`;
  }
}

export type ParsedAmount =
  | { ok: true; minor: number }
  | { ok: false; reason: "empty" | "format" | "too_many_decimals" | "too_large" };

/**
 * Typed major units (`"95"`, `"95.5"`, `"1 250.00"`) to integer minor units.
 * Spaces are ignored. Commas are refused rather than guessed (in `95,50` the
 * comma could be a decimal comma or a thousands separator).
 */
export function parseAmountToMinor(text: string, currency: string): ParsedAmount {
  const cleaned = text.replace(/[\s  ]/g, "");
  if (cleaned === "") return { ok: false, reason: "empty" };
  const match = cleaned.match(/^(\d+)(?:\.(\d*))?$/);
  if (!match) return { ok: false, reason: "format" };
  const digits = minorDigits(currency);
  const whole = match[1];
  const fraction = match[2] ?? "";
  if (fraction.length > digits) return { ok: false, reason: "too_many_decimals" };
  const minorText = `${whole}${fraction.padEnd(digits, "0")}`.replace(/^0+(?=\d)/, "");
  if (minorText.length > String(MAX_AMOUNT_MINOR).length) return { ok: false, reason: "too_large" };
  const minor = Number(minorText);
  if (!Number.isSafeInteger(minor) || minor > MAX_AMOUNT_MINOR) return { ok: false, reason: "too_large" };
  return { ok: true, minor };
}

/** The fields of a rate the in-force calculation reads. */
export interface RateHistoryRow {
  public_id: string;
  scope_type: string;
  scope_id: string;
  rate_kind?: string;
  effective_from: string;
  created_at: string;
}

export type RateStanding = "in_force" | "scheduled" | "replaced";

export interface RateStandingInfo {
  standing: RateStanding;
  /** For `replaced`: when the next rate of the same scope and kind took over. */
  endedAt?: string;
}

function ms(iso: string): number {
  const t = Date.parse(iso);
  return Number.isNaN(t) ? Number.NEGATIVE_INFINITY : t;
}

/** Server history order within one scope and kind: `effective_from`, `created_at`, `public_id`. */
function compareHistory(a: RateHistoryRow, b: RateHistoryRow): number {
  return ms(a.effective_from) - ms(b.effective_from) || ms(a.created_at) - ms(b.created_at) ||
    (a.public_id < b.public_id ? -1 : a.public_id > b.public_id ? 1 : 0);
}

/**
 * For each rate: `in_force` (the newest rate of its scope and kind that has
 * started by `now`), `scheduled` (starts after `now`) or `replaced` (an older
 * one, with `endedAt`: the start of the rate that took over from it). The same
 * rule as the server: the newest `effective_from <= now`, ties broken by the
 * newest `created_at`, then `public_id`. A back-dated rate inserted before a
 * later one therefore applies only until that later one starts.
 */
export function rateStandings(rows: RateHistoryRow[], now: number): Map<string, RateStandingInfo> {
  const groups = new Map<string, RateHistoryRow[]>();
  for (const row of rows) {
    const key = `${row.scope_type}\u0000${row.scope_id}\u0000${row.rate_kind ?? ""}`;
    const list = groups.get(key);
    if (list) list.push(row);
    else groups.set(key, [row]);
  }
  const out = new Map<string, RateStandingInfo>();
  for (const list of groups.values()) {
    const started = list.filter((r) => ms(r.effective_from) <= now).sort(compareHistory);
    started.forEach((row, i) => {
      const next = started[i + 1];
      out.set(row.public_id, next ? { standing: "replaced", endedAt: next.effective_from } : { standing: "in_force" });
    });
    for (const row of list) if (ms(row.effective_from) > now) out.set(row.public_id, { standing: "scheduled" });
  }
  return out;
}

/** True when a rate was set more than a minute after it took effect: a back-dated correction. */
export function isBackdated(row: Pick<RateHistoryRow, "effective_from" | "created_at">): boolean {
  return ms(row.created_at) - ms(row.effective_from) > 60_000;
}

/**
 * A `<input type="datetime-local">` value (wall-clock time in the browser's
 * time zone, no offset) as a UTC ISO instant the server accepts, or null when
 * it is empty, unparseable or outside the server's years 2000-2999.
 */
export function localInputToIso(value: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(value)) return null;
  const date = new Date(value); // no offset: parsed as local wall-clock time
  if (Number.isNaN(date.getTime())) return null;
  const year = date.getUTCFullYear();
  if (year < 2000 || year > 2999) return null;
  return date.toISOString();
}

/** The browser's IANA time zone name (e.g. `Europe/London`), or `"your local time"`. */
export function localTimeZoneName(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "your local time";
  } catch {
    return "your local time";
  }
}

/** An instant in the browser's time zone with the zone abbreviation, e.g. `1 Dec 2026, 09:00 GMT`. */
export function formatInstant(iso: string, locale?: string): string {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "—";
  return new Intl.DateTimeFormat(locale, {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    timeZoneName: "short",
  }).format(t);
}
