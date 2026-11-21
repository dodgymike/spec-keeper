/**
 * CLIENT-8: client names come only from the per-project list (read
 * permission), never the global admin list, with `cache: "no-store"`.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => true),
  getAccessToken: vi.fn(() => Promise.resolve("tok-1")),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { loadClientNames } from "./clients";

function stubFetch(status: number, body: string) {
  const fn = vi.fn().mockResolvedValue({
    status,
    ok: status >= 200 && status < 300,
    text: () => Promise.resolve(body),
    headers: new Headers({ "Content-Type": "application/json" }),
  } as unknown as Response);
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

afterEach(() => vi.restoreAllMocks());

describe("loadClientNames", () => {
  it("maps the project's attached clients by id, marking archived ones", async () => {
    const fetch = stubFetch(
      200,
      JSON.stringify([
        { public_id: "c1", name: "Acme Ltd", currency: "GBP", archived_at: null },
        { public_id: "c2", name: "Bolt GmbH", currency: "EUR", archived_at: "2026-11-20T00:00:00Z" },
        { public_id: 3, name: "malformed" },
      ]),
    );
    const names = await loadClientNames("lookhere");
    expect([...names.entries()]).toEqual([
      ["c1", { name: "Acme Ltd", archived: false }],
      ["c2", { name: "Bolt GmbH", archived: true }],
    ]);
    expect(fetch).toHaveBeenCalledTimes(1);
    const [url, init] = fetch.mock.calls[0] as [string, RequestInit];
    expect(new URL(url).pathname).toBe("/api/v1/projects/lookhere/clients");
    expect(init.cache).toBe("no-store");
  });

  it("rejects on a denial, so the page shows 'Client name unavailable'", async () => {
    stubFetch(404, JSON.stringify({ message: "Project 'lookhere' not found." }));
    await expect(loadClientNames("lookhere")).rejects.toBeTruthy();
  });
});
