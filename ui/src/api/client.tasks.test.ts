/**
 * Tests for the single-task client calls (getTask / listTaskRelations) and for
 * `request`'s handling of a NON-JSON body - the edge WAF answers some writes
 * and reads with an HTML 403 page, which must surface as an ApiError, never a
 * raw `SyntaxError`. Same fake-transport style as `client.locks.test.ts`.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, getTask, listTaskRelations } from "./client";

function stubFetch(status: number, body: string) {
  const fn = vi.fn().mockResolvedValue({
    status,
    ok: status >= 200 && status < 300,
    text: () => Promise.resolve(body),
  } as unknown as Response);
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

const ID = "5749115e-8de1-464e-8a3a-01a062d546cf";

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

describe("getTask", () => {
  it("GETs the task detail route and returns the body", async () => {
    const task = { public_id: ID, title: "t", notes: [{ author: "a", body: "b", created_at: "x" }], commits: [] };
    const fetchMock = stubFetch(200, JSON.stringify(task));
    await expect(getTask("spec-server", ID)).resolves.toEqual(task);
    expect(new URL(String(fetchMock.mock.calls[0][0])).pathname).toBe(`/api/v1/projects/spec-server/tasks/${ID}`);
    expect((fetchMock.mock.calls[0][1] as { method?: string }).method).toBe("GET");
  });

  it("encodes the slug and ident as single path segments", async () => {
    const fetchMock = stubFetch(200, "{}");
    await getTask("a/b", "../x?y");
    expect(new URL(String(fetchMock.mock.calls[0][0])).pathname).toBe("/api/v1/projects/a%2Fb/tasks/..%2Fx%3Fy");
  });

  it.each(["", ".", ".."])("refuses the dot-only / empty ident %j without fetching", async (ident) => {
    const fetchMock = stubFetch(200, "{}");
    await expect(getTask("s", ident)).rejects.toBeInstanceOf(ApiError);
    await expect(listTaskRelations("s", ident)).rejects.toBeInstanceOf(ApiError);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("surfaces a JSON error as an ApiError with the server's message", async () => {
    stubFetch(404, JSON.stringify({ message: "Task not found." }));
    const err = await getTask("s", ID).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(404);
    expect((err as ApiError).message).toBe("Task not found.");
  });

  it("turns a non-JSON (WAF HTML) 403 into an ApiError, not a SyntaxError", async () => {
    stubFetch(403, "<!DOCTYPE html><html><body>Sorry, you have been blocked</body></html>");
    const err = await getTask("s", ID).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).not.toBeInstanceOf(SyntaxError);
    expect((err as ApiError).status).toBe(403);
    expect((err as ApiError).body).toBeUndefined();
    expect((err as ApiError).message).not.toContain("<");
  });

  it("rejects a 200 whose body is not JSON with an ApiError", async () => {
    stubFetch(200, "<html>");
    await expect(getTask("s", ID)).rejects.toBeInstanceOf(ApiError);
  });
});

describe("listTaskRelations", () => {
  it("GETs the task's relations route", async () => {
    const edges = [{ direction: "outgoing", kind: "relates", task: "T-1", created_at: "x" }];
    const fetchMock = stubFetch(200, JSON.stringify(edges));
    await expect(listTaskRelations("demo", ID)).resolves.toEqual(edges);
    expect(new URL(String(fetchMock.mock.calls[0][0])).pathname).toBe(`/api/v1/projects/demo/tasks/${ID}/relations`);
  });
});
