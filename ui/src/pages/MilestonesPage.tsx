/**
 * Milestones (SPRINT-19, `SPRINTS_DEEPDIVE.md` §8): a project's milestones,
 * each with done over total, the due date and a per-sprint breakdown.
 *
 * `/projects/:slug/milestones[?milestone=<key>]` (the key highlights that
 * milestone and opens its sprints; the sprint board's header links here).
 *
 * Counts are computed in the browser (`lib/milestoneProgress.ts`, the
 * server's rules and rounding) from the delta-synced task list
 * (`useDeltaRefresh`, the Progress page's cheap head-cursor polling) plus the
 * milestone and sprint lists, which load once and on Refresh. The server's
 * `GET .../milestones/{key}/progress` is costly and rate-limited, so it is
 * called only when the loaded task list may be incomplete
 * (`cacheMayBeIncomplete`), for ONE milestone (`serverReadKey`), at most once
 * per milestone per page load (`ProgressReadLedger`), never on a timer and
 * not on Refresh. Everything from the server renders as React text (CSP: no
 * inline styles; the bars are native `<progress>`).
 *
 * SPRINT-22: a writer gets "New milestone" in the header and, on each card,
 * Edit, Close/Reopen (a PATCH of `state`, confirmed first; 409
 * `milestone_has_open_sprints` names the sprints in the way) and, on an open
 * milestone, "New sprint" (that milestone preselected). After a create the page
 * links to the sprint board, where Start lives. Readers see none of it; the
 * server enforces every write.
 */
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";

import { ApiError } from "../api/client";
import {
  createMilestone,
  getMilestone,
  getMilestoneProgress,
  listMilestones,
  updateMilestone,
  type Milestone,
  type MilestoneProgress,
} from "../api/milestones";
import { createSprint, getSprint, listSprints, type Sprint } from "../api/sprints";
import { useAuth } from "../auth/AuthContext";
import { isWriterUser } from "../auth/session";
import { Card } from "../components/Card";
import { PlanFormDialog } from "../components/PlanFormDialog";
import {
  blockingSprints,
  milestoneChoices,
  milestoneSpec,
  milestoneStateFailure,
  sprintSpec,
  startHint,
  type MilestoneStateOutcome,
} from "../lib/planForm";
import { useDeltaRefresh } from "../hooks/useDeltaRefresh";
import { formatRelativeTime } from "../hooks/useLiveRefresh";
import { HYDRATE_TASK_LIMIT } from "../lib/deltaSync";
import {
  ProgressReadLedger,
  cacheMayBeIncomplete,
  computeProgress,
  doneCell,
  dueLine,
  orderMilestones,
  progressLine,
  serverReadKey,
} from "../lib/milestoneProgress";
import { sprintDates, stateLabel } from "../lib/sprintBoard";
import "./MilestonesPage.css";

/** The task list's head-cursor poll (cheap); milestone progress itself is never polled. */
const AUTO_REFRESH_MS = 30_000;

const KEY = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

type Lists =
  | { status: "loading"; slug: string }
  | { status: "error"; slug: string; message: string }
  | { status: "ready"; slug: string; milestones: Milestone[]; sprints: Sprint[]; truncated: boolean };
type ServerRead = { status: "loading" } | { status: "ready"; value: MilestoneProgress } | { status: "error"; message: string; retry: boolean };

function today(): string {
  return new Date().toISOString().slice(0, 10);
}

/** Our copy for a failed server count. 429: no button (the budget is per person); reloading the page asks again. */
export function progressReadError(err: unknown): { message: string; retry: boolean } {
  if (err instanceof ApiError) {
    if (err.status === 429) return { message: "Server count rate-limited (30 a minute per person). Reload the page in a minute.", retry: false };
    if (err.status === 503) return { message: "Server count timed out.", retry: true };
    if (err.status === 404) return { message: "This milestone no longer exists.", retry: false };
  }
  return { message: "Server count failed.", retry: true };
}

type PlanForm = { kind: "milestone"; item?: Milestone } | { kind: "sprint"; milestone: string };

export function MilestonesPage() {
  const { slug = "" } = useParams<{ slug: string }>();
  const { status: authStatus, user } = useAuth();
  // A permission 403 makes this page read-only until you open another project.
  const [forcedReadOnly, setForcedReadOnly] = useState(false);
  useEffect(() => setForcedReadOnly(false), [slug]);
  const canWrite = !forcedReadOnly && (authStatus === "disabled" || isWriterUser(user));
  const [searchParams] = useSearchParams();
  const rawSelected = searchParams.get("milestone");
  const selected = rawSelected !== null && KEY.test(rawSelected) ? rawSelected : null;
  const { tasks, status: taskStatus, lastUpdated, now, refresh } = useDeltaRefresh(slug, AUTO_REFRESH_MS);
  const [listState, setLists] = useState<Lists>({ status: "loading", slug });
  const [listToken, setListToken] = useState(0);
  // Another project's lists are never shown, or used to pick a server read, under this one.
  const lists: Lists = listState.slug === slug ? listState : { status: "loading", slug };

  useEffect(() => {
    let cancelled = false;
    // A refresh of the same project keeps what is on screen; another project starts from loading.
    setLists((prev) => (prev.slug === slug && prev.status === "ready" ? prev : { status: "loading", slug }));
    Promise.all([listMilestones(slug), listSprints(slug)]).then(
      ([m, s]) => !cancelled && setLists({ status: "ready", slug, milestones: m.milestones, sprints: s.sprints, truncated: m.truncated || s.truncated }),
      (err: unknown) =>
        !cancelled &&
        setLists((prev) =>
          prev.slug === slug && prev.status === "ready"
            ? prev
            : {
                status: "error",
                slug,
                message: err instanceof ApiError && err.status === 404 ? "This project doesn't exist or you can't see it." : "Couldn't load this project's milestones.",
              },
        ),
    );
    return () => {
      cancelled = true;
    };
  }, [slug, listToken]);

  const milestones = useMemo(() => (lists.status === "ready" ? orderMilestones(lists.milestones) : []), [lists]);
  const computed = useMemo(
    () => (lists.status === "ready" ? computeProgress(lists.milestones, lists.sprints, tasks) : new Map<string, MilestoneProgress>()),
    [lists, tasks],
  );
  const tasksReady = taskStatus === "ready";
  const incomplete = tasksReady && cacheMayBeIncomplete(tasks, HYDRATE_TASK_LIMIT);

  // The ONE milestone the server is asked about, when the browser's task list can't be trusted.
  const serverKey = lists.status === "ready" ? serverReadKey(incomplete, selected, milestones) : null;
  // Server answers, per project: another project's never show here, and a late one is dropped.
  const [server, setServer] = useState<{ slug: string; reads: Record<string, ServerRead> }>({ slug, reads: {} });
  const reads = server.slug === slug ? server.reads : {};
  const ledger = useRef(new ProgressReadLedger());
  const slugRef = useRef(slug);
  slugRef.current = slug;
  const askServer = (key: string, force = false) => {
    if (!ledger.current.begin(slug, key, force)) return;
    const asking = slug;
    const put = (read: ServerRead) =>
      setServer((prev) => (slugRef.current !== asking ? prev : { slug: asking, reads: { ...(prev.slug === asking ? prev.reads : {}), [key]: read } }));
    put({ status: "loading" });
    getMilestoneProgress(asking, key).then(
      (value) => put({ status: "ready", value }),
      (err: unknown) => put({ status: "error", ...progressReadError(err) }),
    );
  };
  useEffect(() => {
    if (serverKey) askServer(serverKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverKey, slug]);

  // --- SPRINT-22: create / edit / close -----------------------------------------
  const [form, setForm] = useState<PlanForm | null>(null);
  const [said, setSaid] = useState("");
  // `blocked`: another sprint holds the single active slot, so the link opens the sprint rather than promising Start.
  const [created, setCreated] = useState<{ slug: string; sprint: Sprint; hint: string; blocked: boolean } | null>(null);
  // Selectors to focus after a dialog or action, first match wins; [] = New milestone (else the heading).
  const [focusAfter, setFocusAfter] = useState<string[] | null>(null);
  const newButtonRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    setForm(null);
    setCreated(null);
  }, [slug]);
  useEffect(() => {
    if (focusAfter === null) return;
    // Selectors into this page's own cards (keys are CSS-escaped); else New milestone, else the heading.
    const el = focusAfter.map((sel) => document.querySelector<HTMLElement>(sel)).find((x) => x !== null) ?? null;
    (el ?? newButtonRef.current ?? document.querySelector<HTMLElement>(".milestones-page__title"))?.focus();
    setFocusAfter(null);
  }, [focusAfter]);
  const announce = (text: string) => {
    setSaid("");
    setTimeout(() => setSaid(text), 50);
  };
  const upsertMilestone = (m: Milestone) =>
    setLists((prev) =>
      prev.status !== "ready" || prev.slug !== slug
        ? prev
        : {
            ...prev,
            milestones: prev.milestones.some((x) => x.key === m.key) ? prev.milestones.map((x) => (x.key === m.key ? m : x)) : [...prev.milestones, m],
          },
    );
  const addSprint = (sp: Sprint) =>
    setLists((prev) =>
      prev.status !== "ready" || prev.slug !== slug
        ? prev
        : { ...prev, sprints: prev.sprints.some((x) => x.key === sp.key) ? prev.sprints.map((x) => (x.key === sp.key ? sp : x)) : [...prev.sprints, sp] },
    );
  const sprintsNow = lists.status === "ready" ? lists.sprints : [];
  const milestonesNow = lists.status === "ready" ? lists.milestones : [];
  const setMilestoneState = async (m: Milestone, to: "open" | "closed"): Promise<MilestoneStateOutcome> => {
    const verb = to === "closed" ? "closed" : "reopened";
    try {
      const updated = await updateMilestone(slug, m, { state: to });
      upsertMilestone(updated);
      return { kind: "done", message: `Milestone ${m.key} ${verb}.` };
    } catch (err) {
      const o = milestoneStateFailure(err, m.key, to, blockingSprints(m.key, sprintsNow));
      if (o.kind === "read_only") setForcedReadOnly(true);
      // Refused because of sprints: the page's sprint list may be behind; reload it for the next try.
      if (o.kind === "refused") setListToken((n) => n + 1);
      if (o.kind !== "reread" && o.kind !== "unknown") return o;
      try {
        const fresh = await getMilestone(slug, m.key);
        upsertMilestone(fresh);
        if (o.kind === "reread") return o;
        return fresh.state === to
          ? { kind: "done", message: `Milestone ${m.key} is now ${to === "closed" ? "closed" : "open"}.` }
          : { kind: "refused", message: `No response from the Spec Server, and ${m.key} is still ${fresh.state === "closed" ? "closed" : "open"}. Try again.` };
      } catch {
        return { kind: "refused", message: `No response from the Spec Server, and ${m.key} couldn't be reloaded. Refresh the page and check it before trying again.` };
      }
    }
  };
  const editSelector = (key: string) => `[data-milestone-edit="${CSS.escape(key)}"]`;

  const loading = lists.status === "loading" || taskStatus === "loading";
  const serverTitle = serverKey ? milestones.find((m) => m.key === serverKey)?.title ?? serverKey : null;

  return (
    <section className="milestones-page">
      <p className="milestones-page__back">
        <Link to={`/projects/${encodeURIComponent(slug)}`}>&larr; {slug}</Link>
      </p>
      <header className="milestones-page__header">
        <h1 className="milestones-page__title" tabIndex={-1}>
          Milestones
        </h1>
        <div className="milestones-page__controls">
          {canWrite && lists.status === "ready" && (
            <button
              ref={newButtonRef}
              type="button"
              className="milestones-page__button milestones-page__button--primary"
              onClick={() => setForm({ kind: "milestone" })}
            >
              New milestone
            </button>
          )}
          {lastUpdated !== null && <span className="milestones-page__muted">Updated {formatRelativeTime(now - lastUpdated)}</span>}
          <button
            type="button"
            className="milestones-page__button"
            onClick={() => {
              refresh();
              setListToken((n) => n + 1);
            }}
          >
            Refresh
          </button>
        </div>
      </header>

      <p className="sr-only" role="status" aria-live="polite">
        {said}
      </p>
      {created && created.slug === slug && (
        <div className="milestones-page__created" role="group" aria-label={`Sprint ${created.sprint.key} created`}>
          <p>
            Sprint {created.sprint.key} created in milestone {created.sprint.milestone}. {created.hint}
          </p>
          <p className="milestones-page__created-actions">
            <Link
              className="milestones-page__button milestones-page__button--primary"
              to={`/boards/${encodeURIComponent(slug)}?sprint=${encodeURIComponent(created.sprint.key)}`}
            >
              {created.blocked ? `Open ${created.sprint.key} on the sprint board` : `Start ${created.sprint.key} on the sprint board`}
            </Link>
            <button type="button" className="milestones-page__button" onClick={() => setCreated(null)}>
              Dismiss
            </button>
          </p>
        </div>
      )}

      {/* Announced only when it warns; the routine count line changes with every poll and stays quiet. */}
      <p className="milestones-page__note" role="status">
        {lists.status === "ready" && incomplete
          ? `Over ${HYDRATE_TASK_LIMIT.toLocaleString("en-GB")} tasks; this page loads only that many, so counts may be low.${serverTitle ? ` Server count: ${serverTitle} only.` : ""}`
          : ""}
      </p>
      {lists.status === "ready" && tasksReady && !incomplete && milestones.length > 0 && (
        <p className="milestones-page__note">
          Counted from {tasks.length.toLocaleString("en-GB")} loaded tasks, by each task's current sprint.
        </p>
      )}

      {loading && <p className="milestones-page__muted">Loading milestones…</p>}
      {lists.status === "error" && (
        <Card className="milestones-page__error">
          <p>{lists.message}</p>
          <button type="button" className="milestones-page__button" onClick={() => setListToken((n) => n + 1)}>
            Try again
          </button>
        </Card>
      )}
      {taskStatus === "error" && lists.status === "ready" && (
        <div className="milestones-page__task-error">
          <p className="milestones-page__error" role="alert">
            Couldn't load tasks; counts unavailable.
          </p>
          <button type="button" className="milestones-page__button" onClick={refresh}>
            Try again
          </button>
        </div>
      )}

      {!loading && lists.status === "ready" && milestones.length === 0 && (
        <Card>
          <p>{canWrite ? "No milestones. Every sprint needs one: use New milestone." : "No milestones."}</p>
        </Card>
      )}

      {!loading && lists.status === "ready" && milestones.length > 0 && (
        <ul className="milestones-page__list">
          {milestones.map((m) => {
            const read = reads[m.key];
            const fromServer = read?.status === "ready" ? read.value : null;
            // No browser count while the tasks failed to load: "No tasks" would be a false state.
            const progress = fromServer ?? (tasksReady ? computed.get(m.key) ?? null : null);
            return (
              <li key={m.public_id ?? m.key}>
                <MilestoneCard
                  slug={slug}
                  milestone={m}
                  progress={progress}
                  source={fromServer ? "server" : incomplete || lists.truncated ? "partial" : "browser"}
                  server={m.key === serverKey ? read ?? null : null}
                  onRetry={() => askServer(m.key, true)}
                  open={m.key === selected}
                  writer={
                    canWrite
                      ? {
                          onEdit: () => setForm({ kind: "milestone", item: m }),
                          onNewSprint: () => setForm({ kind: "sprint", milestone: m.key }),
                          setState: (to) => setMilestoneState(m, to),
                          blockers: blockingSprints(m.key, sprintsNow),
                        }
                      : undefined
                  }
                />
              </li>
            );
          })}
        </ul>
      )}
      {lists.status === "ready" && lists.truncated && (
        <p className="milestones-page__muted">List truncated: some milestones or sprints are not shown.</p>
      )}

      {form?.kind === "milestone" && (
        <PlanFormDialog
          key={form.item?.key ?? "__new_milestone__"}
          spec={milestoneSpec}
          item={form.item}
          existingKeys={milestonesNow.map((m) => m.key)}
          create={(body) => createMilestone(slug, body)}
          update={(seen, patch) => updateMilestone(slug, seen, patch)}
          reload={(key) => getMilestone(slug, key)}
          createNote="New milestones start open."
          onDone={(m, isNew) => {
            setForm(null);
            upsertMilestone(m);
            announce(isNew ? `Milestone ${m.key} created.` : `Milestone ${m.key} saved.`);
            setFocusAfter([editSelector(m.key)]);
          }}
          onCancel={() => {
            const key = form.item?.key;
            setForm(null);
            setFocusAfter(key ? [editSelector(key)] : []);
          }}
          onReadOnly={() => setForcedReadOnly(true)}
        />
      )}
      {form?.kind === "sprint" && (
        <PlanFormDialog
          key={`__new_sprint__${form.milestone}`}
          spec={sprintSpec}
          defaults={{ milestone: form.milestone }}
          existingKeys={sprintsNow.map((x) => x.key)}
          create={(body) => createSprint(slug, body)}
          update={() => Promise.reject(new Error("create only"))}
          reload={(key) => getSprint(slug, key)}
          options={{ milestone: { status: "ready", options: milestoneChoices(milestonesNow) } }}
          onReloadOptions={() => setListToken((n) => n + 1)}
          createNote="New sprints start planned. Nothing happens on their dates: you start and close them on the sprint board."
          onDone={(sp) => {
            setForm(null);
            addSprint(sp);
            const hint = startHint(sp, sprintsNow);
            const blocked = sprintsNow.some((x) => x.kind !== "backlog" && x.key !== sp.key && (x.state === "active" || x.state === "closing"));
            setCreated({ slug, sprint: sp, hint, blocked });
            announce(`Sprint ${sp.key} created. ${hint}`);
            setFocusAfter([".milestones-page__created a"]);
          }}
          onCancel={() => {
            const key = form.milestone;
            setForm(null);
            // Its New sprint, or (the milestone closed meanwhile) its Edit.
            setFocusAfter([`[data-milestone-new-sprint="${CSS.escape(key)}"]`, editSelector(key)]);
          }}
          onReadOnly={() => setForcedReadOnly(true)}
        />
      )}
    </section>
  );
}

interface MilestoneCardProps {
  slug: string;
  milestone: Milestone;
  progress: MilestoneProgress | null;
  source: "browser" | "server" | "partial";
  server: ServerRead | null;
  onRetry: () => void;
  open: boolean;
  /** SPRINT-22: a writer's controls. Absent for a reader: none shown. */
  writer?: MilestoneWriter;
}

export interface MilestoneWriter {
  onEdit: () => void;
  onNewSprint: () => void;
  /** Close or reopen (PATCH `state` with If-Match); resolves to the outcome, with copy. */
  setState: (to: "open" | "closed") => Promise<MilestoneStateOutcome>;
  /** Sprints that keep it from closing (planned, active, closing), as "S2 (planned)". */
  blockers: ReadonlyArray<string>;
}

export function MilestoneCard({ slug, milestone, progress, source, server, onRetry, open, writer }: MilestoneCardProps) {
  const id = useId();
  const due = dueLine(milestone.due_date, milestone.state, today());
  const c = progress;
  const denom = c ? c.total - c.excluded : 0;
  const overdue = due?.startsWith("Overdue") ?? false;
  const split = c
    ? [
        c.by_status.todo ? `${c.by_status.todo} to do` : "",
        c.by_status.in_progress ? `${c.by_status.in_progress} in progress` : "",
        c.by_status.blocked ? `${c.by_status.blocked} blocked` : "",
        c.by_status.deferred ? `${c.by_status.deferred} deferred` : "",
        c.by_status.other ? `${c.by_status.other} other` : "",
        c.excluded ? `${c.excluded} cancelled/superseded, not counted` : "",
      ]
        .filter(Boolean)
        .join(" · ")
    : "";
  return (
    <article
      className={open ? "milestone-card milestone-card--selected" : "milestone-card"}
      aria-labelledby={`${id}-t`}
      aria-current={open ? "true" : undefined}
    >
      <div className="milestone-card__top">
        <h2 className="milestone-card__title" id={`${id}-t`}>
          {milestone.title}
        </h2>
        <span className="milestone-card__key">{milestone.key}</span>
        <span className="milestone-card__state" data-state={milestone.state}>
          {milestone.state === "closed" ? "Closed" : "Open"}
        </span>
      </div>
      {due && <p className={overdue ? "milestone-card__due milestone-card__due--overdue" : "milestone-card__due"}>{due}</p>}
      {c && (
        <div className="milestone-card__bar">
          {denom > 0 && <progress max={denom} value={c.done} aria-labelledby={`${id}-t`} aria-describedby={`${id}-line`} />}
          <p className="milestone-card__line" id={`${id}-line`}>
            {progressLine(c)}
          </p>
        </div>
      )}
      {split && <p className="milestone-card__muted">{split}</p>}
      {source !== "browser" && c && (
        <p className="milestone-card__muted">{source === "server" ? "Server count." : "May be low: partial task list."}</p>
      )}
      {server?.status === "loading" && (
        <p className="milestone-card__muted" role="status">
          Loading server count…
        </p>
      )}
      {server?.status === "error" && (
        <div className="milestone-card__server-error">
          <p role="alert">{server.message}</p>
          {server.retry && (
            <button type="button" className="milestones-page__button" onClick={onRetry}>
              Try again
            </button>
          )}
        </div>
      )}
      {writer && <MilestoneActions milestone={milestone} writer={writer} />}
      {progress &&
        (progress.by_sprint.length === 0 ? (
          <p className="milestone-card__muted">No sprints.</p>
        ) : (
          <details className="milestone-card__sprints" open={open || undefined}>
            <summary>
              Sprints ({progress.by_sprint.length})<span className="sr-only"> of {milestone.title}</span>
            </summary>
            <div className="milestone-card__table-wrap">
              <table className="milestone-card__table">
                <thead>
                  <tr>
                    <th scope="col">Sprint</th>
                    <th scope="col">State</th>
                    <th scope="col">Dates</th>
                    <th scope="col">Done</th>
                    <th scope="col">Open</th>
                  </tr>
                </thead>
                <tbody>
                  {progress.by_sprint.map((r) => (
                    <tr key={r.sprint}>
                      <th scope="row">
                        <Link to={`/boards/${encodeURIComponent(slug)}?sprint=${encodeURIComponent(r.sprint)}`}>
                          {r.sprint} – {r.name}
                        </Link>
                      </th>
                      <td>{stateLabel(r.state)}</td>
                      <td>{sprintDates(r) ?? "—"}</td>
                      <td>{doneCell(r)}</td>
                      <td>{r.open}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        ))}
    </article>
  );
}

/**
 * SPRINT-22: a writer's Edit, New sprint and Close/Reopen for one milestone.
 * Close and reopen ask first; outcomes go to an always-mounted status line,
 * refusals to an always-mounted alert.
 */
function MilestoneActions({ milestone, writer }: { milestone: Milestone; writer: MilestoneWriter }) {
  const id = useId();
  const [phase, setPhase] = useState<"idle" | "confirm" | "busy">("idle");
  const [note, setNote] = useState<{ text: string; error: boolean }>({ text: "", error: false });
  const confirmRef = useRef<HTMLDivElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const focusNext = useRef(false);
  useEffect(() => {
    if (phase === "confirm") confirmRef.current?.focus();
    // While busy the confirm group is gone: hold focus on the toggle ("Closing…"), never <body>.
    if (phase === "busy") toggleRef.current?.focus();
    if (phase === "idle" && focusNext.current) toggleRef.current?.focus();
    focusNext.current = false;
  }, [phase]);
  const closed = milestone.state === "closed";
  const to = closed ? "open" : "closed";
  const k = milestone.key;
  const back = () => {
    focusNext.current = true;
    setPhase("idle");
  };
  const confirm = async () => {
    if (phase === "busy") return;
    setPhase("busy");
    setNote({ text: closed ? `Reopening ${k}…` : `Closing ${k}…`, error: false });
    const outcome = await writer.setState(to);
    if (!mounted.current) return;
    setNote({ text: outcome.message, error: outcome.kind !== "done" });
    back();
  };
  return (
    <div className="milestone-card__writer">
      {phase !== "confirm" && (
        <div className="milestone-card__actions">
          <button type="button" className="milestones-page__button" data-milestone-edit={k} onClick={writer.onEdit}>
            Edit<span className="sr-only"> milestone {k}</span>
          </button>
          {!closed && (
            <button type="button" className="milestones-page__button" data-milestone-new-sprint={k} onClick={writer.onNewSprint}>
              New sprint<span className="sr-only"> in milestone {k}</span>
            </button>
          )}
          <button
            ref={toggleRef}
            type="button"
            className="milestones-page__button"
            aria-disabled={phase === "busy" || undefined}
            onClick={() => {
              if (phase !== "idle") return;
              setNote({ text: "", error: false });
              setPhase("confirm");
            }}
          >
            {phase === "busy" ? (closed ? "Reopening…" : "Closing…") : closed ? "Reopen milestone…" : "Close milestone…"}
            {phase !== "busy" && <span className="sr-only"> {k}</span>}
          </button>
        </div>
      )}
      {phase === "confirm" && (
        <div
          ref={confirmRef}
          className="milestone-card__confirm"
          role="group"
          aria-labelledby={`${id}-q`}
          aria-describedby={`${id}-d`}
          tabIndex={-1}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              e.preventDefault();
              back();
            }
          }}
        >
          <p className="milestone-card__question" id={`${id}-q`}>
            {closed ? `Reopen milestone ${k}?` : `Close milestone ${k}?`}
          </p>
          <p className="milestone-card__muted" id={`${id}-d`}>
            {closed
              ? "Sprints can target it again."
              : writer.blockers.length > 0
                ? `It can't close while sprints target it: ${writer.blockers.join(", ")}. Close or cancel them first, or move a planned one to another milestone.`
                : "No sprint can target it while it is closed. You can reopen it later."}
          </p>
          <div className="milestone-card__actions">
            <button
              type="button"
              // Not the prominent choice when known sprints will make the server refuse it.
              className={!closed && writer.blockers.length > 0 ? "milestones-page__button" : "milestones-page__button milestones-page__button--primary"}
              onClick={() => void confirm()}
            >
              {closed ? `Reopen ${k}` : `Close ${k}`}
            </button>
            <button type="button" className="milestones-page__button" onClick={back}>
              {closed ? "Keep it closed" : "Keep it open"}
            </button>
          </div>
        </div>
      )}
      <div className="milestone-card__live">
        <p role="status">{note.error ? "" : note.text}</p>
        <p role="alert" className="milestones-page__error">
          {note.error ? note.text : ""}
        </p>
      </div>
    </div>
  );
}
