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
 * (opens the task detail modal), `?client=<client public_id>` (BOARDUI-9:
 * only tasks whose EFFECTIVE client is that client, filtered by the server,
 * `GET .../tasks?client=`; any reader may use it).
 *
 * Client overrides (BOARDUI-9): a caller who holds billing on the project
 * (`useRateAccess`, as BILLING-7) and may write gets a "Client settings"
 * panel (the project's and each epic's override) and a Change client control
 * in the task modal. Everyone else sees the clients read-only. The server
 * enforces billing on every one of these writes.
 *
 * New task (BOARDUI-11): a writer gets a "New task" button that opens
 * `NewTaskDialog` (`POST .../tasks`), preselecting the board's epic filter.
 * Edit (BOARDUI-12): the same writer gets "Edit" in the task modal
 * (`TaskEditPanel`, `PATCH .../tasks/{id}` with `If-Match`).
 * Order and epic (BOARDUI-14): a card's "Move to…" menu also offers "Up/Down in
 * this column" (`PATCH {position}`, `lib/boardOrder.ts`) and "Another epic…"
 * (`MoveToEpicDialog`, `PATCH {epic_key}`); a card dragged onto another card of
 * its own column is placed before it.
 *
 * Sprints (SPRINT-18): `?sprint=<key>` (or `backlog`) shows only that
 * sprint's tasks, filtered by the server (`GET .../tasks?sprint=`). BOARDUI-15:
 * with no `?sprint=` (and no `?task=`) the board opens the project's one active
 * iteration, written to the URL by a history replace after the sprint list
 * loads (tasks are fetched once, filtered); "All tasks" is the explicit
 * `?sprint=*`, which is never re-defaulted. If the list fails or takes over ~4 s
 * the board shows all tasks. A `?task=` link opens on all tasks and closing its
 * dialog sets `sprint=*`. A sprint
 * picker and the sprint header (`SprintHeader`: state, dates, milestone, goal)
 * sit above the filters; a writer gets Start on a planned iteration
 * (`POST .../sprints/{key}/start` with `If-Match`). Close is SPRINT-9: the
 * header takes an `onClose` hook, not passed until that route exists.
 *
 * New sprint / Edit sprint (SPRINT-22): a writer gets "New sprint" in the
 * header and "Edit sprint" on an iteration's header (`PlanFormDialog`). A new
 * sprint is chosen at once, and its header offers Start (saying first when
 * another sprint holds the single active slot).
 *
 * `isWriterUser` only hides the controls; the server enforces every write.
 * Everything from the server renders as React text nodes: no inline styles,
 * no `dangerouslySetInnerHTML` (CSP).
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type { DragEvent, KeyboardEvent, ReactNode } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { ApiError, getProject, getTask, listEpics, listProjects, listTasks } from "../api/client";
import { isClientId, setEpicClient, setProjectClient, setTaskClient } from "../api/clients";
import { completeTask, createTask, patchTask, releaseTask, setTaskStatus, type TaskCreateBody, type TaskPatchBody } from "../api/tasksWrite";
import type { Epic, Project, Task } from "../api/types";
import { useAuth } from "../auth/AuthContext";
import { isWriterUser } from "../auth/session";
import { Badge } from "../components/Badge";
import { Card } from "../components/Card";
import { StatusBoard, type StatusCardExtras, type StatusColumnExtras } from "../components/StatusBoard";
import { TaskDetailModal, type TaskEdit } from "../components/TaskDetailModal";
import { useClientNames } from "../hooks/useClientNames";
import { useRateAccess } from "../hooks/useRateAccess";
import { ClientOverrideEditor } from "../components/ClientOverrideEditor";
import { NewTaskDialog } from "../components/NewTaskDialog";
import { AdvisoryNotice, advisorySpeech } from "../components/AdvisoryNotice";
import { useSprintList, useSprints } from "../hooks/useSprints";
import { SprintHeader } from "../components/SprintHeader";
import { closeSprint, createSprint, getSprint, sprintOf, startSprint, updateSprint, type Sprint } from "../api/sprints";
import { PlanFormDialog } from "../components/PlanFormDialog";
import { useMilestoneOptions } from "../hooks/useMilestoneOptions";
import { sprintSpec } from "../lib/planForm";
import {
  ALL_SPRINTS,
  SPRINT_PARAM,
  pickDefaultSprint,
  closeFailure,
  isCrossMilestone,
  closeOutcomeAfterReread,
  closedMessage,
  isSprintKey,
  parseSprintParam,
  startFailure,
  startOutcomeAfterReread,
  tasks as taskCount,
  type CloseOutcome,
  type StartOutcome,
} from "../lib/sprintBoard";
import { SPRINT_NOT_FOUND } from "../lib/sprintChoice";
import { advisoriesOf, type Advisory } from "../lib/advisories";
import { MoveToEpicDialog } from "../components/MoveToEpicDialog";
import { planReorder } from "../lib/boardOrder";
import {
  anyClient,
  clientName,
  describeClientSource,
  epicClient,
  projectClient,
  type ClientNames,
} from "../lib/clientCascade";
import type { OverrideRecovery } from "../lib/clientOverride";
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
import { BOARD_COLUMNS, NO_EPIC_PARAM, bucketTasksByStatus, filterTasksForEpic, type BoardColumnId } from "../lib/epicBoard";
import { TASK_PARAM, parseTaskParam } from "../lib/taskDetail";
import { heldBy, knownOwners } from "../lib/taskEdit";
import { RECONCILE_SKEW_MS, findCreatedTask, knownComponents, reconcileQuery, taskWriteFailure, type TaskWriteRecovery } from "../lib/taskForm";
import "./BoardsPage.css";

/** Same fetch cap as the project page; the API paginates by default. */
const TASK_FETCH_LIMIT = 1000;

/** A close re-sends while the server reports "out of time" (~8 s per request): at most this many rounds per click. */
const CLOSE_MAX_ROUNDS = 30;
/** Consecutive 5xx / lost answers re-sent before re-reading the sprint instead. */
const CLOSE_MAX_TRANSIENT = 2;
/** Pause before re-sending after a 5xx or lost answer (doubled on the second). */
const CLOSE_RETRY_PAUSE_MS = 1000;

/** Same background-refresh cadence as the project page. */
const AUTO_REFRESH_MS = 30_000;

/** Longest search we keep; also caps a `?q=` prefilled from a crafted link. */
const QUERY_MAX = 200;

/** The board's client filter (BOARDUI-9): an effective-client `public_id`. */
export const CLIENT_PARAM = "client";

/**
 * True when a load for (`slug`, `client`) may MERGE into `prev` (same project
 * AND same `?client=`). Otherwise it is a new board: show loading, then replace
 * the tasks wholesale, so a filtered list never merges into an unfiltered one
 * or the other way round.
 */
export function sameBoard(
  prev: { status: string; project?: { slug: string }; client?: string | null; sprint?: string | null },
  slug: string,
  client: string | null,
  sprint: string | null = null,
): boolean {
  return prev.status === "ready" && prev.project?.slug === slug && prev.client === client && (prev.sprint ?? null) === sprint;
}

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
  | { status: "error"; notFound: boolean; sprintNotFound?: boolean }
  | {
      status: "ready";
      project: Project;
      epics: Epic[];
      tasks: Task[];
      refreshFailed: boolean;
      /** The `?client=` the tasks were loaded for (null: all tasks). */
      client: string | null;
      /** SPRINT-18: the `?sprint=` the tasks were loaded for (null: all tasks). */
      sprint: string | null;
    };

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

/** BOARDUI-15: how long the board waits for the sprint list before showing all tasks. */
const DEFAULT_SPRINT_WAIT_MS = 4000;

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
  // BOARDUI-14: the card a same-column drag would be placed before, and the open Move to epic dialog.
  const [dropBefore, setDropBefore] = useState<string | null>(null);
  const [moveEpic, setMoveEpic] = useState<Task | null>(null);
  // Focus a card's "Move to…" toggle once it has re-rendered (after a reorder, or a cancelled Move to epic).
  const [focusToggle, setFocusToggle] = useState<string | null>(null);
  useEffect(() => {
    if (!focusToggle) return;
    const el =
      document.querySelector<HTMLElement>(`[data-move-toggle="${CSS.escape(focusToggle)}"]`) ??
      document.querySelector<HTMLElement>(`[data-task-open="${CSS.escape(focusToggle)}"]`);
    el?.focus();
    setFocusToggle(null);
  });
  const timerState = useMyTimer();
  // SPRINT-17: the joinable sprints (the Sprint pickers), and a create's advisories shown on the page.
  const { choices: sprints, reloadSprints } = useSprints(slug, reload);
  // SPRINT-18: every sprint (the picker and the header).
  const sprintList = useSprintList(slug, reload);
  // SPRINT-22: the open New/Edit sprint form (edit: the sprint as read), and the sprint this page just created.
  const [sprintForm, setSprintForm] = useState<{ sprint?: Sprint } | null>(null);
  const [justCreatedSprint, setJustCreatedSprint] = useState<string | null>(null);
  const [focusSprintTrigger, setFocusSprintTrigger] = useState<string | null>(null);
  const newSprintButtonRef = useRef<HTMLButtonElement>(null);
  const milestoneOptions = useMilestoneOptions(slug, sprintForm !== null);
  useEffect(() => {
    setSprintForm(null);
    setJustCreatedSprint(null);
  }, [slug]);
  useEffect(() => {
    if (focusSprintTrigger === null) return;
    // Back to what opened the form: Edit sprint, else New sprint, else the heading (never <body>).
    const edit = focusSprintTrigger ? document.querySelector<HTMLElement>(`[data-sprint-edit="${CSS.escape(focusSprintTrigger)}"]`) : null;
    (edit ?? newSprintButtonRef.current ?? document.querySelector<HTMLElement>(".boards-page__title"))?.focus();
    setFocusSprintTrigger(null);
  }, [focusSprintTrigger]);
  const [createdNote, setCreatedNote] = useState<{ subject: string; advisories: ReadonlyArray<Advisory> } | null>(null);
  useEffect(() => setCreatedNote(null), [slug]);
  // BOARDUI-11: the open "New task" form; `before`/`since` let a lost answer be checked (findCreatedTask).
  const [newTask, setNewTask] = useState<{ before: ReadonlySet<string>; since: number } | null>(null);
  const newTaskButtonRef = useRef<HTMLButtonElement>(null);
  const [focusNewTask, setFocusNewTask] = useState(false);
  useEffect(() => {
    if (!focusNewTask) return;
    // After a 403 the button is gone (read-only): fall back to the heading, never <body>.
    (newTaskButtonRef.current ?? document.querySelector<HTMLElement>(".boards-page__title"))?.focus();
    setFocusNewTask(false);
  }, [focusNewTask]);

  const authDisabled = authStatus === "disabled";
  // A permission 403 makes this board read-only until you open another one.
  useEffect(() => setForcedReadOnly(false), [slug]);
  const canWrite = !forcedReadOnly && (authDisabled || isWriterUser(user));

  const epicParam = searchParams.get("epic") || null;
  const query = (searchParams.get("q") ?? "").slice(0, QUERY_MAX);
  const showClosed = searchParams.get("closed") === "1";
  const rawTaskParam = searchParams.get(TASK_PARAM);
  const openTaskId = parseTaskParam(rawTaskParam);
  // `?client=`: only a canonical (lower-case uuid) id is sent; anything else is dropped from the URL.
  const rawClientParam = searchParams.get(CLIENT_PARAM);
  const clientParam = isClientId(rawClientParam) ? rawClientParam : null;
  // SPRINT-18: `?sprint=`: only a plain key is sent; anything else is dropped from the URL.
  const rawSprintParam = searchParams.get(SPRINT_PARAM);
  const urlSprint = parseSprintParam(rawSprintParam);
  // BOARDUI-15: with no `?sprint=` (and no `?task=` deep link) the board opens the project's active sprint. Until
  // the sprint list has answered nothing is fetched (`awaitingSprints`), so the tasks load once, already filtered.
  // `settledSlug`: the list answered once for this project (or the URL chose), so a later list reload never re-defaults.
  const listResolved = sprintList.sprints !== null || sprintList.failed;
  const [settledSlug, setSettledSlug] = useState<string | null>(null);
  const defaultOpen = rawSprintParam === null && rawTaskParam === null && settledSlug !== slug;
  const awaitingSprints = defaultOpen && !listResolved;
  const defaultSprint = defaultOpen && listResolved ? pickDefaultSprint(sprintList.sprints ?? []) : null;
  const sprintParam = urlSprint ?? defaultSprint;
  // Another project or another `?client=` is another board: the open form (and its `before`) does not carry over.
  useEffect(() => setNewTask(null), [slug, clientParam, sprintParam]);
  // BOARDUI-9: client overrides are offered only to a billing holder who may write.
  // Readers who could never edit are not probed at all.
  const rateAccess = useRateAccess(slug, canWrite);
  // A 403 from any client write means no billing here after all: every editor stops offering Change.
  const [clientsLocked, setClientsLocked] = useState(false);
  useEffect(() => setClientsLocked(false), [slug]);
  const canEditClients = canWrite && rateAccess === "billing";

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

  // The default is written to the URL by a history REPLACE (one entry; Back leaves the board).
  useEffect(() => {
    if (!listResolved) return;
    if (defaultSprint !== null) updateParams((p) => p.set(SPRINT_PARAM, defaultSprint));
    else setSettledSlug(slug);
  }, [listResolved, defaultSprint, slug, updateParams]);
  useEffect(() => {
    if (listResolved && rawSprintParam !== null) setSettledSlug(slug);
  }, [listResolved, rawSprintParam, slug]);
  // A `?task=` deep link opens on all tasks at once: closing its dialog before the list answers must not re-default.
  useEffect(() => {
    if (rawTaskParam !== null) setSettledSlug(slug);
  }, [rawTaskParam, slug]);
  // A sprint list that never answers (or is cancelled by every auto-refresh) must not hang the board: after
  // DEFAULT_SPRINT_WAIT_MS give up on the default and load all tasks. A later list does not re-default (settled).
  useEffect(() => {
    if (!awaitingSprints) return;
    const timer = setTimeout(() => setSettledSlug(slug), DEFAULT_SPRINT_WAIT_MS);
    return () => clearTimeout(timer);
  }, [awaitingSprints, slug]);
  useEffect(() => {
    if (rawTaskParam !== null && openTaskId === null) updateParams((p) => p.delete(TASK_PARAM));
  }, [rawTaskParam, openTaskId, updateParams]);
  useEffect(() => {
    if (rawClientParam !== null && clientParam === null) updateParams((p) => p.delete(CLIENT_PARAM));
  }, [rawClientParam, clientParam, updateParams]);
  useEffect(() => {
    if (rawSprintParam !== null && rawSprintParam !== ALL_SPRINTS && urlSprint === null) updateParams((p) => p.delete(SPRINT_PARAM));
  }, [rawSprintParam, urlSprint, updateParams]);

  // Load and background-refresh. A card with a write in flight, or with a
  // newer local version, keeps its local copy (`mergeLoadedTasks`).
  useEffect(() => {
    let cancelled = false;
    // A different project, or a different `?client=`, is a new board: never show the old tasks under the new filter.
    const same = (prev: BoardState) => sameBoard(prev, slug, clientParam, sprintParam);
    setState((prev) => (same(prev) ? prev : { status: "loading" }));
    if (awaitingSprints) return;
    const taskQuery = {
      limit: TASK_FETCH_LIMIT,
      ...(clientParam ? { client: clientParam } : {}),
      ...(sprintParam ? { sprint: sprintParam } : {}),
    };
    // The backlog sprint is created on first use: a project without one has an EMPTY backlog, not a missing sprint.
    const tasksLoad = listTasks(slug, taskQuery).catch((error: unknown) => {
      if (sprintParam === "backlog" && error instanceof ApiError && error.status === 404 && error.message === SPRINT_NOT_FOUND) return [];
      throw error;
    });
    Promise.all([getProject(slug), listEpics(slug), tasksLoad]).then(
      ([project, epics, tasks]) => {
        if (cancelled) return;
        setState((prev) => ({
          status: "ready",
          project,
          epics,
          tasks: same(prev) && prev.status === "ready" ? mergeLoadedTasks(prev.tasks, tasks, busyRef.current) : tasks,
          refreshFailed: false,
          client: clientParam,
          sprint: sprintParam,
        }));
        markUpdated();
        refreshMyTimer();
      },
      (error: unknown) => {
        if (cancelled) return;
        setState((prev) =>
          same(prev)
            ? { ...prev, refreshFailed: true }
            : sprintParam !== null && error instanceof ApiError && error.status === 404 && error.message === SPRINT_NOT_FOUND
              ? { status: "error", notFound: false, sprintNotFound: true }
              : { status: "error", notFound: error instanceof ApiError && error.status === 404 },
        );
      },
    );
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, reload, clientParam, sprintParam, awaitingSprints]);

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

  // --- order within a column (BOARDUI-14) -----------------------------------
  // The columns exactly as StatusBoard shows them (`bucketTasksByStatus` on the visible cards).
  const columnOrder = useMemo(
    () => new Map(bucketTasksByStatus(visibleTasks, showClosed).columns.map((c) => [c.id, c.tasks] as const)),
    [visibleTasks, showClosed],
  );
  const reorderTask = useCallback(
    async (publicId: string, column: BoardColumnId, to: number, direction?: "up" | "down") => {
      if (busyRef.current.has(publicId)) return;
      const order = columnOrder.get(column) ?? [];
      const from = order.findIndex((t) => t.public_id === publicId);
      const task = order[from];
      const plan = from >= 0 ? planReorder(order, from, to) : null;
      if (!task) return;
      // Already there (e.g. dropped on the card just below it): nothing to move, nothing to say.
      if (Math.max(0, Math.min(order.length - 1, to)) === from) return;
      if (!plan) {
        // No position fits strictly between the neighbours: say so rather than stay silent.
        announce(`${task.display_id}: no room to move it there. Move a neighbouring card first.`);
        return;
      }
      setBusyFor(publicId, true);
      replaceTask({ ...task, position: plan.position });
      try {
        const updated = await patchTask(slug, task, { position: plan.position });
        replaceTask(updated);
        const where = `now ${plan.landedIndex + 1} of ${order.length} in ${columnLabel(column)}`;
        announce(`${task.display_id} ${direction === "up" ? "moved up" : direction === "down" ? "moved down" : "moved"}: ${where}.`);
      } catch (err) {
        replaceTask(task);
        const failure = taskWriteFailure(err, "saved");
        // Worded for a reorder: the user opened nothing, so the edit-panel copy ("edit again") does not fit.
        const holder = heldBy(task);
        const text =
          failure.kind === "stale"
            ? `${task.display_id} changed elsewhere. Its place was not changed. Reloading the board.`
            : failure.kind === "held"
              ? `${task.display_id} is held by ${holder ?? "an agent"}. Only they or a project manager can reorder it. Its place was not changed.`
              : `${task.display_id}: ${failure.message.replace("Nothing was saved.", "Its place was not changed.")}`;
        announce(text, failure.recovery === "read_only" || failure.recovery === "sign_in");
        if (failure.recovery === "read_only") setForcedReadOnly(true);
        if (failure.kind === "stale" || failure.recovery === "reconcile") refresh();
      } finally {
        setBusyFor(publicId, false);
        // Back on the card's Move to… toggle, so the next Up/Down is one keystroke away,
        // unless the user has moved on to something else meanwhile.
        if (focusIsOnCardOrNowhere(publicId)) setFocusToggle(publicId);
      }
    },
    [columnOrder, slug, replaceTask, setBusyFor, announce, refresh],
  );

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
      // BOARDUI-14: a card can also be reordered in its column (when it has neighbours) and moved to another epic.
      const order = columnOrder.get(column) ?? [];
      const index = order.findIndex((t) => t.public_id === task.public_id);
      const reorderable = canWrite && !isBusy && index >= 0 && order.length > 1;
      const movable = (targets.length > 0 || reorderable) && !isBusy;
      // The card just below the dragged one is no target: dropping "before" it would leave the card where it is.
      const dragFrom = dragging ? order.findIndex((t) => t.public_id === dragging.id) : -1;
      const sameColumnDrag =
        dragging !== null && dragging.from === column && dragging.id !== task.public_id && index !== dragFrom + 1;
      return {
        busy: isBusy,
        draggable: movable,
        className: [
          "board-card",
          movable ? "board-card--draggable" : "",
          dragging?.id === task.public_id ? "board-card--dragging" : "",
          sameColumnDrag && dropBefore === task.public_id ? "board-card--drop-before" : "",
        ]
          .filter(Boolean)
          .join(" "),
        onDragOver: sameColumnDrag
          ? (event: DragEvent<HTMLLIElement>) => {
              if (!isBoardDrag(event)) return;
              event.preventDefault();
              event.dataTransfer.dropEffect = "move";
              if (dropBefore !== task.public_id) setDropBefore(task.public_id);
            }
          : undefined,
        onDragLeave: sameColumnDrag
          ? (event: DragEvent<HTMLLIElement>) => {
              const related = event.relatedTarget;
              if (related instanceof Node && event.currentTarget.contains(related)) return;
              if (dropBefore === task.public_id) setDropBefore(null);
            }
          : undefined,
        onDrop: sameColumnDrag
          ? (event: DragEvent<HTMLLIElement>) => {
              event.preventDefault();
              event.stopPropagation();
              const drag = dragging;
              setDragging(null);
              setDropOver(null);
              setDropBefore(null);
              if (!drag || !isBoardDrag(event)) return;
              const from = order.findIndex((t) => t.public_id === drag.id);
              // Placed before this card: in the column without the dragged card, that is this card's index.
              if (from >= 0) void reorderTask(drag.id, column, from < index ? index - 1 : index);
            }
          : undefined,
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
          setDropBefore(null);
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
            taskId={task.public_id}
            reorder={
              reorderable
                ? {
                    up: index > 0,
                    down: index < order.length - 1,
                    onMove: (direction) => {
                      setOpenMenu(null);
                      void reorderTask(task.public_id, column, direction === "up" ? index - 1 : index + 1, direction);
                    },
                  }
                : undefined
            }
            onMoveEpic={
              canWrite && !isBusy
                ? () => {
                    setOpenMenu(null);
                    setMoveEpic(task);
                  }
                : undefined
            }
          />
        ),
      };
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [busy, canWrite, dragging, dropBefore, columnOrder, openMenu, requestMove, timerState, slug, announce],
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
    // BOARDUI-15: leave the URL saying what is shown (all tasks), so a reload or share is the same view.
    updateParams((p) => {
      p.delete(TASK_PARAM);
      if (!p.has(SPRINT_PARAM)) p.set(SPRINT_PARAM, ALL_SPRINTS);
    });
    if (openTaskId) {
      const opener = document.querySelector<HTMLElement>(`[data-task-open="${CSS.escape(openTaskId)}"]`);
      (opener ?? document.querySelector<HTMLElement>(".boards-page__title"))?.focus();
    }
  }, [updateParams, openTaskId]);

  const project = state.status === "ready" ? state.project : null;
  const epics = state.status === "ready" ? state.epics : [];
  // CLIENT-8: the task modal's Client row. Names are fetched only when something here names a client,
  // a `?client=` filter is on, or the caller may set a client (BOARDUI-9: they need the list to pick from).
  const clientNames = useClientNames(
    slug,
    state.status === "ready" &&
      state.project.slug === slug &&
      (canEditClients || clientParam !== null || anyClient(state.project, state.epics, state.tasks)),
    reload,
  );

  // BOARDUI-9: after a failed client write, re-read what may have changed.
  const onClientRecovery = useCallback(
    (recovery: OverrideRecovery) => {
      if (recovery === "reload" || recovery === "reload_clients") refresh();
      if (recovery === "no_billing") setClientsLocked(true);
    },
    [refresh],
  );
  const taskClientEdit = useMemo(
    () =>
      canEditClients
        ? {
            save: async (task: Task, next: string | null) => {
              const updated = await setTaskClient(slug, task, next);
              replaceTask(updated);
              // Its effective client may have left the `?client=` filter.
              if (clientParam) refresh();
              return updated;
            },
            onRecovery: onClientRecovery,
          }
        : undefined,
    [canEditClients, slug, replaceTask, clientParam, refresh, onClientRecovery],
  );
  const saveProjectClient = useCallback(
    async (expected: string | null, next: string | null) => {
      const updated = await setProjectClient(slug, expected, next);
      setState((prev) => (prev.status === "ready" && prev.project.slug === slug ? { ...prev, project: { ...prev.project, ...updated } } : prev));
      // Every inheriting epic and task changed client with it.
      refresh();
    },
    [slug, refresh],
  );
  const saveEpicClient = useCallback(
    async (key: string, expected: string | null, next: string | null) => {
      const updated = await setEpicClient(slug, key, expected, next);
      setState((prev) =>
        prev.status === "ready" && prev.project.slug === slug
          ? { ...prev, epics: prev.epics.map((e) => (e.key === key ? { ...e, ...updated } : e)) }
          : prev,
      );
      refresh();
    },
    [slug, refresh],
  );

  // --- new task (BOARDUI-11) -------------------------------------------------
  // Every task this page created, shown or not: a later reconcile must never mistake one for a new one.
  const createdHere = useRef<Set<string>>(new Set());
  const openNewTask = () =>
    setNewTask({ before: new Set([...tasks.map((t) => t.public_id), ...createdHere.current]), since: Date.now() - RECONCILE_SKEW_MS });
  const createOnBoard = useCallback((body: TaskCreateBody) => createTask(slug, body), [slug]);
  const reconcileOnBoard = useCallback(
    async (body: TaskCreateBody) => {
      if (!newTask) return undefined;
      // Unfiltered by `?client=`, narrowed to the epic and title so one page holds every candidate.
      const rows = await listTasks(slug, reconcileQuery(body, TASK_FETCH_LIMIT));
      return findCreatedTask(newTask.before, rows, body, newTask.since, rows.length >= TASK_FETCH_LIMIT);
    },
    [slug, newTask],
  );
  const onTaskCreated = useCallback(
    (task: Task) => {
      setNewTask(null);
      const advisories = advisoriesOf(task);
      setCreatedNote(advisories.length > 0 ? { subject: task.display_id, advisories } : null);
      createdHere.current.add(task.public_id);
      // Under `?client=` the server decides membership: show the task only when it bills to that client.
      const inFilter =
        (clientParam === null || task.effective_client_id === clientParam) && (sprintParam === null || task.sprint === sprintParam);
      if (inFilter) {
        setState((prev) =>
          prev.status === "ready" && prev.project.slug === slug && !prev.tasks.some((t) => t.public_id === task.public_id)
            ? { ...prev, tasks: [...prev.tasks, task] }
            : prev,
        );
      }
      const shown = inFilter && filterBoardTasks([task], epicParam, query).length === 1;
      const note = advisorySpeech(advisories, "task");
      announce(`${task.display_id} created in the Created column: ${task.title}.${shown ? "" : " Hidden by the board's filters."}${note ? ` ${note}` : ""}`);
      // Focus moves once the dialog has unmounted (inside an open modal the page is inert):
      // to the new card when it is shown, else back to "New task".
      if (shown) setFocusCard(task.public_id);
      else setFocusNewTask(true);
    },
    [slug, clientParam, sprintParam, epicParam, query, announce],
  );
  const onNewTaskRecovery = useCallback(
    (recovery: TaskWriteRecovery) => {
      if (recovery === "read_only") setForcedReadOnly(true);
      if (recovery === "reload_epics") refresh();
      if (recovery === "reload_sprints") reloadSprints();
    },
    [refresh, reloadSprints],
  );
  // --- edit (BOARDUI-12) -----------------------------------------------------
  const components = useMemo(() => knownComponents(tasks), [tasks]);
  const owners = useMemo(() => knownOwners(tasks), [tasks]);
  const taskEdit = useMemo<TaskEdit | undefined>(
    () =>
      canWrite
        ? {
            save: async (task: Task, patch: TaskPatchBody) => {
              const updated = await patchTask(slug, task, patch);
              replaceTask(updated);
              // A new epic can move it out of the `?client=` filter; a new sprint out of `?sprint=`.
              if ((clientParam && patch.epic_key !== undefined) || (sprintParam && patch.sprint !== undefined)) refresh();
              return updated;
            },
            onRecovery: onNewTaskRecovery,
            billing: rateAccess === "billing" ? true : rateAccess === "denied" ? false : null,
            components,
            owners,
            takeOverHint: "To take it over, use Move to… on its card.",
            // A re-read or a recovered save: the card follows (and may have left the `?client=` filter).
            onFresh: (task: Task) => {
              replaceTask(task);
              if (clientParam || sprintParam) refresh();
            },
          }
        : undefined,
    [canWrite, slug, replaceTask, clientParam, sprintParam, refresh, onNewTaskRecovery, rateAccess, components, owners],
  );
  const boardEpicKey = epicParam !== null && epics.some((e) => e.key === epicParam) ? epicParam : "";
  // A new task on a sprint board starts in that sprint when it can still take work.
  const boardSprint = sprintParam !== null ? sprintList.sprints?.find((x) => x.key === sprintParam) : undefined;
  const boardSprintKey =
    sprintParam === "backlog" || (boardSprint && (boardSprint.state === "planned" || boardSprint.state === "active")) ? (sprintParam ?? "") : "";

  // --- sprint start (SPRINT-18) ---------------------------------------------
  const { replace: replaceSprint, reloadList: reloadSprintList } = sprintList;
  const onStartSprint = useCallback(
    async (sprint: Sprint): Promise<StartOutcome> => {
      const settle = (fresh: Sprint) => {
        replaceSprint(fresh);
        // The pickers' open list changes too (planned -> active).
        reloadSprints();
      };
      try {
        const started = await startSprint(slug, sprint);
        settle(started);
        return { kind: "started", message: `${started.key} started. It is the active sprint.`, reread: false };
      } catch (err) {
        const first = startFailure(err, sprint.key);
        if (first.kind === "read_only") setForcedReadOnly(true);
        // Gone, or another sprint is active (perhaps started after this page loaded): refresh the picker.
        if (first.kind === "gone" || first.activeSprint !== undefined) reloadSprintList();
        if (!first.reread) return first;
        try {
          const fresh = await getSprint(slug, sprint.key);
          settle(fresh);
          return startOutcomeAfterReread(fresh, first.kind === "unknown");
        } catch {
          reloadSprintList();
          return {
            kind: "unknown",
            message:
              first.kind === "unknown"
                ? `No response from the Spec Server, and ${sprint.key} couldn't be reloaded. Refresh before starting it again.`
                : `Not started, and ${sprint.key} couldn't be reloaded. Refresh and check it.`,
            reread: false,
          };
        }
      }
    },
    [slug, replaceSprint, reloadSprints, reloadSprintList],
  );

  // --- sprint close (SPRINT-9 server) -----------------------------------------
  const onCloseSprint = useCallback(
    async (sprint: Sprint, target: string | undefined, progress: (text: string) => void): Promise<CloseOutcome> => {
      let carried = 0;
      let transient = 0;
      // Each request sweeps for ~8 s; `complete: false` (202), a 5xx or a lost answer means re-send the SAME request.
      // The loop deliberately keeps going if the user picks another sprint meanwhile: finishing a close that has
      // started is what they asked for (the header just stops reporting it).
      for (let round = 0; round < CLOSE_MAX_ROUNDS; round++) {
        try {
          const confirm = target !== undefined && isCrossMilestone(sprint, target, sprintList.sprints ?? []);
          const r = await closeSprint(slug, sprint, target, confirm);
          transient = 0;
          carried += Number.isFinite(r.carried) ? r.carried : 0;
          replaceSprint(sprintOf(r));
          if (r.complete) {
            reloadSprints();
            refresh();
            // The server's recorded target only when it is a plain key; else the one we sent.
            const where = isSprintKey(r.carry_over_to) ? r.carry_over_to : target ?? null;
            return { kind: "closed", message: closedMessage(sprint.key, carried, r.stayed_done ?? 0, where), reread: false };
          }
          progress(`Moving unfinished tasks to ${target === undefined ? "the next sprint" : target === "backlog" ? "Backlog" : target}… ${taskCount(carried)} moved so far.`);
        } catch (err) {
          const f = closeFailure(err, sprint.key, target);
          if (f.kind === "unknown" && transient < CLOSE_MAX_TRANSIENT) {
            transient++;
            progress(`No response. Retrying… ${taskCount(carried)} moved so far.`);
            // A short pause before re-sending, longer each time.
            await new Promise((resolve) => setTimeout(resolve, CLOSE_RETRY_PAUSE_MS * transient));
            continue;
          }
          if (f.kind === "read_only") setForcedReadOnly(true);
          if (f.reloadList) reloadSprintList();
          // A lost answer may have moved tasks too.
          if (carried > 0 || f.kind === "unknown") refresh();
          if (!f.reread) return f;
          try {
            const fresh = await getSprint(slug, sprint.key);
            replaceSprint(fresh);
            reloadSprints();
            const after = closeOutcomeAfterReread(fresh, f.kind === "unknown");
            if (after.kind === "closed") refresh();
            return after;
          } catch {
            reloadSprintList();
            return { kind: "unknown", message: `${sprint.key} couldn't be reloaded. Refresh the board before closing again.`, reread: false };
          }
        }
      }
      refresh();
      return {
        kind: "refused",
        message: `${sprint.key} is still closing: ${taskCount(carried)} moved so far. Select Finish closing ${sprint.key} to continue.`,
        recordedTarget: target,
        reread: false,
      };
    },
    [slug, replaceSprint, reloadSprints, reloadSprintList, refresh, sprintList.sprints],
  );
  // --- sprint create / edit (SPRINT-22) ----------------------------------------
  const { add: addSprintToList } = sprintList;
  const onSprintSaved = useCallback(
    (saved: Sprint, created: boolean) => {
      setSprintForm(null);
      if (created) addSprintToList(saved, slug);
      else replaceSprint(saved);
      // The pickers' open list and the server's order.
      reloadSprints();
      reloadSprintList();
      if (created) {
        setJustCreatedSprint(saved.key);
        updateParams((p) => p.set(SPRINT_PARAM, saved.key));
      } else {
        announce(`Sprint ${saved.key} saved.`);
        setFocusSprintTrigger(saved.key);
      }
    },
    [slug, addSprintToList, replaceSprint, reloadSprints, reloadSprintList, updateParams, announce],
  );

  const unfinishedHere =
    state.status === "ready" && sprintParam !== null && state.sprint === sprintParam
      ? state.tasks.filter((t) => t.status !== "done" && t.status !== "cancelled" && t.status !== "superseded").length
      : null;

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
          {canWrite && state.status === "ready" && (
            <button ref={newTaskButtonRef} type="button" className="boards-page__button boards-page__button--primary" onClick={openNewTask}>
              New task
            </button>
          )}
          {canWrite && (
            <button ref={newSprintButtonRef} type="button" className="boards-page__button" onClick={() => setSprintForm({})}>
              New sprint
            </button>
          )}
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
      {createdNote && (
        <AdvisoryNotice advisories={createdNote.advisories} entity="task" subject={createdNote.subject} onDismiss={() => setCreatedNote(null)} />
      )}
      <p className="boards-page__refresh-error" role="status">
        {state.status === "ready" && state.refreshFailed ? "Couldn't refresh the board. Showing what was loaded last." : ""}
      </p>

      <SprintHeader
        sprints={sprintList.sprints}
        sprintsFailed={sprintList.failed}
        selected={sprintParam}
        onSelect={(key) => updateParams((p) => (key ? p.set(SPRINT_PARAM, key) : p.set(SPRINT_PARAM, ALL_SPRINTS)))}
        onStart={canWrite ? onStartSprint : undefined}
        onClose={canWrite ? onCloseSprint : undefined}
        onEdit={canWrite ? (sprint) => setSprintForm({ sprint }) : undefined}
        justCreated={justCreatedSprint}
        milestoneHref={(key) => `/projects/${encodeURIComponent(slug)}/milestones?milestone=${encodeURIComponent(key)}`}
        // Unknown (null: a target is then always required) when the board is capped at TASK_FETCH_LIMIT rows, or
        // filtered by `?client=` (it lists only that client's tasks, so "none unfinished here" proves nothing).
        unfinished={(state.status === "ready" && state.tasks.length >= TASK_FETCH_LIMIT) || clientParam !== null ? null : unfinishedHere}
      />

      {state.status === "loading" && <p className="boards-page__muted">Loading the board…</p>}
      {state.status === "error" && (
        <Card className="boards-page__error">
          <p>
            {state.sprintNotFound
              ? `This project has no sprint ${sprintParam}. Pick another sprint, or All tasks.`
              : state.notFound
                ? "This project doesn't exist or you can't see it."
                : "Couldn't load this board."}
          </p>
          {!state.notFound && !state.sprintNotFound && (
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
            clientNames={clientNames}
            clientParam={clientParam}
            onClientChange={(value) => updateParams((p) => (value ? p.set(CLIENT_PARAM, value) : p.delete(CLIENT_PARAM)))}
          />
          {clientParam && (
            <p className="boards-page__hint">
              {clientNames.status === "ready" && !clientNames.byId.has(clientParam)
                ? "Tasks for an unknown client (not attached to this project)."
                : `Tasks for ${clientName(clientParam, clientNames)}, including those inheriting it from their epic or the project.`}
            </p>
          )}
          {canEditClients && project && (
            <BoardClientSettings
              project={project}
              epics={epics}
              names={clientNames}
              onSaveProject={saveProjectClient}
              onSaveEpic={saveEpicClient}
              onRecovery={onClientRecovery}
              locked={clientsLocked}
            />
          )}
          {sprintParam && state.tasks.length === 0 && (
            <p className="boards-page__hint">
              {sprintParam === "backlog" ? "No tasks in the backlog." : `No tasks in ${sprintParam}.`}
              {canWrite && !(boardSprint && (boardSprint.state === "closed" || boardSprint.state === "cancelled"))
                ? " Set a task's sprint in its Edit form, or use New task."
                : ""}
            </p>
          )}
          <p className="boards-page__hint">
            {canWrite
              ? "Move to… on a card changes its column, its place in the column, or its epic. Or drag it: onto a column, or onto a card in its column to place it above."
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

      {newTask && state.status === "ready" && (
        <NewTaskDialog
          epics={epics}
          project={project}
          clientNames={clientNames}
          billing={rateAccess === "billing" ? true : rateAccess === "denied" ? false : null}
          components={components}
          initialEpicKey={boardEpicKey}
          initialSprint={boardSprintKey}
          sprints={sprints}
          create={createOnBoard}
          reconcile={reconcileOnBoard}
          onCreated={onTaskCreated}
          onCancel={() => {
            setNewTask(null);
            setFocusNewTask(true);
          }}
          onRecovery={onNewTaskRecovery}
        />
      )}

      {sprintForm && (
        <PlanFormDialog
          key={sprintForm.sprint?.key ?? "__new_sprint__"}
          spec={sprintSpec}
          item={sprintForm.sprint}
          existingKeys={(sprintList.sprints ?? []).map((x) => x.key)}
          create={(body) => createSprint(slug, body)}
          update={(seen, patch) => updateSprint(slug, seen, patch)}
          reload={(key) => getSprint(slug, key)}
          options={{
            milestone:
              milestoneOptions.options.status === "ready"
                ? {
                    ...milestoneOptions.options,
                    whenEmpty: (
                      <>
                        No open milestones. A sprint needs one:{" "}
                        <Link to={`/projects/${encodeURIComponent(slug)}/milestones`}>create a milestone first</Link>.
                      </>
                    ),
                  }
                : milestoneOptions.options,
          }}
          onReloadOptions={milestoneOptions.reload}
          createNote="New sprints start planned. Nothing happens on their dates: you start and close them."
          onDone={onSprintSaved}
          onCancel={() => {
            const key = sprintForm.sprint?.key ?? "";
            setSprintForm(null);
            setFocusSprintTrigger(key);
          }}
          onReadOnly={() => setForcedReadOnly(true)}
        />
      )}

      {moveEpic && state.status === "ready" && (
        <MoveToEpicDialog
          key={moveEpic.public_id}
          task={moveEpic}
          epics={epics}
          project={project}
          clientNames={clientNames}
          billing={rateAccess === "billing" ? true : rateAccess === "denied" ? false : null}
          move={(task, epicKey) => patchTask(slug, task, { epic_key: epicKey })}
          reload={(task) => getTask(slug, task.public_id)}
          onDone={(task) => {
            setMoveEpic(null);
            replaceTask(task);
            // Its effective client may have left the `?client=` filter.
            if (clientParam) refresh();
            const hidden = filterBoardTasks([task], epicParam, query).length === 0;
            announce(`${task.epic_key ? `${task.display_id} moved to epic ${task.epic_key}.` : `${task.display_id} now has no epic.`}${hidden ? " The current filters hide it." : ""}`);
            if (hidden) setFocusNewTask(true);
            else setFocusCard(task.public_id);
          }}
          onCancel={() => {
            const id = moveEpic.public_id;
            setMoveEpic(null);
            setFocusToggle(id);
          }}
          onRecovery={onNewTaskRecovery}
          takeOverHint="To take it over, first move its card to another column."
        />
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
          clientEdit={taskClientEdit}
          clientEditLocked={clientsLocked}
          edit={taskEdit}
          sprints={sprints}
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
  /** BOARDUI-9: the project's attached clients, for the Client filter. */
  clientNames?: ClientNames;
  /** The validated `?client=`, or null. */
  clientParam?: string | null;
  onClientChange?: (value: string) => void;
}

/**
 * The Client filter's options: the attached clients by name (archived ones
 * marked, since tasks may still name them), plus the current `?client=` when
 * the list does not have it. Empty when there is nothing to offer.
 */
export function clientFilterOptions(names: ClientNames | undefined, clientParam: string | null): Array<{ id: string; label: string }> {
  const options: Array<{ id: string; label: string }> = [];
  if (names?.status === "ready") {
    for (const id of names.byId.keys()) options.push({ id, label: clientName(id, names) });
    options.sort((a, b) => a.label.localeCompare(b.label));
  }
  if (clientParam && !options.some((o) => o.id === clientParam)) {
    options.unshift({ id: clientParam, label: names?.status === "ready" ? "Unknown client" : clientName(clientParam, names) });
  }
  return options;
}

/** Epic picker, client picker (when the project has clients) and search box; all live in the URL. Exported for render tests. */
export function BoardFilters({
  epics,
  epicParam,
  query,
  onEpicChange,
  onQueryChange,
  clientNames,
  clientParam = null,
  onClientChange,
}: BoardFiltersProps) {
  const epicId = useId();
  const queryId = useId();
  const clientId = useId();
  const known = epicParam === null || epicParam === NO_EPIC_PARAM || epics.some((e) => e.key === epicParam);
  const clientOptions = clientFilterOptions(clientNames, clientParam);
  return (
    <div className="boards-page__filters">
      {onClientChange && clientOptions.length > 0 && (
        <div className="boards-page__field">
          <label htmlFor={clientId}>Client</label>
          <select id={clientId} value={clientParam ?? ""} onChange={(event) => onClientChange(event.currentTarget.value)}>
            <option value="">All clients</option>
            {clientOptions.map((option) => (
              <option key={option.id} value={option.id}>
                {option.label}
              </option>
            ))}
          </select>
        </div>
      )}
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

interface BoardClientSettingsProps {
  project: Project;
  epics: ReadonlyArray<Epic>;
  names: ClientNames;
  onSaveProject: (expected: string | null, next: string | null) => Promise<void>;
  onSaveEpic: (key: string, expected: string | null, next: string | null) => Promise<void>;
  onRecovery: (recovery: OverrideRecovery) => void;
  /** A client write was refused for lack of billing: offer no further changes. */
  locked?: boolean;
}

function overrideOf(row: { client_id?: string | null }): string | null {
  return typeof row.client_id === "string" && row.client_id !== "" ? row.client_id : null;
}

/**
 * BOARDUI-9: the project's and each epic's client override, for a billing
 * holder only (the page decides; the server enforces). Collapsed by default so
 * the board stays first. Exported for render tests.
 */
export function BoardClientSettings({
  project,
  epics,
  names,
  onSaveProject,
  onSaveEpic,
  onRecovery,
  locked = false,
}: BoardClientSettingsProps) {
  const projectCurrent = overrideOf(project);
  const ownClient = projectClient(project);
  return (
    <details className="boards-page__clients">
      <summary className="boards-page__clients-summary">
        Client settings · Project: {ownClient.id === null ? "No client" : clientName(ownClient.id, names)}
      </summary>
      <p className="boards-page__muted">
        The client each epic&apos;s and task&apos;s time is billed to. A task without its own client inherits its
        epic&apos;s; an epic without one inherits the project&apos;s.
      </p>
      {locked && (
        <p className="boards-page__clients-locked">
          You need billing access on this project (manager or billing member) to change clients.
        </p>
      )}
      <ul className="boards-page__clients-list">
        <li className="boards-page__clients-row">
          <p className="boards-page__clients-name">
            <span className="boards-page__clients-level">Project</span>{" "}
            {ownClient.id === null ? "No client" : clientName(ownClient.id, names)}
          </p>
          <ClientOverrideEditor
            subject={{ level: "project", name: project.slug }}
            current={projectCurrent}
            inheritedId={null}
            names={names}
            save={(next) => onSaveProject(projectCurrent, next)}
            onRecovery={onRecovery}
            locked={locked}
          />
        </li>
        {epics.map((epic) => {
          const current = overrideOf(epic);
          const effective = epicClient(epic, project);
          return (
            <li className="boards-page__clients-row" key={epic.key}>
              <p className="boards-page__clients-name">
                <span className="boards-page__clients-level">
                  {epic.key} – {epic.title}
                </span>{" "}
                {effective.id === null || effective.source === null ? (
                  "No client"
                ) : (
                  <>
                    {clientName(effective.id, names)}
                    <span className="sr-only">, </span>
                    <span className="boards-page__clients-source">{describeClientSource(effective.source, "epic")}</span>
                  </>
                )}
              </p>
              <ClientOverrideEditor
                subject={{ level: "epic", name: epic.key }}
                current={current}
                inheritedId={ownClient.id}
                names={names}
                save={(next) => onSaveEpic(epic.key, current, next)}
                onRecovery={onRecovery}
                locked={locked}
              />
            </li>
          );
        })}
      </ul>
    </details>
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
  /** BOARDUI-14: order within the column ("Up"/"Down" offered when there is a card that way). */
  reorder?: { up: boolean; down: boolean; onMove: (direction: "up" | "down") => void };
  /** BOARDUI-14: "Another epic…" opens the Move to epic dialog. */
  onMoveEpic?: () => void;
  /** The task's public id, on the toggle (`data-move-toggle`), so focus can return to it. */
  taskId?: string;
}

/**
 * The card's actions row: a drag grip and the "Move to…" disclosure. The
 * disclosure is the keyboard and touch path for every move a drag can make.
 * Exported for render tests.
 */
export function CardActions({ labelId, targets, busy, open, onToggle, onPick, timer, reorder, onMoveEpic, taskId }: CardActionsProps) {
  const buttonId = useId();
  const listId = useId();
  const toggleRef = useRef<HTMLButtonElement>(null);
  const extra = (reorder !== undefined && (reorder.up || reorder.down)) || onMoveEpic !== undefined;
  if (targets.length === 0 && !extra && !timer) return null;
  const menu = targets.length > 0 || extra;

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
      {menu && (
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
            data-move-toggle={taskId}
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
              {targets.length > 0 && (reorder?.up || reorder?.down) && (
                <li className="board-card__targets-rule" aria-hidden="true" />
              )}
              {reorder?.up && (
                <li>
                  <button type="button" className="board-card__target" onClick={() => reorder.onMove("up")}>
                    Up in this column
                  </button>
                </li>
              )}
              {reorder?.down && (
                <li>
                  <button type="button" className="board-card__target" onClick={() => reorder.onMove("down")}>
                    Down in this column
                  </button>
                </li>
              )}
              {onMoveEpic && (targets.length > 0 || reorder?.up || reorder?.down) && (
                <li className="board-card__targets-rule" aria-hidden="true" />
              )}
              {onMoveEpic && (
                <li>
                  <button type="button" className="board-card__target" onClick={onMoveEpic}>
                    Another epic…
                  </button>
                </li>
              )}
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
