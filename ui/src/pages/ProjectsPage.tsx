import { useCallback, useEffect, useId, useRef, useState, type DragEvent, type FormEvent, type KeyboardEvent, type ReactNode } from "react";
import { Link } from "react-router-dom";
import {
  ApiError,
  getProjectFolders,
  getProjectsHeads,
  listEpics,
  listProjects,
  listTasks,
  putProjectFolders,
} from "../api/client";
import type { ChangesHead, Project, Task, TaskStatus } from "../api/types";
import { Badge } from "../components/Badge";
import { Card } from "../components/Card";
import { StatChip } from "../components/StatChip";
import { resolveAutoRefreshMs, useAutoRefreshPreference } from "../hooks/autoRefresh";
import { formatRelativeTime } from "../hooks/useLiveRefresh";
import { syncMultiHead } from "../lib/multiHeadSync";
import { getState as getAuthState } from "../auth/session";
import {
  FolderSync,
  folderOf,
  isTempId,
  newTempId,
  reconcile,
  validateFolderName,
  MAX_FOLDER_NAME,
  type Folder,
  type FolderOp,
  type FolderState,
  type Target,
} from "../lib/projectFolders";
import "./ProjectsPage.css";

type LoadState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ready"; projects: Project[] };

/** Per-project epic/task rollup, fetched after the project list resolves. */
type RollupState =
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ready"; epicCount: number; counts: StatusCounts; stalledCount: number };

interface StatusCounts {
  todo: number;
  in_progress: number;
  done: number;
  other: number;
  total: number;
}

const TASK_FETCH_LIMIT = 1000;

function emptyCounts(): StatusCounts {
  return { todo: 0, in_progress: 0, done: 0, other: 0, total: 0 };
}

const PRIMARY_STATUSES: ReadonlySet<TaskStatus> = new Set(["todo", "in_progress", "done"]);

function countByStatus(tasks: Task[]): StatusCounts {
  const counts = emptyCounts();
  for (const task of tasks) {
    counts.total += 1;
    if (PRIMARY_STATUSES.has(task.status)) {
      counts[task.status as "todo" | "in_progress" | "done"] += 1;
    } else {
      counts.other += 1;
    }
  }
  return counts;
}

/**
 * Health heuristic: among tasks currently `in_progress`, how many have a
 * lease that has already expired? A task can be "in progress" without ever
 * having been claimed (no `lease_expires_at`), so only an *expired* lease on
 * an in-progress task is treated as a signal that an agent grabbed it and
 * went silent - it is the one honest, directly observable "stalled" signal
 * the API exposes today (no polling/heartbeat data exists to say more).
 */
function countStalled(tasks: Task[]): number {
  const now = Date.now();
  return tasks.filter(
    (task) =>
      task.status === "in_progress" &&
      task.lease_expires_at !== null &&
      new Date(task.lease_expires_at).getTime() < now
  ).length;
}

/** Fetch one project's epic/task rollup, folding any failure into an error state
 *  so a single bad project never blanks the rest of the grid. */
async function fetchRollup(slug: string): Promise<RollupState> {
  try {
    const [epics, tasks] = await Promise.all([
      listEpics(slug),
      listTasks(slug, { limit: TASK_FETCH_LIMIT }),
    ]);
    return {
      status: "ready",
      epicCount: epics.length,
      counts: countByStatus(tasks),
      stalledCount: countStalled(tasks),
    };
  } catch (error) {
    return {
      status: "error",
      error: error instanceof Error ? error : new Error(String(error)),
    };
  }
}

/** How often the project list auto-refreshes in the background (page default). */
const AUTO_REFRESH_MS = 30_000;

/** How often the "Updated Ns ago" indicator re-renders to stay current. */
const RELATIVE_TIME_TICK_MS = 1000;

export function ProjectsPage() {
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [rollups, setRollups] = useState<Record<string, RollupState>>({});
  const [lastUpdated, setLastUpdated] = useState<number | null>(null);
  const [now, setNow] = useState(() => Date.now());

  // Per-user folders overlay. Loaded alongside the project list; a 404 (backend
  // not deployed) or any failure leaves `phase: "unavailable"` -> flat list.
  const [folderSync] = useState(
    () => new FolderSync({ get: getProjectFolders, put: putProjectFolders }),
  );
  const [folders, setFolders] = useState<FolderState>(() => folderSync.getState());
  useEffect(() => {
    setFolders(folderSync.getState());
    const unsubscribe = folderSync.subscribe(setFolders);
    return () => {
      unsubscribe();
      void folderSync.flush(); // send any coalesced-but-unsent change on unmount
    };
  }, [folderSync]);

  const { preference } = useAutoRefreshPreference();
  const effectiveMs = resolveAutoRefreshMs(preference, AUTO_REFRESH_MS);

  // The background fan-out tick advances per-project cursors here (one batched
  // `/projects/heads` poll per tick) and resolves an advanced slug -> its card
  // (rollups are keyed by `public_id`). Refs so the stable tick callback reads the
  // latest without re-subscribing the interval each render.
  const checkpointsRef = useRef<Record<string, number>>({});
  const bySlugRef = useRef<Record<string, Project>>({});
  // Bumped on manual refresh / unmount so an in-flight load's late writes are
  // dropped instead of clobbering a newer load.
  const epochRef = useRef(0);

  // FULL load — mount, manual Refresh, and Retry: list the projects, capture the
  // batched head map as the checkpoint baseline (BEFORE the rollups, so any change
  // landing during the fetch is caught by the next tick), then fetch every rollup.
  const loadAll = useCallback(async () => {
    const epoch = epochRef.current;
    setState({ status: "loading" });
    void folderSync.load();
    try {
      const projects = await listProjects();
      if (epoch !== epochRef.current) return;
      setState({ status: "ready", projects });
      bySlugRef.current = Object.fromEntries(projects.map((p) => [p.slug, p]));
      setRollups(
        Object.fromEntries(projects.map((p) => [p.public_id, { status: "loading" as const }])),
      );

      // Baseline the fan-out cursors from ONE batched head request.
      const heads = await getProjectsHeads().catch(
        () => ({}) as Record<string, ChangesHead>,
      );
      if (epoch !== epochRef.current) return;
      checkpointsRef.current = Object.fromEntries(
        Object.entries(heads).map(([slug, h]) => [slug, h.cursor]),
      );

      await Promise.all(
        projects.map(async (project) => {
          const rollup = await fetchRollup(project.slug);
          if (epoch !== epochRef.current) return;
          setRollups((prev) => ({ ...prev, [project.public_id]: rollup }));
        }),
      );
      if (epoch !== epochRef.current) return;
      setLastUpdated(Date.now());
    } catch (error) {
      if (epoch !== epochRef.current) return;
      setState({
        status: "error",
        error: error instanceof Error ? error : new Error(String(error)),
      });
    }
  }, [folderSync]);

  // BACKGROUND tick: ONE `/projects/heads` request decides which projects advanced
  // past their checkpoint; ONLY those get their rollup refetched. Idle projects
  // (head unchanged) cost no further request — the fan-out win. New projects are
  // picked up by the next full load, so the tick only refetches shown cards.
  const tick = useCallback(async () => {
    const epoch = epochRef.current;
    try {
      const { checkpoints, advanced } = await syncMultiHead(
        checkpointsRef.current,
        { getProjectsHeads },
        async (slug) => {
          const project = bySlugRef.current[slug];
          if (!project) return; // not currently on the page; folded in on next full load
          const rollup = await fetchRollup(slug);
          if (epoch !== epochRef.current) return;
          setRollups((prev) => ({ ...prev, [project.public_id]: rollup }));
        },
      );
      if (epoch !== epochRef.current) return;
      checkpointsRef.current = checkpoints;
      if (advanced.length > 0) setLastUpdated(Date.now());
    } catch {
      // Transient poll failure: keep showing the last-good rollups (no state change).
    }
  }, []);

  const refresh = useCallback(() => {
    epochRef.current += 1;
    void loadAll();
  }, [loadAll]);

  // Mount / remount: run a full load; invalidate any in-flight work on unmount.
  useEffect(() => {
    epochRef.current += 1;
    void loadAll();
    return () => {
      epochRef.current += 1;
    };
  }, [loadAll]);

  // Background poll cadence (shared dashboard auto-refresh preference; "Off" stops it).
  useEffect(() => {
    if (effectiveMs <= 0) return;
    const id = setInterval(() => void tick(), effectiveMs);
    return () => clearInterval(id);
  }, [effectiveMs, tick]);

  // Keep the "Updated Ns ago" string live without callers wiring their own interval.
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), RELATIVE_TIME_TICK_MS);
    return () => clearInterval(id);
  }, []);

  return (
    <section className="projects-page">
      <header className="projects-page__header">
        <h1 className="projects-page__title">Projects</h1>
        <div className="projects-page__header-controls">
          {lastUpdated !== null && (
            <span className="projects-page__updated">
              Updated {formatRelativeTime(now - lastUpdated)}
            </span>
          )}
          <button
            type="button"
            className="projects-page__refresh-button"
            onClick={refresh}
          >
            Refresh
          </button>
        </div>
      </header>

      {state.status === "loading" && <ProjectsSkeleton />}

      {state.status === "error" && (
        <Card className="projects-page__error">
          <p>Could not load projects from the Spec Server API.</p>
          <p className="projects-page__error-detail">{state.error.message}</p>
          <button
            type="button"
            className="projects-page__retry-button"
            onClick={refresh}
          >
            Retry
          </button>
        </Card>
      )}

      {state.status === "ready" && state.projects.length === 0 && (
        <Card>
          <p>No projects.</p>
        </Card>
      )}

      {state.status === "ready" && state.projects.length > 0 && (
        <ProjectGroups
          projects={state.projects}
          rollups={rollups}
          folders={folders}
          onOp={(op) => folderSync.apply(op)}
          onDismissNotice={() => folderSync.clearNotice()}
        />
      )}
    </section>
  );
}

// ---- Folders ---------------------------------------------------------------

/** `dataTransfer` type for a dragged project card (its slug). */
const DRAG_TYPE = "application/x-spec-project";

/** Collapse-state key for the Unfiled section (folder ids are UUIDs/temp ids). */
const UNFILED_KEY = "__unfiled__";

function collapsedStorageKey(): string {
  let viewer = "local";
  try {
    viewer = getAuthState().user?.sub ?? "local";
  } catch {
    /* no session module state (tests) */
  }
  return `spec-ui.projectFolders.collapsed.v1:${viewer}`;
}

/** Collapsed folder ids for this viewer; tolerant of absent/corrupt localStorage. */
function readCollapsed(): Set<string> {
  try {
    const raw = window.localStorage.getItem(collapsedStorageKey());
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    return new Set(Array.isArray(parsed) ? parsed.filter((v): v is string => typeof v === "string") : []);
  } catch {
    return new Set();
  }
}

function writeCollapsed(ids: Set<string>): void {
  try {
    // Temp ids (unsaved folders) are session-only; never persist them.
    const persisted = [...ids].filter((id) => !isTempId(id));
    window.localStorage.setItem(collapsedStorageKey(), JSON.stringify(persisted));
  } catch {
    /* localStorage unavailable - keep the in-memory state for this session. */
  }
}

function projectCount(n: number): string {
  return `${n} ${n === 1 ? "project" : "projects"}`;
}

/** Focus the element tagged `data-focus-key` (else `fallback`) after the next render. */
function focusKey(key: string, fallback?: string): void {
  // Deferred so React has committed the moved/new element first. Matched via
  // `dataset`, not a built selector, so no key can ever break the query.
  setTimeout(() => {
    const all = Array.from(document.querySelectorAll<HTMLElement>("[data-focus-key]"));
    const el =
      all.find((e) => e.dataset.focusKey === key) ??
      (fallback ? all.find((e) => e.dataset.focusKey === fallback) : undefined);
    el?.focus();
  }, 0);
}

export interface ProjectGroupsProps {
  projects: Project[];
  rollups: Record<string, RollupState>;
  folders: FolderState;
  /** Apply a folder op; returns a validation error message when refused. */
  onOp: (op: FolderOp) => string | null;
  onDismissNotice: () => void;
}

/**
 * The project grid, grouped into the viewer's folders with Unfiled last. While
 * the folders API is loading or unavailable (e.g. 404 before the backend ships)
 * this renders the flat grid exactly as before - no folder UI, no error.
 */
export function ProjectGroups({ projects, rollups, folders, onOp, onDismissNotice }: ProjectGroupsProps) {
  const [collapsed, setCollapsed] = useState<Set<string>>(() => readCollapsed());
  const [announcement, setAnnouncement] = useState("");
  const [draggingSlug, setDraggingSlug] = useState<string | null>(null);
  const [dropTarget, setDropTarget] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);

  const announce = useCallback((text: string) => {
    // Clear first so a repeated message is re-announced.
    setAnnouncement("");
    setTimeout(() => setAnnouncement(text), 50);
  }, []);

  useEffect(() => {
    if (folders.notice) announce(folders.notice.text);
  }, [folders.noticeSeq, folders.notice, announce]);

  if (folders.phase !== "ready") {
    return (
      <div className="projects-page__grid" aria-live="polite">
        {projects.map((project) => (
          <ProjectCard key={project.public_id} project={project} rollup={rollups[project.public_id]} />
        ))}
      </div>
    );
  }

  const view = reconcile(folders.layout, projects);
  const allFolders = folders.layout.folders;
  const nameOf = (target: Target) =>
    target === null ? "Unfiled" : (allFolders.find((f) => f.id === target)?.name ?? "folder");

  // Collapse state is keyed by server id (persisted). A folder not yet saved
  // uses its render key, which survives the save, so it stays collapsed.
  const isCollapsed = (folder: Folder) => collapsed.has(folder.id) || collapsed.has(folder.key);
  const toggleCollapsed = (ids: string[]) => {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (ids.some((id) => next.has(id))) ids.forEach((id) => next.delete(id));
      else next.add(ids[0]);
      writeCollapsed(next);
      return next;
    });
  };
  const collapseIds = (folder: Folder) =>
    isTempId(folder.id) ? [folder.key, folder.id] : [folder.id, folder.key];

  const move = (project: Project, to: Target, refocus: boolean): void => {
    if (folderOf(folders.layout, project.slug) === to) return;
    const error = onOp({ kind: "move", slug: project.slug, to });
    if (error) {
      announce(error);
      return;
    }
    announce(`Moved ${project.name} to ${nameOf(to)}.`);
    if (refocus) focusKey(`move:${project.slug}`);
  };

  const createFolder = (name: string, thenMove?: Project): string | null => {
    const id = newTempId();
    const error = onOp({ kind: "create", id, name });
    if (error) return error;
    const trimmed = name.trim();
    if (thenMove) {
      const moveError = onOp({ kind: "move", slug: thenMove.slug, to: id });
      announce(moveError ?? `Created folder ${trimmed} and moved ${thenMove.name} into it.`);
      focusKey(`move:${thenMove.slug}`);
    } else {
      announce(`Created folder ${trimmed}.`);
      focusKey(`folder:${id}`);
    }
    return null;
  };

  const dropHandlers = (key: string, to: Target) => ({
    onDragOver: (e: DragEvent<HTMLElement>) => {
      if (!e.dataTransfer.types.includes(DRAG_TYPE)) return;
      // Dropping back where the project already is would be a no-op: no target.
      if (draggingSlug !== null && folderOf(folders.layout, draggingSlug) === to) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      if (dropTarget !== key) setDropTarget(key);
    },
    onDragLeave: (e: DragEvent<HTMLElement>) => {
      if (e.currentTarget.contains(e.relatedTarget as Node | null)) return;
      setDropTarget((prev) => (prev === key ? null : prev));
    },
    onDrop: (e: DragEvent<HTMLElement>) => {
      if (!e.dataTransfer.types.includes(DRAG_TYPE)) return;
      e.preventDefault();
      setDropTarget(null);
      setDraggingSlug(null);
      const slug = e.dataTransfer.getData(DRAG_TYPE);
      const project = projects.find((p) => p.slug === slug);
      if (project) move(project, to, false);
    },
  });

  const tile = (project: Project) => (
    <ProjectTile
      key={project.public_id}
      project={project}
      rollup={rollups[project.public_id]}
      folders={allFolders}
      current={folderOf(folders.layout, project.slug)}
      dragging={draggingSlug === project.slug}
      onDragStart={() => setDraggingSlug(project.slug)}
      onDragEnd={() => {
        setDraggingSlug(null);
        setDropTarget(null);
      }}
      onMove={(to) => move(project, to, true)}
      onCreateAndMove={(name) => createFolder(name, project)}
    />
  );

  return (
    <div className="project-folders">
      <div className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {announcement}
      </div>

      <div className="project-folders__toolbar">
        {creating ? (
          <FolderNameForm
            label="New folder"
            visibleLabel="Folder name"
            submitLabel="Create folder"
            initial=""
            validate={(name) => validateFolderName(folders.layout, name)}
            onSubmit={(name) => {
              const error = createFolder(name);
              if (!error) setCreating(false);
              return error;
            }}
            onCancel={() => {
              setCreating(false);
              focusKey("new-folder");
            }}
          />
        ) : (
          <button
            type="button"
            className="project-folders__button"
            data-focus-key="new-folder"
            onClick={() => setCreating(true)}
          >
            New folder
          </button>
        )}
        {folders.saving && <span className="project-folders__saving">Saving&hellip;</span>}
      </div>

      {folders.notice && (
        <div className={`project-folders__notice project-folders__notice--${folders.notice.kind}`}>
          <p>{folders.notice.text}</p>
          <button type="button" className="project-folders__button" onClick={onDismissNotice}>
            Dismiss
          </button>
        </div>
      )}

      {view.folders.map(({ folder, projects: inFolder }, index) => (
        <FolderSection
          key={folder.key}
          folder={folder}
          count={inFolder.length}
          collapsed={isCollapsed(folder)}
          onToggle={() => toggleCollapsed(collapseIds(folder))}
          isDropTarget={dropTarget === folder.key}
          dropProps={dropHandlers(folder.key, folder.id)}
          isFirst={index === 0}
          isLast={index === view.folders.length - 1}
          validateRename={(name) => validateFolderName(folders.layout, name, folder.id)}
          onRename={(name) => {
            const error = onOp({ kind: "rename", id: folder.id, name });
            if (!error) {
              announce(`Renamed folder to ${name.trim()}.`);
              focusKey(`rename:${folder.key}`);
            }
            return error;
          }}
          onReorder={(delta) => {
            const error = onOp({ kind: "reorder", id: folder.id, delta });
            announce(error ?? `Moved folder ${folder.name} ${delta < 0 ? "up" : "down"}.`);
            focusKey(`${delta < 0 ? "up" : "down"}:${folder.key}`);
          }}
          onDelete={() => {
            const error = onOp({ kind: "delete", id: folder.id });
            announce(
              error ??
                (inFolder.length === 0
                  ? `Deleted folder ${folder.name}.`
                  : `Deleted folder ${folder.name}; ${projectCount(inFolder.length)} moved to Unfiled.`),
            );
            if (error) {
              focusKey(`delete:${folder.key}`); // folder still there
              return;
            }
            // Keep focus near where the user was: the next folder, else Unfiled.
            const next = view.folders[index + 1]?.folder.key ?? UNFILED_KEY;
            focusKey(`folder:${next}`, `folder:${UNFILED_KEY}`);
          }}
        >
          {inFolder.length === 0 ? (
            <p className="project-folder__empty">
              No projects. Drag one here or use Move to&hellip; on a card.
            </p>
          ) : (
            <div className="projects-page__grid">{inFolder.map(tile)}</div>
          )}
        </FolderSection>
      ))}

      <FolderSection
        folder={null}
        count={view.unfiled.length}
        collapsed={collapsed.has(UNFILED_KEY)}
        onToggle={() => toggleCollapsed([UNFILED_KEY])}
        isDropTarget={dropTarget === UNFILED_KEY}
        dropProps={dropHandlers(UNFILED_KEY, null)}
      >
        {view.unfiled.length === 0 ? (
          <p className="project-folder__empty">No unfiled projects.</p>
        ) : (
          <div className="projects-page__grid">{view.unfiled.map(tile)}</div>
        )}
      </FolderSection>
    </div>
  );
}

interface FolderSectionProps {
  /** `null` renders the Unfiled section (no folder actions). */
  folder: Folder | null;
  count: number;
  collapsed: boolean;
  onToggle: () => void;
  isDropTarget: boolean;
  dropProps: {
    onDragOver: (e: DragEvent<HTMLElement>) => void;
    onDragLeave: (e: DragEvent<HTMLElement>) => void;
    onDrop: (e: DragEvent<HTMLElement>) => void;
  };
  isFirst?: boolean;
  isLast?: boolean;
  validateRename?: (name: string) => string | null;
  onRename?: (name: string) => string | null;
  onReorder?: (delta: -1 | 1) => void;
  onDelete?: () => void;
  children: ReactNode;
}

export function FolderSection({
  folder,
  count,
  collapsed,
  onToggle,
  isDropTarget,
  dropProps,
  isFirst,
  isLast,
  validateRename,
  onRename,
  onReorder,
  onDelete,
  children,
}: FolderSectionProps) {
  const uid = useId();
  const headingId = `${uid}-heading`;
  const bodyId = `${uid}-body`;
  const [renaming, setRenaming] = useState(false);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const name = folder ? folder.name : "Unfiled";
  const key = folder ? folder.key : UNFILED_KEY;
  const cancelDelete = () => {
    setConfirmingDelete(false);
    focusKey(`delete:${key}`);
  };

  return (
    <section
      className={`project-folder${isDropTarget ? " project-folder--drop-target" : ""}${
        folder ? "" : " project-folder--unfiled"
      }`}
      aria-labelledby={headingId}
      {...dropProps}
    >
      <div className="project-folder__header">
        {/* The h2 stays mounted while renaming (visually hidden) so the
            section keeps its accessible name. */}
        <h2 className={`project-folder__title${renaming ? " sr-only" : ""}`} id={headingId}>
          {renaming ? (
            name
          ) : (
            <button
              type="button"
              className="project-folder__toggle"
              aria-expanded={!collapsed}
              aria-controls={bodyId}
              data-focus-key={`folder:${key}`}
              onClick={onToggle}
            >
              <span className="project-folder__chevron" aria-hidden="true">
                {collapsed ? "\u25B8" : "\u25BE"}
              </span>
              <span className="project-folder__name">{name}</span>
              <span className="project-folder__count">{projectCount(count)}</span>
            </button>
          )}
        </h2>
        {renaming && folder && onRename && validateRename && (
          <FolderNameForm
            label={`Rename folder ${folder.name}`}
            submitLabel="Save"
            initial={folder.name}
            validate={validateRename}
            onSubmit={(next) => {
              const error = onRename(next);
              if (!error) setRenaming(false);
              return error;
            }}
            onCancel={() => {
              setRenaming(false);
              focusKey(`rename:${key}`);
            }}
          />
        )}

        {folder && !renaming && (
          <div className="project-folder__actions">
            <button
              type="button"
              className="project-folders__button"
              data-focus-key={`rename:${key}`}
              onClick={() => setRenaming(true)}
            >
              Rename<span className="sr-only"> folder {folder.name}</span>
            </button>
            <button
              type="button"
              className="project-folders__button project-folders__button--icon"
              aria-label={`Move folder ${folder.name} up`}
              data-focus-key={`up:${key}`}
              disabled={isFirst}
              onClick={() => onReorder?.(-1)}
            >
              <span aria-hidden="true">&uarr;</span>
            </button>
            <button
              type="button"
              className="project-folders__button project-folders__button--icon"
              aria-label={`Move folder ${folder.name} down`}
              data-focus-key={`down:${key}`}
              disabled={isLast}
              onClick={() => onReorder?.(1)}
            >
              <span aria-hidden="true">&darr;</span>
            </button>
            <button
              type="button"
              className="project-folders__button project-folders__button--danger"
              data-focus-key={`delete:${key}`}
              aria-expanded={confirmingDelete}
              onClick={() => setConfirmingDelete(true)}
            >
              Delete<span className="sr-only"> folder {folder.name}</span>
            </button>
          </div>
        )}
      </div>

      {folder && confirmingDelete && (
        <div
          className="project-folder__confirm"
          role="group"
          aria-label={`Confirm deleting folder ${folder.name}`}
          aria-describedby={`${uid}-confirm`}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              e.preventDefault();
              cancelDelete();
            }
          }}
        >
          <p id={`${uid}-confirm`}>
            {count > 0
              ? `Delete folder \u201C${folder.name}\u201D? ${projectCount(count)} will move to Unfiled. Projects are not deleted.`
              : `Delete empty folder \u201C${folder.name}\u201D?`}
          </p>
          <div className="project-folder__confirm-actions">
            <button
              type="button"
              className="project-folders__button project-folders__button--danger"
              onClick={() => {
                setConfirmingDelete(false);
                onDelete?.();
              }}
            >
              Delete folder
            </button>
            <button type="button" className="project-folders__button" autoFocus onClick={cancelDelete}>
              Cancel
            </button>
          </div>
        </div>
      )}

      {isDropTarget && (
        <p className="project-folder__drop-hint" aria-hidden="true">
          Drop into {name}
        </p>
      )}

      <div id={bodyId} hidden={collapsed} className="project-folder__body">
        {children}
      </div>
    </section>
  );
}

interface FolderNameFormProps {
  label: string;
  /** Show `visibleLabel` as a visible label (the accessible name stays `label`). */
  visibleLabel?: string;
  submitLabel: string;
  initial: string;
  validate: (name: string) => string | null;
  /** Returns an error message to show, or null on success. */
  onSubmit: (name: string) => string | null;
  onCancel: () => void;
}

/** Inline folder-name form (create / rename). Enter submits; Escape cancels. */
export function FolderNameForm({
  label,
  visibleLabel,
  submitLabel,
  initial,
  validate,
  onSubmit,
  onCancel,
}: FolderNameFormProps) {
  const uid = useId();
  const [value, setValue] = useState(initial);
  const [error, setError] = useState<string | null>(null);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const problem = validate(value) ?? onSubmit(value);
    setError(problem);
  };

  return (
    <form className="folder-name-form" onSubmit={submit}>
      {visibleLabel ? (
        <label className="folder-name-form__label" htmlFor={`${uid}-input`}>
          {visibleLabel}
          <span className="sr-only"> ({label})</span>
        </label>
      ) : (
        <label className="sr-only" htmlFor={`${uid}-input`}>
          {label}
        </label>
      )}
      <input
        id={`${uid}-input`}
        className="folder-name-form__input"
        type="text"
        value={value}
        maxLength={MAX_FOLDER_NAME}
        placeholder="Folder name"
        autoFocus
        autoComplete="off"
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? `${uid}-error` : undefined}
        onChange={(e) => {
          setValue(e.target.value);
          if (error) setError(null);
        }}
        onKeyDown={(e: KeyboardEvent<HTMLInputElement>) => {
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation(); // cancel just this form, not an enclosing panel
            onCancel();
          }
        }}
      />
      <button type="submit" className="project-folders__button">
        {submitLabel}
      </button>
      <button type="button" className="project-folders__button" onClick={onCancel}>
        Cancel
      </button>
      {error && (
        <p id={`${uid}-error`} className="folder-name-form__error" role="alert">
          {error}
        </p>
      )}
    </form>
  );
}

interface ProjectTileProps {
  project: Project;
  rollup: RollupState | undefined;
  folders: Folder[];
  /** The folder the project is in now (`null` = Unfiled). */
  current: Target;
  dragging: boolean;
  onDragStart: () => void;
  onDragEnd: () => void;
  onMove: (to: Target) => void;
  onCreateAndMove: (name: string) => string | null;
}

/**
 * A draggable project card plus its "Move to..." control - the keyboard and
 * touch path (native HTML5 drag-and-drop has neither). The control is a
 * sibling of the card link, never nested inside it.
 */
export function ProjectTile({
  project,
  rollup,
  folders,
  current,
  dragging,
  onDragStart,
  onDragEnd,
  onMove,
  onCreateAndMove,
}: ProjectTileProps) {
  return (
    <div
      className={`project-tile${dragging ? " project-tile--dragging" : ""}`}
      draggable
      onDragStart={(e) => {
        e.dataTransfer.setData(DRAG_TYPE, project.slug);
        e.dataTransfer.effectAllowed = "move";
        onDragStart();
      }}
      onDragEnd={onDragEnd}
    >
      <ProjectCard project={project} rollup={rollup} headingLevel={3} />
      <MoveMenu
        project={project}
        folders={folders}
        current={current}
        onMove={onMove}
        onCreateAndMove={onCreateAndMove}
      />
    </div>
  );
}

/**
 * Whether focus leaving the Move to... root should close it: only when focus
 * demonstrably landed on an element outside. `null` (Safari click on a button,
 * click on panel padding, the focused node being swapped out) never closes.
 */
export function shouldCloseOnBlur(root: Pick<Node, "contains">, to: Node | null): boolean {
  return to !== null && !root.contains(to);
}

interface MoveMenuProps {
  project: Project;
  folders: Folder[];
  current: Target;
  onMove: (to: Target) => void;
  onCreateAndMove: (name: string) => string | null;
}

/** Disclosure listing every folder, Unfiled, and "New folder..."; Escape closes it. */
export function MoveMenu({ project, folders, current, onMove, onCreateAndMove }: MoveMenuProps) {
  const uid = useId();
  const [open, setOpen] = useState(false);
  const [naming, setNaming] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);

  const close = useCallback((refocus: boolean) => {
    setOpen(false);
    setNaming(false);
    if (refocus) toggleRef.current?.focus();
  }, []);

  useEffect(() => {
    if (!open) return;
    const onPointer = (e: MouseEvent | TouchEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) close(false);
    };
    document.addEventListener("mousedown", onPointer);
    document.addEventListener("touchstart", onPointer);
    return () => {
      document.removeEventListener("mousedown", onPointer);
      document.removeEventListener("touchstart", onPointer);
    };
  }, [open, close]);

  const choose = (to: Target) => {
    setOpen(false);
    setNaming(false);
    onMove(to);
  };

  const options: { to: Target; label: string }[] = [
    ...folders.map((f) => ({ to: f.id as Target, label: f.name })),
    { to: null, label: "Unfiled" },
  ];
  const firstEnabled: Target | undefined = options.find((o) => o.to !== current)?.to;

  return (
    <div
      className="move-menu"
      ref={rootRef}
      onBlur={(e) => {
        // Tabbing out of the open panel closes it. Only when focus lands on
        // another element: a null relatedTarget also happens when Safari (which
        // does not focus a clicked button) blurs on a click INSIDE the panel,
        // and closing then would swallow that click. Outside clicks/taps are
        // handled by the pointer listener above.
        if (open && shouldCloseOnBlur(e.currentTarget, e.relatedTarget as Node | null)) close(false);
      }}
      onKeyDown={(e) => {
        if (e.key === "Escape" && open) {
          e.preventDefault();
          close(true);
        }
      }}
    >
      <button
        type="button"
        ref={toggleRef}
        className="project-folders__button move-menu__toggle"
        aria-expanded={open}
        aria-controls={`${uid}-panel`}
        data-focus-key={`move:${project.slug}`}
        onClick={() => (open ? close(false) : setOpen(true))}
      >
        Move to&hellip;<span className="sr-only"> (project {project.name})</span>
      </button>
      {open && (
        <div id={`${uid}-panel`} className="move-menu__panel" role="group" aria-label={`Move ${project.name} to`}>
          <ul className="move-menu__list">
            {options.map(({ to, label }) => {
              const isCurrent = to === current;
              return (
                <li key={to ?? "__unfiled__"}>
                  <button
                    type="button"
                    className="move-menu__item"
                    aria-current={isCurrent ? "true" : undefined}
                    disabled={isCurrent}
                    autoFocus={firstEnabled === to}
                    onClick={() => choose(to)}
                  >
                    <span className="move-menu__item-label">{label}</span>
                    {isCurrent && <span className="move-menu__current"> (current)</span>}
                  </button>
                </li>
              );
            })}
            <li>
              {naming ? (
                <FolderNameForm
                  label="New folder name"
                  submitLabel="Create"
                  initial=""
                  validate={() => null}
                  onSubmit={(name) => {
                    const error = onCreateAndMove(name);
                    if (!error) {
                      setOpen(false);
                      setNaming(false);
                    }
                    return error;
                  }}
                  onCancel={() => {
                    setNaming(false);
                    focusKey(`move-new:${project.slug}`);
                  }}
                />
              ) : (
                <button
                  type="button"
                  className="move-menu__item move-menu__item--new"
                  data-focus-key={`move-new:${project.slug}`}
                  onClick={() => setNaming(true)}
                >
                  New folder&hellip;
                </button>
              )}
            </li>
          </ul>
        </div>
      )}
    </div>
  );
}

interface ProjectCardProps {
  project: Project;
  rollup: RollupState | undefined;
  /** 3 inside a folder section (whose own heading is an h2). */
  headingLevel?: 2 | 3;
}

function ProjectCard({ project, rollup, headingLevel = 2 }: ProjectCardProps) {
  const Heading = headingLevel === 3 ? "h3" : "h2";
  return (
    <Link to={`/projects/${encodeURIComponent(project.slug)}`} className="project-card-link">
      <Card className="project-card">
        <span className="sr-only">Open project </span>
        <Heading className="project-card__name">{project.name}</Heading>
        <p className="project-card__slug">{project.slug}</p>
        {project.description && <p className="project-card__description">{project.description}</p>}

        <div className="project-card__rollup" aria-live="polite">
          {(!rollup || rollup.status === "loading") && (
            <p className="project-card__rollup-status" aria-busy="true">
              Loading epics &amp; tasks&hellip;
            </p>
          )}

          {rollup?.status === "error" && (
            <Badge label="Rollup unavailable" status="blocked" />
          )}

          {rollup?.status === "ready" && <ProjectRollup epicCount={rollup.epicCount} counts={rollup.counts} stalledCount={rollup.stalledCount} />}
        </div>
      </Card>
    </Link>
  );
}

interface ProjectRollupProps {
  epicCount: number;
  counts: StatusCounts;
  stalledCount: number;
}

function ProjectRollup({ epicCount, counts, stalledCount }: ProjectRollupProps) {
  const completionPct = counts.total === 0 ? null : Math.round((counts.done / counts.total) * 100);
  const activeInProgress = counts.in_progress - stalledCount;

  return (
    <>
      <p className="project-card__summary">
        <span className="sr-only">Task breakdown: </span>
        {counts.total === 0
          ? "No tasks yet"
          : `${counts.done} done · ${counts.in_progress} in progress · ${counts.todo} todo${
              counts.other > 0 ? ` · ${counts.other} other` : ""
            }`}
      </p>

      <div className="project-card__stats">
        <StatChip label="done" value={counts.done} status="done" />
        <StatChip label="in progress" value={counts.in_progress} status="in_progress" />
        <StatChip label="todo" value={counts.todo} status="todo" />
        <StatChip label="epics" value={epicCount} />
        <StatChip label="% done" value={completionPct === null ? "—" : `${completionPct}%`} />
      </div>

      <p className="project-card__health">
        {stalledCount > 0 ? (
          <Badge
            label={`${stalledCount} stalled (lease expired)`}
            status="blocked"
          />
        ) : counts.in_progress > 0 ? (
          <Badge label={`${activeInProgress} in progress, none stalled`} status="in_progress" />
        ) : (
          <Badge label="no in-progress work" status="todo" />
        )}
      </p>
    </>
  );
}

function ProjectsSkeleton() {
  return (
    <div className="projects-page__grid" aria-busy="true" aria-label="Loading projects">
      {[0, 1, 2].map((i) => (
        <Card key={i} className="project-card project-card--skeleton">
          <div className="skeleton-line skeleton-line--title" />
          <div className="skeleton-line skeleton-line--slug" />
          <div className="skeleton-line skeleton-line--body" />
        </Card>
      ))}
    </div>
  );
}
