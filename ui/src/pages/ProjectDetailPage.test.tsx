/**
 * Render tests for the epic card's select toggle + details disclosure
 * (task 2559f358). The UI test setup has no jsdom/testing-library, so these
 * render to static markup in vitest's node env and assert the accessible
 * structure: the selected state is exposed via aria-pressed, and the
 * disclosure is a sibling of (never nested inside) the select button.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Epic, Task } from "../api/types";
import { EpicBoard, EpicCard, ProjectClientLine } from "./ProjectDetailPage";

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
      showFinished={false}
      onShowFinishedChange={vi.fn()}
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

function boardTask(epicKey: string | null, status: Task["status"], id: string): Task {
  return {
    public_id: id,
    display_id: id,
    key: null,
    epic_key: epicKey,
    title: `task ${id}`,
    description: null,
    status,
    priority: "P2",
    component: null,
    proof_cmd: null,
    status_note: null,
    section: "backlog",
    owner: null,
    lease_expires_at: null,
    position: 0,
    version: 1,
    tags: [],
    commits: [],
    notes: [],
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-01T00:00:00Z",
    completed_at: null,
  };
}

describe("EpicBoard finished-epics toggle", () => {
  // LOCK: every task terminal -> finished. UI: one open task -> shown.
  const tasks = [
    boardTask("LOCK", "done", "t1"),
    boardTask("LOCK", "superseded", "t2"),
    boardTask("UI", "todo", "t3"),
  ];

  it("hides finished epics by default and offers a labelled, unchecked toggle with the count", () => {
    const html = renderBoard({ tasks });
    expect(html).not.toContain("Resource leases");
    expect(html).toContain("Dashboard");
    expect(html).toMatch(
      /<label class="epic-board__finished-toggle"><input type="checkbox"\/>Show finished epics \(1\)<\/label>/,
    );
    // Column counts follow what is visible.
    expect(html).toContain('In progress <span class="epic-board__column-count">0</span>');
    expect(html).toContain('Backlog <span class="epic-board__column-count">1</span>');
    // The emptied column says why, rather than "Empty".
    expect(html).toContain('<p class="epic-board__column-empty">1 finished hidden</p>');
    // The toggle sits in the toolbar, outside the scroll area.
    expect(html.indexOf("epic-board__finished-toggle")).toBeLessThan(html.indexOf("epic-board__scroll"));
  });

  it("shows finished epics and a checked toggle when on", () => {
    const html = renderBoard({ tasks, showFinished: true });
    expect(html).toContain("Resource leases");
    expect(html).toContain("Dashboard");
    expect(html).toMatch(/<input type="checkbox" checked=""\/>Show finished epics/);
    expect(html).toContain('In progress <span class="epic-board__column-count">1</span>');
  });

  it("never hides an epic with zero tasks", () => {
    const html = renderBoard({ tasks: [boardTask("LOCK", "done", "t1")] });
    expect(html).toContain("Dashboard");
    expect(html).not.toContain("Resource leases");
  });

  it("says how many hidden finished epics match when no open epic does, with a working control", () => {
    const onShowFinishedChange = vi.fn();
    const html = renderBoard({ tasks, query: "lease", onShowFinishedChange });
    expect(html).toContain("No open epics match. 1 finished epic matches.");
    expect(html).toMatch(/<button type="button" class="epic-board__show-finished">Show 1 finished<\/button>/);
    expect(html).not.toContain("epic-board__columns");
  });

  it("tells a searched column it is empty only because a matching finished epic is hidden", () => {
    // "a" matches both: UI stays in Backlog, LOCK (finished) is hidden from In progress.
    const html = renderBoard({ tasks, query: "a" });
    expect(html).toContain('<p class="epic-board__column-empty">No matches · 1 finished hidden</p>');
    expect(html).toContain('<p class="epic-board__column-empty">No matches</p>');
  });

  it("keeps the plain no-match message when nothing matches anywhere", () => {
    const html = renderBoard({ tasks, query: "zzz" });
    expect(html).toContain("No epics match.");
    expect(html).not.toContain("epic-board__show-finished");
  });

  it("shows a clear empty state, not a blank panel, when every epic is finished", () => {
    const html = renderBoard({ tasks: [boardTask("LOCK", "done", "t1"), boardTask("UI", "cancelled", "t2")] });
    expect(html).toContain("All epics finished. 2 hidden.");
    expect(html).toContain("epic-board__show-finished");
    expect(html).toContain("Show finished epics (2)");
  });

  it("notes a selected epic that is hidden as finished, without clearing it", () => {
    const html = renderBoard({ tasks, selectedEpic: "LOCK" });
    expect(html).toContain("Selected epic LOCK is finished (hidden).");
    expect(renderBoard({ tasks, selectedEpic: "LOCK", showFinished: true })).not.toContain("Selected epic LOCK");
    // A search that hides an OPEN selected epic keeps the original wording.
    expect(renderBoard({ tasks, selectedEpic: "UI", query: "zzz" })).toContain("Selected epic UI is filtered out.");
  });

  it("leaves the No epic bucket alone", () => {
    const html = renderBoard({ tasks: [...tasks, boardTask(null, "done", "t9")] });
    expect(html).toContain('No epic <span class="epic-board__column-count">1</span>');
  });
});

describe("EpicCard client (CLIENT-8)", () => {
  const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
  const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
  const names = {
    status: "ready" as const,
    byId: new Map([
      [ACME, { name: "Acme Ltd", archived: false }],
      [BOLT, { name: "Bolt GmbH", archived: false }],
    ]),
  };

  it("shows nothing when the epic has no client", () => {
    expect(render({ epic: { ...epic, client_id: null, effective_client_id: null }, clientNames: names })).not.toContain(
      "epic-card__client",
    );
    expect(render()).not.toContain("epic-card__client");
  });

  it("says an epic override is set on this epic", () => {
    const html = render({
      epic: { ...epic, client_id: BOLT, effective_client_id: BOLT },
      project: { client_id: ACME },
      clientNames: names,
    });
    expect(html).toContain(
      '<p class="epic-card__client">Client: Bolt GmbH<span class="sr-only">, </span><span class="epic-card__client-source">Set on this epic</span></p>',
    );
  });

  it("says an inherited client comes from the project, outside the select button", () => {
    const html = render({
      epic: { ...epic, client_id: null, effective_client_id: ACME },
      project: { client_id: ACME },
      clientNames: names,
    });
    expect(html).toContain("Client: Acme Ltd");
    expect(html).toContain("Inherited from the project");
    // Not inside the toggle, so the button's accessible name is unchanged.
    expect(html.indexOf("epic-card__client")).toBeGreaterThan(html.indexOf("</button>"));
  });
});

describe("ProjectClientLine (CLIENT-8)", () => {
  const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
  const project = {
    public_id: "p",
    slug: "lookhere",
    name: "Lookhere",
    description: null,
    default_branch: "main",
    created_at: "x",
    updated_at: "x",
  };
  const names = { status: "ready" as const, byId: new Map([[ACME, { name: "Acme <i>Ltd</i>", archived: false }]]) };

  it("renders nothing for a project with no client", () => {
    expect(renderToStaticMarkup(<ProjectClientLine project={{ ...project, client_id: null }} names={names} />)).toBe("");
    expect(renderToStaticMarkup(<ProjectClientLine project={project} names={names} />)).toBe("");
  });

  it("shows the project's client as escaped text", () => {
    expect(renderToStaticMarkup(<ProjectClientLine project={{ ...project, client_id: ACME }} names={names} />)).toBe(
      '<p class="project-detail-page__client">Client: Acme &lt;i&gt;Ltd&lt;/i&gt;</p>',
    );
  });

  it("never prints the id when names are unavailable", () => {
    const html = renderToStaticMarkup(<ProjectClientLine project={{ ...project, client_id: ACME }} names={{ status: "error" }} />);
    expect(html).toContain("Client name unavailable");
    expect(html).not.toContain(ACME);
  });
});

describe("epic editing affordances (BOARDUI-13)", () => {
  it("offers Edit on a card only with onEdit (a writer), above the card's click target", () => {
    expect(render()).not.toContain("epic-card__edit");
    const html = render({ onEdit: vi.fn() });
    expect(html).toContain('<button type="button" class="epic-card__edit" data-epic-edit="LOCK">Edit<span class="sr-only"> epic LOCK</span></button>');
  });
});

describe("epic cards as drop targets (BOARDUI-14)", () => {
  it("marks every card a target while a task is dragged, and the one under the pointer", () => {
    const drop = { from: "OTHER", over: "LOCK", onOver: vi.fn(), onLeave: vi.fn(), onDrop: vi.fn() };
    expect(render({ drop })).toContain('class="card epic-card epic-card--drop-target epic-card--drop-over"');
    expect(render()).not.toContain("drop-target");
  });

  it("is not a target for a task already in this epic (no outline, the browser shows no-drop)", () => {
    const drop = { from: "LOCK", over: "LOCK", onOver: vi.fn(), onLeave: vi.fn(), onDrop: vi.fn() };
    expect(render({ drop })).not.toContain("drop-target");
  });
});
