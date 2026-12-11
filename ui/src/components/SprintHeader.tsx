import { useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router-dom";

import type { Sprint } from "../api/sprints";
import { startHint } from "../lib/planForm";
import { BACKLOG_LABEL } from "../lib/sprintChoice";
import {
  canClose,
  canStart,
  closeTargets,
  pickerGroups,
  resumeTarget,
  closeCallArgs,
  closeConfirmation,
  sprintDates,
  stateLabel,
  tasks,
  type CloseOutcome,
  type StartOutcome,
} from "../lib/sprintBoard";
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
   * A writer's Close (SPRINT-9): `target` is a sprint key, `backlog`, or
   * undefined when nothing has to move. The caller re-sends while the server
   * reports "out of time" and calls `progress` with a line to show meanwhile.
   * `confirm` is `confirm_cross_milestone`: true exactly when the "Leaves milestone" line was shown for `target`.
   * Absent for a reader: no Close control.
   */
  onClose?: (sprint: Sprint, target: string | undefined, progress: (text: string) => void, confirm: boolean) => Promise<CloseOutcome>;
  /** Unfinished tasks of the chosen sprint on this board (they would move), or null when unknown. */
  unfinished?: number | null;
  /** SPRINT-19: where a milestone's progress lives; the header's "Milestone <key>" links there. */
  milestoneHref?: (key: string) => string;
  /** SPRINT-22: a writer's Edit (an iteration, not the backlog). Absent for a reader: no Edit control. */
  onEdit?: (sprint: Sprint) => void;
  /** SPRINT-22: the sprint this page just created. While it is chosen, the header says so and focuses Start. */
  justCreated?: string | null;
  /** TEST SEAM (the SSR harness cannot click): render with the close panel already open. Never set in the app. */
  initialPhase?: "close";
}

/**
 * SPRINT-18: the board's sprint picker and, with a sprint chosen, its header:
 * name, state, dates, milestone, goal, and Start for a writer. Start asks
 * first (a start can't be undone until closing exists). Outcomes are
 * announced in an always-mounted status line; refusals in an always-mounted
 * alert, both inside this component.
 */
export function SprintHeader({
  sprints,
  sprintsFailed,
  selected,
  onSelect,
  onStart,
  onClose,
  unfinished = null,
  milestoneHref,
  onEdit,
  justCreated = null,
  initialPhase,
}: SprintHeaderProps) {
  const id = useId();
  const [phase, setPhase] = useState<"idle" | "confirm" | "starting" | "close" | "closing">(initialPhase ?? "idle");
  const [target, setTarget] = useState("");
  const [targetError, setTargetError] = useState("");
  const [overrideRecorded, setOverrideRecorded] = useState(false);
  const closeRef = useRef<HTMLButtonElement>(null);
  const closePanelRef = useRef<HTMLDivElement>(null);
  const targetRef = useRef<HTMLSelectElement>(null);
  const closingButtonRef = useRef<HTMLButtonElement>(null);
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
    setTargetError("");
    setOverrideRecorded(false);
    startingFor.current = null;
    if (focusHeadingNext.current) {
      focusHeadingNext.current = false;
      headingRef.current?.focus();
    }
  }, [selected]);
  // Where focus goes once the next phase has rendered (never a timeout racing the commit).
  const focusNext = useRef<"target" | "close" | null>(null);
  useEffect(() => {
    if (phase === "confirm") confirmRef.current?.focus();
    // The confirm group (and its focused button) unmounts while starting: hold focus on "Starting…".
    if (phase === "starting") startRef.current?.focus();
    if (phase === "close") (focusNext.current === "target" ? targetRef.current ?? closePanelRef.current : closePanelRef.current)?.focus();
    if (phase === "closing") closingButtonRef.current?.focus();
    if (phase === "idle" && focusNext.current === "close") (closeRef.current ?? headingRef.current)?.focus();
    focusNext.current = null;
  }, [phase]);

  const sprint = selected !== null && sprints ? sprints.find((s) => s.key === selected) ?? null : null;
  const groups = pickerGroups(sprints ?? []);
  // While the list loads (or after it failed) a key is unknown, not "not found".
  // The backlog is created on first use, so it may be missing from the list and is still a real choice.
  const known = selected === null || selected === "backlog" || sprints === null || sprint !== null;
  const dates = sprint ? sprintDates(sprint) : null;
  const isBacklog = selected === "backlog" || (sprint !== null && sprint.kind === "backlog");
  // SPRINT-22: a planned sprint can't start while another holds the single active slot: say so before Start.
  const otherActive = sprint && canStart(sprint) ? groups.current.find((s) => s.key !== sprint.key) ?? null : null;
  // Just created here: announce it once and put focus on Start (after the reset above has run for this sprint).
  const announcedCreate = useRef<string | null>(null);
  useEffect(() => {
    if (!justCreated || selected !== justCreated || !sprint || announcedCreate.current === justCreated) return;
    announcedCreate.current = justCreated;
    setNote({ text: `Sprint ${sprint.key} created. ${startHint(sprint, sprints ?? [])}`, error: false });
    (startRef.current ?? headingRef.current)?.focus();
  }, [justCreated, selected, sprint, sprints]);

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

  const closable = sprint !== null && onClose !== undefined && canClose(sprint);
  // A close left `closing` resumes with its recorded target, but only one that can still take tasks (the backlog,
  // or a planned/active sprint in the list): a target closed meanwhile, a non-plain value, or a refusal of the
  // recorded one (`overrideRecorded`) brings back the target select.
  const resume = sprint ? resumeTarget(sprint, sprints ?? []) : { recorded: null, stale: null };
  const recorded = overrideRecorded ? null : resume.recorded;
  const recordedRaw = resume.recorded ?? resume.stale;
  const recordedClosed = recordedRaw !== null && recorded === null;
  const { targets, preselect } = sprint ? closeTargets(sprint, sprints ?? []) : { targets: [], preselect: "" };
  // The click that sends `confirm_cross_milestone` is always an informed one: say so first.
  // The line and the flag come from ONE object, computed once per render: what is shown is what is confirmed.
  const chosen = sprint ? (recorded ?? (target === "" ? undefined : target)) : undefined;
  const confirmation = sprint ? closeConfirmation(sprint, chosen, sprints ?? []) : { confirm: false, note: null };
  const crossNote = confirmation.note;
  const openClose = () => {
    if (!sprint) return;
    setNote({ text: "", error: false });
    setTargetError("");
    setTarget(recorded ?? (recordedClosed ? "" : preselect));
    setPhase("close");
  };
  const backOut = () => {
    focusNext.current = "close";
    setPhase("idle");
    setTargetError("");
  };
  const confirmClose = async () => {
    if (!sprint || !onClose || phase === "closing") return;
    if (chosen === undefined && unfinished !== 0) {
      setTargetError("Choose where the unfinished tasks go.");
      targetRef.current?.focus();
      return;
    }
    setTargetError("");
    setPhase("closing");
    startingFor.current = sprint.key;
    setNote({ text: `Closing ${sprint.key}…`, error: false });
    const outcome = await onClose(
      sprint,
      ...closeCallArgs(chosen, confirmation, (text) => {
        if (mounted.current && startingFor.current === sprint.key) setNote({ text, error: false });
      }),
    );
    if (!mounted.current || startingFor.current !== sprint.key || selectedRef.current !== sprint.key) return;
    if (outcome.kind === "closed") {
      setPhase("idle");
      setNote({ text: outcome.message, error: false });
      headingRef.current?.focus();
      return;
    }
    if (outcome.kind === "need_target" || outcome.recordedTarget) {
      setNote({ text: outcome.message, error: true });
      if (outcome.kind === "need_target") {
        // The recorded target (if any) was refused: let the user choose another.
        setOverrideRecorded(true);
        // A cross-milestone refusal keeps its target selected: the reloaded list shows the "Leaves milestone" line.
        // Keep it only if the select still offers it, else the select would show a value it cannot display.
        setTarget(outcome.recordedTarget && targets.some((t) => t.value === outcome.recordedTarget) ? outcome.recordedTarget : "");
        setTargetError(outcome.recordedTarget ? "" : "Choose where the unfinished tasks go.");
        focusNext.current = "target";
      }
      setPhase("close");
      return;
    }
    setNote({ text: outcome.message, error: true });
    focusNext.current = "close";
    setPhase("idle");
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
                {sprint.milestone &&
                  (milestoneHref ? (
                    <Link to={milestoneHref(sprint.milestone)}>
                      Milestone {sprint.milestone}
                      <span className="sr-only"> progress</span>
                    </Link>
                  ) : (
                    <span>Milestone {sprint.milestone}</span>
                  ))}
              </p>
              {sprint.goal && <p className="sprint-header__goal">{sprint.goal}</p>}
            </>
          ) : null}

          {otherActive && onStart && phase === "idle" && (
            <p className="sprint-header__muted" id={`${id}-slot`}>
              {otherActive.key} is active. Only one sprint can be active: close {otherActive.key} before starting {sprint?.key}.
            </p>
          )}
          {sprint && onStart && canStart(sprint) && phase !== "confirm" && (
            <div className="sprint-header__actions">
              <button
                ref={startRef}
                type="button"
                // Not the prominent choice while another sprint holds the slot (it would be refused).
                className={otherActive ? "sprint-header__button" : "sprint-header__button sprint-header__button--primary"}
                aria-describedby={otherActive ? `${id}-slot` : undefined}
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
          {sprint && closable && (phase === "idle" || phase === "closing") && (
            <div className="sprint-header__actions">
              <button
                ref={phase === "closing" ? closingButtonRef : closeRef}
                type="button"
                className="sprint-header__button"
                aria-disabled={phase === "closing" || undefined}
                onClick={() => {
                  if (phase === "idle") openClose();
                }}
              >
                {phase === "closing" ? "Closing…" : sprint.state === "closing" ? "Finish closing…" : "Close sprint…"}
              </button>
            </div>
          )}
          {sprint && closable && phase === "close" && (
            <div
              ref={closePanelRef}
              className="sprint-header__confirm"
              role="group"
              aria-labelledby={`${id}-close-q`}
              aria-describedby={`${id}-close-d`}
              tabIndex={-1}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  e.preventDefault();
                  backOut();
                }
              }}
            >
              <p className="sprint-header__question" id={`${id}-close-q`}>
                {sprint.state === "closing" ? `Finish closing ${sprint.key}?` : `Close ${sprint.key}?`}
              </p>
              <p className="sprint-header__muted" id={`${id}-close-d`}>
                {sprint.state === "closing"
                  ? `A close started and did not finish.${
                      recorded
                        ? ` Unfinished tasks are moving to ${recorded}.`
                        : recordedClosed
                          ? ` ${recordedRaw} can't take its tasks any more: choose another target.`
                          : ""
                    }`
                  : `Finished tasks stay in ${sprint.key}. Unfinished tasks move to the target below. A closed sprint can't be reopened, and no sprint is active until you start another.`}
                {unfinished === null ? "" : unfinished === 0 ? " No unfinished tasks." : ` ${tasks(unfinished)} on this board will move.`}
              </p>
              {!recorded && (
                <div className="sprint-header__picker">
                  <label htmlFor={`${id}-target`}>Move unfinished tasks to</label>
                  <select
                    ref={targetRef}
                    id={`${id}-target`}
                    value={target}
                    onChange={(e) => {
                      setTarget(e.currentTarget.value);
                      setTargetError("");
                    }}
                    aria-invalid={targetError ? true : undefined}
                    aria-describedby={[crossNote ? `${id}-cross` : "", targetError ? `${id}-target-error` : ""].filter(Boolean).join(" ") || undefined}
                  >
                    <option value="">{unfinished === 0 ? "Nothing to move" : "Choose a sprint…"}</option>
                    {targets.map((t) => (
                      <option key={t.value} value={t.value}>
                        {t.label}
                      </option>
                    ))}
                  </select>
                  {targetError && (
                    <p className="sprint-header__error" id={`${id}-target-error`}>
                      {targetError}
                    </p>
                  )}
                </div>
              )}
              {crossNote && (
                <p className="sprint-header__muted" id={`${id}-cross`}>
                  {crossNote}
                </p>
              )}
              <div className="sprint-header__actions">
                <button type="button" className="sprint-header__button sprint-header__button--primary" onClick={() => void confirmClose()}>
                  {sprint.state === "closing" ? `Finish closing ${sprint.key}` : `Close ${sprint.key}`}
                </button>
                <button type="button" className="sprint-header__button" onClick={backOut}>
                  Keep it open
                </button>
              </div>
            </div>
          )}
          {sprint && onEdit && !isBacklog && phase === "idle" && (
            <div className="sprint-header__actions">
              <button type="button" className="sprint-header__button" data-sprint-edit={sprint.key} onClick={() => onEdit(sprint)}>
                Edit sprint<span className="sr-only"> {sprint.key}</span>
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
