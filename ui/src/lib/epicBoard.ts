/**
 * Pure helpers for the project detail page's epic cards and per-epic status
 * board (ProjectDetailPage). Kept free of React so vitest can cover them in
 * its default node environment, mirroring the other `lib/*` modules.
 */
import type { Epic, Task } from "../api/types";

/** URL query value meaning "tasks with no epic" (`?epic=__none__`). */
export const NO_EPIC_PARAM = "__none__";

/** Longest TL;DR we show on a card before truncating with an ellipsis. */
export const TLDR_MAX_CHARS = 200;

/**
 * The TL;DR line for an epic card: the first paragraph of `description`,
 * cut at its first sentence end, with light markdown noise (heading `#`s,
 * list bullets, emphasis/code markers) stripped. Returns "" for a missing
 * or blank description so callers can render nothing.
 *
 * Plain-text only: the result is rendered as a React text node, never as
 * HTML, so it cannot inject markup.
 */
export function extractTldr(description: string | null | undefined, maxChars = TLDR_MAX_CHARS): string {
  if (!description) return "";
  const text = description.replace(/\r\n?/g, "\n");
  // Only the first non-blank paragraph is ever used, so cut there BEFORE any
  // cleanup: a multi-MB description then costs one linear scan, not N.
  let first = "";
  const paragraphBreak = /\n[ \t]*\n/g;
  let start = 0;
  while (start <= text.length) {
    const m = paragraphBreak.exec(text);
    const end = m ? m.index : text.length;
    first = cleanParagraph(text.slice(start, end));
    if (first || !m) break;
    start = paragraphBreak.lastIndex;
  }
  if (!first) return "";
  // First sentence: up to the first ., ! or ? (optionally followed by a
  // closing quote/bracket) then whitespace — so "v1.2" and paths like
  // "app/x.py" do not cut early — skipping common abbreviations ("e.g.").
  const sentenceEnd = /[.!?]["')\]]?(?=\s|$)/g;
  let tldr = first;
  for (let m = sentenceEnd.exec(first); m; m = sentenceEnd.exec(first)) {
    const end = m.index + m[0].length;
    if (ABBREVIATION.test(first.slice(Math.max(0, end - 6), end))) continue;
    tldr = first.slice(0, end);
    break;
  }
  const chars = Array.from(tldr); // by code point, so an emoji is never split
  if (chars.length > maxChars) {
    tldr = `${chars.slice(0, maxChars - 1).join("").trimEnd()}…`;
  }
  return tldr;
}

/** Abbreviations whose trailing dot does not end a sentence. */
const ABBREVIATION = /(^|[\s(])(e\.g|i\.e|etc|vs|cf)\.$/i;

/**
 * One paragraph as a single plain-text line: heading `#`s, list bullets and
 * blockquote markers dropped, `*` / backtick emphasis removed. Underscores are
 * deliberately KEPT — this project's prose is full of snake_case identifiers
 * (`claim_next_task`) that stripping `_` would corrupt.
 */
function cleanParagraph(paragraph: string): string {
  return paragraph
    .split("\n")
    .map((line) => line.replace(/^\s{0,3}(#{1,6}\s+|[-*+]\s+|>\s?|\d+[.)]\s+)/, "").trim())
    .filter((line) => line.length > 0)
    .join(" ")
    .replace(/[*`]+/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

/** A status-board column id. `closed` collects superseded, cancelled, and unknown statuses. */
export type BoardColumnId = "todo" | "in_progress" | "blocked" | "deferred" | "done" | "closed";

export interface BoardColumnDef {
  id: BoardColumnId;
  label: string;
}

/** Left → right progress order. `closed` is only shown behind the "Show closed" toggle. */
export const BOARD_COLUMNS: ReadonlyArray<BoardColumnDef> = [
  { id: "todo", label: "Created" },
  { id: "in_progress", label: "In progress" },
  { id: "blocked", label: "Blocked" },
  { id: "deferred", label: "Deferred" },
  { id: "done", label: "Done" },
  { id: "closed", label: "Closed" },
];

const OPEN_COLUMN_IDS: ReadonlySet<string> = new Set(["todo", "in_progress", "blocked", "deferred", "done"]);

export interface BoardColumn extends BoardColumnDef {
  tasks: Task[];
}

export interface StatusBoard {
  /** Columns to render, in order. Omits `closed` unless `showClosed`. */
  columns: BoardColumn[];
  /** Tasks in the closed bucket, counted whether or not it is shown (for the toggle label). */
  closedCount: number;
}

/**
 * Bucket tasks into the status board's columns. Any status the UI does not
 * know (a server newer than this bundle) lands in `closed` rather than being
 * dropped. Within a column tasks keep backlog order (`position`).
 */
export function bucketTasksByStatus(tasks: ReadonlyArray<Task>, showClosed: boolean): StatusBoard {
  const buckets = new Map<BoardColumnId, Task[]>(BOARD_COLUMNS.map((c) => [c.id, []]));
  for (const task of tasks) {
    const id: BoardColumnId = OPEN_COLUMN_IDS.has(task.status) ? (task.status as BoardColumnId) : "closed";
    buckets.get(id)!.push(task);
  }
  for (const bucket of buckets.values()) bucket.sort((a, b) => a.position - b.position);
  const closedCount = buckets.get("closed")!.length;
  const columns = BOARD_COLUMNS.filter((c) => showClosed || c.id !== "closed").map((c) => ({
    ...c,
    tasks: buckets.get(c.id)!,
  }));
  return { columns, closedCount };
}

/** Tasks belonging to the selected epic key, or to no epic for `NO_EPIC_PARAM`. */
export function filterTasksForEpic(tasks: ReadonlyArray<Task>, epicParam: string): Task[] {
  if (epicParam === NO_EPIC_PARAM) return tasks.filter((t) => t.epic_key === null);
  return tasks.filter((t) => t.epic_key === epicParam);
}

/**
 * Normalise an epic-search query for matching: surrounding whitespace trimmed,
 * lower-cased. "" means "no filter".
 */
export function normalizeEpicQuery(query: string | null | undefined): string {
  return (query ?? "").trim().toLowerCase();
}

/**
 * Epics whose key, title or description contains `query` (case-insensitive,
 * trimmed). A plain substring test (`String#includes`), never a RegExp, so
 * characters such as `.`, `*` or `(` in the query match themselves literally.
 * An empty / whitespace-only query returns every epic (same order, new array).
 */
export function filterEpicsByQuery<T extends Pick<Epic, "key" | "title" | "description">>(
  epics: ReadonlyArray<T>,
  query: string | null | undefined,
): T[] {
  const needle = normalizeEpicQuery(query);
  if (!needle) return epics.slice();
  return epics.filter(
    (epic) =>
      epic.key.toLowerCase().includes(needle) ||
      epic.title.toLowerCase().includes(needle) ||
      (epic.description ?? "").toLowerCase().includes(needle),
  );
}

/**
 * The polite screen-reader summary of a search result. Deliberately never
 * echoes the query text back: only counts.
 *
 * `hiddenMatchCount` is passed only while finished epics are HIDDEN: the
 * counts are then of open epics, and a search that matches no open epic but
 * does match hidden finished ones says how many. Omit it (the toggle is on)
 * for the plain wording.
 *
 * Naming: "finished" (every task terminal) is deliberately NOT "completed",
 * which is the epic's stored `section` column, nor "closed", which is the
 * status board's superseded/cancelled/unknown column.
 */
export function describeEpicSearchResult(
  matchCount: number,
  totalCount: number,
  query: string | null | undefined,
  hiddenMatchCount?: number,
): string {
  const hiding = hiddenMatchCount !== undefined;
  const noun = (n: number) => `${hiding ? "open " : ""}${n === 1 ? "epic" : "epics"}`;
  if (!normalizeEpicQuery(query)) {
    if (hiding && totalCount === 0 && hiddenMatchCount > 0) return hiddenMatchCount === 1 ? "The only epic is finished and hidden" : `All ${hiddenMatchCount} epics are finished and hidden`;
    return totalCount === 1 ? `Showing 1 ${noun(1)}` : `Showing all ${totalCount} ${noun(2)}`;
  }
  if (matchCount === 0) {
    if (hiding && hiddenMatchCount > 0) return `No open epics match; ${describeFinishedMatches(hiddenMatchCount)}`;
    return "No epics match";
  }
  return `${matchCount} of ${totalCount} ${noun(totalCount)} ${matchCount === 1 ? "matches" : "match"}`;
}

/** "1 finished epic matches" / "3 finished epics match". */
export function describeFinishedMatches(count: number): string {
  return count === 1 ? "1 finished epic matches" : `${count} finished epics match`;
}

/**
 * Terminal task statuses: an epic whose tasks are all in this set is
 * "finished". NOT the status board's `closed` column, which excludes `done`
 * and includes unknown statuses. Everything else — `todo`,
 * `in_progress`, `blocked`, `deferred`, and any status this bundle does not
 * know (a server newer than the UI) — counts as OPEN, so an epic is never
 * hidden by mistake.
 */
export const TERMINAL_TASK_STATUSES: ReadonlySet<string> = new Set(["done", "superseded", "cancelled"]);

/**
 * True when an epic is "finished": it has at least one task and every one of
 * them is done, superseded or cancelled. An epic with ZERO tasks is NOT
 * finished ("all terminal" would be vacuously true, and an empty epic is
 * usually brand new), so it is never hidden.
 */
export function isEpicFinished(epicTasks: ReadonlyArray<Pick<Task, "status">>): boolean {
  return epicTasks.length > 0 && epicTasks.every((task) => TERMINAL_TASK_STATUSES.has(task.status));
}

/**
 * The keys of every finished epic: tasks grouped by epic in one pass, then
 * each group judged by `isEpicFinished` (the single predicate). Keys with no
 * epic in `epics` are ignored.
 */
export function finishedEpicKeys(
  epics: ReadonlyArray<Pick<Epic, "key">>,
  tasks: ReadonlyArray<Pick<Task, "epic_key" | "status">>,
): Set<string> {
  const byEpic = new Map<string, Array<Pick<Task, "status">>>();
  for (const task of tasks) {
    if (task.epic_key === null) continue;
    const group = byEpic.get(task.epic_key);
    if (group) group.push(task);
    else byEpic.set(task.epic_key, [task]);
  }
  const finished = new Set<string>();
  for (const epic of epics) {
    if (isEpicFinished(byEpic.get(epic.key) ?? [])) finished.add(epic.key);
  }
  return finished;
}

export interface EpicVisibility<T> {
  /** Epics to render as cards: the search applied to the shown set, input order kept. */
  visible: T[];
  /** Epics shown before the search: all of them, or only the open ones. */
  shownCount: number;
  /** Finished epics in total (the toggle's count), whether or not shown. */
  finishedCount: number;
  /** Finished epics that are hidden AND match the search (0 when shown). */
  hiddenMatchCount: number;
  /** Per stored `section`, how many of `hiddenMatchCount` it holds (empty when shown). */
  hiddenMatchesBySection: ReadonlyMap<string, number>;
}

/**
 * Compose the "hide finished epics" toggle with the search: the search only
 * ever filters the SHOWN set, and `hiddenMatchCount` says how many hidden
 * finished epics the same query would have matched, for the empty states.
 */
export function selectVisibleEpics<T extends Pick<Epic, "key" | "title" | "description" | "section">>(
  epics: ReadonlyArray<T>,
  finishedKeys: ReadonlySet<string>,
  showFinished: boolean,
  query: string | null | undefined,
): EpicVisibility<T> {
  const shown = showFinished ? epics.slice() : epics.filter((epic) => !finishedKeys.has(epic.key));
  const finishedCount = epics.filter((epic) => finishedKeys.has(epic.key)).length;
  const hiddenMatches = showFinished
    ? []
    : filterEpicsByQuery(
        epics.filter((epic) => finishedKeys.has(epic.key)),
        query,
      );
  const hiddenMatchesBySection = new Map<string, number>();
  for (const epic of hiddenMatches) {
    hiddenMatchesBySection.set(epic.section, (hiddenMatchesBySection.get(epic.section) ?? 0) + 1);
  }
  return {
    visible: filterEpicsByQuery(shown, query),
    shownCount: shown.length,
    finishedCount,
    hiddenMatchCount: hiddenMatches.length,
    hiddenMatchesBySection,
  };
}
