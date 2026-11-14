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
import { EpicBoard, EpicCard } from "./ProjectDetailPage";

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

const otherEpic: Epic = {
  public_id: "e2",
  key: "UI",
  title: "Dashboard",
  description: null,
  section: "backlog",
  position: 0,
};

function renderBoard(over: Partial<Parameters<typeof EpicBoard>[0]> = {}) {
  return renderToStaticMarkup(
    <EpicBoard
      epics={[epic, otherEpic]}
      tasks={[]}
      selectedEpic={null}
      onToggleEpic={vi.fn()}
      expandedEpics={new Set()}
      onToggleExpanded={vi.fn()}
      query=""
      onQueryChange={vi.fn()}
      {...over}
    />,
  );
}

describe("EpicBoard search panel", () => {
  it("is a named region holding a labelled, capped search input and one scroll area", () => {
    const html = renderBoard();
    const panel = html.match(/<div[^>]*class="epic-board__panel"[^>]*>/)?.[0] ?? "";
    expect(panel).toContain('role="region"');
    expect(panel).toContain('aria-labelledby="epic-board-heading"');
    // No extra Tab stop: the scroll area always holds focusable cards.
    expect(panel).not.toContain("tabindex");
    // The toolbar sits OUTSIDE the scroll area.
    expect(html.indexOf("epic-board__search")).toBeLessThan(html.indexOf("epic-board__scroll"));
    expect(html).toMatch(/<input[^>]*maxLength="200"/i);
    expect(html).toContain('id="epic-board-heading"');
    expect(html).toContain('<label class="epic-board__search-label" for="epic-board-search">Search epics</label>');
    expect(html).toMatch(/<input[^>]*id="epic-board-search"[^>]*type="search"/);
    expect(html).not.toContain("aria-live");
  });

  it("shows every epic and a hidden, unfocusable clear button for an empty query", () => {
    const html = renderBoard();
    expect(html).toContain("LOCK");
    expect(html).toContain("Dashboard");
    expect(html).toMatch(/<button[^>]*epic-board__search-clear--hidden[^>]*aria-hidden="true"[^>]*tabindex="-1"/);
    expect(html).not.toContain("No epics match");
  });

  it("filters the cards and the column counts to the matches", () => {
    const html = renderBoard({ query: "lease" });
    expect(html).toContain("Resource leases");
    expect(html).not.toContain("Dashboard");
    // Backlog lost its only epic; In progress keeps LOCK.
    expect(html).toContain('Backlog <span class="epic-board__column-count">0</span>');
    expect(html).toContain('In progress <span class="epic-board__column-count">1</span>');
    expect(html).toContain("No matches");
    expect(html).toContain('class="epic-board__search-clear"');
    expect(html).not.toContain("epic-board__search-clear--hidden");
  });

  it("shows the empty state and keeps the search box when nothing matches", () => {
    const html = renderBoard({ query: "zzz-<b>nothing</b>" });
    expect(html).toContain("No epics match.");
    expect(html).not.toContain("epic-board__columns");
    expect(html).toContain('type="search"');
    // The typed text only ever reaches the input's value, escaped.
    expect(html).not.toContain("<b>nothing</b>");
    expect(html.split("zzz-").length - 1).toBe(1);
  });

  it("says when the selected epic is hidden by the search, without clearing it", () => {
    const html = renderBoard({ query: "dash", selectedEpic: "LOCK" });
    expect(html).toContain("Selected epic LOCK is filtered out.");
    expect(renderBoard({ query: "lease", selectedEpic: "LOCK" })).not.toContain("is filtered out");
  });
});
