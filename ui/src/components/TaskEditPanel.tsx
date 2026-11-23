import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";

import type { TaskPatchBody } from "../api/tasksWrite";
import type { Epic, Project, Task } from "../api/types";
import type { ClientNames } from "../lib/clientCascade";
import type { SprintChoices } from "../lib/sprintChoice";
import {
  OWNER_MAX,
  buildPatch,
  describeChanges,
  rebaseDraft,
  draftFromTask,
  editConsequences,
  heldBy,
  isEmptyPatch,
  validateEdit,
  type EditDraft,
  type EditErrors,
  type EditField,
} from "../lib/taskEdit";
import { FIELD_ORDER, taskWriteFailure, type TaskWriteRecovery } from "../lib/taskForm";
import { TaskFormFields, type TaskFormFieldsHandle } from "./TaskFormFields";
import "./TaskEditPanel.css";

export interface TaskEditPanelProps {
  /** The task as read when Edit was pressed: its `version` is what Save sends as `If-Match`. */
  base: Task;
  /** A newer copy the modal has since loaded (the background refresh), if any. */
  latest: Task;
  epics: ReadonlyArray<Epic>;
  project: Pick<Project, "client_id"> | null;
  clientNames: ClientNames;
  billing: boolean | null;
  components: ReadonlyArray<string>;
  /** SPRINT-17: the project's joinable sprints (`useSprints`). */
  sprints: SprintChoices;
  /** `PATCH .../tasks/{id}` with `If-Match` from `task.version`; rejects with the write's typed error. */
  save: (task: Task, patch: TaskPatchBody) => Promise<Task>;
  /** Re-read the task (after a 412); resolves to the fresh record. */
  reload: () => Promise<Task>;
  /** Saved: the modal shows `updated` and leaves edit mode. */
  onSaved: (updated: Task) => void;
  /** Left edit mode without saving. */
  onExit: () => void;
  onRecovery?: (recovery: TaskWriteRecovery) => void;
  /** Incremented by the modal for a close request (backdrop, Android back): treated like Cancel. */
  cancelRequest: number;
  /** Owners already on the project's tasks: suggestions, and the review's spelling check. */
  owners: ReadonlyArray<string>;
  /** How to take a held task over from this page (the Boards view has "Move to…"; the project page does not). */
  takeOverHint: string;
  /** The page has withdrawn write access (a 403 elsewhere): stop offering Save. */
  withdrawn: boolean;
}

type Phase = "editing" | "reviewing" | "saving" | "discard" | "read_only";

const OWNER_ORDER: readonly EditField[] = [...FIELD_ORDER, "owner"];

const LABELS: Record<EditField, string> = {
  title: "Title",
  description: "Description",
  epicKey: "Epic",
  priority: "Priority",
  component: "Component",
  sprint: "Sprint",
  owner: "Owner",
};

/** "Fix 1 field: Title." / "Fix 2 fields: Title, Owner." */
export function editErrorSummary(errors: EditErrors): string {
  const names = OWNER_ORDER.filter((f) => errors[f] !== undefined).map((f) => LABELS[f]);
  return names.length === 0 ? "" : `Fix ${names.length} ${names.length === 1 ? "field" : "fields"}: ${names.join(", ")}.`;
}

/**
 * BOARDUI-12: the task modal's edit mode. Edit → change fields → "Review
 * changes" (every changed field old → new, and what it causes: a client change
 * from an epic move, what an owner change does) → "Save changes". Nothing is
 * written before Save. The PATCH carries only the changed fields and
 * `If-Match` from the version shown when Edit was pressed.
 *
 * Escape backs out one step (review → form → "Discard your changes?" → view)
 * and never reaches the dialog, so it cannot close the modal mid-edit.
 */
export function TaskEditPanel({
  base: initialBase,
  latest,
  epics,
  project,
  clientNames,
  billing,
  components,
  sprints,
  save,
  reload,
  onSaved,
  onExit,
  onRecovery,
  cancelRequest,
  owners,
  takeOverHint,
  withdrawn,
}: TaskEditPanelProps) {
  const [base, setBase] = useState<Task>(initialBase);
  const [draft, setDraft] = useState<EditDraft>(() => draftFromTask(initialBase));
  const [errors, setErrors] = useState<EditErrors>({});
  const [phase, setPhase] = useState<Phase>("editing");
  const [message, setMessage] = useState<{ text: string; error: boolean }>({ text: "", error: false });
  const formId = useId();
  const fieldsRef = useRef<TaskFormFieldsHandle>(null);
  const ownerRef = useRef<HTMLInputElement>(null);
  const reviewRef = useRef<HTMLDivElement>(null);
  const keepRef = useRef<HTMLButtonElement>(null);
  const messageRef = useRef<HTMLParagraphElement>(null);
  const mounted = useRef(true);
  useEffect(() => {
    // Set on every mount: StrictMode (dev) mounts, cleans up and mounts again.
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const [focusTarget, setFocusTarget] = useState<EditField | "review" | "keep" | "message" | null>("title");
  useEffect(() => {
    if (focusTarget === null) return;
    if (focusTarget === "review") reviewRef.current?.focus();
    else if (focusTarget === "keep") keepRef.current?.focus();
    else if (focusTarget === "message") messageRef.current?.focus();
    else if (focusTarget === "owner") ownerRef.current?.focus();
    else fieldsRef.current?.focus(focusTarget);
    setFocusTarget(null);
  }, [focusTarget]);

  // Write access withdrawn by the page (a 403 elsewhere): say so once, and offer only Close editor.
  // Re-checked on every phase change too, so a withdrawal during a save is applied once the save settles.
  useEffect(() => {
    if (!withdrawn || phase === "read_only" || phase === "saving") return;
    setPhase("read_only");
    setMessage({ text: "You no longer have write access to this project. Nothing was saved.", error: true });
    setFocusTarget("message");
  }, [withdrawn, phase]);

  const patch = buildPatch(base, draft);
  const dirty = !isEmptyPatch(patch);
  const holder = heldBy(base);
  const busy = phase === "saving";
  const movedOn = latest.version > base.version;

  const requestCancel = () => {
    if (busy) return;
    if (dirty && phase !== "discard" && phase !== "read_only") {
      setPhase("discard");
      setFocusTarget("keep");
      return;
    }
    onExit();
  };
  // A close request from the dialog (backdrop click, Android back) acts like Cancel.
  const seenCancel = useRef(cancelRequest);
  useEffect(() => {
    if (cancelRequest === seenCancel.current) return;
    seenCancel.current = cancelRequest;
    requestCancel();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cancelRequest]);

  const change = (field: EditField, value: string) => {
    setDraft((prev) => ({ ...prev, [field]: value }));
    if (errors[field]) setErrors((prev) => ({ ...prev, [field]: undefined }));
  };

  const showErrors = (found: EditErrors, text: string) => {
    setErrors(found);
    setMessage({ text, error: true });
    const first = OWNER_ORDER.find((f) => found[f] !== undefined);
    setFocusTarget(first ?? "message");
  };

  const review = (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    const found = validateEdit(draft, base, epics);
    if (OWNER_ORDER.some((f) => found[f] !== undefined)) {
      showErrors(found, editErrorSummary(found));
      return;
    }
    if (!dirty) {
      setMessage({ text: "No changes to review.", error: false });
      return;
    }
    setErrors({});
    setMessage({ text: "", error: false });
    setPhase("reviewing");
    setFocusTarget("review");
  };

  const confirm = async () => {
    setPhase("saving");
    setMessage({ text: "Saving changes…", error: false });
    try {
      const updated = await save(base, patch);
      if (!mounted.current) return;
      onSaved(updated);
    } catch (err) {
      if (!mounted.current) return;
      const failure = taskWriteFailure(err, "saved");
      onRecovery?.(failure.recovery);
      if (failure.kind === "stale" || failure.recovery === "reconcile") {
        // Re-read, keep the user's edits, and re-review against the fresh record.
        let reloaded = false;
        try {
          const fresh = await reload();
          if (!mounted.current) return;
          if (failure.recovery === "reconcile" && isEmptyPatch(buildPatch(fresh, rebaseDraft(draft, base, fresh)))) {
            // The save landed after all.
            onSaved(fresh);
            return;
          }
          // Keep only the user's own edits on top of the fresh record.
          setDraft(rebaseDraft(draft, base, fresh));
          setBase(fresh);
          reloaded = true;
        } catch {
          /* keep the old base: the next Save gets its own 412 */
        }
        setPhase("editing");
        setMessage({
          text: !reloaded
            ? failure.kind === "stale"
              ? "Someone changed this task while you were editing, and reloading it failed. Nothing was saved. Your edits are kept: close the editor and reopen the task to see the latest version."
              : "No response from the Spec Server, and reloading the task failed, so we can't tell whether this saved. Your edits are kept: close the editor and reopen the task to check."
            : failure.kind === "stale"
              ? "Someone changed this task while you were editing. Nothing was saved. It has been reloaded with your edits kept: review and save again."
              : "No response from the Spec Server. Reloaded: your changes are not on the task yet. Your edits are kept: review and save again.",
          error: true,
        });
        setFocusTarget("message");
        return;
      }
      if (failure.recovery === "read_only") {
        setPhase("read_only");
        setMessage({ text: failure.message, error: true });
        setFocusTarget("message");
        return;
      }
      setPhase("editing");
      const fields = failure.fields as EditErrors;
      if (OWNER_ORDER.some((f) => fields[f] !== undefined)) showErrors(fields, failure.message);
      else {
        setMessage({ text: failure.message, error: true });
        setFocusTarget("message");
      }
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    if (busy) return;
    if (phase === "reviewing") {
      setPhase("editing");
      setFocusTarget("title");
    } else if (phase === "discard") {
      setPhase("editing");
      setFocusTarget("title");
    } else requestCancel();
  };

  const lines = describeChanges(base, patch, epics, sprints.status === "ready" ? sprints.sprints : []);
  const consequences = editConsequences(base, patch, epics, project, clientNames, billing, owners);
  const ownerId = `${formId}-owner`;

  return (
    <div className="task-edit" onKeyDown={onKeyDown}>
      <h3 className="task-edit__title">Edit task</h3>
      {holder !== null && (
        <p className="task-edit__note">
          Held by <span className="task-edit__holder">{holder}</span>. Only <span className="task-edit__holder">{holder}</span> or a
          project manager can save changes. {takeOverHint}
        </p>
      )}
      {movedOn && phase !== "read_only" && (
        <p className="task-edit__note">
          This task changed after you pressed Edit. Save will reload it, keep your edits and ask you to review again.
        </p>
      )}
      <form id={formId} className="task-edit__form" noValidate onSubmit={review} aria-busy={busy}>
        {phase === "reviewing" || phase === "saving" ? (
          <div
            ref={reviewRef}
            className="task-edit__review"
            role="group"
            aria-labelledby={`${formId}-review`}
            aria-describedby={`${formId}-changes`}
            tabIndex={-1}
          >
            <p className="task-edit__question" id={`${formId}-review`}>
              Save {lines.length === 1 ? "this change" : `these ${lines.length} changes`}?
            </p>
            <dl className="task-edit__changes" id={`${formId}-changes`}>
              {lines.map((line) => (
                <div className="task-edit__change" key={line.label}>
                  <dt className="task-edit__change-label">{line.label}</dt>
                  <dd className="task-edit__change-value">
                    <span className="task-edit__from">{line.from}</span>
                    <span aria-hidden="true"> → </span>
                    <span className="sr-only"> changes to </span>
                    <span className="task-edit__to">{line.to}</span>
                  </dd>
                </div>
              ))}
            </dl>
            {consequences.map((c) => (
              <p className="task-edit__consequence" key={c}>
                {c}
              </p>
            ))}
            <div className="task-edit__buttons">
              <button
                type="button"
                className="task-edit__button task-edit__button--primary"
                aria-disabled={busy || undefined}
                onClick={() => {
                  if (!busy) void confirm();
                }}
              >
                {busy ? "Saving…" : "Save changes"}
              </button>
              <button
                type="button"
                className="task-edit__button"
                aria-disabled={busy || undefined}
                onClick={() => {
                  if (busy) return;
                  setPhase("editing");
                  setFocusTarget("title");
                }}
              >
                Back
              </button>
            </div>
          </div>
        ) : (
          <>
            <TaskFormFields
              ref={fieldsRef}
              idPrefix={formId}
              draft={draft}
              onChange={change}
              errors={errors}
              epics={epics}
              project={project}
              clientNames={clientNames}
              billing={billing}
              components={components}
              sprints={sprints}
              readOnly={phase === "read_only"}
              edit={{
                epicKey: base.epic_key ?? "",
                ownClient: typeof base.client_id === "string" && base.client_id !== "" ? base.client_id : null,
                sprint: base.sprint ?? "",
              }}
            />
            <div className="task-form__field task-edit__owner">
              <label className="task-form__label" htmlFor={ownerId}>
                Owner
              </label>
              <input
                ref={ownerRef}
                id={ownerId}
                className="task-form__input"
                type="text"
                value={draft.owner}
                onChange={(e) => change("owner", e.currentTarget.value)}
                readOnly={phase === "read_only"}
                aria-invalid={errors.owner ? true : undefined}
                aria-describedby={[`${ownerId}-hint`, errors.owner ? `${ownerId}-error` : ""].filter(Boolean).join(" ")}
                maxLength={OWNER_MAX * 2}
                autoComplete="off"
                spellCheck={false}
                list={owners.length > 0 ? `${ownerId}-list` : undefined}
              />
              {owners.length > 0 && (
                <datalist id={`${ownerId}-list`}>
                  {owners.map((o) => (
                    <option key={o} value={o} />
                  ))}
                </datalist>
              )}
              <p className="task-form__hint" id={`${ownerId}-hint`}>
                Agent or person who owns this task. Leave empty for no owner.
              </p>
              {errors.owner && (
                <p className="task-form__error" id={`${ownerId}-error`}>
                  {errors.owner}
                </p>
              )}
            </div>
            {phase === "discard" ? (
              <div className="task-edit__discard" role="group" aria-labelledby={`${formId}-discard`}>
                <p className="task-edit__question" id={`${formId}-discard`}>
                  Discard your changes to this task?
                </p>
                <div className="task-edit__buttons">
                  <button
                    ref={keepRef}
                    type="button"
                    className="task-edit__button"
                    onClick={() => {
                      setPhase("editing");
                      setFocusTarget("title");
                    }}
                  >
                    Keep editing
                  </button>
                  <button type="button" className="task-edit__button task-edit__button--danger" onClick={onExit}>
                    Discard
                  </button>
                </div>
              </div>
            ) : (
              <div className="task-edit__buttons">
                {phase !== "read_only" && (
                  <button type="submit" className="task-edit__button task-edit__button--primary">
                    Review changes
                  </button>
                )}
                <button type="button" className="task-edit__button" onClick={requestCancel}>
                  {phase === "read_only" ? "Close editor" : "Cancel"}
                </button>
              </div>
            )}
          </>
        )}
      </form>
      <div className="task-edit__live">
        <p className="task-edit__status" role="status">
          {message.error ? "" : message.text}
        </p>
        <p ref={messageRef} tabIndex={-1} className="task-edit__message" role="alert">
          {message.error ? message.text : ""}
        </p>
      </div>
    </div>
  );
}
