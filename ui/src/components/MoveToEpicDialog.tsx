import { useEffect, useId, useRef, useState } from "react";
import type { KeyboardEvent } from "react";

import type { Epic, Project, Task } from "../api/types";
import type { ClientNames } from "../lib/clientCascade";
import { editConsequences, heldBy } from "../lib/taskEdit";
import { taskWriteFailure, type TaskWriteRecovery } from "../lib/taskForm";
import "./TaskFormFields.css";
import "./NewTaskDialog.css";
import "./TaskEditPanel.css";

/** Select value for "No epic"; an epic key cannot contain spaces or underscores-only, so it cannot clash. */
const NO_EPIC = "__none__";

export interface MoveToEpicDialogProps {
  /** The task as last read: its `version` is the `If-Match`. */
  task: Task;
  epics: ReadonlyArray<Epic>;
  project: Pick<Project, "client_id"> | null;
  clientNames: ClientNames;
  billing: boolean | null;
  /** Preselected destination (a drop on an epic card): an epic key, or null for No epic. Absent: nothing chosen yet. */
  initialTarget?: string | null;
  /** `PATCH .../tasks/{id}` `{epic_key}` with `If-Match` from `task.version`. */
  move: (task: Task, epicKey: string | null) => Promise<Task>;
  /** Re-read the task (after a 412). */
  reload: (task: Task) => Promise<Task>;
  onDone: (task: Task) => void;
  onCancel: () => void;
  onRecovery?: (recovery: TaskWriteRecovery) => void;
  /** Where to take a held task over from this page. */
  takeOverHint: string;
}

/**
 * "Move to epic" (BOARDUI-14): the keyboard and touch path for moving a task
 * to another epic, and the confirmation every drop onto an epic card opens (a
 * drop alone never writes). It says where the task's client goes when the
 * epic changes it, and that billing is needed when the server will ask for it.
 * "Move task" sends `PATCH {epic_key}` with `If-Match`.
 */
export function MoveToEpicDialog({
  task: initialTask,
  epics,
  project,
  clientNames,
  billing,
  initialTarget,
  move,
  reload,
  onDone,
  onCancel,
  onRecovery,
  takeOverHint,
}: MoveToEpicDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const selectRef = useRef<HTMLSelectElement>(null);
  const messageRef = useRef<HTMLParagraphElement>(null);
  const titleId = useId();
  const selectId = useId();
  const [task, setTask] = useState(initialTask);
  const current = task.epic_key ?? null;
  const [choice, setChoice] = useState<string>(initialTarget === undefined ? "" : initialTarget ?? NO_EPIC);
  const [phase, setPhase] = useState<"choosing" | "saving" | "read_only">("choosing");
  const [message, setMessage] = useState<{ text: string; error: boolean }>({ text: "", error: false });
  const done = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) {
      if (typeof dialog.showModal !== "function") {
        onCancel();
        return;
      }
      dialog.showModal();
      selectRef.current?.focus();
    }
    return () => {
      if (dialog?.open) dialog.close();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const target = choice === "" ? undefined : choice === NO_EPIC ? null : choice;
  const changes = target !== undefined && target !== current;
  const consequences = changes
    ? editConsequences(task, { epic_key: target }, epics, project, clientNames, billing).filter((c) => c.startsWith("Its client"))
    : [];
  const busy = phase === "saving";
  const holder = heldBy(task);
  const label = (key: string | null) => {
    if (key === null) return "No epic";
    const e = epics.find((x) => x.key === key);
    return e ? `${e.key} – ${e.title}` : key;
  };

  const submit = async () => {
    if (busy || !changes || target === undefined) return;
    setPhase("saving");
    setMessage({ text: `Moving ${task.display_id}…`, error: false });
    try {
      const updated = await move(task, target);
      if (!mounted.current) return;
      done.current = true;
      onDone(updated);
    } catch (err) {
      if (!mounted.current) return;
      const failure = taskWriteFailure(err, "saved");
      onRecovery?.(failure.recovery);
      let text = failure.message.replace("Nothing was saved.", "Nothing was moved.");
      if (failure.kind === "stale" || failure.recovery === "reconcile") {
        try {
          const fresh = await reload(task);
          if (!mounted.current) return;
          if ((fresh.epic_key ?? null) === target) {
            done.current = true;
            onDone(fresh);
            return;
          }
          setTask(fresh);
          // The chosen epic may now be where the task is (so no longer an option): clear the choice then.
          const freshEpic = fresh.epic_key ?? null;
          if (target === freshEpic) setChoice("");
          text =
            failure.kind === "stale"
              ? "This task changed since this dialog opened. Nothing was moved. Reloaded: check the destination and move again."
              : `No response from the Spec Server. Reloaded: ${fresh.display_id} is still in ${label(freshEpic)}. Move again to retry.`;
        } catch {
          text =
            failure.kind === "stale"
              ? "This task changed since this dialog opened, and the reload failed. Nothing was moved. Close this and reopen the task."
              : "No response from the Spec Server, and the reload failed. Whether it moved is unknown. Close this and check the task.";
        }
      }
      setPhase(failure.recovery === "read_only" ? "read_only" : "choosing");
      setMessage({ text, error: true });
      if (failure.recovery !== "read_only" && failure.kind === "needs_billing") selectRef.current?.focus();
      else messageRef.current?.focus();
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDialogElement>) => {
    if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    if (!busy) dialogRef.current?.close();
  };

  return (
    <dialog
      ref={dialogRef}
      className="task-form-dialog"
      aria-labelledby={titleId}
      onKeyDown={onKeyDown}
      onCancel={(event) => {
        if (busy) event.preventDefault();
      }}
      onClose={() => {
        if (dialogRef.current?.open) return;
        if (!done.current) onCancel();
      }}
    >
      <form
        className="task-form-dialog__form"
        noValidate
        aria-busy={busy}
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <header className="task-form-dialog__header">
          <h2 className="task-form-dialog__title" id={titleId}>
            Move to epic
          </h2>
        </header>
        <div className="task-form-dialog__body">
          <p className="task-edit__question">
            {task.display_id}: {task.title}
          </p>
          <p className="task-edit__note move-epic__now">Now in: {label(current)}</p>
          {holder !== null && (
            <p className="task-edit__note">
              Held by <span className="task-edit__holder">{holder}</span>. Only <span className="task-edit__holder">{holder}</span> or
              a project manager can move it. {takeOverHint}
            </p>
          )}
          <div className="task-form__field">
            <label className="task-form__label" htmlFor={selectId}>
              Move to
            </label>
            <select
              ref={selectRef}
              id={selectId}
              className="task-form__select"
              value={choice}
              onChange={(e) => {
                if (!busy && phase !== "read_only") setChoice(e.currentTarget.value);
              }}
              aria-disabled={busy || phase === "read_only" || undefined}
              aria-describedby={consequences.length > 0 ? `${selectId}-consequence` : undefined}
            >
              <option value="" disabled>
                Choose an epic…
              </option>
              {current !== null && <option value={NO_EPIC}>No epic</option>}
              {[...epics]
                .filter((e) => e.key !== current)
                .sort((a, b) => a.key.localeCompare(b.key))
                .map((e) => (
                  <option key={e.public_id} value={e.key}>
                    {e.key} – {e.title}
                  </option>
                ))}
            </select>
            {consequences.map((c) => (
              <p className="task-form__hint" id={`${selectId}-consequence`} key={c}>
                {c}
              </p>
            ))}
          </div>
        </div>
        <div className="task-form-dialog__live">
          <p className="task-form-dialog__status" role="status">
            {message.error ? "" : message.text}
          </p>
          <p ref={messageRef} tabIndex={-1} className="task-form-dialog__message" role="alert">
            {message.error ? message.text : ""}
          </p>
        </div>
        <div className="task-form-dialog__buttons task-form-dialog__footer">
          {phase !== "read_only" && (
            <button
              type="submit"
              className="task-form-dialog__button task-form-dialog__button--primary"
              aria-disabled={busy || !changes || undefined}
            >
              {busy ? "Moving…" : changes ? `Move to ${target === null ? "No epic" : target}` : "Move task"}
            </button>
          )}
          <button
            type="button"
            className="task-form-dialog__button"
            aria-disabled={busy || undefined}
            onClick={() => {
              if (!busy) dialogRef.current?.close();
            }}
          >
            {phase === "read_only" ? "Close" : "Cancel"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
