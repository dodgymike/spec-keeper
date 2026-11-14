/**
 * Render tests for the epic card's select toggle + details disclosure
 * (task 2559f358). The UI test setup has no jsdom/testing-library, so these
 * render to static markup in vitest's node env and assert the accessible
 * structure: the selected state is exposed via aria-pressed, and the
 * disclosure is a sibling of (never nested inside) the select button.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Epic } from "../api/types";
import { EpicCard } from "./ProjectDetailPage";

const epic: Epic = {
  public_id: "e1",
  key: "LOCK",
  title: "Resource leases",
  description: "Advisory leases for named resources. They are not a mutex.\n\nSee <b>AGENT_MUTEX</b>.",
  section: "in_progress",
  position: 0,
};

function render(over: Partial<Parameters<typeof EpicCard>[0]> = {}) {
  return renderToStaticMarkup(
    <EpicCard
      epic={epic}
      tasks={[]}
      selected={false}
      onToggle={vi.fn()}
      expanded={false}
      onToggleExpanded={vi.fn()}
      {...over}
    />,
  );
}

describe("EpicCard", () => {
  it("is an unpressed toggle button when not selected", () => {
    const html = render();
    expect(html).toContain('aria-pressed="false"');
    expect(html).not.toContain("epic-card--selected");
  });

  it("exposes the selected state via aria-pressed and a selected class", () => {
    const html = render({ selected: true });
    expect(html).toContain('aria-pressed="true"');
    expect(html).toContain("epic-card--selected");
  });

  it("shows the TL;DR and keeps the details disclosure outside the button", () => {
    const html = render();
    expect(html).toContain("Advisory leases for named resources.");
    const buttonEnd = html.indexOf("</button>");
    expect(buttonEnd).toBeGreaterThan(0);
    expect(html.indexOf("<details")).toBeGreaterThan(buttonEnd);
    expect(html.slice(0, buttonEnd)).not.toContain("<details");
  });

  it("escapes markup in the description rather than rendering it", () => {
    const html = render({ expanded: true });
    expect(html).toContain("&lt;b&gt;AGENT_MUTEX&lt;/b&gt;");
    expect(html).not.toContain("<b>");
    expect(html).toMatch(/<details[^>]*open/);
  });

  it("renders no TL;DR or details for an epic without a description", () => {
    const html = render({ epic: { ...epic, description: null } });
    expect(html).not.toContain("epic-card__tldr");
    expect(html).not.toContain("<details");
  });

  it("omits Details when the description is just the TL;DR", () => {
    const html = render({ epic: { ...epic, description: "One sentence only." } });
    expect(html).toContain("One sentence only.");
    expect(html).not.toContain("<details");
  });
});
