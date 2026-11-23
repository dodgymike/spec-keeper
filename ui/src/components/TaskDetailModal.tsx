import { useEffect, useId, useMemo, useRef, useState } from "react";
import type { MouseEvent, PointerEvent, ReactNode } from "react";
import { getTask, listTaskRelations } from "../api/client";
import type { Epic, Project, Task, TaskRelation } from "../api/types";
import { clientName, describeClientSource, taskClient, type ClientNames } from "../lib/clientCascade";
import type { OverrideRecovery } from "../lib/clientOverride";
import { ClientOverrideEditor } from "./ClientOverrideEditor";
import { TaskEditPanel } from "./TaskEditPanel";
import type { TaskPatchBody } from "../api/tasksWrite";
import type { TaskWriteRecovery } from "../lib/taskForm";
import {
  describeRelation,
  describeTaskLoadError,
  formatTimestamp,
  sortNotesChronologically,
} from "../lib/taskDetail";
import { advisoriesOf, type Advisory } from "../lib/advisories";
import { sprintLabel, type SprintChoices } from "../lib/sprintChoice";
import { Actor } from "./Actor";
import { AdvisoryNotice, advisorySpeech } from "./AdvisoryNotice";
import { Badge } from "./Badge";
import "./TaskDetailModal.css";

/** See `TaskDetailModalProps.clientEdit`. */
export interface TaskClientEdit {
  save: (task: Task, next: string | null) => Promise<Task>;
  onRecovery?: (recovery: OverrideRecovery) => void;
}

/** See `TaskDetailModalProps.edit` (BOARDUI-12). */
export interface TaskEdit {
  /** `PATCH .../tasks/{id}` with `If-Match` from `task.version`; resolves to the updated task. */
  save: (task: Task, patch: TaskPatchBody) => Promise<Task>;
  onRecovery?: (recovery: TaskWriteRecovery) => void;
  /** Whether the caller holds billing here (`useRateAccess`); null while unknown. */
  billing: boolean | null;
  /** Components already used in the project, offered as suggestions. */
  components: ReadonlyArray<string>;
  /** Owners already on the project's tasks (Owner suggestions and spelling check). */
  owners: ReadonlyArray<string>;
  /** How to take a held task over from this page. */
  takeOverHint: string;
  /** A re-read or recovered save produced this record: the page updates its copy (card, list). */
  onFresh?: (task: Task) => void;
}

type Load<T> = { status: "loading" } | { status: "ready"; value: T } | { status: "error"; message: string };

export interface TaskDetailModalProps {
  slug: string;
  /** Validated task public_id (see `parseTaskParam`). */
  publicId: string;
  /** The task's LIST row, if the board has it: shown at once while the full record loads. */
  summary?: Task;
  epics: readonly Epic[];
  /** The task's project, for where an inherited client comes from (CLIENT-8). */
  project?: Pick<Project, "client_id"> | null;
  /** The project's client names (`useClientNames`). `idle` or absent: a task with no client shows no Client row. */
  clientNames?: ClientNames;
  /** Called once the dialog has closed (Escape, Close, or a backdrop click). */
  onClose: () => void;
  /**
   * BOARDUI-9: offer the client override editor in the Client row. Pass it only
   * to a caller who holds billing; `save` writes the override (with `If-Match`
   * from the task it is given) and resolves to the updated task.
   */
  clientEdit?: TaskClientEdit;
  /** BOARDUI-9: the page learned the caller has no billing here; the editor offers no Change button. */
  clientEditLocked?: boolean;
  /**
   * BOARDUI-12: offer "Edit" (title, description, epic, priority, component,
   * owner). Pass it only to a caller who may write; the server enforces it.
   */
  edit?: TaskEdit;
  /**
   * SPRINT-17: the project's joinable sprints (`useSprints`): the Sprint row's
   * names, and the edit mode's Sprint select. Absent: the row shows the key.
   */
  sprints?: SprintChoices;
  /** Controls shown under the badges, e.g. the Boards page's timer (TIME-7). */
  actions?: ReactNode;
  /** Initial fetch states; for render tests only (effects do not run under SSR). */
  initialDetail?: Load<Task>;
  initialRelations?: Load<TaskRelation[]>;
}

/**
 * Read-only full details of one task, in a native modal `<dialog>`
 * (`showModal()`: the page behind is inert, focus moves in, Escape closes).
 *
 * Opens immediately with the list row (`summary`), then fetches the DETAIL
 * record - list rows deliberately omit `notes` and `commits` - plus the
 * task's relations, which are a separate route. Every field renders as plain
 * text; nothing here is ever injected as HTML.
 */
export function TaskDetailModal({
  slug,
  publicId,
  summary,
  epics,
  project,
  clientNames,
  clientEdit,
  clientEditLocked = false,
  edit,
  sprints = { status: "loading" },
  onClose,
  actions,
  initialDetail = { status: "loading" },
  initialRelations = { status: "loading" },
}: TaskDetailModalProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const pointerDownOnBackdrop = useRef(false);
  const titleId = useId();
  const [detail, setDetail] = useState<Load<Task>>(initialDetail);
  const [relations, setRelations] = useState<Load<TaskRelation[]>>(initialRelations);
  const [attempt, setAttempt] = useState(0);
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");
  const copyTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const [loadedAt, setLoadedAt] = useState<string | null>(null);
  const bodyLabelId = useId();
  // BOARDUI-12: the record Edit was pressed on (its version is the If-Match), or null when not editing.
  const [editing, setEditing] = useState<Task | null>(null);
  const [cancelRequest, setCancelRequest] = useState(0);
  const [editStatus, setEditStatus] = useState("");
  // SPRINT-17: what the last save's response advised (it saved; this is a note, not an error).
  const [advisories, setAdvisories] = useState<ReadonlyArray<Advisory>>([]);
  // "Changes saved." describes one save: clear it once the record moves on (a refresh or another write).
  const savedVersion = useRef<number | null>(null);
  const editButtonRef = useRef<HTMLButtonElement>(null);
  const [focusEdit, setFocusEdit] = useState(false);
  // The page withdraws `edit` when a 403 makes it read-only; an open editor keeps it so it can say why.
  const lastEdit = useRef(edit);
  if (edit) lastEdit.current = edit;
  const activeEdit = editing ? edit ?? lastEdit.current : edit;
  useEffect(() => {
    if (!focusEdit) return;
    // Back on the Edit button; if editing was withdrawn (read-only), on Close.
    (editButtonRef.current ?? closeRef.current)?.focus();
    setFocusEdit(false);
  }, [focusEdit]);
  useEffect(() => () => clearTimeout(copyTimer.current), []);

  // Open once, on mount. Re-renders (e.g. the page's 30s refresh handing us a
  // fresh `summary`) never re-run this, so they cannot move focus.
  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) {
      if (typeof dialog.showModal !== "function") {
        // No <dialog> support: never leave a `?task=` the user cannot see or close.
        onClose();
        return;
      }
      dialog.showModal();
      closeRef.current?.focus();
    }
    return () => {
      if (dialog?.open) dialog.close();
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    setDetail({ status: "loading" });
    setRelations({ status: "loading" });
    getTask(slug, publicId).then(
      (task) => {
        if (cancelled) return;
        setDetail({ status: "ready", value: task });
        setLoadedAt(new Date().toISOString());
      },
      (error: unknown) => !cancelled && setDetail({ status: "error", message: describeTaskLoadError(error) }),
    );
    // Relations are a separate route; their failure never blanks the details.
    listTaskRelations(slug, publicId).then(
      (edges) => !cancelled && setRelations({ status: "ready", value: edges }),
      (error: unknown) => !cancelled && setRelations({ status: "error", message: describeTaskLoadError(error) }),
    );
    return () => {
      cancelled = true;
    };
  }, [slug, publicId, attempt]);

  const full = detail.status === "ready" ? detail.value : undefined;
  const task = full ?? summary;

  // The 30s page refresh hands us a fresh list row. When its version has moved
  // past the loaded record, refetch QUIETLY: the current content stays on
  // screen (and focus stays put) until the newer record replaces it.
  const summaryVersion = summary?.version;
  const fullVersion = full?.version;
  useEffect(() => {
    if (summaryVersion === undefined || fullVersion === undefined || summaryVersion <= fullVersion) return;
    let cancelled = false;
    // Settle BOTH before applying either: `setDetail` changes `fullVersion`,
    // which re-runs (and so cancels) this effect - applying the task first
    // would discard a relations response still in flight. A failed half keeps
    // its last good value and is retried only when the board's version next
    // moves (the "(loaded HH:MM UTC)" label beside Version shows the age).
    Promise.allSettled([getTask(slug, publicId), listTaskRelations(slug, publicId)]).then(([fresh, edges]) => {
      if (cancelled) return;
      if (edges.status === "fulfilled") setRelations({ status: "ready", value: edges.value });
      if (fresh.status === "fulfilled") {
        setDetail({ status: "ready", value: fresh.value });
        setLoadedAt(new Date().toISOString());
      }
    });
    return () => {
      cancelled = true;
    };
  }, [slug, publicId, summaryVersion, fullVersion]);
  useEffect(() => {
    if (savedVersion.current !== null && fullVersion !== undefined && fullVersion !== savedVersion.current) {
      savedVersion.current = null;
      setEditStatus("");
      setAdvisories([]);
    }
  }, [fullVersion]);
  const notes = useMemo(() => (full ? sortNotesChronologically(full.notes ?? []) : []), [full]);
  const epic = task?.epic_key ? epics.find((e) => e.key === task.epic_key) : undefined;
  const client = task ? taskClient(task, epic, project) : null;
  const showClient =
    client !== null && (client.id !== null || clientEdit !== undefined || (clientNames !== undefined && clientNames.status !== "idle"));
  // What a cleared task override would resolve to (its epic's, else the project's client).
  const inheritedClient = task ? taskClient({ client_id: null, effective_client_id: undefined }, epic, project).id : null;

  // After a failed client write: re-read the task QUIETLY (the current content,
  // and the editor's message, stay on screen until the newer record arrives).
  const reloadQuietly = () => {
    getTask(slug, publicId).then(
      (fresh) => {
        setDetail({ status: "ready", value: fresh });
        setLoadedAt(new Date().toISOString());
      },
      () => undefined,
    );
  };

  // While editing, every way out goes through the edit panel's Cancel (it asks before dropping changes).
  const requestClose = () => {
    if (editing) setCancelRequest((n) => n + 1);
    else dialogRef.current?.close();
  };

  // `close` fires for Escape, the Close button and the backdrop alike. Ignore
  // one that arrives while the dialog is open again (StrictMode's dev-only
  // mount/unmount/mount queues a stale close event).
  const handleClose = () => {
    if (dialogRef.current?.open) return;
    onClose();
  };

  // The dialog box has no padding of its own, so a click whose target is the
  // <dialog> itself landed on the backdrop. Require the press to START there
  // too, so a text selection dragged out of the content does not close it.
  const handlePointerDown = (event: PointerEvent<HTMLDialogElement>) => {
    pointerDownOnBackdrop.current = event.button === 0 && event.target === event.currentTarget;
  };
  const handleClick = (event: MouseEvent<HTMLDialogElement>) => {
    if (event.target === event.currentTarget && pointerDownOnBackdrop.current) requestClose();
    pointerDownOnBackdrop.current = false;
  };

  const copyId = async () => {
    try {
      await navigator.clipboard.writeText(publicId);
      setCopyState("copied");
    } catch {
      setCopyState("failed");
    }
    // Reset so a second copy is announced again.
    clearTimeout(copyTimer.current);
    copyTimer.current = setTimeout(() => setCopyState("idle"), 2000);
  };

  // Retry unmounts the error box (and the focused Retry button with it), so
  // park focus on Close first rather than letting it fall to the document.
  const retry = () => {
    closeRef.current?.focus();
    setAttempt((n) => n + 1);
  };

  const loadingSection = detail.status === "loading";

  return (
    <dialog
      ref={dialogRef}
      className="task-detail"
      aria-labelledby={titleId}
      onClose={handleClose}
      onCancel={(event) => {
        // A close request (Escape outside the edit panel, Android back) while editing: ask the panel.
        if (editing) {
          event.preventDefault();
          setCancelRequest((n) => n + 1);
        }
      }}
      onPointerDown={handlePointerDown}
      onClick={handleClick}
    >
      <div className="task-detail__surface">
        <header className="task-detail__header">
          <div className="task-detail__heading">
            <p className="task-detail__key">{task ? task.key ?? task.display_id : "Task"}</p>
            <h2 className="task-detail__title" id={titleId}>
              {task ? task.title : detail.status === "error" ? "Task details" : "Loading task…"}
            </h2>
            {task && (
              <div className="task-detail__badges">
                <Badge label={task.status} status={task.status} />
                {task.priority && <Badge label={task.priority} />}
                {task.epic_key && (
                  <span className="task-detail__epic">
                    {epic ? `${epic.key} – ${epic.title}` : task.epic_key}
                  </span>
                )}
              </div>
            )}
            {actions ? <div className="task-detail__actions">{actions}</div> : null}
          </div>
          <div className="task-detail__header-buttons">
            {edit && full && !editing && (
              // Shares Close's look on purpose: the header's two buttons are a pair.
              <button
                ref={editButtonRef}
                type="button"
                className="task-detail__close"
                onClick={() => {
                  setEditStatus("");
                  setAdvisories([]);
                  setEditing(full);
                }}
              >
                Edit<span className="sr-only"> task</span>
              </button>
            )}
            <button
              ref={closeRef}
              type="button"
              className={editing ? "task-detail__close task-detail__close--hidden" : "task-detail__close"}
              onClick={requestClose}
              aria-hidden={editing ? true : undefined}
              tabIndex={editing ? -1 : undefined}
            >
              Close
            </button>
            <p className="task-detail__edit-status" role="status">
              {editStatus}
            </p>
          </div>
        </header>

        {/* Focusable so keyboard users can scroll long journals with the arrow / Page keys. */}
        <div className="task-detail__body" tabIndex={0} role="region" aria-labelledby={bodyLabelId}>
          <span className="sr-only" id={bodyLabelId}>
            Task fields and journal
          </span>
          <div className="task-detail__id-row">
            <span className="task-detail__label">Public ID</span>
            <code className="task-detail__id">{publicId}</code>
            <button type="button" className="task-detail__copy" onClick={copyId}>
              Copy<span className="sr-only"> public ID</span>
            </button>
            <span className="task-detail__copy-status" role="status">
              {copyState === "copied" ? "Copied" : copyState === "failed" ? "Copy failed. Click the ID to select it." : ""}
            </span>
          </div>

          {!editing && advisories.length > 0 && (
            <AdvisoryNotice advisories={advisories} entity="task" subject={task?.display_id} />
          )}

          {detail.status === "error" && (
            <div className="task-detail__error" role="alert">
              <p>{detail.message}</p>
              <button type="button" className="task-detail__retry" onClick={retry}>
                Retry
              </button>
            </div>
          )}

          {editing && activeEdit && full && (
            <TaskEditPanel
              base={editing}
              latest={full}
              epics={epics}
              project={project ?? null}
              clientNames={clientNames ?? { status: "idle" }}
              billing={activeEdit.billing}
              components={activeEdit.components}
              sprints={sprints}
              save={activeEdit.save}
              reload={async () => {
                const fresh = await getTask(slug, publicId);
                setDetail((prev) => ({ status: "ready", value: prev.status === "ready" ? { ...prev.value, ...fresh } : fresh }));
                setLoadedAt(new Date().toISOString());
                activeEdit.onFresh?.(fresh);
                return fresh;
              }}
              owners={activeEdit.owners}
              takeOverHint={activeEdit.takeOverHint}
              withdrawn={edit === undefined}
              onSaved={(updated) => {
                // Read before the spread below: a copy carries none.
                const advised = advisoriesOf(updated);
                setAdvisories(advised);
                // A PATCH response may omit the journal; keep the loaded one.
                setDetail((prev) => ({ status: "ready", value: prev.status === "ready" ? { ...prev.value, ...updated } : updated }));
                setLoadedAt(new Date().toISOString());
                setEditing(null);
                savedVersion.current = updated.version;
                // The advisory rides in this always-mounted status region, so it is announced with the save.
                setEditStatus(advised.length > 0 ? `Changes saved. ${advisorySpeech(advised, "task")}` : "Changes saved.");
                setFocusEdit(true);
              }}
              onExit={() => {
                setEditing(null);
                setFocusEdit(true);
              }}
              onRecovery={activeEdit.onRecovery}
              cancelRequest={cancelRequest}
            />
          )}

          {task && !editing && (
            <dl className="task-detail__fields">
              {showClient && client && (
                <Field label="Client" wide={clientEdit !== undefined}>
                  {client.id === null || client.source === null ? (
                    "No client"
                  ) : (
                    <>
                      {clientName(client.id, clientNames)}
                      <span className="sr-only">, </span>
                      <span className="task-detail__client-source">
                        {describeClientSource(client.source, "task", task.epic_key)}
                      </span>
                    </>
                  )}
                  {clientEdit && clientEditLocked && (
                    <span className="task-detail__client-source">Billing access required to change clients.</span>
                  )}
                  {clientEdit && (
                    <ClientOverrideEditor
                      subject={{ level: "task", name: task.key ?? task.display_id }}
                      current={typeof task.client_id === "string" && task.client_id !== "" ? task.client_id : null}
                      inheritedId={inheritedClient}
                      names={clientNames ?? { status: "idle" }}
                      save={async (next) => {
                        const updated = await clientEdit.save(task, next);
                        // A PATCH response may omit the journal; keep the loaded one.
                        setDetail((prev) => ({
                          status: "ready",
                          value: prev.status === "ready" ? { ...prev.value, ...updated } : updated,
                        }));
                        setLoadedAt(new Date().toISOString());
                      }}
                      locked={clientEditLocked}
                      onRecovery={(recovery) => {
                        if (recovery === "reload") reloadQuietly();
                        clientEdit.onRecovery?.(recovery);
                      }}
                    />
                  )}
                </Field>
              )}
              {task.sprint !== undefined && (
                <Field label="Sprint">
                  {sprintLabel(task.sprint, sprints.status === "ready" ? sprints.sprints : [])}
                  {task.sprint && task.sprint_entered_at && formatTimestamp(task.sprint_entered_at) && (
                    <span className="task-detail__muted-inline"> (since {formatTimestamp(task.sprint_entered_at)})</span>
                  )}
                </Field>
              )}
              <Field label="Owner">{task.owner ?? "—"}</Field>
              <Field label="Lease expires">{formatTimestamp(task.lease_expires_at) ?? "—"}</Field>
              <Field label="Component">{task.component ?? "—"}</Field>
              <Field label="Tags">{Array.isArray(task.tags) && task.tags.length > 0 ? task.tags.join(", ") : "—"}</Field>
              <Field label="Created">{formatTimestamp(task.created_at) ?? "—"}</Field>
              <Field label="Updated">{formatTimestamp(task.updated_at) ?? "—"}</Field>
              <Field label="Completed">{formatTimestamp(task.completed_at) ?? "—"}</Field>
              <Field label="Version">
                {String(task.version)}
                {full && loadedAt && (
                  <span className="task-detail__muted-inline"> (loaded {formatTimestamp(loadedAt)})</span>
                )}
              </Field>
              {task.jira_issue_key && <Field label="Jira">{task.jira_issue_key}</Field>}
              {task.jira_sync_error && <Field label="Jira sync error">{task.jira_sync_error}</Field>}
            </dl>
          )}

          {task && !editing && (
            <>
              <TextSection title="Description" text={task.description} />
              <TextSection title="Status note" text={task.status_note} />
              {task.proof_cmd && (
                <section className="task-detail__section">
                  <h3 className="task-detail__section-title">Proof command</h3>
                  <pre className="task-detail__code">{task.proof_cmd}</pre>
                </section>
              )}
            </>
          )}

          <section className="task-detail__section" aria-busy={loadingSection}>
            <h3 className="task-detail__section-title">
              Notes{full && <span className="task-detail__count"> ({notes.length})</span>}
            </h3>
            {loadingSection && <p className="task-detail__muted">Loading notes…</p>}
            {detail.status === "error" && <p className="task-detail__muted">Notes unavailable.</p>}
            {full &&
              (notes.length === 0 ? (
                <p className="task-detail__muted">No notes.</p>
              ) : (
                <ol className="task-detail__notes">
                  {notes.map((note, index) => (
                    <li className="task-detail__note" key={`${note.created_at}-${index}`}>
                      <p className="task-detail__note-meta">
                        <Actor className="task-detail__note-author" verified={note.author} label={note.author_label} />
                        {" · "}
                        <time dateTime={note.created_at}>{formatTimestamp(note.created_at) ?? note.created_at}</time>
                      </p>
                      <p className="task-detail__text">{note.body}</p>
                    </li>
                  ))}
                </ol>
              ))}
          </section>

          <section className="task-detail__section" aria-busy={loadingSection}>
            <h3 className="task-detail__section-title">
              Commits{full && <span className="task-detail__count"> ({(full.commits ?? []).length})</span>}
            </h3>
            {loadingSection && <p className="task-detail__muted">Loading commits…</p>}
            {detail.status === "error" && <p className="task-detail__muted">Commits unavailable.</p>}
            {full &&
              ((full.commits ?? []).length === 0 ? (
                <p className="task-detail__muted">No commits.</p>
              ) : (
                <ul className="task-detail__commits">
                  {(full.commits ?? []).map((commit, index) => (
                    <li className="task-detail__commit" key={`${commit.sha}-${index}`}>
                      <code className="task-detail__sha">{commit.sha}</code>
                      {commit.repo && <span className="task-detail__muted"> {commit.repo}</span>}
                      {commit.test_summary && <p className="task-detail__text">{commit.test_summary}</p>}
                    </li>
                  ))}
                </ul>
              ))}
          </section>

          <section className="task-detail__section" aria-busy={relations.status === "loading"}>
            <h3 className="task-detail__section-title">
              Relations
              {relations.status === "ready" && (
                <span className="task-detail__count"> ({relations.value.length})</span>
              )}
            </h3>
            {relations.status === "loading" && <p className="task-detail__muted">Loading relations…</p>}
            {relations.status === "error" && (
              <p className="task-detail__muted">Relations unavailable: {relations.message}</p>
            )}
            {relations.status === "ready" &&
              (relations.value.length === 0 ? (
                <p className="task-detail__muted">No relations.</p>
              ) : (
                <ul className="task-detail__relations">
                  {relations.value.map((edge, index) => (
                    <li key={`${edge.direction}-${edge.kind}-${edge.task}-${index}`}>{describeRelation(edge)}</li>
                  ))}
                </ul>
              ))}
          </section>
        </div>
      </div>
    </dialog>
  );
}

function Field({ label, children, wide = false }: { label: string; children: ReactNode; wide?: boolean }) {
  return (
    <div className={wide ? "task-detail__field task-detail__field--wide" : "task-detail__field"}>
      <dt className="task-detail__label">{label}</dt>
      <dd className="task-detail__value">{children}</dd>
    </div>
  );
}

function TextSection({ title, text }: { title: string; text: string | null }) {
  if (!text || text.trim() === "") return null;
  return (
    <section className="task-detail__section">
      <h3 className="task-detail__section-title">{title}</h3>
      <p className="task-detail__text">{text}</p>
    </section>
  );
}
