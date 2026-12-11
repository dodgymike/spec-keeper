import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => false),
  getAccessToken: vi.fn(() => Promise.resolve(undefined)),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { ApiError } from "./client";
import { SPRINT_PAGE_CAP, addEpicSprint, listSprints, nextLink, removeEpicSprint, safeNextPath } from "./sprints";

const sp = (key: string) => ({ key, name: key, state: "active", kind: "iteration" });
const BASE = "http://localhost:8080";
const P = "/api/v1/projects/p/sprints";

function page(rows: object[], opts: { more?: string; link?: string } = {}) {
  const h: Record<string, string> = {};
  if (opts.more !== undefined) h["X-Has-More"] = opts.more;
  if (opts.link !== undefined) h["Link"] = opts.link;
  return {
    status: 200,
    ok: true,
    text: () => Promise.resolve(JSON.stringify(rows)),
    headers: { get: (k: string) => h[Object.keys(h).find((x) => x.toLowerCase() === k.toLowerCase()) ?? ""] ?? null },
  } as unknown as Response;
}

function stub(...rs: Response[]) {
  const fn = vi.fn();
  for (const r of rs) fn.mockResolvedValueOnce(r);
  fn.mockResolvedValue(rs[rs.length - 1]);
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}
const urlOf = (fn: ReturnType<typeof stub>, i: number) => String((fn.mock.calls[i] as [string])[0]);

beforeEach(() => vi.clearAllMocks());
afterEach(() => vi.clearAllMocks());

describe("nextLink / safeNextPath", () => {
  it("reads rel=next only", () => {
    expect(nextLink(`<${BASE}${P}?offset=200>; rel="next", <x>; rel="prev"`)).toBe(`${BASE}${P}?offset=200`);
    expect(nextLink(`<x>; rel="prev"`)).toBeNull();
    expect(nextLink(null)).toBeNull();
  });
  it("accepts same origin + same project path, refuses the rest", () => {
    expect(safeNextPath(`${BASE}${P}?offset=200`, "p", BASE)).toBe(`${P}?offset=200`);
    expect(safeNextPath(`${P}?offset=200`, "p", BASE)).toBe(`${P}?offset=200`);
    expect(safeNextPath(`https://evil.example${P}?offset=1`, "p", BASE)).toBeNull();
    expect(safeNextPath(`${BASE}/api/v1/projects/other/sprints?offset=1`, "p", BASE)).toBeNull();
    expect(safeNextPath(`${BASE}/api/v1/projects/p/tasks`, "p", BASE)).toBeNull();
  });
});

describe("listSprints", () => {
  it("reads a single page", async () => {
    const fn = stub(page([sp("a"), sp("b")], { more: "false" }));
    const r = await listSprints("p", { state: "active" });
    expect(r.sprints.map((s) => s.key)).toEqual(["a", "b"]);
    expect(r.truncated).toBe(false);
    expect(fn).toHaveBeenCalledTimes(1);
    const u = new URL(urlOf(fn, 0));
    expect(u.pathname).toBe(P);
    expect(u.searchParams.get("state")).toBe("active");
    expect(u.searchParams.get("limit")).toBe("200");
  });
  it("follows Link across pages while X-Has-More is true", async () => {
    const fn = stub(
      page([sp("a")], { more: "true", link: `<${BASE}${P}?offset=1&limit=200>; rel="next"` }),
      page([sp("b")], { more: "false" }),
    );
    const r = await listSprints("p");
    expect(r.sprints.map((s) => s.key)).toEqual(["a", "b"]);
    expect(r.truncated).toBe(false);
    expect(fn).toHaveBeenCalledTimes(2);
    expect(urlOf(fn, 1)).toBe(`${BASE}${P}?offset=1&limit=200`);
  });
  it("stops when X-Has-More is not 'true' even if a Link is present", async () => {
    const fn = stub(page([sp("a")], { more: "false", link: `<${BASE}${P}?offset=1>; rel="next"` }));
    const r = await listSprints("p");
    expect(fn).toHaveBeenCalledTimes(1);
    expect(r.truncated).toBe(false);
  });
  it("refuses a cross-origin next link: truncated, nothing sent there", async () => {
    const fn = stub(page([sp("a")], { more: "true", link: `<https://evil.example${P}?offset=1>; rel="next"` }));
    const r = await listSprints("p");
    expect(r).toMatchObject({ truncated: true });
    expect(fn).toHaveBeenCalledTimes(1);
  });
  it("refuses a next link to another path or another project", async () => {
    for (const link of [`<${BASE}/api/v1/projects/p/tasks?offset=1>; rel="next"`, `<${BASE}/api/v1/projects/q/sprints?offset=1>; rel="next"`]) {
      const fn = stub(page([sp("a")], { more: "true", link }));
      const r = await listSprints("p");
      expect(r.truncated).toBe(true);
      expect(fn).toHaveBeenCalledTimes(1);
    }
  });
  it("is truncated when more remain but there is no Link", async () => {
    stub(page([sp("a")], { more: "true" }));
    expect((await listSprints("p")).truncated).toBe(true);
  });
  it("stops at the page cap and says truncated", async () => {
    const fn = stub(page([sp("a")], { more: "true", link: `<${BASE}${P}?offset=1>; rel="next"` }));
    const r = await listSprints("p");
    expect(fn).toHaveBeenCalledTimes(SPRINT_PAGE_CAP);
    expect(r.truncated).toBe(true);
  });
  it("refuses a slash-containing slug", async () => {
    stub(page([]));
    await expect(listSprints("a/b")).rejects.toThrow();
  });
});

describe("epic sprint writes", () => {
  function stubWrite(body: object) {
    const fn = vi.fn().mockResolvedValue({ status: 200, ok: true, text: () => Promise.resolve(JSON.stringify(body)) });
    (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
    return fn;
  }
  it("POST sends the sprint key; DELETE sends no body or Content-Type", async () => {
    const fn = stubWrite({ key: "E", sprints: ["S1"] });
    await addEpicSprint("p", "E", "S1");
    let [url, init] = fn.mock.calls[0] as [string, RequestInit & { headers: Record<string, string> }];
    expect(new URL(url).pathname).toBe("/api/v1/projects/p/epics/E/sprints");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ sprint: "S1" });
    await removeEpicSprint("p", "E", "S1");
    [url, init] = fn.mock.calls[1] as [string, RequestInit & { headers: Record<string, string> }];
    expect(new URL(url).pathname).toBe("/api/v1/projects/p/epics/E/sprints/S1");
    expect(init.method).toBe("DELETE");
    expect(init.body).toBeUndefined();
    expect(Object.keys(init.headers).map((k) => k.toLowerCase())).not.toContain("content-type");
  });
});

describe("listSprints re-applies the filter (security P2-2)", () => {
  it("drops rows of another state from a page whose next link lost the query", async () => {
    const page = (rows: unknown[], more: boolean, link?: string) => ({
      status: 200,
      ok: true,
      headers: { get: (h: string) => (h === "X-Has-More" ? (more ? "true" : "false") : h === "Link" ? link ?? null : null) },
      text: () => Promise.resolve(JSON.stringify(rows)),
    });
    const fn = vi.fn()
      .mockResolvedValueOnce(page([{ key: "S1", state: "planned", kind: "iteration" }], true, `</api/v1/projects/p/sprints?offset=1>; rel="next"`))
      .mockResolvedValueOnce(page([{ key: "S9", state: "closed", kind: "iteration" }, { key: "S2", state: "planned", kind: "iteration" }], false));
    (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
    const out = await listSprints("p", { state: "planned" });
    expect(out.sprints.map((s) => s.key)).toEqual(["S1", "S2"]);
  });
});

describe("getSprint / startSprint (SPRINT-18)", () => {
  const sprintBody = { key: "S 1", version: 3, state: "active" };
  const initOf = (fn: ReturnType<typeof stub>, i: number) => fn.mock.calls[i][1] as RequestInit & { headers: Record<string, string> };

  it("getSprint encodes the key as one segment", async () => {
    const fn = stub(page(sprintBody as unknown as object[]));
    const { getSprint } = await import("./sprints");
    await getSprint("p q", "S 1");
    expect(urlOf(fn, 0)).toBe(`${BASE}/api/v1/projects/p%20q/sprints/S%201`);
  });

  it("getSprint refuses a traversal key before fetching", async () => {
    const fn = stub(page([]));
    const { getSprint } = await import("./sprints");
    await expect(getSprint("p", "..")).rejects.toBeInstanceOf(ApiError);
    await expect(getSprint("p", "a/b")).rejects.toBeInstanceOf(ApiError);
    expect(fn).not.toHaveBeenCalled();
  });

  it("startSprint POSTs with If-Match and no body or Content-Type", async () => {
    const fn = stub(page(sprintBody as unknown as object[]));
    const { startSprint } = await import("./sprints");
    const r = await startSprint("p", { key: "S 1", version: 3 });
    expect(r).toMatchObject({ key: "S 1" });
    expect(urlOf(fn, 0)).toBe(`${BASE}/api/v1/projects/p/sprints/S%201/start`);
    const init = initOf(fn, 0);
    expect(init.method).toBe("POST");
    expect(init.headers["If-Match"]).toBe('"v3"');
    expect(init.body).toBeUndefined();
    expect(Object.keys(init.headers).map((k) => k.toLowerCase())).not.toContain("content-type");
  });

  it("startSprint refuses an invalid version before fetch", async () => {
    const fn = stub(page([]));
    const { startSprint } = await import("./sprints");
    for (const version of [0, -1, 1.5, NaN, undefined as unknown as number]) {
      // startSprint throws synchronously (not a rejected promise); wrapped so either shape passes.
      await expect((async () => startSprint("p", { key: "S1", version }))()).rejects.toBeInstanceOf(ApiError);
    }
    expect(fn).not.toHaveBeenCalled();
  });

  it("startSprint surfaces a 409 code and body", async () => {
    const r = {
      status: 409,
      ok: false,
      text: () => Promise.resolve(JSON.stringify({ code: "sprint_active_exists", active_sprint: "S9" })),
      headers: { get: () => null },
    } as unknown as Response;
    stub(r);
    const { startSprint } = await import("./sprints");
    const { TaskConflictError } = await import("./tasksWrite");
    const err = await startSprint("p", { key: "S1", version: 1 }).catch((e) => e);
    expect(err).toBeInstanceOf(TaskConflictError);
    expect(err.code).toBe("sprint_active_exists");
  });
});

describe("closeSprint / sprintOf (SPRINT-18 close)", () => {
  const initOf = (fn: ReturnType<typeof stub>, i: number) => fn.mock.calls[i][1] as RequestInit & { headers: Record<string, string> };
  const reply = (status: number, body: unknown) =>
    ({ status, ok: status < 300, text: () => Promise.resolve(JSON.stringify(body)), headers: { get: () => null } }) as unknown as Response;

  it("POSTs to an encoded path with If-Match and a carry_over_to body", async () => {
    const fn = stub(reply(200, { key: "S 1", carried: 2, complete: true }));
    const { closeSprint } = await import("./sprints");
    const r = await closeSprint("p q", { key: "S 1", version: 4 }, "S2");
    expect(r.carried).toBe(2);
    expect(urlOf(fn, 0)).toBe(`${BASE}/api/v1/projects/p%20q/sprints/S%201/close`);
    const init = initOf(fn, 0);
    expect(init.method).toBe("POST");
    expect(init.headers["If-Match"]).toBe('"v4"');
    expect(JSON.parse(String(init.body))).toEqual({ carry_over_to: "S2" });
  });

  it("adds confirm_cross_milestone only when asked", async () => {
    const fn = stub(reply(200, { key: "S1", complete: true }));
    const { closeSprint } = await import("./sprints");
    await closeSprint("p", { key: "S1", version: 1 }, "backlog", true);
    expect(JSON.parse(String(initOf(fn, 0).body))).toEqual({ carry_over_to: "backlog", confirm_cross_milestone: true });
  });

  it("sends exactly carry_over_to when the confirmation is false", async () => {
    const fn = stub(reply(200, { key: "S1", complete: true }));
    const { closeSprint } = await import("./sprints");
    await closeSprint("p", { key: "S1", version: 1 }, "S2", false);
    expect(JSON.parse(String(initOf(fn, 0).body))).toEqual({ carry_over_to: "S2" });
  });

  it("sends no body and no Content-Type when the target is omitted", async () => {
    const fn = stub(reply(200, { key: "S1", complete: true }));
    const { closeSprint } = await import("./sprints");
    await closeSprint("p", { key: "S1", version: 1 });
    const init = initOf(fn, 0);
    expect(init.body).toBeUndefined();
    expect(Object.keys(init.headers).map((k) => k.toLowerCase())).not.toContain("content-type");
  });

  it("refuses an invalid version before fetch", async () => {
    const fn = stub(reply(200, {}));
    const { closeSprint } = await import("./sprints");
    for (const version of [0, -1, 1.5, NaN, undefined as unknown as number]) {
      await expect((async () => closeSprint("p", { key: "S1", version }, "S2"))()).rejects.toBeInstanceOf(ApiError);
    }
    expect(fn).not.toHaveBeenCalled();
  });

  it("passes a 202 body through with complete:false", async () => {
    stub(reply(202, { key: "S1", state: "closing", carried: 5, stayed_done: 1, stayed_excluded: 0, complete: false }));
    const { closeSprint } = await import("./sprints");
    const r = await closeSprint("p", { key: "S1", version: 1 }, "backlog");
    expect(r.complete).toBe(false);
    expect(r.carried).toBe(5);
  });

  it("types 409 and 422 refusals with their codes", async () => {
    const { closeSprint } = await import("./sprints");
    const { TaskConflictError } = await import("./tasksWrite");
    stub(reply(409, { code: "close_in_progress", carry_over_to: "S2" }));
    const c = await closeSprint("p", { key: "S1", version: 1 }).catch((e) => e);
    expect(c).toBeInstanceOf(TaskConflictError);
    expect(c.code).toBe("close_in_progress");
    stub(reply(422, { code: "carry_over_target_required" }));
    const u = await closeSprint("p", { key: "S1", version: 1 }).catch((e) => e);
    expect(u).toBeInstanceOf(ApiError);
    expect(u.status).toBe(422);
    expect((u.body as { code: string }).code).toBe("carry_over_target_required");
  });

  it("sprintOf strips the counts and keeps the sprint", async () => {
    const { sprintOf } = await import("./sprints");
    const out = sprintOf({ key: "S1", state: "closed", version: 3, carried: 1, stayed_done: 2, stayed_excluded: 3, complete: true } as never) as unknown as Record<string, unknown>;
    expect(out).toEqual({ key: "S1", state: "closed", version: 3 });
  });
});
