import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { ApiError, getEpic, getProject, getTask, listEpics, listTasks } from "../api/client";
import type { Epic, Project, Task } from "../api/types";
import { Badge } from "../components/Badge";
import { Card } from "../components/Card";
import { StatusBoard, describeLease, type StatusCardExtras } from "../components/StatusBoard";
import { TaskDetailModal, type TaskEdit } from "../components/TaskDetailModal";
import { NewTaskDialog } from "../components/NewTaskDialog";
import { EpicFormDialog } from "../components/EpicFormDialog";
import { AdvisoryNotice, advisorySpeech } from "../components/AdvisoryNotice";
import { addEpicSprint, removeEpicSprint } from "../api/sprints";
import { useSprints } from "../hooks/useSprints";
import { advisoriesOf, type Advisory } from "../lib/advisories";
import { BACKLOG_LABEL, sprintLabel } from "../lib/sprintChoice";
import { BACKLOG_SPRINT } from "../api/sprints";
import { MoveToEpicDialog } from "../components/MoveToEpicDialog";
import { createEpic, updateEpic } from "../api/epicsWrite";
import { createTask, patchTask, type TaskCreateBody, type TaskPatchBody } from "../api/tasksWrite";
import { isWriterUser } from "../auth/session";
import { knownOwners } from "../lib/taskEdit";
import { RECONCILE_SKEW_MS, findCreatedTask, knownComponents, reconcileQuery, type TaskWriteRecovery } from "../lib/taskForm";
import { formatRelativeTime, useLiveRefresh } from "../hooks/useLiveRefresh";
import { useRateAccess } from "../hooks/useRateAccess";
import { useClientNames } from "../hooks/useClientNames";
import {
  anyClient,
  clientName,
  describeClientSource,
  epicClient,
  projectClient,
  type ClientNames,
} from "../lib/clientCascade";
import { useAuth } from "../auth/AuthContext";
import {
  NO_EPIC_PARAM,
  finishedEpicKeys,
  describeFinishedMatches,
  describeEpicSearchResult,
  extractTldr,
  filterTasksForEpic,
  normalizeEpicQuery,
  selectVisibleEpics,
  type BoardColumnId,
} from "../lib/epicBoard";
import { TASK_PARAM, parseTaskParam } from "../lib/taskDetail";
import "./ProjectDetailPage.css";

type DetailState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | {
      status: "ready";
      project: Project;
      epics: Epic[];
      tasks: Task[];
      /** Set when a BACKGROUND refresh failed; the last good data stays on screen. */
      refreshError?: string;
    };

/** BOARDUI-14: the drag payload type for a task card dragged onto an epic card (the task's public_id). */
export const TASK_DRAG_TYPE = "application/x-spec-task";

/** Same fetch cap ProjectsPage uses for its rollups - the API paginates by default. */
const TASK_FETCH_LIMIT = 1000;

/** Same background-refresh cadence as ProjectsPage. */
const AUTO_REFRESH_MS = 30_000;

/** Quiet period after the last keystroke before the epic-search result count is announced. */
const SEARCH_ANNOUNCE_DELAY_MS = 750;

/** Longest epic search we keep; also caps a `?q=` prefilled from a crafted link. */
const EPIC_QUERY_MAX = 200;

/** `?q=` as the search box's initial text, capped (`maxLength` only limits typing). */
function readEpicQuery(params: URLSearchParams): string {
  return (params.get("q") ?? "").slice(0, EPIC_QUERY_MAX);
}

/** Four sections: `.epic-board__columns`' min-width in ProjectDetailPage.css assumes this count. */
const EPIC_SECTIONS: ReadonlyArray<{ key: Epic["section"]; label: string }> = [
  { key: "backlog", label: "Backlog" },
  { key: "to_do", label: "To do" },
  { key: "in_progress", label: "In progress" },
  { key: "completed", label: "Completed" },
];

export function ProjectDetailPage() {
  const { slug = "" } = useParams<{ slug: string }>();
  const [state, setState] = useState<DetailState>({ status: "loading" });
  const { reload, refresh, lastUpdated, markUpdated, now } = useLiveRefresh(AUTO_REFRESH_MS);
  // BILLING-7: the Rates link only for a caller who holds billing here.
  const rateAccess = useRateAccess(slug);
  // BILLING-6: Reports for every signed-in person (never with sign-in off: there is no person to report on).
  const { status: authStatus, user } = useAuth();
  // BOARDUI-11: a writer may create tasks here. Cosmetic: the server enforces write on every call.
  // A permission 403 makes the page read-only until you open another project.
  const [forcedReadOnly, setForcedReadOnly] = useState(false);
  useEffect(() => setForcedReadOnly(false), [slug]);
  const canWrite = !forcedReadOnly && (authStatus === "disabled" || isWriterUser(user));
  const [newTask, setNewTask] = useState<{ before: ReadonlySet<string>; since: number } | null>(null);
  const newTaskButtonRef = useRef<HTMLButtonElement>(null);
  const [focusNewTask, setFocusNewTask] = useState(false);
  useEffect(() => {
    if (!focusNewTask) return;
    // After a 403 the button is gone (read-only): fall back to the heading, never <body>.
    (newTaskButtonRef.current ?? document.querySelector<HTMLElement>(".project-detail-page__name"))?.focus();
    setFocusNewTask(false);
  }, [focusNewTask]);
  // Another project: the open form does not carry over.
  useEffect(() => setNewTask(null), [slug]);
  // SPRINT-17: the joinable sprints (pickers and labels), and a create's advisories shown on the page.
  const { choices: sprints, reloadSprints } = useSprints(slug, reload);
  const [writeNote, setWriteNote] = useState<{ subject: string; entity: "task" | "epic"; advisories: ReadonlyArray<Advisory> } | null>(null);
  useEffect(() => setWriteNote(null), [slug]);
  // BOARDUI-13: the open epic form ({} = New epic), and where focus goes once it has unmounted.
  const [epicForm, setEpicForm] = useState<{ epic?: Epic } | null>(null);
  useEffect(() => setEpicForm(null), [slug]);
  const [focusEpic, setFocusEpic] = useState<{ key: string | null } | null>(null);
  // BOARDUI-14: a task being dragged toward an epic card, the card under it, and the Move to epic dialog.
  const [dragTask, setDragTask] = useState<string | null>(null);
  const [dropOverEpic, setDropOverEpic] = useState<string | null | undefined>(undefined);
  const [moveEpic, setMoveEpic] = useState<{ task: Task; target?: string | null } | null>(null);
  useEffect(() => setMoveEpic(null), [slug]);
  useEffect(() => {
    if (!focusEpic) return;
    // The card's Edit button for that epic, else "New epic", else the heading: never <body>.
    const target =
      (focusEpic.key !== null
        ? document.querySelector<HTMLElement>(`[data-epic-edit="${CSS.escape(focusEpic.key)}"]`)
        : document.querySelector<HTMLElement>(".epic-board__no-epic")) ??
      document.querySelector<HTMLElement>(".epic-board__new-epic") ??
      document.querySelector<HTMLElement>(".project-detail-page__name");
    target?.focus();
    setFocusEpic(null);
  }, [focusEpic, state]);
  // CLIENT-8: the attached clients' names, asked for only when something here names a client.
  const clientsInUse =
    state.status === "ready" && state.project.slug === slug && anyClient(state.project, state.epics, state.tasks);
  const clientNames = useClientNames(slug, clientsInUse, reload);
  // Selection + closed toggle live in the URL (`?epic=LOCK&closed=1`) so they
  // survive the background refresh (which remounts the board) and can be linked.
  const [searchParams, setSearchParams] = useSearchParams();
  const selectedEpic = searchParams.get("epic") || null;
  const showClosed = searchParams.get("closed") === "1";
  // "Finished" epics (every task done / superseded / cancelled) are hidden
  // unless `?finishedEpics=1`. Deliberately not "closed" (the status board's
  // `closed=1` column toggle) nor "completed" (the epic's stored section).
  const showFinishedEpics = searchParams.get("finishedEpics") === "1";
  // Which epic cards have their details disclosure open. Held here, above the
  // loading/ready switch, so a 30s refresh does not snap them shut.
  const [expandedEpics, setExpandedEpics] = useState<ReadonlySet<string>>(() => new Set());
  // Epic keys are per-project: forget open disclosures when the project changes.
  useEffect(() => setExpandedEpics(new Set()), [slug]);
  // Epic search text. The INPUT is driven by local state (so typing never
  // waits on a router navigation and the caret never jumps); every change is
  // mirrored to `?q=` with replace, so it survives reload and can be linked.
  // Held above the loading/ready switch, so a 30s refresh never resets it.
  const [epicQuery, setEpicQuery] = useState(() => readEpicQuery(searchParams));
  const searchAnnounceTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  // A different project arrives with its own URL: re-read `?q=` from it, and
  // drop any count still pending for the previous project.
  useEffect(() => {
    clearTimeout(searchAnnounceTimer.current);
    setEpicQuery(readEpicQuery(searchParams));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug]);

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
  // One terse screen-reader announcement per USER selection change — never on
  // the background poll (the board itself is deliberately not a live region).
  const [announcement, setAnnouncement] = useState("");
  const tasks = state.status === "ready" ? state.tasks : null;
  // The search announcement reads the epics (and the finished-epics toggle)
  // at FIRE time, not at keystroke time, so the debounced count is never stale
  // against a refresh or a toggle in between.
  const visibilityRef = useRef<{ epics: Epic[]; tasks: Task[]; showFinished: boolean }>({
    epics: [],
    tasks: [],
    showFinished: false,
  });
  visibilityRef.current = {
    epics: state.status === "ready" ? state.epics : [],
    tasks: state.status === "ready" ? state.tasks : [],
    showFinished: showFinishedEpics,
  };
  const describeSearch = useCallback((value: string) => {
    const { epics, tasks: allTasks, showFinished } = visibilityRef.current;
    const v = selectVisibleEpics(epics, finishedEpicKeys(epics, allTasks), showFinished, value);
    return describeEpicSearchResult(v.visible.length, v.shownCount, value, showFinished ? undefined : v.hiddenMatchCount);
  }, []);
  useEffect(() => () => clearTimeout(searchAnnounceTimer.current), []);
  const changeEpicQuery = useCallback(
    (raw: string, immediate = false) => {
      const value = raw.slice(0, EPIC_QUERY_MAX);
      setEpicQuery(value);
      updateParams((params) => {
        if (value) params.set("q", value);
        else params.delete("q");
      });
      // USER-driven only, never on the background poll: typing gets one polite
      // count once it pauses; a deliberate Clear / Escape is announced at once.
      clearTimeout(searchAnnounceTimer.current);
      const announce = () => setAnnouncement(describeSearch(value));
      if (immediate) announce();
      else searchAnnounceTimer.current = setTimeout(announce, SEARCH_ANNOUNCE_DELAY_MS);
    },
    [updateParams, describeSearch],
  );
  const announceSelection = useCallback(
    (epicParam: string | null) => {
      // A selection supersedes a search count still waiting to be announced.
      clearTimeout(searchAnnounceTimer.current);
      if (epicParam === null) {
        setAnnouncement("Showing all tasks");
        return;
      }
      const count = tasks ? filterTasksForEpic(tasks, epicParam).length : 0;
      const label = epicParam === NO_EPIC_PARAM ? "No epic" : epicParam;
      setAnnouncement(`${label}: ${count} ${count === 1 ? "task" : "tasks"} by status`);
    },
    [tasks],
  );
  const toggleEpic = useCallback(
    (epicParam: string) => {
      const deselect = selectedEpic === epicParam;
      updateParams((params) => {
        if (deselect) params.delete("epic");
        else params.set("epic", epicParam);
      });
      announceSelection(deselect ? null : epicParam);
    },
    [updateParams, selectedEpic, announceSelection],
  );
  const clearEpic = useCallback(() => {
    updateParams((params) => params.delete("epic"));
    announceSelection(null);
  }, [updateParams, announceSelection]);
  const setShowClosed = useCallback(
    (on: boolean) =>
      updateParams((params) => {
        if (on) params.set("closed", "1");
        else params.delete("closed");
      }),
    [updateParams],
  );
  const setShowFinishedEpics = useCallback(
    (on: boolean) => {
      updateParams((params) => {
        if (on) params.set("finishedEpics", "1");
        else params.delete("finishedEpics");
      });
      // USER-driven: one polite count of what just appeared / disappeared,
      // scoped to the current search, never echoing the query.
      clearTimeout(searchAnnounceTimer.current);
      const { epics, tasks: allTasks } = visibilityRef.current;
      const hidden = selectVisibleEpics(epics, finishedEpicKeys(epics, allTasks), false, epicQuery);
      const n = hidden.hiddenMatchCount;
      const scope = normalizeEpicQuery(epicQuery) ? "matching " : "";
      setAnnouncement(`${on ? "Showing" : "Hiding"} ${n} ${scope}finished ${n === 1 ? "epic" : "epics"}`);
    },
    [updateParams, epicQuery],
  );
  // The open task-detail modal lives in `?task=<public_id>` so it survives a
  // refresh and can be linked. A malformed value is dropped, never echoed.
  const rawTaskParam = searchParams.get(TASK_PARAM);
  const openTaskId = parseTaskParam(rawTaskParam);
  useEffect(() => {
    if (rawTaskParam !== null && openTaskId === null) updateParams((params) => params.delete(TASK_PARAM));
  }, [rawTaskParam, openTaskId, updateParams]);
  const openTask = useCallback(
    (publicId: string) => updateParams((params) => params.set(TASK_PARAM, publicId)),
    [updateParams],
  );
  const closeTask = useCallback(() => {
    updateParams((params) => params.delete(TASK_PARAM));
    // Return focus to the card that opened it. On a deep link (or when the card
    // is not on the board: no epic selected, another epic, Closed hidden) fall
    // back to the page heading rather than dropping focus to <body>.
    if (openTaskId) {
      const opener = document.querySelector<HTMLElement>(`[data-task-open="${openTaskId}"]`);
      (opener ?? document.querySelector<HTMLElement>(".project-detail-page__name"))?.focus();
    }
  }, [updateParams, openTaskId]);
  const toggleExpanded = useCallback((epicKey: string, open: boolean) => {
    setExpandedEpics((prev) => {
      if (prev.has(epicKey) === open) return prev;
      const next = new Set(prev);
      if (open) next.add(epicKey);
      else next.delete(epicKey);
      return next;
    });
  }, []);

  useEffect(() => {
    let cancelled = false;
    // Stale-while-revalidate: the skeleton shows only on first load / project
    // change. A background refresh keeps the current board mounted, so keyboard
    // focus, scroll position and open disclosures survive the 30s poll.
    setState((prev) => (prev.status === "ready" && prev.project.slug === slug ? prev : { status: "loading" }));
    Promise.all([getProject(slug), listEpics(slug), listTasks(slug, { limit: TASK_FETCH_LIMIT })])
      .then(([project, epics, tasks]) => {
        if (cancelled) return;
        setState({ status: "ready", project, epics, tasks });
        markUpdated();
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        const err = error instanceof Error ? error : new Error(String(error));
        setState((prev) =>
          prev.status === "ready" && prev.project.slug === slug
            ? { ...prev, refreshError: err.message }
            : { status: "error", error: err },
        );
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, reload]);

  // --- new task (BOARDUI-11) -------------------------------------------------
  const readyTasks = state.status === "ready" ? state.tasks : null;
  const openNewTask = () =>
    setNewTask({ before: new Set((readyTasks ?? []).map((t) => t.public_id)), since: Date.now() - RECONCILE_SKEW_MS });
  const createHere = useCallback((body: TaskCreateBody) => createTask(slug, body), [slug]);
  const reconcileHere = useCallback(
    async (body: TaskCreateBody) => {
      if (!newTask) return undefined;
      const rows = await listTasks(slug, reconcileQuery(body, TASK_FETCH_LIMIT));
      return findCreatedTask(newTask.before, rows, body, newTask.since, rows.length >= TASK_FETCH_LIMIT);
    },
    [slug, newTask],
  );
  const onTaskCreated = useCallback(
    (task: Task) => {
      setNewTask(null);
      const advisories = advisoriesOf(task);
      setWriteNote(advisories.length > 0 ? { subject: task.display_id, entity: "task", advisories } : null);
      // The page holds every task (no filter), so the new one always joins the list.
      setState((prev) =>
        prev.status === "ready" && prev.project.slug === slug && !prev.tasks.some((t) => t.public_id === task.public_id)
          ? { ...prev, tasks: [...prev.tasks, task] }
          : prev,
      );
      const note = advisorySpeech(advisories, "task");
      setAnnouncement(`${task.display_id} created${task.epic_key ? ` in epic ${task.epic_key}` : ", no epic"}: ${task.title}.${note ? ` ${note}` : ""}`);
      // Once the dialog has unmounted (inside an open modal the page is inert).
      setFocusNewTask(true);
    },
    [slug],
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
  const replaceHere = useCallback(
    (task: Task) =>
      setState((prev) =>
        prev.status === "ready" && prev.project.slug === slug
          ? { ...prev, tasks: prev.tasks.map((t) => (t.public_id === task.public_id ? task : t)) }
          : prev,
      ),
    [slug],
  );
  const components = useMemo(() => knownComponents(readyTasks ?? []), [readyTasks]);
  const owners = useMemo(() => knownOwners(readyTasks ?? []), [readyTasks]);
  const taskEdit = useMemo<TaskEdit | undefined>(
    () =>
      canWrite
        ? {
            save: async (task: Task, patch: TaskPatchBody) => {
              const updated = await patchTask(slug, task, patch);
              replaceHere(updated);
              return updated;
            },
            onRecovery: onNewTaskRecovery,
            billing: rateAccess === "billing" ? true : rateAccess === "denied" ? false : null,
            components,
            owners,
            // This page has no Move to…: taking over is a move on the Boards view.
            takeOverHint: "To take it over, move it on the Boards view.",
            onFresh: (task: Task) => replaceHere(task),
          }
        : undefined,
    [canWrite, slug, onNewTaskRecovery, rateAccess, components, owners, replaceHere],
  );
  // --- epics (BOARDUI-13) ----------------------------------------------------
  const onEpicDone = useCallback(
    (epic: Epic, created: boolean) => {
      setEpicForm(null);
      const advisories = advisoriesOf(epic);
      setWriteNote(advisories.length > 0 ? { subject: epic.key, entity: "epic", advisories } : null);
      setState((prev) =>
        prev.status === "ready" && prev.project.slug === slug
          ? {
              ...prev,
              epics: prev.epics.some((e) => e.key === epic.key)
                ? prev.epics.map((e) => (e.key === epic.key ? { ...e, ...epic } : e))
                : [...prev.epics, epic],
            }
          : prev,
      );
      const note = advisorySpeech(advisories, "epic");
      setAnnouncement(`${created ? `Epic ${epic.key} created in Backlog: ${epic.title}.` : `Epic ${epic.key} saved.`}${note ? ` ${note}` : ""}`);
      setFocusEpic({ key: epic.key });
    },
    [slug],
  );
  const onEpicRecovery = useCallback(
    (recovery: TaskWriteRecovery | "reload_epic") => {
      if (recovery === "read_only") setForcedReadOnly(true);
      if (recovery === "reload_epics") refresh();
      if (recovery === "reload_sprints") reloadSprints();
    },
    [refresh, reloadSprints],
  );
  // SPRINT-17: an epic's sprint chips write at once; the page's copy follows each answer.
  const onEpicSprintsChanged = useCallback(
    (epic: Epic) =>
      setState((prev) =>
        prev.status === "ready" && prev.project.slug === slug
          ? { ...prev, epics: prev.epics.map((e) => (e.key === epic.key ? { ...e, ...epic } : e)) }
          : prev,
      ),
    [slug],
  );
  // --- move to epic (BOARDUI-14) --------------------------------------------
  const epicDrop = useMemo<EpicDrop | undefined>(
    () =>
      dragTask !== null
        ? {
            from: readyTasks?.find((t) => t.public_id === dragTask)?.epic_key ?? null,
            over: dropOverEpic,
            onOver: (key) => setDropOverEpic(key),
            onLeave: (key) => setDropOverEpic((cur) => (cur === key ? undefined : cur)),
            onDrop: (key) => {
              const task = readyTasks?.find((t) => t.public_id === dragTask);
              setDragTask(null);
              setDropOverEpic(undefined);
              if (!task) return;
              if ((task.epic_key ?? null) === key) {
                setAnnouncement(key === null ? `${task.display_id} already has no epic.` : `${task.display_id} is already in epic ${key}.`);
                return;
              }
              // A drop never writes on its own: it opens the confirmation with the epic chosen.
              setMoveEpic({ task, target: key });
            },
          }
        : undefined,
    [dragTask, dropOverEpic, readyTasks],
  );
  const statusCardExtras = useCallback(
    (task: Task): StatusCardExtras | undefined =>
      canWrite
        ? {
            draggable: true,
            className: dragTask === task.public_id ? "epic-status-card epic-status-card--dragging" : "epic-status-card",
            onDragStart: (event) => {
              event.dataTransfer.setData(TASK_DRAG_TYPE, task.public_id);
              event.dataTransfer.effectAllowed = "move";
              setDragTask(task.public_id);
            },
            onDragEnd: () => {
              setDragTask(null);
              setDropOverEpic(undefined);
            },
            actions: (labelId: string) => (
              <button
                type="button"
                className="epic-status-card__move"
                id={`move-epic-${task.public_id}`}
                aria-labelledby={`move-epic-${task.public_id} ${labelId}`}
                onClick={() => setMoveEpic({ task })}
              >
                Move to epic…
              </button>
            ),
          }
        : undefined,
    [canWrite, dragTask],
  );
  const pageEpicKey =
    state.status === "ready" && selectedEpic !== null && state.epics.some((e) => e.key === selectedEpic) ? selectedEpic : "";

  return (
    <section className="project-detail-page">
      <p className="project-detail-page__back">
        <Link to="/">&larr; All projects</Link>
      </p>

      <header className="project-detail-page__header">
        <div className="project-detail-page__heading">
          {state.status === "ready" ? (
            <>
              <h1 className="project-detail-page__name" tabIndex={-1}>
                {state.project.name}
              </h1>
              <p className="project-detail-page__slug">{state.project.slug}</p>
              <ProjectClientLine project={state.project} names={clientNames} />
              {state.project.description && (
                <p className="project-detail-page__description">{state.project.description}</p>
              )}
            </>
          ) : (
            <h1 className="project-detail-page__name project-detail-page__name--fallback" tabIndex={-1}>
              {slug}
            </h1>
          )}
        </div>
        <div className="project-detail-page__header-controls">
          {lastUpdated !== null && (
            <span className="project-detail-page__updated">
              Updated {formatRelativeTime(now - lastUpdated)}
            </span>
          )}
          {/* Always mounted so screen readers announce the text when it appears. */}
          <span className="project-detail-page__refresh-error" role="status">
            {state.status === "ready" && state.refreshError
              ? `Refresh failed: ${state.refreshError.replace(/\.+$/, "")}. Showing last loaded data.`
              : ""}
          </span>
          <Link
            to={`/projects/${encodeURIComponent(slug)}/progress`}
            className="project-detail-page__activity-link"
          >
            Progress
          </Link>
          <Link
            to={`/projects/${encodeURIComponent(slug)}/milestones`}
            className="project-detail-page__activity-link"
          >
            Milestones
          </Link>
          <Link
            to={`/projects/${encodeURIComponent(slug)}/activity`}
            className="project-detail-page__activity-link"
          >
            Activity
          </Link>
          {/* BILLING-6: every signed-in member (own time without billing, money with it). */}
          {authStatus === "signed-in" && (
            <Link
              to={`/projects/${encodeURIComponent(slug)}/reports`}
              className="project-detail-page__activity-link"
            >
              Reports
            </Link>
          )}
          {/* Agent-run telemetry: any human member reads it; the page explains a 403 to anyone else. */}
          <Link
            to={`/projects/${encodeURIComponent(slug)}/agent-runs`}
            className="project-detail-page__activity-link"
          >
            Agent runs
          </Link>
          {rateAccess === "billing" && (
            <Link
              to={`/projects/${encodeURIComponent(slug)}/rates`}
              className="project-detail-page__activity-link"
            >
              Rates
            </Link>
          )}
          {canWrite && state.status === "ready" && (
            <button ref={newTaskButtonRef} type="button" className="project-detail-page__new-task-button" onClick={openNewTask}>
              New task
            </button>
          )}
          <button type="button" className="project-detail-page__refresh-button" onClick={refresh}>
            Refresh
          </button>
        </div>
      </header>

      {writeNote && (
        <AdvisoryNotice advisories={writeNote.advisories} entity={writeNote.entity} subject={writeNote.subject} onDismiss={() => setWriteNote(null)} />
      )}

      {state.status === "loading" && <DetailSkeleton />}

      {state.status === "error" && (
        <Card className="project-detail-page__error">
          <p>Could not load this project from the Spec Server API.</p>
          <p className="project-detail-page__error-detail">{state.error.message}</p>
          <button type="button" className="project-detail-page__retry-button" onClick={refresh}>
            Retry
          </button>
        </Card>
      )}

      <p className="sr-only" role="status">
        {announcement}
      </p>

      {state.status === "ready" && (
        <div>
          <EpicBoard
            epics={state.epics}
            tasks={state.tasks}
            selectedEpic={selectedEpic}
            onToggleEpic={toggleEpic}
            expandedEpics={expandedEpics}
            onToggleExpanded={toggleExpanded}
            query={epicQuery}
            onQueryChange={changeEpicQuery}
            showFinished={showFinishedEpics}
            onShowFinishedChange={setShowFinishedEpics}
            project={state.project}
            clientNames={clientNames}
            onNewEpic={canWrite ? () => setEpicForm({}) : undefined}
            onEditEpic={canWrite ? (epic) => setEpicForm({ epic }) : undefined}
            drop={epicDrop}
          />
          {selectedEpic === null ? (
            <TaskList epics={state.epics} tasks={state.tasks} now={now} />
          ) : (
            <EpicStatusBoard
              epicParam={selectedEpic}
              epics={state.epics}
              tasks={state.tasks}
              now={now}
              showClosed={showClosed}
              onShowClosedChange={setShowClosed}
              onClear={clearEpic}
              onOpenTask={openTask}
              cardExtras={canWrite ? statusCardExtras : undefined}
            />
          )}
        </div>
      )}

      {newTask && state.status === "ready" && (
        <NewTaskDialog
          epics={state.epics}
          project={state.project}
          clientNames={clientNames}
          billing={rateAccess === "billing" ? true : rateAccess === "denied" ? false : null}
          components={components}
          initialEpicKey={pageEpicKey}
          sprints={sprints}
          create={createHere}
          reconcile={reconcileHere}
          onCreated={onTaskCreated}
          onCancel={() => {
            setNewTask(null);
            setFocusNewTask(true);
          }}
          onRecovery={onNewTaskRecovery}
        />
      )}

      {epicForm && state.status === "ready" && (
        <EpicFormDialog
          key={epicForm.epic?.key ?? "__new__"}
          epic={epicForm.epic}
          existingKeys={state.epics.map((e) => e.key)}
          create={(body) => createEpic(slug, body)}
          update={(seen, patch) => updateEpic(slug, seen, patch)}
          reload={(key) => getEpic(slug, key)}
          projectHasClient={typeof state.project.client_id === "string" && state.project.client_id !== ""}
          sprints={sprints}
          sprintWrites={
            epicForm.epic
              ? {
                  add: (sprint) => addEpicSprint(slug, epicForm.epic!.key, sprint),
                  remove: (sprint) => removeEpicSprint(slug, epicForm.epic!.key, sprint),
                  reload: () => getEpic(slug, epicForm.epic!.key),
                  onChanged: onEpicSprintsChanged,
                  onRecovery: onEpicRecovery,
                }
              : undefined
          }
          onDone={(epic) => onEpicDone(epic, epicForm.epic === undefined)}
          onCancel={() => {
            const key = epicForm.epic?.key ?? null;
            setEpicForm(null);
            setFocusEpic({ key });
          }}
          onRecovery={onEpicRecovery}
        />
      )}

      {moveEpic && state.status === "ready" && (
        <MoveToEpicDialog
          key={moveEpic.task.public_id}
          task={moveEpic.task}
          initialTarget={moveEpic.target}
          epics={state.epics}
          project={state.project}
          clientNames={clientNames}
          billing={rateAccess === "billing" ? true : rateAccess === "denied" ? false : null}
          move={(task, epicKey) => patchTask(slug, task, { epic_key: epicKey })}
          reload={(task) => getTask(slug, task.public_id)}
          onDone={(task) => {
            setMoveEpic(null);
            replaceHere(task);
            setAnnouncement(task.epic_key ? `${task.display_id} moved to epic ${task.epic_key}.` : `${task.display_id} now has no epic.`);
            // Its card has left this epic's board: focus the destination epic's Edit (else New epic / the heading).
            setFocusEpic({ key: task.epic_key ?? null });
          }}
          onCancel={() => {
            const id = moveEpic.task.public_id;
            setMoveEpic(null);
            // Back to the card's Move to epic… button when it is still on screen, else the card.
            (document.getElementById(`move-epic-${id}`) ?? document.querySelector<HTMLElement>(`[data-task-open="${CSS.escape(id)}"]`))?.focus();
          }}
          onRecovery={onNewTaskRecovery}
          takeOverHint="To take it over, first move its card to another column on the Boards view."
        />
      )}

      {openTaskId && (
        <TaskDetailModal
          key={openTaskId}
          slug={slug}
          publicId={openTaskId}
          summary={state.status === "ready" ? state.tasks.find((task) => task.public_id === openTaskId) : undefined}
          epics={state.status === "ready" ? state.epics : []}
          project={state.status === "ready" ? state.project : null}
          clientNames={clientNames}
          edit={taskEdit}
          sprints={sprints}
          onClose={closeTask}
        />
      )}
    </section>
  );
}

interface EpicBoardProps {
  epics: Epic[];
  tasks: Task[];
  /** The `?epic=` value: an epic key, `NO_EPIC_PARAM`, or null for "all". */
  selectedEpic: string | null;
  onToggleEpic: (epicParam: string) => void;
  expandedEpics: ReadonlySet<string>;
  onToggleExpanded: (epicKey: string, open: boolean) => void;
  /** The epic search text (`?q=`), raw as typed. */
  query: string;
  /** `immediate` announces the result now (Clear / Escape) instead of after the typing debounce. */
  onQueryChange: (query: string, immediate?: boolean) => void;
  /** `?finishedEpics=1`: also show epics whose tasks are all done / superseded / cancelled. */
  showFinished: boolean;
  onShowFinishedChange: (on: boolean) => void;
  /** CLIENT-8: for each epic's effective client. */
  project?: Pick<Project, "client_id"> | null;
  clientNames?: ClientNames;
  /** BOARDUI-13: a writer's "New epic" (header) and "Edit epic" (each card). Absent for a reader. */
  onNewEpic?: () => void;
  onEditEpic?: (epic: Epic) => void;
  /** BOARDUI-14: set while a task card is dragged; epic cards and "No epic" become drop targets. */
  drop?: EpicDrop;
}

/** CLIENT-8: the project's client under its slug; nothing when it has none. */
export function ProjectClientLine({ project, names }: { project: Project; names: ClientNames }) {
  const client = projectClient(project);
  if (client.id === null) return null;
  return <p className="project-detail-page__client">Client: {clientName(client.id, names)}</p>;
}

/**
 * The epics as section columns inside one bordered panel: a fixed search
 * toolbar on top, then ONE bounded scroll area on both axes (never a scroller
 * nested in a scroller, so trackpads and touch never have to pick an axis).
 * The toolbar is outside the scroll area, so it never eats the cards' room on
 * a short viewport and never covers a focused card. Filtering is client-side
 * and never clears the selected epic.
 */
export function EpicBoard({
  epics,
  tasks,
  selectedEpic,
  onToggleEpic,
  expandedEpics,
  onToggleExpanded,
  query,
  onQueryChange,
  showFinished,
  onShowFinishedChange,
  project,
  clientNames,
  onNewEpic,
  onEditEpic,
  drop,
}: EpicBoardProps) {
  const noEpicCount = useMemo(() => tasks.filter((task) => task.epic_key === null).length, [tasks]);
  const finishedKeys = useMemo(() => finishedEpicKeys(epics, tasks), [epics, tasks]);
  const visibility = useMemo(
    () => selectVisibleEpics(epics, finishedKeys, showFinished, query),
    [epics, finishedKeys, showFinished, query],
  );
  const visibleEpics = visibility.visible;
  const searching = normalizeEpicQuery(query) !== "";
  const inputRef = useRef<HTMLInputElement>(null);
  const toggleRef = useRef<HTMLInputElement>(null);
  // The selected epic's status board stays below even when the search or the
  // finished-epics toggle hides its card; say so, using the epic's own key
  // (never the typed text). The selection is never cleared.
  const hiddenSelected =
    selectedEpic !== null && selectedEpic !== NO_EPIC_PARAM
      ? epics.find((epic) => epic.key === selectedEpic && !visibleEpics.includes(epic)) ?? null
      : null;
  const hiddenSelectedIsFinished =
    hiddenSelected !== null && !showFinished && finishedKeys.has(hiddenSelected.key);
  // The empty state's "show them" control turns itself into the toggle being
  // on and unmounts, which would drop focus: move it to the toggle.
  const showFinishedFromEmptyState = () => {
    onShowFinishedChange(true);
    toggleRef.current?.focus();
  };

  const clearQuery = () => {
    onQueryChange("", true);
    // Clear turns visibility:hidden / unfocusable once the query is empty, which
    // would drop focus: move it to the box.
    inputRef.current?.focus();
  };
  const onSearchKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Escape" && query !== "") {
      event.preventDefault();
      event.stopPropagation();
      onQueryChange("", true);
    }
  };

  return (
    <div className="epic-board">
      <div className="epic-board__header">
        <h2 className="project-detail-page__section-title" id="epic-board-heading">
          Epics
        </h2>
        {onNewEpic && (
          <button type="button" className="epic-board__new-epic" onClick={onNewEpic}>
            New epic
          </button>
        )}
        {/* Rendered for a writer even at 0, so starting a drag never shifts the epic cards under the pointer. */}
        {(noEpicCount > 0 || drop || onNewEpic) && (
          <button
            type="button"
            className={[
              "epic-board__no-epic",
              drop && drop.from !== null ? "epic-card--drop-target" : "",
              drop && drop.from !== null && drop.over === null ? "epic-card--drop-over" : "",
            ]
              .filter(Boolean)
              .join(" ")}
            aria-pressed={selectedEpic === NO_EPIC_PARAM}
            onClick={() => onToggleEpic(NO_EPIC_PARAM)}
            onDragOver={
              drop && drop.from !== null
                ? (event) => {
                    if (!event.dataTransfer.types.includes(TASK_DRAG_TYPE)) return;
                    event.preventDefault();
                    event.dataTransfer.dropEffect = "move";
                    if (drop.over !== null) drop.onOver(null);
                  }
                : undefined
            }
            onDragLeave={
              drop && drop.from !== null
                ? (event) => {
                    const related = event.relatedTarget;
                    if (related instanceof Node && event.currentTarget.contains(related)) return;
                    drop.onLeave(null);
                  }
                : undefined
            }
            onDrop={
              drop && drop.from !== null
                ? (event) => {
                    if (!event.dataTransfer.types.includes(TASK_DRAG_TYPE)) return;
                    event.preventDefault();
                    drop.onDrop(null);
                  }
                : undefined
            }
          >
            No epic <span className="epic-board__column-count">{noEpicCount}</span>
          </button>
        )}
      </div>
      {epics.length === 0 ? (
        <Card>
          <p>No epics.</p>
        </Card>
      ) : (
        // No tabIndex: whenever the scroll area overflows it holds card buttons,
        // and arrow keys on a focused card scroll it (axe scrollable-region-focusable).
        <div className="epic-board__panel" role="region" aria-labelledby="epic-board-heading">
          <div className="epic-board__search">
            <label className="epic-board__search-label" htmlFor="epic-board-search">
              Search epics
            </label>
            <div className="epic-board__toolbar">
              <div className="epic-board__search-row">
                <input
                  ref={inputRef}
                  id="epic-board-search"
                  className="epic-board__search-input"
                  type="search"
                  value={query}
                  onChange={(event) => onQueryChange(event.currentTarget.value)}
                  onKeyDown={onSearchKeyDown}
                  placeholder="Key, title or description"
                  maxLength={EPIC_QUERY_MAX}
                  autoComplete="off"
                  spellCheck={false}
                />
                {/* Always laid out (hidden while empty) so the input never narrows mid-typing. */}
                <button
                  type="button"
                  className={
                    query === "" ? "epic-board__search-clear epic-board__search-clear--hidden" : "epic-board__search-clear"
                  }
                  onClick={clearQuery}
                  aria-hidden={query === "" ? true : undefined}
                  tabIndex={query === "" ? -1 : undefined}
                >
                  Clear<span className="sr-only"> search</span>
                </button>
              </div>
              <label className="epic-board__finished-toggle">
                <input
                  ref={toggleRef}
                  type="checkbox"
                  checked={showFinished}
                  onChange={(event) => onShowFinishedChange(event.currentTarget.checked)}
                />
                Show finished epics ({visibility.finishedCount})
              </label>
            </div>
            {hiddenSelected && (
              <p className="epic-board__search-note">
                {hiddenSelectedIsFinished
                  ? `Selected epic ${hiddenSelected.key} is finished (hidden).`
                  : `Selected epic ${hiddenSelected.key} is filtered out.`}
              </p>
            )}
          </div>
          <div className="epic-board__scroll">
            {visibleEpics.length === 0 ? (
              <EpicEmptyState
                searching={searching}
                hiddenMatchCount={visibility.hiddenMatchCount}
                onShowFinished={showFinishedFromEmptyState}
              />
            ) : (
              <div className="epic-board__columns">
                {EPIC_SECTIONS.map((section) => (
                  <EpicColumn
                    key={section.key}
                    label={section.label}
                    epics={visibleEpics
                      .filter((epic) => epic.section === section.key)
                      .sort((a, b) => a.position - b.position)}
                    emptyLabel={columnEmptyLabel(searching, visibility.hiddenMatchesBySection.get(section.key) ?? 0)}
                    tasks={tasks}
                    selectedEpic={selectedEpic}
                    onToggleEpic={onToggleEpic}
                    expandedEpics={expandedEpics}
                    onToggleExpanded={onToggleExpanded}
                    project={project}
                    clientNames={clientNames}
                    onEditEpic={onEditEpic}
                    drop={drop}
                  />
                ))}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

/** An empty epic column: says when it is empty only because finished epics are hidden. */
function columnEmptyLabel(searching: boolean, hiddenHere: number): string {
  if (hiddenHere === 0) return searching ? "No matches" : "Empty";
  return searching ? `No matches · ${hiddenHere} finished hidden` : `${hiddenHere} finished hidden`;
}

/**
 * Why the epic panel has no cards. Only reached with at least one epic in the
 * project. Counts only, never the query text.
 */
function EpicEmptyState({
  searching,
  hiddenMatchCount,
  onShowFinished,
}: {
  searching: boolean;
  hiddenMatchCount: number;
  onShowFinished: () => void;
}) {
  if (hiddenMatchCount === 0) return <p className="epic-board__no-match">No epics match.</p>;
  // Not searching and nothing shown means every epic is finished (an empty
  // project never reaches here).
  const lead = searching ? "No open epics match." : "All epics finished.";
  const detail = searching ? `${describeFinishedMatches(hiddenMatchCount)}.` : `${hiddenMatchCount} hidden.`;
  return (
    <p className="epic-board__no-match">
      {lead} {detail}{" "}
      <button type="button" className="epic-board__show-finished" onClick={onShowFinished}>
        {`Show ${hiddenMatchCount} finished`}
      </button>
    </p>
  );
}

interface EpicColumnProps
  extends Omit<EpicBoardProps, "epics" | "query" | "onQueryChange" | "showFinished" | "onShowFinishedChange" | "onNewEpic"> {
  label: string;
  epics: Epic[];
  emptyLabel: string;
}

function EpicColumn({
  label,
  epics,
  emptyLabel,
  tasks,
  selectedEpic,
  onToggleEpic,
  expandedEpics,
  onToggleExpanded,
  project,
  clientNames,
  onEditEpic,
  drop,
}: EpicColumnProps) {
  return (
    <div className="epic-board__column">
      <h3 className="epic-board__column-title">
        {label} <span className="epic-board__column-count">{epics.length}</span>
      </h3>
      <div className="epic-board__column-body">
        {epics.length === 0 ? (
          <p className="epic-board__column-empty">{emptyLabel}</p>
        ) : (
          epics.map((epic) => (
            <EpicCard
              key={epic.public_id}
              epic={epic}
              tasks={tasks}
              selected={selectedEpic === epic.key}
              onToggle={onToggleEpic}
              expanded={expandedEpics.has(epic.key)}
              onToggleExpanded={onToggleExpanded}
              project={project}
              clientNames={clientNames}
              onEdit={onEditEpic}
              drop={drop}
            />
          ))
        )}
      </div>
    </div>
  );
}

export interface EpicCardProps {
  epic: Epic;
  tasks: Task[];
  selected: boolean;
  onToggle: (epicKey: string) => void;
  expanded: boolean;
  onToggleExpanded: (epicKey: string, open: boolean) => void;
  /** CLIENT-8: the project, for whether the epic's client is its own or inherited. */
  project?: Pick<Project, "client_id"> | null;
  clientNames?: ClientNames;
  /** BOARDUI-13: a writer's "Edit epic"; absent for a reader. */
  onEdit?: (epic: Epic) => void;
  /** BOARDUI-14: while a task is dragged, this card is a drop target (a drop opens the Move to epic confirmation). */
  drop?: EpicDrop;
}

/** A drag in progress over the epic panel (BOARDUI-14). */
export interface EpicDrop {
  /** The dragged task's own epic (null: none): not a target, so the browser shows "no drop" there. */
  from: string | null;
  /** The epic key (or null for "No epic") under the pointer. */
  over: string | null | undefined;
  onOver: (key: string | null) => void;
  onLeave: (key: string | null) => void;
  onDrop: (key: string | null) => void;
}

/**
 * One epic on the board. The select toggle (a real `<button aria-pressed>`)
 * and the details disclosure (`<details>`) are SIBLINGS, never nested, so
 * opening the details never also selects the epic and each control has its
 * own accessible name and focus stop.
 */
export function EpicCard({
  epic,
  tasks,
  selected,
  onToggle,
  expanded,
  onToggleExpanded,
  project,
  clientNames,
  onEdit,
  drop,
}: EpicCardProps) {
  const client = epicClient(epic, project);
  // BOARDUI-14: a drop target only for a task from another epic.
  const target = drop !== undefined && drop.from !== epic.key ? drop : undefined;
  const epicTasks = useMemo(() => tasks.filter((task) => task.epic_key === epic.key), [tasks, epic.key]);
  const done = epicTasks.filter((task) => task.status === "done").length;
  const description = epic.description?.trim() ?? "";
  const tldr = useMemo(() => extractTldr(description), [description]);
  // Only offer "Details" when there is more to read than the TL;DR already shows.
  const hasMore = useMemo(
    () => description.length > 0 && description.replace(/\s+/g, " ") !== tldr,
    [description, tldr],
  );

  return (
    <Card
      className={[
        "epic-card",
        selected ? "epic-card--selected" : "",
        target ? "epic-card--drop-target" : "",
        target && drop?.over === epic.key ? "epic-card--drop-over" : "",
      ]
        .filter(Boolean)
        .join(" ")}
      onDragOver={
        target
          ? (event) => {
              if (!event.dataTransfer.types.includes(TASK_DRAG_TYPE)) return;
              event.preventDefault();
              event.dataTransfer.dropEffect = "move";
              if (target.over !== epic.key) target.onOver(epic.key);
            }
          : undefined
      }
      onDragLeave={
        target
          ? (event) => {
              const related = event.relatedTarget;
              if (related instanceof Node && event.currentTarget.contains(related)) return;
              target.onLeave(epic.key);
            }
          : undefined
      }
      onDrop={
        target
          ? (event) => {
              if (!event.dataTransfer.types.includes(TASK_DRAG_TYPE)) return;
              event.preventDefault();
              target.onDrop(epic.key);
            }
          : undefined
      }
    >
      <button
        type="button"
        className="epic-card__select"
        aria-pressed={selected}
        onClick={() => onToggle(epic.key)}
      >
        <span className="epic-card__key">{epic.key}</span>
        <span className="epic-card__title">{epic.title}</span>
        <span className="epic-card__rollup">
          {epicTasks.length === 0 ? "No tasks" : `${done}/${epicTasks.length} done`}
          {selected && (
            <span className="epic-card__selected-marker" aria-hidden="true">
              {" "}
              · Selected
            </span>
          )}
        </span>
      </button>
      {client.id !== null && client.source !== null && (
        <p className="epic-card__client">
          Client: {clientName(client.id, clientNames)}
          <span className="sr-only">, </span>
          <span className="epic-card__client-source">{describeClientSource(client.source, "epic")}</span>
        </p>
      )}
      {/* SPRINT-17: the sprints the epic is in now (absent from servers before SPRINT-6). */}
      {epic.sprints && epic.sprints.length > 0 && (
        <p className="epic-card__sprints">
          {epic.sprints.length === 1 ? "Sprint" : "Sprints"}: {epic.sprints.map((k) => (k === BACKLOG_SPRINT ? BACKLOG_LABEL : sprintLabel(k))).join(", ")}
        </p>
      )}
      {tldr && <p className="epic-card__tldr">{tldr}</p>}
      {hasMore && (
        <details
          className="epic-card__details"
          open={expanded}
          onToggle={(event) => onToggleExpanded(epic.key, event.currentTarget.open)}
        >
          <summary className="epic-card__details-summary">
            Details<span className="sr-only"> for {epic.key}</span>
          </summary>
          <p className="epic-card__description">{description}</p>
        </details>
      )}
      {onEdit && (
        <button type="button" className="epic-card__edit" data-epic-edit={epic.key} onClick={() => onEdit(epic)}>
          Edit<span className="sr-only"> epic {epic.key}</span>
        </button>
      )}
    </Card>
  );
}

interface EpicStatusBoardProps {
  epicParam: string;
  epics: Epic[];
  tasks: Task[];
  now: number;
  showClosed: boolean;
  onShowClosedChange: (on: boolean) => void;
  onClear: () => void;
  onOpenTask: (publicId: string) => void;
  /** BOARDUI-14: a writer's "Move to epic…" and drag handle on each card. */
  cardExtras?: (task: Task, column: BoardColumnId) => StatusCardExtras | undefined;
}

/** The selected epic's tasks as a kanban board, Created → Done (+ Closed when toggled on). */
function EpicStatusBoard({
  epicParam,
  epics,
  tasks,
  now,
  showClosed,
  onShowClosedChange,
  onClear,
  onOpenTask,
  cardExtras,
}: EpicStatusBoardProps) {
  const epicTasks = useMemo(() => filterTasksForEpic(tasks, epicParam), [tasks, epicParam]);
  const epic = epics.find((e) => e.key === epicParam);
  // A stale or hand-edited `?epic=` that matches no epic is labelled as such
  // rather than echoed back as if it were a real epic title.
  const heading =
    epicParam === NO_EPIC_PARAM ? "No epic" : epic ? `${epic.key} – ${epic.title}` : "Unknown epic";

  return (
    <StatusBoard
      heading={heading}
      tasks={epicTasks}
      now={now}
      showClosed={showClosed}
      onShowClosedChange={onShowClosedChange}
      onOpenTask={onOpenTask}
      cardExtras={cardExtras}
      controls={
        <button type="button" className="project-detail-page__refresh-button" onClick={onClear}>
          Show all tasks
        </button>
      }
    />
  );
}

interface TaskListProps {
  epics: Epic[];
  tasks: Task[];
  now: number;
}

// Memoised: its props (epics, tasks, now) are unchanged by a keystroke in the
// epic search, so typing does not re-render up to 1000 task rows.
const TaskList = memo(function TaskList({ epics, tasks, now }: TaskListProps) {
  const epicTitleByKey = useMemo(() => {
    const map = new Map<string, string>();
    for (const epic of epics) map.set(epic.key, epic.title);
    return map;
  }, [epics]);

  const groups = useMemo(() => groupTasksByEpic(tasks, epics), [tasks, epics]);

  return (
    <div className="task-list" aria-label="Tasks">
      <h2 className="project-detail-page__section-title">Tasks</h2>
      {tasks.length === 0 ? (
        <Card>
          <p>No tasks.</p>
        </Card>
      ) : (
        groups.map(([epicKey, groupTasks]) => (
          <div className="task-list__group" key={epicKey ?? "__none__"}>
            <h3 className="task-list__group-title">
              {epicKey ? `${epicKey} – ${epicTitleByKey.get(epicKey) ?? epicKey}` : "No epic"}
              <span className="task-list__group-count">{groupTasks.length}</span>
            </h3>
            <div className="task-list__scroll">
              <table className="task-list__table">
                <thead>
                  <tr>
                    <th scope="col">Key</th>
                    <th scope="col">Title</th>
                    <th scope="col">Status</th>
                    <th scope="col">Priority</th>
                    <th scope="col">Component</th>
                    <th scope="col">Owner</th>
                    <th scope="col">Lease</th>
                  </tr>
                </thead>
                <tbody>
                  {groupTasks.map((task) => (
                    <TaskRow key={task.public_id} task={task} now={now} />
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ))
      )}
    </div>
  );
});

interface TaskRowProps {
  task: Task;
  now: number;
}

function TaskRow({ task, now }: TaskRowProps) {
  const lease =
    task.status === "in_progress" && task.lease_expires_at ? describeLease(task.lease_expires_at, now) : null;

  return (
    <tr>
      <td className="task-list__cell-key">{task.key ?? task.display_id}</td>
      <td className="task-list__cell-title">{task.title}</td>
      <td>
        <Badge label={task.status} status={task.status} />
      </td>
      <td>{task.priority ?? "—"}</td>
      <td>{task.component ?? "—"}</td>
      <td>{task.owner ?? "—"}</td>
      <td>
        {lease && (
          <Badge label={lease.label} status={lease.expired ? "blocked" : "in_progress"} />
        )}
        {!lease && "—"}
      </td>
    </tr>
  );
}

/** Groups tasks by `epic_key`, ordered to match the project's epic order, with an "unassigned" bucket last. */
function groupTasksByEpic(tasks: Task[], epics: Epic[]): Array<[string | null, Task[]]> {
  const byKey = new Map<string | null, Task[]>();
  for (const task of tasks) {
    const key = task.epic_key;
    const bucket = byKey.get(key);
    if (bucket) {
      bucket.push(task);
    } else {
      byKey.set(key, [task]);
    }
  }
  for (const bucket of byKey.values()) {
    bucket.sort((a, b) => a.position - b.position);
  }

  const ordered: Array<[string | null, Task[]]> = [];
  for (const epic of epics) {
    const bucket = byKey.get(epic.key);
    if (bucket) {
      ordered.push([epic.key, bucket]);
      byKey.delete(epic.key);
    }
  }
  const noEpic = byKey.get(null);
  byKey.delete(null);
  // Any remaining keys reference an epic not present in `epics` (shouldn't
  // normally happen, but keep them visible rather than silently dropping).
  for (const [key, bucket] of byKey) {
    ordered.push([key, bucket]);
  }
  if (noEpic) {
    ordered.push([null, noEpic]);
  }
  return ordered;
}

function DetailSkeleton() {
  return (
    <div aria-busy="true" aria-label="Loading project">
      <Card className="project-detail-page__skeleton">
        <div className="skeleton-line skeleton-line--title" />
        <div className="skeleton-line skeleton-line--body" />
      </Card>
    </div>
  );
}
