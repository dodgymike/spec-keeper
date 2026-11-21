/** BOARDUI-13: epic writes. Create POSTs; an edit re-reads first and writes nothing when what it would change moved. */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => true),
  getAccessToken: vi.fn(() => Promise.resolve("tok-1")),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { EpicStaleError, createEpic, updateEpic } from "./epicsWrite";
import type { Epic } from "./types";

const seen: Epic = { public_id: "e1", key: "BRAND", title: "Brand", description: "A.", section: "backlog", position: 0 };
function stubFetch(...replies: Array<[number, unknown]>) {
  const fn = vi.fn();
  for (const [status, body] of replies) {
    fn.mockResolvedValueOnce({ status, ok: status < 300, text: () => Promise.resolve(JSON.stringify(body)), headers: new Headers() } as unknown as Response);
  }
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}
const call = (fn: ReturnType<typeof vi.fn>, i: number) => {
  const [url, init] = fn.mock.calls[i] as [string, RequestInit];
  return { path: new URL(url).pathname, method: init.method ?? "GET", headers: (init.headers ?? {}) as Record<string, string>, body: init.body };
};
afterEach(() => vi.clearAllMocks());

describe("createEpic", () => {
  it("POSTs to the epics collection, no If-Match", async () => {
    const fn = stubFetch([201, seen]);
    await createEpic("look here", { key: "BRAND", title: "Brand" });
    const c = call(fn, 0);
    expect([c.method, c.path, c.headers["If-Match"]]).toEqual(["POST", "/api/v1/projects/look%20here/epics", undefined]);
    expect(JSON.parse(String(c.body))).toEqual({ key: "BRAND", title: "Brand" });
  });
});

describe("updateEpic", () => {
  it("re-reads, then PATCHes only the patch, with no If-Match (epics have no version)", async () => {
    const fn = stubFetch([200, seen], [200, { ...seen, title: "New" }]);
    const out = await updateEpic("lookhere", seen, { title: "New" });
    expect(out.title).toBe("New");
    expect(call(fn, 0).method).toBe("GET");
    const p = call(fn, 1);
    expect([p.method, p.path, p.headers["If-Match"]]).toEqual(["PATCH", "/api/v1/projects/lookhere/epics/BRAND", undefined]);
    expect(JSON.parse(String(p.body))).toEqual({ title: "New" });
  });
  it("writes nothing when a field it would change moved since it was read", async () => {
    const fn = stubFetch([200, { ...seen, description: "Changed." }]);
    const err = await updateEpic("lookhere", seen, { description: "Mine." }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(EpicStaleError);
    expect((err as EpicStaleError).fields).toEqual(["description"]);
    expect(fn).toHaveBeenCalledTimes(1);
  });
  it("a failed re-read (not 404) is an EpicCheckError and sends no PATCH", async () => {
    const fn = stubFetch([503, { message: "x" }]);
    const err = await updateEpic("lookhere", seen, { title: "x" }).catch((e: unknown) => e);
    expect((err as Error).name).toBe("EpicCheckError");
    expect(fn).toHaveBeenCalledTimes(1);
  });

  it("refuses a slashed key before any request", async () => {
    const fn = stubFetch();
    await expect(updateEpic("lookhere", { ...seen, key: "A/B" }, { title: "x" })).rejects.toBeTruthy();
    expect(fn).not.toHaveBeenCalled();
  });
});
