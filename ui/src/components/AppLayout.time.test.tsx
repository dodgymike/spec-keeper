/**
 * TIME-7 nav: "My time" shows only to a signed-in user, is active on /time,
 * and /time renders the My time page. SSR, with the auth context mocked as
 * signed in (the BOARDUI-8 test covers the auth-off header).
 */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

const auth = vi.hoisted(() => ({ status: "signed-in" as "signed-in" | "disabled" }));
vi.mock("../auth/AuthContext", () => ({
  useAuth: () => ({
    status: auth.status,
    user: { email: "sam@example.com", sub: "sub-1", groups: ["spec-writers"] },
    pendingPasskeyOffer: false,
    signOut: () => Promise.resolve(),
  }),
}));

import App from "../App";
import { AppLayout } from "./AppLayout";

const render = (path: string, node = <AppLayout>x</AppLayout>) =>
  renderToStaticMarkup(<MemoryRouter initialEntries={[path]}>{node}</MemoryRouter>);

describe("My time nav", () => {
  it("is in the nav for a signed-in user, and active on /time", () => {
    expect(render("/")).toMatch(/<a[^>]*href="\/time"[^>]*>My time<\/a>/);
    const link = render("/time").match(/<a[^>]*href="\/time"[^>]*>My time<\/a>/)![0];
    expect(link).toContain("app-layout__link--active");
    expect(link).toContain('aria-current="page"');
  });

  it("is not shown when nobody is signed in", () => {
    auth.status = "disabled";
    try {
      expect(render("/")).not.toContain(">My time<");
    } finally {
      auth.status = "signed-in";
    }
  });

  it("/time renders the My time page", () => {
    expect(render("/time", <App />)).toMatch(/<h1 class="my-time__title"[^>]*>My time<\/h1>/);
  });
});

describe("Reports nav (BILLING-6)", () => {
  it("is in the nav for every signed-in person, billing or not, and active on /reports", () => {
    expect(render("/")).toMatch(/<a[^>]*href="\/reports"[^>]*>Reports<\/a>/);
    expect(render("/reports").match(/<a[^>]*href="\/reports"[^>]*>Reports<\/a>/)![0]).toContain("app-layout__link--active");
  });

  it("is not shown when nobody is signed in", () => {
    auth.status = "disabled";
    try {
      expect(render("/")).not.toContain(">Reports<");
    } finally {
      auth.status = "signed-in";
    }
  });

  it("the project page links to its report for a signed-in person, and not with sign-in off", () => {
    expect(render("/projects/lookhere", <App />)).toContain('href="/projects/lookhere/reports"');
    auth.status = "disabled";
    try {
      expect(render("/projects/lookhere", <App />)).not.toContain('href="/projects/lookhere/reports"');
    } finally {
      auth.status = "signed-in";
    }
  });

  it("/reports and /projects/:slug/reports render the reports page", () => {
    expect(render("/reports", <App />)).toMatch(/<h1 class="reports__title">Reports<\/h1>/);
    expect(render("/projects/lookhere/reports", <App />)).toMatch(/<h1 class="reports__title">Reports: lookhere<\/h1>/);
  });
});
