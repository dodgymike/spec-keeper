import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Sprint } from "../api/sprints";
import { SprintHeader, type SprintHeaderProps } from "./SprintHeader";

const sp = (key: string, state: string, extra: Partial<Sprint> = {}) =>
  ({ public_id: `id-${key}`, key, name: `Name ${key}`, goal: null, start_date: null, end_date: null, milestone: null, kind: "iteration", state, ...extra }) as unknown as Sprint;

const LIST = [
  sp("backlog", "active", { kind: "backlog", name: "Backlog" }),
  sp("S1", "closed"),
  sp("S2", "active", { start_date: "2026-11-16", end_date: "2026-11-27", milestone: "M1", goal: "Ship it" }),
  sp("S3", "planned", { start_date: "2026-11-30", end_date: "2026-12-11" }),
];
const render = (p: Partial<SprintHeaderProps> = {}) =>
  renderToStaticMarkup(<SprintHeader sprints={LIST} sprintsFailed={false} selected={null} onSelect={vi.fn()} {...p} />);

describe("SprintHeader picker", () => {
  const html = render();
  it("offers All tasks, Backlog at top level, and the Active/Planned/Past groups", () => {
    expect(html).toContain("All tasks");
    for (const g of ["Active", "Planned", "Past"]) expect(html).toContain(`<optgroup label="${g}">`);
    expect(html).not.toContain('label="Unscheduled"');
    expect(html).toMatch(/All tasks<\/option><option value="backlog">Backlog \(unscheduled\)<\/option>/);
    expect(html).toContain("S1 – Name S1");
    expect(html).toContain("(closed)");
  });
  it("shows no card for All tasks", () => {
    expect(html).not.toContain("sprint-header__card");
  });
  it("omits empty Past/Planned groups", () => {
    const h = render({ sprints: [sp("backlog", "active", { kind: "backlog" })] });
    expect(h).not.toContain('label="Past"');
    expect(h).not.toContain('label="Planned"');
    expect(h).toContain('<option value="backlog">Backlog (unscheduled)</option>');
  });
  it("reports a failed list", () => {
    expect(render({ sprints: null, sprintsFailed: true })).toContain("Couldn&#x27;t load this project&#x27;s sprints.");
  });
});

describe("SprintHeader card", () => {
  it("renders state, dates, milestone and goal", () => {
    const h = render({ selected: "S2" });
    expect(h).toContain("S2 – Name S2");
    expect(h).toContain("Active");
    expect(h).toContain("16 Nov – 27 Nov 2026");
    expect(h).toContain("Milestone M1");
    expect(h).toContain("Ship it");
  });
  it("renders name, goal and milestone as escaped text", () => {
    const evil = sp("S2", "active", { name: "<img src=x onerror=1>", goal: "<script>alert(1)</script>", milestone: "<i>m</i>" });
    const h = render({ sprints: [evil], selected: "S2" });
    expect(h).not.toContain("<script>");
    expect(h).not.toContain("<img");
    expect(h).not.toContain("<i>m");
    expect(h).toContain("&lt;script&gt;");
  });
  it("shows backlog copy and no state chip", () => {
    const h = render({ selected: "backlog" });
    expect(h).toContain("Backlog (unscheduled)");
    expect(h).toContain("Tasks in the backlog sprint. Tasks with no sprint appear under All tasks.");
    expect(h).not.toContain("sprint-header__state");
  });
  it("marks an unknown selected key not found", () => {
    const h = render({ selected: "NOPE" });
    expect(h).toContain("NOPE (not found)");
    // The board's error card says it once; the header does not repeat it.
    expect(h).not.toContain("has no sprint");
  });
  it("does not claim 'not found' while the list is loading or failed, and keeps the key selectable", () => {
    for (const failed of [false, true]) {
      const h = render({ sprints: null, sprintsFailed: failed, selected: "S2" });
      expect(h).not.toContain("not found");
      expect(h).toContain('<option value="S2" selected="">S2</option>');
    }
  });
  it("always mounts empty live regions", () => {
    const h = render({ selected: "S2" });
    expect(h).toContain('<p role="status"></p>');
    expect(h).toContain('<p role="alert" class="sprint-header__error"></p>');
  });
});

describe("SprintHeader actions", () => {
  const onStart = vi.fn();
  it("offers Start only with onStart and a planned iteration", () => {
    expect(render({ selected: "S3", onStart })).toContain("Start sprint");
    expect(render({ selected: "S3" })).not.toContain("Start sprint");
    expect(render({ selected: "S2", onStart })).not.toContain("Start sprint");
    expect(render({ selected: "S1", onStart })).not.toContain("Start sprint");
    expect(render({ selected: "backlog", onStart })).not.toContain("Start sprint");
  });
  it("does not render the confirm question until Start is pressed", () => {
    expect(render({ selected: "S3", onStart })).not.toContain("Keep it planned");
  });
  it("shows Close only when onClose is passed, on an active iteration", () => {
    expect(render({ selected: "S2" })).not.toContain("Close sprint");
    expect(render({ selected: "S2", onClose: vi.fn() })).toContain("Close sprint…");
    expect(render({ selected: "S3", onClose: vi.fn() })).not.toContain("Close sprint");
    expect(render({ selected: "backlog", onClose: vi.fn() })).not.toContain("Close sprint");
    expect(render({ selected: "S1", onClose: vi.fn() })).not.toContain("Close sprint");
  });
  it("labels a closing sprint's control 'Finish closing…'", () => {
    const list = [sp("S2", "closing", { carry_over_to: "S3" }), sp("S3", "planned")];
    const h = render({ sprints: list, selected: "S2", onClose: vi.fn() });
    expect(h).toContain("Finish closing…");
    expect(h).not.toContain("Close sprint…");
  });
  it("does not render the close panel up front, nor Close without onClose", () => {
    const h = render({ selected: "S2", onClose: vi.fn() });
    expect(h).not.toContain("Move unfinished tasks to");
    expect(h).not.toContain("Keep it open");
    expect(render({ sprints: [sp("S2", "closing")], selected: "S2" })).not.toContain("Finish closing");
  });
});

describe("SprintHeader backlog not created yet (reviewer P3-1)", () => {
  it("?sprint=backlog with a list that lacks it: one Backlog option, backlog header, no (not found)", () => {
    const h = renderToStaticMarkup(
      <SprintHeader sprints={[]} sprintsFailed={false} selected="backlog" onSelect={() => undefined} />,
    );
    expect(h.split('value="backlog"').length).toBe(2);
    expect(h).not.toContain("not found");
    expect(h).toContain("Tasks in the backlog sprint. Tasks with no sprint appear under All tasks.");
  });
});

describe("SprintHeader SPRINT-22", () => {
  it("offers Edit to a writer on an iteration, never on the backlog or to a reader", () => {
    expect(render({ selected: "S3", onEdit: vi.fn() })).toContain('data-sprint-edit="S3"');
    expect(render({ selected: "S3" })).not.toContain("Edit sprint");
    expect(render({ selected: "backlog", onEdit: vi.fn() })).not.toContain("Edit sprint");
  });
  it("says another sprint is active before Start", () => {
    const h = render({ selected: "S3", onStart: vi.fn() });
    expect(h).toContain("S2 is active. Only one sprint can be active: close S2 before starting S3.");
    expect(h).toContain("Start sprint");
    expect(render({ selected: "S3" })).not.toContain("is active. Only one");
    // Start is not the prominent choice while another sprint holds the slot.
    expect(h).not.toContain("sprint-header__button--primary");
  });
});
