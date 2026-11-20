/**
 * TIME-7 timer client: status -> kind mapping (403 JSON = not a person, the
 * edge's HTML 403 = blocked, 401 = nobody verified), If-Match and
 * Idempotency-Key on writes, the `timer_running` body, and `Link` following
 * that never leaves the API's list path. Fake fetch, node env.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => true),
  getAccessToken: vi.fn(() => Promise.resolve("tok-1")),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { ApiError } from "./client";
import {
  TIME_LIST_MAX_PAGES,
  TimeRequestError,
  deleteTimeEntry,
  entryIfMatch,
  getMyTimer,
  listTimeEntries,
  nextLink,
  patchTimeEntry,
  startTimer,
  stopEntry,
  stopMyTimer,
} from "./timers";

const ENTRY = {
  id: "e1", project: "alpha", task_id: "t1", principal_sub: "me", principal_label: "Me",
  started_at: "2026-11-19T09:00:00Z", ended_at: null, source: "manual", note: null, locked: false,
  version: 3, created_at: "2026-11-19T09:00:00Z", updated_at: "2026-11-19T09:00:00Z",
};

type Resp = [number, string, Record<string, string>?];

function stubFetch(...responses: Resp[]) {
  const fn = vi.fn();
  for (const [status, body, headers = {}] of responses) {
    fn.mockResolvedValueOnce({
      status,
      ok: status >= 200 && status < 300,
      text: () => Promise.resolve(body),
      headers: new Headers(headers),
    } as unknown as Response);
  }
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

function call(fn: ReturnType<typeof stubFetch>, i = 0) {
  const [url, init] = fn.mock.calls[i] as [string, RequestInit & { headers: Record<string, string> }];
  const u = new URL(url);
  return { url: u, path: u.pathname, init, headers: init.headers, body: init.body ? JSON.parse(String(init.body)) : undefined };
}

async function failure(p: Promise<unknown>): Promise<TimeRequestError> {
  try {
    await p;
  } catch (e) {
    expect(e).toBeInstanceOf(TimeRequestError);
    expect(e).toBeInstanceOf(ApiError);
    return e as TimeRequestError;
  }
  throw new Error("expected a rejection");
}

beforeEach(() => vi.clearAllMocks());
afterEach(() => {
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

describe("GET /me/timer", () => {
  it("returns the running entry and sends the bearer token", async () => {
    const fn = stubFetch([200, JSON.stringify({ running: ENTRY })]);
    expect(await getMyTimer()).toEqual({ running: ENTRY });
    expect(call(fn).path).toBe("/api/v1/me/timer");
    expect(call(fn).headers.Authorization).toBe("Bearer tok-1");
  });

  it("keeps hidden: true and nothing about the project", async () => {
    stubFetch([200, JSON.stringify({ running: null, hidden: true })]);
    expect(await getMyTimer()).toEqual({ running: null, hidden: true });
  });

  it("maps a JSON 403 to not_person, the edge's HTML 403 to blocked, and 401 to no_person", async () => {
    stubFetch([403, JSON.stringify({ code: 403, message: "Only a person tracks time; agents never do." })]);
    expect((await failure(getMyTimer())).kind).toBe("not_person");
    stubFetch([403, "<html>blocked</html>"]);
    expect((await failure(getMyTimer())).kind).toBe("blocked");
    stubFetch([401, JSON.stringify({ message: "no person" })]);
    expect((await failure(getMyTimer())).kind).toBe("no_person");
  });

  it("is a network error when fetch throws", async () => {
    (globalThis as unknown as { fetch: unknown }).fetch = vi.fn().mockRejectedValue(new TypeError("offline"));
    const err = await failure(getMyTimer());
    expect(err.kind).toBe("network");
    expect(err.status).toBe(0);
  });
});

describe("timer writes", () => {
  it("start posts switch and a fresh Idempotency-Key to the task's timer route", async () => {
    const fn = stubFetch([201, JSON.stringify(ENTRY)], [201, JSON.stringify(ENTRY)]);
    await startTimer("alpha", "t1", false);
    await startTimer("alpha", "t1", true);
    expect(call(fn, 0).path).toBe("/api/v1/projects/alpha/tasks/t1/timer");
    expect(call(fn, 0).init.method).toBe("POST");
    expect(call(fn, 0).body).toEqual({ switch: false });
    expect(call(fn, 1).body).toEqual({ switch: true });
    const k0 = call(fn, 0).headers["Idempotency-Key"];
    expect(k0).toBeTruthy();
    expect(call(fn, 1).headers["Idempotency-Key"]).not.toBe(k0);
  });

  it("a timer_running 409 carries hidden, and never an entry when hidden", async () => {
    stubFetch([409, JSON.stringify({ code: "timer_running", status: "Conflict", message: "x", hidden: true })]);
    const err = await failure(startTimer("alpha", "t1", false));
    expect(err.kind).toBe("timer_running");
    expect(err.hidden).toBe(true);
    expect(err.entry).toBeNull();
    stubFetch([409, JSON.stringify({ code: "timer_running", message: "x", entry: ENTRY })]);
    expect((await failure(startTimer("alpha", "t1", false))).entry).toEqual(ENTRY);
  });

  it("a JSON 403 from a project route is forbidden, not 'not a person' (reviewer P2)", async () => {
    stubFetch([403, JSON.stringify({ code: 403, message: "write needed" })]);
    expect((await failure(startTimer("alpha", "t1", false))).kind).toBe("forbidden");
    stubFetch([403, JSON.stringify({ code: 403, message: "Only a person tracks time; agents never do." })]);
    expect((await failure(stopMyTimer())).kind).toBe("not_person");
  });

  it("any other 409 is conflict, a project 404 is not_found", async () => {
    stubFetch([409, JSON.stringify({ code: 409, message: "finished" })]);
    expect((await failure(startTimer("alpha", "t1", false))).kind).toBe("conflict");
    stubFetch([404, JSON.stringify({ code: 404, message: "Project 'alpha' not found." })]);
    expect((await failure(startTimer("alpha", "t1", false))).kind).toBe("not_found");
  });

  it("stop targets the exact entry; /me/timer/stop keeps hidden", async () => {
    const fn = stubFetch([200, JSON.stringify({ ...ENTRY, ended_at: "2026-11-19T10:00:00Z" })]);
    await stopEntry("alpha", "e1");
    expect(call(fn).path).toBe("/api/v1/projects/alpha/time-entries/e1/stop");
    stubFetch([200, JSON.stringify({ stopped: null, hidden: true })]);
    expect(await stopMyTimer()).toEqual({ stopped: null, hidden: true });
  });

  it("patch and delete send If-Match from the version read; 412 is stale", async () => {
    const fn = stubFetch([200, JSON.stringify({ ...ENTRY, version: 4 })], [204, ""], [412, JSON.stringify({ message: "v" })]);
    await patchTimeEntry("alpha", ENTRY, { note: "hi" });
    expect(call(fn, 0).init.method).toBe("PATCH");
    expect(call(fn, 0).headers["If-Match"]).toBe('"v3"');
    expect(call(fn, 0).body).toEqual({ note: "hi" });
    await deleteTimeEntry("alpha", { id: "e1", version: 4 });
    expect(call(fn, 1).init.method).toBe("DELETE");
    expect(call(fn, 1).headers["If-Match"]).toBe('"v4"');
    expect((await failure(deleteTimeEntry("alpha", ENTRY))).kind).toBe("stale");
  });

  it("refuses a bad version or a path-walking id before any request", async () => {
    const fn = stubFetch();
    expect(() => entryIfMatch(0)).toThrow(TimeRequestError);
    await expect(patchTimeEntry("alpha", { id: "e1", version: Number.NaN }, {})).rejects.toBeInstanceOf(TimeRequestError);
    await expect(stopEntry("alpha", "..")).rejects.toBeInstanceOf(TimeRequestError);
    await expect(startTimer("a/b", "t1", false)).rejects.toBeInstanceOf(TimeRequestError);
    expect(fn).not.toHaveBeenCalled();
  });
});

describe("listing", () => {
  const range = { start: new Date("2026-11-01T00:00:00Z"), end: new Date("2026-11-20T00:00:00Z") };

  it("sends the range with a zone and follows Link until X-Has-More is false", async () => {
    const next = "http://localhost:8080/api/v1/projects/alpha/time-entries?offset=200&limit=200";
    const fn = stubFetch(
      [200, JSON.stringify([ENTRY]), { "X-Has-More": "true", Link: `<${next}>; rel="next"` }],
      [200, JSON.stringify([{ ...ENTRY, id: "e2" }]), { "X-Has-More": "false" }],
    );
    const out = await listTimeEntries("alpha", range);
    expect(out.entries.map((e) => e.id)).toEqual(["e1", "e2"]);
    expect(out.truncated).toBe(false);
    const first = call(fn, 0);
    expect(first.path).toBe("/api/v1/projects/alpha/time-entries");
    expect(first.url.searchParams.get("start")).toBe("2026-11-01T00:00:00.000Z");
    expect(first.url.searchParams.get("end")).toBe("2026-11-20T00:00:00.000Z");
    expect(call(fn, 1).url.toString()).toBe(next);
  });

  it("resolves the server's RELATIVE Link against the API, not the page (security P1)", async () => {
    const fn = stubFetch(
      [200, JSON.stringify([ENTRY]), { "X-Has-More": "true", Link: '</api/v1/projects/alpha/time-entries?offset=200&limit=200>; rel="next"' }],
      [200, JSON.stringify([{ ...ENTRY, id: "e2" }]), { "X-Has-More": "false" }],
    );
    const out = await listTimeEntries("alpha", range);
    expect(out.entries).toHaveLength(2);
    expect(fn.mock.calls[1][0]).toBe("http://localhost:8080/api/v1/projects/alpha/time-entries?offset=200&limit=200");
  });

  it("never follows a Link to another origin or path (the token would go with it)", async () => {
    for (const bad of ["https://evil.example/api/v1/projects/alpha/time-entries", "http://localhost:8080/api/v1/projects/beta/time-entries", "//evil.example/api/v1/projects/alpha/time-entries", "/api/v1/projects/alpha/time-entries/../../beta/time-entries"]) {
      const fn = stubFetch([200, JSON.stringify([ENTRY]), { "X-Has-More": "true", Link: `<${bad}>; rel="next"` }]);
      const out = await listTimeEntries("alpha", range);
      expect(out.truncated).toBe(true);
      expect(fn).toHaveBeenCalledTimes(1);
    }
  });

  it("stops after the page cap and says so", async () => {
    const next = "http://localhost:8080/api/v1/projects/alpha/time-entries?offset=1";
    const pages: Resp[] = Array.from({ length: TIME_LIST_MAX_PAGES }, () => [
      200, JSON.stringify([ENTRY]), { "X-Has-More": "true", Link: `<${next}>; rel="next"` },
    ]);
    const fn = stubFetch(...pages);
    const out = await listTimeEntries("alpha", range);
    expect(fn).toHaveBeenCalledTimes(TIME_LIST_MAX_PAGES);
    expect(out.truncated).toBe(true);
  });

  it("parses rel=next among several links", () => {
    expect(nextLink('<a>; rel="prev", <b>; rel="next"')).toBe("b");
    expect(nextLink("<c>; rel=next")).toBe("c");
    expect(nextLink('<a>; rel="prev"')).toBeNull();
    expect(nextLink(null)).toBeNull();
  });
});
