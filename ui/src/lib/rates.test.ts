/** BILLING-7 money and effective-date helpers: integer minor units both ways with no float, and the in-force rule. */
import { describe, expect, it } from "vitest";

import {
  MAX_AMOUNT_MINOR,
  formatMinor,
  isBackdated,
  localInputToIso,
  minorDigits,
  minorToDecimalString,
  parseAmountToMinor,
  rateStandings,
} from "./rates";

describe("minor units", () => {
  it("knows each currency's minor digits", () => {
    expect(minorDigits("GBP")).toBe(2);
    expect(minorDigits("JPY")).toBe(0);
    expect(minorDigits("BHD")).toBe(3);
  });

  it("builds the decimal from digits, never by dividing", () => {
    expect(minorToDecimalString(9550, 2)).toBe("95.50");
    expect(minorToDecimalString(5, 2)).toBe("0.05");
    expect(minorToDecimalString(0, 2)).toBe("0.00");
    expect(minorToDecimalString(500, 0)).toBe("500");
    expect(minorToDecimalString(1234, 3)).toBe("1.234");
    expect(minorToDecimalString(MAX_AMOUNT_MINOR, 2)).toBe("10000000000.00");
  });

  it("formats in the rate's own currency, exactly", () => {
    expect(formatMinor(9550, "GBP", "en-GB")).toBe("£95.50");
    expect(formatMinor(1, "GBP", "en-GB")).toBe("£0.01");
    expect(formatMinor(9500, "JPY", "en-GB")).toBe("JP¥9,500");
    expect(formatMinor(12345, "EUR", "de-DE")).toBe("123,45 €");
    // The largest amount the server accepts, to the last minor unit.
    expect(formatMinor(1_000_000_000_001, "GBP", "en-GB")).toBe("£10,000,000,000.01");
  });

  it("shows a dash for a value the server should never send", () => {
    expect(formatMinor(95.5, "GBP")).toBe("—");
    expect(formatMinor("9550", "GBP")).toBe("—");
    expect(formatMinor(undefined, undefined)).toBe("—");
    expect(formatMinor(9550, "gbp")).toBe("—");
  });

  it("parses typed amounts into integer minor units", () => {
    expect(parseAmountToMinor("95", "GBP")).toEqual({ ok: true, minor: 9500 });
    expect(parseAmountToMinor("95.5", "GBP")).toEqual({ ok: true, minor: 9550 });
    expect(parseAmountToMinor(" 1 250.05 ", "GBP")).toEqual({ ok: true, minor: 125005 });
    expect(parseAmountToMinor("0.29", "GBP")).toEqual({ ok: true, minor: 29 }); // 0.29 * 100 = 28.999... as a float
    expect(parseAmountToMinor("0", "GBP")).toEqual({ ok: true, minor: 0 });
    expect(parseAmountToMinor("9500", "JPY")).toEqual({ ok: true, minor: 9500 });
    expect(parseAmountToMinor("1.234", "BHD")).toEqual({ ok: true, minor: 1234 });
  });

  it("refuses what it would have to guess", () => {
    expect(parseAmountToMinor("", "GBP")).toEqual({ ok: false, reason: "empty" });
    expect(parseAmountToMinor("95,50", "GBP")).toEqual({ ok: false, reason: "format" });
    expect(parseAmountToMinor("-5", "GBP")).toEqual({ ok: false, reason: "format" });
    expect(parseAmountToMinor("1e3", "GBP")).toEqual({ ok: false, reason: "format" });
    expect(parseAmountToMinor("£95", "GBP")).toEqual({ ok: false, reason: "format" });
    expect(parseAmountToMinor("95.505", "GBP")).toEqual({ ok: false, reason: "too_many_decimals" });
    expect(parseAmountToMinor("95.5", "JPY")).toEqual({ ok: false, reason: "too_many_decimals" });
    expect(parseAmountToMinor("10000000000.01", "GBP")).toEqual({ ok: false, reason: "too_large" });
    expect(parseAmountToMinor("99999999999999999999", "GBP")).toEqual({ ok: false, reason: "too_large" });
    expect(parseAmountToMinor("10000000000", "GBP")).toEqual({ ok: true, minor: MAX_AMOUNT_MINOR });
  });
});

describe("rateStandings", () => {
  const NOW = Date.parse("2026-11-21T12:00:00Z");
  const r = (id: string, from: string, created = from, kind = "tracked", scope = "p") => ({
    public_id: id, scope_type: "project", scope_id: scope, rate_kind: kind, effective_from: from, created_at: created,
  });

  it("the newest started rate is in force; later ones are scheduled; earlier ones replaced", () => {
    const s = rateStandings([r("a", "2026-01-01T00:00:00Z"), r("b", "2026-06-01T00:00:00Z"), r("c", "2026-12-01T00:00:00Z")], NOW);
    expect(Object.fromEntries(s)).toEqual({
      a: { standing: "replaced", endedAt: "2026-06-01T00:00:00Z" },
      b: { standing: "in_force" },
      c: { standing: "scheduled" },
    });
  });

  it("ties on effective_from go to the newest created_at, then public_id", () => {
    const s = rateStandings([r("a", "2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z"), r("b", "2026-06-01T00:00:00Z", "2026-06-01T00:00:00Z")], NOW);
    expect(s.get("a")?.standing).toBe("in_force");
    const t = rateStandings([r("x", "2026-06-01T00:00:00Z"), r("y", "2026-06-01T00:00:00Z")], NOW);
    expect(t.get("y")?.standing).toBe("in_force");
  });

  it("each kind and scope has its own rate in force", () => {
    const s = rateStandings([r("a", "2026-01-01T00:00:00Z"), r("b", "2026-01-01T00:00:00Z", undefined, "agent"), r("c", "2026-01-01T00:00:00Z", undefined, "tracked", "q")], NOW);
    expect([...s.values()].map((v) => v.standing)).toEqual(["in_force", "in_force", "in_force"]);
  });

  it("a rate starting exactly now is in force", () => {
    expect(rateStandings([r("a", "2026-11-21T12:00:00Z")], NOW).get("a")?.standing).toBe("in_force");
  });

  it("a back-dated rate added before a later one ends when the later one starts", () => {
    const s = rateStandings([r("jun", "2026-06-01T00:00:00Z"), r("feb", "2026-02-01T00:00:00Z", "2026-11-20T00:00:00Z")], NOW);
    expect(s.get("feb")).toEqual({ standing: "replaced", endedAt: "2026-06-01T00:00:00Z" });
    expect(s.get("jun")?.standing).toBe("in_force");
  });

  it("flags a back-dated correction", () => {
    expect(isBackdated({ effective_from: "2026-01-01T00:00:00Z", created_at: "2026-02-01T00:00:00Z" })).toBe(true);
    expect(isBackdated({ effective_from: "2026-01-01T00:00:00Z", created_at: "2026-01-01T00:00:01Z" })).toBe(false);
    expect(isBackdated({ effective_from: "2026-03-01T00:00:00Z", created_at: "2026-02-01T00:00:00Z" })).toBe(false);
  });
});

describe("localInputToIso", () => {
  it("reads a datetime-local value as the browser's wall clock and sends UTC", () => {
    const iso = localInputToIso("2026-12-01T09:00");
    expect(iso).toBe(new Date(2026, 11, 1, 9, 0).toISOString());
    expect(iso).toMatch(/Z$/);
  });

  it("refuses empty, malformed and out-of-range values", () => {
    expect(localInputToIso("")).toBeNull();
    expect(localInputToIso("2026-12-01")).toBeNull();
    expect(localInputToIso("1999-12-01T09:00")).toBeNull();
    expect(localInputToIso("3000-01-02T09:00")).toBeNull();
    expect(localInputToIso("2026-13-01T09:00")).toBeNull();
  });
});
