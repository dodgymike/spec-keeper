import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => false),
  getAccessToken: vi.fn(() => Promise.resolve(undefined)),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { ApiError } from "./client";
import { MILESTONE_PAGE_CAP, getMilestoneProgress, isMilestoneProgress, listMilestones } from "./milestones";
import { safeNextPath } from "./sprints";

const BASE = "http://localhost:8080";
const P = "/api/v1/projects/p/milestones";
const row = (key: string) => ({ key, title: key, state: "open" });

function page(rows: unknown, opts: { more?: string; link?: string } = {}) {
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

describe("listMilestones", () => {
  it("single page, not truncated; first call asks limit=200", async () => {
    const fn = stub(page([row("a"), row("b")]));
    const r = await listMilestones("p");
    expect(r.milestones.map((m) => m.key)).toEqual(["a", "b"]);
    expect(r.truncated).toBe(false);
    expect(urlOf(fn, 0)).toContain(`${P}?limit=200`);
  });
  it("follows a same-origin, same-project Link while X-Has-More is true", async () => {
    const fn = stub(
      page([row("a")], { more: "true", link: `<${BASE}${P}?limit=200&offset=200>; rel="next"` }),
      page([row("b")], { more: "false" }),
    );
    const r = await listMilestones("p");
    expect(r.milestones.map((m) => m.key)).toEqual(["a", "b"]);
    expect(r.truncated).toBe(false);
    expect(urlOf(fn, 1)).toContain(`${P}?limit=200&offset=200`);
  });
  it("stops (not truncated) when X-Has-More is not 'true' even with a Link", async () => {
    const fn = stub(page([row("a")], { more: "false", link: `<${BASE}${P}?offset=1>; rel="next"` }));
    const r = await listMilestones("p");
    expect(r.truncated).toBe(false);
    expect(fn).toHaveBeenCalledTimes(1);
  });
  it.each([
    ["other origin", `<https://evil.example${P}?offset=1>; rel="next"`],
    ["other project", `<${BASE}/api/v1/projects/other/milestones?offset=1>; rel="next"`],
    ["other resource", `<${BASE}/api/v1/projects/p/sprints?offset=1>; rel="next"`],
    ["no Link", ""],
  ])("refuses %s: truncated, no second fetch", async (_n, link) => {
    const fn = stub(page([row("a")], { more: "true", ...(link ? { link } : {}) }));
    const r = await listMilestones("p");
    expect(r.truncated).toBe(true);
    expect(r.milestones).toHaveLength(1);
    expect(fn).toHaveBeenCalledTimes(1);
  });
  it("caps pages and reports truncated", async () => {
    const fn = stub(page([row("a")], { more: "true", link: `<${BASE}${P}?offset=1>; rel="next"` }));
    const r = await listMilestones("p");
    expect(fn).toHaveBeenCalledTimes(MILESTONE_PAGE_CAP);
    expect(r.truncated).toBe(true);
  });
  it("drops malformed rows", async () => {
    stub(page([row("a"), null, 5, "x", { title: "no key" }, { key: 7 }, row("b")]));
    const r = await listMilestones("p");
    expect(r.milestones.map((m) => m.key)).toEqual(["a", "b"]);
  });
  it("encodes the slug", async () => {
    const fn = stub(page([]));
    await listMilestones("a b");
    expect(urlOf(fn, 0)).toContain("/api/v1/projects/a%20b/milestones");
  });
});

const counts = () => ({ total: 4, done: 2, excluded: 0, open: 2, by_status: { todo: 1, in_progress: 1, blocked: 0, deferred: 0, other: 0 }, percent_done: 50 });
const validProgress = (): Record<string, unknown> => ({
  milestone: "v1.0", milestone_id: "m1", title: "Launch", state: "open", due_date: null, ...counts(),
  by_sprint: [{ sprint: "S1", sprint_id: "s1", name: "One", state: "active", start_date: null, end_date: null, ...counts() }],
});

describe("isMilestoneProgress", () => {
  it("accepts a valid body, null percent and empty by_sprint", () => {
    expect(isMilestoneProgress(validProgress())).toBe(true);
    expect(isMilestoneProgress({ ...validProgress(), percent_done: null, by_sprint: [] })).toBe(true);
  });
  it("rejects non-objects", () => {
    for (const v of [null, undefined, 5, "x", []]) expect(isMilestoneProgress(v)).toBe(false);
  });
  it("rejects a missing by_sprint", () => {
    const { by_sprint: _b, ...rest } = validProgress();
    expect(isMilestoneProgress(rest)).toBe(false);
  });
  it("rejects a non-numeric count", () => {
    expect(isMilestoneProgress({ ...validProgress(), done: "2" })).toBe(false);
    expect(isMilestoneProgress({ ...validProgress(), total: Number.NaN })).toBe(false);
  });
  it("rejects a missing by_status key", () => {
    const bs = { todo: 1, in_progress: 1, blocked: 0, deferred: 0 };
    expect(isMilestoneProgress({ ...validProgress(), by_status: bs })).toBe(false);
  });
  it("rejects a bad sprint row", () => {
    expect(isMilestoneProgress({ ...validProgress(), by_sprint: [null] })).toBe(false);
    expect(isMilestoneProgress({ ...validProgress(), by_sprint: [{ ...counts(), name: "n" }] })).toBe(false);
    expect(isMilestoneProgress({ ...validProgress(), by_sprint: [{ ...counts(), sprint: "S1", name: "n", done: "x" }] })).toBe(false);
  });
});

describe("safeNextPath with resource milestones", () => {
  it("accepts the milestones path and refuses /sprints for it", () => {
    expect(safeNextPath(`${BASE}${P}?offset=2`, "p", BASE, "milestones")).toBe(`${P}?offset=2`);
    expect(safeNextPath(`${BASE}/api/v1/projects/p/sprints?offset=2`, "p", BASE, "milestones")).toBeNull();
    expect(safeNextPath(`${BASE}${P}?offset=2`, "p", BASE)).toBeNull();
  });
});

describe("getMilestoneProgress", () => {
  it("throws ApiError(200) on a malformed body", async () => {
    stub(page({ milestone: "v1.0", total: 0 }));
    await expect(getMilestoneProgress("p", "v1.0")).rejects.toMatchObject({ status: 200 });
  });
  it("encodes the path and returns the body", async () => {
    const fn = stub(page(validProgress()));
    const r = await getMilestoneProgress("p", "v1.0 x");
    expect(r).toMatchObject({ milestone: "v1.0" });
    expect(urlOf(fn, 0)).toContain("/api/v1/projects/p/milestones/v1.0%20x/progress");
  });
  it.each(["a/b", "a\\b", "", ".", ".."])("refuses key %j without fetching", async (key) => {
    const fn = stub(page({}));
    await expect(getMilestoneProgress("p", key)).rejects.toBeInstanceOf(ApiError);
    expect(fn).not.toHaveBeenCalled();
  });
});

describe("isMilestoneProgress sprint rows (security P2-4)", () => {
  it("refuses a row whose state or dates have the wrong type", async () => {
    const { isMilestoneProgress } = await import("./milestones");
    const counts = { total: 1, done: 0, excluded: 0, open: 1, by_status: { todo: 1, in_progress: 0, blocked: 0, deferred: 0, other: 0 }, percent_done: 0 };
    const row = { ...counts, sprint: "S1", sprint_id: null, name: "S", state: "active", start_date: "2026-11-16", end_date: null };
    const body = (r: object) => ({ ...counts, milestone: "v1", milestone_id: null, title: "V", state: "open", due_date: null, by_sprint: [r] });
    expect(isMilestoneProgress(body(row))).toBe(true);
    expect(isMilestoneProgress(body({ ...row, start_date: 20261116 }))).toBe(false);
    expect(isMilestoneProgress(body({ ...row, end_date: {} }))).toBe(false);
    expect(isMilestoneProgress(body({ ...row, state: 3 }))).toBe(false);
  });
});
