import { useEffect, useState, useSyncExternalStore } from "react";
import { myTimerStore, type MyTimerState } from "../lib/myTimer";
import { resolveAutoRefreshMs, useAutoRefreshPreference } from "./autoRefresh";

/** The pill's own background re-read of `GET /me/timer`, unless the user turned auto-refresh off. */
const TIMER_POLL_MS = 60_000;

/** How often elapsed-time text re-renders. Minutes are the finest unit shown. */
const ELAPSED_TICK_MS = 15_000;

/** The shared timer state (`lib/myTimer.ts`). Read-only; call `myTimerStore` to act. */
export function useMyTimer(): MyTimerState {
  return useSyncExternalStore(myTimerStore.subscribe, myTimerStore.getState, myTimerStore.getState);
}

/**
 * Keep the shared timer fresh: bind it to `sub`, read it now, re-read it on
 * the dashboard auto-refresh cadence (default 60 s; "Off" stops it) while the
 * tab is visible, and when the tab becomes visible again. Mounted once, by
 * the header pill.
 *
 * It stops re-reading once time tracking is settled off: a 403 (not a
 * person; that only changes with a new sign-in) or a server without timers.
 * A 401 keeps being re-read (a token refresh can fail for a moment) unless
 * sign-in is turned off altogether (`authDisabled`), when it never changes.
 */
export function useMyTimerPolling(sub: string | null, enabled: boolean, authDisabled: boolean) {
  const { preference } = useAutoRefreshPreference();
  const ms = resolveAutoRefreshMs(preference, TIMER_POLL_MS);
  const state = useMyTimer();
  const settledOff = state.phase === "off" && (state.reason !== "no_person" || authDisabled);

  useEffect(() => {
    myTimerStore.bind(enabled ? sub : null);
    if (enabled) void myTimerStore.refresh();
  }, [sub, enabled]);

  useEffect(() => {
    if (!enabled || settledOff) return;
    const visible = () => typeof document === "undefined" || document.visibilityState !== "hidden";
    const id = ms > 0 ? setInterval(() => visible() && void myTimerStore.refresh(), ms) : undefined;
    const onVisible = () => visible() && void myTimerStore.refresh();
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      if (id !== undefined) clearInterval(id);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [enabled, settledOff, ms]);
}

/** `Date.now()`, re-read every 15 s: enough for minute-granular elapsed text. */
export function useElapsedClock(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), ELAPSED_TICK_MS);
    return () => clearInterval(id);
  }, [active]);
  return now;
}
