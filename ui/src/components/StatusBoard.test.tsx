/**
 * Render tests for the shared status board (BOARDUI-3), extracted from the
 * project page. SSR-only (renderToStaticMarkup, no jsdom), like the page's tests.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Task } from "../api/types";
import { StatusBoard, StatusTaskCard, describeLease } from "./StatusBoard";
import { StatusTaskCard as PageStatusTaskCard } from "../pages/ProjectDetailPage";

const NOW = Date.parse("2026-11-15T12:00:00Z");

function task(n: number, over: Partial<Task> = {}): Task {
  return {
    public_id: `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`, display_id: `T-${n}`, key: `K-${n}`,
    epic_key: "K", title: `Task ${n}`, description: null, status: "todo", priority: null, component: null,
    proof_cmd: null, status_note: null, section: "to_do", owner: null, lease_expires_at: null, position: n, version: 1,
    tags: [], commits: [], notes: [], created_at: "2026-11-01T00:00:00Z", updated_at: "2026-11-01T00:00:00Z",
    completed_at: null, ...over,
  };
}

const TASKS = [task(1), task(2, { status: "in_progress" }), task(3, { status: "done" }), task(4, { status: "cancelled" })];

function render(over: Partial<Parameters<typeof StatusBoard>[0]> = {}) {
  return renderToStaticMarkup(
    <StatusBoard
      heading="K – Things"
      tasks={TASKS}
      now={NOW}
      showClosed={false}
      onShowClosedChange={vi.fn()}
      onOpenTask={vi.fn()}
      {...over}
    />,
  );
}

describe("StatusBoard", () => {
  it("renders the heading with the total count and a labelled section", () => {
    const html = render();
    expect(html).toContain('<section class="status-board" aria-labelledby="status-board-heading">');
    expect(html).toContain('id="status-board-heading">K – Things <span class="task-list__group-count">4</span>');
  });

  it("hides the Closed column by default but counts closed tasks on the toggle", () => {
    const html = render();
    expect(html).toContain("Show closed (1)");
    expect(html).not.toContain('id="status-col-closed"');
    expect(html).not.toContain("K-4");
  });

  it("shows the Closed column, with status badges, when toggled on", () => {
    const html = render({ showClosed: true });
    expect(html).toContain('id="status-col-closed"');
    expect(html).toContain("K-4");
    expect(html).toContain('<input type="checkbox" checked=""/>');
  });

  it("renders caller controls after the toggle, and nothing extra without them", () => {
    const withControls = render({ controls: <button type="button">Show all tasks</button> });
    expect(withControls.indexOf("Show all tasks")).toBeGreaterThan(withControls.indexOf("Show closed"));
    expect(render()).not.toContain("Show all tasks");
  });

  it("renders no inline style (CSP style-src 'self') and no links", () => {
    const html = render({ showClosed: true });
    expect(html).not.toContain("style=");
    expect(html).not.toContain("<a ");
  });

  it("escapes markup in the heading, titles and owners", () => {
    const evil = "<img src=x onerror=alert(1)>";
    const html = render({ heading: evil, tasks: [task(9, { title: evil, owner: evil, key: evil })] });
    expect(html).not.toContain("<img");
    expect(html.split("&lt;img src=x onerror=alert(1)&gt;").length - 1).toBe(4);
  });

  it("says Empty for a column with no tasks", () => {
    expect(render({ tasks: [] })).toContain('<p class="epic-board__column-empty">Empty</p>');
  });
});

describe("StatusTaskCard re-export", () => {
  it("is the same component from the page and the shared module", () => {
    expect(PageStatusTaskCard).toBe(StatusTaskCard);
  });
});

describe("describeLease", () => {
  it("reports minutes left, or expired", () => {
    expect(describeLease("2026-11-15T12:30:00Z", NOW)).toEqual({ label: "expires in 30m", expired: false });
    expect(describeLease("2026-11-15T11:00:00Z", NOW)).toEqual({ label: "lease expired", expired: true });
  });
});
