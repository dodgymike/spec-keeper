/**
 * Render tests for the task-detail modal and the status-board card that opens
 * it. No jsdom here, so these render to static markup (effects do not run:
 * the fetch never fires and `showModal()` is never called) and assert the
 * accessible structure, plain-text rendering, and loading/error states via the
 * component's `initialDetail` / `initialRelations` seam.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Epic, Task } from "../api/types";
import { StatusTaskCard } from "./StatusBoard";
import { TaskDetailModal } from "./TaskDetailModal";

const ID = "5749115e-8de1-464e-8a3a-01a062d546cf";
const XSS = `<img src=x onerror=alert(1)><script>alert(2)</script>`;

const row: Task = {
  public_id: ID,
  display_id: "UI-42",
  key: "UI-42",
  epic_key: "UI",
  title: `Modal ${XSS}`,
  description: `Line one\n\n  indented ${XSS} <a href="javascript:alert(3)">x</a>`,
  status: "in_progress",
  priority: "P2",
  component: "ui",
  proof_cmd: "cd ui && npx vitest run",
  status_note: "waiting on review",
  section: "in_progress",
  owner: "feature-runner",
  lease_expires_at: "2026-11-14T10:00:00+00:00",
  position: 1,
  version: 3,
  tags: ["ui", "a11y"],
  commits: [],
  notes: [],
  created_at: "2026-11-14T08:00:00+00:00",
  updated_at: "2026-11-14T09:00:00+00:00",
  completed_at: null,
};

const full: Task = {
  ...row,
  jira_issue_key: "SPEC-7",
  notes: [
    // L8: a gate's note posted by its caller (verified author + the gate's label).
    { author: "spec-keeper", author_label: "reviewer", body: `second ${XSS}`, created_at: "2026-11-14T09:30:00+00:00" },
    { author: null, body: "first", created_at: "2026-11-14T08:30:00+00:00" },
  ],
  commits: [{ sha: "abc1234def", repo: null, test_summary: "42 passed", created_at: "2026-11-14T09:40:00+00:00" }],
};

const epics: Epic[] = [
  { public_id: "e", key: "UI", title: "React/Vite dashboard", description: null, section: "in_progress", position: 0 },
];

type Props = Parameters<typeof TaskDetailModal>[0];

function render(over: Partial<Props> = {}) {
  return renderToStaticMarkup(
    <TaskDetailModal slug="spec-server" publicId={ID} summary={row} epics={epics} onClose={vi.fn()} {...over} />,
  );
}

function titleId(html: string): string {
  const match = html.match(/<dialog[^>]*aria-labelledby="([^"]+)"/);
  expect(match).not.toBeNull();
  return match![1];
}

describe("TaskDetailModal", () => {
  it("is a native dialog labelled by the task title", () => {
    const html = render();
    expect(html.startsWith("<dialog")).toBe(true);
    const id = titleId(html);
    expect(html).toMatch(new RegExp(`<h2[^>]*id="${id.replace(/[:]/g, "\\:")}"[^>]*>Modal `));
    expect(html).toContain(">Close</button>");
  });

  it("opens with the list row while the detail loads", () => {
    const html = render();
    expect(html).toContain("UI-42");
    expect(html).toContain(ID);
    expect(html).toContain("UI – React/Vite dashboard");
    expect(html).toContain("feature-runner");
    expect(html).toContain("2026-11-14 10:00 UTC");
    expect(html).toContain("ui, a11y");
    expect(html).toContain("Loading notes…");
    expect(html).toContain("Loading commits…");
    expect(html).toContain("Loading relations…");
    expect(html).toContain('aria-busy="true"');
  });

  it("still has a labelled heading when deep-linked with no list row", () => {
    const html = render({ summary: undefined });
    const id = titleId(html);
    expect(html).toContain(`id="${id}"`);
    expect(html).toContain("Loading task…");
  });

  it("renders every text field as escaped plain text, never markup", () => {
    const html = render({
      initialDetail: { status: "ready", value: full },
      initialRelations: { status: "ready", value: [] },
    });
    expect(html).not.toContain("<script");
    expect(html).not.toContain("<img");
    expect(html).not.toContain("<a ");
    expect(html).not.toContain('href="javascript');
    expect(html).toContain("&lt;img src=x onerror=alert(1)&gt;&lt;script&gt;");
    // Whitespace is preserved in the text node (CSS pre-wrap shows it).
    expect(html).toContain("Line one\n\n  indented");
  });

  it("shows notes oldest first, commits, relations, jira and the proof command", () => {
    const html = render({
      initialDetail: { status: "ready", value: full },
      initialRelations: {
        status: "ready",
        value: [{ direction: "outgoing", kind: "relates", task: "UI-1", created_at: "x" }],
      },
    });
    expect(html.indexOf(">first<")).toBeGreaterThan(0);
    expect(html.indexOf(">first<")).toBeLessThan(html.indexOf("second "));
    expect(html).toContain('task-detail__note-author"><bdi>—</bdi></span>');
    expect(html).toContain("<bdi>reviewer</bdi>");
    expect(html).toContain("(via <bdi>spec-keeper</bdi>)");
    expect(html).toContain('title="Verified poster: spec-keeper. Label &quot;reviewer&quot; is unverified."');
    expect(html).toContain("Notes<span class=\"task-detail__count\"> (2)</span>");
    expect(html).toContain("Relations<span class=\"task-detail__count\"> (1)</span>");
    expect(html).toContain("abc1234def");
    expect(html).toContain("42 passed");
    expect(html).toContain("Relates to UI-1");
    expect(html).toContain("SPEC-7");
    expect(html).toContain('<pre class="task-detail__code">cd ui &amp;&amp; npx vitest run</pre>');
    expect(html).not.toContain("Loading");
  });

  it("shows a readable error with a retry, keeping the list-row fields", () => {
    const html = render({
      initialDetail: { status: "error", message: "The request was blocked (HTTP 403)." },
      initialRelations: { status: "error", message: "x" },
    });
    expect(html).toContain('role="alert"');
    expect(html).toContain("The request was blocked (HTTP 403).");
    expect(html).toContain(">Retry</button>");
    expect(html).toContain("Notes unavailable.");
    expect(html).toContain("Relations unavailable: x");
    expect(html).toContain("feature-runner");
    expect(html).not.toContain("SyntaxError");
  });

  it("makes the scrolling body a focusable, labelled region", () => {
    const html = render();
    expect(html).toMatch(/class="task-detail__body" tabindex="0" role="region" aria-labelledby="[^"]+"/);
  });

  it("never uses inline styles", () => {
    const html = render({ initialDetail: { status: "ready", value: full } });
    expect(html).not.toContain("style=");
  });
});

describe("StatusTaskCard", () => {
  it("is a button that names the task and points focus-return at it", () => {
    const html = renderToStaticMarkup(<StatusTaskCard task={row} now={0} showStatus={false} onOpen={vi.fn()} />);
    expect(html).toContain('<button type="button" class="status-card__open"');
    expect(html).toContain('aria-haspopup="dialog"');
    expect(html).toContain(`data-task-open="${ID}"`);
    // Short name (key + title), with the badges/owner as the description.
    const labelled = html.match(/aria-labelledby="([^" ]+) ([^"]+)"/);
    expect(labelled).not.toBeNull();
    expect(html).toContain(`id="${labelled![1]}">UI-42<`);
    expect(html).toContain(`id="${labelled![2]}">Modal `);
    const described = html.match(/aria-describedby="([^"]+)"/);
    expect(html).toContain(`id="${described![1]}"`);
    expect(html).not.toContain("<p");
    expect(html).not.toContain("<script");
  });
});

describe("TaskDetailModal client (CLIENT-8)", () => {
  const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
  const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
  const names = {
    status: "ready" as const,
    byId: new Map([
      [ACME, { name: "Acme <b>Ltd</b>", archived: false }],
      [BOLT, { name: "Bolt GmbH", archived: true }],
    ]),
  };
  const clientRow = (html: string) => html.match(/<dt class="task-detail__label">Client<\/dt><dd[^>]*>(.*?)<\/dd>/)?.[1];

  it("shows no Client row for a project that uses no clients", () => {
    const html = render({ summary: { ...row, client_id: null, effective_client_id: null }, clientNames: { status: "idle" } });
    expect(html).not.toContain(">Client<");
    expect(render()).not.toContain(">Client<");
  });

  it("says 'No client' when the project uses clients but this task has none", () => {
    const html = render({ summary: { ...row, client_id: null, effective_client_id: null }, clientNames: names });
    expect(clientRow(html)).toBe("No client");
  });

  it("says a task override is set on this task, escaping the name", () => {
    const html = render({
      summary: { ...row, client_id: BOLT, effective_client_id: BOLT },
      project: { client_id: ACME },
      clientNames: names,
    });
    expect(clientRow(html)).toContain("Bolt GmbH (archived)");
    expect(clientRow(html)).toContain('<span class="task-detail__client-source">Set on this task</span>');
    expect(clientRow(html)).toContain('<span class="sr-only">, </span>');
  });

  it("names the epic an inherited client comes from", () => {
    const html = render({
      summary: { ...row, client_id: null, effective_client_id: ACME },
      epics: [{ ...epics[0], client_id: ACME, effective_client_id: ACME }],
      project: { client_id: null },
      clientNames: names,
    });
    expect(clientRow(html)).toContain("Acme &lt;b&gt;Ltd&lt;/b&gt;");
    expect(clientRow(html)).toContain("Inherited from epic UI");
    expect(html).not.toContain("<b>Ltd</b>");
  });

  it("says inherited from the project, and never prints the raw id", () => {
    const html = render({
      summary: { ...row, client_id: null, effective_client_id: ACME },
      project: { client_id: ACME },
      clientNames: { status: "error" },
    });
    expect(clientRow(html)).toContain("Client name unavailable");
    expect(clientRow(html)).toContain("Inherited from the project");
    expect(html).not.toContain(ACME);
  });

  it("puts no style attribute on the Client row (CSP style-src 'self')", () => {
    const html = render({ summary: { ...row, client_id: ACME, effective_client_id: ACME }, clientNames: names });
    expect(html).not.toMatch(/style=/);
  });
});

describe("TaskDetailModal client editing (BOARDUI-9)", () => {
  const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
  const names = { status: "ready" as const, byId: new Map([[ACME, { name: "Acme Ltd", archived: false }]]) };

  it("offers Change client only when the page passes clientEdit (a billing holder)", () => {
    const readOnly = render({ clientNames: names, project: { client_id: ACME } });
    expect(readOnly).toContain("Acme Ltd");
    expect(readOnly).not.toContain("Change client");
    const editable = render({ clientNames: names, project: { client_id: ACME }, clientEdit: { save: vi.fn() } });
    expect(editable).toContain('Change client<span class="sr-only"> for task UI-42</span>');
  });

  it("shows the Client row with No client and the editor for a billing holder even when nothing names a client", () => {
    const html = render({ clientNames: { status: "idle" }, project: { client_id: null }, clientEdit: { save: vi.fn() } });
    expect(html).toMatch(/<div class="task-detail__field task-detail__field--wide"><dt class="task-detail__label">Client<\/dt><dd class="task-detail__value">No client<div class="client-editor">/);
  });

  it("says why there is no Change button once the board has locked client editing", () => {
    const html = render({ clientNames: names, project: { client_id: ACME }, clientEdit: { save: vi.fn() }, clientEditLocked: true });
    expect(html).toContain("Billing access required to change clients.");
    expect(html).not.toContain("Change client");
  });
});

describe("TaskDetailModal edit mode (BOARDUI-12)", () => {
  const edit = { save: vi.fn(), billing: null, components: [], owners: [], takeOverHint: "To take it over, use Move to… on its card." };

  it("offers Edit beside Close once the full record is loaded, and only to a writer", () => {
    const loaded = render({ initialDetail: { status: "ready", value: full }, initialRelations: { status: "ready", value: [] }, edit });
    expect(loaded).toContain('<button type="button" class="task-detail__close">Edit<span class="sr-only"> task</span></button>');
    expect(loaded).toContain('<p class="task-detail__edit-status" role="status"></p>');
    const reader = render({ initialDetail: { status: "ready", value: full }, initialRelations: { status: "ready", value: [] } });
    expect(reader).not.toContain(">Edit<");
  });

  it("offers no Edit while only the list row is shown (its version may be older than the record)", () => {
    expect(render({ edit })).not.toContain(">Edit<");
  });
});
