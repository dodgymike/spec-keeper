import { forwardRef, useImperativeHandle, useRef } from "react";

import type { Epic, Project } from "../api/types";
import { clientName, type ClientNames } from "../lib/clientCascade";
import {
  COMPONENT_MAX,
  DESCRIPTION_MAX,
  PRIORITIES,
  TITLE_MAX,
  epicBillsElsewhere,
  type FieldErrors,
  type TaskDraft,
  type TaskField,
} from "../lib/taskForm";
import "./TaskFormFields.css";

export interface TaskFormFieldsProps {
  /** Prefix for the controls' ids; unique per form on the page (`useId`). */
  idPrefix: string;
  draft: TaskDraft;
  onChange: (field: TaskField, value: string) => void;
  errors: FieldErrors;
  epics: ReadonlyArray<Epic>;
  project: Pick<Project, "client_id"> | null;
  clientNames: ClientNames;
  /** Whether the caller holds billing here (`useRateAccess`); null while unknown. Only changes the epic note. */
  billing: boolean | null;
  /** Components already used in the project: offered as suggestions, any text is allowed. */
  components: ReadonlyArray<string>;
  /** While a write runs: nothing can be changed, but focus stays where it is. */
  readOnly: boolean;
  /**
   * BOARDUI-12 edit mode: the task's current epic and its own client override.
   * The billing hint then shows only when the epic CHANGES and that changes
   * which client the task bills to (a task with its own client keeps it).
   */
  edit?: { epicKey: string; ownClient: string | null };
}

/** Focus one control by field name (the first invalid one after a failed submit). */
export interface TaskFormFieldsHandle {
  focus: (field: TaskField) => void;
}

/**
 * The task fields (BOARDUI-11 create, reused by the BOARDUI-12 edit mode):
 * title, description, epic, priority, component. Every control has a visible
 * label; an error is tied to its control with `aria-describedby` and
 * `aria-invalid`. Sprints (SPRINT-5's `sprint_key`) will be a select after Epic.
 */
export const TaskFormFields = forwardRef<TaskFormFieldsHandle, TaskFormFieldsProps>(function TaskFormFields(
  { idPrefix, draft, onChange, errors, epics, project, clientNames, billing, components, readOnly, edit },
  ref,
) {
  const refs = useRef<Partial<Record<TaskField, HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement | null>>>({});
  useImperativeHandle(ref, () => ({ focus: (field) => refs.current[field]?.focus() }), []);
  const id = (field: TaskField) => `${idPrefix}-${field}`;
  const errorId = (field: TaskField) => `${idPrefix}-${field}-error`;
  const hintId = (field: TaskField) => `${idPrefix}-${field}-hint`;
  const describedBy = (field: TaskField, hint = false) =>
    [hint ? hintId(field) : "", errors[field] ? errorId(field) : ""].filter(Boolean).join(" ") || undefined;
  const error = (field: TaskField) =>
    errors[field] ? (
      <p className="task-form__error" id={errorId(field)}>
        {errors[field]}
      </p>
    ) : null;

  const epic = draft.epicKey === "" ? null : epics.find((e) => e.key === draft.epicKey) ?? null;
  const moved = edit !== undefined && draft.epicKey !== edit.epicKey;
  const elsewhere = edit === undefined ? epicBillsElsewhere(epic, project) : moved && edit.ownClient === null ? epicBillsElsewhere(epic, project) : null;
  const sortedEpics = [...epics].sort((a, b) => a.key.localeCompare(b.key));

  return (
    <div className="task-form__fields">
      <div className="task-form__field">
        <label className="task-form__label" htmlFor={id("title")}>
          Title <span className="task-form__required" aria-hidden="true">
            (required)
          </span>
        </label>
        <input
          ref={(el) => {
            refs.current.title = el;
          }}
          id={id("title")}
          className="task-form__input"
          type="text"
          value={draft.title}
          onChange={(e) => onChange("title", e.currentTarget.value)}
          readOnly={readOnly}
          required
          aria-required="true"
          aria-invalid={errors.title ? true : undefined}
          aria-describedby={describedBy("title")}
          maxLength={TITLE_MAX * 2}
          autoComplete="off"
        />
        {error("title")}
      </div>

      <div className="task-form__field">
        <label className="task-form__label" htmlFor={id("description")}>
          Description
        </label>
        <textarea
          ref={(el) => {
            refs.current.description = el;
          }}
          id={id("description")}
          className="task-form__textarea"
          value={draft.description}
          onChange={(e) => onChange("description", e.currentTarget.value)}
          readOnly={readOnly}
          rows={5}
          aria-invalid={errors.description ? true : undefined}
          aria-describedby={describedBy("description")}
          maxLength={DESCRIPTION_MAX * 2}
        />
        {error("description")}
      </div>

      <div className="task-form__row">
        <div className="task-form__field task-form__field--wide">
          <label className="task-form__label" htmlFor={id("epicKey")}>
            Epic
          </label>
          <select
            ref={(el) => {
              refs.current.epicKey = el;
            }}
            id={id("epicKey")}
            className="task-form__select"
            value={draft.epicKey}
            onChange={(e) => {
              if (!readOnly) onChange("epicKey", e.currentTarget.value);
            }}
            aria-disabled={readOnly || undefined}
            aria-invalid={errors.epicKey ? true : undefined}
            aria-describedby={describedBy("epicKey", elsewhere !== null)}
          >
            <option value="">No epic</option>
            {/* A draft epic the list no longer has stays selectable, so the select shows what is chosen. */}
            {draft.epicKey !== "" && epic === null && <option value={draft.epicKey}>{draft.epicKey} (not found)</option>}
            {sortedEpics.map((e) => (
              <option key={e.public_id} value={e.key}>
                {e.key} – {e.title}
              </option>
            ))}
          </select>
          {elsewhere !== null && epic && (
            <p className="task-form__hint" id={hintId("epicKey")}>
              Tasks in {epic.key} bill to {clientName(elsewhere, clientNames)}, not to this project's client.
              {billing === true
                ? ""
                : edit
                  ? " Moving it there needs billing access on this project (manager or billing member)."
                  : " Adding one needs billing access on this project (manager or billing member)."}
            </p>
          )}
          {error("epicKey")}
        </div>

        <div className="task-form__field">
          <label className="task-form__label" htmlFor={id("priority")}>
            Priority
          </label>
          <select
            ref={(el) => {
              refs.current.priority = el;
            }}
            id={id("priority")}
            className="task-form__select"
            value={draft.priority}
            onChange={(e) => {
              if (!readOnly) onChange("priority", e.currentTarget.value);
            }}
            aria-disabled={readOnly || undefined}
            aria-invalid={errors.priority ? true : undefined}
            aria-describedby={describedBy("priority")}
          >
            <option value="">No priority</option>
            {PRIORITIES.map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
          </select>
          {error("priority")}
        </div>

        <div className="task-form__field">
          <label className="task-form__label" htmlFor={id("component")}>
            Component
          </label>
          <input
            ref={(el) => {
              refs.current.component = el;
            }}
            id={id("component")}
            className="task-form__input"
            type="text"
            value={draft.component}
            onChange={(e) => onChange("component", e.currentTarget.value)}
            readOnly={readOnly}
            list={components.length > 0 ? `${idPrefix}-components` : undefined}
            aria-invalid={errors.component ? true : undefined}
            aria-describedby={describedBy("component")}
            maxLength={COMPONENT_MAX * 2}
            autoComplete="off"
            placeholder="e.g. UI"
          />
          {components.length > 0 && (
            <datalist id={`${idPrefix}-components`}>
              {components.map((c) => (
                <option key={c} value={c} />
              ))}
            </datalist>
          )}
          {error("component")}
        </div>
      </div>
    </div>
  );
});
