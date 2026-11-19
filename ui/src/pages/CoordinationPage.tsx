import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import {
  ApiError,
  breakLock,
  listCounters,
  listEpics,
  listLocks,
  listProjects,
  listTasks,
} from "../api/client";
import type { Project, ResourceLock, Task } from "../api/types";
import { useAuth } from "../auth/AuthContext";
import { isAdminUser } from "../auth/session";
import { Badge } from "../components/Badge";
import { Card } from "../components/Card";
import { StatChip } from "../components/StatChip";
import { formatRelativeTime, useLiveRefresh } from "../hooks/useLiveRefresh";
import "./CoordinationPage.css";

/** Same fetch cap other pages use - the API paginates by default. */
const TASK_FETCH_LIMIT = 1000;

/** Same background-refresh cadence as ProjectDetailPage. */
const AUTO_REFRESH_MS = 30_000;

interface LeaseRow {
  project: Project;
  epicTitle: string | null;
  task: Task;
}

interface CounterRow {
  project: Project;
  namespace: string;
  currentValue: number;
}

/** One advisory resource lease, plus the project it belongs to. */
interface ResourceLeaseRow {
  project: Project;
  lock: ResourceLock;
}

type CoordinationState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | {
      status: "ready";
      leases: LeaseRow[];
      counters: CounterRow[];
      resourceLeases: ResourceLeaseRow[];
      /**
       * The first lease-listing failure's message, or null when every project
       * answered. The resource-lease fetch is deliberately non-fatal (see the
       * loader), so the panel has to say so — and say WHY, since "forbidden" and
       * "the API is down" call for very different reactions — rather than quietly
       * showing a short list as if it were complete.
       */
      resourceLeasesPartialReason: string | null;
    };

/**
 * How many minutes remain before a lease expires, or "expired" if past due.
 * Mirrors `describeLease` in `components/StatusBoard.tsx` (the UI-3 lease-countdown logic).
 */
function describeLease(leaseExpiresAt: string, now: number): { label: string; expired: boolean } {
  const remainingMs = new Date(leaseExpiresAt).getTime() - now;
  if (remainingMs <= 0) {
    return { label: "lease expired", expired: true };
  }
  const minutes = Math.max(1, Math.round(remainingMs / 60_000));
  return { label: `expires in ${minutes}m`, expired: false };
}

/**
 * A coarse duration, largest unit first: `45s`, `12m`, `2h 5m`, `3d`.
 *
 * Deliberately NOT `formatRelativeTime` (`hooks/useLiveRefresh.ts`): that helper
 * hard-codes an " ago" suffix and caps at minutes, which suits the header's
 * "Updated 12s ago" but cannot express a FUTURE gap ("expires in 4m") and would
 * render a lease that lapsed three days ago as "4320m ago". The header on this
 * page still uses it, unchanged.
 *
 * FLOORED, not rounded, so a countdown never overstates the life left in a
 * mutex: 4m59s of remaining lease reads "4m", never "5m".
 */
function formatDuration(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    const remainderMinutes = minutes % 60;
    return remainderMinutes === 0 ? `${hours}h` : `${hours}h ${remainderMinutes}m`;
  }
  const days = Math.floor(hours / 24);
  const remainderHours = hours % 24;
  return remainderHours === 0 ? `${days}d` : `${days}d ${remainderHours}h`;
}

/** How a resource lease's expiry reads right now. */
interface LeaseClock {
  /** Still authoritative: the holder may touch the resource, nobody else may. */
  held: boolean;
  /** Signed ms until `expires_at`; negative once lapsed. NaN if unparseable. */
  remainingMs: number;
  /** "expires in 4m" / "overdue by 12m". */
  label: string;
}

/**
 * Classify a resource lease against the browser clock.
 *
 * Why re-derive this instead of trusting `state`: the server computes the
 * effective state at ITS clock when the response is built, so a lease returned
 * as `active` crosses its own expiry in the page seconds later. `useLiveRefresh`
 * ticks every second, so re-deriving is what makes the countdown actually count
 * down between the 30s refetches.
 *
 * `released`/`broken` are terminal and are filtered out before they get here, so
 * only `active`/`expired` reach this - which means the sole question left is
 * whether `expires_at` is in the past.
 */
function describeResourceLease(lock: ResourceLock, now: number): LeaseClock {
  const remainingMs = new Date(lock.expires_at).getTime() - now;
  if (!Number.isFinite(remainingMs)) {
    // Unparseable timestamp: say so rather than rendering "expires in NaN".
    return { held: false, remainingMs: Number.NaN, label: "expiry unknown" };
  }
  if (remainingMs > 0) {
    return { held: true, remainingMs, label: `expires in ${formatDuration(remainingMs)}` };
  }
  return { held: false, remainingMs, label: `overdue by ${formatDuration(-remainingMs)}` };
}

/**
 * Coordination view: the exclusivity guarantees the Spec Server exists to
 * provide, made visible across every project - TASK leases (`in_progress`
 * claims: who holds what work, and for how much longer), RESOURCE leases
 * (advisory TTL locks on things outside the server), and the collision-proof
 * reservation counters by namespace.
 */
export function CoordinationPage() {
  const [state, setState] = useState<CoordinationState>({ status: "loading" });
  // Lives here, not in ResourceLeasePanel: a successful break refetches, which
  // unmounts that panel, so panel-local state would never be read.
  const [leaseMessage, setLeaseMessage] = useState<LeaseActionMessage | null>(null);
  const { reload, refresh, lastUpdated, markUpdated, now } = useLiveRefresh(AUTO_REFRESH_MS);

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading" });

    listProjects()
      .then(async (projects) => {
        const perProject = await Promise.all(
          projects.map(async (project) => {
            const [epics, tasks, counters, locks] = await Promise.all([
              listEpics(project.slug),
              listTasks(project.slug, { status: "in_progress", limit: TASK_FETCH_LIMIT }),
              listCounters(project.slug),
              // `include_expired` so a lease that LAPSED unnoticed is visible at
              // all: the server's default filter drops `expires_at <= now`, i.e.
              // exactly the rows an operator is hunting for. Terminal
              // released/broken rows are filtered out below.
              //
              // Non-fatal by design: resource leases are the newest surface here
              // (LOCK-4), so a project on an API that predates it - or one this
              // reader may not list leases for - must degrade to "lease data
              // unavailable" instead of blanking the task-lease and counter
              // sections that have worked all along.
              listLocks(project.slug, { include_expired: true }).catch((error: unknown) =>
                error instanceof Error ? error.message : String(error)
              ),
            ]);
            const epicTitleByKey = new Map(epics.map((epic) => [epic.key, epic.title]));
            const leases: LeaseRow[] = tasks.map((task) => ({
              project,
              epicTitle: task.epic_key ? epicTitleByKey.get(task.epic_key) ?? task.epic_key : null,
              task,
            }));
            const counterRows: CounterRow[] = counters.map((counter) => ({
              project,
              namespace: counter.namespace,
              currentValue: counter.current_value,
            }));
            // Drop the TERMINAL states: a released or force-broken lease is
            // history, held by nobody, and would only crowd out the rows that
            // still mean something. `active` and `expired` both stay - an
            // expired one is still the last acquisition on record.
            //
            // `Array.isArray` is the discriminator for the non-fatal fetch above,
            // which resolves to the error MESSAGE rather than the list on failure.
            const resourceLeaseRows: ResourceLeaseRow[] = Array.isArray(locks)
              ? locks
                  .filter((lock) => lock.state === "active" || lock.state === "expired")
                  .map((lock) => ({ project, lock }))
              : [];
            const locksError = typeof locks === "string" ? locks : null;
            return { leases, counterRows, resourceLeaseRows, locksError };
          })
        );
        if (cancelled) return;
        setState({
          status: "ready",
          leases: perProject.flatMap((p) => p.leases),
          counters: perProject.flatMap((p) => p.counterRows),
          resourceLeases: perProject.flatMap((p) => p.resourceLeaseRows),
          resourceLeasesPartialReason:
            perProject.map((p) => p.locksError).find((msg) => msg !== null) ?? null,
        });
        markUpdated();
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setState({
            status: "error",
            error: error instanceof Error ? error : new Error(String(error)),
          });
        }
      });

    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reload]);

  return (
    <section className="coordination-page">
      <header className="coordination-page__header">
        <div>
          <h1 className="coordination-page__title">Coordination</h1>
          <p className="coordination-page__subtitle">
            Task leases, resource leases, and reservation counters across all projects.
          </p>
        </div>
        <div className="coordination-page__header-controls">
          {lastUpdated !== null && (
            <span className="coordination-page__updated">
              Updated {formatRelativeTime(now - lastUpdated)}
            </span>
          )}
          <button type="button" className="coordination-page__refresh-button" onClick={refresh}>
            Refresh
          </button>
        </div>
      </header>

      {state.status === "loading" && <CoordinationSkeleton />}

      {state.status === "error" && (
        <Card className="coordination-page__error">
          <p>Could not load coordination state from the Spec Server API.</p>
          <p className="coordination-page__error-detail">{state.error.message}</p>
          <button type="button" className="coordination-page__retry-button" onClick={refresh}>
            Retry
          </button>
        </Card>
      )}

      {state.status === "ready" && (
        <div aria-live="polite">
          <LeaseBoard leases={state.leases} now={now} />
          <ResourceLeasePanel
            rows={state.resourceLeases}
            partialReason={state.resourceLeasesPartialReason}
            now={now}
            message={leaseMessage}
            onMessage={setLeaseMessage}
            onChanged={refresh}
          />
          <CounterTable counters={state.counters} />
        </div>
      )}
    </section>
  );
}

interface LeaseBoardProps {
  leases: LeaseRow[];
  now: number;
}

function LeaseBoard({ leases, now }: LeaseBoardProps) {
  const groups = useMemo(() => groupLeasesByOwner(leases), [leases]);

  return (
    <div className="lease-board" aria-label="Task leases">
      {/* "Task leases", not "Active leases": since LOCK-4 this page also shows
          RESOURCE leases, and two sections both called "leases" would be
          genuinely ambiguous. A task lease is a claim on WORK in the backlog; a
          resource lease is a claim on something outside the server. */}
      <h2 className="coordination-page__section-title">Task leases</h2>
      {leases.length === 0 ? (
        <Card>
          <p>No tasks are currently claimed.</p>
        </Card>
      ) : (
        groups.map(([owner, ownerLeases]) => (
          <div className="lease-board__group" key={owner}>
            <h3 className="lease-board__group-title">
              {owner}
              <span className="lease-board__group-count">{ownerLeases.length}</span>
            </h3>
            <div className="lease-board__scroll">
              <table className="lease-board__table">
                <thead>
                  <tr>
                    <th scope="col">Project</th>
                    <th scope="col">Task</th>
                    <th scope="col">Title</th>
                    <th scope="col">Epic</th>
                    <th scope="col">Lease</th>
                  </tr>
                </thead>
                <tbody>
                  {ownerLeases.map(({ project, epicTitle, task }) => {
                    const lease = task.lease_expires_at ? describeLease(task.lease_expires_at, now) : null;
                    return (
                      <tr key={`${project.public_id}:${task.public_id}`}>
                        <td>
                          <Link to={`/projects/${encodeURIComponent(project.slug)}`}>{project.slug}</Link>
                        </td>
                        <td className="lease-board__cell-key">{task.key ?? task.display_id}</td>
                        <td className="lease-board__cell-title">{task.title}</td>
                        <td>{epicTitle ?? "—"}</td>
                        <td>
                          {lease ? (
                            <Badge label={lease.label} status={lease.expired ? "blocked" : "in_progress"} />
                          ) : (
                            "—"
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        ))
      )}
    </div>
  );
}

/**
 * Groups leases by owner (agent slug), "Unassigned" bucket last, so it's
 * easy to see which agent holds what. Leases within a group are ordered
 * soonest-expiring first.
 */
function groupLeasesByOwner(leases: LeaseRow[]): Array<[string, LeaseRow[]]> {
  const byOwner = new Map<string, LeaseRow[]>();
  for (const lease of leases) {
    const owner = lease.task.owner ?? "Unassigned";
    const bucket = byOwner.get(owner);
    if (bucket) {
      bucket.push(lease);
    } else {
      byOwner.set(owner, [lease]);
    }
  }
  for (const bucket of byOwner.values()) {
    bucket.sort((a, b) => {
      const aTime = a.task.lease_expires_at ? new Date(a.task.lease_expires_at).getTime() : Infinity;
      const bTime = b.task.lease_expires_at ? new Date(b.task.lease_expires_at).getTime() : Infinity;
      return aTime - bTime;
    });
  }
  const owners = [...byOwner.keys()].sort((a, b) => {
    if (a === "Unassigned") return b === "Unassigned" ? 0 : 1;
    if (b === "Unassigned") return -1;
    return a.localeCompare(b);
  });
  return owners.map((owner) => [owner, byOwner.get(owner) as LeaseRow[]]);
}

interface ResourceLeasePanelProps {
  rows: ResourceLeaseRow[];
  /** Why the lease listing may be short, or null when every project answered. */
  partialReason: string | null;
  now: number;
  /**
   * Owned by the PAGE, not this panel. A successful break calls `onChanged()`,
   * which puts the page back into `loading` and unmounts this panel — local state
   * here would be discarded before the operator could read it, so the outcome of
   * the one destructive action on the page would never be seen.
   */
  message: LeaseActionMessage | null;
  onMessage: (message: LeaseActionMessage | null) => void;
  onChanged: () => void;
}

/** A resource-lease row with its expiry already resolved against the page clock. */
interface ClockedLease extends ResourceLeaseRow {
  clock: LeaseClock;
}

/** The result of the last force-break, surfaced in an aria-live region. */
interface LeaseActionMessage {
  text: string;
  kind: "ok" | "error";
}

/**
 * Held leases first (soonest expiry first), then lapsed ones (most recently
 * lapsed first).
 *
 * Held above lapsed deliberately: a lapsed lease is HYGIENE, not breakage -
 * expiry is enforced inline when the next caller acquires, so that resource is
 * already free. The rows that can still block another agent are the live ones,
 * so they get the top of the table. Ordering is clock-dependent by design; it is
 * recomputed on each of `useLiveRefresh`'s one-second ticks.
 */
function sortResourceLeases(rows: ResourceLeaseRow[], now: number): ClockedLease[] {
  return rows
    .map((row) => ({ ...row, clock: describeResourceLease(row.lock, now) }))
    .sort((a, b) => {
      if (a.clock.held !== b.clock.held) return a.clock.held ? -1 : 1;
      // Held: ascending remaining, soonest first. Lapsed: descending, so -30s
      // (just lapsed, still interesting) sorts above -3d (ancient).
      const byClock = a.clock.held
        ? a.clock.remainingMs - b.clock.remainingMs
        : b.clock.remainingMs - a.clock.remainingMs;
      // A NaN comparison (unparseable timestamp) falls through to a stable
      // name sort rather than leaving the order up to the sort implementation.
      if (byClock !== 0 && Number.isFinite(byClock)) return byClock;
      return (
        a.project.slug.localeCompare(b.project.slug) ||
        a.lock.resource.localeCompare(b.lock.resource)
      );
    });
}

/** `acquired_at` as "6m ago", with the exact instant kept machine-readable. */
function AcquiredCell({ iso, now }: { iso: string; now: number }) {
  const acquiredMs = new Date(iso).getTime();
  if (!Number.isFinite(acquiredMs)) return <>—</>;
  return <time dateTime={iso}>{formatDuration(now - acquiredMs)} ago</time>;
}

/**
 * Resource leases (LOCK-9): the server's THIRD exclusivity primitive, beside
 * task leases (work) and reservation counters (names). Answers the one question
 * an operator actually has - what is held, by whom, and is it overdue?
 *
 * On purpose, a lapsed lease is styled as muted/inert, never as an error: expiry
 * is enforced inline at acquire time, so an unreaped row is cosmetic. Painting
 * it red would train operators to ignore the colour that should mean something.
 */
function ResourceLeasePanel({
  rows,
  partialReason,
  now,
  message,
  onMessage,
  onChanged,
}: ResourceLeasePanelProps) {
  const { user } = useAuth();
  // UI gate only - the server re-checks `spec-admins` on every break and is the
  // real boundary. Mirrors AppLayout's Admin-nav predicate, which likewise needs
  // a signed-in user in the group, so the control stays hidden in local
  // auth-disabled dev even though the server would allow it there.
  const canBreak = isAdminUser(user);
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const sorted = useMemo(() => sortResourceLeases(rows, now), [rows, now]);
  const heldCount = sorted.filter((row) => row.clock.held).length;
  const holderCount = new Set(sorted.filter((row) => row.clock.held).map((row) => row.lock.holder))
    .size;

  async function handleBreak(row: ClockedLease) {
    const key = rowKey(row);
    const reason = window.prompt(
      `Force-break the lease on "${row.lock.resource}", held by ${row.lock.holder}?\n\n` +
        // The fence is a plain integer, so it identifies the acquisition being
        // broken even if the resource name renders deceptively (the server's
        // validator permits bidi/invisible characters in a name).
        `Fence: ${row.lock.fence}\n\n` +
        "Break this only if the holder is stuck. It is not notified, may still be " +
        "mid-write, and its next renew will fail. Waiting for the TTL is safer.\n\n" +
        "Reason (recorded in the audit log):"
    );
    if (reason === null) return; // Cancelled the dialog.
    setBusyKey(key);
    onMessage(null);
    try {
      await breakLock(row.project.slug, row.lock.resource, reason.trim() || undefined);
      onMessage({ text: `Broke the lease on ${row.lock.resource}.`, kind: "ok" });
      // Only on success: an error must NOT trigger a refetch, or the reload would
      // unmount this panel and the failure would scroll past unread.
      onChanged();
    } catch (error) {
      onMessage({
        text: error instanceof Error ? error.message : String(error),
        kind: "error",
      });
    } finally {
      setBusyKey(null);
    }
  }

  return (
    /* `aria-live="off"` opts this subtree OUT of the `aria-live="polite"` wrapper
       the ready state renders: the countdowns re-render on every one-second tick,
       and inheriting politeness would have a screen reader narrate the whole
       table once a second. The action message below re-enables it for the one
       node that genuinely has news. */
    <section
      className="resource-leases"
      aria-labelledby="resource-leases-heading"
      aria-live="off"
    >
      <h2 className="coordination-page__section-title" id="resource-leases-heading">
        Resource leases
      </h2>
      <p className="resource-leases__intro">
        Advisory TTL leases on things <em>outside</em> the server — deploy waves, worktrees, file
        paths. Countdowns are live; <strong>State</strong> is the server&rsquo;s own verdict as of the
        last refresh. An overdue lease is normal housekeeping, not a fault — expiry is enforced when
        the next caller acquires, so the resource is already free for whoever wants it next.
      </p>

      {sorted.length > 0 && (
        <div className="resource-leases__summary">
          {/* `status` is typed to TaskStatus and only picks a colour; "held"
              borrows the nearest-meaning one (amber). "overdue" deliberately
              takes NO status: `superseded` would be the obvious pick but its
              token fails the 4.5:1 contrast floor in the light theme, and a
              plain chip says "inert" perfectly well without it. */}
          <StatChip label="held" value={heldCount} status="in_progress" />
          <StatChip label="overdue" value={sorted.length - heldCount} />
          <StatChip label="holders" value={holderCount} />
        </div>
      )}

      {partialReason !== null && (
        // `aria-live` stated explicitly: `role="status"`'s implicit politeness
        // would otherwise be overridden by the `aria-live="off"` on this section.
        <p className="resource-leases__notice" role="status" aria-live="polite">
          This list may be incomplete — a project did not return lease data:{" "}
          {partialReason}
        </p>
      )}

      <p
        className={
          message?.kind === "error"
            ? "resource-leases__action-msg resource-leases__action-msg--error"
            : "resource-leases__action-msg"
        }
        role="status"
        aria-live="polite"
      >
        {message?.text ?? ""}
      </p>

      {sorted.length === 0 ? (
        <Card>
          <p>Nothing outside the server is held. Agents take a lease before a deploy wave, a
          worktree, or a file they must not share.</p>
        </Card>
      ) : (
        <div className="resource-leases__scroll">
          <table className="resource-leases__table">
            <thead>
              <tr>
                <th scope="col">Project</th>
                <th scope="col">Resource</th>
                <th scope="col">Holder</th>
                <th scope="col">Expiry</th>
                <th scope="col">Acquired</th>
                <th scope="col">Fence</th>
                <th scope="col">State</th>
                <th scope="col">Note</th>
                {canBreak && <th scope="col">Admin</th>}
              </tr>
            </thead>
            <tbody>
              {sorted.map((row) => {
                const { project, lock, clock } = row;
                const key = rowKey(row);
                return (
                  <tr
                    key={key}
                    className={
                      clock.held ? "resource-leases__row" : "resource-leases__row resource-leases__row--lapsed"
                    }
                  >
                    <td>
                      <Link to={`/projects/${encodeURIComponent(project.slug)}`}>{project.slug}</Link>
                    </td>
                    <td className="resource-leases__cell-resource">{lock.resource}</td>
                    <td className="resource-leases__cell-mono">{lock.holder}</td>
                    <td>
                      <span
                        className="resource-leases__clock"
                        data-lease-life={clock.held ? "held" : "lapsed"}
                      >
                        {clock.label}
                      </span>
                      {/* The GRANTED ttl, after server-side clamping - so a
                          request for 2h that came back as 3600s is visible. */}
                      <span className="resource-leases__ttl">ttl {lock.ttl_seconds}s</span>
                    </td>
                    <td className="resource-leases__cell-when">
                      <AcquiredCell iso={lock.acquired_at} now={now} />
                    </td>
                    <td className="resource-leases__cell-mono">{lock.fence}</td>
                    <td>
                      <Badge label={lock.state} />
                    </td>
                    <td className="resource-leases__cell-note">{lock.note || "—"}</td>
                    {canBreak && (
                      <td>
                        {/* Only offered on a HELD lease: breaking a lapsed one
                            changes nothing (it is already acquirable) and
                            offering the button there would imply otherwise.
                            `state === "active"` is ORed in deliberately - under
                            clock skew the browser can call a lease overdue while
                            the SERVER still reports it active, and that is
                            precisely the case the escape hatch exists for, so the
                            server's verdict must also be able to offer it. */}
                        {clock.held || lock.state === "active" ? (
                          <button
                            type="button"
                            className="resource-leases__break-button"
                            aria-label={`Force-break the lease on ${lock.resource} held by ${lock.holder}`}
                            aria-busy={busyKey === key}
                            disabled={busyKey !== null}
                            onClick={() => void handleBreak(row)}
                          >
                            Break
                          </button>
                        ) : (
                          "—"
                        )}
                      </td>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

/** Stable row identity: one lease per (project, resource). */
function rowKey(row: ResourceLeaseRow): string {
  return `${row.project.public_id}:${row.lock.resource}`;
}

interface CounterTableProps {
  counters: CounterRow[];
}

function CounterTable({ counters }: CounterTableProps) {
  const sorted = useMemo(
    () =>
      [...counters].sort(
        (a, b) => a.project.slug.localeCompare(b.project.slug) || a.namespace.localeCompare(b.namespace)
      ),
    [counters]
  );

  return (
    <div className="counter-table" aria-label="Reservation counters">
      <h2 className="coordination-page__section-title">Reservations &amp; counters</h2>
      {sorted.length === 0 ? (
        <Card>
          <p>No reservation counters.</p>
        </Card>
      ) : (
        <div className="counter-table__scroll">
          <table className="counter-table__table">
            <thead>
              <tr>
                <th scope="col">Project</th>
                <th scope="col">Namespace</th>
                <th scope="col">Current value</th>
              </tr>
            </thead>
            <tbody>
              {sorted.map((row) => (
                <tr key={`${row.project.public_id}:${row.namespace}`}>
                  <td>
                    <Link to={`/projects/${encodeURIComponent(row.project.slug)}`}>{row.project.slug}</Link>
                  </td>
                  <td className="counter-table__cell-namespace">{row.namespace}</td>
                  <td>{row.currentValue}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function CoordinationSkeleton() {
  return (
    <div aria-busy="true" aria-label="Loading coordination state">
      <Card className="coordination-page__skeleton">
        <div className="skeleton-line skeleton-line--title" />
        <div className="skeleton-line skeleton-line--body" />
      </Card>
    </div>
  );
}
