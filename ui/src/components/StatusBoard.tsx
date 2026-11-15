/**
 * The status board: a set of tasks as kanban columns, Created → Done, plus a
 * Closed column when `showClosed` is on (BOARDUI-3). Extracted unchanged from
 * the epic status board in `pages/ProjectDetailPage.tsx`, so the coming Boards
 * section can reuse it. Bucketing is the pure `bucketTasksByStatus` in
 * `lib/epicBoard.ts`.
 *
 * Presentational only. The caller owns the state (the closed toggle and the
 * open task usually live in the URL), the heading text, the screen-reader
 * announcer and the task modal; this renders and reports clicks.
 *
 * Two things a second caller must know:
 * - Element ids are FIXED (`status-board-heading`, `status-col-<column>`), as
 *   they were on the project page, so render at most one board per page.
 * - It borrows page-level classes whose rules still live in
 *   `pages/ProjectDetailPage.css` (`project-detail-page__section-title`,
 *   `task-list__group-count`, `epic-board__column-title`,
 *   `epic-board__column-count`, `epic-board__column-empty`, and
 *   `project-detail-page__refresh-button` for any `controls` button). Only
 *   the `status-board*` and `status-card*` rules moved to `StatusBoard.css`.
 *   Those rules reach other pages only because `ProjectDetailPage` is
 *   imported eagerly in `App.tsx`; lazy-loading either page breaks that.
 */
import { useId, useMemo } from "react";
import type { ReactNode } from "react";
import type { Task } from "../api/types";
import { bucketTasksByStatus } from "../lib/epicBoard";
import { Badge } from "./Badge";
import { Card } from "./Card";
import "./StatusBoard.css";

/** How many minutes remain before a lease expires, or "expired" if past due. */
export function describeLease(leaseExpiresAt: string, now: number): { label: string; expired: boolean } {
  const remainingMs = new Date(leaseExpiresAt).getTime() - now;
  if (remainingMs <= 0) {
    return { label: "lease expired", expired: true };
  }
  const minutes = Math.max(1, Math.round(remainingMs / 60_000));
  return { label: `expires in ${minutes}m`, expired: false };
}

export interface StatusBoardProps {
  /** Heading text; the task count is rendered after it. */
  heading: string;
  /** The tasks to show, already filtered by the caller. */
  tasks: Task[];
  now: number;
  showClosed: boolean;
  onShowClosedChange: (on: boolean) => void;
  onOpenTask: (publicId: string) => void;
  /**
   * Extra controls rendered after the "Show closed" toggle (e.g. a clear
   * button). A slot for caller-written JSX: never put HTML built from task or
   * user data in it.
   */
  controls?: ReactNode;
}

/** `tasks` as a kanban board, Created → Done (+ Closed when toggled on). */
export function StatusBoard({ heading, tasks, now, showClosed, onShowClosedChange, onOpenTask, controls }: StatusBoardProps) {
  const board = useMemo(() => bucketTasksByStatus(tasks, showClosed), [tasks, showClosed]);

  return (
    <section className="status-board" aria-labelledby="status-board-heading">
      <div className="status-board__header">
        <h2 className="project-detail-page__section-title" id="status-board-heading">
          {heading} <span className="task-list__group-count">{tasks.length}</span>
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
          {controls}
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
                      <StatusTaskCard
                        task={task}
                        now={now}
                        showStatus={column.id === "closed"}
                        onOpen={onOpenTask}
                      />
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

export interface StatusTaskCardProps {
  task: Task;
  now: number;
  showStatus: boolean;
  onOpen: (publicId: string) => void;
}

/** One task on the status board; the whole card is a button that opens its detail modal. */
export function StatusTaskCard({ task, now, showStatus, onOpen }: StatusTaskCardProps) {
  // Name = key + title; the badges/owner/lease are the description, so the
  // name stays short and the parts never run together.
  const idBase = useId();
  const lease =
    task.status === "in_progress" && task.lease_expires_at ? describeLease(task.lease_expires_at, now) : null;
  return (
    <Card className="status-card">
      <button
        type="button"
        className="status-card__open"
        aria-haspopup="dialog"
        aria-labelledby={`${idBase}-key ${idBase}-title`}
        aria-describedby={`${idBase}-meta`}
        data-task-open={task.public_id}
        onClick={() => onOpen(task.public_id)}
      >
        <span className="status-card__key" id={`${idBase}-key`}>
          {task.key ?? task.display_id}
        </span>
        <span className="status-card__title" id={`${idBase}-title`}>
          {task.title}
        </span>
        <span className="status-card__meta" id={`${idBase}-meta`}>
          {showStatus && <Badge label={task.status} status={task.status} />}
          {task.priority && <Badge label={task.priority} />}
          {task.owner && <span className="status-card__owner">{task.owner}</span>}
          {lease && <Badge label={lease.label} status={lease.expired ? "blocked" : "in_progress"} />}
        </span>
      </button>
    </Card>
  );
}
