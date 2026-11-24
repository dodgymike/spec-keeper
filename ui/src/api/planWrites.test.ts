/** SPRINT-22: the milestone and sprint write helpers (method, path, body, If-Match, typed errors). */
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => false),
  getAccessToken: vi.fn(() => Promise.resolve(undefined)),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { ApiError } from "./client";
import { createMilestone, getMilestone, updateMilestone } from "./milestones";
import { createSprint, updateSprint } from "./sprints";
import { TaskConflictError, TaskForbiddenError, TaskVersionConflictError } from "./tasksWrite";

const BASE = "http://localhost:8080";
function reply(status: number, body: unknown, raw = false) {
  return { status, ok: status >= 200 && status < 300, text: () => Promise.resolve(raw ? String(body) : JSON.stringify(body)), headers: { get: () => null } } as unknown as Response;
}
function stub(r: Response) {
  const fn = vi.fn().mockResolvedValue(r);
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}
const call = (fn: ReturnType<typeof stub>) => {
  const [url, init] = fn.mock.calls[0] as [string, RequestInit & { headers: Record<string, string> }];
  return { url, method: init.method, headers: init.headers, body: init.body === undefined ? undefined : JSON.parse(String(init.body)) };
};
beforeEach(() => vi.clearAllMocks());

describe("milestone writes", () => {
  it("createMilestone POSTs the body without If-Match", async () => {
    const fn = stub(reply(201, { key: "v1", version: 1 }));
    await createMilestone("my p", { key: "v1", title: "T", due_date: "2027-03-31" });
    const c = call(fn);
    expect(c.url).toBe(`${BASE}/api/v1/projects/my%20p/milestones`);
    expect(c.method).toBe("POST");
    expect(c.body).toEqual({ key: "v1", title: "T", due_date: "2027-03-31" });
    expect(c.headers["If-Match"]).toBeUndefined();
  });
  it("updateMilestone PATCHes with If-Match from the version read", async () => {
    const fn = stub(reply(200, { key: "v 1", version: 4 }));
    await updateMilestone("p", { key: "v 1", version: 3 }, { state: "closed" });
    const c = call(fn);
    expect(c.url).toBe(`${BASE}/api/v1/projects/p/milestones/v%201`);
    expect(c.method).toBe("PATCH");
    expect(c.headers["If-Match"]).toBe('"v3"');
    expect(c.body).toEqual({ state: "closed" });
  });
  it("refuses a traversal key or a missing version before any request", async () => {
    const fn = stub(reply(200, {}));
    await expect(updateMilestone("p", { key: "..", version: 1 }, {})).rejects.toBeInstanceOf(ApiError);
    await expect(updateMilestone("p", { key: "v1", version: 0 }, {})).rejects.toBeInstanceOf(ApiError);
    await expect(getMilestone("p", "a/b")).rejects.toBeInstanceOf(ApiError);
    expect(fn).not.toHaveBeenCalled();
  });
  it("types the 409 code, the 412 and a firewall 403", async () => {
    stub(reply(409, { code: "milestone_has_open_sprints", message: "x" }));
    await expect(updateMilestone("p", { key: "v1", version: 1 }, { state: "closed" })).rejects.toMatchObject({ code: "milestone_has_open_sprints" });
    stub(reply(412, { code: 412, message: "Version conflict" }));
    await expect(updateMilestone("p", { key: "v1", version: 1 }, {})).rejects.toBeInstanceOf(TaskVersionConflictError);
    stub(reply(403, "<html>blocked</html>", true));
    const err = await createMilestone("p", { key: "v1", title: "rm -rf /" }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskForbiddenError);
    expect((err as TaskForbiddenError).blockedByEdge).toBe(true);
  });
});

describe("sprint writes", () => {
  it("createSprint POSTs an iteration (no kind) without If-Match", async () => {
    const fn = stub(reply(201, { key: "S1", version: 1, state: "planned" }));
    await createSprint("p", { key: "S1", name: "One", milestone: "v1", start_date: "2027-01-04", end_date: "2027-01-15" });
    const c = call(fn);
    expect(c.url).toBe(`${BASE}/api/v1/projects/p/sprints`);
    expect(c.body).toEqual({ key: "S1", name: "One", milestone: "v1", start_date: "2027-01-04", end_date: "2027-01-15" });
    expect(c.body).not.toHaveProperty("kind");
    expect(c.headers["If-Match"]).toBeUndefined();
  });
  it("updateSprint PATCHes only the patch, with If-Match", async () => {
    const fn = stub(reply(200, { key: "S1", version: 3 }));
    await updateSprint("p", { key: "S1", version: 2 }, { end_date: "2027-01-22" });
    const c = call(fn);
    expect(c.url).toBe(`${BASE}/api/v1/projects/p/sprints/S1`);
    expect(c.method).toBe("PATCH");
    expect(c.headers["If-Match"]).toBe('"v2"');
    expect(c.body).toEqual({ end_date: "2027-01-22" });
  });
  it("types each sprint 409 code", async () => {
    for (const code of ["sprint_not_open", "sprint_not_planned", "sprint_is_backlog", "milestone_closed"]) {
      stub(reply(409, { code, message: "x" }));
      const err = await updateSprint("p", { key: "S1", version: 2 }, { name: "x" }).catch((e: unknown) => e);
      expect(err).toBeInstanceOf(TaskConflictError);
      expect((err as TaskConflictError).code).toBe(code);
    }
  });
});
