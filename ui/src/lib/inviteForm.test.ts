/** ACCESS-10: the invite form's pure rules (kinds per sender, problems, the request body). */
import { describe, expect, it } from "vitest";

import type { Member } from "../api/types";
import {
  INVITE_MAX_PROJECTS,
  emptyInviteForm,
  inviteAccessLabel,
  inviteBody,
  inviteFormProblem,
  inviteKinds,
  managedSlugs,
  type InviteFormState,
} from "./inviteForm";

const form = (over: Partial<InviteFormState> = {}): InviteFormState => ({ ...emptyInviteForm(true), ...over });

describe("inviteKinds", () => {
  it("offers admins every kind, and managers only staff and client contact", () => {
    expect(inviteKinds(true).map((k) => k.id)).toEqual(["plain", "staff", "manager", "client"]);
    expect(inviteKinds(true)[0].label).toBe("Decide later");
    expect(inviteKinds(false).map((k) => k.id)).toEqual(["staff", "client"]);
  });

  it("explains each kind in plain words, with no group or API jargon", () => {
    for (const k of inviteKinds(true)) {
      expect(k.hint).not.toMatch(/spec-|group|sub\b|role|uuid|403|422/i);
    }
  });

  it("starts a manager on staff, and an admin on a plain invite", () => {
    expect(emptyInviteForm(false).kind).toBe("staff");
    expect(emptyInviteForm(true).kind).toBe("plain");
  });
});

describe("inviteFormProblem", () => {
  it("lets a plain invite go without an e-mail", () => {
    expect(inviteFormProblem(form())).toBeNull();
  });

  it("needs an e-mail for any invite that gives access", () => {
    expect(inviteFormProblem(form({ kind: "staff", projects: ["a"] }))).toMatch(/email/);
    expect(inviteFormProblem(form({ kind: "client", clientId: "c" , email: "  " }))).toMatch(/email/);
  });

  it("needs projects for staff and manager, capped", () => {
    expect(inviteFormProblem(form({ kind: "staff", email: "a@b.co" }))).toBe("Pick at least one project.");
    const many = Array.from({ length: INVITE_MAX_PROJECTS + 1 }, (_, i) => `p${i}`);
    expect(inviteFormProblem(form({ kind: "manager", email: "a@b.co", projects: many }))).toMatch(/at most 20/);
    expect(inviteFormProblem(form({ kind: "staff", email: "a@b.co", projects: ["a"] }))).toBeNull();
    // duplicates are counted once, as the body sends them once
    const dupes = Array.from({ length: INVITE_MAX_PROJECTS + 5 }, () => "same");
    expect(inviteFormProblem(form({ kind: "staff", email: "a@b.co", projects: dupes }))).toBeNull();
  });

  it("needs a client for a client contact", () => {
    expect(inviteFormProblem(form({ kind: "client", email: "a@b.co" }))).toBe("Choose their client.");
  });

  it("bounds the validity window to 1-90 days", () => {
    for (const ttl of ["0", "91", "1.5", "x"]) {
      expect(inviteFormProblem(form({ ttlDays: ttl }))).toMatch(/1 to 90/);
    }
    expect(inviteFormProblem(form({ ttlDays: "" }))).toBeNull();
  });
});

describe("inviteBody", () => {
  it("sends a plain invite as before", () => {
    expect(inviteBody(form({ email: " a@b.co ", ttlDays: "7", approved: true }))).toEqual({
      email: "a@b.co", ttl_days: 7, approved: true,
    });
  });

  it("sends staff with de-duplicated projects and never a client", () => {
    expect(inviteBody(form({ kind: "staff", email: "a@b.co", projects: ["x", "y", "x"], clientId: "c" }))).toEqual({
      email: "a@b.co", ttl_days: 14, role: "staff", project_slugs: ["x", "y"],
    });
  });

  it("sends a client contact with the client only", () => {
    expect(inviteBody(form({ kind: "client", email: "a@b.co", projects: ["x"], clientId: "c1" }))).toEqual({
      email: "a@b.co", ttl_days: 14, role: "client", client_id: "c1",
    });
  });
});

describe("managedSlugs", () => {
  const m = (sub: string, role: string): Member => ({
    project_slug: "", principal_sub: sub, principal_name: null, role, created_at: "",
  });
  it("is the projects where this person is a manager", () => {
    expect(managedSlugs({ b: [m("me", "manager")], a: [m("me", "manager")], c: [m("me", "staff")], d: null }, "me"))
      .toEqual(["a", "b"]);
    expect(managedSlugs({ a: [m("me", "manager")] }, undefined)).toEqual([]);
  });
});

describe("inviteAccessLabel", () => {
  it("describes what an invite gives", () => {
    expect(inviteAccessLabel({ role: null })).toBe("Decided at approval");
    expect(inviteAccessLabel({ role: "staff", project_slugs: ["a", "b"] })).toBe("Staff on a, b");
    expect(inviteAccessLabel({ role: "manager", project_slugs: ["a"] })).toBe("Manager on a");
    expect(inviteAccessLabel({ role: "client", client_id: "c1" }, () => "Acme")).toBe("Client contact for Acme");
    expect(inviteAccessLabel({ role: "client", client_id: "c1234567-aaaa" })).toBe("Client contact (client c1234567)");
    expect(inviteAccessLabel({ role: "client" })).toBe("Client contact");
  });
});
