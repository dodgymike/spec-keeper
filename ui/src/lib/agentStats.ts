/**
 * Pure helpers for the admin Agents view (UI-9).
 *
 * The admin Agents panel is now driven by two SERVER-authoritative endpoints —
 * `GET /api/v1/admin/agents` (inventory) and `GET /api/v1/admin/agents/stats`
 * (activity + totals + per-project rollup) — instead of the old client-side
 * fan-out that walked every project's tasks and notes (`computeAgentStats`).
 * These helpers are the small, side-effect-free mapping/merge logic between those
 * two payloads and the render model, kept here so they can be unit-tested under
 * vitest's default (node) environment without a DOM (mirrors `deltaCache`).
 */
import type {
  AdminAgent,
  AdminAgentStat,
  AdminAgentStats,
  AdminUser,
  AdminUserStatus,
} from "../api/types";

/** The per-card render model: an agent joined to its server-computed stat row. */
export interface AgentCardModel {
  username: string;
  slug: string;
  email: string | null;
  enabled: boolean;
  status: AdminUserStatus;
  groups: string[];
  /** Enrollment rows whose status is still `active`. */
  activeEnrollments: number;
  /** All enrollment rows the server joined to this agent. */
  totalEnrollments: number;
  /** The server stat row for this slug, or null when stats are unavailable. */
  stat: AdminAgentStat | null;
}

/**
 * Merge the server agent inventory with the server stats bundle into one ordered
 * list of card models. Each agent is keyed to its stat row by `slug` (both derive
 * from the same server-side inventory, so every agent normally has a row); a
 * missing row degrades to `stat: null` (the card shows dashes). Enrollment counts
 * come straight off the inventory's LEFT-JOINed rows.
 */
export function buildAgentCards(
  agents: AdminAgent[],
  stats: AdminAgentStats | null,
): AgentCardModel[] {
  const bySlug = new Map<string, AdminAgentStat>();
  if (stats) {
    for (const s of stats.agents) bySlug.set(s.slug, s);
  }
  return agents.map((a) => ({
    username: a.username,
    slug: a.slug,
    email: a.email,
    enabled: a.enabled,
    status: a.status,
    groups: a.groups,
    activeEnrollments: a.enrollments.filter((e) => e.status === "active").length,
    totalEnrollments: a.enrollments.length,
    stat: bySlug.get(a.slug) ?? null,
  }));
}

/**
 * Fallback agent inventory derived from the pool-users list via the email-domain
 * heuristic — used ONLY when the authoritative `GET /admin/agents` endpoint
 * itself fails, so a transient inventory outage still shows the roster (with no
 * enrollment metadata). `isAgent`/`agentSlug` are injected so this stays pure and
 * free of `import.meta.env`.
 */
export function agentsFromUsers(
  users: AdminUser[],
  isAgent: (u: AdminUser) => boolean,
  agentSlug: (u: AdminUser) => string,
): AdminAgent[] {
  return users.filter(isAgent).map((u) => ({
    username: u.username,
    email: u.email,
    slug: agentSlug(u),
    enabled: u.enabled,
    status: u.status,
    groups: u.groups,
    created_at: u.created_at,
    enrollments: [],
  }));
}
