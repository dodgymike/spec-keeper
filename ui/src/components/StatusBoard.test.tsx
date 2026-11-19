/**
 * Render tests for the shared status board (BOARDUI-3; reusable since
 * a7d71212, BOARDUI-7). SSR-only (renderToStaticMarkup, no jsdom), like the
 * page's tests.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Task } from "../api/types";
import { StatusBoard, describeLease } from "./StatusBoard";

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
    const id = /<section class="status-board" aria-labelledby="([^"]+)">/.exec(html)?.[1];
    expect(id).toBeTruthy();
    expect(html).toContain(`id="${id}">K – Things <span class="status-board__count">4</span>`);
  });

  it("derives element ids from useId, so two boards on one page never share an id", () => {
    const html = renderToStaticMarkup(
      <>
        <StatusBoard heading="A" tasks={TASKS} now={NOW} showClosed onShowClosedChange={vi.fn()} onOpenTask={vi.fn()} />
        <StatusBoard heading="B" tasks={TASKS} now={NOW} showClosed onShowClosedChange={vi.fn()} onOpenTask={vi.fn()} />
      </>,
    );
    const ids = [...html.matchAll(/ id="([^"]+)"/g)].map((m) => m[1]);
    expect(ids.length).toBeGreaterThan(10);
    expect(new Set(ids).size).toBe(ids.length);
    expect(html).not.toContain("status-board-heading");
    expect(html).not.toContain('id="status-col-');
  });

  it("uses only its own classes, none borrowed from the project page", () => {
    const html = render({ showClosed: true, tasks: [...TASKS, task(5, { status: "deferred" })] });
    expect(html).not.toMatch(/project-detail-page__|task-list__|epic-board__/);
  });

  it("hides the Closed column by default but counts closed tasks on the toggle", () => {
    const html = render();
    expect(html).toContain("Show closed (1)");
    expect(html).not.toContain('data-board-column="closed"');
    expect(html).not.toContain("K-4");
  });

  it("shows the Closed column, with status badges, when toggled on", () => {
    const html = render({ showClosed: true });
    expect(html).toContain('data-board-column="closed"');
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
    expect(render({ tasks: [] })).toContain('<p class="status-board__column-empty">Empty</p>');
  });

  it("renders a plain board with no drag attributes and no card actions", () => {
    const html = render({ showClosed: true });
    expect(html).not.toContain("draggable");
    expect(html).not.toContain("aria-busy");
  });

  it("applies cardExtras and columnExtras, with actions after (never inside) the open button", () => {
    const html = render({
      cardExtras: (t, column) =>
        t.public_id === TASKS[0].public_id
          ? {
              draggable: true,
              busy: column === "todo",
              className: "x-card",
              actions: (labelId) => <button type="button" aria-labelledby={labelId}>Act</button>,
            }
          : undefined,
      columnExtras: (column) => (column === "done" ? { className: "x-drop" } : undefined),
    });
    expect(html).toContain('<li class="x-card" draggable="true" aria-busy="true">');
    expect(html).toContain('class="status-board__column x-drop"');
    const openEnd = html.indexOf("</button>");
    const act = html.indexOf(">Act</button>");
    expect(act).toBeGreaterThan(openEnd);
    const labelId = /<button type="button" aria-labelledby="([^"]+)">Act/.exec(html)?.[1];
    expect(html).toContain(`id="${labelId}">K-1</span>`);
  });
});

describe("describeLease", () => {
  it("reports minutes left, or expired", () => {
    expect(describeLease("2026-11-15T12:30:00Z", NOW)).toEqual({ label: "expires in 30m", expired: false });
    expect(describeLease("2026-11-15T11:00:00Z", NOW)).toEqual({ label: "lease expired", expired: true });
  });
});

describe("StatusTaskCard owner", () => {
  it("shows the owner cleaned by displayHolder (no bidi or control characters)", () => {
    const html = renderToStaticMarkup(
      <StatusBoard
        heading="H"
        tasks={[task(7, { owner: "agent‮-x\n​bot" })]}
        now={NOW}
        showClosed={false}
        onShowClosedChange={vi.fn()}
        onOpenTask={vi.fn()}
      />,
    );
    expect(html).toContain('<span class="status-card__owner">agent-x bot</span>');
    expect(html).not.toMatch(/[‮​]/u);
  });
});
