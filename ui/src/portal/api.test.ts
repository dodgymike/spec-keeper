/**
 * PORTAL-4: the portal API client. It must only ever reach `/api/v1/portal`,
 * keep only allow-listed fields, refuse a malformed id or slug without a
 * request (as the same 404 the server gives), and read the next page from the
 * `Link` header's offset alone.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import {
  cleanTaskQuery,
  getPortalProject,
  getPortalTask,
  isNotFound,
  listPortalEpics,
  listPortalProjects,
  listPortalRelations,
  listPortalStatusHistory,
  listPortalTasks,
  nextOffsetFromLink,
  getLatestPortalApproval,
  postPortalApproval,
  postPortalComment,
  toTask,
  toTaskRow,
} from "./api";

const ID = "5749115e-8de1-464e-8a3a-01a062d546cf";
const OTHER = "0b1c2d3e-0000-4000-8000-000000000002";

function stubFetch(status: number, body: unknown, headers: Record<string, string> = {}) {
  const h = new Headers(headers);
  const fn = vi.fn().mockResolvedValue({
    status,
    ok: status >= 200 && status < 300,
    headers: h,
    text: () => Promise.resolve(body === undefined ? "" : JSON.stringify(body)),
  } as unknown as Response);
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

function pathOf(fn: ReturnType<typeof vi.fn>, i = 0): string {
  return new URL(String(fn.mock.calls[i][0])).pathname;
}

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

/** A task as a careless server might send it: every internal field present. */
const LEAKY_TASK = {
  public_id: ID.toUpperCase(),
  display_id: "PORTAL-4",
  key: "PORTAL-4",
  title: "Homepage hero",
  description: "Make it sing",
  status: "in_progress",
  status_entered_at: "2026-11-20T10:00:00Z",
  epic_key: "WEB",
  owner: "feature-runner",
  lease_expires_at: "2026-11-21T00:00:00Z",
  priority: "P1",
  proof_cmd: "pytest -q",
  commits: [{ sha: "abc" }],
  tags: ["needs-human"],
  client_id: "aaaaaaaa-0000-4000-8000-000000000001",
  effective_client_id: "aaaaaaaa-0000-4000-8000-000000000001",
  jira_issue_key: "LH-1",
  status_note: "internal",
  version: 7,
  notes: [
    { author: "Jane Staff", body: "Internal hello", created_at: "2026-11-20T11:00:00Z", visibility: "internal" },
    { body: "Client hello", created_at: "2026-11-20T12:00:00Z", from_you: true },
    { nobody: true },
  ],
  created_at: "2026-11-19T00:00:00Z",
  updated_at: "2026-11-20T00:00:00Z",
  completed_at: null,
  rate: 120,
  amount: "500.00",
};

describe("allow-list normalizers", () => {
  it("keeps only the contract's task fields, lowercases the id, and drops note authors", () => {
    const task = toTask(LEAKY_TASK)!;
    expect(Object.keys(task).sort()).toEqual(
      [
        "completed_at",
        "created_at",
        "description",
        "epic_key",
        "notes",
        "public_id",
        "status",
        "status_entered_at",
        "title",
        "updated_at",
      ].sort(),
    );
    expect(task.public_id).toBe(ID);
    expect(task.notes).toEqual([
      { body: "Internal hello", created_at: "2026-11-20T11:00:00Z" },
      { body: "Client hello", created_at: "2026-11-20T12:00:00Z", from_you: true },
    ]);
    const json = JSON.stringify(task);
    for (const leak of ["PORTAL-4", "feature-runner", "Jane Staff", "pytest", "P1", "LH-1", "500.00", "aaaaaaaa"]) {
      expect(json).not.toContain(leak);
    }
  });

  it("drops a row without a usable public_id and tolerates missing fields", () => {
    expect(toTaskRow({ title: "x" })).toBeNull();
    expect(toTaskRow({ public_id: "PORTAL-4", title: "x" })).toBeNull();
    expect(toTaskRow({ public_id: ID })).toEqual({
      public_id: ID,
      title: "Untitled",
      status: null,
      epic_key: null,
      status_entered_at: null,
      updated_at: null,
      completed_at: null,
    });
    expect(toTask("nope")).toBeNull();
  });
});

describe("portal calls", () => {
  it("lists projects from /api/v1/portal/projects, keeping slug, name and description only", async () => {
    const fn = stubFetch(200, [
      { slug: "acme-site", name: "Acme site", description: null, public_id: "p1", default_branch: "main", client_id: "c" },
      { name: "no slug" },
    ]);
    await expect(listPortalProjects()).resolves.toEqual([{ slug: "acme-site", name: "Acme site", description: null }]);
    expect(pathOf(fn)).toBe("/api/v1/portal/projects");
  });

  it("treats a non-array body as no projects", async () => {
    stubFetch(200, { message: "x" });
    await expect(listPortalProjects()).resolves.toEqual([]);
  });

  it("addresses every task route under /api/v1/portal with the lowercase id", async () => {
    const fn = stubFetch(200, []);
    await listPortalEpics("acme");
    await listPortalRelations("acme", ID);
    await listPortalStatusHistory("acme", ID);
    expect([0, 1, 2].map((i) => pathOf(fn, i))).toEqual([
      "/api/v1/portal/projects/acme/epics",
      `/api/v1/portal/projects/acme/tasks/${ID}/relations`,
      `/api/v1/portal/projects/acme/tasks/${ID}/status-history`,
    ]);
    stubFetch(200, LEAKY_TASK);
    await expect(getPortalTask("acme", ID)).resolves.toMatchObject({ public_id: ID });
  });

  it.each([
    ["acme", ID.toUpperCase()],
    ["acme", "PORTAL-4"],
    ["acme", "../../projects/x"],
    ["acme", ""],
    ["..", ID],
    ["a/b", ID],
    ["", ID],
  ])("refuses slug %j / id %j as not found, without a request", async (slug, id) => {
    const fn = stubFetch(200, LEAKY_TASK);
    const err = await getPortalTask(slug, id).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(isNotFound(err)).toBe(true);
    expect(fn).not.toHaveBeenCalled();
  });

  it("maps a 403 to not found too, so a refusal never differs from a missing page", async () => {
    stubFetch(403, { code: 403, message: "Not a member of this project." });
    expect(isNotFound(await getPortalProject("acme").catch((e: unknown) => e))).toBe(true);
    stubFetch(500, { code: 500 });
    expect(isNotFound(await getPortalProject("acme").catch((e: unknown) => e))).toBe(false);
  });

  it("maps a server 404 to not found, and an unusable 200 body too", async () => {
    stubFetch(404, { code: 404, status: "Not Found" });
    expect(isNotFound(await getPortalProject("acme").catch((e: unknown) => e))).toBe(true);
    stubFetch(200, { name: "no slug" });
    expect(isNotFound(await getPortalProject("acme").catch((e: unknown) => e))).toBe(true);
  });

  it("sends the cleaned filters with limit, and reads paging headers", async () => {
    const fn = stubFetch(200, [{ public_id: ID, title: "a" }], {
      "X-Has-More": "true",
      "X-Total-Count": "51",
      Link: '<https://evil.example/api/v1/projects/x/tasks?offset=50&limit=50>; rel="next"',
    });
    const page = await listPortalTasks("acme", { status: "done", epic: "WEB", q: "  hero  " });
    const url = new URL(String(fn.mock.calls[0][0]));
    expect(url.pathname).toBe("/api/v1/portal/projects/acme/tasks");
    expect(Object.fromEntries(url.searchParams)).toEqual({ status: "done", epic: "WEB", q: "hero", limit: "50" });
    expect(page).toEqual({ tasks: [toTaskRow({ public_id: ID, title: "a" })], nextOffset: 50, total: 51 });
    // The next page goes to the portal path with only the offset taken from the header.
    const fn2 = stubFetch(200, []);
    await listPortalTasks("acme", { offset: page.nextOffset! });
    const next = new URL(String(fn2.mock.calls[0][0]));
    expect(next.origin).not.toBe("https://evil.example");
    expect(next.pathname).toBe("/api/v1/portal/projects/acme/tasks");
    expect(next.searchParams.get("offset")).toBe("50");
  });

  it("stops paging on X-Has-More: false even if a Link is present, and ignores a bad total", async () => {
    stubFetch(200, [], { "X-Has-More": "false", "X-Total-Count": "-3", Link: '</x?offset=50>; rel="next"' });
    await expect(listPortalTasks("acme")).resolves.toEqual({ tasks: [], nextOffset: null, total: null });
  });

  it("POSTs a comment and marks the returned note as the client's", async () => {
    const fn = stubFetch(201, { body: "Looks great", created_at: "2026-11-21T00:00:00Z", author: "client@x" });
    await expect(postPortalComment("acme", ID, "Looks great")).resolves.toEqual({
      body: "Looks great",
      created_at: "2026-11-21T00:00:00Z",
      from_you: true,
    });
    expect(pathOf(fn)).toBe(`/api/v1/portal/projects/acme/tasks/${ID}/comments`);
    const init = fn.mock.calls[0][1] as { method: string; body: string };
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ body: "Looks great" });
  });

  it("POSTs an approval to /approvals, omitting an empty comment; the result is the client's", async () => {
    const fn = stubFetch(201, {
      id: "ap1",
      task_id: ID,
      decision: "request_changes",
      comment: "x",
      created_at: "2026-11-21T00:00:00Z",
      from_you: false,
      agent_sub: "secret",
    });
    await expect(postPortalApproval("acme", ID, "request_changes", "   ")).resolves.toEqual({
      decision: "request_changes",
      created_at: "2026-11-21T00:00:00Z",
      from_you: true,
    });
    expect(pathOf(fn)).toBe(`/api/v1/portal/projects/acme/tasks/${ID}/approvals`);
    expect(JSON.parse((fn.mock.calls[0][1] as { body: string }).body)).toEqual({ decision: "request_changes" });
    const fn2 = stubFetch(201, {});
    await postPortalApproval("acme", ID, "approve", " ok ");
    expect(JSON.parse((fn2.mock.calls[0][1] as { body: string }).body)).toEqual({ decision: "approve", comment: "ok" });
  });

  it("GETs the latest sign-off (limit 1, newest first), keeping only decision, time and from_you", async () => {
    const fn = stubFetch(200, [
      { id: "ap2", task_id: ID, decision: "approve", comment: "Lovely", created_at: "2026-11-22T00:00:00Z", from_you: false, user: "Jane" },
      { id: "ap1", task_id: ID, decision: "request_changes", created_at: "2026-11-21T00:00:00Z", from_you: true },
    ]);
    await expect(getLatestPortalApproval("acme", ID)).resolves.toEqual({ decision: "approve", created_at: "2026-11-22T00:00:00Z", from_you: false });
    expect(pathOf(fn)).toBe(`/api/v1/portal/projects/acme/tasks/${ID}/approvals`);
    expect(new URL(String(fn.mock.calls[0][0])).searchParams.get("limit")).toBe("1");
    expect((fn.mock.calls[0][1] as { method: string }).method).toBe("GET");
    stubFetch(200, []);
    await expect(getLatestPortalApproval("acme", ID)).resolves.toBeNull();
    stubFetch(200, [{ decision: "maybe" }]);
    await expect(getLatestPortalApproval("acme", ID)).resolves.toBeNull();
  });

  it("refuses a malformed task id before reading sign-offs", async () => {
    const fn = stubFetch(200, []);
    await expect(getLatestPortalApproval("acme", "LH-4")).rejects.toMatchObject({ status: 404 });
    expect(fn).not.toHaveBeenCalled();
  });
});

describe("nextOffsetFromLink", () => {
  it("reads only rel=next and only its offset", () => {
    expect(nextOffsetFromLink('</a?offset=10>; rel="prev", </a?offset=60&limit=50>; rel="next"')).toBe(60);
    expect(nextOffsetFromLink('</a?offset=10>; rel="prev"')).toBeNull();
    expect(nextOffsetFromLink('</a?offset=-1>; rel="next"')).toBeNull();
    expect(nextOffsetFromLink('</a?offset=x>; rel="next"')).toBeNull();
    expect(nextOffsetFromLink('</a?offset=1e21>; rel="next"')).toBeNull();
    expect(nextOffsetFromLink(null)).toBeNull();
    expect(nextOffsetFromLink("garbage")).toBeNull();
  });
});

describe("cleanTaskQuery", () => {
  it("drops unknown statuses, overlong values and blank search", () => {
    expect(cleanTaskQuery({ status: "owner:me", epic: "x".repeat(65), q: "   " })).toEqual({});
    expect(cleanTaskQuery({ status: "blocked", epic: "WEB", q: "x".repeat(300) }).q).toHaveLength(200);
    expect(cleanTaskQuery({ offset: -5 })).toEqual({});
  });
});

it("keeps the other end of a relation by lowercase public id only", async () => {
  stubFetch(200, [
    { direction: "outgoing", kind: "blocks", task_id: OTHER.toUpperCase(), created_at: null, target_key: "PORTAL-9", title: "secret" },
    { direction: "sideways", kind: "blocks", task_id: OTHER },
    { direction: "incoming", kind: "relates", task_id: "PORTAL-9" },
  ]);
  await expect(listPortalRelations("acme", ID)).resolves.toEqual([
    { direction: "outgoing", kind: "blocks", task_id: OTHER, created_at: null },
  ]);
});
