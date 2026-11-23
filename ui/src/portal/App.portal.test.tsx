/**
 * PORTAL-4: App-level routing. A client session never mounts the staff shell
 * (no AppLayout, no staff nav, no timer), a staff session never mounts the
 * portal shell, and a signed-out portal URL gets the portal-branded sign-in.
 * SSR: effects (and so fetches and <Navigate>) do not run, so a redirect shows
 * as empty markup, and the routing decision itself is unit-tested in access.test.ts.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

const auth = vi.hoisted(() => ({
  status: "signed-in" as "signed-in" | "signed-out" | "disabled",
  groups: ["spec-clients"] as string[],
  pendingPasskeyOffer: false,
}));
vi.mock("../auth/AuthContext", () => ({
  useAuth: () => ({
    status: auth.status,
    user: auth.status === "signed-in" ? { email: "pat@client.example", sub: "sub-1", groups: auth.groups } : null,
    pendingPasskeyOffer: auth.pendingPasskeyOffer,
    signOut: () => Promise.resolve(),
  }),
}));

import App from "../App";

const render = (path: string) => renderToStaticMarkup(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
const STAFF_CHROME = /app-layout|>Boards<|>Coordination<|>Admin<|>My time<|>Reports<|Spec Server/;

afterEach(() => {
  auth.status = "signed-in";
  auth.groups = ["spec-clients"];
  auth.pendingPasskeyOffer = false;
});

describe("a client session", () => {
  it.each(["/", "/boards", "/projects/acme", "/admin", "/settings", "/time"])("renders nothing staff on %s", (path) => {
    expect(render(path)).toBe("");
  });

  it("gets the portal shell on /portal, with no staff chrome", () => {
    const html = render("/portal");
    expect(html).toContain('class="portal"');
    expect(html).toContain("Your projects");
    expect(html).toContain("pat@client.example");
    expect(html).toContain(">Sign out<");
    expect(html).not.toMatch(STAFF_CHROME);
  });

  it("is still a client when it also carries staff groups", () => {
    auth.groups = ["spec-admins", "spec-writers", "spec-clients"];
    expect(render("/admin")).toBe("");
    expect(render("/portal")).toContain('class="portal"');
  });

  it("gets the passkey offer inside the portal shell, not the staff one", () => {
    auth.pendingPasskeyOffer = true;
    const html = render("/portal");
    expect(html).toContain('class="portal"');
    expect(html).toContain("Add a passkey");
    expect(html).not.toMatch(STAFF_CHROME);
  });

  it("shows the single not-found state for an unknown portal URL", () => {
    const html = render("/portal/whatever/deep");
    expect(html).toContain("We can&#x27;t find that page");
    expect(html).not.toContain("whatever");
  });
});

describe("a staff session", () => {
  it("never mounts the portal shell on a portal URL", () => {
    auth.groups = ["spec-writers"];
    expect(render("/portal")).toBe("");
    expect(render("/portal/projects/acme")).toBe("");
  });

  it("keeps the staff dashboard with no portal chrome", () => {
    auth.groups = ["spec-writers"];
    const html = render("/boards");
    expect(html).toContain("app-layout");
    expect(html).not.toContain('class="portal"');
  });
});

describe("signed out", () => {
  it("gets the portal-branded sign-in on a portal URL", () => {
    auth.status = "signed-out";
    const html = render("/portal/projects/acme");
    expect(html).toContain('class="portal"');
    expect(html).toContain(">Client portal</h1>");
    expect(html).toContain("Sign in to see your projects.");
    expect(html).not.toMatch(/app-layout|>Boards</);
  });

  it("gets the staff sign-in elsewhere, unchanged", () => {
    auth.status = "signed-out";
    const html = render("/");
    expect(html).toContain(">Spec Server</h1>");
    expect(html).toContain("Sign in to view the dashboard.");
    expect(html).not.toContain('class="portal"');
  });
});

describe("PORTAL-5 billing route", () => {
  it("is a portal route (loading, not the not-found page)", () => {
    const html = render("/portal/projects/acme/billing");
    expect(html).toContain('class="portal"');
    expect(html).not.toContain("We can&#x27;t find that page");
  });
});
