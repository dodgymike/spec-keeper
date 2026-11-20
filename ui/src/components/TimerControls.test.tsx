/**
 * TIME-7 render tests (SSR, no jsdom): the header pill in each timer state,
 * the card/modal timer control, and the board card's actions row with it.
 * They assert copy, names, links and CSP-cleanliness (no inline styles).
 */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import type { TimeEntry } from "../api/timers";
import type { MyTimerState } from "../lib/myTimer";
import { CardActions, refreshMyTimer } from "../pages/BoardsPage";
import { myTimerStore } from "../lib/myTimer";
import { vi } from "vitest";
import { TimeRequestError } from "../api/timers";
import { TimerButton, startFailureCopy } from "./TimerButton";
import { TimerPillView } from "./TimerPill";

const NOW = Date.parse("2026-11-19T10:05:00Z");
const entry = (over: Partial<TimeEntry> = {}): TimeEntry => ({
  id: "e1", project: "alpha beta", task_id: "t/1", principal_sub: "me", principal_label: null,
  started_at: "2026-11-19T09:00:00Z", ended_at: null, source: "manual", note: null, locked: false,
  version: 1, created_at: "", updated_at: "", ...over,
});
const ready = (over: Partial<Extract<MyTimerState, { phase: "ready" }>> = {}): MyTimerState => ({
  phase: "ready", running: null, hidden: false, stale: false, ...over,
});

function pill(state: MyTimerState, title: string | null = "Draw the logo", error = "") {
  return renderToStaticMarkup(
    <MemoryRouter>
      <TimerPillView state={state} now={NOW} title={title} busy={false} error={error} onStop={() => {}} />
    </MemoryRouter>,
  );
}

describe("TimerPillView", () => {
  it("renders nothing until a timer runs, and nothing when time tracking is off", () => {
    expect(pill({ phase: "idle" })).toBe("");
    expect(pill({ phase: "off", reason: "not_person" })).toBe("");
    expect(pill({ phase: "off", reason: "no_person" })).toBe("");
    expect(pill(ready())).toBe("");
  });

  it("shows elapsed time, links to the task on its board, and offers Stop timer", () => {
    const html = pill(ready({ running: entry() }));
    expect(html).toContain('role="group"');
    expect(html).toContain('aria-label="Your timer"');
    expect(html).toContain('<span class="timer-pill__prefix">Timer running · </span>1 h 5 min');
    expect(html).toContain('href="/boards/alpha%20beta?task=t%2F1"');
    expect(html).toContain(">Draw the logo</a>");
    expect(html).toMatch(/<button[^>]*>Stop timer<\/button>/);
    expect(html).not.toContain("style=");
  });

  it("falls back to 'Open task' before the title is read", () => {
    expect(pill(ready({ running: entry() }), null)).toContain(">Open task</a>");
  });

  it("says the 12-hour limit plainly and offers Clear timer", () => {
    const html = pill(ready({ running: entry({ ended_at: "2026-11-19T21:00:00Z", source: "cap" }) }));
    expect(html).toContain("Timer stopped at the 12-hour limit");
    expect(html).toContain("timer-pill--capped");
    expect(html).toMatch(/<button[^>]*>Clear timer<\/button>/);
  });

  it("a hidden timer names no project or task, and can still be stopped", () => {
    const html = pill(ready({ hidden: true }));
    expect(html).toContain("A timer is running in a project you’ve left.");
    expect(html).not.toContain("href=");
    expect(html).toMatch(/<button[^>]*>Stop timer<\/button>/);
  });
});

describe("TimerButton", () => {
  const task = { public_id: "t1", title: "Draw the logo" };
  const render = (control: Parameters<typeof TimerButton>[0]["control"], variant: "card" | "modal" = "card", labelledBy?: string) =>
    renderToStaticMarkup(
      <TimerButton slug="alpha" task={task} control={control} variant={variant} labelledBy={labelledBy} onMessage={variant === "card" ? () => {} : undefined} />,
    );

  it("Start timer, named with the card's key", () => {
    const html = render({ kind: "start", switchFromOther: false }, "card", "key-1");
    expect(html).toMatch(/<button[^>]*aria-labelledby="[^"]+ key-1"[^>]*>Start timer<\/button>/);
    expect(html).not.toContain("aria-describedby");
  });

  it("Switch timer here explains itself: screen-reader text on a card, visible in the modal", () => {
    const card = render({ kind: "start", switchFromOther: true });
    expect(card).toContain(">Switch timer here</button>");
    expect(card).toMatch(/<span id="[^"]+" class="sr-only">This stops the timer on your other task\.<\/span>/);
    expect(card).toContain("aria-describedby=");
    const modal = render({ kind: "start", switchFromOther: true }, "modal");
    expect(modal).toContain('class="timer-control__hint"');
  });

  it("Stop timer shows the running state as text; the modal has its own status line", () => {
    const html = render({ kind: "stop", entry: entry({ started_at: new Date(Date.now() - 12 * 60_000).toISOString() }), capped: false }, "modal");
    expect(html).toMatch(/Timer running · 1[12] min/);
    expect(html).toContain(">Stop timer</button>");
    expect(html).toContain('role="status"');
    expect(html).not.toContain("style=");
  });

  it("a capped timer reads as stopped at the limit with Clear timer", () => {
    const html = render({ kind: "stop", entry: entry({ ended_at: "2026-11-19T21:00:00Z" }), capped: true });
    expect(html).toContain("Timer stopped at the 12-hour limit");
    expect(html).toContain(">Clear timer</button>");
  });
});

describe("CardActions with a timer", () => {
  const base = { labelId: "k", busy: false, open: false, onToggle: () => {}, onPick: () => {} };

  it("renders nothing for a read-only card with no timer control", () => {
    expect(renderToStaticMarkup(<CardActions {...base} targets={[]} timer={null} />)).toBe("");
  });

  it("puts the timer in the actions row, before Move to…", () => {
    const html = renderToStaticMarkup(
      <CardActions {...base} targets={["blocked"]} timer={<span className="timer-control">T</span>} />,
    );
    expect(html.indexOf("timer-control")).toBeGreaterThan(-1);
    expect(html.indexOf("timer-control")).toBeLessThan(html.indexOf("Move to…"));
  });
});

describe("pill errors and staleness (ui-reviewer B2, S4)", () => {
  it("a failed stop is visible inside the pill, as an alert", () => {
    const html = pill(ready({ running: entry() }), "Draw the logo", "Couldn’t stop the timer. Try again.");
    expect(html).toMatch(/<span class="timer-pill__error" role="alert">Couldn’t stop the timer\. Try again\.<\/span>/);
  });
  it("says when what it shows may be out of date", () => {
    expect(pill(ready({ running: entry(), stale: true }))).toContain("May be out of date");
    expect(pill(ready({ running: entry() }))).not.toContain("May be out of date");
  });
  it("busy is aria-disabled, never disabled (focus stays on the button)", () => {
    const html = renderToStaticMarkup(
      <MemoryRouter>
        <TimerPillView state={ready({ running: entry() })} now={NOW} title="x" busy onStop={() => {}} />
      </MemoryRouter>,
    );
    expect(html).toContain('aria-disabled="true"');
    expect(html).not.toMatch(/ disabled=""/);
    expect(html).toContain(">Stopping…</button>");
  });
});

describe("start failure copy", () => {
  const e = (status: number, kind: TimeRequestError["kind"]) => new TimeRequestError(status, "m", undefined, kind);
  it("maps each failure to plain words", () => {
    expect(startFailureCopy(e(409, "timer_running")).text).toContain("Choose Switch timer here");
    expect(startFailureCopy(e(409, "conflict")).text).toBe("Can’t start a timer on this task. It may be finished, or too many people are already timing it.");
    expect(startFailureCopy(e(403, "forbidden")).text).toBe("You can’t track time on this project.");
    expect(startFailureCopy(e(403, "not_person")).text).toBe("Time tracking isn’t on for your account yet. See My time.");
    expect(startFailureCopy(e(0, "network"))).toEqual({ text: "Couldn’t start the timer. Check your connection and try again.", urgent: true });
  });
});

describe("refreshMyTimer (027b57a5, TIME-5)", () => {
  it("reads once per call, fresh after a move, and not at all once settled off", () => {
    const spy = vi.spyOn(myTimerStore, "refresh").mockResolvedValue();
    const state = vi.spyOn(myTimerStore, "getState");
    try {
      state.mockReturnValue(ready());
      refreshMyTimer();
      expect(spy).toHaveBeenLastCalledWith({ fresh: false });
      refreshMyTimer(true);
      expect(spy).toHaveBeenLastCalledWith({ fresh: true });
      state.mockReturnValue({ phase: "off", reason: "not_person" });
      refreshMyTimer(true);
      state.mockReturnValue({ phase: "off", reason: "no_person" });
      refreshMyTimer();
      expect(spy).toHaveBeenCalledTimes(3);
    } finally {
      spy.mockRestore();
      state.mockRestore();
    }
  });
});
