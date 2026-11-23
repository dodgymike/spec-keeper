/** SPRINT-17 static-render tests: the Sprint row, Sprint select, epic sprint chips, advisory notice. */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Sprint } from "../api/sprints";
import type { Epic, Task } from "../api/types";
import { EMPTY_DRAFT } from "../lib/taskForm";
import { AdvisoryNotice, advisorySpeech } from "./AdvisoryNotice";
import { EpicSprintsField } from "./EpicSprintsField";
import { TaskDetailModal } from "./TaskDetailModal";
import { TaskFormFields } from "./TaskFormFields";

const sp = (key: string, state: string, name = `Name ${key}`) => ({ key, name, state, kind: "iteration" }) as unknown as Sprint;
const ready = (...s: Sprint[]) => ({ status: "ready" as const, sprints: s, truncated: false });
const ID = "5749115e-8de1-464e-8a3a-01a062d546cf";
const row = {
  public_id: ID, display_id: "UI-1", key: "UI-1", epic_key: null, title: "T", description: null, status: "todo", priority: null,
  component: null, proof_cmd: null, status_note: null, section: "todo", owner: null, lease_expires_at: null, position: 1, version: 1,
  tags: [], commits: [], notes: [], created_at: "2026-11-14T08:00:00+00:00", updated_at: "2026-11-14T08:00:00+00:00", completed_at: null,
} as Task;

const modal = (task: Task, sprints?: Parameters<typeof TaskDetailModal>[0]["sprints"]) =>
  renderToStaticMarkup(<TaskDetailModal slug="p" publicId={ID} summary={task} epics={[]} sprints={sprints} onClose={vi.fn()} />);

describe("TaskDetailModal Sprint row", () => {
  it("shows the label from the sprint list", () => {
    const html = modal({ ...row, sprint: "S1" }, ready(sp("S1", "active")));
    expect(html).toContain("Sprint");
    expect(html).toContain("S1 – Name S1");
  });
  it("shows the bare key while the list is not loaded", () => {
    expect(modal({ ...row, sprint: "S1" })).toContain(">S1<");
  });
  it("shows Backlog and No sprint", () => {
    expect(modal({ ...row, sprint: "backlog" })).toContain("Backlog");
    expect(modal({ ...row, sprint: null })).toContain("No sprint");
  });
  it("omits the row for a payload from before sprints", () => {
    expect(modal(row)).not.toContain("No sprint");
  });
  it("escapes a hostile sprint name", () => {
    const html = modal({ ...row, sprint: "S1" }, ready(sp("S1", "active", "<script>x</script>")));
    expect(html).not.toContain("<script>x");
    expect(html).toContain("&lt;script&gt;");
  });
});

describe("TaskFormFields Sprint select", () => {
  const render = (over: object = {}, sprints = ready(sp("A", "active"), sp("P", "planned")), draft = EMPTY_DRAFT, edit?: object) =>
    renderToStaticMarkup(
      <TaskFormFields
        idPrefix="f" draft={draft} onChange={vi.fn()} errors={{ ...over }} epics={[]} project={{ client_id: null }}
        clientNames={{ status: "idle" }} billing={false} components={[]} readOnly={false} sprints={sprints} edit={edit as never}
      />,
    );
  it("has a labelled select with No sprint, Backlog and open sprints", () => {
    const html = render();
    expect(html).toMatch(/<label[^>]*for="f-sprint"[^>]*>Sprint<\/label>/);
    expect(html).toContain('<option value="" selected="">No sprint</option>');
    expect(html).toContain('<option value="backlog">Backlog (unscheduled)</option>');
    expect(html).toContain("A – Name A (active)");
    expect(html.indexOf("A – Name A")).toBeLessThan(html.indexOf("P – Name P"));
  });
  it("ties an error to the select with aria-describedby and aria-invalid", () => {
    const html = render({ sprint: "Pick a sprint, or Backlog." });
    const sel = html.match(/<select[^>]*id="f-sprint"[^>]*>/)![0];
    expect(sel).toContain('aria-invalid="true"');
    const ref = sel.match(/aria-describedby="([^"]+)"/)![1];
    expect(html).toContain(`id="${ref.split(" ").pop()}"`);
    expect(html).toContain("Pick a sprint, or Backlog.");
  });
  it("says the task's own closed sprint is kept, and hints on load error", () => {
    const html = render({}, ready(sp("A", "active")), { ...EMPTY_DRAFT, sprint: "OLD" }, { epicKey: "", ownClient: null, sprint: "OLD" });
    expect(html).toContain("OLD (not open)");
    expect(html).toContain("OLD is no longer open and takes no new tasks. This task can stay in it.");
    expect(render({}, { status: "error" } as never)).toContain("Couldn&#x27;t load this project&#x27;s sprints");
  });
});

describe("EpicSprintsField", () => {
  const epic = { public_id: "e", key: "E1", title: "E", description: null, section: "todo", position: 0, sprints: ["S1", "backlog"] } as unknown as Epic;
  const noop = () => Promise.resolve(epic);
  const edit = (c = ready(sp("S1", "active"), sp("S2", "planned"))) =>
    renderToStaticMarkup(
      <EpicSprintsField mode={{ kind: "edit", epic, add: noop, remove: noop, reload: noop, onChanged: vi.fn() }} choices={c} disabled={false} />,
    );
  it("renders chips with accessible remove names and only addable sprints", () => {
    const html = edit();
    expect(html).toContain("Remove from S1 – Name S1");
    expect(html).toContain("Remove from Backlog");
    expect(html).toContain("S2 – Name S2 (planned)");
    expect(html).not.toMatch(/<option value="S1"/);
    expect(html).not.toMatch(/<option value="backlog"/);
    expect(html).toContain("Each add or remove saves immediately. Review changes does not include sprints.");
    expect(html).toContain("Sprints (saved on change)");
  });
  it("says 'In no sprint' for an empty create set and uses the label for Add", () => {
    const html = renderToStaticMarkup(
      <EpicSprintsField mode={{ kind: "create", value: [], onChange: vi.fn() }} choices={ready()} disabled={false} error="Add a sprint, or Backlog." />,
    );
    expect(html).toContain("In no sprint.");
    expect(html).toContain("Add to sprint");
    expect(html).toContain('aria-invalid="true"');
    expect(html).toContain("Add a sprint, or Backlog.");
  });
});

describe("AdvisoryNotice", () => {
  const a = [{ code: "sprint_missing", field: "sprint", phase: "advisory", enforce_after: "2026-12-01", message: "" }];
  it("is NOT a live region (the surface announces it through its own mounted region), names the subject", () => {
    const html = renderToStaticMarkup(<AdvisoryNotice advisories={a} entity="task" subject="UI-1" onDismiss={vi.fn()} />);
    expect(html).not.toContain('role="status"');
    expect(html).not.toContain("aria-labelledby");
    expect(html).not.toContain('role="alert"');
    expect(html).toContain("Note on UI-1");
    expect(html).toContain("Saved without a sprint");
    expect(html).toContain("Dismiss");
  });
  it("renders nothing for none, and never renders an unknown code's server text", () => {
    expect(renderToStaticMarkup(<AdvisoryNotice advisories={[]} entity="task" />)).toBe("");
    const html = renderToStaticMarkup(<AdvisoryNotice advisories={[{ ...a[0], code: "x", message: "<b>hi</b>" }]} entity="epic" />);
    expect(html).toContain("Saved, with a server note (x).");
    expect(html).not.toContain("hi");
    expect(html).not.toContain("<b>");
  });
});

describe("advisorySpeech", () => {
  it("joins our copy for appending to an announcement; empty for none", () => {
    expect(advisorySpeech([], "task")).toBe("");
    const a = [{ code: "sprint_missing", field: "sprint", phase: "advisory", enforce_after: null, message: "" }];
    expect(advisorySpeech(a, "task")).toBe("Saved without a sprint. This project will require one: pick a sprint, or Backlog.");
  });
});
