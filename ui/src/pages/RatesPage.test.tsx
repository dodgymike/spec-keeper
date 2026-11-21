/** BILLING-7 rates page render tests (SSR): the calm denied notice, the history table, the add form, and failure copy. */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { RateRequestError, type Rate } from "../api/rates";
import { AddRateForm, ClientDeniedNotice, rateKeyFor, settleRateKeys, type PendingRateKey, RateHistoryTable, RatesDenied, rateKindLabel, saveFailureMessage, type ResolvedScope } from "./RatesPage";

const NOW = Date.parse("2026-11-21T12:00:00Z");
const rate = (over: Partial<Rate> = {}): Rate => ({
  public_id: "r1", scope_type: "project", scope_id: "p1", rate_kind: "tracked", amount_minor_per_hour: 9500,
  currency: "GBP", effective_from: "2026-06-01T00:00:00Z", created_by_sub: "me", created_at: "2026-06-01T00:00:00Z", ...over,
});

describe("RatesDenied", () => {
  it("says who can see rates, calmly, without confirming the project exists", () => {
    const html = renderToStaticMarkup(<RatesDenied slug="lookhere" />);
    expect(html).toContain("Rates for lookhere are visible to billing holders only");
    expect(html).toContain("its managers, and members given billing access");
    expect(html).toContain("Administrators and agents are not included.");
    expect(html).toContain("ask a manager of this project");
    // Nothing that turns false once billing is granted on the server.
    expect(html).not.toMatch(/nobody|being set up|expected/i);
    expect(html).not.toMatch(/error|denied|forbidden|404|403|not found|spec-humans|exist/i);
    expect(html).not.toContain('role="alert"');
    expect(html).not.toMatch(/£|\d{2,}/);
  });

  it("the client notice explains the cross-project rule", () => {
    expect(renderToStaticMarkup(<ClientDeniedNotice />)).toContain("applies on every project the client is on");
  });
});

describe("RateHistoryTable", () => {
  it("is newest first, with money in the rate's currency and its standing", () => {
    const html = renderToStaticMarkup(
      <RateHistoryTable
        rates={[
          rate({ public_id: "a", amount_minor_per_hour: 9000, effective_from: "2026-01-01T00:00:00Z", created_at: "2026-01-01T00:00:00Z" }),
          rate({ public_id: "b", amount_minor_per_hour: 9550, created_by_sub: "someone" }),
          rate({ public_id: "c", amount_minor_per_hour: 12000, effective_from: "2026-12-01T00:00:00Z", created_at: "2026-11-01T00:00:00Z" }),
          rate({ public_id: "d", rate_kind: "status:blocked", amount_minor_per_hour: 0, effective_from: "2026-03-01T00:00:00Z", created_at: "2026-04-01T00:00:00Z" }),
        ]}
        truncated={false}
        now={NOW}
        me="me"
      />,
    );
    const order = ["Time in Blocked", "120.00", "95.50", "90.00"].map((s) => html.indexOf(s));
    expect(order.every((i, n) => i >= 0 && (n === 0 || i > order[n - 1]))).toBe(true);
    expect(html).toContain("£95.50");
    expect(html).toContain("> GBP<");
    expect(html).toMatch(/rates__standing--in_force">In force</);
    expect(html).toMatch(/rates__standing--scheduled">Scheduled</);
    expect(html).toMatch(/rates__standing--replaced">Ended<\/span> <time dateTime="2026-06-01T00:00:00Z">/);
    expect(html).toContain("Back-dated");
    expect(html).toContain(" (you)");
    expect(html).not.toContain("someone");
    expect(html).toContain('role="columnheader">Time type<');
    expect(html).toContain('role="cell" data-label="Per hour"');
    expect(html).toContain('<time dateTime="2026-06-01T00:00:00Z">');
    expect(html).toContain('data-label="Per hour"');
    expect(html).toContain("<caption");
    expect(html).not.toContain("style=");
  });

  it("an empty history invites the first rate", () => {
    expect(renderToStaticMarkup(<RateHistoryTable rates={[]} truncated={false} now={NOW} me={null} />)).toContain("No rates yet");
  });

  it("says when the history was cut short", () => {
    const html = renderToStaticMarkup(<RateHistoryTable rates={[rate()]} truncated now={NOW} me={null} />);
    // The server lists oldest first: a cut-short history is missing the NEWEST rates, so no standing is claimed.
    expect(html).toContain("Showing the oldest 1 rates. Newer rates aren’t listed, so standings can’t be shown.");
    expect(html).not.toContain("rates__standing");
    expect(html).not.toContain("In force");
  });

  it("names kinds plainly", () => {
    expect(rateKindLabel("tracked")).toBe("Tracked time");
    expect(rateKindLabel("agent")).toBe("Agent time");
    expect(rateKindLabel("status:in_progress")).toBe("Time in In progress");
  });
});

describe("AddRateForm", () => {
  const scope: ResolvedScope = { scope: { type: "project", id: "p1" }, label: "the lookhere project", currency: "GBP", clientId: "c1" };

  it("labels every control and fixes the currency to the scope's client", () => {
    const html = renderToStaticMarkup(<AddRateForm slug="lookhere" resolved={scope} keys={new Map()} onSaved={() => {}} />);
    for (const label of ["Time type", "Amount per hour, in GBP", "Starts"]) expect(html).toContain(label);
    expect(html).toContain('inputMode="decimal"');
    expect(html).toContain("Up to 2 decimal places.");
    expect(html).toContain('role="status"');
    expect(html).not.toContain("style=");
  });

  it("a currency without decimals asks for whole units", () => {
    const html = renderToStaticMarkup(<AddRateForm slug="lookhere" resolved={{ ...scope, currency: "JPY" }} keys={new Map()} onSaved={() => {}} />);
    expect(html).toContain("JPY has no decimal places.");
    expect(html).toContain('inputMode="numeric"');
  });

  it("a scope with no client explains instead of offering a form", () => {
    const html = renderToStaticMarkup(<AddRateForm slug="lookhere" resolved={{ ...scope, currency: null, clientId: null }} keys={new Map()} onSaved={() => {}} />);
    expect(html).toContain("The lookhere project has no client, so it has no currency.");
    expect(html).not.toContain("<form");
    const gone = renderToStaticMarkup(<AddRateForm slug="lookhere" resolved={{ ...scope, currency: null }} keys={new Map()} onSaved={() => {}} />);
    expect(gone).toContain("bills to a client no longer on this project");
    expect(gone).not.toContain("<form");
  });
});

describe("saveFailureMessage", () => {
  const err = (kind: ConstructorParameters<typeof RateRequestError>[3], code: ConstructorParameters<typeof RateRequestError>[4] = null) =>
    new RateRequestError(0, "diagnostic only", undefined, kind, code);

  it("an unknown outcome says retrying is safe", () => {
    expect(saveFailureMessage(err("network"))).toContain("won’t add it twice");
    expect(saveFailureMessage(err("server"))).toContain("The history above has been reloaded");
  });

  it("never renders the server message", () => {
    for (const kind of ["denied", "client_denied", "scope_missing", "forbidden", "signed_out", "blocked", "invalid"] as const) {
      expect(saveFailureMessage(err(kind))).not.toContain("diagnostic");
    }
    expect(saveFailureMessage(err("invalid", "currency_mismatch"))).toContain("currency changed");
    expect(saveFailureMessage(new Error("x"))).toBe("The rate wasn’t saved. Try again.");
  });
});

describe("rateKeyFor", () => {
  const fresh = () => {
    let n = 0;
    return { keys: new Map<string, PendingRateKey>(), make: () => `k${++n}` };
  };
  const P = (scope: string, kind: string, amount: number) => JSON.stringify([scope, { rate_kind: kind, amount_minor_per_hour: amount }]);
  const G = (scope: string, kind: string) => JSON.stringify([scope, kind]);

  it("one key per rate until it is saved, across other scopes", () => {
    const { keys, make } = fresh();
    const a = P("project", "tracked", 9500);
    const b = P("epic", "tracked", 9500);
    expect(rateKeyFor(keys, a, G("project", "tracked"), make)).toBe("k1"); // A's answer is lost
    expect(rateKeyFor(keys, b, G("epic", "tracked"), make)).toBe("k2"); // B is a different rate: a different key
    settleRateKeys(keys, G("epic", "tracked")); // B saved: A's pending key survives
    expect(rateKeyFor(keys, a, G("project", "tracked"), make)).toBe("k1"); // retrying A replays it
    settleRateKeys(keys, G("project", "tracked")); // A saved
    expect(rateKeyFor(keys, a, G("project", "tracked"), make)).toBe("k3"); // the same details again are a NEW rate
  });

  it("a save in the same scope and time type retires an older unconfirmed key", () => {
    const { keys, make } = fresh();
    const g = G("project", "tracked");
    const p95 = P("project", "tracked", 9500);
    const p100 = P("project", "tracked", 10000);
    expect(rateKeyFor(keys, p95, g, make)).toBe("k1"); // £95: network failure, but it landed
    expect(rateKeyFor(keys, p100, g, make)).toBe("k2"); // £100 saved, now in force
    settleRateKeys(keys, g);
    // Switching back to £95 must be a NEW rate, not a replay of the old one that saves nothing.
    expect(rateKeyFor(keys, p95, g, make)).toBe("k3");
  });

  it("a newer attempt in the same scope and time type retires the older key, even unconfirmed", () => {
    const { keys, make } = fresh();
    const g = G("project", "tracked");
    expect(rateKeyFor(keys, P("project", "tracked", 9500), g, make)).toBe("k1"); // £95 lost, but landed
    expect(rateKeyFor(keys, P("project", "tracked", 10000), g, make)).toBe("k2"); // £100 lost, but landed (in force)
    // Back to £95: replaying k1 would save nothing and claim success. It must be a new rate.
    expect(rateKeyFor(keys, P("project", "tracked", 9500), g, make)).toBe("k3");
    // ...and retrying that latest attempt replays it.
    expect(rateKeyFor(keys, P("project", "tracked", 9500), g, make)).toBe("k3");
  });

  it("another time type in the same scope keeps its pending key", () => {
    const { keys, make } = fresh();
    const agent = P("project", "agent", 2500);
    expect(rateKeyFor(keys, agent, G("project", "agent"), make)).toBe("k1");
    rateKeyFor(keys, P("project", "tracked", 9500), G("project", "tracked"), make);
    settleRateKeys(keys, G("project", "tracked"));
    expect(rateKeyFor(keys, agent, G("project", "agent"), make)).toBe("k1");
  });
});
