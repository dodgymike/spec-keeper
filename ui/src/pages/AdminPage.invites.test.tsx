/** ACCESS-10: the invite form, the once-only result and the invites table (SSR, no jsdom). */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import type { Invite, InviteMint } from "../api/types";
import { emptyInviteForm, type InviteFormState } from "../lib/inviteForm";
import {
  clientContactPrompt,
  InviteCreated,
  InviteFields,
  InvitesTable,
  isClientContactRefusal,
  type InviteFieldsProps,
} from "./AdminPage";

function fields(over: Partial<InviteFieldsProps> = {}, form: Partial<InviteFormState> = {}) {
  const props: InviteFieldsProps = {
    isAdmin: true,
    form: { ...emptyInviteForm(over.isAdmin ?? true), ...form },
    scope: { status: "ready", slugs: ["alpha", "beta"] },
    clients: { status: "idle" },
    busy: false,
    problem: null,
    onChange: vi.fn(),
    onSubmit: vi.fn(),
    ...over,
  };
  return renderToStaticMarkup(<InviteFields {...props} />);
}

describe("InviteFields", () => {
  it("offers an admin every kind, as one labelled radio group", () => {
    const html = fields();
    expect(html).toContain("<legend");
    expect(html).toContain("What will they be able to do?");
    for (const label of ["Decide later", "Staff", "Manager", "Client contact"]) {
      expect(html).toContain(`>${label}<`);
    }
    expect((html.match(/type="radio"/g) ?? []).length).toBe(4);
  });

  it("offers a manager only staff and client contact", () => {
    const html = fields({ isAdmin: false });
    expect(html).toContain(">Staff<");
    expect(html).toContain(">Client contact<");
    expect(html).not.toContain(">Manager<");
    expect(html).not.toContain(">Decide later<");
    expect(html).not.toContain("Pre-approved");
  });

  it("asks staff for projects, as checkboxes", () => {
    const html = fields({}, { kind: "staff", projects: ["beta"] });
    expect(html).toContain("Projects they will work on");
    expect((html.match(/type="checkbox"/g) ?? []).length).toBe(2);
    expect(html).toMatch(/checked=""[^>]*\/><span>beta</);
    expect(html).toContain("an admin approves them; their access starts then");
  });

  it("tells a manager who manages nothing why there is nothing to pick", () => {
    const html = fields({ isAdmin: false, scope: { status: "ready", slugs: [] } }, { kind: "staff" });
    expect(html).toContain("You do not manage any projects.");
  });

  it("explains what a client contact will see, in plain words", () => {
    const html = fields(
      { clients: { status: "ready", clients: [
        { public_id: "c1", name: "Acme", currency: "GBP", archived_at: null },
        { public_id: "c2", name: "Gone Ltd", currency: "GBP", archived_at: "2026-01-01T00:00:00Z" },
      ] } },
      { kind: "client", clientProject: "alpha" },
    );
    expect(html).toContain("They see this client&#x27;s work on every project the client is on");
    expect(html).toContain(">Acme<");
    expect(html).not.toContain("Gone Ltd");                // archived clients are not offered
    expect(html).not.toMatch(/uuid|spec-clients|403|422|404/);
  });

  it("keeps the button focusable and says why only after a submit attempt", () => {
    const before = fields({ problem: "Pick at least one project." }, { kind: "staff" });
    expect(before).toMatch(/<button type="submit"[^>]*aria-disabled="true"/);
    expect(before).not.toMatch(/<button type="submit"[^>]*\sdisabled=""/);
    expect(before).not.toContain("Pick at least one project.");   // no error before trying
    const after = fields({ problem: "Pick at least one project.", showProblem: true }, { kind: "staff" });
    expect(after).toMatch(/id="invite-problem" role="alert">Pick at least one project\.</);
    expect(after).toContain('aria-describedby="invite-problem"');
    const busy = fields({ busy: true }, { kind: "plain" });
    expect(busy).toMatch(/<button type="submit"[^>]*disabled=""/);
  });

  it("says when a project has no clients to choose", () => {
    const html = fields(
      { clients: { status: "ready", clients: [
        { public_id: "c2", name: "Gone Ltd", currency: "GBP", archived_at: "2026-01-01T00:00:00Z" },
      ] } },
      { kind: "client", clientProject: "alpha" },
    );
    expect(html).toContain("No clients on this project.");
  });

  it("uses no inline styles (CSP style-src 'self')", () => {
    for (const kind of ["plain", "staff", "manager", "client"] as const) {
      expect(fields({}, { kind })).not.toContain("style=");
    }
  });
});

describe("InviteCreated", () => {
  const minted: InviteMint = {
    code: "kX9f", join_url: "https://spec.example/join?code=kX9f", code_hash: "3fa8",
    expires_at: 1, email_bound: true, approved: false, role: "staff", project_slugs: ["alpha"], client_id: null,
  };
  it("says what the invite gives and that the link is shown once and not emailed", () => {
    const html = renderToStaticMarkup(<InviteCreated minted={minted} copied={false} onCopy={vi.fn()} />);
    expect(html).toContain("Invite created: Staff on alpha.");
    expect(html).toContain("Shown once");
    expect(html).toContain("we do not email it");
    expect(html).toContain('role="status"');
    expect(html).toContain("Copy join link");
  });
});

describe("InvitesTable", () => {
  const inv = (over: Partial<Invite>): Invite => ({
    code_hash: "abcdef0123456789", status: "active", created_at: 1, expires_at: 1_800_000_000,
    email_bound: true, approved: false, awaiting_approval: false, approve_by: null,
    role: null, project_slugs: null, client_id: null, ...over,
  });
  it("shows what each invite gives, its stage and the deadline that matters", () => {
    const html = renderToStaticMarkup(
      <InvitesTable invites={[
        inv({ role: "client", client_id: "c1aaaaaa-0000" }),
        inv({ code_hash: "ffff", status: "used", awaiting_approval: true, approve_by: 1_900_000_000,
              role: "manager", project_slugs: ["alpha"] }),
      ]} />,
    );
    expect(html).toContain("Client contact (client c1aaaaaa)");
    expect(html).toContain("Manager on alpha");
    expect(html).toContain(">Not used<");
    expect(html).toContain(">Awaiting approval<");
    expect(html).toContain('data-status="in_progress">Awaiting approval');
    expect(html).toContain("Use by ");
    expect(html).toContain("Approve by ");
    expect(html).toContain('<th scope="col">Access</th>');
    expect(html).toContain("Their email only");
  });
});

describe("approve: the client-contact follow-up", () => {
  // The real ACCESS-8 approve 409 texts (app/blueprints/admin.py).
  const REFUSAL = "This user is a client contact; do not mark them human. Approve without 'human'.";
  const VOIDED = "This user's invite can no longer be applied: it was not approved in time. It has been cancelled, "
    + "and this request changed nothing else. Approve again to give plain access (or, for a client contact, "
    + "the client group with no client), or delete the user and send a new invite.";
  const VOIDED_CONTACT = "This user's invite can no longer be applied: the user is a client contact, so a staff "
    + "or manager invite cannot apply to them. It has been cancelled, and this request changed nothing else.";
  const PERM_GROUP = "This user already holds a permission group, so they cannot also be a client contact. Nothing was changed.";
  const GROUP_SENT = "This user is a client contact: they get the client group only. Approve without 'group'.";

  it("matches only the refusal that a retry without human resolves", () => {
    expect(isClientContactRefusal(new ApiError(409, REFUSAL, null))).toBe(true);
    for (const msg of [VOIDED, VOIDED_CONTACT, PERM_GROUP, GROUP_SENT, "The membership changed while this request was in flight."]) {
      expect(isClientContactRefusal(new ApiError(409, msg, null))).toBe(false);
    }
    expect(isClientContactRefusal(new ApiError(403, REFUSAL, null))).toBe(false);
    expect(isClientContactRefusal(new Error(REFUSAL))).toBe(false);
  });

  it("names the user in the prompt", () => {
    expect(clientContactPrompt("ana@acme.example")).toBe(
      'ana@acme.example signed up with a client invite. Use "Approve as client contact".');
  });
});
