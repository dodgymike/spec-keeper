/** TIME-7 My time helpers: ranges, datetime-local round trip, edit validation and the PATCH body. */
import { describe, expect, it } from "vitest";
import type { TimeEntry } from "../api/timers";
import { buildEntryPatch, draftFor, fromLocalInput, hasOthers, newestFirst, parseRangeDays, rangeFor, toLocalInput } from "./timeEntries";

const entry = (over: Partial<TimeEntry> = {}): TimeEntry => ({
  id: "e1", project: "alpha", task_id: "t1", principal_sub: "me", principal_label: null,
  started_at: "2026-11-19T09:00:30Z", ended_at: "2026-11-19T10:00:45Z", source: "manual", note: null,
  locked: false, version: 2, created_at: "", updated_at: "", ...over,
});
const NOW = Date.parse("2026-11-20T12:00:00Z");

describe("ranges", () => {
  it("accepts only the offered ranges", () => {
    expect(parseRangeDays("7")).toBe(7);
    expect(parseRangeDays("366")).toBe(366);
    expect(parseRangeDays("400")).toBe(31);
    expect(parseRangeDays(null)).toBe(31);
  });
  it("ends now", () => {
    const r = rangeFor(7, NOW);
    expect(r.end.getTime()).toBe(NOW);
    expect(NOW - r.start.getTime()).toBe(7 * 86_400_000);
  });
});

describe("datetime-local", () => {
  it("round-trips to minute precision in the browser's zone, with a zone on the way out", () => {
    const local = toLocalInput("2026-11-19T09:05:00Z");
    expect(local).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/);
    expect(fromLocalInput(local)).toBe("2026-11-19T09:05:00.000Z");
  });
  it("rejects empty or malformed input", () => {
    expect(fromLocalInput("")).toBeNull();
    expect(fromLocalInput("19/11/2026 09:00")).toBeNull();
    expect(toLocalInput(null)).toBe("");
    expect(toLocalInput("nope")).toBe("");
  });
});

describe("buildEntryPatch", () => {
  it("sends nothing when nothing changed, and keeps the seconds of an untouched time", () => {
    const e = entry();
    expect(buildEntryPatch(e, draftFor(e), NOW)).toEqual({ ok: true, patch: {} });
    const out = buildEntryPatch(e, { ...draftFor(e), note: "Call with client" }, NOW);
    expect(out).toEqual({ ok: true, patch: { note: "Call with client" } });
  });

  it("sends only the time that changed", () => {
    const e = entry();
    const later = toLocalInput("2026-11-19T11:00:00Z");
    expect(buildEntryPatch(e, { ...draftFor(e), end: later }, NOW)).toEqual({ ok: true, patch: { ended_at: "2026-11-19T11:00:00.000Z" } });
  });

  it("clears a note emptied to whitespace", () => {
    const e = entry({ note: "old" });
    expect(buildEntryPatch(e, { ...draftFor(e), note: "  " }, NOW)).toEqual({ ok: true, patch: { note: null } });
  });

  it("refuses an end before the start, a future time, and missing times, in plain words", () => {
    const e = entry();
    const d = draftFor(e);
    const r1 = buildEntryPatch(e, { ...d, end: toLocalInput("2026-11-19T08:00:00Z") }, NOW);
    expect(r1).toEqual({ ok: false, problem: "The end must be after the start." });
    const r2 = buildEntryPatch(e, { ...d, end: toLocalInput("2026-11-21T08:00:00Z") }, NOW);
    expect(r2).toEqual({ ok: false, problem: "Times can’t be in the future." });
    expect(buildEntryPatch(e, { ...d, start: "" }, NOW)).toEqual({ ok: false, problem: "Enter a start date and time." });
  });
});

describe("lists", () => {
  it("sorts newest first and spots other people's rows", () => {
    const a = entry({ id: "a", started_at: "2026-11-18T09:00:00Z" });
    const b = entry({ id: "b", started_at: "2026-11-19T09:00:00Z", principal_sub: "other" });
    expect(newestFirst([a, b]).map((e) => e.id)).toEqual(["b", "a"]);
    expect(hasOthers([a], "me")).toBe(false);
    expect(hasOthers([a, b], "me")).toBe(true);
    expect(hasOthers([a, b], null)).toBe(false);
  });
});
