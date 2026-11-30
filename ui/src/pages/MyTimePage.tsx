/**
 * My time (TIME-7): `/time?project=<slug>&days=<7|31|90|366>`.
 *
 * Lists your time entries on one project, newest first, and lets you stop a
 * running one, edit a finished one's times and note, or delete it. Every edit
 * and delete sends `If-Match` from the version shown; a 412 reloads the list
 * and asks you to make the change again (never retried).
 *
 * Whose time (human decision d604a933): without billing on the project the
 * server returns only your own entries. With billing it returns everyone's,
 * so a Person column and an "Only mine" filter appear. The UI never decides
 * this itself; it shows what the server sent.
 *
 * Who sees what (TIME-4): only a person (`spec-humans`) tracks time. The page
 * reads `GET /me/timer` first. A 403 there means the account is not marked as
 * a person yet, which today is every human until the backfill runs, so the
 * page explains that calmly and makes no project calls (they would answer
 * with a misleading "not found").
 *
 * Projects you have left: the per-project list needs membership, so their
 * entries cannot be shown until `GET /me/time-entries` exists (follow-up
 * 2b70ccec). `TimeSource` is the hook for it.
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { listProjects, listTasks } from "../api/client";
import {
  deleteTimeEntry,
  isTimeError,
  listTimeEntries,
  patchTimeEntry,
  stopEntry,
  type TimeEntry,
} from "../api/timers";
import type { Project } from "../api/types";
import { useAuth } from "../auth/AuthContext";
import { Badge } from "../components/Badge";
import { Card } from "../components/Card";
import { useElapsedClock, useMyTimer } from "../hooks/useMyTimer";
import { entryDurationMs, formatDuration, myTimerStore, sourceLabel, type TimerOffReason } from "../lib/myTimer";
import {
  NOTE_MAX,
  RANGE_DAYS,
  buildEntryPatch,
  draftFor,
  formatClock,
  formatDay,
  hasOthers,
  newestFirst,
  parseRangeDays,
  rangeFor,
  rangeLabel,
  type EditDraft,
} from "../lib/timeEntries";
import "./MyTimePage.css";

/** Where entries come from. 2b70ccec adds `{ kind: "all-mine" }` (GET /me/time-entries). */
export type TimeSource = { kind: "project"; slug: string };

const TASK_FETCH_LIMIT = 1000;

export function MyTimePage() {
  const timer = useMyTimer();
  const headingRef = useRef<HTMLHeadingElement>(null);

  // Re-check on arrival: a person whose account was just switched on should
  // not need to wait for the header's poll.
  useEffect(() => {
    void myTimerStore.refresh();
  }, []);

  return (
    <section className="my-time">
      <h1 className="my-time__title" tabIndex={-1} ref={headingRef}>
        My time
      </h1>
      {timer.phase === "idle" && <p className="my-time__muted">Loading…</p>}
      {timer.phase === "off" && <TimeOffNotice reason={timer.reason} />}
      {timer.phase === "ready" && <MyTimeBrowser headingRef={headingRef} />}
    </section>
  );
}

/** Why time tracking is unavailable, in calm words. Exported for render tests. */
export function TimeOffNotice({ reason }: { reason: TimerOffReason }) {
  if (reason === "not_person") {
    return (
      <Card className="my-time__notice">
        <h2 className="my-time__notice-title">Time tracking isn&rsquo;t on for your account yet</h2>
        <p>An administrator switches time tracking on for each person. Everything else in the dashboard works as normal.</p>
        <p className="my-time__muted">
          When it&rsquo;s on, sign out and sign back in. Your timer and your time will then show here.
        </p>
      </Card>
    );
  }
  if (reason === "no_person") {
    return (
      <Card className="my-time__notice">
        <h2 className="my-time__notice-title">Sign in to track time</h2>
        <p>This dashboard isn&rsquo;t signed in, so there&rsquo;s no time to show.</p>
      </Card>
    );
  }
  return (
    <Card className="my-time__notice">
      <h2 className="my-time__notice-title">Time tracking isn&rsquo;t available here</h2>
      <p>This server doesn&rsquo;t offer time tracking.</p>
    </Card>
  );
}

type ListState =
  | { status: "loading" }
  | { status: "error"; notMember: boolean; forbidden: boolean }
  | { status: "ready"; entries: TimeEntry[]; truncated: boolean; titles: Map<string, string> };

function MyTimeBrowser({ headingRef }: { headingRef: React.RefObject<HTMLHeadingElement> }) {
  const { user } = useAuth();
  const me = user?.sub ?? null;
  const [searchParams, setSearchParams] = useSearchParams();
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [projectsFailed, setProjectsFailed] = useState(false);
  const [list, setList] = useState<ListState>({ status: "loading" });
  const [reload, setReload] = useState(0);
  const [onlyMine, setOnlyMine] = useState(false);
  const [message, setMessage] = useState("");
  const projectId = useId();
  const rangeId = useId();
  const showId = useId();
  const listHeadingRef = useRef<HTMLHeadingElement>(null);

  const days = parseRangeDays(searchParams.get("days"));
  const requested = searchParams.get("project");

  useEffect(() => {
    let cancelled = false;
    listProjects().then(
      (all) => {
        if (!cancelled) setProjects([...all].sort((a, b) => a.name.localeCompare(b.name)));
      },
      () => {
        if (!cancelled) setProjectsFailed(true);
      },
    );
    return () => {
      cancelled = true;
    };
  }, []);

  const slug = requested ?? projects?.[0]?.slug ?? null;
  const source: TimeSource | null = slug ? { kind: "project", slug } : null;

  const setParam = (key: string, value: string) =>
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set(key, value);
        return next;
      },
      { replace: true },
    );

  useEffect(() => {
    if (!source) return;
    let cancelled = false;
    const ticket = myTimerStore.ticket();
    setList({ status: "loading" });
    const range = rangeFor(days, Date.now());
    Promise.all([
      listTimeEntries(source.slug, range),
      listTasks(source.slug, { limit: TASK_FETCH_LIMIT }).catch(() => []),
    ]).then(
      ([result, tasks]) => {
        if (cancelled) return;
        setList({
          status: "ready",
          entries: newestFirst(result.entries),
          truncated: result.truncated,
          titles: new Map(tasks.map((t) => [t.public_id, t.title])),
        });
      },
      (error: unknown) => {
        if (cancelled) return;
        if (isTimeError(error, "not_person", "no_person")) {
          myTimerStore.failed(error, ticket);
          return;
        }
        setList({ status: "error", notMember: isTimeError(error, "not_found"), forbidden: isTimeError(error, "forbidden") });
      },
    );
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [source?.slug, days, reload]);

  const refresh = useCallback(() => setReload((r) => r + 1), []);

  const entries = list.status === "ready" ? list.entries : [];
  // `me` is null only without a signed-in person (auth off with a dev token):
  // then whose rows are whose is unknown, so name every row and claim nothing.
  const others = hasOthers(entries, me);
  const showPeople = others || me === null;
  const shown = others && onlyMine ? entries.filter((e) => e.principal_sub === me) : entries;
  const anyRunning = shown.some((e) => e.ended_at === null);
  const now = useElapsedClock(anyRunning);
  const total = useMemo(() => shown.reduce((sum, e) => sum + entryDurationMs(e, now), 0), [shown, now]);

  const replaceEntry = (next: TimeEntry) =>
    setList((prev) =>
      prev.status === "ready" ? { ...prev, entries: prev.entries.map((e) => (e.id === next.id ? next : e)) } : prev,
    );
  const dropEntry = (id: string) =>
    setList((prev) => (prev.status === "ready" ? { ...prev, entries: prev.entries.filter((e) => e.id !== id) } : prev));

  return (
    <>
      <p className="my-time__intro">
        Your timer starts when you move a task to In progress and stops when the task leaves In progress. You can
        also start or stop it on the task&rsquo;s board. Agent board moves never start timers, by design; agent
        time is shown on each project&rsquo;s Reports page and its agent runs page.
      </p>

      <div className="my-time__filters">
        <div className="my-time__field">
          <label htmlFor={projectId}>Project</label>
          <select
            id={projectId}
            value={slug ?? ""}
            disabled={!projects || projects.length === 0}
            onChange={(event) => setParam("project", event.currentTarget.value)}
          >
            {requested && projects && !projects.some((p) => p.slug === requested) && (
              <option value={requested}>{requested}</option>
            )}
            {(projects ?? []).map((p) => (
              <option key={p.slug} value={p.slug}>
                {p.name}
              </option>
            ))}
          </select>
        </div>
        <div className="my-time__field">
          <label htmlFor={rangeId}>Period</label>
          <select id={rangeId} value={days} onChange={(event) => setParam("days", event.currentTarget.value)}>
            {RANGE_DAYS.map((d) => (
              <option key={d} value={d}>
                {rangeLabel(d)}
              </option>
            ))}
          </select>
        </div>
        {others && (
          <div className="my-time__field">
            <label htmlFor={showId}>Show</label>
            <select id={showId} value={onlyMine ? "mine" : "all"} onChange={(e) => setOnlyMine(e.currentTarget.value === "mine")}>
              <option value="all">Everyone</option>
              <option value="mine">Only mine</option>
            </select>
          </div>
        )}
        <button type="button" className="my-time__button" onClick={refresh} disabled={!source}>
          Refresh
        </button>
      </div>

      <p className="sr-only" role="status" aria-live="polite">
        {message}
      </p>
      <p className="my-time__message" aria-hidden="true">
        {message}
      </p>

      {projectsFailed && !source && <p className="my-time__muted">Couldn&rsquo;t load your projects. Try again later.</p>}
      {projects && projects.length === 0 && <p className="my-time__muted">You aren&rsquo;t in any projects yet.</p>}

      {source && list.status === "loading" && <p className="my-time__muted">Loading your time…</p>}
      {source && list.status === "error" && (
        <Card className="my-time__notice">
          <p>
            {list.notMember
              ? "You aren’t a member of this project, so there’s no time of yours to show here."
              : list.forbidden
                ? "You can’t see time on this project."
                : "Couldn’t load your time."}
          </p>
          {!list.notMember && !list.forbidden && (
            <button type="button" className="my-time__button" onClick={refresh}>
              Try again
            </button>
          )}
        </Card>
      )}

      {source && list.status === "ready" && (
        <>
          {others && (
            <p className="my-time__muted">
              You handle billing on this project, so you can see everyone&rsquo;s time here, and change it if you have
              write access.
            </p>
          )}
          <h2 className="my-time__list-title" tabIndex={-1} ref={listHeadingRef}>
            {shown.length === 0
              ? "No time in this period"
              : `${formatDuration(total)} in ${list.truncated ? "the first " : ""}${shown.length} ${shown.length === 1 ? "entry" : "entries"}`}
          </h2>
          {list.truncated && (
            <p className="my-time__muted">
              This period has more entries than can be shown at once, so the most recent ones may be missing. Pick a
              shorter period to see them.
            </p>
          )}
          {shown.length > 0 && (
            <ol className="my-time__list">
              {shown.map((entry) => (
                <EntryItem
                  key={entry.id}
                  slug={source.slug}
                  entry={entry}
                  title={list.titles.get(entry.task_id) ?? null}
                  person={showPeople ? (me !== null && entry.principal_sub === me ? "you" : entry.principal_label || "someone else") : null}
                  mine={me !== null && entry.principal_sub === me}
                  now={now}
                  onSaved={(next, text) => {
                    replaceEntry(next);
                    setMessage(text);
                  }}
                  onDeleted={(id) => {
                    dropEntry(id);
                    setMessage("Entry deleted.");
                    void myTimerStore.refresh();
                    (listHeadingRef.current ?? headingRef.current)?.focus();
                  }}
                  onReload={(text) => {
                    setMessage(text);
                    refresh();
                    // The list reloads under the control that had focus: keep focus on the page.
                    setTimeout(() => {
                      if (!document.activeElement || document.activeElement === document.body) {
                        (listHeadingRef.current ?? headingRef.current)?.focus();
                      }
                    }, 0);
                  }}
                />
              ))}
            </ol>
          )}
        </>
      )}

      <p className="my-time__muted my-time__left-note">
        Time from projects you&rsquo;ve left isn&rsquo;t shown here yet. It is still saved.
      </p>
    </>
  );
}

/**
 * What a failed write on an entry means for the person. Pure; exported for
 * tests. `reload` reloads the list with that message (a 412 is never retried);
 * `problem` is shown on the entry.
 */
export function entryFailure(
  error: unknown,
  verb: "save" | "delete" | "stop",
  mine: boolean,
): { reload: string } | { problem: string } {
  if (isTimeError(error, "stale")) {
    return { reload: "This entry was changed somewhere else, so the list has been reloaded. Make your change again." };
  }
  if (!mine && isTimeError(error, "not_found", "forbidden")) {
    // Seeing other people's time needs billing; changing it needs billing AND write access.
    return { problem: "You can see this person’s time but not change it." };
  }
  if (isTimeError(error, "not_found")) return { reload: "This entry no longer exists. The list has been reloaded." };
  if (isTimeError(error, "forbidden")) return { problem: "You can’t change time on this project." };
  if (isTimeError(error, "conflict")) {
    return {
      problem:
        verb === "stop"
          ? "This timer can’t be stopped here."
          : "This entry can’t be changed. It may have been invoiced, or it is still running.",
    };
  }
  if (isTimeError(error, "invalid")) {
    return { problem: "Those times weren’t accepted. Check that the end is after the start and neither is in the future." };
  }
  return { problem: `Couldn’t ${verb} this entry. Check your connection and try again.` };
}

export interface EntryItemProps {
  slug: string;
  entry: TimeEntry;
  /** The task's title, or null if it can't be read (deleted, or not loaded). */
  title: string | null;
  /** "you" / a name when the list shows several people; null for your own list. */
  person: string | null;
  mine: boolean;
  now: number;
  onSaved: (next: TimeEntry, message: string) => void;
  onDeleted: (id: string) => void;
  onReload: (message: string) => void;
  /** Initial mode; for render tests only. */
  initialMode?: "view" | "edit" | "confirm-delete";
}

/** One entry: its facts, and Stop / Edit / Delete as allowed. Exported for render tests. */
export function EntryItem({
  slug,
  entry,
  title,
  person,
  mine,
  now,
  onSaved,
  onDeleted,
  onReload,
  initialMode = "view",
}: EntryItemProps) {
  const [mode, setMode] = useState<"view" | "edit" | "confirm-delete">(initialMode);
  const [draft, setDraft] = useState<EditDraft>(() => draftFor(entry));
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  const editRef = useRef<HTMLButtonElement>(null);
  const firstFieldRef = useRef<HTMLInputElement>(null);
  const keepRef = useRef<HTMLButtonElement>(null);
  const ids = {
    start: useId(),
    end: useId(),
    note: useId(),
    problem: useId(),
    title: useId(),
    edit: useId(),
    del: useId(),
    confirm: useId(),
  };
  const running = entry.ended_at === null;
  const taskText = title ?? "Task not available";
  const taskLink = `/boards/${encodeURIComponent(slug)}?task=${encodeURIComponent(entry.task_id)}`;

  useEffect(() => {
    if (mode === "edit") firstFieldRef.current?.focus();
    if (mode === "confirm-delete") keepRef.current?.focus();
  }, [mode]);

  const backToView = () => {
    setMode("view");
    setProblem("");
    // Focus returns to Edit after the row re-renders.
    setTimeout(() => editRef.current?.focus(), 0);
  };

  function failure(error: unknown, verb: "save" | "delete" | "stop") {
    const out = entryFailure(error, verb, mine);
    if ("reload" in out) onReload(out.reload);
    else setProblem(out.problem);
  }

  async function save() {
    if (busy) return;
    const built = buildEntryPatch(entry, draft, Date.now());
    if (!built.ok) {
      setProblem(built.problem);
      return;
    }
    if (Object.keys(built.patch).length === 0) {
      backToView();
      return;
    }
    setBusy(true);
    setProblem("");
    try {
      const next = await patchTimeEntry(slug, entry, built.patch);
      onSaved(next, "Saved.");
      setDraft(draftFor(next));
      backToView();
    } catch (error) {
      failure(error, "save");
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    if (busy) return;
    setBusy(true);
    setProblem("");
    try {
      await deleteTimeEntry(slug, entry);
      onDeleted(entry.id);
    } catch (error) {
      failure(error, "delete");
      setBusy(false);
    }
  }

  async function stop() {
    if (busy) return;
    const ticket = myTimerStore.ticket();
    setBusy(true);
    setProblem("");
    try {
      const next = await stopEntry(slug, entry.id);
      onSaved(next, `Timer stopped after ${formatDuration(entryDurationMs(next, Date.now()))}.`);
      myTimerStore.stopped(ticket);
      // The row now offers Edit; Stop timer is gone, so put focus there.
      setTimeout(() => editRef.current?.focus(), 0);
    } catch (error) {
      failure(error, "stop");
    } finally {
      void myTimerStore.refresh({ fresh: true });
      setBusy(false);
    }
  }

  return (
    <li className="my-time__entry" aria-labelledby={ids.title} aria-busy={busy}>
      <div className="my-time__entry-main">
        <p className="my-time__entry-task" id={ids.title}>
          {title ? <Link to={taskLink}>{taskText}</Link> : taskText}
        </p>
        <p className="my-time__entry-when">
          {formatDay(entry.started_at)}, {formatClock(entry.started_at)} – {running ? "now" : formatClock(entry.ended_at!)}
          <span className="my-time__entry-duration"> · {formatDuration(entryDurationMs(entry, now))}</span>
        </p>
        <p className="my-time__entry-meta">
          {running ? <Badge label="Running" status="in_progress" /> : <span>{sourceLabel(entry.source)}</span>}
          {entry.locked && <Badge label="Invoiced" />}
          {person !== null && <span className="my-time__entry-person">By {person}</span>}
        </p>
        {entry.note && mode !== "edit" && <p className="my-time__entry-note">{entry.note}</p>}
      </div>

      {mode === "view" && !entry.locked && (
        <div className="my-time__entry-actions">
          {running ? (
            mine && (
              <button
                type="button"
                ref={editRef}
                className="my-time__button"
                aria-disabled={busy || undefined}
                onClick={() => void stop()}
              >
                {busy ? "Stopping…" : "Stop timer"}
              </button>
            )
          ) : (
            <>
              <button
                type="button"
                ref={editRef}
                id={ids.edit}
                className="my-time__button"
                aria-labelledby={`${ids.edit} ${ids.title}`}
                aria-disabled={busy || undefined}
                onClick={() => {
                  if (busy) return;
                  setDraft(draftFor(entry));
                  setProblem("");
                  setMode("edit");
                }}
              >
                Edit
              </button>
              <button
                type="button"
                id={ids.del}
                className="my-time__button"
                aria-labelledby={`${ids.del} ${ids.title}`}
                aria-disabled={busy || undefined}
                onClick={() => {
                  if (busy) return;
                  setProblem("");
                  setMode("confirm-delete");
                }}
              >
                Delete
              </button>
            </>
          )}
        </div>
      )}

      {mode === "edit" && (
        <form
          className="my-time__edit"
          aria-labelledby={ids.title}
          onSubmit={(event) => {
            event.preventDefault();
            void save();
          }}
          onKeyDown={(event) => {
            if (event.key === "Escape" && !busy) {
              event.stopPropagation();
              backToView();
            }
          }}
        >
          <div className="my-time__field">
            <label htmlFor={ids.start}>Start</label>
            <input
              ref={firstFieldRef}
              id={ids.start}
              type="datetime-local"
              step={60}
              required
              value={draft.start}
              aria-describedby={problem ? ids.problem : undefined}
              onChange={(e) => setDraft({ ...draft, start: e.currentTarget.value })}
            />
          </div>
          <div className="my-time__field">
            <label htmlFor={ids.end}>End</label>
            <input
              id={ids.end}
              type="datetime-local"
              step={60}
              required
              value={draft.end}
              aria-describedby={problem ? ids.problem : undefined}
              onChange={(e) => setDraft({ ...draft, end: e.currentTarget.value })}
            />
          </div>
          <div className="my-time__field my-time__field--wide">
            <label htmlFor={ids.note}>Note (optional)</label>
            <textarea
              id={ids.note}
              rows={2}
              maxLength={NOTE_MAX}
              value={draft.note}
              onChange={(e) => setDraft({ ...draft, note: e.currentTarget.value })}
            />
          </div>
          <div className="my-time__entry-actions">
            <button type="submit" className="my-time__button my-time__button--primary" aria-disabled={busy || undefined}>
              {busy ? "Saving…" : "Save"}
            </button>
            <button
              type="button"
              className="my-time__button"
              aria-disabled={busy || undefined}
              onClick={() => !busy && backToView()}
            >
              Cancel
            </button>
          </div>
        </form>
      )}

      {mode === "confirm-delete" && (
        <div
          className="my-time__confirm"
          role="group"
          aria-labelledby={ids.confirm}
          onKeyDown={(event) => {
            if (event.key === "Escape" && !busy) {
              event.stopPropagation();
              backToView();
            }
          }}
        >
          <p id={ids.confirm}>Delete this entry? This can&rsquo;t be undone.</p>
          <div className="my-time__entry-actions">
            <button
              type="button"
              ref={keepRef}
              className="my-time__button"
              aria-disabled={busy || undefined}
              onClick={() => !busy && backToView()}
            >
              Keep it
            </button>
            <button
              type="button"
              className="my-time__button my-time__button--danger"
              aria-disabled={busy || undefined}
              onClick={() => void remove()}
            >
              {busy ? "Deleting…" : "Delete entry"}
            </button>
          </div>
        </div>
      )}

      {problem && (
        <p className="my-time__problem" id={ids.problem} role="alert">
          {problem}
        </p>
      )}
    </li>
  );
}
