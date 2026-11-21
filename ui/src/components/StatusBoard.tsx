/**
 * The status board: a set of tasks as kanban columns, Created → Done, plus a
 * Closed column when `showClosed` is on (BOARDUI-3). Used by the epic status
 * board in `pages/ProjectDetailPage.tsx` and by the Boards page
 * (`pages/BoardsPage.tsx`, BOARDUI-7). Bucketing is the pure
 * `bucketTasksByStatus` in `lib/epicBoard.ts`.
 *
 * Presentational only. The caller owns the state (the closed toggle and the
 * open task usually live in the URL), the heading text, the screen-reader
 * announcer and the task modal; this renders and reports clicks.
 *
 * - Element ids come from `useId`, so a page may render more than one board.
 * - Every rule the board needs lives in `StatusBoard.css` (a7d71212); it no
 *   longer borrows page-level classes. Buttons a caller passes in `controls`
 *   are the caller's to style.
 * - `cardExtras` and `columnExtras` are the hooks the Boards page uses for
 *   drag and drop and the per-card "Move to…" actions. Both are optional; a
 *   board without them renders exactly as before.
 */
import { useId, useMemo } from "react";
import type { DragEvent, ReactNode } from "react";
import type { Task } from "../api/types";
import { displayHolder } from "../lib/boardMoves";
import { bucketTasksByStatus, type BoardColumnId } from "../lib/epicBoard";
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
  /** Per-card additions (drag source, busy state, actions). Omit for a plain board. */
  cardExtras?: (task: Task, column: BoardColumnId) => StatusCardExtras | undefined;
  /** Per-column additions (drop target). Omit for a plain board. */
  columnExtras?: (column: BoardColumnId) => StatusColumnExtras | undefined;
}

/** What a caller can add to one card. */
export interface StatusCardExtras {
  /** Makes the card's list item a native HTML5 drag source. */
  draggable?: boolean;
  /** Sets `aria-busy` on the card while writes for it run. */
  busy?: boolean;
  /** Extra classes for the card's list item. */
  className?: string;
  onDragStart?: (event: DragEvent<HTMLLIElement>) => void;
  onDragEnd?: (event: DragEvent<HTMLLIElement>) => void;
  /** BOARDUI-14: the card as a drop target (reorder within its column: drop before this card). */
  onDragOver?: (event: DragEvent<HTMLLIElement>) => void;
  onDragLeave?: (event: DragEvent<HTMLLIElement>) => void;
  onDrop?: (event: DragEvent<HTMLLIElement>) => void;
  /**
   * Rendered inside the card, AFTER (never inside) the button that opens it.
   * `labelId` is the id of the card's key text, for `aria-labelledby`.
   */
  actions?: (labelId: string) => ReactNode;
}

/** What a caller can add to one column. */
export interface StatusColumnExtras {
  className?: string;
  onDragEnter?: (event: DragEvent<HTMLElement>) => void;
  onDragOver?: (event: DragEvent<HTMLElement>) => void;
  onDragLeave?: (event: DragEvent<HTMLElement>) => void;
  onDrop?: (event: DragEvent<HTMLElement>) => void;
}

function joinClasses(...names: Array<string | false | null | undefined>): string {
  return names.filter(Boolean).join(" ");
}

/** `tasks` as a kanban board, Created → Done (+ Closed when toggled on). */
export function StatusBoard({
  heading,
  tasks,
  now,
  showClosed,
  onShowClosedChange,
  onOpenTask,
  controls,
  cardExtras,
  columnExtras,
}: StatusBoardProps) {
  const board = useMemo(() => bucketTasksByStatus(tasks, showClosed), [tasks, showClosed]);
  const idBase = useId();
  const headingId = `${idBase}-heading`;

  return (
    <section className="status-board" aria-labelledby={headingId}>
      <div className="status-board__header">
        <h2 className="status-board__title" id={headingId}>
          {heading} <span className="status-board__count">{tasks.length}</span>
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
          {board.columns.map((column) => {
            const colExtras = columnExtras?.(column.id);
            const colTitleId = `${idBase}-col-${column.id}`;
            return (
              <section
                className={joinClasses("status-board__column", colExtras?.className)}
                key={column.id}
                aria-labelledby={colTitleId}
                data-board-column={column.id}
                onDragEnter={colExtras?.onDragEnter}
                onDragOver={colExtras?.onDragOver}
                onDragLeave={colExtras?.onDragLeave}
                onDrop={colExtras?.onDrop}
              >
                <h3 className="status-board__column-title" id={colTitleId}>
                  {column.label} <span className="status-board__column-count">{column.tasks.length}</span>
                </h3>
                {column.tasks.length === 0 ? (
                  <p className="status-board__column-empty">Empty</p>
                ) : (
                  <ul className="status-board__list">
                    {column.tasks.map((task) => {
                      const extras = cardExtras?.(task, column.id);
                      return (
                        <li
                          key={task.public_id}
                          className={extras?.className}
                          draggable={extras?.draggable ? true : undefined}
                          aria-busy={extras?.busy ? true : undefined}
                          onDragStart={extras?.onDragStart}
                          onDragEnd={extras?.onDragEnd}
                          onDragOver={extras?.onDragOver}
                          onDragLeave={extras?.onDragLeave}
                          onDrop={extras?.onDrop}
                        >
                          <StatusTaskCard
                            task={task}
                            now={now}
                            showStatus={column.id === "closed"}
                            onOpen={onOpenTask}
                            actions={extras?.actions}
                          />
                        </li>
                      );
                    })}
                  </ul>
                )}
              </section>
            );
          })}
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
  /** Rendered after the open button (see `StatusCardExtras.actions`). */
  actions?: (labelId: string) => ReactNode;
}

/** One task on the status board; the card's main area is a button that opens its detail modal. */
export function StatusTaskCard({ task, now, showStatus, onOpen, actions }: StatusTaskCardProps) {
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
          {task.owner && <span className="status-card__owner">{displayHolder(task.owner)}</span>}
          {lease && <Badge label={lease.label} status={lease.expired ? "blocked" : "in_progress"} />}
        </span>
      </button>
      {actions?.(`${idBase}-key`)}
    </Card>
  );
}
