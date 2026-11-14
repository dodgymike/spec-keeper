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
 */
export function describeEpicSearchResult(matchCount: number, totalCount: number, query: string | null | undefined): string {
  if (!normalizeEpicQuery(query)) return totalCount === 1 ? "Showing 1 epic" : `Showing all ${totalCount} epics`;
  if (matchCount === 0) return "No epics match";
  return `${matchCount} of ${totalCount} ${totalCount === 1 ? "epic" : "epics"} ${matchCount === 1 ? "matches" : "match"}`;
}
