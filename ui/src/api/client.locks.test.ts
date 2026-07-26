/**
 * Tests for the resource-lease client calls added in LOCK-9 (listLocks /
 * breakLock). Stubs global `fetch` (Cognito is unconfigured under vitest, so
 * `getToken` short-circuits to the dev-token path and makes no auth round-trip),
 * mirroring the fake-transport style of `client.agents.test.ts` — runs under the
 * default node env, no jsdom.
 *
 * The bulk of this file pins `lockResourcePath`/`lockItemPath`, which are a
 * SECURITY control, not formatting: a lease `resource` is chosen by whoever
 * acquired the lease, and `breakLock` interpolates it into the path of an
 * admin-credentialed DELETE. `buildUrl` resolves that path through `new URL()`,
 * which folds `.`/`..` segments away, so an unguarded name carrying enough `..`
 * could walk the request off `/locks/` and onto another route entirely. The
 * helpers are module-private, so they are driven through `breakLock` here.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import type { ResourceLock } from "./types";
import { breakLock, listLocks } from "./client";

/** `body` is the RAW response text so a 204 can be empty (`request` only
 *  `JSON.parse`s a non-empty body). */
function stubFetch(status: number, body: string) {
  const fn = vi.fn().mockResolvedValue({
    status,
    ok: status >= 200 && status < 300,
    text: () => Promise.resolve(body),
  } as unknown as Response);
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

/** The path of the single `fetch` call the stub recorded. */
function calledPath(fetchMock: ReturnType<typeof stubFetch>): string {
  return new URL(String(fetchMock.mock.calls[0][0])).pathname;
}

const LOCK: ResourceLock = {
  resource: "deploy:prod",
  holder: "deploy-coordinator",
  fence: 7,
  state: "active",
  acquired_at: "2026-07-26T10:00:00+00:00",
  expires_at: "2026-07-26T10:15:00+00:00",
  ttl_seconds: 900,
  released_at: null,
  note: "prod deploy wave",
};

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

describe("listLocks", () => {
  it("GETs the project's locks and returns them", async () => {
    const fetchMock = stubFetch(200, JSON.stringify([LOCK]));
    const out = await listLocks("demo");
    expect(out).toEqual([LOCK]);
    expect(calledPath(fetchMock)).toBe("/api/v1/projects/demo/locks");
    expect((fetchMock.mock.calls[0][1] as { method?: string }).method).toBe("GET");
  });

  it("passes include_expired through as a query param", async () => {
    const fetchMock = stubFetch(200, "[]");
    await listLocks("demo", { include_expired: true });
    // `buildUrl` stringifies with `String(value)`, so this is `true`, not `1`.
    expect(String(fetchMock.mock.calls[0][0])).toContain("include_expired=true");
  });

  it("narrows to one holder", async () => {
    const fetchMock = stubFetch(200, "[]");
    await listLocks("demo", { holder: "deploy-coordinator" });
    expect(String(fetchMock.mock.calls[0][0])).toContain("holder=deploy-coordinator");
  });
});

describe("breakLock", () => {
  it("DELETEs the lease and sends the reason as a query param", async () => {
    const fetchMock = stubFetch(204, "");
    await breakLock("demo", "deploy:prod", "holder wedged");
    const [url, opts] = fetchMock.mock.calls[0];
    expect((opts as { method?: string }).method).toBe("DELETE");
    // `:` is escaped by encodeURIComponent; the server percent-decodes the
    // `<path:resource>` segment back to `deploy:prod`.
    expect(new URL(String(url)).pathname).toBe("/api/v1/projects/demo/locks/deploy%3Aprod");
    expect(new URL(String(url)).searchParams.get("reason")).toBe("holder wedged");
  });

  it("omits the reason entirely when none is given", async () => {
    const fetchMock = stubFetch(204, "");
    await breakLock("demo", "deploy:prod");
    expect(String(fetchMock.mock.calls[0][0])).not.toContain("reason=");
  });

  it("keeps real slashes so the <path:resource> route still matches", async () => {
    // The server's LOCK_RESOURCE_PATTERN comment is explicit that these names
    // must round-trip: encoding the whole string would send `%2F` instead, which
    // proxies in front of the API normalise inconsistently.
    const cases: Array<[string, string]> = [
      ["worktree:/abs/path", "/api/v1/projects/demo/locks/worktree%3A/abs/path"],
      ["path:app/blueprints/tasks.py", "/api/v1/projects/demo/locks/path%3Aapp/blueprints/tasks.py"],
    ];
    for (const [resource, expected] of cases) {
      const fetchMock = stubFetch(204, "");
      await breakLock("demo", resource);
      expect(calledPath(fetchMock)).toBe(expected);
    }
  });

  it("escapes characters that could re-form a path separator or dot segment", async () => {
    const cases: Array<[string, string]> = [
      // A literal `%` becomes `%25`, so a stored `%2e%2e` cannot be decoded back
      // into `..` by the URL parser (which treats `%2e` as a dot when folding).
      ["%2e%2e", "/api/v1/projects/demo/locks/%252e%252e"],
      // `\` IS a path separator for special schemes in the WHATWG URL parser.
      ["a\\b", "/api/v1/projects/demo/locks/a%5Cb"],
    ];
    for (const [resource, expected] of cases) {
      const fetchMock = stubFetch(204, "");
      await breakLock("demo", resource);
      expect(calledPath(fetchMock)).toBe(expected);
    }
  });

  it("REFUSES a dot-segment resource without issuing any request", async () => {
    // Each of these would otherwise be folded away by `new URL()`, letting the
    // admin's DELETE escape `/locks/`. `..` and `.` are legal lease names
    // server-side (LOCK_RESOURCE_PATTERN bars only a LEADING slash), so this
    // guard is the only thing standing in the way.
    for (const resource of [".", "..", "...", "a/../x", "a/./x", "a/../../../../../../api/v1/admin/users/x"]) {
      const fetchMock = stubFetch(204, "");
      await expect(breakLock("demo", resource)).rejects.toMatchObject({ status: 0 });
      expect(fetchMock).not.toHaveBeenCalled();
    }
  });

  it("surfaces a server refusal (403) as an ApiError", async () => {
    stubFetch(403, JSON.stringify({ message: "Force-breaking a resource lease requires the platform admin group." }));
    await expect(breakLock("demo", "deploy:prod")).rejects.toMatchObject({ status: 403 });
  });
});
