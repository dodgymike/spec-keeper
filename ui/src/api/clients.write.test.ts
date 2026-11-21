/**
 * BOARDUI-9: the client override writes. Task writes send If-Match; project and
 * epic writes re-read first and refuse (no PATCH) when the override moved.
 * Every failure is a ClientWriteError with a kind.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => true),
  getAccessToken: vi.fn(() => Promise.resolve("tok-1")),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { ClientWriteError, isClientId, setEpicClient, setProjectClient, setTaskClient } from "./clients";
import { listTasks } from "./client";

const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
const TASK = "0b1c2d3e-0000-4000-8000-000000000001";

type Reply = { status: number; body: string };
function stubFetch(...replies: Reply[]) {
  const fn = vi.fn();
  for (const r of replies) {
    fn.mockResolvedValueOnce({
      status: r.status,
      ok: r.status >= 200 && r.status < 300,
      text: () => Promise.resolve(r.body),
      headers: new Headers(),
    } as unknown as Response);
  }
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}
const json = (status: number, obj: unknown): Reply => ({ status, body: JSON.stringify(obj) });
const call = (fn: ReturnType<typeof vi.fn>, i: number) => {
  const [url, init] = fn.mock.calls[i] as [string, RequestInit];
  return { path: new URL(url).pathname, search: new URL(url).search, init, headers: init.headers as Record<string, string> };
};
async function kindOf(p: Promise<unknown>): Promise<string> {
  try {
    await p;
    return "resolved";
  } catch (err) {
    return err instanceof ClientWriteError ? err.kind : `other:${String(err)}`;
  }
}

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

describe("isClientId", () => {
  it("accepts only lower-case uuids", () => {
    expect(isClientId(ACME)).toBe(true);
    expect(isClientId(ACME.toUpperCase())).toBe(false);
    expect(isClientId("acme")).toBe(false);
    expect(isClientId(null)).toBe(false);
  });
});

describe("setTaskClient", () => {
  it("PATCHes client_id with If-Match from the version read", async () => {
    const fn = stubFetch(json(200, { public_id: TASK, version: 4, client_id: ACME }));
    const out = await setTaskClient("lookhere", { public_id: TASK, version: 3 }, ACME);
    expect(out.version).toBe(4);
    const c = call(fn, 0);
    expect(c.path).toBe(`/api/v1/projects/lookhere/tasks/${TASK}`);
    expect(c.init.method).toBe("PATCH");
    expect(c.headers["If-Match"]).toBe('"v3"');
    expect(JSON.parse(String(c.init.body))).toEqual({ client_id: ACME });
  });

  it("clears with client_id: null", async () => {
    const fn = stubFetch(json(200, { public_id: TASK, version: 4, client_id: null }));
    await setTaskClient("lookhere", { public_id: TASK, version: 3 }, null);
    expect(JSON.parse(String(call(fn, 0).init.body))).toEqual({ client_id: null });
  });

  it.each([
    [json(412, { message: "Precondition failed" }), "stale"],
    [json(403, { message: "Setting or changing which client this work is for needs billing on this project (role manager, or billing: true)." }), "no_billing"],
    [{ status: 403, body: "<html>blocked</html>" }, "blocked"],
    [json(422, { code: 422, status: "Unprocessable Entity", message: "Client not found." }), "not_attached"],
    [json(422, { message: "Something else." }), "invalid"],
    [json(409, { code: "lease_not_held", message: "held" }), "held"],
    [json(404, { message: "Task not found." }), "gone"],
    [json(503, { message: "retry" }), "unknown"],
  ])("maps %j to %s", async (reply, kind) => {
    stubFetch(reply);
    expect(await kindOf(setTaskClient("lookhere", { public_id: TASK, version: 3 }, ACME))).toBe(kind);
  });

  it("maps a lost answer to unknown", async () => {
    (globalThis as unknown as { fetch: unknown }).fetch = vi.fn().mockRejectedValue(new TypeError("offline"));
    expect(await kindOf(setTaskClient("lookhere", { public_id: TASK, version: 3 }, ACME))).toBe("unknown");
  });

  it("refuses a non-canonical id without a request", async () => {
    const fn = stubFetch();
    expect(await kindOf(setTaskClient("lookhere", { public_id: TASK, version: 3 }, ACME.toUpperCase()))).toBe("invalid");
    expect(fn).not.toHaveBeenCalled();
  });
});

describe("setEpicClient", () => {
  it("re-reads the epic, then PATCHes without If-Match (epics have no version)", async () => {
    const fn = stubFetch(json(200, { key: "WEB", client_id: null }), json(200, { key: "WEB", client_id: BOLT, effective_client_id: BOLT }));
    const out = await setEpicClient("lookhere", "WEB", null, BOLT);
    expect(out.client_id).toBe(BOLT);
    expect(call(fn, 0).path).toBe("/api/v1/projects/lookhere/epics/WEB");
    expect(call(fn, 0).init.method).toBe("GET");
    const patch = call(fn, 1);
    expect(patch.path).toBe("/api/v1/projects/lookhere/epics/WEB");
    expect(patch.init.method).toBe("PATCH");
    expect(patch.headers["If-Match"]).toBeUndefined();
    expect(JSON.parse(String(patch.init.body))).toEqual({ client_id: BOLT });
  });

  it("writes nothing when the override moved since it was read", async () => {
    const fn = stubFetch(json(200, { key: "WEB", client_id: ACME }));
    expect(await kindOf(setEpicClient("lookhere", "WEB", null, BOLT))).toBe("stale");
    expect(fn).toHaveBeenCalledTimes(1);
  });

  it("maps the billing 403 on the PATCH", async () => {
    stubFetch(json(200, { key: "WEB", client_id: BOLT }), json(403, { message: "needs billing" }));
    expect(await kindOf(setEpicClient("lookhere", "WEB", BOLT, null))).toBe("no_billing");
  });

  it("maps a missing epic on the re-read to gone", async () => {
    stubFetch(json(404, { message: "Epic not found." }));
    expect(await kindOf(setEpicClient("lookhere", "WEB", null, BOLT))).toBe("gone");
  });

  it("refuses a slash in the key without a request", async () => {
    const fn = stubFetch();
    expect(await kindOf(setEpicClient("lookhere", "../x", null, BOLT))).toBe("invalid");
    expect(fn).not.toHaveBeenCalled();
  });
});

describe("setProjectClient", () => {
  it("re-reads the project, then PATCHes client_id", async () => {
    const fn = stubFetch(json(200, { slug: "lookhere", client_id: ACME }), json(200, { slug: "lookhere", client_id: null }));
    await setProjectClient("lookhere", ACME, null);
    expect(call(fn, 0).path).toBe("/api/v1/projects/lookhere");
    expect(call(fn, 1).init.method).toBe("PATCH");
    expect(JSON.parse(String(call(fn, 1).init.body))).toEqual({ client_id: null });
  });

  it("treats a missing client_id as null when comparing", async () => {
    stubFetch(json(200, { slug: "lookhere" }), json(200, { slug: "lookhere", client_id: ACME }));
    expect(await kindOf(setProjectClient("lookhere", null, ACME))).toBe("resolved");
  });

  it("writes nothing when the project's client moved", async () => {
    const fn = stubFetch(json(200, { slug: "lookhere", client_id: BOLT }));
    expect(await kindOf(setProjectClient("lookhere", ACME, null))).toBe("stale");
    expect(fn).toHaveBeenCalledTimes(1);
  });

  it("maps 422 Client not found to not_attached", async () => {
    stubFetch(json(200, { slug: "lookhere", client_id: null }), json(422, { message: "Client not found." }));
    expect(await kindOf(setProjectClient("lookhere", null, ACME))).toBe("not_attached");
  });
});

describe("writeJson", () => {
  it("refuses a task path without If-Match, before any request", async () => {
    const fn = stubFetch();
    const { writeJson } = await import("./tasksWrite");
    await expect(writeJson("PATCH", `/api/v1/projects/lookhere/tasks/${TASK}`, { client_id: null })).rejects.toMatchObject({ status: 0 });
    expect(fn).not.toHaveBeenCalled();
  });

  it("does not mistake an epic keyed 'tasks' for a task route", async () => {
    const fn = stubFetch(json(200, { key: "tasks", client_id: null }));
    const { writeJson } = await import("./tasksWrite");
    await writeJson("PATCH", "/api/v1/projects/x/epics/tasks", { client_id: null });
    expect(fn).toHaveBeenCalledTimes(1);
  });

  it("sends writes with cache: no-store", async () => {
    const fn = stubFetch(json(200, { public_id: TASK, version: 4 }));
    await setTaskClient("lookhere", { public_id: TASK, version: 3 }, ACME);
    expect(call(fn, 0).init.cache).toBe("no-store");
  });
});

describe("listTasks ?client=", () => {
  it("sends the client filter as a query parameter", async () => {
    const fn = stubFetch(json(200, []));
    await listTasks("lookhere", { limit: 1000, client: ACME });
    const params = new URLSearchParams(call(fn, 0).search);
    expect(params.get("client")).toBe(ACME);
    expect(params.get("limit")).toBe("1000");
  });
});
