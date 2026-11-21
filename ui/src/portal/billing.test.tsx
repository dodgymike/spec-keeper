/**
 * PORTAL-5: the billing seam. Nothing is fetched or shown until a source says it
 * is shared; amounts never render unless amounts are shared with a valid
 * currency; rates and people never survive the allow-list.
 */
import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/AuthContext", () => ({
  useAuth: () => ({ status: "signed-in", user: { groups: ["spec-clients"] }, pendingPasskeyOffer: false, signOut: vi.fn() }),
}));

import { NOT_SHARED, billingLinkLabel, formatAmount, formatHours, toBillingSummary, unboundBillingSource } from "./billing";
import { BillingView, billingTitle } from "./PortalBillingPage";

const ID = "5749115e-8de1-464e-8a3a-01a062d546cf";
const project = { slug: "acme", name: "Acme site", description: null };
const r = (node: ReactNode) =>
  renderToStaticMarkup(
    <MemoryRouter initialEntries={["/portal/projects/acme/billing"]}>
      <Routes>
        <Route path="/portal/projects/:slug/billing" element={node} />
      </Routes>
    </MemoryRouter>,
  );

const WIRE = {
  hours_enabled: true,
  amounts_enabled: true,
  currency: "GBP",
  totals: { hours: 12.5, amount: "1250.00", rate: "100.00" },
  epics: [{ epic_key: "WEB", title: "Website", hours: 10, amount: "1000.00", people: [{ name: "Jane Staff", hours: 10 }] }],
  tasks: [
    { public_id: ID.toUpperCase(), title: "Hero <b>image</b>", hours: 1, amount: "100.00", rate: "100.00", principal_label: "Jane Staff" },
    { public_id: "LH-4", title: "No id", hours: 2, amount: "200.00" },
  ],
  rates: [{ name: "Jane Staff", rate: "100.00" }],
};

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

describe("unboundBillingSource", () => {
  it("answers not shared, and fetches nothing", async () => {
    const fetchMock = vi.fn();
    (globalThis as unknown as { fetch: typeof fetchMock }).fetch = fetchMock;
    await expect(unboundBillingSource.summary("acme")).resolves.toEqual(NOT_SHARED);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("toBillingSummary", () => {
  it("is not shared unless hours_enabled is exactly true", () => {
    for (const raw of [null, [], {}, { hours_enabled: "true" }, { hours_enabled: false, amounts_enabled: true, totals: { hours: 1 } }]) {
      expect(toBillingSummary(raw)).toEqual(NOT_SHARED);
    }
  });

  it("keeps totals per project, workstream and work only, dropping rates and people", () => {
    const s = toBillingSummary(WIRE);
    expect(s).toEqual({
      shared: true,
      showAmounts: true,
      currency: "GBP",
      totals: { hours: 12.5, amount: "1250.00" },
      epics: [{ title: "Website", hours: 10, amount: "1000.00" }],
      tasks: [{ public_id: ID, title: "Hero <b>image</b>", hours: 1, amount: "100.00" }],
    });
    expect(JSON.stringify(s)).not.toMatch(/rate|Jane|people|principal|WEB/);
  });

  it("drops every amount when amounts are not shared, or the currency is not a valid code", () => {
    for (const raw of [{ ...WIRE, amounts_enabled: false }, { ...WIRE, currency: "pounds" }, { ...WIRE, currency: undefined }]) {
      const s = toBillingSummary(raw);
      if (!s.shared) throw new Error("expected shared");
      expect(s.showAmounts).toBe(false);
      expect(s.currency).toBeNull();
      expect([s.totals, ...s.epics, ...s.tasks].every((x) => x.amount === null)).toBe(true);
    }
  });

  it("rejects malformed numbers", () => {
    const s = toBillingSummary({ hours_enabled: true, amounts_enabled: true, currency: "EUR", totals: { hours: -1, amount: "1e9" } });
    expect(s.shared && s.totals).toEqual({ hours: null, amount: null });
  });
});

describe("formatting", () => {
  it("hours and money", () => {
    expect(formatHours(1)).toBe("1 hour");
    expect(formatHours(12.46)).toMatch(/^12[.,]5 hours$/);
    expect(formatHours(null)).toBe("Not available");
    expect(formatHours(0.04)).toBe("Under 0.1 hours");
    expect(formatHours(0)).toBe("0 hours");
    expect(formatAmount("1250.00", "GBP")).toMatch(/1,?250/);
    expect(formatAmount(null, "GBP")).toBe("Not available");
    expect(formatAmount("1", null)).toBe("Not available");
  });
});

describe("billing page", () => {
  it("not shared: one friendly state, no figures", () => {
    const html = r(<BillingView project={project} summary={NOT_SHARED} />);
    expect(html).toContain(">Hours and costs</h1>");
    expect(html).toContain("We haven&#x27;t shared hours or costs for this project.");
    expect(html).toContain("If you&#x27;d like to see them, ask your project contact.");
    expect(html).not.toMatch(/turn them on|studio/);
    expect(html).toContain('href="/portal/projects/acme"');
    expect(html).not.toMatch(/<table|Total time|\d hours?\b/);
  });

  it("hours only: time columns, never a cost column", () => {
    const html = r(<BillingView project={project} summary={toBillingSummary({ ...WIRE, amounts_enabled: false })} />);
    expect(html).toContain(">Hours</h1>");
    expect(html).toContain("Total time");
    expect(html).toContain("12.5 hours");
    expect(html).not.toMatch(/Cost|Total cost|£|1,250|1250/);
  });

  it("hours and amounts: totals, by workstream, by work, linked by lowercase id, as text", () => {
    const html = r(<BillingView project={project} summary={toBillingSummary(WIRE)} />);
    expect(billingTitle(toBillingSummary(WIRE))).toBe("Hours and costs");
    expect(html).toContain("Total cost");
    expect(html).toContain("£1,250.00");
    expect(html).toContain('<th scope="col" class="portal__num">Cost</th>');
    expect(html).toContain(`href="/portal/projects/acme/tasks/${ID}"`);
    expect(html).toContain("Hero &lt;b&gt;image&lt;/b&gt;");
    // No people, no rates, no task without a public id.
    expect(html).not.toMatch(/Jane|rate|LH-4|No id|£200/i);
    // Each table sits in its own named, keyboard-scrollable region; the section adds no second name.
    expect(html).toContain('<div class="portal__table-wrap" role="region" aria-labelledby="portal-billing-tasks" tabindex="0">');
    expect(html).not.toContain('<section class="portal__section" aria-labelledby');
  });

  it("empty breakdowns say so", () => {
    const html = r(<BillingView project={project} summary={toBillingSummary({ hours_enabled: true, totals: { hours: 0 } })} />);
    expect(html).toContain("No time recorded against a workstream yet.");
    expect(html).toContain("No time recorded against a piece of work yet.");
  });
});

describe("toBillingSummary, more edges", () => {
  it("keeps the first of a repeated task id, and tolerates float noise in numeric amounts", () => {
    const s = toBillingSummary({
      hours_enabled: true,
      amounts_enabled: true,
      currency: "EUR",
      totals: { hours: 1, amount: 0.30000000000000004 },
      tasks: [
        { public_id: ID, title: "First", hours: 1 },
        { public_id: ID, title: "Again", hours: 2 },
      ],
    });
    if (!s.shared) throw new Error("expected shared");
    expect(s.totals.amount).toBe("0.300");
    expect(s.tasks.map((t) => t.title)).toEqual(["First"]);
  });

  it("refuses amounts with more precision than a number can hold", () => {
    const s = toBillingSummary({ hours_enabled: true, amounts_enabled: true, currency: "GBP", totals: { amount: "1234567890123.45" } });
    expect(s.shared && s.totals.amount).toBeNull();
  });
});

describe("billingLinkLabel", () => {
  it("is null unless shared, and names what is shared", () => {
    expect(billingLinkLabel(NOT_SHARED)).toBeNull();
    expect(billingLinkLabel(toBillingSummary(WIRE))).toBe("Hours and costs on this project");
    expect(billingLinkLabel(toBillingSummary({ ...WIRE, amounts_enabled: false }))).toBe("Hours on this project");
  });
});
