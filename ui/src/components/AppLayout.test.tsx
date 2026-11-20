/**
 * BOARDUI-8: the header nav shows "Boards", it is the active entry on the
 * picker (`/boards`) and on a project's board (`/boards/<slug>`), and both
 * routes resolve to the Boards pages. SSR-only (renderToStaticMarkup, no
 * jsdom), like the other UI tests. With Cognito unconfigured the auth status
 * is "disabled", so the app renders its routes without a sign-in screen.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import App from "../App";
import { AuthProvider } from "../auth/AuthContext";
import { AppLayout } from "./AppLayout";

function renderAt(path: string, children = <p>page</p>) {
  return renderToStaticMarkup(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <AppLayout>{children}</AppLayout>
      </AuthProvider>
    </MemoryRouter>,
  );
}

function boardsLink(html: string): string {
  const match = html.match(/<a[^>]*href="\/boards"[^>]*>Boards<\/a>/);
  expect(match, "a Boards link to /boards in the header nav").not.toBeNull();
  return match![0];
}

describe("AppLayout nav: Boards", () => {
  it("links to /boards from the header nav, between Projects and Coordination", () => {
    const html = renderAt("/");
    const nav = html.match(/<nav class="app-layout__nav">.*?<\/nav>/)![0];
    const order = ["Projects", "Boards", "Coordination"].map((label) => nav.indexOf(`>${label}</a>`));
    expect(order.every((i) => i >= 0)).toBe(true);
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect(boardsLink(html)).not.toContain("app-layout__link--active");
  });

  it("is the active entry on the picker and on a project's board", () => {
    for (const path of ["/boards", "/boards/alpha"]) {
      const link = boardsLink(renderAt(path));
      expect(link).toContain("app-layout__link--active");
      expect(link).toContain('aria-current="page"');
    }
  });

  it("does not mark Projects active on a board", () => {
    // Pull out the whole Projects tag so the check holds in any attribute order.
    const projects = renderAt("/boards/alpha").match(/<a[^>]*>Projects<\/a>/);
    expect(projects, "a Projects link in the header nav").not.toBeNull();
    expect(projects![0]).not.toContain("app-layout__link--active");
    expect(projects![0]).not.toContain("aria-current");
  });
});

describe("App routes: Boards", () => {
  function renderApp(path: string) {
    return renderToStaticMarkup(
      <MemoryRouter initialEntries={[path]}>
        <AuthProvider>
          <App />
        </AuthProvider>
      </MemoryRouter>,
    );
  }

  it("/boards renders the project picker", () => {
    expect(renderApp("/boards")).toContain("boards-page");
  });

  it("/boards/:slug renders that project's board with a way back to the picker", () => {
    const html = renderApp("/boards/alpha");
    expect(html).toContain("boards-page");
    expect(html).toMatch(/<a[^>]*href="\/boards"[^>]*>(?:&larr;|←) All boards<\/a>/);
  });
});
