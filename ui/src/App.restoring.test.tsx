/**
 * HUMANAUTH: while a stored session is being restored (`status === "restoring"`)
 * the app shows a neutral splash. Never the sign-in screen, never a redirect
 * (under SSR a <Navigate> renders as EMPTY markup, so non-empty markup is the
 * proof of no redirect), never any routes.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

vi.mock("./auth/AuthContext", () => ({
  useAuth: () => ({
    status: "restoring",
    user: null,
    pendingPasskeyOffer: false,
    signOut: () => Promise.resolve(),
  }),
}));
vi.mock("./auth/session", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./auth/session")>();
  return { ...actual, getState: () => ({ status: "restoring", user: null, pendingPasskeyOffer: false }) };
});

import App from "./App";
import { LoginPage } from "./pages/LoginPage";
import { PortalApp } from "./portal/PortalApp";

const render = (path: string) => renderToStaticMarkup(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
const LOGIN = /Sign in|login__title|Spec Server|Client portal|<form|<input|<button/;

describe("status restoring", () => {
  it.each(["/", "/projects/x", "/portal", "/portal/projects/x"])("%s shows only the splash", (path) => {
    const html = render(path);
    expect(html).not.toBe("");
    expect(html).toContain("Restoring your session");
    expect(html).toContain('role="status"');
    expect(html).not.toMatch(LOGIN);
    expect(html).not.toMatch(/app-layout|class="portal"/);
  });

  it("PortalApp renders the splash, not the portal sign-in", () => {
    const html = renderToStaticMarkup(
      <MemoryRouter initialEntries={["/portal"]}><PortalApp passkeyOffer={null} /></MemoryRouter>,
    );
    expect(html).toContain("Restoring your session");
    expect(html).not.toMatch(/Sign in|<form|<input/);
  });

  it("LoginPage itself falls back to the splash", () => {
    const html = renderToStaticMarkup(<LoginPage />);
    expect(html).toContain("Restoring your session");
    expect(html).not.toMatch(/Sign in|<form|<input/);
  });
});
