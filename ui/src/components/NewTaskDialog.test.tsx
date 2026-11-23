/**
 * SSR render tests for the BOARDUI-11 "New task" dialog at rest (effects do not
 * run under SSR, so showModal and focus are covered by the browser check).
 */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Epic } from "../api/types";
import { NewTaskDialog, errorSummary } from "./NewTaskDialog";
import { TaskFormFields } from "./TaskFormFields";

const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
const epic = (key: string, client_id: string | null): Epic => ({
  public_id: `e-${key}`,
  key,
  title: `${key} <i>title</i>`,
  description: null,
  section: "in_progress",
  position: 0,
  client_id,
});
const EPICS = [epic("WEB", null), epic("BRAND", BOLT)];
const names = { status: "ready" as const, byId: new Map([[BOLT, { name: "Bolt <b>GmbH</b>", archived: false }]]) };

function dialog(initialEpicKey = "") {
  return renderToStaticMarkup(
    <NewTaskDialog
      epics={EPICS}
      project={{ client_id: ACME }}
      clientNames={names}
      billing={false}
      components={["UI", "BE"]}
      initialEpicKey={initialEpicKey}
      sprints={{ status: "ready", sprints: [], truncated: false }}
      create={vi.fn()}
      reconcile={vi.fn()}
      onCreated={vi.fn()}
      onCancel={vi.fn()}
    />,
  );
}

describe("NewTaskDialog", () => {
  const html = dialog();

  it("is a labelled dialog with a form that writes nothing until Create task", () => {
    expect(html).toMatch(/<dialog class="task-form-dialog" aria-labelledby="([^"]+)"><form[^>]*novalidate=""/);
    expect(html).toContain(">New task</h2>");
    expect(html).toContain('<button type="submit" class="task-form-dialog__button task-form-dialog__button--primary">Create task</button>');
    expect(html).toContain(">Cancel</button>");
  });

  it("labels every control, marks Title required, and suggests known components", () => {
    for (const label of ["Title", "Description", "Epic", "Priority", "Component"]) expect(html).toContain(`>${label}`);
    expect(html).toMatch(/<input[^>]*required=""[^>]*aria-required="true"/);
    expect(html).toContain("<datalist");
    expect(html).toContain('<option value="BE"></option>');
  });

  it("offers No epic and every epic as text (HTML in a title stays text)", () => {
    expect(html).toContain('<option value="" selected="">No epic</option>');
    expect(html).toContain("WEB – WEB &lt;i&gt;title&lt;/i&gt;");
    expect(html).toContain('<option value="" selected="">No priority</option>');
  });

  it("keeps empty live regions mounted for results and errors, with no inline styles", () => {
    expect(html).toContain('role="status"></p>');
    expect(html).toContain('role="alert"></p>');
    expect(html).not.toContain("style=");
  });

  it("preselects the page's epic and, for an epic billing elsewhere, says billing is needed", () => {
    const brand = dialog("BRAND");
    expect(brand).toContain('<option value="BRAND" selected="">');
    expect(brand).toContain("Tasks in BRAND bill to Bolt &lt;b&gt;GmbH&lt;/b&gt;, not to this project&#x27;s client.");
    expect(brand).toContain("needs billing access on this project");
    expect(brand).toContain("It will bill to Bolt &lt;b&gt;GmbH&lt;/b&gt;.");
    expect(brand).toMatch(/<select[^>]*aria-describedby="[^"]*epicKey-hint"/);
    expect(dialog("WEB")).not.toContain("bill to");
  });
});

describe("TaskFormFields", () => {
  it("ties an error to its control and marks it invalid", () => {
    const html = renderToStaticMarkup(
      <TaskFormFields
        idPrefix="f"
        draft={{ title: "", description: "", epicKey: "", priority: "", component: "", sprint: "" }}
        onChange={vi.fn()}
        errors={{ title: "Enter a title." }}
        epics={EPICS}
        project={{ client_id: ACME }}
        clientNames={names}
        billing={true}
        components={[]}
        sprints={{ status: "loading" }}
        readOnly={false}
      />,
    );
    expect(html).toMatch(/id="f-title"[^>]*aria-invalid="true"[^>]*aria-describedby="f-title-error"/);
    expect(html).toContain('<p class="task-form__error" id="f-title-error">Enter a title.</p>');
    expect(html).not.toContain("<datalist");
  });

  it("does not ask for billing when the caller holds it", () => {
    const html = renderToStaticMarkup(
      <TaskFormFields
        idPrefix="f"
        draft={{ title: "", description: "", epicKey: "BRAND", priority: "", component: "", sprint: "" }}
        onChange={vi.fn()}
        errors={{}}
        epics={EPICS}
        project={{ client_id: ACME }}
        clientNames={names}
        billing={true}
        components={[]}
        sprints={{ status: "loading" }}
        readOnly={false}
      />,
    );
    expect(html).toContain("bill to Bolt");
    expect(html).not.toContain("needs billing");
  });
});

describe("errorSummary", () => {
  it("names the fields to fix, in form order", () => {
    expect(errorSummary({})).toBe("");
    expect(errorSummary({ title: "x" })).toBe("Fix 1 field: Title.");
    expect(errorSummary({ component: "x", title: "y" })).toBe("Fix 2 fields: Title, Component.");
  });
});
