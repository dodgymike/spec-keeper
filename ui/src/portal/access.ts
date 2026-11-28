/**
 * PORTAL-4: who gets the client portal, and who gets the staff dashboard.
 *
 * COSMETIC, like every group check in this SPA: it reads `cognito:groups` from
 * the decoded (unverified) ID token to choose which UI to load. The server is
 * the boundary. A `spec-clients` token is confined to the portal allow-list and
 * gets a 404 on every staff route (`app/helpers.py` `CLIENT_ALLOWED_ENDPOINTS`),
 * so a tampered group list buys nothing but a page of 404s.
 *
 * The rule mirrors the server's `caller_is_client()`: a token in the client
 * group is a client even if it also carries a staff group. On doubt, treat the
 * caller as a client and show less.
 */
import type { AuthStatus, AuthUser } from "../auth/session";

/**
 * The Cognito group that marks an external client. Overridable via
 * `VITE_CLIENT_GROUP` to match a server that set `AUTH_GROUP_CLIENT`; defaults
 * to `spec-clients`, as the server does.
 */
export function clientGroup(): string {
  const value = import.meta.env.VITE_CLIENT_GROUP;
  return value && value.trim() !== "" ? value.trim() : "spec-clients";
}

/** True when `user` is in the client group, whatever other groups it has. */
export function isClientUser(user: AuthUser | null): boolean {
  return Boolean(user && user.groups.includes(clientGroup()));
}

/** True for `/portal` and anything below it (not `/portalx`). */
export function isPortalPath(pathname: string): boolean {
  return pathname === "/portal" || pathname.startsWith("/portal/");
}

/**
 * Which shell `App` renders.
 * - `portal`: the client portal (its own layout and routes, portal API only).
 * - `to-portal`: a client on a staff URL; redirect to `/portal`, render nothing staff.
 * - `staff`: the staff dashboard (`AppLayout` and the staff routes).
 * - `to-staff`: a staff session on a portal URL; redirect to `/`.
 * - `restoring`: the boot session restore is in flight, so we do not yet know
 *   who this is. Render a neutral splash: no redirect, no sign-in screen, no routes.
 *
 * Signed out, a portal URL keeps the portal shell, so the sign-in screen a
 * client sees carries the portal's look and copy. With auth disabled (local
 * dev only: production always configures Cognito) the portal is reachable on
 * its own URLs so it can be developed against a local or mock server.
 */
export type Shell = "portal" | "to-portal" | "staff" | "to-staff" | "restoring";

export function chooseShell(status: AuthStatus, user: AuthUser | null, pathname: string): Shell {
  if (status === "restoring") return "restoring";
  const portalPath = isPortalPath(pathname);
  if (status === "signed-in") {
    if (isClientUser(user)) return portalPath ? "portal" : "to-portal";
    return portalPath ? "to-staff" : "staff";
  }
  return portalPath ? "portal" : "staff";
}

/** The portal's name in its header and sign-in screen (`VITE_PORTAL_BRAND`). */
export function portalBrand(): string {
  const value = import.meta.env.VITE_PORTAL_BRAND;
  return value && value.trim() !== "" ? value.trim() : "Client portal";
}
