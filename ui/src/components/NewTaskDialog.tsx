import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent } from "react";

import type { TaskCreateBody } from "../api/tasksWrite";
import type { Epic, Project, Task } from "../api/types";
import { clientName, type ClientNames } from "../lib/clientCascade";
import type { SprintChoices } from "../lib/sprintChoice";
import {
  EMPTY_DRAFT,
  FIELD_ORDER,
  buildCreateBody,
  epicBillsElsewhere,
  firstInvalid,
  taskWriteFailure,
  validateTaskDraft,
  type FieldErrors,
  type TaskDraft,
  type TaskField,
  type TaskWriteRecovery,
} from "../lib/taskForm";
import { TaskFormFields, type TaskFormFieldsHandle } from "./TaskFormFields";
import "./NewTaskDialog.css";

export interface NewTaskDialogProps {
  epics: ReadonlyArray<Epic>;
  project: Pick<Project, "client_id"> | null;
  clientNames: ClientNames;
  billing: boolean | null;
  components: ReadonlyArray<string>;
  /** Preselected epic key (the page's current epic filter), or "" for none. */
  initialEpicKey?: string;
  /** SPRINT-17: the project's joinable sprints (`useSprints`). */
  sprints: SprintChoices;
  /** Preselected sprint (a key or "backlog"), or "" for none. */
  initialSprint?: string;
  /** `POST .../tasks`; rejects with the write's typed error. */
  create: (body: TaskCreateBody) => Promise<Task>;
  /** After an unknown outcome: re-read; the task if it was created, null if not, undefined when it can't tell. */
  reconcile: (body: TaskCreateBody) => Promise<Task | null | undefined>;
  /**
   * The task exists (created, or found by `reconcile`). The page closes the
   * dialog, and shows any advisories the create carried (`advisoriesOf(task)`).
   */
  onCreated: (task: Task) => void;
  /** Closed without creating. */
  onCancel: () => void;
  /** A failed write asks the page to re-read the epics or the sprints, or to stop offering writes. */
  onRecovery?: (recovery: TaskWriteRecovery) => void;
}

type Phase =
  | { kind: "editing" }
  | { kind: "saving" }
  | { kind: "checking" }
  | { kind: "discard" }
  /** No write access: nothing more can be done here but close. */
  | { kind: "read_only" };

const FIELD_LABELS: Record<TaskField, string> = {
  title: "Title",
  description: "Description",
  epicKey: "Epic",
  priority: "Priority",
  component: "Component",
  sprint: "Sprint",
};

/** "Fix 1 field: Title." / "Fix 2 fields: Title, Epic." */
export function errorSummary(errors: FieldErrors): string {
  const names = FIELD_ORDER.filter((f) => errors[f] !== undefined).map((f) => FIELD_LABELS[f]);
  return names.length === 0 ? "" : `Fix ${names.length} ${names.length === 1 ? "field" : "fields"}: ${names.join(", ")}.`;
}

function isDirty(draft: TaskDraft, initialEpicKey: string, initialSprint: string): boolean {
  return (
    draft.sprint !== initialSprint ||
    draft.title.trim() !== "" ||
    draft.description.trim() !== "" ||
    draft.priority !== "" ||
    draft.component.trim() !== "" ||
    draft.epicKey !== initialEpicKey
  );
}

/**
 * "New task" (BOARDUI-11): a modal `<dialog>` with the task fields. Nothing is
 * written until "Create task". Focus starts in Title; after a refused submit it
 * moves to the first invalid field. Escape or Cancel on a form with typed text
 * asks before discarding it. While the create runs the dialog cannot be closed.
 *
 * When the answer is lost (network, 5xx) the task may exist: the dialog never
 * re-sends on its own; it asks the page to re-read (`reconcile`) and reports
 * what it found.
 */
export function NewTaskDialog({
  epics,
  project,
  clientNames,
  billing,
  components,
  initialEpicKey = "",
  sprints,
  initialSprint = "",
  create,
  reconcile,
  onCreated,
  onCancel,
  onRecovery,
}: NewTaskDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const fieldsRef = useRef<TaskFormFieldsHandle>(null);
  const keepRef = useRef<HTMLButtonElement>(null);
  const messageRef = useRef<HTMLParagraphElement>(null);
  const titleId = useId();
  const formId = useId();
  const [draft, setDraft] = useState<TaskDraft>({ ...EMPTY_DRAFT, epicKey: initialEpicKey, sprint: initialSprint });
  const [errors, setErrors] = useState<FieldErrors>({});
  const [phase, setPhase] = useState<Phase>({ kind: "editing" });
  const [message, setMessage] = useState<{ text: string; error: boolean }>({ text: "", error: false });
  /** After an unknown outcome found no task: the submit says "Create again". */
  const [retryAfterUnknown, setRetryAfterUnknown] = useState(false);
  /** Set once the task exists: the page unmounts the dialog, and its close must not count as a cancel. */
  const created = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    // Set on every mount: StrictMode (dev) mounts, cleans up and mounts again.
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
      fieldsRef.current?.focus("title");
    }
    return () => {
      if (dialog?.open) dialog.close();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (phase.kind === "discard") keepRef.current?.focus();
  }, [phase.kind]);

  const busy = phase.kind === "saving" || phase.kind === "checking";
  // Also in the footer note, so a screen-reader user who starts in Title hears it before submitting.
  const chosenEpic = draft.epicKey === "" ? null : epics.find((e) => e.key === draft.epicKey) ?? null;
  const billsTo = epicBillsElsewhere(chosenEpic, project);

  const close = () => dialogRef.current?.close();
  // Escape, Cancel and the Close button all come here.
  const requestCancel = () => {
    if (busy) return;
    if (phase.kind !== "discard" && phase.kind !== "read_only" && isDirty(draft, initialEpicKey, initialSprint)) {
      setPhase({ kind: "discard" });
      return;
    }
    close();
  };

  const change = (field: TaskField, value: string) => {
    setDraft((prev) => ({ ...prev, [field]: value }));
    // An error clears as soon as its field is edited; the others stay until the next submit.
    if (errors[field]) setErrors((prev) => ({ ...prev, [field]: undefined }));
  };

  const fail = (fields: FieldErrors, text: string) => {
    setErrors(fields);
    setMessage({ text, error: true });
    const first = firstInvalid(fields);
    if (first) fieldsRef.current?.focus(first);
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || phase.kind === "read_only") return;
    const found = validateTaskDraft(draft, epics);
    if (firstInvalid(found)) {
      fail(found, errorSummary(found));
      return;
    }
    const body = buildCreateBody(draft);
    setErrors({});
    setMessage({ text: "Creating task…", error: false });
    setPhase({ kind: "saving" });
    try {
      const task = await create(body);
      if (!mounted.current) return;
      created.current = true;
      onCreated(task);
    } catch (err) {
      if (!mounted.current) return;
      const failure = taskWriteFailure(err, "created");
      if (failure.recovery === "reconcile") {
        setPhase({ kind: "checking" });
        setMessage({ text: `${failure.message} Checking whether it was created…`, error: false });
        let existing: Task | null | undefined;
        try {
          existing = await reconcile(body);
        } catch {
          existing = undefined;
        }
        if (!mounted.current) return;
        if (existing) {
          created.current = true;
          onCreated(existing);
          return;
        }
        setPhase({ kind: "editing" });
        // "Create again" only after a definite "probably not created"; when it can't tell, looking comes first.
        setRetryAfterUnknown(existing === null);
        setMessage({
          text:
            existing === null
              ? "Not found in the task list, so probably not created. The list can lag a few seconds: if you create it again and two appear, delete one."
              : "Can't tell whether it was created: the task list shows more than one match, or can't be checked. Look for it on the board before creating it again. If two appear, delete one.",
          error: true,
        });
        messageRef.current?.focus();
        return;
      }
      onRecovery?.(failure.recovery);
      if (failure.recovery === "read_only") {
        setPhase({ kind: "read_only" });
        setMessage({ text: failure.message, error: true });
        // The submit button unmounts: put focus on the message, never on <body>.
        setTimeout(() => messageRef.current?.focus(), 0);
        return;
      }
      setPhase({ kind: "editing" });
      if (firstInvalid(failure.fields)) fail(failure.fields, failure.message);
      else {
        setMessage({ text: failure.message, error: true });
        messageRef.current?.focus();
      }
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="task-form-dialog"
      aria-labelledby={titleId}
      // Escape is handled on keydown, whose default action is the dialog's close request: preventing it
      // means Chrome's close watcher never fires, so a second Escape cannot force-close the dialog and
      // drop what was typed. Escape backs out one step: the discard question, then the dialog.
      onKeyDown={(event) => {
        // Ignore the Escape that cancels an IME composition.
        if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
        event.preventDefault();
        event.stopPropagation();
        if (phase.kind === "discard") {
          setPhase({ kind: "editing" });
          fieldsRef.current?.focus("title");
          return;
        }
        requestCancel();
      }}
      // Any other close request (e.g. Android's back gesture): never mid-write, and ask before dropping text.
      onCancel={(event) => {
        if (busy || (phase.kind !== "discard" && phase.kind !== "read_only" && isDirty(draft, initialEpicKey, initialSprint))) {
          event.preventDefault();
          requestCancel();
        }
      }}
      onClose={() => {
        if (dialogRef.current?.open) return;
        if (!created.current) onCancel();
      }}
    >
      <form id={formId} className="task-form-dialog__form" noValidate onSubmit={submit} aria-busy={busy}>
        <header className="task-form-dialog__header">
          <h2 className="task-form-dialog__title" id={titleId}>
            New task
          </h2>
        </header>
        <div className="task-form-dialog__body">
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
            readOnly={busy || phase.kind === "read_only"}
          />
          <p className="task-form-dialog__note">
            A new task starts in Created (todo), with no owner.
            {billsTo !== null ? ` It will bill to ${clientName(billsTo, clientNames)}.` : ""}
          </p>
        </div>
        <div className="task-form-dialog__live">
          <p className="task-form-dialog__status" role="status">
            {message.error ? "" : message.text}
          </p>
          <p
            ref={messageRef}
            tabIndex={-1}
            className="task-form-dialog__message"
            role="alert"
          >
            {message.error ? message.text : ""}
          </p>
        </div>
        {phase.kind === "discard" ? (
          <div className="task-form-dialog__discard" role="group" aria-labelledby={`${formId}-discard`}>
            <p className="task-form-dialog__question" id={`${formId}-discard`}>
              Discard this new task? What you typed will be lost.
            </p>
            <div className="task-form-dialog__buttons">
              <button ref={keepRef} type="button" className="task-form-dialog__button" onClick={() => {
                setPhase({ kind: "editing" });
                fieldsRef.current?.focus("title");
              }}>
                Keep editing
              </button>
              <button type="button" className="task-form-dialog__button task-form-dialog__button--danger" onClick={close}>
                Discard
              </button>
            </div>
          </div>
        ) : (
          <div className="task-form-dialog__buttons task-form-dialog__footer">
            {phase.kind !== "read_only" && (
              <button
                type="submit"
                className="task-form-dialog__button task-form-dialog__button--primary"
                aria-disabled={busy || undefined}
              >
                {phase.kind === "saving" ? "Creating…" : phase.kind === "checking" ? "Checking…" : retryAfterUnknown ? "Create again" : "Create task"}
              </button>
            )}
            <button type="button" className="task-form-dialog__button" onClick={requestCancel} aria-disabled={busy || undefined}>
              {phase.kind === "read_only" ? "Close" : "Cancel"}
            </button>
          </div>
        )}
      </form>
    </dialog>
  );
}
