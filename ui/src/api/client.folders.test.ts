/**
 * Client tests for the per-user project-folders endpoints. Stubs global
 * `fetch` (Cognito is unconfigured under vitest, so no auth round-trip).
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, getProjectFolders, putProjectFolders } from "./client";

function stubFetch(status: number, body: string, headers: Record<string, string> = {}) {
  const fn = vi.fn().mockResolvedValue({
    status,
    ok: status >= 200 && status < 300,
    text: () => Promise.resolve(body),
    headers: new Headers(headers),
  } as unknown as Response);
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

const DOC = { folders: [{ id: "f1", name: "Work", position: 0, projects: ["a"] }], version: 4 };

describe("getProjectFolders", () => {
  it("GETs /me/project-folders and returns the doc plus the ETag header", async () => {
    const fetchMock = stubFetch(200, JSON.stringify(DOC), { ETag: '"v4"' });
    const out = await getProjectFolders();
    expect(out).toEqual({ ...DOC, etag: '"v4"' });
    expect(new URL(String(fetchMock.mock.calls[0][0])).pathname).toBe("/api/v1/me/project-folders");
    expect(fetchMock.mock.calls[0][1].method).toBe("GET");
  });

  it("falls back to the body version when no ETag header is exposed", async () => {
    stubFetch(200, JSON.stringify({ folders: [], version: 0 }));
    expect(await getProjectFolders()).toEqual({ folders: [], version: 0, etag: '"v0"' });
  });

  it("surfaces a 404 (endpoint not deployed) as ApiError 404", async () => {
    stubFetch(404, JSON.stringify({ message: "Not Found" }));
    await expect(getProjectFolders()).rejects.toMatchObject({ status: 404 });
  });
});

describe("putProjectFolders", () => {
  it("PUTs the whole layout with If-Match and returns the new ETag", async () => {
    const fetchMock = stubFetch(200, JSON.stringify({ ...DOC, version: 5 }), { ETag: '"v5"' });
    const out = await putProjectFolders(DOC.folders, '"v4"');
    expect(out.etag).toBe('"v5"');
    const [, init] = fetchMock.mock.calls[0];
    expect(init.method).toBe("PUT");
    expect(init.headers["If-Match"]).toBe('"v4"');
    expect(init.headers["Content-Type"]).toBe("application/json");
    expect(JSON.parse(init.body)).toEqual({ folders: DOC.folders });
  });

  it("raises ApiError 412 on a version mismatch", async () => {
    stubFetch(412, JSON.stringify({ message: "version mismatch" }));
    const err = await putProjectFolders([], '"v1"').catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(412);
  });

  it("raises ApiError 428 when the precondition is missing", async () => {
    stubFetch(428, JSON.stringify({ message: "If-Match required" }));
    await expect(putProjectFolders([], "")).rejects.toMatchObject({ status: 428, message: "If-Match required" });
  });

  it("raises ApiError 422 with the server message on validation failure", async () => {
    stubFetch(422, JSON.stringify({ message: "duplicate folder name" }));
    await expect(putProjectFolders([], '"v1"')).rejects.toMatchObject({ status: 422, message: "duplicate folder name" });
  });
});
