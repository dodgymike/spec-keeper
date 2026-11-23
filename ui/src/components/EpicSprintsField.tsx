import { useEffect, useId, useRef, useState } from "react";

import { ApiError } from "../api/client";
import { BACKLOG_SPRINT } from "../api/sprints";
import type { Epic } from "../api/types";
import { advisoriesOf, type Advisory } from "../lib/advisories";
import { BACKLOG_LABEL, openIterations, sprintFailure, sprintLabel, stateWord, type SprintChoices } from "../lib/sprintChoice";
import { taskWriteFailure, type TaskWriteRecovery } from "../lib/taskForm";
import { AdvisoryNotice, advisorySpeech } from "./AdvisoryNotice";
import "./EpicSprintsField.css";

/** Create: the starting set, held by the form and sent as `sprints` on `POST .../epics`. */
export interface EpicSprintsCreate {
  kind: "create";
  value: ReadonlyArray<string>;
  onChange: (next: string[]) => void;
}

/** Edit: each add or remove is written AT ONCE (`POST`/`DELETE .../epics/{key}/sprints`, both idempotent). */
export interface EpicSprintsEdit {
  kind: "edit";
  epic: Epic;
  add: (sprint: string) => Promise<Epic>;
  remove: (sprint: string) => Promise<Epic>;
  /** Re-read the epic (after an unknown outcome). */
  reload: () => Promise<Epic>;
  /** The epic as the server now has it: the page updates its copy. */
  onChanged: (epic: Epic) => void;
  onRecovery?: (recovery: TaskWriteRecovery) => void;
}

export interface EpicSprintsFieldProps {
  mode: EpicSprintsCreate | EpicSprintsEdit;
  choices: SprintChoices;
  /** The surrounding form is saving or read-only: nothing can be changed. */
  disabled: boolean;
  /** A field error from the form (e.g. 422 `sprint_required` on create). */
  error?: string;
}

/**
 * SPRINT-17: an epic's sprints as chips with Remove, plus an "Add to sprint"
 * select. An epic may be in several sprints at once. Epics carry no version,
 * so the set is never PATCHed: in edit mode every change is its own
 * idempotent write, made at once (the hint says so), and a repeat is safe.
 */
export function EpicSprintsField({ mode, choices, disabled, error }: EpicSprintsFieldProps) {
  const id = useId();
  const [current, setCurrent] = useState<ReadonlyArray<string>>(mode.kind === "edit" ? mode.epic.sprints ?? [] : mode.value);
  const [pick, setPick] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ text: string; error: boolean }>({ text: "", error: false });
  const [advisories, setAdvisories] = useState<ReadonlyArray<Advisory>>([]);
  const selectRef = useRef<HTMLSelectElement>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  // A fresh epic from the dialog (after a stale reload): show its set.
  const editEpic = mode.kind === "edit" ? mode.epic : null;
  useEffect(() => {
    if (editEpic) setCurrent(editEpic.sprints ?? []);
  }, [editEpic]);
  const shown = mode.kind === "create" ? mode.value : current;
  const list = choices.status === "ready" ? choices.sprints : [];
  const addable = [
    ...(shown.includes(BACKLOG_SPRINT) ? [] : [{ value: BACKLOG_SPRINT, label: BACKLOG_LABEL }]),
    ...openIterations(list)
      .filter((s) => !shown.includes(s.key))
      .map((s) => ({ value: s.key, label: `${s.key} – ${s.name} (${stateWord(s.state)})` })),
  ];
  const locked = disabled || busy;

  const settle = (epic: Epic, text: string) => {
    const advised = advisoriesOf(epic);
    setCurrent(epic.sprints ?? []);
    setAdvisories(advised);
    // The advisory rides in the always-mounted status line, so it is announced with the result.
    const speech = advisorySpeech(advised, "epic");
    setNote({ text: speech ? `${text} ${speech}` : text, error: false });
  };

  const run = async (verb: "add" | "remove", sprint: string) => {
    if (mode.kind !== "edit" || locked) return;
    const name = sprintLabel(sprint, list);
    setBusy(true);
    setAdvisories([]);
    setNote({ text: verb === "add" ? `Adding ${mode.epic.key} to ${name}…` : `Removing ${mode.epic.key} from ${name}…`, error: false });
    try {
      const epic = await (verb === "add" ? mode.add(sprint) : mode.remove(sprint));
      // The page's copy follows even if the dialog has closed meanwhile.
      mode.onChanged(epic);
      if (!mounted.current) return;
      settle(epic, verb === "add" ? `Added to ${name}.` : `Removed from ${name}.`);
      if (verb === "add") setPick("");
    } catch (err) {
      if (!mounted.current) return;
      const none = "Nothing changed.";
      const sf = sprintFailure(err, none, "epic", verb === "remove");
      if (sf) {
        mode.onRecovery?.("reload_sprints");
        setNote({ text: sf.message, error: true });
        return;
      }
      const f = taskWriteFailure(err, "saved");
      if (f.recovery === "reconcile") {
        // Unknown outcome. Both calls are idempotent set operations, so re-reading tells the truth.
        try {
          const fresh = await mode.reload();
          mode.onChanged(fresh);
          if (!mounted.current) return;
          const now = (fresh.sprints ?? []).length === 0 ? "in no sprint" : `in ${(fresh.sprints ?? []).join(", ")}`;
          settle(fresh, `No response from the Spec Server. Epic reloaded: ${now}.`);
        } catch {
          if (!mounted.current) return;
          setNote({ text: "No response from the Spec Server, and reloading the epic failed. Close this and reopen the epic to check its sprints.", error: true });
        }
        return;
      }
      mode.onRecovery?.(f.recovery);
      const gone = err instanceof ApiError && err.status === 404;
      setNote({ text: gone ? `Epic ${mode.epic.key} no longer exists, or you can't see it. ${none}` : f.message.replace("Nothing was saved.", none), error: true });
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const add = () => {
    if (locked || pick === "") return;
    if (mode.kind === "create") {
      mode.onChange([...mode.value, pick].sort());
      setNote({ text: `${sprintLabel(pick, list)} added. It is saved when you create the epic.`, error: false });
      setPick("");
      return;
    }
    void run("add", pick);
  };

  const remove = (sprint: string) => {
    if (locked) return;
    if (mode.kind === "create") {
      mode.onChange(mode.value.filter((s) => s !== sprint));
      setNote({ text: `${sprintLabel(sprint, list)} removed.`, error: false });
    } else void run("remove", sprint);
    // The chip and its button go away: keep focus in the field, never on <body>.
    selectRef.current?.focus();
  };

  const describedBy = [`${id}-hint`, error ? `${id}-error` : ""].filter(Boolean).join(" ");
  return (
    <fieldset className="epic-sprints" aria-busy={busy || undefined}>
      <legend className="task-form__label">{mode.kind === "edit" ? "Sprints (saved on change)" : "Sprints"}</legend>
      {shown.length === 0 ? (
        <p className="epic-sprints__empty">In no sprint.</p>
      ) : (
        <ul className="epic-sprints__chips" aria-label="Sprints this epic is in">
          {shown.map((s) => (
            <li className="epic-sprints__chip" key={s}>
              <span className="epic-sprints__chip-label">{sprintLabel(s, list)}</span>
              <button
                type="button"
                className="epic-sprints__remove"
                aria-disabled={locked || undefined}
                onClick={() => remove(s)}
              >
                <span aria-hidden="true">×</span>
                <span className="sr-only">Remove from {sprintLabel(s, list)}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="epic-sprints__add">
        <label className="sr-only" htmlFor={`${id}-add`}>
          Add to sprint
        </label>
        <select
          ref={selectRef}
          id={`${id}-add`}
          className="task-form__select epic-sprints__select"
          value={pick}
          onChange={(e) => {
            if (!locked) setPick(e.currentTarget.value);
          }}
          aria-disabled={locked || undefined}
          aria-invalid={error ? true : undefined}
          aria-describedby={describedBy}
        >
          <option value="">{addable.length === 0 ? "No other open sprints" : "Add to sprint…"}</option>
          {addable.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
        <button type="button" className="task-form-dialog__button" aria-disabled={locked || pick === "" || undefined} onClick={add}>
          Add<span className="sr-only"> to sprint</span>
        </button>
      </div>
      <p className="task-form__hint" id={`${id}-hint`}>
        {mode.kind === "edit"
          ? "Each add or remove saves immediately. Review changes does not include sprints."
          : "An epic can be in several sprints."}
        {choices.status === "error" ? " Couldn't load this project's sprints, so only Backlog is offered." : ""}
        {choices.status === "loading" ? " Loading the sprints…" : ""}
      </p>
      {error && (
        <p className="task-form__error" id={`${id}-error`}>
          {error}
        </p>
      )}
      <div className="epic-sprints__live">
        <p className="epic-sprints__status" role="status">
          {note.error ? "" : note.text}
        </p>
        <p className="task-form__error" role="alert">
          {note.error ? note.text : ""}
        </p>
      </div>
      {mode.kind === "edit" && <AdvisoryNotice advisories={advisories} entity="epic" subject={mode.epic.key} />}
    </fieldset>
  );
}
