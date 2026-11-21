import { useEffect, useId, useRef, useState } from "react";
import type { KeyboardEvent } from "react";

import { toClientWriteError } from "../api/clients";
import { clientName, type ClientNames } from "../lib/clientCascade";
import {
  clientWriteFailure,
  confirmOverrideCopy,
  overrideChoices,
  type OverrideRecovery,
  type OverrideSubject,
} from "../lib/clientOverride";
import "./ClientOverrideEditor.css";

/** Select value for "inherit" / "no client"; a real client id is a uuid, so it cannot clash. */
const INHERIT = "__inherit__";

export interface ClientOverrideEditorProps {
  subject: OverrideSubject;
  /** The stored override (`client_id`); null = inherit (project: none). */
  current: string | null;
  /** What `null` resolves to here: the epic's or project's client for a task, the project's for an epic; null for a project. */
  inheritedId: string | null;
  names: ClientNames;
  /** Write `next`. Rejects with a `ClientWriteError` (anything else counts as unknown). */
  save: (next: string | null) => Promise<void>;
  /** Called after a failed write with what the page should do (reload the row, the clients, or stop offering editing). */
  onRecovery?: (recovery: OverrideRecovery) => void;
  /**
   * The page learned (from another editor's 403) that the caller has no billing
   * here: offer no Change button. An editor that got the 403 itself keeps its message.
   */
  locked?: boolean;
}

type Phase = { kind: "idle" } | { kind: "editing" } | { kind: "confirming"; to: string | null } | { kind: "saving"; to: string | null };

/**
 * Set, change or clear one client override (BOARDUI-9). Shown only to a caller
 * who holds billing (the page decides; the server enforces it on every write).
 *
 * Change → pick in a select → Review → a confirmation that says what changes
 * and what it reaches → Confirm. Nothing is written before Confirm. Results and
 * errors are announced in the editor's own live regions; a 403 locks the editor
 * (the caller has no billing here).
 */
export function ClientOverrideEditor({ subject, current, inheritedId, names, save, onRecovery, locked: lockedByPage = false }: ClientOverrideEditorProps) {
  const [phase, setPhase] = useState<Phase>({ kind: "idle" });
  const [choice, setChoice] = useState<string>(current ?? INHERIT);
  const [result, setResult] = useState<{ text: string; error: boolean }>({ text: "", error: false });
  const [locked, setLocked] = useState(false);
  const selectId = useId();
  const promptId = useId();
  const changeRef = useRef<HTMLButtonElement>(null);
  const selectRef = useRef<HTMLSelectElement>(null);
  const promptRef = useRef<HTMLDivElement>(null);
  const lockedRef = useRef<HTMLParagraphElement>(null);
  const mounted = useRef(true);
  useEffect(
    () => () => {
      mounted.current = false;
    },
    [],
  );
  // Focus follows the step: the select when editing, the question when confirming.
  const [focusTarget, setFocusTarget] = useState<"change" | "select" | "prompt" | "locked" | null>(null);
  useEffect(() => {
    if (focusTarget === "select") selectRef.current?.focus();
    else if (focusTarget === "locked") lockedRef.current?.focus();
    else if (focusTarget === "prompt") promptRef.current?.focus();
    else if (focusTarget === "change") changeRef.current?.focus();
    if (focusTarget) setFocusTarget(null);
  }, [focusTarget]);

  const subjectLabel = subject.level === "project" ? "this project" : `${subject.level} ${subject.name}`;
  const choices = overrideChoices(subject.level, current, inheritedId, names);
  const picked = choice === INHERIT ? null : choice;

  const start = () => {
    setChoice(current ?? INHERIT);
    setResult({ text: "", error: false });
    setPhase({ kind: "editing" });
    setFocusTarget("select");
  };
  const cancel = () => {
    setPhase({ kind: "idle" });
    setFocusTarget("change");
  };

  const confirm = async (to: string | null) => {
    setPhase({ kind: "saving", to });
    try {
      await save(to);
      if (!mounted.current) return;
      setResult({
        text: to === null ? (subject.level === "project" ? "Client removed." : "Client cleared.") : `Client set to ${clientName(to, names)}.`,
        error: false,
      });
      setPhase({ kind: "idle" });
      setFocusTarget("change");
    } catch (err) {
      if (!mounted.current) return;
      const failure = clientWriteFailure(toClientWriteError(err).kind, subject.level);
      setResult({ text: failure.message, error: true });
      setPhase({ kind: "idle" });
      if (failure.recovery === "no_billing") {
        setLocked(true);
        // The focused Confirm button unmounts: move focus to the message, never to <body>.
        setFocusTarget("locked");
      } else setFocusTarget("change");
      onRecovery?.(failure.recovery);
    }
  };

  // Always mounted and never display:none, so screen readers announce what is set into them.
  const status = (
    <div className="client-editor__live">
      <p className="client-editor__status" role="status">
        {result.error ? "" : result.text}
      </p>
      <p ref={lockedRef} tabIndex={locked ? -1 : undefined} className="client-editor__error" role="alert">
        {result.error ? result.text : ""}
      </p>
    </div>
  );

  // Escape backs out one step (a second Escape reaches the task dialog and closes it).
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Escape" || phase.kind === "idle" || phase.kind === "saving") return;
    event.preventDefault();
    event.stopPropagation();
    if (phase.kind === "confirming") {
      setPhase({ kind: "editing" });
      setFocusTarget("select");
    } else cancel();
  };

  if (locked || lockedByPage) return <div className="client-editor">{status}</div>;

  if (phase.kind === "idle") {
    return (
      <div className="client-editor">
        <button ref={changeRef} type="button" className="client-editor__button" onClick={start}>
          Change client<span className="sr-only"> for {subjectLabel}</span>
        </button>
        {status}
      </div>
    );
  }

  if (phase.kind === "editing") {
    return (
      <div className="client-editor" onKeyDown={onKeyDown}>
        <form
          className="client-editor__form"
          onSubmit={(event) => {
            event.preventDefault();
            if (picked === current) return;
            setPhase({ kind: "confirming", to: picked });
            setFocusTarget("prompt");
          }}
        >
          <label className="client-editor__label" htmlFor={selectId}>
            Client for {subjectLabel}
          </label>
          <select
            ref={selectRef}
            id={selectId}
            className="client-editor__select"
            value={choice}
            onChange={(event) => setChoice(event.currentTarget.value)}
            disabled={names.status !== "ready"}
          >
            {choices.map((c) => (
              <option key={c.id ?? INHERIT} value={c.id ?? INHERIT}>
                {c.label}
                {c.id === current ? " (current)" : ""}
              </option>
            ))}
          </select>
          {names.status !== "ready" && (
            <p className="client-editor__hint">
              {names.status === "error" ? "Client list failed to load. Refresh to retry." : "Loading clients…"}
            </p>
          )}
          <div className="client-editor__buttons">
            <button type="submit" className="client-editor__button client-editor__button--primary" disabled={picked === current}>
              Review change
            </button>
            <button type="button" className="client-editor__button" onClick={cancel}>
              Cancel
            </button>
          </div>
        </form>
        {status}
      </div>
    );
  }

  const to = phase.to;
  const copy = confirmOverrideCopy(subject, current, to, inheritedId, names);
  const saving = phase.kind === "saving";
  return (
    <div className="client-editor" onKeyDown={onKeyDown}>
      <div
        ref={promptRef}
        className="client-editor__confirm"
        role="group"
        aria-labelledby={promptId}
        aria-busy={saving}
        tabIndex={-1}
      >
        <p className="client-editor__question" id={promptId}>
          {copy.question}
        </p>
        <p className="client-editor__consequence">{copy.consequence}</p>
        <div className="client-editor__buttons">
          <button
            type="button"
            className="client-editor__button client-editor__button--primary"
            disabled={saving}
            onClick={() => void confirm(to)}
          >
            {saving
              ? "Saving…"
              : to === null
                ? subject.level === "project"
                  ? "Remove client"
                  : "Clear client"
                : current === null
                  ? "Set client"
                  : "Change client"}
          </button>
          <button
            type="button"
            className="client-editor__button"
            disabled={saving}
            onClick={() => {
              setPhase({ kind: "editing" });
              setFocusTarget("select");
            }}
          >
            Back
          </button>
        </div>
      </div>
      {status}
    </div>
  );
}
