import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { ApiError, getProject, listEpics, listTasks } from "../api/client";
import type { Epic, Project, Task } from "../api/types";
import { Badge } from "../components/Badge";
import { Card } from "../components/Card";
import { formatRelativeTime, useLiveRefresh } from "../hooks/useLiveRefresh";
import { NO_EPIC_PARAM, bucketTasksByStatus, extractTldr, filterTasksForEpic } from "../lib/epicBoard";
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

/** Same fetch cap ProjectsPage uses for its rollups - the API paginates by default. */
const TASK_FETCH_LIMIT = 1000;

/** Same background-refresh cadence as ProjectsPage. */
const AUTO_REFRESH_MS = 30_000;

const EPIC_SECTIONS: ReadonlyArray<{ key: Epic["section"]; label: string }> = [
  { key: "backlog", label: "Backlog" },
  { key: "to_do", label: "To do" },
  { key: "in_progress", label: "In progress" },
  { key: "completed", label: "Completed" },
];

/** How many minutes remain before a lease expires, or "expired" if past due. */
function describeLease(leaseExpiresAt: string, now: number): { label: string; expired: boolean } {
  const remainingMs = new Date(leaseExpiresAt).getTime() - now;
  if (remainingMs <= 0) {
    return { label: "lease expired", expired: true };
  }
  const minutes = Math.max(1, Math.round(remainingMs / 60_000));
  return { label: `expires in ${minutes}m`, expired: false };
}

export function ProjectDetailPage() {
  const { slug = "" } = useParams<{ slug: string }>();
  const [state, setState] = useState<DetailState>({ status: "loading" });
  const { reload, refresh, lastUpdated, markUpdated, now } = useLiveRefresh(AUTO_REFRESH_MS);
  // Selection + closed toggle live in the URL (`?epic=LOCK&closed=1`) so they
  // survive the background refresh (which remounts the board) and can be linked.
  const [searchParams, setSearchParams] = useSearchParams();
  const selectedEpic = searchParams.get("epic") || null;
  const showClosed = searchParams.get("closed") === "1";
  // Which epic cards have their details disclosure open. Held here, above the
  // loading/ready switch, so a 30s refresh does not snap them shut.
  const [expandedEpics, setExpandedEpics] = useState<ReadonlySet<string>>(() => new Set());
  // Epic keys are per-project: forget open disclosures when the project changes.
  useEffect(() => setExpandedEpics(new Set()), [slug]);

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
  const announceSelection = useCallback(
    (epicParam: string | null) => {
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

  return (
    <section className="project-detail-page">
      <p className="project-detail-page__back">
        <Link to="/">&larr; All projects</Link>
      </p>

      <header className="project-detail-page__header">
        <div className="project-detail-page__heading">
          {state.status === "ready" ? (
            <>
              <h1 className="project-detail-page__name">{state.project.name}</h1>
              <p className="project-detail-page__slug">{state.project.slug}</p>
              {state.project.description && (
                <p className="project-detail-page__description">{state.project.description}</p>
              )}
            </>
          ) : (
            <h1 className="project-detail-page__name project-detail-page__name--fallback">{slug}</h1>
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
            to={`/projects/${encodeURIComponent(slug)}/activity`}
            className="project-detail-page__activity-link"
          >
            Activity
          </Link>
          <button type="button" className="project-detail-page__refresh-button" onClick={refresh}>
            Refresh
          </button>
        </div>
      </header>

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
            />
          )}
        </div>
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
}

function EpicBoard({ epics, tasks, selectedEpic, onToggleEpic, expandedEpics, onToggleExpanded }: EpicBoardProps) {
  const noEpicCount = useMemo(() => tasks.filter((task) => task.epic_key === null).length, [tasks]);

  return (
    <div className="epic-board" aria-label="Epic board">
      <div className="epic-board__header">
        <h2 className="project-detail-page__section-title">Epics</h2>
        {noEpicCount > 0 && (
          <button
            type="button"
            className="epic-board__no-epic"
            aria-pressed={selectedEpic === NO_EPIC_PARAM}
            onClick={() => onToggleEpic(NO_EPIC_PARAM)}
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
        <div className="epic-board__scroll">
          <div className="epic-board__columns">
            {EPIC_SECTIONS.map((section) => (
              <EpicColumn
                key={section.key}
                label={section.label}
                epics={epics
                  .filter((epic) => epic.section === section.key)
                  .sort((a, b) => a.position - b.position)}
                tasks={tasks}
                selectedEpic={selectedEpic}
                onToggleEpic={onToggleEpic}
                expandedEpics={expandedEpics}
                onToggleExpanded={onToggleExpanded}
              />
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

interface EpicColumnProps extends Omit<EpicBoardProps, "epics"> {
  label: string;
  epics: Epic[];
}

function EpicColumn({ label, epics, tasks, selectedEpic, onToggleEpic, expandedEpics, onToggleExpanded }: EpicColumnProps) {
  return (
    <div className="epic-board__column">
      <h3 className="epic-board__column-title">
        {label} <span className="epic-board__column-count">{epics.length}</span>
      </h3>
      <div className="epic-board__column-body">
        {epics.length === 0 ? (
          <p className="epic-board__column-empty">Empty</p>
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
}

/**
 * One epic on the board. The select toggle (a real `<button aria-pressed>`)
 * and the details disclosure (`<details>`) are SIBLINGS, never nested, so
 * opening the details never also selects the epic and each control has its
 * own accessible name and focus stop.
 */
export function EpicCard({ epic, tasks, selected, onToggle, expanded, onToggleExpanded }: EpicCardProps) {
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
    <Card className={selected ? "epic-card epic-card--selected" : "epic-card"}>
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
}

/** The selected epic's tasks as a kanban board, Created → Done (+ Closed when toggled on). */
function EpicStatusBoard({ epicParam, epics, tasks, now, showClosed, onShowClosedChange, onClear }: EpicStatusBoardProps) {
  const epicTasks = useMemo(() => filterTasksForEpic(tasks, epicParam), [tasks, epicParam]);
  const board = useMemo(() => bucketTasksByStatus(epicTasks, showClosed), [epicTasks, showClosed]);
  const epic = epics.find((e) => e.key === epicParam);
  // A stale or hand-edited `?epic=` that matches no epic is labelled as such
  // rather than echoed back as if it were a real epic title.
  const heading =
    epicParam === NO_EPIC_PARAM ? "No epic" : epic ? `${epic.key} – ${epic.title}` : "Unknown epic";

  return (
    <section className="status-board" aria-labelledby="status-board-heading">
      <div className="status-board__header">
        <h2 className="project-detail-page__section-title" id="status-board-heading">
          {heading} <span className="task-list__group-count">{epicTasks.length}</span>
        </h2>
        <div className="status-board__controls">
          <label className="status-board__closed-toggle">
            <input
              type="checkbox"
              checked={showClosed}
              onChange={(event) => onShowClosedChange(event.currentTarget.checked)}
            />
            Show closed ({board.closedCount})
          </label>
          <button type="button" className="project-detail-page__refresh-button" onClick={onClear}>
            Show all tasks
          </button>
        </div>
      </div>
      {/* Focusable so keyboard users can scroll off-screen columns at narrow widths. */}
      <div className="status-board__scroll" tabIndex={0} role="region" aria-label="Status columns">
        <div className="status-board__columns">
          {board.columns.map((column) => (
            <section className="status-board__column" key={column.id} aria-labelledby={`status-col-${column.id}`}>
              <h3 className="epic-board__column-title" id={`status-col-${column.id}`}>
                {column.label} <span className="epic-board__column-count">{column.tasks.length}</span>
              </h3>
              {column.tasks.length === 0 ? (
                <p className="epic-board__column-empty">Empty</p>
              ) : (
                <ul className="status-board__list">
                  {column.tasks.map((task) => (
                    <li key={task.public_id}>
                      <StatusTaskCard task={task} now={now} showStatus={column.id === "closed"} />
                    </li>
                  ))}
                </ul>
              )}
            </section>
          ))}
        </div>
      </div>
    </section>
  );
}

function StatusTaskCard({ task, now, showStatus }: { task: Task; now: number; showStatus: boolean }) {
  const lease =
    task.status === "in_progress" && task.lease_expires_at ? describeLease(task.lease_expires_at, now) : null;
  return (
    <Card className="status-card">
      <p className="status-card__key">{task.key ?? task.display_id}</p>
      <p className="status-card__title">{task.title}</p>
      <div className="status-card__meta">
        {showStatus && <Badge label={task.status} status={task.status} />}
        {task.priority && <Badge label={task.priority} />}
        {task.owner && <span className="status-card__owner">{task.owner}</span>}
        {lease && <Badge label={lease.label} status={lease.expired ? "blocked" : "in_progress"} />}
      </div>
    </Card>
  );
}

interface TaskListProps {
  epics: Epic[];
  tasks: Task[];
  now: number;
}

function TaskList({ epics, tasks, now }: TaskListProps) {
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
}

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
