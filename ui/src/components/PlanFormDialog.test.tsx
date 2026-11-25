/** SPRINT-22: the create/edit form's markup (SSR; the interaction is covered by the headless flow). */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => false),
  getAccessToken: vi.fn(() => Promise.resolve(undefined)),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import type { Milestone } from "../api/milestones";
import type { Sprint } from "../api/sprints";
import { milestoneSpec, sprintSpec } from "../lib/planForm";
import { PlanFormDialog, type PlanOptions } from "./PlanFormDialog";

const sp = (o: Partial<Sprint> = {}): Sprint => ({
  public_id: "s1", key: "S1", name: "One <b>x</b>", goal: null, start_date: "2027-01-04", end_date: "2027-01-15", state: "planned", kind: "iteration",
  milestone: "v1", carry_over_to: null, closed_at: null, version: 2, created_at: "", updated_at: "", ...o,
});
const noop = () => Promise.reject(new Error("unused"));
const ready: PlanOptions = { status: "ready", options: [{ value: "v1", label: "v1 – Launch" }, { value: "v2", label: "v2 – Two" }] };

function sprintForm(item?: Sprint, options: PlanOptions = ready, defaults?: Record<string, string>) {
  return renderToStaticMarkup(
    <MemoryRouter>
      <PlanFormDialog
        spec={sprintSpec}
        item={item}
        defaults={defaults}
        existingKeys={[]}
        create={noop}
        update={noop}
        reload={noop}
        options={{ milestone: options }}
        onDone={() => {}}
        onCancel={() => {}}
      />
    </MemoryRouter>,
  );
}

describe("New sprint", () => {
  const html = sprintForm(undefined, ready, { milestone: "v2" });
  it("has a labelled control for every field, the key first", () => {
    expect(html).toContain(">New sprint<");
    for (const label of ["Key", "Name", "Milestone", "Start date", "End date", "Goal"]) expect(html).toContain(`>${label}`);
    expect(html.indexOf(">Key")).toBeLessThan(html.indexOf(">Name"));
    expect(html.match(/<label class="task-form__label" for="/g)?.length).toBe(6);
  });
  it("uses native date inputs with a typed fallback", () => {
    expect(html.match(/type="date"/g)?.length).toBe(2);
    expect(html).toContain('placeholder="YYYY-MM-DD"');
  });
  it("preselects the milestone it was opened on, and says the key is reserved", () => {
    expect(html).toMatch(/<option value="v2" selected="">v2 – Two<\/option>/);
    expect(html).toContain("Reserved: backlog, none, active.");
    expect(html).toContain(">Create sprint<");
  });
  it("marks required fields for assistive tech", () => {
    expect(html.match(/aria-required="true"/g)?.length).toBe(5);
  });
  it("points at milestones when there are none open", () => {
    const h = sprintForm(undefined, { status: "ready", options: [], whenEmpty: "No open milestones." });
    expect(h).toContain("No open milestones.");
  });
  it("says when milestones failed to load", () => {
    expect(sprintForm(undefined, { status: "error" })).toContain("Couldn&#x27;t load the milestones.");
  });
});

describe("Edit sprint", () => {
  it("hides the key and escapes server text", () => {
    const h = sprintForm(sp());
    expect(h).toContain("Edit sprint S1");
    expect(h).not.toContain(">Key");
    expect(h).toContain("One &lt;b&gt;x&lt;/b&gt;");
    expect(h).toContain(">Review changes<");
  });
  it("locks dates and milestone on a closed sprint, with the reason", () => {
    const h = sprintForm(sp({ state: "closed" }));
    // The two date inputs and the locked milestone (a read-only text box, not a select), nothing else.
    expect((h.match(/readonly=""/g) ?? []).length).toBe(3);
    expect(h).not.toContain("<select");
    expect(sprintForm(sp()).match(/readonly=""/g)).toBeNull();
    expect(h).toContain("Only a planned or active sprint can be re-dated.");
    expect(h).toContain("Only a planned sprint can move to another milestone.");
  });
  it("locks only the milestone on an active sprint", () => {
    const h = sprintForm(sp({ state: "active" }));
    expect(h).toContain("Only a planned sprint can move to another milestone.");
    expect(h).not.toContain("re-dated");
  });
  it("a planned sprint whose milestone closed: the select still shows it, marked not open", () => {
    const h = sprintForm(sp({ milestone: "v0", state: "planned" }));
    expect(h).toMatch(/<option value="v0" selected="">v0 \(not open\)<\/option>/);
  });
  it("keeps a closed current milestone visible as chosen", () => {
    const h = sprintForm(sp({ milestone: "v0", state: "closed" }));
    // Locked (closed sprint): the closed milestone shows as text in a read-only box.
    expect(h).toMatch(/<input[^>]*readonly=""[^>]*value="v0"/);
  });
});

describe("milestone form", () => {
  const m: Milestone = { public_id: "m", key: "v1", title: "Launch", description: "D", due_date: "2027-03-31", state: "open", version: 1, created_at: "", updated_at: "" };
  const render = (item?: Milestone) =>
    renderToStaticMarkup(
      <PlanFormDialog spec={milestoneSpec} item={item} existingKeys={[]} create={noop} update={noop} reload={noop} onDone={() => {}} onCancel={() => {}} />,
    );
  it("create: key, title, due date, description", () => {
    const h = render();
    expect(h).toContain(">New milestone<");
    for (const label of ["Key", "Title", "Due date", "Description"]) expect(h).toContain(`>${label}`);
    expect(h).toContain("Nothing happens on this date.");
  });
  it("edit: the stored values, no key", () => {
    const h = render(m);
    expect(h).toContain("Edit milestone v1");
    expect(h).toContain('value="2027-03-31"');
    expect(h).not.toContain(">Key");
  });
});
