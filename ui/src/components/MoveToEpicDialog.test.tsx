/** SSR render tests for the BOARDUI-14 Move to epic dialog at rest (interaction is covered by the browser check). */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Epic, Task } from "../api/types";
import { MoveToEpicDialog } from "./MoveToEpicDialog";

const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
const epics: Epic[] = [
  { public_id: "e1", key: "WEB", title: "Website", description: null, section: "backlog", position: 0, client_id: null },
  { public_id: "e2", key: "BRAND", title: "Brand <b>x</b>", description: null, section: "backlog", position: 1, client_id: BOLT },
];
const task = { public_id: "t1", display_id: "T-1", title: "Logo", epic_key: "WEB", client_id: null, owner: null, status: "todo", version: 3 } as unknown as Task;
const names = { status: "ready" as const, byId: new Map([[BOLT, { name: "Bolt", archived: false }], [ACME, { name: "Acme", archived: false }]]) };

function render(over: Partial<Parameters<typeof MoveToEpicDialog>[0]> = {}) {
  return renderToStaticMarkup(
    <MoveToEpicDialog
      task={task}
      epics={epics}
      project={{ client_id: ACME }}
      clientNames={names}
      billing={false}
      move={vi.fn()}
      reload={vi.fn()}
      onDone={vi.fn()}
      onCancel={vi.fn()}
      takeOverHint="x"
      {...over}
    />,
  );
}

describe("MoveToEpicDialog", () => {
  it("offers No epic and every other epic (not the current one), nothing chosen yet, and writes nothing until Move", () => {
    const html = render();
    expect(html).toContain('<option value="" disabled="" selected="">Choose an epic…</option>');
    expect(html).toContain('<option value="__none__">No epic</option>');
    expect(html).not.toContain('value="WEB"');
    expect(html).toContain("BRAND – Brand &lt;b&gt;x&lt;/b&gt;");
    expect(html).toMatch(/<button type="submit"[^>]*aria-disabled="true"[^>]*>Move task<\/button>/);
    expect(html).not.toContain("style=");
  });

  it("from a drop, preselects the epic and states the client change and that billing is needed", () => {
    const html = render({ initialTarget: "BRAND" });
    expect(html).toContain('<option value="BRAND" selected="">');
    expect(html).toContain("Its client changes from Acme to Bolt.");
    expect(html).toContain("You don&#x27;t have billing access on this project, so the server will refuse this.");
    expect(html).toContain(">Move to BRAND</button>");
  });

  it("says who holds a held task", () => {
    const html = render({ task: { ...task, owner: "agent-7", status: "in_progress" } as Task, takeOverHint: "To take it over, move it on the Boards view first." });
    expect(html).toContain("Held by <span class=\"task-edit__holder\">agent-7</span>");
  });
});
