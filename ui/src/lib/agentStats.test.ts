/**
 * Unit tests for the admin Agents view mapping helpers (UI-9).
 *
 * These cover the pure merge/fallback logic that replaced the old client-side
 * `computeAgentStats` fan-out: joining the server inventory to the server stats
 * bundle (`buildAgentCards`) and the email-domain fallback roster
 * (`agentsFromUsers`). Pure logic only — runs under vitest's default node env
 * without jsdom, mirroring `deltaCache.test.ts`.
 */
import { describe, expect, it } from "vitest";

import type { AdminAgent, AdminAgentStats, AdminUser } from "../api/types";
import { agentsFromUsers, buildAgentCards } from "./agentStats";

function agent(over: Partial<AdminAgent> = {}): AdminAgent {
  return {
    username: "planner@agents.spec-server.internal",
    email: "planner@agents.spec-server.internal",
    slug: "planner",
    enabled: true,
    status: "active",
    groups: ["spec-writers"],
    created_at: "2026-07-01T00:00:00Z",
    enrollments: [],
    ...over,
  };
}

const STATS: AdminAgentStats = {
  agents: [
    {
      slug: "planner",
      username: "planner@agents.spec-server.internal",
      email: "planner@agents.spec-server.internal",
      enabled: true,
      active: 2,
      completed: 5,
      tokens: 12345,
      last_active: "2026-07-20T10:00:00Z",
    },
  ],
  projects: [{ slug: "spec-server", active: 2, completed: 5, tokens: 12345 }],
  totals: {
    total_agents: 1,
    enabled: 1,
    disabled: 0,
    enrollments_active: 1,
    enrollments_revoked: 0,
  },
};

describe("buildAgentCards", () => {
  it("joins each agent to its stat row by slug", () => {
    const cards = buildAgentCards([agent()], STATS);
    expect(cards).toHaveLength(1);
    expect(cards[0].slug).toBe("planner");
    expect(cards[0].stat?.active).toBe(2);
    expect(cards[0].stat?.completed).toBe(5);
    expect(cards[0].stat?.tokens).toBe(12345);
  });

  it("counts active vs total enrollments off the joined rows", () => {
    const a = agent({
      enrollments: [
        { project_slug: "p1", role: "writer", status: "active", created_at: 1, expires_at: 2 },
        { project_slug: "p2", role: "reader", status: "revoked", created_at: 1, expires_at: 2 },
      ],
    });
    const [card] = buildAgentCards([a], STATS);
    expect(card.activeEnrollments).toBe(1);
    expect(card.totalEnrollments).toBe(2);
  });

  it("degrades to a null stat when the agent has no matching row", () => {
    const [card] = buildAgentCards([agent({ slug: "orphan" })], STATS);
    expect(card.stat).toBeNull();
  });

  it("degrades every card to a null stat when stats are unavailable", () => {
    const [card] = buildAgentCards([agent()], null);
    expect(card.stat).toBeNull();
    expect(card.slug).toBe("planner");
  });

  it("preserves inventory order", () => {
    const cards = buildAgentCards(
      [agent({ username: "b", slug: "b" }), agent({ username: "a", slug: "a" })],
      STATS,
    );
    expect(cards.map((c) => c.slug)).toEqual(["b", "a"]);
  });
});

describe("agentsFromUsers (fallback roster)", () => {
  const users: AdminUser[] = [
    {
      username: "planner@agents.spec-server.internal",
      email: "planner@agents.spec-server.internal",
      enabled: true,
      status: "active",
      groups: ["spec-writers"],
      created_at: null,
    },
    {
      username: "alice@example.com",
      email: "alice@example.com",
      enabled: true,
      status: "active",
      groups: ["spec-admins"],
      created_at: null,
    },
  ];

  const isAgent = (u: AdminUser) =>
    (u.email ?? u.username).toLowerCase().endsWith("@agents.spec-server.internal");
  const agentSlug = (u: AdminUser) => (u.email ?? u.username).split("@")[0].toLowerCase();

  it("keeps only agent-domain users and derives slug + empty enrollments", () => {
    const out = agentsFromUsers(users, isAgent, agentSlug);
    expect(out).toHaveLength(1);
    expect(out[0].slug).toBe("planner");
    expect(out[0].enrollments).toEqual([]);
    expect(out[0].enabled).toBe(true);
  });

  it("returns an empty roster when no user is on the agent domain", () => {
    expect(agentsFromUsers([users[1]], isAgent, agentSlug)).toEqual([]);
  });
});
