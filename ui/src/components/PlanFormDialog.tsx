import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent, ReactNode } from "react";

import {
  conflictingPlanFields,
  planWriteFailure,
  rebasePlanDraft,
  type PlanDraft,
  type PlanErrors,
  type PlanFieldSpec,
  type PlanItem,
  type PlanSpec,
} from "../lib/planForm";
import "./TaskFormFields.css";
import "./NewTaskDialog.css";
import "./TaskEditPanel.css";

/** A select field's choices, as the page knows them. */
export type PlanOptions =
  | { status: "loading" }
  | { status: "error" }
  | { status: "ready"; options: ReadonlyArray<{ value: string; label: string }>; whenEmpty?: ReactNode };

export interface PlanFormDialogProps<T extends PlanItem, C, P extends object> {
  spec: PlanSpec<T, C, P>;
  /** Edit this item (as the page last read it); absent: create. */
  item?: T;
  /** Create: starting values (e.g. the milestone a sprint is created on). */
  defaults?: PlanDraft;
  /** Keys already in the project, to refuse a duplicate before sending. */
  existingKeys: ReadonlyArray<string>;
  create: (body: C) => Promise<T>;
  /** PATCH with `If-Match` from `seen.version`. */
  update: (seen: T, patch: P) => Promise<T>;
  /** Re-read one item by key. */
  reload: (key: string) => Promise<T>;
  /** Choices for each `select` field, by field name. */
  options?: Record<string, PlanOptions>;
  /** Re-fetch the choices (after a refusal says they are stale, or a failed load). */
  onReloadOptions?: () => void;
  /** Shown under the fields on create. */
  createNote?: string;
  /** Created or saved. The page closes the dialog. */
  onDone: (item: T, created: boolean) => void;
  onCancel: () => void;
  /** A permission 403: the page stops offering write controls. */
  onReadOnly?: () => void;
}

type Phase = "editing" | "reviewing" | "saving" | "discard" | "read_only";

/**
 * "New milestone" / "Edit milestone" and "New sprint" / "Edit sprint"
 * (SPRINT-22) in a modal `<dialog>`, the BOARDUI-13 epic form's pattern: create
 * writes on "Create"; edit asks first ("Review changes" lists them, then "Save
 * changes" PATCHes with `If-Match`). A refusal keeps everything typed. A stale
 * save (412) re-reads, keeps the user's edits on top and shows the other
 * writer's value under each field both changed. A lost answer is settled by a
 * re-read: a create counts as ours only when every field matches what was sent.
 */
export function PlanFormDialog<T extends PlanItem, C, P extends object>({
  spec,
  item,
  defaults,
  existingKeys,
  create,
  update,
  reload,
  options = {},
  onReloadOptions,
  createNote,
  onDone,
  onCancel,
  onReadOnly,
}: PlanFormDialogProps<T, C, P>) {
  const creating = item === undefined;
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const formId = useId();
  const [base, setBase] = useState<T | undefined>(item);
  const initial = useRef<PlanDraft>(item ? spec.draftOf(item) : spec.empty(defaults));
  const [draft, setDraft] = useState<PlanDraft>(initial.current);
  const [errors, setErrors] = useState<PlanErrors>({});
  const [theirs, setTheirs] = useState<PlanErrors>({});
  const [phase, setPhase] = useState<Phase>("editing");
  const [message, setMessage] = useState<{ text: string; error: boolean }>({ text: "", error: false });
  const refs = useRef<Partial<Record<string, HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement | null>>>({});
  const reviewRef = useRef<HTMLDivElement>(null);
  const keepRef = useRef<HTMLButtonElement>(null);
  const messageRef = useRef<HTMLParagraphElement>(null);
  const done = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const fields = spec.fields.filter((f) => creating || !f.createOnly);
  const firstField = fields[0]?.name ?? "";
  const locks = spec.locked(base);
  const [focusTarget, setFocusTarget] = useState<string | null>(null);
  useEffect(() => {
    if (focusTarget === null) return;
    if (focusTarget === "@review") reviewRef.current?.focus();
    else if (focusTarget === "@keep") keepRef.current?.focus();
    else if (focusTarget === "@message") messageRef.current?.focus();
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
      setFocusTarget(firstField);
    }
    return () => {
      if (dialog?.open) dialog.close();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const busy = phase === "saving";
  const dirty = Object.keys(draft).some((f) => draft[f] !== initial.current[f]);
  const patch = base ? spec.buildPatch(base, draft) : ({} as P);
  const noun = spec.noun;
  const shownKey = creating ? draft.key.trim() : base?.key ?? "";

  const close = () => dialogRef.current?.close();
  const requestCancel = () => {
    if (busy) return;
    if (dirty && phase !== "discard" && phase !== "read_only") {
      setPhase("discard");
      setFocusTarget("@keep");
      return;
    }
    close();
  };
  const finish = (result: T) => {
    done.current = true;
    onDone(result, creating);
  };
  const change = (field: string, value: string) => {
    setDraft((prev) => ({ ...prev, [field]: value }));
    if (errors[field]) setErrors((prev) => ({ ...prev, [field]: undefined }));
  };
  const showError = (text: string, found: PlanErrors = {}) => {
    setErrors(found);
    setMessage({ text, error: true });
    setFocusTarget(fields.find((f) => found[f.name] !== undefined)?.name ?? "@message");
  };
  /** After a refusal or a stale save: the fresh item becomes the base; the user's edits stay on top. */
  const rebase = (fresh: T) => {
    const before = base ? spec.draftOf(base) : initial.current;
    const now = spec.draftOf(fresh);
    const next = rebasePlanDraft(draft, before, now);
    const nowLocked = spec.locked(fresh);
    // A field that can no longer change shows what is saved, not an edit that can't be sent.
    for (const f of Object.keys(nowLocked)) next[f] = now[f];
    const both = conflictingPlanFields(draft, before, now);
    for (const f of Object.keys(nowLocked)) delete both[f];
    setTheirs(both);
    setDraft(next);
    initial.current = now;
    setBase(fresh);
  };

  const fail = async (err: unknown, sent: C | P) => {
    const failure = planWriteFailure(err, spec, creating ? "created" : "saved", shownKey, draft.milestone ?? "");
    if (failure.reloadMilestones) onReloadOptions?.();
    if (failure.kind === "read_only") {
      onReadOnly?.();
      setPhase("read_only");
      setMessage({ text: failure.message, error: true });
      setFocusTarget("@message");
      return;
    }
    let text = failure.message;
    if (failure.kind === "unknown") {
      // The write may have landed: decide by what the server holds now, never by guessing.
      try {
        const found = await reload(shownKey);
        if (!mounted.current) return;
        if (creating) {
          if (spec.sameAsSent(found, sent as C)) return finish(found);
          text = `No response from the Spec Server, and ${noun} ${shownKey} now exists with different values. Pick another key, or close this and look at it.`;
        } else {
          if (spec.patchLanded(found, sent as P)) return finish(found);
          rebase(found);
          text = `No response from the Spec Server, and your changes are not saved. Review and save again.`;
        }
      } catch (again) {
        if (!mounted.current) return;
        if (creating && (again as { status?: number }).status === 404) {
          text = `No response from the Spec Server, and ${noun} ${shownKey} doesn't exist, so it was probably not created. Try again.`;
        } else {
          text = `${failure.message} It couldn't be checked: close this and reload the page before trying again.`;
        }
      }
    } else if (failure.reread && base) {
      try {
        const fresh = await reload(base.key);
        if (!mounted.current) return;
        rebase(fresh);
      } catch {
        if (!mounted.current) return;
        // Keep the old base and never claim a reload that failed.
        text =
          failure.kind === "stale"
            ? `Not saved: ${noun} ${base.key} changed since you opened it, and loading the latest version failed. Close this and reopen it.`
            : `${spec.Noun} ${base.key} can't take this change now, and loading the latest version failed. Close this and reopen it. Nothing was saved.`;
      }
    }
    setPhase("editing");
    showError(text, failure.fields);
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || phase === "read_only") return;
    const found = spec.validate(draft, base, creating ? existingKeys : []);
    // A native date input holding a half-typed date reports value "" (badInput): never send that as "no date".
    for (const f of fields) {
      const el = refs.current[f.name];
      if (f.type === "date" && !locks[f.name] && el instanceof HTMLInputElement && el.validity?.badInput) found[f.name] = "Finish the date or clear it.";
    }
    const bad = fields.filter((f) => found[f.name] !== undefined).map((f) => f.label);
    if (bad.length > 0) {
      showError(`Fix ${bad.length} ${bad.length === 1 ? "field" : "fields"}: ${bad.join(", ")}.`, found);
      return;
    }
    setErrors({});
    if (!creating) {
      if (Object.keys(patch).length === 0) {
        setMessage({ text: "No changes to review.", error: false });
        return;
      }
      setMessage({ text: "", error: false });
      setPhase("reviewing");
      setFocusTarget("@review");
      return;
    }
    setPhase("saving");
    setMessage({ text: `Creating ${noun}…`, error: false });
    const body = spec.buildCreate(draft);
    try {
      const created = await create(body);
      if (!mounted.current) return;
      finish(created);
    } catch (err) {
      if (!mounted.current) return;
      await fail(err, body);
    }
  };

  const save = async () => {
    if (!base || busy) return;
    setPhase("saving");
    setMessage({ text: "Saving…", error: false });
    const sent = patch;
    try {
      const updated = await update(base, sent);
      if (!mounted.current) return;
      finish(updated);
    } catch (err) {
      if (!mounted.current) return;
      await fail(err, sent);
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDialogElement>) => {
    if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    if (busy) return;
    if (phase === "reviewing" || phase === "discard") {
      setPhase("editing");
      setFocusTarget(firstField);
      return;
    }
    requestCancel();
  };

  const field = (f: PlanFieldSpec) => {
    const id = `${formId}-${f.name}`;
    const lock = locks[f.name];
    const choice = f.type === "select" ? options[f.name] ?? { status: "loading" as const } : null;
    const extra = choice?.status === "error" || (choice?.status === "ready" && choice.options.length === 0 && choice.whenEmpty);
    const describedBy =
      [theirs[f.name] !== undefined ? `${id}-theirs` : "", lock ? `${id}-lock` : f.hint ? `${id}-hint` : "", extra ? `${id}-extra` : "", errors[f.name] ? `${id}-error` : ""]
        .filter(Boolean)
        .join(" ") || undefined;
    const readOnly = busy || phase === "read_only" || lock !== undefined;
    const common = {
      id,
      "aria-invalid": errors[f.name] ? true : undefined,
      "aria-describedby": describedBy,
      "aria-required": f.required && !lock ? true : undefined,
    } as const;
    const ref = (el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement | null) => {
      refs.current[f.name] = el;
    };
    let control: ReactNode;
    if (f.type === "textarea") {
      control = (
        <textarea ref={ref} className="task-form__textarea" rows={f.rows} value={draft[f.name]} readOnly={readOnly} maxLength={f.max * 2} onChange={(e) => change(f.name, e.currentTarget.value)} {...common} />
      );
    } else if (f.type === "select" && lock) {
      // Locked: a read-only text box, not a select that opens and snaps back (mobile pickers).
      const current = draft[f.name];
      const label = choice?.status === "ready" ? choice.options.find((o) => o.value === current)?.label : undefined;
      control = <input ref={ref} className="task-form__input" type="text" readOnly value={label ?? current} {...common} />;
    } else if (f.type === "select") {
      const current = draft[f.name];
      const list = choice?.status === "ready" ? choice.options : [];
      const opts = [...list];
      // What is chosen always shows, even when the list lacks it (a closed milestone on an old sprint).
      if (current !== "" && !opts.some((o) => o.value === current)) opts.unshift({ value: current, label: choice?.status === "ready" ? `${current} (not open)` : current });
      control = (
        <select
          ref={ref}
          className="task-form__select"
          value={current}
          aria-disabled={readOnly || undefined}
          onChange={(e) => {
            if (!readOnly) change(f.name, e.currentTarget.value);
          }}
          {...common}
        >
          <option value="">{choice?.status === "loading" ? "Loading milestones…" : `Choose a ${f.label.toLowerCase()}…`}</option>
          {opts.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
      );
    } else {
      control = (
        <input
          ref={ref}
          className="task-form__input"
          type={f.type === "date" ? "date" : "text"}
          // A browser without a date picker shows a text box: say what to type.
          placeholder={f.type === "date" ? "YYYY-MM-DD" : undefined}
          pattern={f.type === "date" ? "\\d{4}-\\d{2}-\\d{2}" : undefined}
          min={f.name === "end_date" && draft.start_date ? draft.start_date : undefined}
          autoComplete="off"
          spellCheck={f.name === "key" ? false : undefined}
          autoCapitalize={f.name === "key" ? "off" : undefined}
          value={draft[f.name]}
          readOnly={readOnly}
          maxLength={f.type === "date" ? 10 : f.max * 2}
          onChange={(e) => change(f.name, e.currentTarget.value)}
          {...common}
        />
      );
    }
    return (
      <div className="task-form__field" key={f.name}>
        <label className="task-form__label" htmlFor={id}>
          {f.label}
          {f.required && !lock && (
            <span className="task-form__required" aria-hidden="true">
              {" "}
              (required)
            </span>
          )}
        </label>
        {control}
        {theirs[f.name] !== undefined && (
          <p className="task-form__hint task-form__hint--theirs" id={`${id}-theirs`}>
            <span className="task-form__label">Now saved: </span>
            {theirs[f.name] === "" ? "(empty)" : theirs[f.name]}
          </p>
        )}
        {lock ? (
          <p className="task-form__hint" id={`${id}-lock`}>
            {lock}
          </p>
        ) : (
          f.hint && (
            <p className="task-form__hint" id={`${id}-hint`}>
              {f.hint}
            </p>
          )
        )}
        {choice?.status === "error" && (
          <div className="task-form__hint" id={`${id}-extra`}>
            Couldn't load the milestones.{" "}
            {onReloadOptions && (
              <button type="button" className="task-form-dialog__button" onClick={onReloadOptions}>
                Try again
              </button>
            )}
          </div>
        )}
        {choice?.status === "ready" && choice.options.length === 0 && choice.whenEmpty && (
          <div className="task-form__hint" id={`${id}-extra`}>
            {choice.whenEmpty}
          </div>
        )}
        {errors[f.name] && (
          <p className="task-form__error" id={`${id}-error`}>
            {errors[f.name]}
          </p>
        )}
      </div>
    );
  };

  const lines = base ? spec.describe(base, draft) : [];
  const heading = creating ? `New ${noun}` : `Edit ${noun} ${base?.key ?? ""}`;
  const reviewing = phase === "reviewing" || (phase === "saving" && !creating);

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
          {reviewing ? (
            <div ref={reviewRef} className="task-edit__review" role="group" aria-labelledby={`${formId}-review`} tabIndex={-1}>
              <p className="task-edit__question" id={`${formId}-review`}>
                Save {lines.length === 1 ? "this change" : `these ${lines.length} changes`} to {noun} {base?.key}?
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
                If someone else has changed this {noun} since you opened it, nothing is saved and you'll see their version.
              </p>
            </div>
          ) : (
            <div className="task-form__fields">{fields.map(field)}</div>
          )}
          {creating && createNote && <p className="task-form-dialog__note">{createNote}</p>}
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
              {creating ? `Discard this new ${noun}? What you typed will be lost.` : `Discard your changes to this ${noun}?`}
            </p>
            <div className="task-form-dialog__buttons">
              <button
                ref={keepRef}
                type="button"
                className="task-form-dialog__button"
                onClick={() => {
                  setPhase("editing");
                  setFocusTarget(firstField);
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
            {reviewing ? (
              <>
                <button type="button" className="task-form-dialog__button task-form-dialog__button--primary" aria-disabled={busy || undefined} onClick={() => void save()}>
                  {busy ? "Saving…" : "Save changes"}
                </button>
                <button
                  type="button"
                  className="task-form-dialog__button"
                  aria-disabled={busy || undefined}
                  onClick={() => {
                    if (busy) return;
                    setPhase("editing");
                    setFocusTarget(firstField);
                  }}
                >
                  Back
                </button>
              </>
            ) : (
              <>
                {phase !== "read_only" && (
                  <button type="submit" className="task-form-dialog__button task-form-dialog__button--primary" aria-disabled={busy || undefined}>
                    {creating ? (busy ? "Creating…" : `Create ${noun}`) : "Review changes"}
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
