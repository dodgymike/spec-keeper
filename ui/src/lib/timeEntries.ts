/**
 * Pure helpers for the My time page (TIME-7): date ranges, the
 * `<input type="datetime-local">` round trip, edit validation and the PATCH
 * body. No React, no network; exported for tests.
 */
import type { TimeEntry, TimeEntryPatch } from "../api/timers";

/** Range choices, in days. The server allows at most 366. */
export const RANGE_DAYS = [7, 31, 90, 366] as const;
export type RangeDays = (typeof RANGE_DAYS)[number];
export const DEFAULT_RANGE_DAYS: RangeDays = 31;

export function rangeLabel(days: RangeDays): string {
  return days === 366 ? "Last 12 months" : `Last ${days} days`;
}

/** `?days=` as a known range, else the default. */
export function parseRangeDays(raw: string | null): RangeDays {
  const n = Number(raw);
  return (RANGE_DAYS as ReadonlyArray<number>).includes(n) ? (n as RangeDays) : DEFAULT_RANGE_DAYS;
}

/** `[now - days, now]`. */
export function rangeFor(days: RangeDays, now: number): { start: Date; end: Date } {
  return { start: new Date(now - days * 86_400_000), end: new Date(now) };
}

const pad = (n: number) => String(n).padStart(2, "0");

/** An ISO time as a `datetime-local` value in the browser's zone ("2026-11-19T09:05"), or "" if unreadable. */
export function toLocalInput(iso: string | null): string {
  if (!iso) return "";
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return "";
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** A `datetime-local` value (browser zone) as an ISO time with a zone, or null if empty or unreadable. */
export function fromLocalInput(value: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(value)) return null;
  const ms = new Date(value).getTime();
  return Number.isNaN(ms) ? null : new Date(ms).toISOString();
}

export interface EditDraft {
  start: string;
  end: string;
  note: string;
}

export function draftFor(entry: TimeEntry): EditDraft {
  return { start: toLocalInput(entry.started_at), end: toLocalInput(entry.ended_at), note: entry.note ?? "" };
}

export const NOTE_MAX = 4000;

/**
 * Check a draft and build the PATCH body: only the fields that changed (an
 * untouched time is not re-sent, so its seconds are kept). Returns the problem
 * in plain words instead when there is one. `patch` is empty when nothing changed.
 */
export function buildEntryPatch(
  entry: TimeEntry,
  draft: EditDraft,
  now: number,
): { ok: true; patch: TimeEntryPatch } | { ok: false; problem: string } {
  const original = draftFor(entry);
  const start = fromLocalInput(draft.start);
  const end = fromLocalInput(draft.end);
  if (!start) return { ok: false, problem: "Enter a start date and time." };
  if (!end) return { ok: false, problem: "Enter an end date and time." };
  const startMs = draft.start === original.start ? Date.parse(entry.started_at) : Date.parse(start);
  const endMs = draft.end === original.end && entry.ended_at ? Date.parse(entry.ended_at) : Date.parse(end);
  if (endMs < startMs) return { ok: false, problem: "The end must be after the start." };
  // One minute of slack: the inputs have minute precision.
  if (endMs > now + 60_000 || startMs > now + 60_000) return { ok: false, problem: "Times can’t be in the future." };
  if (draft.note.length > NOTE_MAX) return { ok: false, problem: `Keep the note under ${NOTE_MAX} characters.` };

  const patch: TimeEntryPatch = {};
  if (draft.start !== original.start) patch.started_at = start;
  if (draft.end !== original.end) patch.ended_at = end;
  if (draft.note !== original.note) patch.note = draft.note.trim() === "" ? null : draft.note;
  return { ok: true, patch };
}

/** Newest first, by start time. */
export function newestFirst(entries: ReadonlyArray<TimeEntry>): TimeEntry[] {
  return [...entries].sort((a, b) => Date.parse(b.started_at) - Date.parse(a.started_at));
}

/**
 * True when any entry belongs to someone other than `me` (you hold billing on
 * the project). False when `me` is unknown: then nothing can be claimed.
 */
export function hasOthers(entries: ReadonlyArray<TimeEntry>, me: string | null): boolean {
  return me !== null && entries.some((e) => e.principal_sub !== me);
}

/** "Thu 19 Nov 2026" in the browser's locale; "" if unreadable. */
export function formatDay(iso: string): string {
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return "";
  try {
    return new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short", year: "numeric" }).format(ms);
  } catch {
    return new Date(ms).toDateString();
  }
}

/** "09:05" in the browser's locale; "?" if unreadable. */
export function formatClock(iso: string): string {
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return "?";
  try {
    return new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" }).format(ms);
  } catch {
    return new Date(ms).toISOString().slice(11, 16);
  }
}
