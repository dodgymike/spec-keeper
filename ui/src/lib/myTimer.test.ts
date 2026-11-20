/** TIME-7 shared timer state: reducer, off reasons, what a card/modal offers, formatting, the store. */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../api/timers", async (orig) => {
  const real = await orig<typeof import("../api/timers")>();
  return { ...real, getMyTimer: vi.fn() };
});

import { TimeRequestError, getMyTimer, type TimeEntry } from "../api/timers";
import {
  entryDurationMs,
  formatDuration,
  myTimerStore,
  offReasonFor,
  sourceLabel,
  timerControlFor,
  writeFailureTurnsOff,
  timerReducer,
  type MyTimerState,
} from "./myTimer";

const entry = (over: Partial<TimeEntry> = {}): TimeEntry => ({
  id: "e1", project: "alpha", task_id: "t1", principal_sub: "me", principal_label: null,
  started_at: "2026-11-19T09:00:00Z", ended_at: null, source: "manual", note: null, locked: false,
  version: 1, created_at: "", updated_at: "", ...over,
});
const err = (status: number, kind: TimeRequestError["kind"]) => new TimeRequestError(status, "m", undefined, kind);
const ready = (over: Partial<Extract<MyTimerState, { phase: "ready" }>> = {}): MyTimerState => ({
  phase: "ready", running: null, hidden: false, stale: false, ...over,
});

describe("timerReducer", () => {
  it("loads, starts and stops", () => {
    expect(timerReducer({ phase: "idle" }, { type: "loaded", timer: { running: entry() } })).toEqual(ready({ running: entry() }));
    expect(timerReducer(ready(), { type: "loaded", timer: { running: null, hidden: true } })).toEqual(ready({ hidden: true }));
    expect(timerReducer(ready(), { type: "started", entry: entry() })).toEqual(ready({ running: entry() }));
    expect(timerReducer(ready({ running: entry() }), { type: "stopped" })).toEqual(ready());
  });

  it("goes quietly off on 403/401/404, and keeps the last state (stale) on a transient failure", () => {
    expect(timerReducer({ phase: "idle" }, { type: "failed", error: err(403, "not_person") })).toEqual({ phase: "off", reason: "not_person" });
    expect(timerReducer(ready(), { type: "failed", error: err(401, "no_person") })).toEqual({ phase: "off", reason: "no_person" });
    expect(timerReducer(ready(), { type: "failed", error: err(404, "not_found") })).toEqual({ phase: "off", reason: "unavailable" });
    expect(timerReducer(ready({ running: entry() }), { type: "failed", error: err(0, "network") })).toEqual(ready({ running: entry(), stale: true }));
    expect(timerReducer({ phase: "idle" }, { type: "failed", error: err(503, "server") })).toEqual({ phase: "idle" });
    expect(offReasonFor(new Error("x"))).toBeNull();
  });
});

describe("writeFailureTurnsOff (reviewer P3)", () => {
  it("only a not-a-person or no-person answer to a write switches timers off", () => {
    expect(writeFailureTurnsOff(err(403, "not_person"))).toBe(true);
    expect(writeFailureTurnsOff(err(401, "no_person"))).toBe(true);
    for (const k of ["not_found", "blocked", "forbidden", "conflict", "network", "server"] as const) {
      expect(writeFailureTurnsOff(err(0, k))).toBe(false);
    }
  });
});

describe("timerControlFor", () => {
  const task = (status: string, public_id = "t1") => ({ public_id, status });
  const base = { slug: "alpha", canWrite: true, variant: "card" as const };

  it("shows nothing until ready, when off, or for a reader", () => {
    expect(timerControlFor({ ...base, state: { phase: "idle" }, task: task("in_progress") })).toBeNull();
    expect(timerControlFor({ ...base, state: { phase: "off", reason: "not_person" }, task: task("in_progress") })).toBeNull();
    expect(timerControlFor({ ...base, canWrite: false, state: ready({ running: entry() }), task: task("in_progress") })).toBeNull();
  });

  it("offers Stop on the task the timer runs on, in that project only", () => {
    expect(timerControlFor({ ...base, state: ready({ running: entry() }), task: task("done") })).toEqual({ kind: "stop", entry: entry(), capped: false });
    const capped = entry({ ended_at: "2026-11-19T21:00:00Z", source: "cap" });
    expect(timerControlFor({ ...base, state: ready({ running: capped }), task: task("in_progress") })).toMatchObject({ kind: "stop", capped: true });
    expect(timerControlFor({ ...base, slug: "beta", state: ready({ running: entry() }), task: task("in_progress") })).toEqual({ kind: "start", switchFromOther: true });
  });

  it("offers Start on in-progress cards, on any open task in the modal, never on a finished task", () => {
    expect(timerControlFor({ ...base, state: ready(), task: task("in_progress") })).toEqual({ kind: "start", switchFromOther: false });
    expect(timerControlFor({ ...base, state: ready(), task: task("todo") })).toBeNull();
    expect(timerControlFor({ ...base, variant: "modal", state: ready(), task: task("todo") })).toEqual({ kind: "start", switchFromOther: false });
    for (const s of ["done", "superseded", "cancelled"]) {
      expect(timerControlFor({ ...base, variant: "modal", state: ready(), task: task(s) })).toBeNull();
    }
  });

  it("a hidden timer elsewhere makes Start a switch", () => {
    expect(timerControlFor({ ...base, state: ready({ hidden: true }), task: task("in_progress") })).toEqual({ kind: "start", switchFromOther: true });
  });
});

describe("formatting", () => {
  it("formats durations in minutes for people", () => {
    expect(formatDuration(0)).toBe("less than a minute");
    expect(formatDuration(59_999)).toBe("less than a minute");
    expect(formatDuration(12 * 60_000)).toBe("12 min");
    expect(formatDuration(65 * 60_000)).toBe("1 h 5 min");
    expect(formatDuration(3 * 3_600_000)).toBe("3 h");
    expect(formatDuration(Number.NaN)).toBe("less than a minute");
  });

  it("measures running entries to now and never goes negative", () => {
    const now = Date.parse("2026-11-19T09:30:00Z");
    expect(entryDurationMs(entry(), now)).toBe(30 * 60_000);
    expect(entryDurationMs(entry({ ended_at: "2026-11-19T08:00:00Z" }), now)).toBe(0);
    expect(entryDurationMs(entry({ started_at: "garbage" }), now)).toBe(0);
  });

  it("labels sources in plain words", () => {
    expect(sourceLabel("manual")).toBe("Timer");
    expect(sourceLabel("auto")).toBe("Started when moved to In progress");
    expect(sourceLabel("edit")).toBe("Added by hand");
    expect(sourceLabel("cap")).toBe("Stopped at the 12-hour limit");
    expect(sourceLabel("??")).toBe("Other");
  });
});

describe("myTimerStore", () => {
  afterEach(() => {
    myTimerStore.bind(null);
    vi.mocked(getMyTimer).mockReset();
  });

  it("shares one request between concurrent refreshes", async () => {
    myTimerStore.bind("me");
    vi.mocked(getMyTimer).mockResolvedValue({ running: entry() });
    await Promise.all([myTimerStore.refresh(), myTimerStore.refresh()]);
    expect(getMyTimer).toHaveBeenCalledTimes(1);
    expect(myTimerStore.getState()).toEqual(ready({ running: entry() }));
  });

  it("drops one person's timer when another signs in, including a late answer for the first", async () => {
    myTimerStore.bind("alice");
    let resolve!: (v: { running: TimeEntry }) => void;
    vi.mocked(getMyTimer).mockReturnValueOnce(new Promise((r) => (resolve = r)));
    const pending = myTimerStore.refresh();
    myTimerStore.bind("bob");
    resolve({ running: entry({ principal_sub: "alice" }) });
    await pending;
    expect(myTimerStore.getState()).toEqual({ phase: "idle" });
  });

  it("failed() only applies the off reasons", () => {
    myTimerStore.bind("me");
    const t = myTimerStore.ticket();
    myTimerStore.started(entry(), t);
    myTimerStore.failed(err(0, "network"), t);
    expect(myTimerStore.getState()).toEqual(ready({ running: entry() }));
    myTimerStore.failed(err(403, "not_person"), t);
    expect(myTimerStore.getState()).toEqual({ phase: "off", reason: "not_person" });
  });

  it("a read sent before a stop never undoes it (reviewer P1)", async () => {
    myTimerStore.bind("me");
    let resolveOld!: (v: { running: TimeEntry }) => void;
    vi.mocked(getMyTimer)
      .mockReturnValueOnce(new Promise((r) => (resolveOld = r)))
      .mockResolvedValueOnce({ running: null });
    const old = myTimerStore.refresh();
    myTimerStore.stopped(myTimerStore.ticket());
    const fresh = myTimerStore.refresh();
    resolveOld({ running: entry() });
    await Promise.all([old, fresh]);
    expect(getMyTimer).toHaveBeenCalledTimes(2);
    expect(myTimerStore.getState()).toEqual(ready());
  });

  it("refresh({ fresh: true }) never joins a read already in flight, and makes its answer stale", async () => {
    myTimerStore.bind("me");
    let resolveOld!: (v: { running: TimeEntry | null }) => void;
    vi.mocked(getMyTimer)
      .mockReturnValueOnce(new Promise((r) => (resolveOld = r)))
      .mockResolvedValueOnce({ running: entry({ id: "after-move" }) });
    const old = myTimerStore.refresh();
    const fresh = myTimerStore.refresh({ fresh: true });
    await fresh;
    resolveOld({ running: null });
    await old;
    expect(getMyTimer).toHaveBeenCalledTimes(2);
    expect(myTimerStore.getState()).toEqual(ready({ running: entry({ id: "after-move" }) }));
  });

  it("a start that lands after the person changed is dropped (security P2)", () => {
    myTimerStore.bind("alice");
    const ticket = myTimerStore.ticket();
    myTimerStore.bind(null);
    myTimerStore.started(entry({ principal_sub: "alice" }), ticket);
    expect(myTimerStore.getState()).toEqual({ phase: "idle" });
    myTimerStore.bind("bob");
    myTimerStore.started(entry({ principal_sub: "alice" }), ticket);
    myTimerStore.stopped(ticket);
    expect(myTimerStore.getState()).toEqual({ phase: "idle" });
  });
});
