import { useEffect, useId, useRef, useState } from "react";

import type { Sprint } from "../api/sprints";
import { BACKLOG_LABEL } from "../lib/sprintChoice";
import { canStart, pickerGroups, sprintDates, stateLabel, type StartOutcome } from "../lib/sprintBoard";
import "./SprintHeader.css";

export interface SprintHeaderProps {
  /** Every sprint of the project (`listSprints`), for the picker; null while loading or on error. */
  sprints: ReadonlyArray<Sprint> | null;
  sprintsFailed: boolean;
  /** The `?sprint=` key, or null for "All tasks". */
  selected: string | null;
  onSelect: (key: string | null) => void;
  /**
   * A writer's Start. Resolves to the outcome (`started` or not, with copy).
   * Absent for a reader: no Start control.
   */
  onStart?: (sprint: Sprint) => Promise<StartOutcome>;
  /**
   * SPRINT-9 hook: Close (with a carry-over target) is not built on the
   * server yet. When a caller passes this, an active iteration offers
   * "Close sprint…" which hands over to the caller's close dialog. Until then
   * nothing is shown: no faked control.
   */
  onClose?: (sprint: Sprint) => void;
}

/**
 * SPRINT-18: the board's sprint picker and, with a sprint chosen, its header:
 * name, state, dates, milestone, goal, and Start for a writer. Start asks
 * first (a start can't be undone until closing exists). Outcomes are
 * announced in an always-mounted status line; refusals in an always-mounted
 * alert, both inside this component.
 */
export function SprintHeader({ sprints, sprintsFailed, selected, onSelect, onStart, onClose }: SprintHeaderProps) {
  const id = useId();
  const [phase, setPhase] = useState<"idle" | "confirm" | "starting">("idle");
  const [note, setNote] = useState<{ text: string; error: boolean; activeSprint?: string }>({ text: "", error: false });
  const startRef = useRef<HTMLButtonElement>(null);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const confirmRef = useRef<HTMLDivElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  // Another sprint chosen: the open question and the last note belong to the old one.
  // "View <key>" switches sprint and unmounts itself: focus the new sprint's heading, never <body>.
  const focusHeadingNext = useRef(false);
  useEffect(() => {
    setPhase("idle");
    setNote({ text: "", error: false });
    startingFor.current = null;
    if (focusHeadingNext.current) {
      focusHeadingNext.current = false;
      headingRef.current?.focus();
    }
  }, [selected]);
  useEffect(() => {
    if (phase === "confirm") confirmRef.current?.focus();
    // The confirm group (and its focused button) unmounts while starting: hold focus on "Starting…".
    if (phase === "starting") startRef.current?.focus();
  }, [phase]);

  const sprint = selected !== null && sprints ? sprints.find((s) => s.key === selected) ?? null : null;
  const groups = pickerGroups(sprints ?? []);
  // While the list loads (or after it failed) a key is unknown, not "not found".
  // The backlog is created on first use, so it may be missing from the list and is still a real choice.
  const known = selected === null || selected === "backlog" || sprints === null || sprint !== null;
  const dates = sprint ? sprintDates(sprint) : null;
  const isBacklog = selected === "backlog" || (sprint !== null && sprint.kind === "backlog");

  // The sprint a start was sent for: its answer must not land on another sprint's header.
  const startingFor = useRef<string | null>(null);
  const confirmStart = async () => {
    if (!sprint || !onStart || phase === "starting") return;
    setPhase("starting");
    startingFor.current = sprint.key;
    setNote({ text: `Starting ${sprint.key}…`, error: false });
    const outcome = await onStart(sprint);
    if (!mounted.current || startingFor.current !== sprint.key || selectedRef.current !== sprint.key) return;
    setPhase("idle");
    if (outcome.kind === "started") {
      setNote({ text: outcome.message, error: false });
      // The Start button is gone: focus the heading, never <body>.
      headingRef.current?.focus();
    } else {
      setNote({ text: outcome.message, error: true, activeSprint: outcome.activeSprint });
      (startRef.current ?? headingRef.current)?.focus();
    }
  };

  const option = (s: Sprint, suffix: string) => (
    <option key={s.public_id} value={s.key}>
      {s.key} – {s.name}
      {suffix}
    </option>
  );

  return (
    <div className="sprint-header">
      <div className="sprint-header__picker">
        <label htmlFor={`${id}-pick`}>Sprint</label>
        <select id={`${id}-pick`} value={selected ?? ""} onChange={(e) => onSelect(e.currentTarget.value || null)}>
          <option value="">All tasks</option>
          <option value="backlog">{BACKLOG_LABEL}</option>
          {!known && selected !== null && <option value={selected}>{selected} (not found)</option>}
          {sprints === null && selected !== null && selected !== "backlog" && <option value={selected}>{selected}</option>}
          {groups.current.length > 0 && <optgroup label="Active">{groups.current.map((s) => option(s, ""))}</optgroup>}
          {groups.planned.length > 0 && <optgroup label="Planned">{groups.planned.map((s) => option(s, ""))}</optgroup>}
          {groups.past.length > 0 && (
            <optgroup label="Past">{groups.past.map((s) => option(s, ` (${stateLabel(s.state).toLowerCase()})`))}</optgroup>
          )}
        </select>
        {sprintsFailed && <p className="sprint-header__muted">Couldn't load this project's sprints. Refresh to retry.</p>}
      </div>

      {selected !== null && (
        <section className="sprint-header__card" aria-labelledby={`${id}-title`}>
          <div className="sprint-header__top">
            <h2 className="sprint-header__title" id={`${id}-title`} ref={headingRef} tabIndex={-1}>
              {isBacklog ? BACKLOG_LABEL : sprint ? `${sprint.key} – ${sprint.name}` : selected}
            </h2>
            {sprint && !isBacklog && (
              <span className="sprint-header__state" data-state={sprint.state}>
                {stateLabel(sprint.state)}
              </span>
            )}
          </div>
          {isBacklog ? (
            <p className="sprint-header__muted">Tasks in the backlog sprint. Tasks with no sprint appear under All tasks.</p>
          ) : sprint ? (
            <>
              <p className="sprint-header__meta">
                {dates && <span>{dates}</span>}
                {sprint.milestone && <span>Milestone {sprint.milestone}</span>}
              </p>
              {sprint.goal && <p className="sprint-header__goal">{sprint.goal}</p>}
            </>
          ) : null}

          {sprint && onStart && canStart(sprint) && phase !== "confirm" && (
            <div className="sprint-header__actions">
              <button
                ref={startRef}
                type="button"
                className="sprint-header__button sprint-header__button--primary"
                aria-disabled={phase === "starting" || undefined}
                onClick={() => {
                  if (phase === "idle") {
                    setNote({ text: "", error: false });
                    setPhase("confirm");
                  }
                }}
              >
                {phase === "starting" ? "Starting…" : "Start sprint"}
              </button>
            </div>
          )}
          {sprint && phase === "confirm" && (
            <div
              ref={confirmRef}
              className="sprint-header__confirm"
              role="group"
              aria-labelledby={`${id}-confirm`}
              tabIndex={-1}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  e.preventDefault();
                  setPhase("idle");
                  setTimeout(() => startRef.current?.focus(), 0);
                }
              }}
            >
              <p className="sprint-header__question" id={`${id}-confirm`}>
                Start {sprint.key}? It becomes the active sprint. Only one sprint can be active at a time, and a started
                sprint can't be cancelled or moved back to planned.
              </p>
              <div className="sprint-header__actions">
                <button type="button" className="sprint-header__button sprint-header__button--primary" onClick={() => void confirmStart()}>
                  Start {sprint.key}
                </button>
                <button
                  type="button"
                  className="sprint-header__button"
                  onClick={() => {
                    setPhase("idle");
                    setTimeout(() => startRef.current?.focus(), 0);
                  }}
                >
                  Keep it planned
                </button>
              </div>
            </div>
          )}
          {sprint && onClose && sprint.kind !== "backlog" && (sprint.state === "active" || sprint.state === "closing") && (
            <div className="sprint-header__actions">
              <button type="button" className="sprint-header__button" onClick={() => onClose(sprint)}>
                Close sprint…
              </button>
            </div>
          )}
          <div className="sprint-header__live">
            <p role="status">{note.error ? "" : note.text}</p>
            <p role="alert" className="sprint-header__error">
              {note.error ? note.text : ""}
            </p>
          </div>
          {note.error && note.activeSprint && (
            <button
              type="button"
              className="sprint-header__link"
              onClick={() => {
                focusHeadingNext.current = true;
                onSelect(note.activeSprint ?? null);
              }}
            >
              View {note.activeSprint}
            </button>
          )}
        </section>
      )}
    </div>
  );
}
