/**
 * ACCESS-10: the admin UI's invite form, as pure functions (rendering lives in
 * `pages/AdminPage.tsx`). Mirrors the ACCESS-8 rules in `app/schemas.py`
 * `InviteIn` and `app/blueprints/admin.py` `_authorize_role_invite`:
 *
 * - a plain invite (no role) is admin-only;
 * - `staff`: one or more projects (at most {@link INVITE_MAX_PROJECTS}) the
 *   sender may add staff to: any project for an admin, a managed one otherwise;
 * - `manager`: an admin who is also a billing grantor (the server decides);
 * - `client`: one client, which the sender must hold billing on EVERY project
 *   of (the server decides; its refusal is a plain "Client not found.").
 *
 * A role needs an e-mail. Everything here is a convenience: the server checks
 * every rule again, and its message is what the form shows on a refusal.
 */
import type { InviteIn, Member } from "../api/types";

export const INVITE_MAX_PROJECTS = 20;
export const INVITE_MAX_TTL_DAYS = 90;

export type InviteKind = "plain" | "staff" | "manager" | "client";

export interface InviteFormState {
  kind: InviteKind;
  email: string;
  ttlDays: string;
  approved: boolean;
  /** staff / manager: the projects to grant. */
  projects: string[];
  /** client: the project whose attached clients are offered. */
  clientProject: string;
  /** client: the chosen client's public id. */
  clientId: string;
}

export function emptyInviteForm(isAdmin: boolean): InviteFormState {
  return {
    kind: isAdmin ? "plain" : "staff",
    email: "",
    ttlDays: "14",
    approved: false,
    projects: [],
    clientProject: "",
    clientId: "",
  };
}

export interface InviteKindOption {
  id: InviteKind;
  label: string;
  hint: string;
}

/** The kinds this sender may pick. Managers never see plain or manager. */
export function inviteKinds(isAdmin: boolean): InviteKindOption[] {
  const all: InviteKindOption[] = [
    {
      id: "plain",
      label: "Decide later",
      hint: "They sign up; you choose their access when you approve them.",
    },
    {
      id: "staff",
      label: "Staff",
      hint: "Works on the projects you pick. Sees and moves work; no rates or billing.",
    },
    {
      id: "manager",
      label: "Manager",
      hint: "Runs the projects you pick, including rates and billing. Only admins allowed to grant billing can send this.",
    },
    {
      id: "client",
      label: "Client contact",
      hint: "Someone at the client. Sees only that client's work.",
    },
  ];
  return isAdmin ? all : all.filter((k) => k.id === "staff" || k.id === "client");
}

/** Plain-language reason the form cannot be sent yet, or null when it can. */
export function inviteFormProblem(state: InviteFormState): string | null {
  const email = state.email.trim();
  if (state.kind !== "plain" && email === "") {
    return "Enter their email. Only that address can use the invite.";
  }
  const ttl = state.ttlDays.trim();
  if (ttl !== "") {
    const n = Number(ttl);
    if (!Number.isInteger(n) || n < 1 || n > INVITE_MAX_TTL_DAYS) {
      return `Days to accept: 1 to ${INVITE_MAX_TTL_DAYS}.`;
    }
  }
  if (state.kind === "staff" || state.kind === "manager") {
    const unique = new Set(state.projects).size;
    if (unique === 0) return "Pick at least one project.";
    if (unique > INVITE_MAX_PROJECTS) {
      return `Pick at most ${INVITE_MAX_PROJECTS} projects. Send another invite for the rest.`;
    }
  }
  if (state.kind === "client" && state.clientId === "") {
    return "Choose their client.";
  }
  return null;
}

/** The request body for `POST /admin/invites`. Call only when there is no problem. */
export function inviteBody(state: InviteFormState): InviteIn {
  const email = state.email.trim();
  const ttl = state.ttlDays.trim();
  const body: InviteIn = {
    email: email === "" ? undefined : email,
    ttl_days: ttl === "" ? undefined : Number(ttl),
  };
  // `approved` only means something on a plain invite; with a role the role
  // decides the access (the server refuses approved: true with a role).
  if (state.kind === "plain") body.approved = state.approved;
  if (state.kind === "staff" || state.kind === "manager") {
    body.role = state.kind;
    body.project_slugs = [...new Set(state.projects)];
  } else if (state.kind === "client") {
    body.role = "client";
    body.client_id = state.clientId;
  }
  return body;
}

/** Slugs where `sub` is a `manager` member, from per-project member lists. */
export function managedSlugs(membersBySlug: Record<string, Member[] | null>, sub: string | undefined): string[] {
  if (!sub) return [];
  return Object.entries(membersBySlug)
    .filter(([, members]) => (members ?? []).some((m) => m.principal_sub === sub && m.role === "manager"))
    .map(([slug]) => slug)
    .sort();
}

/** One line describing what an invite grants, for the invites table. */
export function inviteAccessLabel(invite: {
  role?: string | null;
  project_slugs?: string[] | null;
  client_id?: string | null;
}, clientName?: (id: string) => string | undefined): string {
  if (!invite.role) return "Decided at approval";
  if (invite.role === "client") {
    const name = invite.client_id ? clientName?.(invite.client_id) : undefined;
    if (name) return `Client contact for ${name}`;
    return invite.client_id ? `Client contact (client ${invite.client_id.slice(0, 8)})` : "Client contact";
  }
  const label = invite.role === "manager" ? "Manager" : "Staff";
  const slugs = invite.project_slugs ?? [];
  return slugs.length ? `${label} on ${slugs.join(", ")}` : label;
}

/** Where an invite is: still to be used, or used and waiting for an admin to approve. */
export function inviteStage(invite: { status: string; awaiting_approval?: boolean }): "open" | "awaiting" {
  return invite.awaiting_approval ? "awaiting" : "open";
}
