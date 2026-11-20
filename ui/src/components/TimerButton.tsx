import { useId, useRef, useState } from "react";
import { isTimeError, startTimer, stopEntry } from "../api/timers";
import { useElapsedClock } from "../hooks/useMyTimer";
import { entryDurationMs, formatDuration, myTimerStore, writeFailureTurnsOff, type TimerControl } from "../lib/myTimer";
import "./TimerButton.css";

export interface TimerButtonProps {
  slug: string;
  task: { public_id: string; title: string };
  /** From `timerControlFor`; the caller renders nothing when it is null. */
  control: TimerControl;
  /** "card": compact, for a board card's actions row. "modal": with a visible hint. */
  variant: "card" | "modal";
  /** Element id of the card's key text, so each card's button has a distinct name. */
  labelledBy?: string;
  /** Where results are announced. Without it the control shows its own status line. */
  onMessage?: (text: string, urgent: boolean) => void;
}

/** The copy for a failed start. Pure; exported for tests. */
export function startFailureCopy(error: unknown): { text: string; urgent: boolean } {
  if (isTimeError(error, "timer_running")) {
    return { text: "Your timer is running on another task. Choose Switch timer here to move it.", urgent: false };
  }
  if (isTimeError(error, "conflict")) {
    return { text: "Can’t start a timer on this task. It may be finished, or too many people are already timing it.", urgent: false };
  }
  if (isTimeError(error, "not_found", "forbidden")) return { text: "You can’t track time on this project.", urgent: false };
  if (isTimeError(error, "not_person", "no_person")) {
    return { text: "Time tracking isn’t on for your account yet. See My time.", urgent: false };
  }
  return { text: "Couldn’t start the timer. Check your connection and try again.", urgent: true };
}

/**
 * Start, switch or stop YOUR timer on one task (TIME-7). Text only: no icons,
 * no inline styles (CSP). The server decides everything; this only offers
 * what `timerControlFor` says the caller can act on.
 *
 * - Start: `POST .../timer`. "Switch timer here" when your timer runs on
 *   another task, which stops that one and starts this one in one step.
 * - Stop: `POST .../time-entries/<id>/stop` for exactly the entry shown, so it
 *   can never stop a timer started somewhere else in the meantime.
 *
 * Focus: the button keeps its place in the markup in every state and is never
 * `disabled` (that would drop focus); while busy it is `aria-disabled` and
 * ignores clicks. If the control goes away after a stop (a card that is no
 * longer offered Start), focus moves to the card's Move to… button, or its
 * open button, or the dialog's Close.
 */
export function TimerButton({ slug, task, control, variant, labelledBy, onMessage }: TimerButtonProps) {
  const buttonId = useId();
  const hintId = useId();
  const buttonRef = useRef<HTMLButtonElement>(null);
  const [busy, setBusy] = useState(false);
  const [ownMessage, setOwnMessage] = useState("");
  const stopping = control.kind === "stop";
  const capped = stopping && control.capped;
  const now = useElapsedClock(stopping && !capped);

  const say = (text: string, urgent = false) => {
    if (onMessage) onMessage(`${task.title}: ${text}`, urgent);
    else setOwnMessage(text);
  };

  async function start(switchFromOther: boolean) {
    const ticket = myTimerStore.ticket();
    setBusy(true);
    try {
      const entry = await startTimer(slug, task.public_id, switchFromOther);
      myTimerStore.started(entry, ticket);
      say(switchFromOther ? "Timer moved to this task." : "Timer started.");
    } catch (error) {
      if (writeFailureTurnsOff(error)) myTimerStore.failed(error, ticket);
      const copy = startFailureCopy(error);
      say(copy.text, copy.urgent);
      void myTimerStore.refresh({ fresh: true });
    } finally {
      setBusy(false);
    }
  }

  async function stop(entryId: string) {
    const ticket = myTimerStore.ticket();
    const home = buttonRef.current?.closest("li, dialog") ?? null;
    setBusy(true);
    try {
      const entry = await stopEntry(slug, entryId);
      myTimerStore.stopped(ticket);
      say(`Timer stopped after ${formatDuration(entryDurationMs(entry, Date.now()))}.`);
    } catch (error) {
      if (isTimeError(error, "not_found")) say("That timer had already stopped.");
      else say("Couldn’t stop the timer. Try again, or use Stop timer at the top of the page.", true);
    } finally {
      // Re-read either way: a stop elsewhere, or a switch, may have changed it.
      void myTimerStore.refresh({ fresh: true });
      setBusy(false);
      setTimeout(() => refocus(home), 0);
    }
  }

  const label = busy
    ? stopping
      ? "Stopping…"
      : "Starting…"
    : stopping
      ? capped
        ? "Clear timer"
        : "Stop timer"
      : control.switchFromOther
        ? "Switch timer here"
        : "Start timer";
  const showHint = !stopping && control.switchFromOther;

  return (
    <span className={`timer-control timer-control--${variant}${stopping ? " timer-control--running" : ""}`}>
      {stopping ? (
        <span className="timer-control__state">
          {capped ? "Timer stopped at the 12-hour limit" : `Timer running · ${formatDuration(entryDurationMs(control.entry, now))}`}
        </span>
      ) : null}
      <button
        ref={buttonRef}
        type="button"
        id={buttonId}
        className="timer-control__button"
        aria-labelledby={labelledBy ? `${buttonId} ${labelledBy}` : undefined}
        aria-describedby={showHint ? hintId : undefined}
        aria-disabled={busy || undefined}
        aria-busy={busy || undefined}
        onClick={() => {
          if (busy) return;
          if (control.kind === "stop") void stop(control.entry.id);
          else void start(control.switchFromOther);
        }}
      >
        {label}
      </button>
      {showHint ? (
        <span id={hintId} className={variant === "modal" ? "timer-control__hint" : "sr-only"}>
          This stops the timer on your other task.
        </span>
      ) : null}
      {onMessage ? null : (
        <span className="timer-control__status" role="status">
          {ownMessage}
        </span>
      )}
    </span>
  );
}

/** After the control unmounted, put focus somewhere sensible inside its card or dialog. */
function refocus(home: Element | null) {
  if (!home || !home.isConnected) return;
  const active = document.activeElement;
  if (active && active !== document.body) return;
  const target =
    home.querySelector<HTMLElement>(".timer-control__button") ??
    home.querySelector<HTMLElement>(".board-card__move") ??
    home.querySelector<HTMLElement>("[data-task-open]") ??
    home.querySelector<HTMLElement>(".task-detail__close");
  target?.focus();
}
