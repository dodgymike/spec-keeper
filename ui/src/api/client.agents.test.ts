/**
 * Tests for the two admin-agent client calls added in UI-9 (getAgents /
 * getAgentStats). Stubs global `fetch` (Cognito is unconfigured under vitest, so
 * `getToken` short-circuits to the dev-token path and makes no auth round-trip),
 * mirroring the fake-transport style of the other lib suites — runs under the
 * default node env, no jsdom.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AdminAgent, AdminAgentStats } from "./types";
import { getAgents, getAgentStats } from "./client";

function stubFetch(status: number, body: unknown) {
  const fn = vi.fn().mockResolvedValue({
    status,
    ok: status >= 200 && status < 300,
    text: () => Promise.resolve(JSON.stringify(body)),
  } as unknown as Response);
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as unknown as { fetch?: unknown }).fetch;
});

describe("getAgents", () => {
  it("GETs /api/v1/admin/agents and returns the inventory", async () => {
    const payload: AdminAgent[] = [
      {
        username: "planner@agents.spec-server.internal",
        email: "planner@agents.spec-server.internal",
        slug: "planner",
        enabled: true,
        status: "active",
        groups: ["spec-writers"],
        created_at: null,
        enrollments: [],
      },
    ];
    const fetchMock = stubFetch(200, payload);
    const out = await getAgents();
    expect(out).toEqual(payload);
    const [url, opts] = fetchMock.mock.calls[0];
    expect(String(url)).toContain("/api/v1/admin/agents");
    expect((opts as { method?: string }).method).toBe("GET");
  });
});

describe("getAgentStats", () => {
  it("GETs /api/v1/admin/agents/stats and returns the stats bundle", async () => {
    const payload: AdminAgentStats = {
      agents: [],
      projects: [],
      totals: {
        total_agents: 0,
        enabled: 0,
        disabled: 0,
        enrollments_active: 0,
        enrollments_revoked: 0,
      },
    };
    const fetchMock = stubFetch(200, payload);
    const out = await getAgentStats();
    expect(out).toEqual(payload);
    expect(String(fetchMock.mock.calls[0][0])).toContain("/api/v1/admin/agents/stats");
  });

  it("surfaces a non-2xx as an ApiError", async () => {
    stubFetch(501, { message: "not configured" });
    await expect(getAgentStats()).rejects.toMatchObject({ status: 501 });
  });
});
