/**
 * Boards (BOARDUI-7, `BOARDS_DEEPDIVE.md` §12, `DECISIONS.md` H4/H5/Q3).
 *
 * `/boards` lists the projects; `/boards/:slug` shows one project's tasks as
 * columns Created → In progress → Blocked → Deferred → Done (Closed behind a
 * toggle) and lets a writer move a task by dragging its card (native HTML5
 * drag and drop) or with the card's "Move to…" menu, which is the keyboard
 * and touch path.
 *
 * Every move goes through the pure planner (`lib/boardMoves.ts`): Done is
 * `complete`, a task an agent holds is taken over (release with `If-Match`)
 * after a confirmation, and a finished task is reopened (`/status` with
 * `reopen: true`) after a confirmation. The card moves at once (optimistic)
 * and is rolled back, or re-read from the server, when a write fails
 * (`recoverFromMoveError`). The board never retries a 409 or 412.
 *
 * URL: `?epic=<key>|__none__`, `?q=<text>`, `?closed=1`, `?task=<public_id>`
 * (opens the task detail modal).
 *
 * `isWriterUser` only hides the controls; the server enforces every write.
 * Everything from the server renders as React text nodes: no inline styles,
 * no `dangerouslySetInnerHTML` (CSP).
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type { DragEvent, KeyboardEvent, ReactNode } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { ApiError, getProject, getTask, listEpics, listProjects, listTasks } from "../api/client";
import { completeTask, releaseTask, setTaskStatus } from "../api/tasksWrite";
import type { Epic, Project, Task } from "../api/types";
import { useAuth } from "../auth/AuthContext";
import { isWriterUser } from "../auth/session";
import { Badge } from "../components/Badge";
import { Card } from "../components/Card";
import { StatusBoard, type StatusCardExtras, type StatusColumnExtras } from "../components/StatusBoard";
import { TaskDetailModal } from "../components/TaskDetailModal";
import { useClientNames } from "../hooks/useClientNames";
import { anyClient } from "../lib/clientCascade";
import { TimerButton } from "../components/TimerButton";
import { formatRelativeTime, useLiveRefresh } from "../hooks/useLiveRefresh";
import { useMyTimer } from "../hooks/useMyTimer";
import {
  confirmationCopy,
  OPEN_BOARD_STATUSES,
  planMove,
  recoverFromMoveError,
  type MoveConfirmation,
  type MoveOp,
  type OpenBoardStatus,
} from "../lib/boardMoves";
import { mergeLoadedTasks, optimisticTask, runMoveOps, settleFailedMove, type MoveWriters } from "../lib/boardRun";
import { myTimerStore, timerControlFor } from "../lib/myTimer";
import { BOARD_COLUMNS, NO_EPIC_PARAM, filterTasksForEpic, type BoardColumnId } from "../lib/epicBoard";
import { TASK_PARAM, parseTaskParam } from "../lib/taskDetail";
import "./BoardsPage.css";

/** Same fetch cap as the project page; the API paginates by default. */
const TASK_FETCH_LIMIT = 1000;

/** Same background-refresh cadence as the project page. */
const AUTO_REFRESH_MS = 30_000;

/** Longest search we keep; also caps a `?q=` prefilled from a crafted link. */
const QUERY_MAX = 200;

/** The drag payload type: the task's public_id, never shown or pasted anywhere. */
const DRAG_TYPE = "application/x-spec-task";

const COLUMN_LABEL = new Map<BoardColumnId, string>(BOARD_COLUMNS.map((c) => [c.id, c.label]));

/** A column's display label ("Created" for todo). */
export function columnLabel(id: BoardColumnId): string {
  return COLUMN_LABEL.get(id) ?? id;
}

/**
 * The columns a card may be moved to from its menu: every open column except
 * its own. Closed is never a target. A superseded or unknown-status task has
 * none (the planner refuses them), and a cancelled task cannot go straight to
 * Done (the planner refuses that too), so neither is offered.
 */
export function moveTargets(status: string): OpenBoardStatus[] {
  const open = (OPEN_BOARD_STATUSES as ReadonlyArray<string>).includes(status);
  if (!open && status !== "cancelled") return [];
  return OPEN_BOARD_STATUSES.filter((s) => s !== status && !(status === "cancelled" && s === "done"));
}

/** Normalised `?q=`: trimmed, lower-cased, capped. "" means no filter. */
export function normalizeBoardQuery(raw: string | null | undefined): string {
  return (raw ?? "").slice(0, QUERY_MAX).trim().toLowerCase();
}

/** Tasks matching the `?epic=` and `?q=` filters (q matches the title, key or display id). */
export function filterBoardTasks(tasks: ReadonlyArray<Task>, epicParam: string | null, query: string): Task[] {
  const byEpic = epicParam ? filterTasksForEpic(tasks, epicParam) : [...tasks];
  const q = normalizeBoardQuery(query);
  if (!q) return byEpic;
  return byEpic.filter((t) =>
    [t.title, t.key ?? "", t.display_id].some((field) => field.toLowerCase().includes(q)),
  );
}

/**
 * A server timestamp as local display text. Never throws: an unreadable value
 * becomes "an unknown time" instead of breaking the dialog.
 */
export function formatBoardTime(iso: string): string {
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return "an unknown time";
  try {
    return new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(ms);
  } catch {
    return new Date(ms).toISOString();
  }
}

/**
 * Re-read YOUR timer (`GET /me/timer`), unless time tracking is settled off
 * for the account (a 403, or a server without timers; neither changes until
 * you sign in again). Called once per board load or refresh, never per card
 * (027b57a5), and with `fresh` after a move commits: moves start and stop
 * timers server-side (TIME-5), so a read that left before the move must not
 * be reused or applied.
 */
export function refreshMyTimer(afterMove = false) {
  const state = myTimerStore.getState();
  if (state.phase === "off" && state.reason !== "no_person") return;
  void myTimerStore.refresh({ fresh: afterMove });
}

/** True for a drag this page started (our payload type); outside content is ignored. */
function isBoardDrag(event: DragEvent<HTMLElement>): boolean {
  return Array.from(event.dataTransfer?.types ?? []).includes(DRAG_TYPE);
}

/** True when nothing has focus, or focus is somewhere inside the card for `publicId`. */
function focusIsOnCardOrNowhere(publicId: string): boolean {
  const active = document.activeElement;
  if (!active || active === document.body) return true;
  const item = active.closest("li[draggable], li.board-card");
  return Boolean(item?.querySelector(`[data-task-open="${CSS.escape(publicId)}"]`));
}

// --- /boards: project picker -------------------------------------------------

type IndexState = { status: "loading" } | { status: "error" } | { status: "ready"; projects: Project[] };

/** `/boards`: pick a project. Links only; it does not reuse ProjectsPage. */
export function BoardsIndexPage() {
  const [state, setState] = useState<IndexState>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading" });
    listProjects().then(
      (projects) => !cancelled && setState({ status: "ready", projects }),
      () => !cancelled && setState({ status: "error" }),
    );
    return () => {
      cancelled = true;
    };
  }, [attempt]);

  return (
    <section className="boards-page">
      <header className="boards-page__header">
        <h1 className="boards-page__title">Boards</h1>
      </header>
      {state.status === "loading" && <p className="boards-page__muted">Loading projects…</p>}
      {state.status === "error" && (
        <Card className="boards-page__error">
          <p>Couldn't load your projects.</p>
          <button type="button" className="boards-page__button" onClick={() => setAttempt((n) => n + 1)}>
            Try again
          </button>
        </Card>
      )}
      {state.status === "ready" && <BoardsProjectList projects={state.projects} />}
    </section>
  );
}

/** The project list on `/boards`. Exported for render tests. */
export function BoardsProjectList({ projects }: { projects: ReadonlyArray<Project> }) {
  if (projects.length === 0) {
    return <p className="boards-page__muted">No projects.</p>;
  }
  return (
    <ul className="boards-page__projects">
      {projects.map((project) => (
        <li key={project.slug}>
          <Link className="boards-page__project" to={`/boards/${encodeURIComponent(project.slug)}`}>
            <span className="boards-page__project-name">{project.name}</span>
            <span className="boards-page__project-slug">{project.slug}</span>
          </Link>
        </li>
      ))}
    </ul>
  );
}

// --- /boards/:slug: one project's board --------------------------------------

type BoardState =
  | { status: "loading" }
  | { status: "error"; notFound: boolean }
  | { status: "ready"; project: Project; epics: Epic[]; tasks: Task[]; refreshFailed: boolean };

interface PendingMove {
  /** The task as it was when the move was asked for: its `version` is what the writes send. */
  task: Task;
  to: OpenBoardStatus;
  ops: MoveOp[];
  confirm: MoveConfirmation;
}

interface Announcement {
  text: string;
  /** sign_in and read_only go to role=alert; everything else is polite. */
  urgent: boolean;
}

export function BoardsPage() {
  const { slug = "" } = useParams<{ slug: string }>();
  const { status: authStatus, user } = useAuth();
  const [searchParams, setSearchParams] = useSearchParams();
  const { reload, refresh, lastUpdated, markUpdated, now } = useLiveRefresh(AUTO_REFRESH_MS);
  const [state, setState] = useState<BoardState>({ status: "loading" });
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());
  const busyRef = useRef<Set<string>>(new Set());
  const [pending, setPending] = useState<PendingMove | null>(null);
  // Two copies of the latest message: `shown` is the visible line (never
  // emptied, so the board does not jump), `announcement` feeds the screen-reader
  // live regions (cleared then set, so a repeated message is read again).
  const [shown, setShown] = useState<Announcement>({ text: "", urgent: false });
  const [announcement, setAnnouncement] = useState<Announcement>({ text: "", urgent: false });
  const [forcedReadOnly, setForcedReadOnly] = useState(false);
  const [openMenu, setOpenMenu] = useState<string | null>(null);
  const [dragging, setDragging] = useState<{ id: string; from: BoardColumnId } | null>(null);
  const [dropOver, setDropOver] = useState<BoardColumnId | null>(null);
  const [focusCard, setFocusCard] = useState<string | null>(null);
  const timerState = useMyTimer();

  const authDisabled = authStatus === "disabled";
  // A permission 403 makes this board read-only until you open another one.
  useEffect(() => setForcedReadOnly(false), [slug]);
  const canWrite = !forcedReadOnly && (authDisabled || isWriterUser(user));

  const epicParam = searchParams.get("epic") || null;
  const query = (searchParams.get("q") ?? "").slice(0, QUERY_MAX);
  const showClosed = searchParams.get("closed") === "1";
  const rawTaskParam = searchParams.get(TASK_PARAM);
  const openTaskId = parseTaskParam(rawTaskParam);

  const updateParams = useCallback(
    (mutate: (params: URLSearchParams) => void) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          mutate(next);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  useEffect(() => {
    if (rawTaskParam !== null && openTaskId === null) updateParams((p) => p.delete(TASK_PARAM));
  }, [rawTaskParam, openTaskId, updateParams]);

  // Load and background-refresh. A card with a write in flight, or with a
  // newer local version, keeps its local copy (`mergeLoadedTasks`).
  useEffect(() => {
    let cancelled = false;
    setState((prev) => (prev.status === "ready" && prev.project.slug === slug ? prev : { status: "loading" }));
    Promise.all([getProject(slug), listEpics(slug), listTasks(slug, { limit: TASK_FETCH_LIMIT })]).then(
      ([project, epics, tasks]) => {
        if (cancelled) return;
        setState((prev) => ({
          status: "ready",
          project,
          epics,
          tasks: prev.status === "ready" && prev.project.slug === slug ? mergeLoadedTasks(prev.tasks, tasks, busyRef.current) : tasks,
          refreshFailed: false,
        }));
        markUpdated();
        refreshMyTimer();
      },
      (error: unknown) => {
        if (cancelled) return;
        setState((prev) =>
          prev.status === "ready" && prev.project.slug === slug
            ? { ...prev, refreshFailed: true }
            : { status: "error", notFound: error instanceof ApiError && error.status === 404 },
        );
      },
    );
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, reload]);

  // Return focus to a card after it moved (it remounts in its new column) or
  // after a dialog closed.
  useEffect(() => {
    if (!focusCard) return;
    document.querySelector<HTMLElement>(`[data-task-open="${CSS.escape(focusCard)}"]`)?.focus();
    setFocusCard(null);
  }, [focusCard, state]);

  const tasks = state.status === "ready" ? state.tasks : [];
  const visibleTasks = useMemo(() => filterBoardTasks(tasks, epicParam, query), [tasks, epicParam, query]);

  // Clear first, then set: an identical message twice in a row must change the
  // live region's text, or screen readers stay silent the second time.
  const announceTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(announceTimer.current), []);
  const announce = useCallback((text: string, urgent = false) => {
    clearTimeout(announceTimer.current);
    setShown({ text, urgent });
    setAnnouncement({ text: "", urgent: false });
    announceTimer.current = setTimeout(() => setAnnouncement({ text, urgent }), 50);
  }, []);

  const replaceTask = useCallback((next: Task) => {
    setState((prev) =>
      prev.status === "ready"
        ? { ...prev, tasks: prev.tasks.map((t) => (t.public_id === next.public_id ? next : t)) }
        : prev,
    );
  }, []);
  const dropTask = useCallback((publicId: string) => {
    setState((prev) => (prev.status === "ready" ? { ...prev, tasks: prev.tasks.filter((t) => t.public_id !== publicId) } : prev));
  }, []);
  const setBusyFor = useCallback((publicId: string, on: boolean) => {
    if (on) busyRef.current.add(publicId);
    else busyRef.current.delete(publicId);
    setBusy(new Set(busyRef.current));
  }, []);

  const writers = useMemo<MoveWriters>(
    () => ({
      release: (task, resetTo) => releaseTask(slug, task, resetTo),
      complete: (task) => completeTask(slug, task, {}),
      // `reopen` is sent only on a reopen; every other move omits it.
      setStatus: (task, status, reopen) => setTaskStatus(slug, task, status, undefined, reopen ? { reopen: true } : {}),
    }),
    [slug],
  );

  const execute = useCallback(
    async (snapshot: Task, to: OpenBoardStatus, ops: MoveOp[]) => {
      const id = snapshot.public_id;
      const title = snapshot.title;
      setBusyFor(id, true);
      replaceTask(optimisticTask(snapshot, ops));
      setFocusCard(id);
      try {
        const result = await runMoveOps(snapshot, ops, writers);
        if (result.ok || result.committed.length > 0) refreshMyTimer(true);
        if (result.ok) {
          replaceTask(result.task);
          const tookOver = result.committed.some((op) => op.kind === "release");
          const reopened = result.committed.some((op) => op.kind === "set_status" && op.reopen);
          const verb = tookOver ? "Taken over and moved" : reopened ? "Reopened and moved" : "Moved";
          announce(`${title}: ${verb} to ${columnLabel(to)}.`);
          return;
        }
        const recovery = recoverFromMoveError(result.error, result.committed);
        announce(`${title}: ${recovery.message}`, recovery.action === "sign_in" || recovery.action === "read_only");
        if (recovery.action === "read_only") setForcedReadOnly(true);
        const settle = settleFailedMove(snapshot, result.committed, recovery.action);
        if (settle.kind === "remove") {
          dropTask(id);
          return;
        }
        if (settle.kind === "restore") {
          replaceTask(settle.task);
          return;
        }
        try {
          replaceTask(await getTask(slug, id));
        } catch (error) {
          if (error instanceof ApiError && error.status === 404) {
            dropTask(id);
          } else {
            // Could not re-read: show the last state we know the server had,
            // and reload the whole board to settle it.
            replaceTask(settle.fallback);
            refresh();
          }
        }
      } finally {
        setBusyFor(id, false);
        // A rolled-back or re-read card remounts in another column, which drops
        // focus. Bring it back to the card unless the user has already moved on
        // to something else. (Checked before React re-renders, so "on this
        // card" still means the card's old element.)
        if (focusIsOnCardOrNowhere(id)) setFocusCard(id);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [slug, writers, announce, replaceTask, dropTask, setBusyFor],
  );

  const requestMove = useCallback(
    (publicId: string, from: BoardColumnId, to: BoardColumnId) => {
      if (busyRef.current.has(publicId)) return;
      const task = tasks.find((t) => t.public_id === publicId);
      if (!task) return;
      const plan = planMove({ task, from, to, caller: { user, authDisabled }, now: Date.now() });
      if (plan.kind === "noop") return;
      if (plan.kind === "refuse") {
        announce(`${task.title}: ${plan.message}`, plan.reason === "read_only");
        if (plan.action === "reload_board") refresh();
        return;
      }
      const target = to as OpenBoardStatus;
      if (plan.confirm) {
        setPending({ task, to: target, ops: plan.ops, confirm: plan.confirm });
        return;
      }
      void execute(task, target, plan.ops);
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [tasks, user, authDisabled, announce, execute],
  );

  const resolvePending = useCallback(
    (confirmed: boolean) => {
      const move = pending;
      setPending(null);
      if (!move) return;
      if (confirmed) void execute(move.task, move.to, move.ops);
      else setFocusCard(move.task.public_id);
    },
    [pending, execute],
  );

  // YOUR timer on a card or in the modal (TIME-7, 027b57a5): Stop where it
  // runs; Start on in-progress cards and on any open task in the modal.
  // Readers, and accounts without time tracking, see nothing.
  const renderTimer = (task: Task, variant: "card" | "modal", labelId?: string): ReactNode => {
    const control = timerControlFor({ state: timerState, slug, task, canWrite, variant });
    if (!control) return null;
    return (
      <TimerButton
        slug={slug}
        task={task}
        control={control}
        variant={variant}
        labelledBy={labelId}
        onMessage={variant === "card" ? announce : undefined}
      />
    );
  };

  // --- drag and drop ---------------------------------------------------------
  const canDropOn = useCallback(
    (column: BoardColumnId) => {
      if (!dragging) return false;
      const task = tasks.find((t) => t.public_id === dragging.id);
      return Boolean(task) && (moveTargets(task!.status) as BoardColumnId[]).includes(column);
    },
    [dragging, tasks],
  );

  const cardExtras = useCallback(
    (task: Task, column: BoardColumnId): StatusCardExtras => {
      const isBusy = busy.has(task.public_id);
      const targets = canWrite ? moveTargets(task.status) : [];
      const movable = targets.length > 0 && !isBusy;
      return {
        busy: isBusy,
        draggable: movable,
        className: [
          "board-card",
          movable ? "board-card--draggable" : "",
          dragging?.id === task.public_id ? "board-card--dragging" : "",
        ]
          .filter(Boolean)
          .join(" "),
        onDragStart: (event: DragEvent<HTMLLIElement>) => {
          if (!movable) {
            event.preventDefault();
            return;
          }
          event.dataTransfer.setData(DRAG_TYPE, task.public_id);
          event.dataTransfer.effectAllowed = "move";
          setOpenMenu(null);
          setDragging({ id: task.public_id, from: column });
        },
        onDragEnd: () => {
          setDragging(null);
          setDropOver(null);
        },
        actions: (labelId: string) => (
          <CardActions
            labelId={labelId}
            targets={targets}
            busy={isBusy}
            open={openMenu === task.public_id}
            onToggle={(open) => setOpenMenu(open ? task.public_id : null)}
            onPick={(to) => {
              setOpenMenu(null);
              requestMove(task.public_id, column, to);
            }}
            timer={renderTimer(task, "card", labelId)}
          />
        ),
      };
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [busy, canWrite, dragging, openMenu, requestMove, timerState, slug, announce],
  );

  const columnExtras = useCallback(
    (column: BoardColumnId): StatusColumnExtras | undefined => {
      if (!dragging) return undefined;
      const droppable = canDropOn(column);
      return {
        className: droppable
          ? `board-column--droppable${dropOver === column ? " board-column--drop-over" : ""}`
          : undefined,
        onDragOver: (event) => {
          if (!droppable || !isBoardDrag(event)) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = "move";
          if (dropOver !== column) setDropOver(column);
        },
        onDragLeave: (event) => {
          const related = event.relatedTarget;
          if (related instanceof Node && event.currentTarget.contains(related)) return;
          if (dropOver === column) setDropOver(null);
        },
        onDrop: (event) => {
          event.preventDefault();
          const drag = dragging;
          setDragging(null);
          setDropOver(null);
          if (drag && droppable && isBoardDrag(event)) requestMove(drag.id, drag.from, column);
        },
      };
    },
    [dragging, dropOver, canDropOn, requestMove],
  );

  const openTask = useCallback((publicId: string) => updateParams((p) => p.set(TASK_PARAM, publicId)), [updateParams]);
  const closeTask = useCallback(() => {
    updateParams((p) => p.delete(TASK_PARAM));
    if (openTaskId) {
      const opener = document.querySelector<HTMLElement>(`[data-task-open="${CSS.escape(openTaskId)}"]`);
      (opener ?? document.querySelector<HTMLElement>(".boards-page__title"))?.focus();
    }
  }, [updateParams, openTaskId]);

  const project = state.status === "ready" ? state.project : null;
  const epics = state.status === "ready" ? state.epics : [];
  // CLIENT-8: the task modal's Client row. Names are fetched only when something here names a client.
  const clientNames = useClientNames(
    slug,
    state.status === "ready" && state.project.slug === slug && anyClient(state.project, state.epics, state.tasks),
    reload,
  );

  return (
    <section className="boards-page">
      <p className="boards-page__back">
        <Link to="/boards">&larr; All boards</Link>
      </p>
      <header className="boards-page__header">
        <h1 className="boards-page__title" tabIndex={-1}>
          {project ? project.name : slug}
        </h1>
        <div className="boards-page__header-controls">
          {!canWrite && state.status === "ready" && <Badge label="Read-only" />}
          {lastUpdated !== null && (
            <span className="boards-page__muted">Updated {formatRelativeTime(now - lastUpdated)}</span>
          )}
          <button type="button" className="boards-page__button" onClick={refresh}>
            Refresh
          </button>
        </div>
      </header>

      {/* Live regions: screen-reader only and always mounted, so the text is
          announced when it changes. The visible line below mirrors them. */}
      <p className="sr-only" role="status" aria-live="polite">
        {announcement.urgent ? "" : announcement.text}
      </p>
      <p className="sr-only" role="alert">
        {announcement.urgent ? announcement.text : ""}
      </p>
      <p
        className={shown.urgent ? "boards-page__message boards-page__message--urgent" : "boards-page__message"}
        aria-hidden="true"
      >
        {shown.text}
      </p>
      <p className="boards-page__refresh-error" role="status">
        {state.status === "ready" && state.refreshFailed ? "Couldn't refresh the board. Showing what was loaded last." : ""}
      </p>

      {state.status === "loading" && <p className="boards-page__muted">Loading the board…</p>}
      {state.status === "error" && (
        <Card className="boards-page__error">
          <p>{state.notFound ? "This project doesn't exist or you can't see it." : "Couldn't load this board."}</p>
          {!state.notFound && (
            <button type="button" className="boards-page__button" onClick={refresh}>
              Try again
            </button>
          )}
        </Card>
      )}

      {state.status === "ready" && (
        <>
          <BoardFilters
            epics={epics}
            epicParam={epicParam}
            query={query}
            onEpicChange={(value) => updateParams((p) => (value ? p.set("epic", value) : p.delete("epic")))}
            onQueryChange={(value) => updateParams((p) => (value ? p.set("q", value) : p.delete("q")))}
          />
          <p className="boards-page__hint">
            {canWrite
              ? "Use a card's Move to… button, or drag the card to another column."
              : "You can view this board but not move tasks."}
          </p>
          <StatusBoard
            heading="Tasks"
            tasks={visibleTasks}
            now={now}
            showClosed={showClosed}
            onShowClosedChange={(on) => updateParams((p) => (on ? p.set("closed", "1") : p.delete("closed")))}
            onOpenTask={openTask}
            cardExtras={cardExtras}
            columnExtras={columnExtras}
          />
        </>
      )}

      {pending && (
        <ConfirmMoveDialog
          confirm={pending.confirm}
          toLabel={columnLabel(pending.to)}
          taskTitle={pending.task.title}
          now={now}
          onResolve={resolvePending}
        />
      )}

      {openTaskId && (
        <TaskDetailModal
          key={openTaskId}
          slug={slug}
          publicId={openTaskId}
          summary={tasks.find((t) => t.public_id === openTaskId)}
          epics={epics}
          project={project}
          clientNames={clientNames}
          onClose={closeTask}
          actions={(() => {
            const task = tasks.find((t) => t.public_id === openTaskId);
            return task ? renderTimer(task, "modal") : null;
          })()}
        />
      )}
    </section>
  );
}

// --- pieces ------------------------------------------------------------------

interface BoardFiltersProps {
  epics: ReadonlyArray<Epic>;
  epicParam: string | null;
  query: string;
  onEpicChange: (value: string) => void;
  onQueryChange: (value: string) => void;
}

/** Epic picker and search box; both live in the URL. Exported for render tests. */
export function BoardFilters({ epics, epicParam, query, onEpicChange, onQueryChange }: BoardFiltersProps) {
  const epicId = useId();
  const queryId = useId();
  const known = epicParam === null || epicParam === NO_EPIC_PARAM || epics.some((e) => e.key === epicParam);
  return (
    <div className="boards-page__filters">
      <div className="boards-page__field">
        <label htmlFor={epicId}>Epic</label>
        <select id={epicId} value={epicParam ?? ""} onChange={(event) => onEpicChange(event.currentTarget.value)}>
          <option value="">All epics</option>
          <option value={NO_EPIC_PARAM}>No epic</option>
          {!known && <option value={epicParam ?? ""}>Unknown epic</option>}
          {epics.map((epic) => (
            <option key={epic.key} value={epic.key}>
              {epic.key} – {epic.title}
            </option>
          ))}
        </select>
      </div>
      <div className="boards-page__field">
        <label htmlFor={queryId}>Search</label>
        <input
          id={queryId}
          type="search"
          value={query}
          maxLength={QUERY_MAX}
          placeholder="Title or key"
          onChange={(event) => onQueryChange(event.currentTarget.value)}
        />
      </div>
    </div>
  );
}

interface CardActionsProps {
  /** The card's key text id: the menu button is named "Move to… <key>". */
  labelId: string;
  /** Columns offered; empty means no menu (and no drag). */
  targets: ReadonlyArray<OpenBoardStatus>;
  busy: boolean;
  open: boolean;
  onToggle: (open: boolean) => void;
  onPick: (to: OpenBoardStatus) => void;
  /** Your timer control for this card (TIME-7), or null for nothing. */
  timer?: ReactNode;
}

/**
 * The card's actions row: a drag grip and the "Move to…" disclosure. The
 * disclosure is the keyboard and touch path for every move a drag can make.
 * Exported for render tests.
 */
export function CardActions({ labelId, targets, busy, open, onToggle, onPick, timer }: CardActionsProps) {
  const buttonId = useId();
  const listId = useId();
  const toggleRef = useRef<HTMLButtonElement>(null);
  if (targets.length === 0 && !timer) return null;

  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key === "Escape" && open) {
      event.stopPropagation();
      onToggle(false);
      toggleRef.current?.focus();
    }
  };

  return (
    <div className="board-card__actions" onKeyDown={onKeyDown}>
      {timer}
      {targets.length > 0 && (
        <>
          <span className="board-card__grip" aria-hidden="true" />
          <button
            ref={toggleRef}
            type="button"
            id={buttonId}
            className="board-card__move"
            aria-expanded={open}
            aria-controls={listId}
            aria-labelledby={`${buttonId} ${labelId}`}
            disabled={busy}
            onClick={() => onToggle(!open)}
          >
            {busy ? "Moving…" : "Move to…"}
          </button>
          {open && !busy && (
            <ul className="board-card__targets" id={listId} aria-labelledby={buttonId}>
              {targets.map((to) => (
                <li key={to}>
                  <button type="button" className="board-card__target" onClick={() => onPick(to)}>
                    {columnLabel(to)}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}

interface ConfirmMoveDialogProps {
  confirm: MoveConfirmation;
  toLabel: string;
  taskTitle: string;
  /** Re-checks the lease at render time; the plan's `leaseLive` is a snapshot. */
  now: number;
  /** Called once the dialog has closed: true for the confirm button, false otherwise. */
  onResolve: (confirmed: boolean) => void;
}

/**
 * The take-over and reopen confirmation, in a native modal `<dialog>`: the page
 * behind is inert, Escape cancels, focus starts on Cancel. The holder is
 * cleaned by `confirmationCopy` (`displayHolder`) and shown only as text,
 * in a labelled, clipped frame. Exported for render tests.
 */
export function ConfirmMoveDialog({ confirm, toLabel, taskTitle, now, onResolve }: ConfirmMoveDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const confirmed = useRef(false);
  const titleId = useId();
  const bodyId = useId();
  const taskId = useId();
  const copy = confirmationCopy(confirm, toLabel, formatBoardTime, now);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) {
      if (typeof dialog.showModal !== "function") {
        // No <dialog> support: never move without the confirmation.
        onResolve(false);
        return;
      }
      dialog.showModal();
      cancelRef.current?.focus();
    }
    return () => {
      if (dialog?.open) dialog.close();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleClose = () => {
    if (dialogRef.current?.open) return;
    onResolve(confirmed.current);
  };

  return (
    <dialog
      ref={dialogRef}
      className="board-confirm"
      aria-labelledby={titleId}
      aria-describedby={`${taskId} ${bodyId}`}
      onClose={handleClose}
    >
      <h2 className="board-confirm__title" id={titleId}>
        {copy.title}
      </h2>
      <p className="board-confirm__task" id={taskId}>
        {taskTitle}
      </p>
      <p className="board-confirm__body" id={bodyId}>
        {copy.body}
      </p>
      {copy.holder !== null && (
        <dl className="board-confirm__holder">
          <dt className="board-confirm__holder-label">Agent</dt>
          <dd className="board-confirm__holder-name">{copy.holder}</dd>
        </dl>
      )}
      <div className="board-confirm__buttons">
        <button ref={cancelRef} type="button" className="boards-page__button" onClick={() => dialogRef.current?.close()}>
          {copy.cancelLabel}
        </button>
        <button
          type="button"
          className="boards-page__button boards-page__button--primary"
          onClick={() => {
            confirmed.current = true;
            dialogRef.current?.close();
          }}
        >
          {copy.confirmLabel}
        </button>
      </div>
    </dialog>
  );
}
