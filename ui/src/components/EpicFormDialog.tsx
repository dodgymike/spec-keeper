import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";

import type { Epic } from "../api/types";
import {
  EMPTY_EPIC,
  EPIC_TITLE_MAX,
  buildEpicCreate,
  buildEpicPatch,
  conflictingFields,
  describeEpicChanges,
  draftFromEpic,
  rebaseEpicDraft,
  tldrPreview,
  validateEpic,
  type EpicDraft,
  type EpicErrors,
  type EpicField,
} from "../lib/epicForm";
import { epicWriteFailure } from "../lib/epicWriteFailure";
import type { SprintChoices } from "../lib/sprintChoice";
import type { TaskWriteRecovery } from "../lib/taskForm";
import { EpicSprintsField, type EpicSprintsEdit } from "./EpicSprintsField";
import "./TaskFormFields.css";
import "./NewTaskDialog.css";
import "./TaskEditPanel.css";

export interface EpicFormDialogProps {
  /** Edit this epic (as the page last read it); absent: create a new one. */
  epic?: Epic;
  /** Keys already in the project, to refuse a duplicate before sending. */
  existingKeys: ReadonlyArray<string>;
  /** `POST .../epics`. */
  create: (body: { key: string; title: string; description?: string; sprints?: string[] }) => Promise<Epic>;
  /** `PATCH .../epics/{key}` after a re-read (`updateEpic`): rejects with `EpicStaleError` when it moved. */
  update: (seen: Epic, patch: { title?: string; description?: string | null }) => Promise<Epic>;
  /** Re-read one epic. */
  reload: (key: string) => Promise<Epic>;
  /** Whether the project has a client (new epics use it): only changes the create note. */
  projectHasClient?: boolean;
  /**
   * SPRINT-17: the project's joinable sprints. With it the form shows a
   * Sprints field: on create the starting set (sent with the create); on edit
   * chips written at once through `sprintWrites`. Absent: no Sprints field.
   */
  sprints?: SprintChoices;
  /** Edit mode's immediate sprint writes; required for the field in edit mode. */
  sprintWrites?: Omit<EpicSprintsEdit, "kind" | "epic">;
  /** Created or saved. The page closes the dialog (and shows `advisoriesOf(epic)`). */
  onDone: (epic: Epic) => void;
  onCancel: () => void;
  onRecovery?: (recovery: TaskWriteRecovery | "reload_epic") => void;
}

type Phase = "editing" | "reviewing" | "saving" | "discard" | "read_only";

const ORDER: readonly EpicField[] = ["key", "title", "tldr", "details"];
const LABELS: Record<EpicField, string> = { key: "Key", title: "Title", tldr: "TL;DR", details: "Details" };

/**
 * "New epic" and "Edit epic" (BOARDUI-13) in a modal `<dialog>`. Fields: Key
 * (create only; an epic's key never changes), Title, TL;DR and Details. The
 * API has no TL;DR field: TL;DR is the description's first paragraph and
 * Details the rest (`lib/epicForm.ts`), and the form previews what the card
 * will show. Create writes on "Create epic". Edit asks first: "Review changes"
 * lists them, then "Save changes" re-reads the epic and writes nothing if what
 * it would change moved (epics have no version: this narrows the race, it is
 * not a lock).
 */
export function EpicFormDialog({
  epic,
  existingKeys,
  create,
  update,
  reload,
  onDone,
  onCancel,
  onRecovery,
  projectHasClient = false,
  sprints,
  sprintWrites,
}: EpicFormDialogProps) {
  const creating = epic === undefined;
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const formId = useId();
  const [base, setBase] = useState<Epic | undefined>(epic);
  const [draft, setDraft] = useState<EpicDraft>(() => (epic ? draftFromEpic(epic) : EMPTY_EPIC));
  const [errors, setErrors] = useState<EpicErrors>({});
  // SPRINT-17: the new epic's starting sprints, and a sprint refusal of the create.
  const [createSprints, setCreateSprints] = useState<string[]>([]);
  const [sprintError, setSprintError] = useState<string | undefined>(undefined);
  // Edit mode: a sprint chip write landed in this dialog. It is already saved, whatever happens to the form.
  const [sprintsSaved, setSprintsSaved] = useState(false);
  const [phase, setPhase] = useState<Phase>("editing");
  const [message, setMessage] = useState<{ text: string; error: boolean }>({ text: "", error: false });
  // After a stale refusal: the other writer's value of each field the user also edited, shown under it.
  const [theirs, setTheirs] = useState<Partial<Record<EpicField, string>>>({});
  // Upper-casing the Key re-sets a controlled value, which would send the caret to the end: restore it.
  const keyCaret = useRef<[number, number] | null>(null);
  useLayoutEffect(() => {
    const el = refs.current.key;
    if (keyCaret.current && el instanceof HTMLInputElement) el.setSelectionRange(...keyCaret.current);
    keyCaret.current = null;
  });
  const refs = useRef<Partial<Record<EpicField, HTMLInputElement | HTMLTextAreaElement | null>>>({});
  const reviewRef = useRef<HTMLDivElement>(null);
  const keepRef = useRef<HTMLButtonElement>(null);
  const messageRef = useRef<HTMLParagraphElement>(null);
  const done = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    // Set on every mount: StrictMode (dev) mounts, cleans up and mounts again.
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const sprintsRef = useRef<HTMLDivElement>(null);
  const [focusTarget, setFocusTarget] = useState<EpicField | "review" | "keep" | "message" | "sprints" | null>(null);
  useEffect(() => {
    if (focusTarget === null) return;
    if (focusTarget === "sprints") sprintsRef.current?.querySelector<HTMLElement>("select")?.focus();
    else if (focusTarget === "review") reviewRef.current?.focus();
    else if (focusTarget === "keep") keepRef.current?.focus();
    else if (focusTarget === "message") messageRef.current?.focus();
    else refs.current[focusTarget]?.focus();
    setFocusTarget(null);
  }, [focusTarget]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) {
      if (typeof dialog.showModal !== "function") {
        onCancel();
        return;
      }
      dialog.showModal();
      setFocusTarget(creating ? "key" : "title");
    }
    return () => {
      if (dialog?.open) dialog.close();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const busy = phase === "saving";
  const initial = epic ? draftFromEpic(epic) : EMPTY_EPIC;
  const dirty = ORDER.some((f) => draft[f] !== initial[f]) || (creating && createSprints.length > 0);
  const patch = base ? buildEpicPatch(base, draft) : {};
  const preview = tldrPreview(draft);

  const close = () => dialogRef.current?.close();
  const requestCancel = () => {
    if (busy) return;
    if (dirty && phase !== "discard" && phase !== "read_only") {
      setPhase("discard");
      setFocusTarget("keep");
      return;
    }
    close();
  };
  const change = (field: EpicField, value: string, el?: HTMLInputElement | HTMLTextAreaElement) => {
    if (field === "key" && el && el.selectionStart !== null && el.selectionEnd !== null) keyCaret.current = [el.selectionStart, el.selectionEnd];
    setDraft((prev) => ({ ...prev, [field]: field === "key" ? value.toUpperCase() : value }));
    if (errors[field]) setErrors((prev) => ({ ...prev, [field]: undefined }));
  };
  const showErrors = (found: EpicErrors, text: string) => {
    setErrors(found);
    setMessage({ text, error: true });
    setFocusTarget(ORDER.find((f) => found[f] !== undefined) ?? "message");
  };

  const fail = async (err: unknown) => {
    const failure = epicWriteFailure(err, creating ? "created" : "saved", creating ? draft.key.trim() : base?.key ?? "");
    onRecovery?.(failure.recovery);
    setSprintError(failure.sprint);
    if (failure.recovery === "read_only") {
      setPhase("read_only");
      setMessage({ text: failure.message, error: true });
      setFocusTarget("message");
      return;
    }
    let text = failure.message;
    if (failure.kind === "unknown" && creating) {
      // A create whose answer was lost: if the key now exists with this title, it was ours.
      try {
        const found = await reload(draft.key.trim());
        if (!mounted.current) return;
        if (found.title === draft.title.trim()) {
          done.current = true;
          onDone(found);
          return;
        }
        text = `Epic ${found.key} exists now, with a different title. Pick another key, or close this and look at it.`;
      } catch {
        /* not found, or could not check: keep the message */
      }
    }
    if (failure.kind === "stale" && base) {
      try {
        const fresh = await reload(base.key);
        if (!mounted.current) return;
        setTheirs(conflictingFields(draft, base, fresh));
        setDraft(rebaseEpicDraft(draft, base, fresh));
        setBase(fresh);
      } catch {
        // Keep the old base (the next save re-reads again), and never claim a reload that failed.
        text = "Not saved: someone changed this epic, and loading their version failed. Copy anything you want to keep, then close and reopen the epic.";
      }
    }
    setPhase("editing");
    if (ORDER.some((f) => failure.fields[f] !== undefined)) showErrors(failure.fields, text);
    else if (failure.sprint) {
      setMessage({ text, error: true });
      setFocusTarget("sprints");
    }
    else {
      setMessage({ text, error: true });
      setFocusTarget("message");
    }
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || phase === "read_only") return;
    const keys = creating ? existingKeys : [];
    const found = validateEpic(draft, creating, keys);
    const names = ORDER.filter((f) => found[f] !== undefined).map((f) => LABELS[f]);
    if (names.length > 0) {
      showErrors(found, `Fix ${names.length} ${names.length === 1 ? "field" : "fields"}: ${names.join(", ")}.`);
      return;
    }
    setErrors({});
    setSprintError(undefined);
    if (!creating) {
      if (Object.keys(patch).length === 0) {
        setMessage({ text: sprintsSaved ? "Sprint changes are already saved. No other changes to review." : "No changes to review.", error: false });
        return;
      }
      setMessage({ text: "", error: false });
      setPhase("reviewing");
      setFocusTarget("review");
      return;
    }
    setPhase("saving");
    setMessage({ text: "Creating epic…", error: false });
    try {
      const body = buildEpicCreate(draft);
      const created = await create(createSprints.length > 0 ? { ...body, sprints: createSprints } : body);
      if (!mounted.current) return;
      done.current = true;
      onDone(created);
    } catch (err) {
      if (!mounted.current) return;
      await fail(err);
    }
  };

  const save = async () => {
    if (!base || busy) return;
    setPhase("saving");
    setMessage({ text: "Checking the epic and saving…", error: false });
    try {
      const updated = await update(base, patch);
      if (!mounted.current) return;
      done.current = true;
      onDone(updated);
    } catch (err) {
      if (!mounted.current) return;
      await fail(err);
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDialogElement>) => {
    if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    if (busy) return;
    if (phase === "reviewing" || phase === "discard") {
      setPhase("editing");
      setFocusTarget(phase === "discard" && creating ? "key" : "title");
      return;
    }
    requestCancel();
  };

  const input = (field: EpicField, props: { multiline?: boolean; rows?: number; hint?: string; maxLength: number; extraDescribedBy?: string }) => {
    const id = `${formId}-${field}`;
    const describedBy =
      [
        theirs[field] !== undefined ? `${id}-theirs` : "",
        props.hint ? `${id}-hint` : "",
        props.extraDescribedBy ?? "",
        errors[field] ? `${id}-error` : "",
      ]
        .filter(Boolean)
        .join(" ") || undefined;
    const common = {
      id,
      value: draft[field],
      readOnly: busy || phase === "read_only",
      "aria-invalid": errors[field] ? true : undefined,
      "aria-describedby": describedBy,
      maxLength: props.maxLength,
    } as const;
    return (
      <div className="task-form__field">
        <label className="task-form__label" htmlFor={id}>
          {LABELS[field]}
          {(field === "key" || field === "title") && (
            <span className="task-form__required" aria-hidden="true">
              {" "}
              (required)
            </span>
          )}
        </label>
        {props.multiline ? (
          <textarea
            ref={(el) => {
              refs.current[field] = el;
            }}
            className="task-form__textarea"
            rows={props.rows}
            onChange={(e) => change(field, e.currentTarget.value, e.currentTarget)}
            {...common}
          />
        ) : (
          <input
            ref={(el) => {
              refs.current[field] = el;
            }}
            className="task-form__input"
            type="text"
            autoComplete="off"
            spellCheck={field === "key" ? false : undefined}
            autoCapitalize={field === "key" ? "characters" : undefined}
            required={field === "key" || field === "title"}
            onChange={(e) => change(field, e.currentTarget.value, e.currentTarget)}
            {...common}
          />
        )}
        {theirs[field] !== undefined && (
          <p className="task-form__hint task-form__hint--theirs" id={`${id}-theirs`}>
            <span className="task-form__label">Now saved: </span>
            {theirs[field] === "" ? "(empty)" : theirs[field]}
          </p>
        )}
        {props.hint && (
          <p className="task-form__hint" id={`${id}-hint`}>
            {props.hint}
          </p>
        )}
        {errors[field] && (
          <p className="task-form__error" id={`${id}-error`}>
            {errors[field]}
          </p>
        )}
      </div>
    );
  };

  const lines = base ? describeEpicChanges(base, draft) : [];
  const heading = creating ? "New epic" : `Edit epic ${epic.key}`;

  return (
    <dialog
      ref={dialogRef}
      className="task-form-dialog"
      aria-labelledby={titleId}
      onKeyDown={onKeyDown}
      onCancel={(event) => {
        if (busy || (dirty && phase !== "discard" && phase !== "read_only")) {
          event.preventDefault();
          requestCancel();
        }
      }}
      onClose={() => {
        if (dialogRef.current?.open) return;
        if (!done.current) onCancel();
      }}
    >
      <form className="task-form-dialog__form" noValidate onSubmit={submit} aria-busy={busy}>
        <header className="task-form-dialog__header">
          <h2 className="task-form-dialog__title" id={titleId}>
            {heading}
          </h2>
        </header>
        <div className="task-form-dialog__body">
          {phase === "reviewing" || (phase === "saving" && !creating) ? (
            <div ref={reviewRef} className="task-edit__review" role="group" aria-labelledby={`${formId}-review`} tabIndex={-1}>
              <p className="task-edit__question" id={`${formId}-review`}>
                Save {lines.length === 1 ? "this change" : `these ${lines.length} changes`} to epic {epic?.key}?
              </p>
              <dl className="task-edit__changes">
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
              <p className="task-edit__consequence">
                Save checks the epic first. If someone has changed its title, TL;DR or details since you opened it, nothing
                is saved. Two saves at the same moment can still overwrite each other.
              </p>
            </div>
          ) : (
            <div className="task-form__fields">
              {creating && input("key", { maxLength: 32, hint: "Capital letters, digits, - or _, e.g. BRAND. Can't be changed later." })}
              {input("title", { maxLength: EPIC_TITLE_MAX * 2 })}
              {input("tldr", {
                multiline: true,
                rows: 2,
                hint: "One short paragraph. Its first sentence shows on the epic card.",
                maxLength: 32768,
                extraDescribedBy: `${formId}-preview`,
              })}
              {input("details", { multiline: true, rows: 6, maxLength: 32768 })}
              <p className="task-form__hint" id={`${formId}-preview`}>
                <span className="task-form__label">Card shows: </span>
                {preview === "" ? "nothing" : draft.tldr.trim() === "" ? `${preview} (from Details)` : preview}
              </p>
              {sprints && (creating || (sprintWrites && base)) && (
                <div ref={sprintsRef}>
                  <EpicSprintsField
                    mode={
                      creating || !base || !sprintWrites
                        ? {
                            kind: "create",
                            value: createSprints,
                            onChange: (next) => {
                              setCreateSprints(next);
                              setSprintError(undefined);
                            },
                          }
                        : {
                            kind: "edit",
                            epic: base,
                            ...sprintWrites,
                            onChanged: (changed) => {
                              setSprintsSaved(true);
                              sprintWrites.onChanged(changed);
                            },
                          }
                    }
                    choices={sprints}
                    disabled={busy || phase === "read_only"}
                    error={sprintError}
                  />
                </div>
              )}
            </div>
          )}
          {creating && (
            <p className="task-form-dialog__note">
              {projectHasClient ? "New epics start in Backlog and use the project's client." : "New epics start in Backlog."}
            </p>
          )}
        </div>
        <div className="task-form-dialog__live">
          <p className="task-form-dialog__status" role="status">
            {message.error ? "" : message.text}
          </p>
          <p ref={messageRef} tabIndex={-1} className="task-form-dialog__message" role="alert">
            {message.error ? message.text : ""}
          </p>
        </div>
        {phase === "discard" ? (
          <div className="task-form-dialog__discard" role="group" aria-labelledby={`${formId}-discard`}>
            <p className="task-form-dialog__question" id={`${formId}-discard`}>
              {creating
                ? "Discard this new epic? What you typed will be lost."
                : sprintsSaved
                  ? "Discard your title and text changes? Sprint changes are already saved."
                  : "Discard your changes to this epic?"}
            </p>
            <div className="task-form-dialog__buttons">
              <button
                ref={keepRef}
                type="button"
                className="task-form-dialog__button"
                onClick={() => {
                  setPhase("editing");
                  setFocusTarget(creating ? "key" : "title");
                }}
              >
                Keep editing
              </button>
              <button type="button" className="task-form-dialog__button task-form-dialog__button--danger" onClick={close}>
                Discard
              </button>
            </div>
          </div>
        ) : (
          <div className="task-form-dialog__buttons task-form-dialog__footer">
            {phase === "reviewing" || (phase === "saving" && !creating) ? (
              <>
                <button
                  type="button"
                  className="task-form-dialog__button task-form-dialog__button--primary"
                  aria-disabled={busy || undefined}
                  onClick={() => void save()}
                >
                  {busy ? "Saving…" : "Save changes"}
                </button>
                <button
                  type="button"
                  className="task-form-dialog__button"
                  aria-disabled={busy || undefined}
                  onClick={() => {
                    if (busy) return;
                    setPhase("editing");
                    setFocusTarget("title");
                  }}
                >
                  Back
                </button>
              </>
            ) : (
              <>
                {phase !== "read_only" && (
                  <button type="submit" className="task-form-dialog__button task-form-dialog__button--primary" aria-disabled={busy || undefined}>
                    {creating ? (busy ? "Creating…" : "Create epic") : "Review changes"}
                  </button>
                )}
                <button type="button" className="task-form-dialog__button" onClick={requestCancel} aria-disabled={busy || undefined}>
                  {phase === "read_only" ? "Close" : "Cancel"}
                </button>
              </>
            )}
          </div>
        )}
      </form>
    </dialog>
  );
}
