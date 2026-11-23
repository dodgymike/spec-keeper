/**
 * PORTAL-4: what each portal page renders in its loading, empty, error and
 * not-found states, and that nothing internal or HTML-shaped reaches the page.
 * SSR (renderToStaticMarkup), like the rest of the UI tests.
 */
import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

vi.mock("../auth/AuthContext", () => ({
  useAuth: () => ({ status: "signed-in", user: { groups: ["spec-clients"] }, pendingPasskeyOffer: false, signOut: vi.fn() }),
}));

import { toTask } from "./api";
import { LoadError, NotFound } from "./common";
import { statusLabel, relationLabel } from "./format";
import { Filters, ProjectView, TaskList } from "./PortalProjectPage";
import { ProjectsView } from "./PortalProjectsPage";
import { ApprovalSection, CommentForm, TaskView, approvalSummary } from "./PortalTaskPage";

const ID = "5749115e-8de1-464e-8a3a-01a062d546cf";
const OTHER = "0b1c2d3e-0000-4000-8000-000000000002";
const r = (node: ReactNode, path = "/portal") =>
  renderToStaticMarkup(<MemoryRouter initialEntries={[path]}>{node}</MemoryRouter>);

describe("projects page", () => {
  it("loading, error, empty and list states", () => {
    expect(r(<ProjectsView state={{ phase: "loading" }} onRetry={vi.fn()} />)).toContain("Loading your projects…");
    const err = r(<ProjectsView state={{ phase: "error" }} onRetry={vi.fn()} />);
    expect(err).toContain("We couldn&#x27;t load your projects.");
    expect(err).toContain('role="alert"');
    expect(err).toContain(">Try again</button>");
    const empty = r(<ProjectsView state={{ phase: "ready", data: [] }} onRetry={vi.fn()} />);
    expect(empty).toContain("No projects yet");
    expect(empty).toContain("When we share a project with you, it will appear here.");
    const list = r(
      <ProjectsView
        state={{ phase: "ready", data: [{ slug: "acme-site", name: "<b>Acme</b> site", description: "New site" }] }}
        onRetry={vi.fn()}
      />,
    );
    expect(list).toContain('href="/portal/projects/acme-site"');
    expect(list).toContain("&lt;b&gt;Acme&lt;/b&gt; site");
    expect(list).not.toContain("<b>Acme");
  });

  it("not found is the shared state", () => {
    expect(r(<ProjectsView state={{ phase: "not-found" }} onRetry={vi.fn()} />)).toBe(r(<NotFound />));
  });
});

describe("not found", () => {
  it("is one fixed message with a way back, and no detail", () => {
    const html = r(<NotFound />, `/portal/projects/acme/tasks/${ID}`);
    expect(html).toContain("We can&#x27;t find that page");
    expect(html).toContain("may not be shared with you");
    expect(html).toContain('href="/portal"');
    expect(html).not.toContain(ID);
    expect(html).not.toContain("acme");
    expect(html).not.toMatch(/404|forbidden|denied|exist/i);
  });
});

describe("project page", () => {
  it("shows the project and starts loading its work", () => {
    const html = r(
      <ProjectView project={{ slug: "acme", name: "Acme site", description: "The new site" }} epics={[]} />,
      "/portal/projects/acme",
    );
    expect(html).toContain(">Acme site</h1>");
    expect(html).toContain('aria-label="Breadcrumb"');
    expect(html).toContain("Loading work…");
    expect(html).not.toContain("Workstream"); // no epics, no workstream filter
  });

  it("task rows link by lowercase public id and never show keys", () => {
    const html = r(
      <TaskList
        slug="acme"
        rows={[
          { public_id: ID, title: "Hero image", status: "in_progress", epic_key: "WEB", status_entered_at: null, updated_at: "2026-11-20T00:00:00Z", completed_at: null },
          { public_id: OTHER, title: "Logo", status: "weird_new_status", epic_key: null, status_entered_at: null, updated_at: null, completed_at: "2026-11-19T00:00:00Z" },
        ]}
        epicTitle={(k) => (k === "WEB" ? "Website" : null)}
      />,
    );
    expect(html).toContain(`href="/portal/projects/acme/tasks/${ID}"`);
    expect(html).toContain(">In progress<");
    expect(html).toContain(">Weird new status<");
    expect(html).toContain(">Website<");
    expect(html).toContain("Finished ");
    expect(html).not.toContain(">WEB<");
    expect(html).not.toContain("weird_new_status<");
  });

  it("filters are labelled, list every status in client words, and offer a clear", () => {
    const html = r(
      <Filters query={{ status: "blocked", q: "hero" }} epics={[{ key: "WEB", title: "Website", description: null }]} onChange={vi.fn()} />,
    );
    for (const id of ["portal-q", "portal-status", "portal-epic"]) expect(html).toContain(`for="${id}"`);
    expect(html).toContain('role="search"');
    expect(html).toContain(">On hold</option>");
    expect(html).toContain(">Website</option>");
    expect(html).toContain("Clear filters");
    expect(html).not.toMatch(/>(todo|in_progress|blocked)</);
  });
});

describe("task page", () => {
  const task = toTask({
    public_id: ID,
    title: "Hero image",
    description: "Line one\n<script>alert(1)</script>",
    status: "in_progress",
    status_entered_at: "2026-11-20T10:00:00Z",
    epic_key: "WEB",
    owner: "feature-runner",
    notes: [
      { body: "From the team", created_at: "2026-11-20T11:00:00Z", from_you: false },
      { body: "From me", created_at: "2026-11-20T12:00:00Z", from_you: true },
      { body: "Unknown author", created_at: null, author: "Jane Staff" },
    ],
    created_at: "2026-11-19T00:00:00Z",
    updated_at: "2026-11-20T00:00:00Z",
    completed_at: null,
  })!;
  const data = { task, project: { slug: "acme", name: "Acme site", description: null }, epics: [{ key: "WEB", title: "Website", description: null }] };

  it("renders the work, its conversation and the sign-off, as text", () => {
    const html = r(<TaskView slug="acme" data={data} relations={{ phase: "loading" }} history={{ phase: "loading" }} />);
    expect(html).toContain(">Hero image</h1>");
    expect(html).toContain(`<code class="portal__ref">${ID}</code>`);
    expect(html).toContain(">Website</dd>");
    expect(html).toContain("&lt;script&gt;");
    expect(html).not.toContain("<script>");
    expect(html).toContain("<strong>The team</strong>");
    expect(html).toContain("<strong>You</strong>");
    expect(html).toContain("Unknown author");
    expect(html).not.toMatch(/feature-runner|Jane Staff|WEB</);
    expect(html).toContain(">Sign-off</h2>");
    // The sign-off form waits for the earlier-sign-off check (see "sign-off" below).
    expect(html).toContain("Checking for an earlier sign-off…");
    expect(html).toContain('for="portal-comment"');
    expect(html).toContain("Loading progress…");
  });

  it("history and links: empty, failed and ready", () => {
    const failed = r(<TaskView slug="acme" data={data} relations={{ phase: "error" }} history={{ phase: "not-found" }} />);
    expect(failed).toContain("Progress history isn&#x27;t available right now.");
    expect(failed).not.toContain("Linked work");
    const ready = r(
      <TaskView
        slug="acme"
        data={data}
        relations={{ phase: "ready", data: [{ direction: "incoming", kind: "blocks", task_id: OTHER, created_at: null }] }}
        history={{ phase: "ready", data: [{ status: "todo", entered_at: "2026-11-19T00:00:00Z", left_at: "2026-11-20T00:00:00Z" }] }}
      />,
    );
    expect(ready).toContain("Linked work");
    expect(ready).toContain(">Waiting on</span>");
    expect(ready).toContain(`href="/portal/projects/acme/tasks/${OTHER}">View<span class="sr-only"> linked work 1</span></a>`);
    expect(ready).toContain(`<code class="portal__ref portal__quiet">${OTHER}</code>`);
    expect(ready).toContain(">Not started</span>");
    const empty = r(<TaskView slug="acme" data={data} relations={{ phase: "ready", data: [] }} history={{ phase: "ready", data: [] }} />);
    expect(empty).toContain("No earlier changes yet.");
  });

  it("an empty conversation invites a message; the send button starts disabled", () => {
    const html = r(<TaskView slug="acme" data={{ ...data, task: { ...task, notes: [] } }} relations={{ phase: "loading" }} history={{ phase: "loading" }} />);
    expect(html).toContain("No messages yet.");
    expect(r(<CommentForm slug="acme" publicId={ID} onSent={vi.fn()} />)).toMatch(/<button type="submit"[^>]*disabled=""/);
    expect(r(<ApprovalSection slug="acme" publicId={ID} initial={{ phase: "ready", approval: null, fresh: false }} />)).toContain("Happy with this?");
  });
});

describe("words", () => {
  it("statuses and relations read as plain language", () => {
    expect(statusLabel("blocked")).toBe("On hold");
    expect(statusLabel(null)).toBe("Status not set");
    expect(relationLabel({ direction: "outgoing", kind: "blocks" })).toBe("Needed before");
    expect(relationLabel({ direction: "incoming", kind: "supersedes" })).toBe("Replaced by");
    expect(relationLabel({ direction: "incoming", kind: "mystery" })).toBe("Related");
  });
});

describe("sign-off", () => {
  it("is shown on work in every status the client can see (the server accepts any)", () => {
    const base = toTask({ public_id: ID, title: "T", status: "todo" })!;
    for (const status of ["todo", "in_progress", "blocked", "deferred", "done", "superseded", "cancelled", "mystery"]) {
      const html = r(<TaskView slug="acme" data={{ task: { ...base, status }, project: null, epics: [] }} relations={{ phase: "loading" }} history={{ phase: "loading" }} />);
      expect(html).toContain(">Sign-off</h2>");
    }
  });

  it("checks for an earlier sign-off first, and shows nothing to act on until it knows", () => {
    const html = r(<ApprovalSection slug="acme" publicId={ID} />);
    expect(html).toContain("Checking for an earlier sign-off…");
    expect(html).not.toMatch(/<textarea|Approve<\/button>|Sign off again/);
  });

  it("no earlier sign-off: the form", () => {
    const html = r(<ApprovalSection slug="acme" publicId={ID} initial={{ phase: "ready", approval: null, fresh: false }} />);
    expect(html).toContain("Note for the team (optional when approving)");
    expect(html).toContain(">Approve</button>");
    expect(html).not.toMatch(/Sign off again|Cancel/);
  });

  it("an earlier sign-off survives a reload: it is stated, with Sign off again, and no form", () => {
    const html = r(
      <ApprovalSection slug="acme" publicId={ID} initial={{ phase: "ready", approval: { decision: "approve", created_at: null, from_you: true }, fresh: false }} />,
    );
    expect(html).toContain("You approved this work.");
    expect(html).toContain(">Sign off again</button>");
    expect(html).not.toMatch(/<textarea|portal__success/);
    // Not a live region: an earlier sign-off is page content, not an announcement on every load.
    expect(html).not.toMatch(/role="status"[^>]*>You approved/);
  });

  it("after a colleague's sign-off the button adds yours, it does not say again", () => {
    const html = r(
      <ApprovalSection slug="acme" publicId={ID} initial={{ phase: "ready", approval: { decision: "approve", created_at: null, from_you: false }, fresh: false }} />,
    );
    expect(html).toContain("A colleague approved this work.");
    expect(html).toContain(">Add your sign-off</button>");
    expect(html).not.toContain("Sign off again");
  });

  it("cancelled or replaced work: the latest sign-off is shown, no new one is offered", () => {
    const prior = { phase: "ready" as const, approval: { decision: "approve" as const, created_at: null, from_you: true }, fresh: false };
    const cancelled = r(<ApprovalSection slug="acme" publicId={ID} status="cancelled" initial={prior} />);
    expect(cancelled).toContain("You approved this work.");
    expect(cancelled).toContain("This work was cancelled, so there&#x27;s nothing to sign off.");
    expect(cancelled).not.toMatch(/<textarea|Sign off again|Add your sign-off|Approve<\/button>/);
    const replaced = r(<ApprovalSection slug="acme" publicId={ID} status="superseded" initial={{ phase: "ready", approval: null, fresh: false }} />);
    expect(replaced).toContain("This work was replaced. You can sign off on the work that replaced it.");
    expect(replaced).not.toMatch(/<textarea|Approve<\/button>/);
    for (const status of ["todo", "deferred", "done", "mystery", "constructor", "toString", "__proto__", "hasOwnProperty"]) {
      expect(r(<ApprovalSection slug="acme" publicId={ID} status={status} initial={{ phase: "ready", approval: null, fresh: false }} />)).toContain("<textarea");
    }
  });

  it("a fresh sign-off thanks the client", () => {
    const html = r(
      <ApprovalSection slug="acme" publicId={ID} initial={{ phase: "ready", approval: { decision: "request_changes", created_at: null, from_you: true }, fresh: true }} />,
    );
    expect(html).toContain("Thank you. You asked for changes. We&#x27;ll be in touch.");
    expect(html).toContain('class="portal__success"');
  });

  it("an unreadable history still lets the client sign off", () => {
    const html = r(<ApprovalSection slug="acme" publicId={ID} initial={{ phase: "error" }} />);
    expect(html).toContain('role="status">We couldn&#x27;t check whether this has already been signed off.</p>');
    expect(html).toContain(">Approve</button>");
  });

  it("says whose decision it was only as you or a colleague, never who", () => {
    const at = "2026-11-21T10:00:00Z";
    expect(approvalSummary({ decision: "approve", created_at: null, from_you: true })).toBe("You approved this work.");
    expect(approvalSummary({ decision: "request_changes", created_at: null, from_you: true })).toBe("You asked for changes.");
    expect(approvalSummary({ decision: "approve", created_at: null, from_you: false })).toBe("A colleague approved this work.");
    expect(approvalSummary({ decision: "request_changes", created_at: null, from_you: false })).toBe("A colleague asked for changes.");
    expect(approvalSummary({ decision: "approve", created_at: null })).toBe("This work was approved.");
    expect(approvalSummary({ decision: "request_changes", created_at: at, from_you: false })).toMatch(/^A colleague asked for changes on .*2026.*\.$/);
  });
});

describe("page-level load error", () => {
  it("is the page's heading when the whole page failed, an alert otherwise", () => {
    const page = r(<LoadError what="this work" onRetry={vi.fn()} page />);
    expect(page).toMatch(/<h1 class="portal__title" tabindex="-1">We couldn&#x27;t load this work\.<\/h1>/);
    expect(page).not.toContain('role="alert"');
    const inline = r(<LoadError what="the work on this project" onRetry={vi.fn()} />);
    expect(inline).toContain('role="alert"');
    expect(inline).not.toContain("<h1");
  });
});
