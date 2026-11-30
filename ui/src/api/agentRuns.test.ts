/**
 * Agent-run read client: the right routes and query, no-store with the bearer
 * token, money copied only when the server sent it, paging from `Link`, and
 * every failure mapped to a kind. Fake fetch.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => true),
  getAccessToken: vi.fn(() => Promise.resolve("tok-1")),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { isCognitoConfigured, recoverFromUnauthorized } from "../auth/session";
import {
  AgentRunRequestError,
  fetchAgentRunSummary,
  fetchAgentRuns,
  nextOffsetFromLink,
  parseRun,
  parseSummary,
  runsUrl,
  tokenTotal,
} from "./agentRuns";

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

const TASK = "0b1c2d3e-0000-4000-8000-000000000001";
const RUN = {
  run_id: "r-1",
  task_id: TASK,
  task_missing: false,
  agent_label: "feature-runner",
  status: "completed",
  source: "producer",
  seq: 4,
  started_at: "2026-11-20T10:00:00+00:00",
  ended_at: "2026-11-20T10:30:00+00:00",
  wall_seconds: 1800,
  active_seconds: 1200,
  models: ["claude-x"],
  human: { prompt_count: 3, marked_corrections: 1, interrupts: 0, tool_denials: 2 },
  errors: { tool_errors: { Bash: 2, Edit: 1 }, api_errors: 1, refusals: 0, test_failures: 4, hook_errors: 0, spool_dropped: 0, gate_rounds: { reviewer: { approved: 9 } } },
};
const BILLED_RUN = {
  ...RUN,
  usage: { "claude-x|std|default|200k": { input: 100, output: 50, cache_read: 1000, api_calls: 7, web_search_requests: 3 } },
  cost: { costs: { USD: 1234 }, unpriced: [] },
};
const ROW = { runs: 2, wall_seconds: 3600, active_seconds: 2400, human_prompts: 5, marked_corrections: 1, interrupts: 1, tool_denials: 0, errors: { tool_errors: 3, api_errors: 1, refusals: 0, test_failures: 0, hook_errors: 0, spool_dropped: 0 }, models: ["claude-x"] };
const SUMMARY = { group_by: "agent", from: null, to: null, runs_read: 2, rows: [{ key: "feature-runner", ...ROW }], totals: ROW };

afterEach(() => vi.restoreAllMocks());

describe("fetchAgentRunSummary", () => {
  it("calls the summary route grouped by agent with the range, a bearer token and no-store", async () => {
    const f = stubFetch([200, JSON.stringify(SUMMARY)]);
    const s = await fetchAgentRunSummary("spec-server", { from: "2026-11-01T00:00:00Z", to: "2026-12-01T00:00:00Z" });
    expect(s.totals.runs).toBe(2);
    expect(s.totals.error_count).toBe(4);
    expect(s.rows[0].key).toBe("feature-runner");
    expect(s.totals).not.toHaveProperty("key");
    expect(s.totals).not.toHaveProperty("tokens");
    expect(s.totals).not.toHaveProperty("cost");
    const [url, init] = f.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/projects\/spec-server\/agent-runs\/summary\?group_by=agent&from=2026-11-01T00%3A00%3A00Z&to=2026-12-01T00%3A00%3A00Z$/);
    expect(init.cache).toBe("no-store");
    expect(init.headers.Authorization).toBe("Bearer tok-1");
  });

  it("groups by task when asked, and still by agent by default", async () => {
    const f = stubFetch([200, JSON.stringify(SUMMARY)]);
    await fetchAgentRunSummary("p", { from: "a", to: "b" }, undefined, "task");
    expect(f.mock.calls[0][0]).toMatch(/\/agent-runs\/summary\?group_by=task&from=a&to=b$/);
  });

  it("copies tokens and cost when the server sent them (billing)", async () => {
    const billed = { ...ROW, human_wait_seconds: 60, tokens: { "claude-x": { input: 10, output: 5, api_calls: 99 } }, cost: { costs: { USD: 250, EUR: 3 }, unpriced: ["m|a|b|c"] } };
    stubFetch([200, JSON.stringify({ ...SUMMARY, rows: [], totals: billed })]);
    const s = await fetchAgentRunSummary("p", { from: "a", to: "b" });
    expect(s.totals.tokens).toBe(15);
    expect(s.totals.human_wait_seconds).toBe(60);
    expect(s.totals.cost).toEqual({ costs: { USD: 250, EUR: 3 }, unpriced: ["m|a|b|c"] });
  });

  it("refuses a body that is not a summary", async () => {
    stubFetch([200, JSON.stringify([1, 2])]);
    await expect(fetchAgentRunSummary("p", { from: "a", to: "b" })).rejects.toMatchObject({ kind: "server" });
  });
});

describe("fetchAgentRuns", () => {
  it("sends the filters, limit 50 and the offset, and reads X-Has-More and Link", async () => {
    const f = stubFetch([
      200,
      JSON.stringify([RUN, { nope: true }]),
      { "X-Has-More": "true", Link: '</api/v1/projects/p/agent-runs?agent=feature-runner&limit=50&offset=100>; rel="next"' },
    ]);
    const page = await fetchAgentRuns("p", { from: "2026-11-01T00:00:00Z", to: "2026-11-02T00:00:00Z", agent: "feature-runner", model: "claude-x", offset: 50 });
    const url = new URL(f.mock.calls[0][0]);
    expect(url.pathname).toBe("/api/v1/projects/p/agent-runs");
    expect(Object.fromEntries(url.searchParams)).toEqual({
      from: "2026-11-01T00:00:00Z",
      to: "2026-11-02T00:00:00Z",
      limit: "50",
      offset: "50",
      agent: "feature-runner",
      model: "claude-x",
    });
    expect(page.runs).toHaveLength(1);
    expect(page.hasMore).toBe(true);
    expect(page.nextOffset).toBe(100);
  });

  it("no more pages: X-Has-More false and no Link", async () => {
    stubFetch([200, JSON.stringify([RUN]), { "X-Has-More": "false" }]);
    const page = await fetchAgentRuns("p", { from: "a", to: "b" });
    expect(page).toMatchObject({ hasMore: false, nextOffset: null });
  });

  it("leaves out an empty agent or model", async () => {
    const f = stubFetch([200, "[]"]);
    await fetchAgentRuns("p", { from: "a", to: "b", agent: "", model: "" });
    const url = new URL(f.mock.calls[0][0]);
    expect(url.searchParams.has("agent")).toBe(false);
    expect(url.searchParams.has("model")).toBe(false);
  });
});

describe("failures map to kinds, never to the server's message", () => {
  const cases: [string, Resp, string][] = [
    ["403 JSON (agent / API_KEYS)", [403, JSON.stringify({ code: 403, message: "Agent-run reads are for people on the project." })], "forbidden"],
    ["403 WAF page", [403, "<html>blocked</html>"], "blocked"],
    ["404", [404, JSON.stringify({ code: 404, message: "Project 'p' not found." })], "denied"],
    ["401", [401, JSON.stringify({ message: "no" })], "signed_out"],
    ["422 too_many_runs", [422, JSON.stringify({ code: "too_many_runs", message: "This would read more than 5000 agent runs." })], "too_many_runs"],
    ["422 other", [422, JSON.stringify({ code: 422, errors: { query: { agent: ["bad"] } } })], "invalid"],
    ["503", [503, JSON.stringify({ message: "Backend temporarily unavailable; retry." })], "unavailable"],
    ["500", [500, "oops"], "server"],
  ];
  for (const [name, resp, kind] of cases) {
    it(name, async () => {
      stubFetch(resp);
      const err = await fetchAgentRuns("p", { from: "a", to: "b" }).catch((e) => e);
      expect(err).toBeInstanceOf(AgentRunRequestError);
      expect(err.kind).toBe(kind);
      expect(err.body).toBeUndefined();
    });
  }

  it("network failure", async () => {
    (globalThis as unknown as { fetch: unknown }).fetch = vi.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    await expect(fetchAgentRunSummary("p", { from: "a", to: "b" })).rejects.toMatchObject({ kind: "network" });
  });

  it("an abort is passed through, not turned into a network error", async () => {
    const abort = Object.assign(new Error("aborted"), { name: "AbortError" });
    (globalThis as unknown as { fetch: unknown }).fetch = vi.fn(() => Promise.reject(abort));
    await expect(fetchAgentRuns("p", { from: "a", to: "b" })).rejects.toBe(abort);
  });
});

describe("parsing", () => {
  it("a run without billing has no tokens or cost keys at all", () => {
    const r = parseRun(RUN)!;
    expect(r).not.toHaveProperty("tokens");
    expect(r).not.toHaveProperty("cost");
    expect(r.error_count).toBe(8);
    expect(r.prompt_count).toBe(3);
  });

  it("a billed run sums token counts only, not request counts", () => {
    const r = parseRun(BILLED_RUN)!;
    expect(r.tokens).toBe(1150);
    expect(r.cost).toEqual({ costs: { USD: 1234 }, unpriced: [] });
  });

  it("drops a malformed currency or a non-integer amount", () => {
    const r = parseRun({ ...RUN, cost: { costs: { usd: 1, GBP: 1.5, EUR: 7 }, unpriced: "x" } })!;
    expect(r.cost).toEqual({ costs: { EUR: 7 }, unpriced: [] });
  });

  it("refuses a run with no id or start", () => {
    expect(parseRun({ ...RUN, run_id: 5 })).toBeNull();
    expect(parseRun({ ...RUN, started_at: undefined })).toBeNull();
  });

  it("tokenTotal: absent is undefined, junk is 0", () => {
    expect(tokenTotal(undefined)).toBeUndefined();
    expect(tokenTotal({ a: "x", b: { input: -1, output: 2.5 } })).toBe(0);
  });

  it("parseSummary refuses a body without rows or totals", () => {
    expect(parseSummary({ rows: [] })).toBeNull();
    expect(parseSummary({ totals: ROW })).toBeNull();
  });
});

describe("nextOffsetFromLink", () => {
  it("reads rel=next among several links", () => {
    expect(nextOffsetFromLink('</x?offset=0>; rel="prev", </x?limit=50&offset=150>; rel="next"')).toBe(150);
    expect(nextOffsetFromLink("</x?offset=50>; rel=next")).toBe(50);
  });
  it("is null for no header, no next, a bad offset or one past the server's cap", () => {
    expect(nextOffsetFromLink(null)).toBeNull();
    expect(nextOffsetFromLink('</x?offset=50>; rel="prev"')).toBeNull();
    expect(nextOffsetFromLink('</x?offset=-1>; rel="next"')).toBeNull();
    expect(nextOffsetFromLink('</x?offset=5001>; rel="next"')).toBeNull();
  });
});

describe("runsUrl", () => {
  it("encodes the slug and refuses a path-shaped one", () => {
    expect(runsUrl("a b", "", {})).toMatch(/\/projects\/a%20b\/agent-runs$/);
    expect(() => runsUrl("..", "", {})).toThrow(AgentRunRequestError);
    expect(() => runsUrl("a/b", "/summary", {})).toThrow(AgentRunRequestError);
    expect(() => runsUrl("", "", {})).toThrow(AgentRunRequestError);
  });
});

describe("gap coverage: 401 recovery", () => {
  const OPTS = { from: "a", to: "b" };
  beforeEach(() => {
    vi.mocked(recoverFromUnauthorized).mockClear();
  });
  afterEach(() => {
    vi.mocked(recoverFromUnauthorized).mockReset().mockResolvedValue(undefined);
    vi.mocked(isCognitoConfigured).mockReset().mockReturnValue(true);
  });

  it("a 401 that recovers retries once and returns the second answer", async () => {
    vi.mocked(recoverFromUnauthorized).mockResolvedValueOnce("fresh" as never);
    const f = stubFetch([401, "{}"], [200, JSON.stringify([RUN]), { "X-Has-More": "false" }]);
    const page = await fetchAgentRuns("p", OPTS);
    expect(page.runs).toHaveLength(1);
    expect(f).toHaveBeenCalledTimes(2);
    expect(recoverFromUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("a 401 after the one retry is signed_out, with no third request", async () => {
    vi.mocked(recoverFromUnauthorized).mockResolvedValue("fresh" as never);
    const f = stubFetch([401, "{}"], [401, JSON.stringify({ message: "server words" })]);
    const err = await fetchAgentRuns("p", OPTS).catch((e) => e);
    expect(err).toBeInstanceOf(AgentRunRequestError);
    expect(err.kind).toBe("signed_out");
    expect(f).toHaveBeenCalledTimes(2);
    expect(recoverFromUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("a 401 that cannot be recovered is signed_out after one request", async () => {
    const f = stubFetch([401, "{}"]);
    await expect(fetchAgentRunSummary("p", OPTS)).rejects.toMatchObject({ kind: "signed_out" });
    expect(f).toHaveBeenCalledTimes(1);
    expect(recoverFromUnauthorized).toHaveBeenCalledTimes(1);
  });
});

describe("gap coverage: 403 and 422 discrimination", () => {
  const kindOf = async (resp: Resp) => {
    stubFetch(resp);
    return (await fetchAgentRuns("p", { from: "a", to: "b" }).catch((e) => e)).kind;
  };
  it("a 403 with an empty body is the WAF, not a forbidden", async () => {
    expect(await kindOf([403, ""])).toBe("blocked");
  });
  it("a 403 whose body is JSON without a message is still forbidden", async () => {
    expect(await kindOf([403, "{}"])).toBe("forbidden");
  });
  it("a 403 whose body is a JSON scalar or non-JSON text is not trusted as the server's", async () => {
    expect(await kindOf([403, "Forbidden"])).toBe("blocked");
  });
  it("a 422 with a non-JSON body is invalid, not too_many_runs", async () => {
    expect(await kindOf([422, "too_many_runs"])).toBe("invalid");
  });
  it("only the exact code too_many_runs is the narrow-the-range 422", async () => {
    expect(await kindOf([422, JSON.stringify({ code: "too_many_runs_x" })])).toBe("invalid");
    expect(await kindOf([422, JSON.stringify({ code: "TOO_MANY_RUNS" })])).toBe("invalid");
    expect(await kindOf([422, JSON.stringify({ errors: { code: "too_many_runs" } })])).toBe("invalid");
    expect(await kindOf([422, JSON.stringify({ code: "too_many_runs" })])).toBe("too_many_runs");
  });
  it("a too_many_runs 422 on the summary route is the same kind", async () => {
    stubFetch([422, JSON.stringify({ code: "too_many_runs", message: "x" })]);
    await expect(fetchAgentRunSummary("p", { from: "a", to: "b" })).rejects.toMatchObject({ kind: "too_many_runs" });
  });
});

describe("gap coverage: money is never invented", () => {
  it("a summary with no billing has no money key on the totals or on any row", async () => {
    stubFetch([200, JSON.stringify(SUMMARY)]);
    const s = await fetchAgentRunSummary("p", { from: "a", to: "b" });
    for (const r of [s.totals, ...s.rows]) {
      expect(r).not.toHaveProperty("tokens");
      expect(r).not.toHaveProperty("cost");
      expect(r).not.toHaveProperty("human_wait_seconds");
    }
  });
  it("a run list with no billing has no money key on any run", async () => {
    stubFetch([200, JSON.stringify([RUN, { ...RUN, run_id: "r-2" }])]);
    const page = await fetchAgentRuns("p", { from: "a", to: "b" });
    expect(page.runs).toHaveLength(2);
    for (const r of page.runs) {
      expect(Object.keys(r)).not.toContain("tokens");
      expect(Object.keys(r)).not.toContain("cost");
    }
  });
  it("a junk usage or cost (wrong type) yields no money key", () => {
    for (const bad of ["x", 5, null, [], true]) {
      const r = parseRun({ ...RUN, usage: bad, cost: bad })!;
      expect(r).not.toHaveProperty("tokens");
      expect(r).not.toHaveProperty("cost");
    }
    expect(parseRun({ ...RUN, cost: { costs: [] } })).not.toHaveProperty("cost");
  });
  it("summary: human_wait_seconds is copied only when a count", () => {
    const t = (v: unknown) => parseSummary({ rows: [], totals: { ...ROW, human_wait_seconds: v } })!.totals;
    expect(t(0).human_wait_seconds).toBe(0);
    expect(t(-1)).not.toHaveProperty("human_wait_seconds");
    expect(t("5")).not.toHaveProperty("human_wait_seconds");
    expect(t(null)).not.toHaveProperty("human_wait_seconds");
  });
});

describe("gap coverage: paging is followed, never computed", () => {
  it("nextOffset is the Link's value even when it is not offset + limit", async () => {
    stubFetch([200, JSON.stringify([RUN]), { "X-Has-More": "true", Link: '</x?limit=50&offset=120>; rel="next"' }]);
    const page = await fetchAgentRuns("p", { from: "a", to: "b", offset: 50 });
    expect(page.nextOffset).toBe(120);
  });
  it("X-Has-More true with no Link gives no next offset (nothing is guessed)", async () => {
    stubFetch([200, JSON.stringify([RUN]), { "X-Has-More": "true" }]);
    const page = await fetchAgentRuns("p", { from: "a", to: "b", offset: 50 });
    expect(page).toMatchObject({ hasMore: true, nextOffset: null });
  });
  it("a Link without X-Has-More true is ignored", async () => {
    stubFetch([200, JSON.stringify([RUN]), { Link: '</x?offset=50>; rel="next"' }]);
    const page = await fetchAgentRuns("p", { from: "a", to: "b" });
    expect(page).toMatchObject({ hasMore: false, nextOffset: null });
  });
  it("the cap: 5000 is followed, 5001 and 5050 are not", () => {
    expect(nextOffsetFromLink('</x?offset=5000>; rel="next"')).toBe(5000);
    expect(nextOffsetFromLink('</x?offset=5050>; rel="next"')).toBeNull();
    expect(nextOffsetFromLink('</x?offset=999999>; rel="next"')).toBeNull();
    expect(nextOffsetFromLink('</x?offset=1e3>; rel="next"')).toBeNull();
    expect(nextOffsetFromLink('</x?offset=>; rel="next"')).toBeNull();
    expect(nextOffsetFromLink('</x?limit=50>; rel="next"')).toBeNull();
  });
  it("a next link with an absolute URL or an extra param still reads the offset", () => {
    expect(nextOffsetFromLink('<https://api.example/api/v1/p/agent-runs?offset=250&limit=50>; rel="next"; title="n"')).toBe(250);
  });
});

it("never keeps the server's message on the error (security P2)", async () => {
  stubFetch([403, JSON.stringify({ message: "<b>server text</b>" })]);
  const e = await fetchAgentRuns("p", { from: "a", to: "b" }).catch((x) => x);
  expect(e.kind).toBe("forbidden");
  expect(e.message).not.toContain("server text");
  expect(e.message).toBe("Agent-run read failed with status 403");
});
