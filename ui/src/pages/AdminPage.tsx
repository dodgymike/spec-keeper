import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import {
  ApiError,
  approveUser,
  blockUser,
  deleteUser,
  demoteUser,
  getAgents,
  getAgentStats,
  listAdminUsers,
  listEnrollments,
  listInvites,
  listMembers,
  listProjects,
  mintEnrollment,
  mintInvite,
  promoteUser,
  removeMember,
  revokeEnrollment,
  unblockUser,
} from "../api/client";
import type {
  AdminAgent,
  AdminAgentStats,
  AdminUnblockResult,
  AdminUser,
  ApproveGroup,
  Enrollment,
  EnrollmentMint,
  Invite,
  InviteMint,
  Member,
  MemberRole,
  Project,
} from "../api/types";
import { listProjectClients, type ProjectClient } from "../api/rates";
import { useAuth } from "../auth/AuthContext";
import { adminGroup, isAdminUser, isWriterUser, writeGroup } from "../auth/session";
import { Badge } from "../components/Badge";
import { Card } from "../components/Card";
import { StatChip } from "../components/StatChip";
import { formatRelativeTime, useLiveRefresh } from "../hooks/useLiveRefresh";
import { agentsFromUsers, buildAgentCards } from "../lib/agentStats";
import {
  INVITE_MAX_TTL_DAYS,
  emptyInviteForm,
  inviteAccessLabel,
  inviteBody,
  inviteFormProblem,
  inviteKinds,
  inviteStage,
  managedSlugs,
  type InviteFormState,
} from "../lib/inviteForm";
import "./AdminPage.css";

/** Admin data changes rarely; a slower background refresh than the boards. */
const AUTO_REFRESH_MS = 60_000;

type Tab = "users" | "agents" | "enrollments" | "invites";

/**
 * DNS-style domain the pool uses to synthesise agent usernames/emails
 * (`<slug>@<domain>`), matching Terraform's `agent_username_domain`. A pool
 * that changed it sets `VITE_AGENT_EMAIL_DOMAIN`. Used to tell agent users
 * (AI coding agents - Cognito users too) apart from humans.
 */
function agentEmailDomain(): string {
  const value = import.meta.env.VITE_AGENT_EMAIL_DOMAIN;
  return value && value.trim() !== "" ? value.trim().toLowerCase() : "agents.spec-server.internal";
}

/** True when a pool user is an AI agent (synthetic `<slug>@<agent-domain>` identity). */
function isAgent(user: AdminUser): boolean {
  const suffix = `@${agentEmailDomain()}`;
  const email = (user.email ?? "").toLowerCase();
  return email.endsWith(suffix) || user.username.toLowerCase().endsWith(suffix);
}

/** An agent's task/note attribution slug - the local part of its synthetic email. */
function agentSlug(user: AdminUser): string {
  const source = user.email || user.username;
  const at = source.indexOf("@");
  return (at >= 0 ? source.slice(0, at) : source).toLowerCase();
}

type UsersState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ready"; users: AdminUser[] };

/** The server-authoritative agent inventory (GET /admin/agents). */
type AgentsState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ready"; agents: AdminAgent[] };

/** The server-computed agent stats bundle (GET /admin/agents/stats). */
type AgentStatsState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ready"; stats: AdminAgentStats };

type InvitesState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ready"; invites: Invite[] };

const TABS: ReadonlyArray<{ id: Tab; label: string }> = [
  { id: "users", label: "Users" },
  { id: "agents", label: "Agents" },
  { id: "enrollments", label: "Enrollments" },
  { id: "invites", label: "Invites" },
];

/**
 * Admin console (HA-5-UI + UI-9): user lifecycle, agent management + stats, and
 * invite minting. Gated on the signed-in user's `spec-admins` group - the nav
 * link is only shown to admins and this page refuses to render for non-admins,
 * but the server re-checks the group on every call (the real boundary).
 */
export function AdminPage() {
  const { user } = useAuth();
  const [tab, setTab] = useState<Tab>("users");
  const { reload, refresh, lastUpdated, markUpdated, now } = useLiveRefresh(AUTO_REFRESH_MS);

  // Roving-tabindex keyboard model for the tablist (WAI-ARIA APG): the active
  // tab is the single tab stop; Arrow/Home/End move focus + selection.
  const tabRefs = useRef<Partial<Record<Tab, HTMLButtonElement | null>>>({});
  function onTabKeyDown(event: KeyboardEvent<HTMLButtonElement>) {
    const order = TABS.map((t) => t.id);
    const index = order.indexOf(tab);
    let next: Tab | null = null;
    if (event.key === "ArrowRight") next = order[(index + 1) % order.length];
    else if (event.key === "ArrowLeft") next = order[(index - 1 + order.length) % order.length];
    else if (event.key === "Home") next = order[0];
    else if (event.key === "End") next = order[order.length - 1];
    if (next) {
      event.preventDefault();
      setTab(next);
      tabRefs.current[next]?.focus();
    }
  }

  const [usersState, setUsersState] = useState<UsersState>({ status: "loading" });

  const admin = isAdminUser(user);
  useEffect(() => {
    if (!admin) return;
    let cancelled = false;
    setUsersState({ status: "loading" });
    listAdminUsers()
      .then((users) => {
        if (cancelled) return;
        setUsersState({ status: "ready", users });
        markUpdated();
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setUsersState({
            status: "error",
            error: error instanceof Error ? error : new Error(String(error)),
          });
        }
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reload, admin]);

  if (!admin) {
    // ACCESS-10: a manager is not an admin but can invite people to the
    // projects they manage. Any writer sees the form; the server decides.
    if (isWriterUser(user)) {
      return (
        <section className="admin-page">
          <header className="admin-page__header">
            <div>
              <h1 className="admin-page__title">Invite people</h1>
              <p className="admin-page__subtitle">
                Invite staff to projects you manage, or a contact at one of your clients.
              </p>
            </div>
          </header>
          <InvitesPanel reload={reload} onChanged={refresh} isAdmin={false} sub={user?.sub} />
        </section>
      );
    }
    return (
      <section className="admin-page">
        <h1 className="admin-page__title">Admin</h1>
        <Card className="admin-page__error">
          <p>Requires the {adminGroup()} group.</p>
        </Card>
      </section>
    );
  }

  return (
    <section className="admin-page">
      <header className="admin-page__header">
        <div>
          <h1 className="admin-page__title">Admin</h1>
          <p className="admin-page__subtitle">User lifecycle, agents, and invites.</p>
        </div>
        <div className="admin-page__header-controls">
          {lastUpdated !== null && (
            <span className="admin-page__updated">Updated {formatRelativeTime(now - lastUpdated)}</span>
          )}
          <button type="button" className="admin-page__refresh-button" onClick={refresh}>
            Refresh
          </button>
        </div>
      </header>

      <div className="admin-page__tabs" role="tablist" aria-label="Admin sections">
        {TABS.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            id={`admin-tab-${t.id}`}
            aria-selected={tab === t.id}
            aria-controls={`admin-panel-${t.id}`}
            tabIndex={tab === t.id ? 0 : -1}
            ref={(el) => {
              tabRefs.current[t.id] = el;
            }}
            className={tab === t.id ? "admin-page__tab admin-page__tab--active" : "admin-page__tab"}
            onClick={() => setTab(t.id)}
            onKeyDown={onTabKeyDown}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === "users" && (
        <div role="tabpanel" id="admin-panel-users" aria-labelledby="admin-tab-users">
          <UsersPanel state={usersState} onChanged={refresh} />
        </div>
      )}
      {tab === "agents" && (
        <div role="tabpanel" id="admin-panel-agents" aria-labelledby="admin-tab-agents">
          <AgentsPanel state={usersState} reload={reload} now={now} onChanged={refresh} />
        </div>
      )}
      {tab === "enrollments" && (
        <div role="tabpanel" id="admin-panel-enrollments" aria-labelledby="admin-tab-enrollments">
          <EnrollmentsPanel reload={reload} onChanged={refresh} />
        </div>
      )}
      {tab === "invites" && (
        <div role="tabpanel" id="admin-panel-invites" aria-labelledby="admin-tab-invites">
          <InvitesPanel reload={reload} onChanged={refresh} isAdmin sub={user?.sub} />
        </div>
      )}
    </section>
  );
}

// -------------------------------------------------------------------------
// Shared: a row-action runner that surfaces the server's message (incl. the
// 409 self/last-admin guardrails) into an aria-live region.
// -------------------------------------------------------------------------

function useRowAction(onChanged: () => void) {
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<{ text: string; kind: "ok" | "error" } | null>(null);

  const run = useCallback(
    async <T,>(
      id: string,
      label: string | ((result: T) => string),
      action: () => Promise<T>,
      confirmText?: string
    ) => {
      if (confirmText && !window.confirm(confirmText)) return;
      setBusy(id);
      setMessage(null);
      try {
        const result = await action();
        const text = typeof label === "function" ? label(result) : `${label}.`;
        setMessage({ text, kind: "ok" });
        onChanged();
      } catch (error) {
        const text =
          error instanceof ApiError
            ? error.message
            : error instanceof Error
              ? error.message
              : String(error);
        setMessage({ text, kind: "error" });
      } finally {
        setBusy(null);
      }
    },
    [onChanged]
  );

  return { busy, message, run };
}

function ActionMessage({ message }: { message: { text: string; kind: "ok" | "error" } | null }) {
  return (
    <p
      className={
        message?.kind === "error"
          ? "admin-page__action-msg admin-page__action-msg--error"
          : "admin-page__action-msg"
      }
      role="status"
      aria-live="polite"
    >
      {message?.text ?? ""}
    </p>
  );
}

/**
 * Post-unblock toast (HA-5-UNBLOCK). Unblock re-enables the account but
 * deliberately does NOT restore the `spec-*` groups block/reject stripped, so
 * say what access the user actually has now rather than implying they are back:
 * `needs_approval` means enabled-but-authorized-for-nothing until an admin
 * approves. `undefined` covers an older API still answering 204 during a deploy
 * skew — report only what we know instead of throwing on a successful call.
 */
function unblockMessage(name: string, result: AdminUnblockResult | undefined): string {
  if (!result) return `Unblocked ${name}.`;
  // Deliberately NOT "Approve to restore access": in the Agents panel Approve
  // grants exactly the group an agent needs, but for a human the generic
  // Approve grants the default read-only group only (app/blueprints/admin.py:727)
  // — it does not return them to a prior spec-writers/spec-admins level. Saying
  // "restore" would overstate what one click does.
  if (result.needs_approval) return `Unblocked ${name}. No groups — grant access with Approve/Promote.`;
  return `Unblocked ${name}. Groups: ${result.groups.join(", ")}.`;
}

function UserStatusBadge({ user }: { user: Pick<AdminUser, "enabled" | "status"> }) {
  if (!user.enabled) return <Badge label="blocked" status="blocked" />;
  if (user.status === "active") return <Badge label="active" status="done" />;
  return <Badge label="pending" status="todo" />;
}

// -------------------------------------------------------------------------
// Users panel
// -------------------------------------------------------------------------

/**
 * True ONLY for ACCESS-8's refusal of `human: true` for a client contact (409,
 * "This user is a client contact; do not mark them human..."): the one 409 a
 * retry without `human` resolves. Other approve 409s also mention client
 * contacts (a voided grant, "cannot also be a client contact") and must NOT
 * match: retrying those without `human` would do something else. Exported for
 * the test.
 */
export function isClientContactRefusal(err: unknown): boolean {
  return (
    err instanceof ApiError &&
    err.status === 409 &&
    /is a client contact; do not mark them human/i.test(err.message)
  );
}

/** Shown when that happens; the row then offers the client-contact approve. */
export function clientContactPrompt(who: string): string {
  return `${who} signed up with a client invite. Use "Approve as client contact".`;
}

function UsersPanel({ state, onChanged }: { state: UsersState; onChanged: () => void }) {
  const [pendingOnly, setPendingOnly] = useState(false);
  // ACCESS-10: the one user whose plain approve the server refused as a client contact.
  const [clientRetry, setClientRetry] = useState<string | null>(null);
  const { busy, message, run } = useRowAction(onChanged);

  if (state.status === "loading") return <PanelSkeleton label="Loading users" />;
  if (state.status === "error") return <PanelError message={state.error.message} />;

  const humans = state.users.filter((u) => !isAgent(u));
  const shown = pendingOnly ? humans.filter((u) => u.status === "pending") : humans;

  return (
    <div className="admin-panel">
      <div className="admin-panel__toolbar">
        <label className="admin-panel__filter">
          <input type="checkbox" checked={pendingOnly} onChange={(e) => setPendingOnly(e.target.checked)} />
          Pending only
        </label>
      </div>
      <ActionMessage message={message} />
      {shown.length === 0 ? (
        <Card>
          <p>No users.</p>
        </Card>
      ) : (
        <div className="admin-table__scroll">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">User</th>
                <th scope="col">Status</th>
                <th scope="col">Groups</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((u) => {
                const isRowBusy = busy === u.username;
                return (
                  <tr key={u.username} aria-busy={isRowBusy}>
                    <td>
                      <span className="admin-table__user">{u.email ?? u.username}</span>
                      {u.email && u.email !== u.username ? (
                        <span className="admin-table__sub">{u.username}</span>
                      ) : null}
                    </td>
                    <td>
                      <UserStatusBadge user={u} />
                    </td>
                    <td className="admin-table__groups">{u.groups.length ? u.groups.join(", ") : "-"}</td>
                    <td className="admin-table__actions">
                      {u.status === "pending" && clientRetry !== u.username ? (
                        <button
                          type="button"
                          disabled={isRowBusy}
                          aria-label={`Approve ${u.email ?? u.username} as a person`}
                          onClick={() =>
                            // human: true — this panel lists humans only; it is the
                            // dashboard path that adds the spec-humans marker (53e2f746).
                            // Confirmed because the panel's isAgent filter is e-mail-based
                            // and an agent can rewrite its own e-mail. ACCESS-8 refuses it
                            // for a client contact (409); that one case is offered below.
                            void run(
                              u.username,
                              `Approved ${u.email ?? u.username}`,
                              async () => {
                                try {
                                  await approveUser(u.username, { human: true });
                                } catch (err) {
                                  if (isClientContactRefusal(err)) {
                                    setClientRetry(u.username);
                                    throw new Error(clientContactPrompt(u.email ?? u.username));
                                  }
                                  throw err;
                                }
                              },
                              `Approve ${u.email ?? u.username}? They get the access their invite gives, or spec-readers if it gave none. Adds spec-humans.`
                            )
                          }
                        >
                          Approve
                        </button>
                      ) : null}
                      {u.status === "pending" && clientRetry === u.username ? (
                        <button
                          type="button"
                          disabled={isRowBusy}
                          aria-label={`Approve ${u.email ?? u.username} as a client contact`}
                          onClick={() =>
                            // Offered only after the server said this user is a client
                            // contact: it gets the client group only, never spec-humans.
                            void run(
                              u.username,
                              `Approved ${u.email ?? u.username} as a client contact`,
                              async () => {
                                try {
                                  await approveUser(u.username, {});
                                } finally {
                                  // On failure the row falls back to plain Approve; if the
                                  // user is still a client contact that re-raises the refusal.
                                  setClientRetry(null);
                                }
                              },
                              `Approve ${u.email ?? u.username} as a client contact? They see only their client's work.`
                            )
                          }
                        >
                          Approve as client contact
                        </button>
                      ) : null}
                      {u.enabled ? (
                        <button
                          type="button"
                          disabled={isRowBusy}
                          onClick={() =>
                            void run(
                              u.username,
                              `Blocked ${u.username}`,
                              () => blockUser(u.username),
                              `Block ${u.username}? They lose access immediately.`
                            )
                          }
                        >
                          Block
                        </button>
                      ) : (
                        <button
                          type="button"
                          disabled={isRowBusy}
                          onClick={() =>
                            void run(
                              u.username,
                              (res: AdminUnblockResult | undefined) => unblockMessage(u.username, res),
                              () => unblockUser(u.username)
                            )
                          }
                        >
                          Unblock
                        </button>
                      )}
                      {u.groups.includes(adminGroup()) ? (
                        <button
                          type="button"
                          disabled={isRowBusy}
                          onClick={() => void run(u.username, `Demoted ${u.username}`, () => demoteUser(u.username))}
                        >
                          Demote
                        </button>
                      ) : (
                        <button
                          type="button"
                          disabled={isRowBusy}
                          onClick={() => void run(u.username, `Promoted ${u.username}`, () => promoteUser(u.username))}
                        >
                          Promote
                        </button>
                      )}
                      <button
                        type="button"
                        className="admin-table__danger"
                        disabled={isRowBusy}
                        onClick={() =>
                          void run(
                            u.username,
                            `Deleted ${u.username}`,
                            () => deleteUser(u.username),
                            `Delete ${u.username}? This permanently removes the account.`
                          )
                        }
                      >
                        Delete
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

// -------------------------------------------------------------------------
// Agents panel
// -------------------------------------------------------------------------

function AgentsPanel({
  state,
  reload,
  now,
  onChanged,
}: {
  state: UsersState;
  reload: number;
  now: number;
  onChanged: () => void;
}) {
  const [agentsState, setAgentsState] = useState<AgentsState>({ status: "loading" });
  const [statsState, setStatsState] = useState<AgentStatsState>({ status: "loading" });
  const { busy, message, run } = useRowAction(onChanged);

  // Authoritative inventory (GET /admin/agents): the Cognito↔enrollment join,
  // carrying enabled/status/enrollments straight from the server. Replaces the
  // old email-domain heuristic as the primary source of the agent list.
  useEffect(() => {
    let cancelled = false;
    setAgentsState({ status: "loading" });
    getAgents()
      .then((agents) => {
        if (!cancelled) setAgentsState({ status: "ready", agents });
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setAgentsState({
            status: "error",
            error: error instanceof Error ? error : new Error(String(error)),
          });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [reload]);

  // Server-computed stats (GET /admin/agents/stats): ONE call replaces the old
  // per-project listTasks/listProjectNotes fan-out — the storage-port reads page
  // to completion server-side, so there is no client FETCH_LIMIT truncation.
  useEffect(() => {
    let cancelled = false;
    setStatsState({ status: "loading" });
    getAgentStats()
      .then((stats) => {
        if (!cancelled) setStatsState({ status: "ready", stats });
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setStatsState({
            status: "error",
            error: error instanceof Error ? error : new Error(String(error)),
          });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [reload]);

  // Prefer the server inventory; fall back to the email-domain heuristic over the
  // pool users ONLY when the agents endpoint itself failed, so a transient
  // inventory outage still shows the roster (without enrollment metadata).
  const agents: AdminAgent[] =
    agentsState.status === "ready"
      ? agentsState.agents
      : state.status === "ready"
        ? agentsFromUsers(state.users, isAgent, agentSlug)
        : [];

  const stats = statsState.status === "ready" ? statsState.stats : null;
  const cards = useMemo(() => buildAgentCards(agents, stats), [agents, stats]);

  // Only block the whole panel on the FIRST inventory load with nothing to show;
  // a fallback roster or a later refresh keeps the cards on screen.
  if (agentsState.status === "loading" && agents.length === 0) {
    return <PanelSkeleton label="Loading agents" />;
  }
  if (agentsState.status === "error" && agents.length === 0) {
    return <PanelError message={agentsState.error.message} />;
  }

  return (
    <div className="admin-panel">
      <p className="admin-panel__note">
        Agents are Cognito users on the enrollment domain. Inventory and activity
        are computed server-side across every project — no client-side fan-out.
      </p>
      <ActionMessage message={message} />

      <AgentsTotals state={statsState} />

      {statsState.status === "error" ? (
        <p className="admin-page__action-msg admin-page__action-msg--error" role="status">
          Stats unavailable: {statsState.error.message}
        </p>
      ) : null}

      {cards.length === 0 ? (
        <Card>
          <p>No agent users.</p>
        </Card>
      ) : (
        <div className="admin-agents__grid">
          {cards.map((c) => {
            const s = c.stat;
            const isRowBusy = busy === c.username;
            const lastActiveMs = s?.last_active ? new Date(s.last_active).getTime() : null;
            return (
              <Card key={c.username} className="admin-agent-card">
                <div className="admin-agent-card__head">
                  <h2 className="admin-agent-card__name">{c.slug}</h2>
                  <UserStatusBadge user={c} />
                </div>
                <p className="admin-agent-card__groups">{c.groups.length ? c.groups.join(", ") : "no groups"}</p>
                <div className="admin-agent-card__stats">
                  <StatChip label="active" value={s ? s.active : "-"} status="in_progress" />
                  <StatChip label="completed" value={s ? s.completed : "-"} status="done" />
                  <StatChip label="tokens" value={s ? formatTokens(s.tokens) : "-"} />
                </div>
                <p className="admin-agent-card__enroll">
                  {c.totalEnrollments === 0
                    ? "No enrollments"
                    : `${c.activeEnrollments} active / ${c.totalEnrollments} enrollment${
                        c.totalEnrollments === 1 ? "" : "s"
                      }`}
                </p>
                <p className="admin-agent-card__last">
                  {lastActiveMs !== null && !Number.isNaN(lastActiveMs)
                    ? `Last active ${formatRelativeTime(now - lastActiveMs)}`
                    : statsState.status === "loading"
                      ? "Loading stats…"
                      : "No recent activity"}
                </p>
                <div className="admin-agent-card__actions">
                  {/* Re-grant for a group-less agent — the state block/reject leaves it in, and
                      where an unblocked agent lands (unblock never restores groups). Gated on
                      `enabled` so a still-BLOCKED agent can't be handed write access first:
                      unblock, then approve, keeps the privilege re-grant a deliberate last step. */}
                  {c.status === "pending" && c.enabled ? (
                    <button
                      type="button"
                      disabled={isRowBusy}
                      aria-label={`Approve ${c.slug} for ${writeGroup()}`}
                      onClick={() =>
                        void run(
                          c.username,
                          `Approved ${c.slug}`,
                          // `writeGroup()` is env-driven (string), while ApproveGroup is the
                          // union of the names the SERVER's AdminApproveIn currently validates
                          // (`OneOf(["spec-readers","spec-writers"])`, app/schemas.py). A pool
                          // that renamed AUTH_GROUP_WRITE would be rejected 422 by that
                          // validator, not by this cast — see AGENT_LOG.md (HA-5 follow-up).
                          () => approveUser(c.username, { group: writeGroup() as ApproveGroup }),
                          `Approve agent ${c.slug} (${c.username})? Grants ${writeGroup()} — it can claim and complete tasks.`
                        )
                      }
                    >
                      Approve ({writeGroup()})
                    </button>
                  ) : null}
                  {c.enabled ? (
                    <button
                      type="button"
                      disabled={isRowBusy}
                      onClick={() =>
                        void run(
                          c.username,
                          `Blocked ${c.slug}`,
                          () => blockUser(c.username),
                          `Block agent ${c.slug}? It can no longer authenticate.`
                        )
                      }
                    >
                      Block
                    </button>
                  ) : (
                    <button
                      type="button"
                      disabled={isRowBusy}
                      onClick={() =>
                        void run(
                          c.username,
                          (res: AdminUnblockResult | undefined) => unblockMessage(c.slug, res),
                          () => unblockUser(c.username)
                        )
                      }
                    >
                      Unblock
                    </button>
                  )}
                  <button
                    type="button"
                    className="admin-table__danger"
                    disabled={isRowBusy}
                    onClick={() =>
                      void run(
                        c.username,
                        `Deleted ${c.slug}`,
                        () => deleteUser(c.username),
                        `Delete agent ${c.slug}? This permanently removes the account.`
                      )
                    }
                  >
                    Delete
                  </button>
                </div>
              </Card>
            );
          })}
        </div>
      )}

      <AgentsProjectRollup state={statsState} />
    </div>
  );
}

/**
 * Pool-wide totals the old per-project fan-out could not cheaply produce: agent
 * counts (total / enabled / disabled) and enrollment health (active vs revoked).
 * Rendered as reused stat chips; silent while loading or on error (the panel
 * already surfaces the stats error banner).
 */
function AgentsTotals({ state }: { state: AgentStatsState }) {
  if (state.status !== "ready") return null;
  const t = state.stats.totals;
  return (
    <div className="admin-agents__totals" aria-label="Agent pool totals">
      <StatChip label="agents" value={t.total_agents} />
      <StatChip label="enabled" value={t.enabled} status="done" />
      <StatChip label="disabled" value={t.disabled} status="blocked" />
      <StatChip label="enrollments active" value={t.enrollments_active} status="in_progress" />
      <StatChip label="enrollments revoked" value={t.enrollments_revoked} status="todo" />
    </div>
  );
}

/**
 * Per-project rollup of agent activity (another total the client fan-out could
 * not cheaply produce). Rendered from the same single stats call; hidden until
 * ready and when there are no projects.
 */
function AgentsProjectRollup({ state }: { state: AgentStatsState }) {
  if (state.status !== "ready" || state.stats.projects.length === 0) return null;
  return (
    <>
      <h2 className="admin-page__section-title">Per-project activity</h2>
      <div className="admin-table__scroll">
        <table className="admin-table">
          <thead>
            <tr>
              <th scope="col">Project</th>
              <th scope="col">Active</th>
              <th scope="col">Completed</th>
              <th scope="col">Tokens</th>
            </tr>
          </thead>
          <tbody>
            {state.stats.projects.map((p) => (
              <tr key={p.slug}>
                <td>{p.slug}</td>
                <td>{p.active}</td>
                <td>{p.completed}</td>
                <td>{formatTokens(p.tokens)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

function formatTokens(n: number): string {
  if (n <= 0) return "0";
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${(n / 1000).toFixed(1)}k`;
  return `${(n / 1_000_000).toFixed(1)}M`;
}

// -------------------------------------------------------------------------
// Invite form (ACCESS-10). Pure render from props so it is SSR-testable; the
// panel owns the state and the calls.
// -------------------------------------------------------------------------

export type InviteScope =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; slugs: string[] };

export type InviteClients =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; clients: ProjectClient[] };

export interface InviteFieldsProps {
  isAdmin: boolean;
  form: InviteFormState;
  scope: InviteScope;
  clients: InviteClients;
  busy: boolean;
  problem: string | null;
  /** Show `problem` (after a submit attempt), as an alert under the button. */
  showProblem?: boolean;
  onChange: (patch: Partial<InviteFormState>) => void;
  onSubmit: (event: FormEvent) => void;
}

export function InviteFields({ isAdmin, form, scope, clients, busy, problem, showProblem = false, onChange, onSubmit }: InviteFieldsProps) {
  const kinds = inviteKinds(isAdmin);
  const needsProjects = form.kind === "staff" || form.kind === "manager";
  const slugs = scope.status === "ready" ? scope.slugs : [];
  return (
    <form className="admin-invite-mint__form admin-invite-mint__form--stacked" onSubmit={onSubmit} noValidate>
      <fieldset className="admin-invite-kind">
        <legend className="admin-field__label">What will they be able to do?</legend>
        <div className="admin-invite-kind__grid">
        {kinds.map((k) => (
          <label
            key={k.id}
            className={form.kind === k.id ? "admin-invite-kind__option admin-invite-kind__option--on" : "admin-invite-kind__option"}
          >
            <input
              type="radio"
              name="invite-kind"
              value={k.id}
              checked={form.kind === k.id}
              onChange={() => onChange({ kind: k.id })}
            />
            <span className="admin-invite-kind__text">
              <span className="admin-invite-kind__label">{k.label}</span>
              <span className="admin-invite-kind__hint">{k.hint}</span>
            </span>
          </label>
        ))}
        </div>
      </fieldset>

      <div className="admin-invite-mint__row">
        <label className="admin-field">
          <span className="admin-field__label">
            {form.kind === "plain" ? "Email (optional; locks the invite to this address)" : "Their email"}
          </span>
          <input
            type="email"
            className="admin-field__input"
            value={form.email}
            onChange={(e) => onChange({ email: e.target.value })}
            autoComplete="off"
            required={form.kind !== "plain"}
          />
        </label>
        <label className="admin-field">
          <span className="admin-field__label">Days to accept</span>
          <input
            type="number"
            min={1}
            max={INVITE_MAX_TTL_DAYS}
            className="admin-field__input admin-field__input--short"
            value={form.ttlDays}
            onChange={(e) => onChange({ ttlDays: e.target.value })}
          />
        </label>
        {form.kind === "plain" ? (
          <label className="admin-field admin-field--check">
            <input type="checkbox" checked={form.approved} onChange={(e) => onChange({ approved: e.target.checked })} />
            <span className="admin-field__label">Pre-approved (lands in spec-readers)</span>
          </label>
        ) : null}
      </div>

      {needsProjects ? (
        <fieldset className="admin-invite-projects">
          <legend className="admin-field__label">
            {form.kind === "manager" ? "Projects they will manage" : "Projects they will work on"}
          </legend>
          {scope.status === "loading" ? (
            <p className="admin-invite-note">Loading your projects…</p>
          ) : scope.status === "error" ? (
            <p className="admin-invite-note admin-invite-note--error" role="alert">{scope.message}</p>
          ) : slugs.length === 0 ? (
            <p className="admin-invite-note">
              {isAdmin ? "There are no projects yet." : "You do not manage any projects."}
            </p>
          ) : (
            <ul className="admin-invite-projects__list">
              {slugs.map((slug) => (
                <li key={slug}>
                  <label className="admin-field admin-field--check">
                    <input
                      type="checkbox"
                      checked={form.projects.includes(slug)}
                      onChange={(e) =>
                        onChange({
                          projects: e.target.checked
                            ? [...form.projects, slug]
                            : form.projects.filter((s) => s !== slug),
                        })
                      }
                    />
                    <span>{slug}</span>
                  </label>
                </li>
              ))}
            </ul>
          )}
        </fieldset>
      ) : null}

      {form.kind === "client" ? (
        <div className="admin-invite-mint__row">
          <label className="admin-field">
            <span className="admin-field__label">Project the client is on</span>
            <select
              className="admin-field__input"
              value={form.clientProject}
              onChange={(e) => onChange({ clientProject: e.target.value, clientId: "" })}
            >
              <option value="">Choose a project</option>
              {slugs.map((slug) => (
                <option key={slug} value={slug}>
                  {slug}
                </option>
              ))}
            </select>
          </label>
          <label className="admin-field">
            <span className="admin-field__label">Client</span>
            <select
              className="admin-field__input"
              value={form.clientId}
              disabled={clients.status !== "ready"}
              onChange={(e) => onChange({ clientId: e.target.value })}
            >
              <option value="">
                {clients.status === "loading" ? "Loading clients…" : "Choose a client"}
              </option>
              {clients.status === "ready"
                ? clients.clients
                    .filter((cl) => cl.archived_at === null)
                    .map((cl) => (
                      <option key={cl.public_id} value={cl.public_id}>
                        {cl.name}
                      </option>
                    ))
                : null}
            </select>
          </label>
          {clients.status === "error" ? (
            <p className="admin-invite-note admin-invite-note--error" role="alert">{clients.message}</p>
          ) : null}
          {clients.status === "ready" && clients.clients.every((cl) => cl.archived_at !== null) ? (
            <p className="admin-invite-note">No clients on this project.</p>
          ) : null}
          <p className="admin-invite-note">
            They see this client&apos;s work on every project the client is on. You need billing access on all
            of those projects to send this.
          </p>
        </div>
      ) : null}

      {form.kind !== "plain" ? (
        <p className="admin-invite-note">
          After they sign up, an admin approves them; their access starts then.
        </p>
      ) : null}

      <button
        type="submit"
        className="admin-invite-mint__submit"
        aria-busy={busy}
        disabled={busy}
        aria-disabled={problem !== null || undefined}
        aria-describedby={showProblem && problem ? "invite-problem" : undefined}
      >
        Create invite
      </button>
      {showProblem && problem ? (
        <p className="admin-invite-note admin-invite-note--error" id="invite-problem" role="alert">
          {problem}
        </p>
      ) : null}
    </form>
  );
}

// -------------------------------------------------------------------------
// Invites panel (ACCESS-10): invite staff, managers and client contacts with
// the access they get when an admin approves them (ACCESS-8). Admins see every
// kind and the invite list; a manager who is not an admin can invite staff to
// the projects they manage and contacts of clients on them. The server checks
// every rule; the form only avoids sending what it would refuse.
// -------------------------------------------------------------------------

function errorMessage(err: unknown): string {
  return err instanceof ApiError ? err.message : err instanceof Error ? err.message : String(err);
}

/** How many members requests a non-admin's project probe sends at once. */
const SCOPE_PROBE_BATCH = 5;

/** The projects this sender may name: all of them for an admin, managed ones otherwise. */
function useInviteScope(isAdmin: boolean, sub: string | undefined, reload: number): InviteScope {
  const [scope, setScope] = useState<InviteScope>({ status: "loading" });
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const projects = await listProjects();
        const all = projects.map((p) => p.slug).sort();
        if (isAdmin) {
          if (!cancelled) setScope({ status: "ready", slugs: all });
          return;
        }
        // A non-admin may list members only where they manage (403 elsewhere),
        // so ask each project, a few at a time, once per visit (not per refresh).
        const bySlug: Record<string, Member[] | null> = {};
        for (let i = 0; i < all.length; i += SCOPE_PROBE_BATCH) {
          const batch = all.slice(i, i + SCOPE_PROBE_BATCH);
          const results = await Promise.allSettled(batch.map((slug) => listMembers(slug)));
          if (cancelled) return;
          for (let j = 0; j < batch.length; j++) {
            const r = results[j];
            if (r.status === "fulfilled") {
              bySlug[batch[j]] = r.value;
            } else if (r.reason instanceof ApiError && r.reason.status === 403) {
              bySlug[batch[j]] = null; // not a manager there
            } else {
              // An outage is not "you manage nothing": say what failed.
              setScope({ status: "error", message: `Could not load your projects: ${errorMessage(r.reason)}` });
              return;
            }
          }
        }
        if (!cancelled) setScope({ status: "ready", slugs: managedSlugs(bySlug, sub) });
      } catch (err) {
        if (!cancelled) setScope({ status: "error", message: errorMessage(err) });
      }
    })();
    return () => {
      cancelled = true;
    };
    // An admin's project list follows refreshes; a non-admin's probe does not
    // (one members request per project), so it runs once per visit.
  }, [isAdmin, sub, isAdmin ? reload : 0]);
  return scope;
}

function InvitesPanel({
  reload,
  onChanged,
  isAdmin,
  sub,
}: {
  reload: number;
  onChanged: () => void;
  isAdmin: boolean;
  sub: string | undefined;
}) {
  const [state, setState] = useState<InvitesState>({ status: "loading" });
  const [form, setForm] = useState<InviteFormState>(() => emptyInviteForm(isAdmin));
  const [clients, setClients] = useState<InviteClients>({ status: "idle" });
  const [minting, setMinting] = useState(false);
  const [minted, setMinted] = useState<InviteMint | null>(null);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState("");
  const [tried, setTried] = useState(false);
  const scope = useInviteScope(isAdmin, sub, reload);

  useEffect(() => {
    // The invite list is admin-only on the server.
    if (!isAdmin) return;
    let cancelled = false;
    setState({ status: "loading" });
    listInvites()
      .then((invites) => {
        if (!cancelled) setState({ status: "ready", invites });
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setState({ status: "error", error: err instanceof Error ? err : new Error(String(err)) });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [reload, isAdmin]);

  useEffect(() => {
    if (form.kind !== "client" || form.clientProject === "") {
      setClients({ status: "idle" });
      return;
    }
    let cancelled = false;
    setClients({ status: "loading" });
    listProjectClients(form.clientProject)
      .then((list) => {
        if (!cancelled) setClients({ status: "ready", clients: list });
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setClients({ status: "error", message: `Could not load the clients on this project: ${errorMessage(err)}` });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [form.kind, form.clientProject]);

  const problem = inviteFormProblem(form);

  async function handleMint(event: FormEvent) {
    event.preventDefault();
    setTried(true);
    if (minting || problem) return;
    setError("");
    setMinted(null);
    setCopied(false);
    setMinting(true);
    try {
      const result = await mintInvite(inviteBody(form));
      setMinted(result);
      setTried(false);
      setForm((f) => ({ ...f, email: "" }));
      onChanged();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setMinting(false);
    }
  }

  async function copyJoinUrl(mint: InviteMint) {
    try {
      await navigator.clipboard.writeText(mint.join_url);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  const sortedInvites = useMemo(() => {
    if (state.status !== "ready") return [] as Invite[];
    return [...state.invites].sort((a, b) => (b.created_at ?? 0) - (a.created_at ?? 0));
  }, [state]);

  return (
    <div className="admin-panel">
      <Card className="admin-invite-mint">
        <h2 className="admin-invite-mint__title">Invite someone</h2>
        {!isAdmin && scope.status === "ready" && scope.slugs.length === 0 ? (
          <p className="admin-invite-note">
            You do not manage any projects, so you cannot send invites. Ask an admin.
          </p>
        ) : (
          <InviteFields
            isAdmin={isAdmin}
            form={form}
            scope={scope}
            clients={clients}
            busy={minting}
            problem={problem}
            showProblem={tried}
            onChange={(patch) => {
              setError("");
              setForm((f) => ({ ...f, ...patch }));
            }}
            onSubmit={(e) => void handleMint(e)}
          />
        )}
        {error ? (
          <p className="admin-page__action-msg admin-page__action-msg--error" role="alert">
            {error}
          </p>
        ) : null}
        {minted ? <InviteCreated minted={minted} copied={copied} onCopy={() => void copyJoinUrl(minted)} /> : null}
      </Card>

      {isAdmin ? (
        <>
          <h2 className="admin-page__section-title">Invites</h2>
          {state.status === "loading" ? (
            <PanelSkeleton label="Loading invites" />
          ) : state.status === "error" ? (
            <PanelError message={state.error.message} />
          ) : sortedInvites.length === 0 ? (
            <Card>
              <p>No open invites. Nobody waiting for approval.</p>
            </Card>
          ) : (
            <InvitesTable invites={sortedInvites} />
          )}
        </>
      ) : null}
    </div>
  );
}

/** The once-only result of a mint. Exported for the SSR test. */
export function InviteCreated({ minted, copied, onCopy }: { minted: InviteMint; copied: boolean; onCopy: () => void }) {
  return (
    <div className="admin-invite-mint__result" role="status" aria-live="polite">
      <p className="admin-invite-mint__created">Invite created: {inviteAccessLabel(minted)}.</p>
      <p className="admin-invite-mint__once">
        Shown once. Copy the link and send it yourself; we do not email it.
      </p>
      <p className="admin-invite-mint__url">
        <span className="admin-invite-mint__code-label">Join link</span>
        <code>{minted.join_url}</code>
      </p>
      <p className="admin-invite-mint__code">
        <span className="admin-invite-mint__code-label">Code</span>
        <code>{minted.code}</code>
      </p>
      <button type="button" onClick={onCopy}>
        {copied ? "Copied" : "Copy join link"}
      </button>
    </div>
  );
}

/** Open invites and redeemed ones waiting for approval. Exported for the SSR test. */
export function InvitesTable({ invites }: { invites: Invite[] }) {
  return (
    <div className="admin-table__scroll">
      <table className="admin-table">
        <thead>
          <tr>
            <th scope="col">Code hash</th>
            <th scope="col">Access</th>
            <th scope="col">Status</th>
            <th scope="col">Deadline</th>
            <th scope="col">Who can use it</th>
          </tr>
        </thead>
        <tbody>
          {invites.map((inv) => {
            const awaiting = inviteStage(inv) === "awaiting";
            const deadline = awaiting ? inv.approve_by : inv.expires_at;
            return (
              <tr key={inv.code_hash}>
                <td className="admin-table__hash" title={inv.code_hash}>
                  {inv.code_hash.slice(0, 12)}
                </td>
                <td>{inviteAccessLabel(inv)}</td>
                <td>
                  <Badge
                    label={awaiting ? "Awaiting approval" : "Not used"}
                    status={awaiting ? "in_progress" : "todo"}
                  />
                </td>
                <td>
                  {deadline ? (
                    <>
                      {awaiting ? "Approve by " : "Use by "}
                      {new Date(deadline * 1000).toLocaleDateString()}
                    </>
                  ) : (
                    "-"
                  )}
                </td>
                <td>{inv.email_bound ? "Their email only" : "Anyone with the link"}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// -------------------------------------------------------------------------
// Enrollments panel (ONBOARD-4): mint agent-enrollment tokens, list + revoke
// them, and manage a project's members. Enrollment is the normal way an agent
// joins a project, so this panel is scoped by a project selector.
// -------------------------------------------------------------------------

const ROLES: ReadonlyArray<MemberRole> = ["reader", "writer", "admin"];

type ProjectsState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ready"; projects: Project[] };

/** Format an epoch-seconds expiry as a local date-time, or a dash when unset. */
function formatEpoch(seconds: number | null): string {
  if (!seconds) return "-";
  return new Date(seconds * 1000).toLocaleString();
}

/** Abbreviate a long opaque id (Cognito sub) for display; full value in `title`. */
function abbreviate(value: string): string {
  return value.length <= 12 ? value : `${value.slice(0, 8)}…${value.slice(-4)}`;
}

function EnrollmentsPanel({ reload, onChanged }: { reload: number; onChanged: () => void }) {
  const [projectsState, setProjectsState] = useState<ProjectsState>({ status: "loading" });
  // `selected` is the live-typed slug (drives the input + datalist instantly);
  // `committed` is the settled value that drives isNew/isExisting and the child
  // props. Debouncing the committed value keeps a keystroke from thrash-resetting
  // EnrollMint's once-shown minted token or the typed project name.
  const [selected, setSelected] = useState<string>("");
  const [committed, setCommitted] = useState<string>("");

  useEffect(() => {
    const id = setTimeout(() => setCommitted(selected.trim()), 350);
    return () => clearTimeout(id);
  }, [selected]);

  useEffect(() => {
    let cancelled = false;
    // Only show the skeleton on the FIRST load. A `reload` bump (manual Refresh
    // or the 60s auto-refresh) must NOT flip a ready panel back to loading, or it
    // would unmount EnrollMint and wipe its once-shown minted token mid-copy.
    setProjectsState((prev) => (prev.status === "ready" ? prev : { status: "loading" }));
    listProjects()
      .then((projects) => {
        if (cancelled) return;
        setProjectsState({ status: "ready", projects });
        // Default to the first project once, without clobbering a live selection.
        // Seed `committed` too so the panel renders immediately (no debounce wait).
        const first = projects[0]?.slug || "";
        setSelected((prev) => prev || first);
        setCommitted((prev) => prev || first);
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        const err = error instanceof Error ? error : new Error(String(error));
        // Keep a working panel on a background-refresh failure; only surface the
        // error when we have nothing to show yet.
        setProjectsState((prev) => (prev.status === "ready" ? prev : { status: "error", error: err }));
      });
    return () => {
      cancelled = true;
    };
  }, [reload]);

  if (projectsState.status === "loading") return <PanelSkeleton label="Loading projects" />;
  if (projectsState.status === "error") return <PanelError message={projectsState.error.message} />;

  const projects = projectsState.projects;
  const slug = committed;
  // The datalist offers existing slugs, but the admin may also type a brand-new
  // one: the mint endpoint creates the project on the fly (ONBOARD-7).
  const isExisting = projects.some((p) => p.slug === slug);
  const isNew = slug !== "" && !isExisting;

  return (
    <div className="admin-panel">
      <div className="admin-field admin-panel__project-select">
        {/* Explicit label + aria-describedby so the "new project" hint is a
            description, not part of the input's accessible name. */}
        <label className="admin-field__label" htmlFor="admin-enroll-slug">
          Project slug
        </label>
        <input
          id="admin-enroll-slug"
          type="text"
          className="admin-field__input"
          list="admin-enroll-projects"
          value={selected}
          onChange={(e) => setSelected(e.target.value)}
          autoComplete="off"
          placeholder="existing or new project slug"
          aria-describedby={isNew ? "admin-enroll-slug-hint" : undefined}
        />
        <datalist id="admin-enroll-projects">
          {projects.map((p) => (
            <option key={p.slug} value={p.slug}>
              {p.name}
            </option>
          ))}
        </datalist>
        {isNew ? (
          <p id="admin-enroll-slug-hint" className="admin-field__hint">
            New project — created on mint.
          </p>
        ) : null}
      </div>

      {slug ? (
        <>
          <EnrollMint projectSlug={slug} isNew={isNew} reload={reload} onChanged={onChanged} />
          {/* Members only exist for an already-created project. */}
          {isExisting ? (
            <MembersSection projectSlug={slug} reload={reload} onChanged={onChanged} />
          ) : (
            <>
              <h2 className="admin-page__section-title">Members</h2>
              <Card>
                <p>Members appear after the project is created.</p>
              </Card>
            </>
          )}
        </>
      ) : null}
    </div>
  );
}

type EnrollmentsListState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ready"; enrollments: Enrollment[] };

function EnrollMint({
  projectSlug,
  isNew,
  reload,
  onChanged,
}: {
  projectSlug: string;
  /** True when `projectSlug` is not an existing project — the mint creates it. */
  isNew: boolean;
  reload: number;
  onChanged: () => void;
}) {
  const [agentName, setAgentName] = useState("");
  const [role, setRole] = useState<MemberRole>("reader");
  const [ttl, setTtl] = useState("");
  // Optional display name used ONLY when creating a brand-new project.
  const [projectName, setProjectName] = useState("");
  const [minting, setMinting] = useState(false);
  // The minted token/URL lives ONLY in component state — never storage, never a
  // log. It clears on unmount (tab/project switch) and on a hard page refresh.
  const [minted, setMinted] = useState<EnrollmentMint | null>(null);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState("");

  const [listState, setListState] = useState<EnrollmentsListState>({ status: "loading" });
  const [localReload, setLocalReload] = useState(0);
  const { busy, message, run } = useRowAction(() => {
    setLocalReload((n) => n + 1);
    onChanged();
  });

  // A new project scope invalidates the once-shown token — drop it immediately.
  useEffect(() => {
    setMinted(null);
    setCopied(false);
    setError("");
    setProjectName("");
  }, [projectSlug]);

  useEffect(() => {
    let cancelled = false;
    // A not-yet-created project has no enrollments to fetch (the list endpoint is
    // project-scoped); show it as empty rather than making a doomed call.
    if (isNew) {
      setListState({ status: "ready", enrollments: [] });
      return;
    }
    setListState({ status: "loading" });
    listEnrollments(projectSlug)
      .then((enrollments) => {
        if (!cancelled) setListState({ status: "ready", enrollments });
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setListState({ status: "error", error: err instanceof Error ? err : new Error(String(err)) });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [projectSlug, isNew, reload, localReload]);

  async function handleMint(event: FormEvent) {
    event.preventDefault();
    if (minting || agentName.trim() === "") return;
    setError("");
    setMinted(null);
    setCopied(false);
    setMinting(true);
    try {
      const ttlSeconds = ttl.trim() === "" ? undefined : Number(ttl);
      const result = await mintEnrollment({
        project_slug: projectSlug,
        agent_name: agentName.trim(),
        role,
        ttl_seconds: ttlSeconds,
        // Only meaningful when creating; the server ignores it for an existing project.
        project_name: isNew && projectName.trim() !== "" ? projectName.trim() : undefined,
      });
      setMinted(result);
      setAgentName("");
      setTtl("");
      setLocalReload((n) => n + 1);
      onChanged();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : String(err));
    } finally {
      setMinting(false);
    }
  }

  async function copyUrl(mint: EnrollmentMint) {
    try {
      await navigator.clipboard.writeText(mint.enrollment_url);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  const sorted = useMemo(() => {
    if (listState.status !== "ready") return [] as Enrollment[];
    return [...listState.enrollments].sort((a, b) => (b.created_at ?? 0) - (a.created_at ?? 0));
  }, [listState]);

  return (
    <>
      <Card className="admin-invite-mint">
        <h2 className="admin-invite-mint__title">Enroll an agent</h2>
        <form className="admin-invite-mint__form" onSubmit={(e) => void handleMint(e)}>
          {isNew ? (
            <label className="admin-field">
              <span className="admin-field__label">Project name (optional)</span>
              <input
                type="text"
                className="admin-field__input"
                value={projectName}
                onChange={(e) => setProjectName(e.target.value)}
                autoComplete="off"
                placeholder={projectSlug}
              />
            </label>
          ) : null}
          <label className="admin-field">
            <span className="admin-field__label">Agent name</span>
            <input
              type="text"
              className="admin-field__input"
              value={agentName}
              onChange={(e) => setAgentName(e.target.value)}
              autoComplete="off"
              required
            />
          </label>
          <label className="admin-field">
            <span className="admin-field__label">Role</span>
            <select
              className="admin-field__input"
              value={role}
              onChange={(e) => setRole(e.target.value as MemberRole)}
            >
              {ROLES.map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
            </select>
          </label>
          <label className="admin-field">
            <span className="admin-field__label">TTL (seconds, optional)</span>
            <input
              type="number"
              min={60}
              max={604800}
              className="admin-field__input"
              value={ttl}
              onChange={(e) => setTtl(e.target.value)}
              placeholder="server default"
            />
          </label>
          <button
            type="submit"
            className="admin-invite-mint__submit"
            aria-busy={minting}
            disabled={agentName.trim() === ""}
          >
            Mint enrollment
          </button>
        </form>
        {error ? (
          <p className="admin-page__action-msg admin-page__action-msg--error" role="alert">
            {error}
          </p>
        ) : null}
        {minted ? (
          <div className="admin-invite-mint__result" role="status" aria-live="polite">
            {minted.project_created ? (
              <p className="admin-invite-mint__created">
                Created project {minted.project_slug} and minted enrollment.
              </p>
            ) : null}
            <p className="admin-invite-mint__once">Shown once - copy it now.</p>
            <p className="admin-invite-mint__url">
              <span className="admin-invite-mint__code-label">Enrollment URL</span>
              <code>{minted.enrollment_url}</code>
            </p>
            <button type="button" onClick={() => void copyUrl(minted)}>
              {copied ? "Copied" : "Copy enrollment URL"}
            </button>
          </div>
        ) : null}
      </Card>

      <h2 className="admin-page__section-title">Enrollments</h2>
      <ActionMessage message={message} />
      {listState.status === "loading" ? (
        <PanelSkeleton label="Loading enrollments" />
      ) : listState.status === "error" ? (
        <PanelError message={listState.error.message} />
      ) : sorted.length === 0 ? (
        <Card>
          <p>No enrollments for this project.</p>
        </Card>
      ) : (
        <div className="admin-table__scroll">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">Agent</th>
                <th scope="col">Role</th>
                <th scope="col">Status</th>
                <th scope="col">Expires</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {sorted.map((e) => {
                const isRowBusy = busy === e.token_hash;
                const isActive = e.status === "active";
                return (
                  <tr key={e.token_hash} aria-busy={isRowBusy}>
                    <td>{e.agent_name}</td>
                    <td>{e.role}</td>
                    <td>
                      <Badge label={e.status} status={isActive ? "in_progress" : "todo"} />
                    </td>
                    <td>{formatEpoch(e.expires_at)}</td>
                    <td className="admin-table__actions">
                      {isActive ? (
                        <button
                          type="button"
                          className="admin-table__danger"
                          disabled={isRowBusy}
                          onClick={() =>
                            void run(
                              e.token_hash,
                              `Revoked enrollment for ${e.agent_name}`,
                              () => revokeEnrollment(e.token_hash),
                              `Revoke the enrollment token for ${e.agent_name}? It can no longer be redeemed.`
                            )
                          }
                        >
                          Revoke
                        </button>
                      ) : (
                        <span className="admin-table__sub">—</span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

type MembersState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ready"; members: Member[] };

function MembersSection({
  projectSlug,
  reload,
  onChanged,
}: {
  projectSlug: string;
  reload: number;
  onChanged: () => void;
}) {
  const [state, setState] = useState<MembersState>({ status: "loading" });
  const [localReload, setLocalReload] = useState(0);
  const { busy, message, run } = useRowAction(() => {
    setLocalReload((n) => n + 1);
    onChanged();
  });

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading" });
    listMembers(projectSlug)
      .then((members) => {
        if (!cancelled) setState({ status: "ready", members });
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setState({ status: "error", error: err instanceof Error ? err : new Error(String(err)) });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [projectSlug, reload, localReload]);

  return (
    <>
      <h2 className="admin-page__section-title">Members</h2>
      <ActionMessage message={message} />
      {state.status === "loading" ? (
        <PanelSkeleton label="Loading members" />
      ) : state.status === "error" ? (
        <PanelError message={state.error.message} />
      ) : state.members.length === 0 ? (
        <Card>
          <p>No members for this project.</p>
        </Card>
      ) : (
        <div className="admin-table__scroll">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">Member</th>
                <th scope="col">Role</th>
                <th scope="col">Principal</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {state.members.map((m) => {
                const isRowBusy = busy === m.principal_sub;
                return (
                  <tr key={m.principal_sub} aria-busy={isRowBusy}>
                    <td>{m.principal_name ?? m.principal_sub}</td>
                    <td>{m.role}</td>
                    <td className="admin-table__hash" title={m.principal_sub}>
                      {abbreviate(m.principal_sub)}
                    </td>
                    <td className="admin-table__actions">
                      <button
                        type="button"
                        className="admin-table__danger"
                        disabled={isRowBusy}
                        onClick={() =>
                          void run(
                            m.principal_sub,
                            `Removed ${m.principal_name ?? m.principal_sub}`,
                            () => removeMember(projectSlug, m.principal_sub),
                            `Remove ${m.principal_name ?? m.principal_sub} from ${projectSlug}?`
                          )
                        }
                      >
                        Remove
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

// -------------------------------------------------------------------------
// Shared small pieces
// -------------------------------------------------------------------------

function PanelSkeleton({ label }: { label: string }) {
  return (
    <div aria-busy="true" aria-label={label}>
      <Card className="admin-page__skeleton">
        <div className="skeleton-line skeleton-line--title" />
        <div className="skeleton-line skeleton-line--body" />
      </Card>
    </div>
  );
}

function PanelError({ message }: { message: string }) {
  return (
    <Card className="admin-page__error">
      <p>Could not load from the Spec Server API.</p>
      <p className="admin-page__error-detail">{message}</p>
    </Card>
  );
}
