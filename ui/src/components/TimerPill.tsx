import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { getTask } from "../api/client";
import { stopMyTimer } from "../api/timers";
import { useElapsedClock, useMyTimer, useMyTimerPolling } from "../hooks/useMyTimer";
import { entryDurationMs, formatDuration, isCapped, myTimerStore, type MyTimerState } from "../lib/myTimer";
import "./TimerPill.css";

export interface TimerPillProps {
  /** The signed-in person's `sub`; the shared timer state is tied to it. */
  sub: string | null;
  /** Read and poll the timer at all (false while signed out: then it renders nothing). */
  enabled: boolean;
  /** Sign-in is turned off (local dev): a 401 then never changes, so it is not re-read. */
  authDisabled: boolean;
}

/**
 * The header's running-timer pill (TIME-7). Shows only when YOUR timer runs:
 * how long, which task (a link to it on its board), and Stop timer. It stops
 * through `POST /me/timer/stop`, which works in any project, including one
 * where you are now a reader or that you have left.
 *
 * Shows nothing when no timer runs, and nothing when time tracking is off for
 * the account (an agent, or a person it has not been switched on for: the 403
 * from `/me/timer`). My time explains that state; the header stays quiet.
 */
export function TimerPill({ sub, enabled, authDisabled }: TimerPillProps) {
  useMyTimerPolling(sub, enabled, authDisabled);
  const state = useMyTimer();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const running = state.phase === "ready" ? state.running : null;
  const ticking = running !== null && !isCapped(running);
  const now = useElapsedClock(ticking);
  const title = useTaskTitle(running?.project ?? null, running?.task_id ?? null);

  async function stop() {
    if (busy) return;
    const ticket = myTimerStore.ticket();
    setBusy(true);
    setMessage("");
    setError("");
    try {
      const out = await stopMyTimer();
      myTimerStore.stopped(ticket);
      setMessage(
        out.stopped ? `Timer stopped after ${formatDuration(entryDurationMs(out.stopped, Date.now()))}.` : "Timer stopped.",
      );
      // The pill is about to go: give focus to the page heading, not <body>.
      setTimeout(() => {
        if (!document.activeElement || document.activeElement === document.body) {
          (document.querySelector<HTMLElement>("main h1[tabindex]") ?? document.querySelector<HTMLElement>("main"))?.focus();
        }
      }, 0);
    } catch {
      setError("Couldn’t stop the timer. Try again.");
    } finally {
      void myTimerStore.refresh({ fresh: true });
      setBusy(false);
    }
  }

  if (!enabled) return null;
  return (
    <>
      <TimerPillView state={state} now={now} title={title} busy={busy} error={error} onStop={() => void stop()} />
      <span className="sr-only" role="status">
        {message}
      </span>
    </>
  );
}

export interface TimerPillViewProps {
  state: MyTimerState;
  now: number;
  /** The running task's title, once read; null until then (or if it can't be read). */
  title: string | null;
  busy: boolean;
  /** A failed stop, shown inside the pill (role=alert). */
  error?: string;
  onStop: () => void;
}

/** The pill's markup for a given state. Pure; exported for render tests. */
export function TimerPillView({ state, now, title, busy, error = "", onStop }: TimerPillViewProps) {
  if (state.phase !== "ready") return null;
  const tail = (label: string) => (
    <>
      <button
        type="button"
        className="timer-pill__stop"
        aria-disabled={busy || undefined}
        aria-busy={busy || undefined}
        onClick={() => {
          if (!busy) onStop();
        }}
      >
        {busy ? "Stopping…" : label}
      </button>
      {state.stale ? <span className="timer-pill__note">May be out of date</span> : null}
      {error ? (
        <span className="timer-pill__error" role="alert">
          {error}
        </span>
      ) : null}
    </>
  );

  if (state.running === null) {
    if (!state.hidden) return null;
    return (
      <div className="timer-pill" role="group" aria-label="Your timer">
        <span className="timer-pill__label">A timer is running in a project you&rsquo;ve left.</span>
        {tail("Stop timer")}
      </div>
    );
  }

  const entry = state.running;
  const capped = isCapped(entry);
  const to = `/boards/${encodeURIComponent(entry.project)}?task=${encodeURIComponent(entry.task_id)}`;
  return (
    <div className={capped ? "timer-pill timer-pill--capped" : "timer-pill"} role="group" aria-label="Your timer">
      <span className="timer-pill__label">
        {capped ? (
          "Timer stopped at the 12-hour limit"
        ) : (
          <>
            {/* Visually dropped at 480px and below (the group is named "Your timer"); still read out. */}
            <span className="timer-pill__prefix">Timer running · </span>
            {formatDuration(entryDurationMs(entry, now))}
          </>
        )}
      </span>
      <Link className="timer-pill__task" to={to}>
        {title ?? "Open task"}
      </Link>
      {tail(capped ? "Clear timer" : "Stop timer")}
    </div>
  );
}

/** The title of the running task, read once per task. Null while loading or if it can't be read. */
function useTaskTitle(project: string | null, taskId: string | null): string | null {
  const [title, setTitle] = useState<{ key: string; value: string } | null>(null);
  const key = project && taskId ? `${project}\u0000${taskId}` : null;
  useEffect(() => {
    if (!project || !taskId || !key) return;
    let cancelled = false;
    getTask(project, taskId).then(
      (task) => {
        if (!cancelled) setTitle({ key, value: task.title });
      },
      () => undefined,
    );
    return () => {
      cancelled = true;
    };
  }, [project, taskId, key]);
  return title && title.key === key ? title.value : null;
}
