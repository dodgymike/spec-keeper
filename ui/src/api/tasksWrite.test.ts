/**
 * Tests for the task write client (BOARDUI-1). Stubs global `fetch` in the same
 * fake-transport style as `client.locks.test.ts` (node env, no jsdom). Cognito is
 * mocked as configured so the auth header and the single 401 refresh-and-retry
 * are exercised too.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => true),
  getAccessToken: vi.fn(() => Promise.resolve("tok-1")),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve("tok-2")),
}));

import * as session from "../auth/session";
import { ApiError } from "./client";
import {
  TaskConflictError,
  TaskForbiddenError,
  TaskNetworkError,
  TaskNotFoundError,
  TaskVersionConflictError,
  completeTask,
  createTask,
  ifMatchFor,
  patchTask,
  releaseTask,
  setTaskStatus,
} from "./tasksWrite";

const REF = { public_id: "11111111-2222-3333-4444-555555555555", version: 7 };
const TASK = { ...REF, version: 8, status: "blocked", title: "t" };

/** One stubbed response per call, in order; `body` is the RAW text. */
function stubFetch(...responses: Array<[number, string]>) {
  const fn = vi.fn();
  for (const [status, body] of responses) {
    fn.mockResolvedValueOnce({
      status,
      ok: status >= 200 && status < 300,
      text: () => Promise.resolve(body),
    } as unknown as Response);
  }
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

function call(fetchMock: ReturnType<typeof stubFetch>, i = 0) {
  const [url, init] = fetchMock.mock.calls[i] as [string, RequestInit & { headers: Record<string, string> }];
  return { path: new URL(url).pathname, init, headers: init.headers, body: JSON.parse(String(init.body)) };
}

beforeEach(() => {
  vi.mocked(session.isCognitoConfigured).mockReturnValue(true);
  vi.mocked(session.getAccessToken).mockResolvedValue("tok-1");
  vi.mocked(session.recoverFromUnauthorized).mockResolvedValue("tok-2");
});

afterEach(() => {
  vi.clearAllMocks();
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

describe("ifMatchFor", () => {
  it("quotes and v-prefixes the version", () => {
    expect(ifMatchFor(3)).toBe('"v3"');
  });

  it.each([0, -1, 1.5, Number.NaN, Number.POSITIVE_INFINITY])("refuses version %s", (v) => {
    expect(() => ifMatchFor(v)).toThrow(ApiError);
  });
});

describe("request shape", () => {
  it("setTaskStatus POSTs status + note with If-Match and the bearer token", async () => {
    const fetchMock = stubFetch([200, JSON.stringify(TASK)]);
    const out = await setTaskStatus("demo", REF, "blocked", "waiting on infra");
    expect(out).toEqual(TASK);
    const c = call(fetchMock);
    expect(c.path).toBe(`/api/v1/projects/demo/tasks/${REF.public_id}/status`);
    expect(c.init.method).toBe("POST");
    expect(c.headers["If-Match"]).toBe('"v7"');
    expect(c.headers["Authorization"]).toBe("Bearer tok-1");
    expect(c.headers["Content-Type"]).toBe("application/json");
    expect(c.body).toEqual({ status: "blocked", note: "waiting on infra" });
  });

  it("setTaskStatus omits note when not given, but sends an explicit null", async () => {
    const fetchMock = stubFetch([200, "{}"], [200, "{}"]);
    await setTaskStatus("demo", REF, "todo");
    await setTaskStatus("demo", REF, "todo", null);
    expect(call(fetchMock, 0).body).toEqual({ status: "todo" });
    expect(call(fetchMock, 1).body).toEqual({ status: "todo", note: null });
  });

  it("setTaskStatus sends reopen only when given (BOARDUI-5)", async () => {
    const fetchMock = stubFetch([200, "{}"], [200, "{}"], [200, "{}"]);
    await setTaskStatus("demo", REF, "todo", undefined, { reopen: true });
    await setTaskStatus("demo", REF, "todo", "back to work", { reopen: false });
    await setTaskStatus("demo", REF, "todo", undefined, {});
    expect(call(fetchMock, 0).body).toEqual({ status: "todo", reopen: true });
    expect(call(fetchMock, 1).body).toEqual({ status: "todo", note: "back to work", reopen: false });
    expect(call(fetchMock, 2).body).toEqual({ status: "todo" });
  });

  it("releaseTask POSTs to /release, with reset_to only when given", async () => {
    const fetchMock = stubFetch([200, "{}"], [200, "{}"]);
    await releaseTask("demo", REF);
    await releaseTask("demo", REF, "blocked");
    expect(call(fetchMock, 0).path).toBe(`/api/v1/projects/demo/tasks/${REF.public_id}/release`);
    expect(call(fetchMock, 0).headers["If-Match"]).toBe('"v7"');
    expect(call(fetchMock, 0).body).toEqual({});
    expect(call(fetchMock, 1).body).toEqual({ reset_to: "blocked" });
  });

  it("completeTask POSTs the proof body to /complete", async () => {
    const fetchMock = stubFetch([200, "{}"]);
    await completeTask("demo", REF, { commit_sha: "abc123", agent: "feature-runner" });
    const c = call(fetchMock);
    expect(c.path).toBe(`/api/v1/projects/demo/tasks/${REF.public_id}/complete`);
    expect(c.init.method).toBe("POST");
    expect(c.headers["If-Match"]).toBe('"v7"');
    expect(c.body).toEqual({ commit_sha: "abc123", agent: "feature-runner" });
  });

  it("patchTask PATCHes the task item", async () => {
    const fetchMock = stubFetch([200, "{}"]);
    await patchTask("demo", REF, { priority: "P1", owner: null });
    const c = call(fetchMock);
    expect(c.path).toBe(`/api/v1/projects/demo/tasks/${REF.public_id}`);
    expect(c.init.method).toBe("PATCH");
    expect(c.headers["If-Match"]).toBe('"v7"');
    expect(c.body).toEqual({ priority: "P1", owner: null });
  });

  it("encodes the slug as one segment", async () => {
    const fetchMock = stubFetch([200, "{}"]);
    await patchTask("a b?c#d", REF, {});
    expect(String(fetchMock.mock.calls[0][0])).toContain("/api/v1/projects/a%20b%3Fc%23d/tasks/");
  });

  it.each(["", ".", "..", "a/b", "../x", "a\\b"])("refuses empty, dot-only or slashed ident %j without a request", async (bad) => {
    const fetchMock = stubFetch();
    await expect(patchTask("demo", { public_id: bad, version: 1 }, {})).rejects.toBeInstanceOf(ApiError);
    await expect(patchTask(bad, REF, {})).rejects.toBeInstanceOf(ApiError);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refuses an invalid version without a request", async () => {
    const fetchMock = stubFetch();
    await expect(setTaskStatus("demo", { public_id: REF.public_id, version: Number.NaN }, "todo")).rejects.toBeInstanceOf(ApiError);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("sends no Authorization header when no token is available", async () => {
    vi.mocked(session.isCognitoConfigured).mockReturnValue(false);
    const fetchMock = stubFetch([200, "{}"]);
    await patchTask("demo", REF, {});
    expect(call(fetchMock).headers["Authorization"]).toBeUndefined();
  });
});

describe("typed errors", () => {
  it("412 -> TaskVersionConflictError with the server message", async () => {
    stubFetch([412, JSON.stringify({ code: 412, status: "Precondition Failed", message: "Version conflict: task is at v9" })]);
    const err = await setTaskStatus("demo", REF, "done").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskVersionConflictError);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(412);
    expect((err as ApiError).message).toBe("Version conflict: task is at v9");
  });

  it("412 on release -> TaskVersionConflictError (BOARDS-PRE-6)", async () => {
    stubFetch([412, JSON.stringify({ code: 412, status: "Precondition Failed", message: "Version conflict: task is at v9" })]);
    const err = await releaseTask("demo", REF).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskVersionConflictError);
    expect((err as ApiError).status).toBe(412);
  });

  it.each(["lease_not_held", "already_complete"])("409 -> TaskConflictError with code %s", async (code) => {
    stubFetch([409, JSON.stringify({ code, status: "Conflict", message: "nope", resource: null })]);
    const err = await completeTask("demo", REF).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskConflictError);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as TaskConflictError).status).toBe(409);
    expect((err as TaskConflictError).code).toBe(code);
  });

  it("409 with the generic numeric code -> TaskConflictError with code null", async () => {
    stubFetch([409, JSON.stringify({ code: 409, status: "Conflict", message: "dup" })]);
    const err = await patchTask("demo", REF, {}).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskConflictError);
    expect((err as TaskConflictError).code).toBeNull();
  });

  it("403 JSON -> TaskForbiddenError", async () => {
    stubFetch([403, JSON.stringify({ code: 403, status: "Forbidden", message: "write permission required" })]);
    const err = await releaseTask("demo", REF).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskForbiddenError);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as TaskForbiddenError).blockedByEdge).toBe(false);
    expect((err as ApiError).message).toBe("write permission required");
  });

  it("403 HTML (edge WAF page) -> TaskForbiddenError with an undefined body, not a SyntaxError", async () => {
    stubFetch([403, "<!DOCTYPE html><html>blocked</html>"]);
    const err = await patchTask("demo", REF, {}).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskForbiddenError);
    expect((err as TaskForbiddenError).blockedByEdge).toBe(true);
    expect((err as ApiError).body).toBeUndefined();
    expect((err as ApiError).message).toBe("HTTP 403 (non-JSON response).");
  });

  it("404 -> TaskNotFoundError", async () => {
    stubFetch([404, JSON.stringify({ code: 404, status: "Not Found", message: "Task not found." })]);
    const err = await patchTask("demo", REF, {}).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskNotFoundError);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(404);
  });

  it("other failures stay a plain ApiError", async () => {
    stubFetch([500, JSON.stringify({ message: "boom" })]);
    const err = await patchTask("demo", REF, {}).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).not.toBeInstanceOf(TaskConflictError);
    expect((err as ApiError).status).toBe(500);
  });

  it("a non-JSON 200 is an ApiError, not a SyntaxError", async () => {
    stubFetch([200, "<html>"]);
    await expect(patchTask("demo", REF, {})).rejects.toBeInstanceOf(ApiError);
  });

  it("a network failure is an ApiError with status 0", async () => {
    const fn = vi.fn().mockRejectedValue(new TypeError("fetch failed"));
    (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
    const err = await patchTask("demo", REF, {}).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskNetworkError);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(0);
  });

  it("a refused input is a plain ApiError, not a TaskNetworkError", async () => {
    stubFetch();
    const err = await patchTask("demo", { public_id: "..", version: 1 }, {}).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).not.toBeInstanceOf(TaskNetworkError);
  });
});

describe("401 handling", () => {
  it("refreshes once and retries with the new token and the same If-Match", async () => {
    vi.mocked(session.getAccessToken).mockResolvedValueOnce("tok-1").mockResolvedValueOnce("tok-2");
    const fetchMock = stubFetch([401, "{}"], [200, JSON.stringify(TASK)]);
    const out = await setTaskStatus("demo", REF, "blocked");
    expect(out).toEqual(TASK);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(session.recoverFromUnauthorized).toHaveBeenCalledTimes(1);
    expect(call(fetchMock, 1).headers["Authorization"]).toBe("Bearer tok-2");
    expect(call(fetchMock, 1).headers["If-Match"]).toBe('"v7"');
  });

  it("does not retry a second time", async () => {
    const fetchMock = stubFetch([401, "{}"], [401, JSON.stringify({ message: "expired" })]);
    const err = await setTaskStatus("demo", REF, "blocked").catch((e: unknown) => e);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect((err as ApiError).status).toBe(401);
  });

  it("surfaces the 401 when the refresh fails", async () => {
    vi.mocked(session.recoverFromUnauthorized).mockResolvedValue(undefined);
    const fetchMock = stubFetch([401, JSON.stringify({ message: "expired" })]);
    const err = await setTaskStatus("demo", REF, "blocked").catch((e: unknown) => e);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect((err as ApiError).status).toBe(401);
  });
});

describe("createTask (BOARDUI-11)", () => {
  it("POSTs the body to the project's task collection, with no If-Match and no-store", async () => {
    const fetchMock = stubFetch([201, JSON.stringify({ ...TASK, version: 1 })]);
    const task = await createTask("demo studio", { title: "Brief", epic_key: "WEB", priority: "P1" });
    const c = call(fetchMock);
    expect(c.path).toBe("/api/v1/projects/demo%20studio/tasks");
    expect(c.init.method).toBe("POST");
    expect(c.headers["If-Match"]).toBeUndefined();
    expect(c.headers.Authorization).toBe("Bearer tok-1");
    expect(c.init.cache).toBe("no-store");
    expect(c.body).toEqual({ title: "Brief", epic_key: "WEB", priority: "P1" });
    expect(task.version).toBe(1);
  });

  it("refuses an empty, dot-only or slashed slug before any request", async () => {
    const fetchMock = stubFetch();
    for (const slug of ["", "..", "a/b", "a\\b"]) {
      const err = await createTask(slug, { title: "x" }).catch((e: unknown) => e);
      expect((err as ApiError).status).toBe(0);
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("types a JSON 403 as a permission denial and the edge's HTML 403 as blockedByEdge", async () => {
    stubFetch([403, JSON.stringify({ code: 403, message: "nope" })], [403, "<html>blocked</html>"]);
    const denied = await createTask("demo", { title: "x" }).catch((e: unknown) => e);
    const edge = await createTask("demo", { title: "x" }).catch((e: unknown) => e);
    expect(denied).toBeInstanceOf(TaskForbiddenError);
    expect((denied as TaskForbiddenError).blockedByEdge).toBe(false);
    expect((edge as TaskForbiddenError).blockedByEdge).toBe(true);
  });

  it("is a TaskNetworkError when fetch fails (the task may exist)", async () => {
    (globalThis as unknown as { fetch: unknown }).fetch = vi.fn(() => Promise.reject(new TypeError("offline")));
    const err = await createTask("demo", { title: "x" }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TaskNetworkError);
  });
});
