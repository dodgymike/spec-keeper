/**
 * PORTAL-4: `/portal/projects/:slug/tasks/:publicId`, one piece of work.
 *
 * The task is named only by its lowercase `public_id`; an uppercase id in the
 * URL is redirected to the lowercase one, and anything that is not a UUID is
 * "not found" without a request. Relations and status history load on their
 * own: if either fails, that section says so and the rest of the page stays.
 */
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, Navigate, useParams } from "react-router-dom";
import {
  COMMENT_MAX,
  getPortalProject,
  getLatestPortalApproval,
  getPortalTask,
  isPublicId,
  listPortalEpics,
  listPortalRelations,
  listPortalStatusHistory,
  postPortalApproval,
  postPortalComment,
  type ApprovalDecision,
  type PortalApproval,
  type PortalEpic,
  type PortalNote,
  type PortalProject,
  type PortalRelation,
  type PortalStatusInterval,
  type PortalTask,
} from "./api";
import { ApiError } from "../api/client";
import {
  Crumbs,
  LoadError,
  Loading,
  NotFound,
  PageHeading,
  StatusPill,
  useDocumentTitle,
  useLoad,
  type Load,
} from "./common";
import { formatDate, formatDateTime, relationLabel, statusLabel } from "./format";

interface TaskData {
  project: PortalProject | null;
  epics: PortalEpic[];
  task: PortalTask;
}

async function loadTask(slug: string, publicId: string): Promise<TaskData> {
  const [task, project, epics] = await Promise.all([
    getPortalTask(slug, publicId),
    // The project name and workstream titles are labels only.
    getPortalProject(slug).catch(() => null),
    listPortalEpics(slug).catch(() => [] as PortalEpic[]),
  ]);
  return { task, project, epics };
}

export function PortalTaskPage() {
  const { slug = "", publicId = "" } = useParams();
  const lower = publicId.toLowerCase();
  if (lower !== publicId && isPublicId(lower)) {
    return <Navigate to={`/portal/projects/${encodeURIComponent(slug)}/tasks/${lower}`} replace />;
  }
  return <TaskLoader slug={slug} publicId={publicId} />;
}

function TaskLoader({ slug, publicId }: { slug: string; publicId: string }) {
  const key = `${slug}/${publicId}`;
  const { state, reload } = useLoad(() => loadTask(slug, publicId), key);
  const relations = useLoad(() => listPortalRelations(slug, publicId), key);
  const history = useLoad(() => listPortalStatusHistory(slug, publicId), key);
  useDocumentTitle(state.phase === "ready" ? state.data.task.title : null);

  if (state.phase === "not-found") return <NotFound />;
  if (state.phase === "loading") return <Loading label="Loading this work…" />;
  if (state.phase === "error") return <LoadError what="this work" onRetry={reload} page />;
  return <TaskView slug={slug} data={state.data} relations={relations.state} history={history.state} />;
}

export function TaskView({
  slug,
  data,
  relations,
  history,
}: {
  slug: string;
  data: TaskData;
  relations: Load<PortalRelation[]>;
  history: Load<PortalStatusInterval[]>;
}) {
  const { task, project, epics } = data;
  const [notes, setNotes] = useState<PortalNote[]>(task.notes);
  const area = task.epic_key ? epics.find((e) => e.key === task.epic_key)?.title ?? null : null;
  const projectHref = `/portal/projects/${encodeURIComponent(slug)}`;
  const since = formatDate(task.status_entered_at);

  return (
    <article aria-labelledby="portal-task-title">
      <Crumbs
        items={[
          { label: "Your projects", to: "/portal" },
          { label: project?.name ?? "Project", to: projectHref },
          { label: task.title },
        ]}
      />
      <PageHeading id="portal-task-title">{task.title}</PageHeading>
      <p className="portal__task-status">
        <StatusPill status={task.status} />
        {since ? <span className="portal__quiet">since {since}</span> : null}
      </p>

      <dl className="portal__facts">
        {area ? (
          <div>
            <dt>Workstream</dt>
            <dd>{area}</dd>
          </div>
        ) : null}
        {formatDate(task.created_at) ? (
          <div>
            <dt>Added</dt>
            <dd>{formatDate(task.created_at)}</dd>
          </div>
        ) : null}
        {formatDate(task.updated_at) ? (
          <div>
            <dt>Last updated</dt>
            <dd>{formatDate(task.updated_at)}</dd>
          </div>
        ) : null}
        {formatDate(task.completed_at) ? (
          <div>
            <dt>Finished</dt>
            <dd>{formatDate(task.completed_at)}</dd>
          </div>
        ) : null}
        <div>
          <dt>Reference</dt>
          <dd>
            <code className="portal__ref">{task.public_id}</code>
          </dd>
        </div>
      </dl>

      <section className="portal__section" aria-labelledby="portal-about">
        <h2 id="portal-about" className="portal__section-title">
          About this work
        </h2>
        {task.description ? (
          <p className="portal__prose">{task.description}</p>
        ) : (
          <p className="portal__quiet">No description yet.</p>
        )}
      </section>

      <HistorySection history={history} />
      <RelationsSection slug={slug} relations={relations} />

      <section className="portal__section" aria-labelledby="portal-conversation">
        <h2 id="portal-conversation" className="portal__section-title">
          Conversation
        </h2>
        {notes.length === 0 ? (
          <p className="portal__quiet">No messages yet. Questions and feedback are welcome.</p>
        ) : (
          <ol className="portal__notes">
            {notes.map((n, i) => (
              <li key={i} className="portal__note" data-from={n.from_you === true ? "you" : n.from_you === false ? "team" : undefined}>
                <p className="portal__note-meta">
                  {n.from_you === true ? <strong>You</strong> : n.from_you === false ? <strong>The team</strong> : null}
                  {formatDateTime(n.created_at) ? <span>{formatDateTime(n.created_at)}</span> : null}
                </p>
                <p className="portal__prose">{n.body}</p>
              </li>
            ))}
          </ol>
        )}
        <CommentForm slug={slug} publicId={task.public_id} onSent={(note) => setNotes((prev) => [...prev, note])} />
      </section>

      <ApprovalSection slug={slug} publicId={task.public_id} status={task.status} />

      <p className="portal__back">
        <Link to={projectHref}>Back to {project?.name ?? "the project"}</Link>
      </p>
    </article>
  );
}

function HistorySection({ history }: { history: Load<PortalStatusInterval[]> }) {
  return (
    <section className="portal__section" aria-labelledby="portal-history">
      <h2 id="portal-history" className="portal__section-title">
        Progress so far
      </h2>
      {history.phase === "loading" ? <Loading label="Loading progress…" /> : null}
      {history.phase === "error" || history.phase === "not-found" ? (
        <p className="portal__quiet">Progress history isn&apos;t available right now.</p>
      ) : null}
      {history.phase === "ready" && history.data.length === 0 ? (
        <p className="portal__quiet">No earlier changes yet.</p>
      ) : null}
      {history.phase === "ready" && history.data.length > 0 ? (
        <ol className="portal__timeline">
          {history.data.map((h, i) => {
            const from = formatDate(h.entered_at);
            const to = formatDate(h.left_at);
            return (
              <li key={i}>
                <span className="portal__timeline-status">{statusLabel(h.status)}</span>
                {from || to ? (
                  <span className="portal__quiet">
                    {from && to ? (from === to ? from : `${from} to ${to}`) : from ? `from ${from}` : `until ${to}`}
                  </span>
                ) : null}
              </li>
            );
          })}
        </ol>
      ) : null}
    </section>
  );
}

function RelationsSection({ slug, relations }: { slug: string; relations: Load<PortalRelation[]> }) {
  // Nothing linked, or the links could not load: say nothing rather than add noise.
  if (relations.phase !== "ready" || relations.data.length === 0) return null;
  return (
    <section className="portal__section" aria-labelledby="portal-links">
      <h2 id="portal-links" className="portal__section-title">
        Linked work
      </h2>
      <ul className="portal__links">
        {relations.data.map((r, i) => (
          <li key={i}>
            <span className="portal__link-kind">{relationLabel(r)}</span>
            <Link to={`/portal/projects/${encodeURIComponent(slug)}/tasks/${r.task_id}`}>
              View<span className="sr-only"> linked work {i + 1}</span>
            </Link>
            <code className="portal__ref portal__quiet">{r.task_id}</code>
          </li>
        ))}
      </ul>
    </section>
  );
}

/**
 * A fixed message per failure; the server's error text never reaches the page.
 * Only a real 404 reads as "gone" here. A 403 on a SEND is most likely the edge
 * WAF refusing the message text (open item 5582e608), not lost access, and the
 * page has already loaded, so there is no existence oracle to protect: it gets
 * the generic "didn't go through". Page loads still use `isNotFound` (404 or 403).
 */
function sendError(err: unknown): string {
  if (err instanceof ApiError && err.status === 404) return "We can't find this page any more. It may no longer be shared with you.";
  if (err instanceof ApiError && err.status === 401) return "Your session has ended. Please sign in again.";
  return "That didn't go through. Please try again in a moment.";
}

export function CommentForm({
  slug,
  publicId,
  onSent,
}: {
  slug: string;
  publicId: string;
  onSent: (note: PortalNote) => void;
}) {
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const errorRef = useRef<HTMLParagraphElement>(null);

  useEffect(() => {
    if (error) errorRef.current?.focus();
  }, [error]);

  async function submit(e: FormEvent) {
    e.preventDefault();
    const text = body.trim();
    if (!text || busy) return;
    setBusy(true);
    setError("");
    setStatus("");
    try {
      const note = await postPortalComment(slug, publicId, text);
      onSent(note);
      setBody("");
      setStatus("Message sent.");
    } catch (err) {
      setError(sendError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="portal__form" onSubmit={(e) => void submit(e)}>
      <label htmlFor="portal-comment">Write a message to the team</label>
      <textarea
        id="portal-comment"
        rows={4}
        maxLength={COMMENT_MAX}
        value={body}
        onChange={(e) => setBody(e.target.value)}
        aria-describedby="portal-comment-help"
      />
      <p id="portal-comment-help" className="portal__quiet">
        Your message goes to the team working on this.
      </p>
      <p className="portal__actions">
        <button type="submit" className="portal__button" disabled={busy || body.trim() === ""} aria-busy={busy}>
          {busy ? "Sending…" : "Send message"}
        </button>
      </p>
      <p role="status" className="portal__quiet">
        {status}
      </p>
      {error ? (
        <p className="portal__error" role="alert" tabIndex={-1} ref={errorRef}>
          {error}
        </p>
      ) : null}
    </form>
  );
}

const NEED_NOTE = "Tell us what you'd like changed, then choose Request changes.";

/** The latest sign-off on the task: still loading, known (null when there is none), or not readable. */
export type LatestApproval =
  | { phase: "loading" }
  | { phase: "ready"; approval: PortalApproval | null; fresh: boolean }
  | { phase: "error" };

/** The latest sign-off in words, from the reader's side. Never says who, beyond "you" or "a colleague". */
export function approvalSummary(a: PortalApproval): string {
  const when = formatDateTime(a.created_at);
  const on = when ? ` on ${when}` : "";
  const approved = a.decision === "approve";
  if (a.from_you === true) return approved ? `You approved this work${on}.` : `You asked for changes${on}.`;
  if (a.from_you === false) return approved ? `A colleague approved this work${on}.` : `A colleague asked for changes${on}.`;
  return approved ? `This work was approved${on}.` : `Changes were requested${on}.`;
}

/**
 * Work that is over: the latest sign-off is still shown, but no new one is
 * offered. The server would accept it, but a change request there reaches no one.
 */
const CLOSED_SIGN_OFF: Record<string, string> = {
  cancelled: "This work was cancelled, so there's nothing to sign off.",
  superseded: "This work was replaced. You can sign off on the work that replaced it.",
};

/** "Thank you. ..." straight after sending, in the same " on <date>" wording as the summary. */
function thankYou(a: PortalApproval): string {
  const when = formatDateTime(a.created_at);
  const on = when ? ` on ${when}` : "";
  return a.decision === "approve"
    ? `Thank you. You approved this work${on}.`
    : `Thank you. You asked for changes${on}. We'll be in touch.`;
}

/**
 * Sign-off is offered on every task the client can see except cancelled or
 * replaced work (the server accepts it in any status and never changes the
 * status). The latest decision is read back (`GET .../approvals`, newest
 * first), so it is still shown after a reload, with "Sign off again" (or "Add
 * your sign-off" after a colleague's) to record a new one. `initial` skips
 * that read (tests, SSR).
 */
export function ApprovalSection({
  slug,
  publicId,
  status = null,
  initial,
}: {
  slug: string;
  publicId: string;
  status?: string | null;
  initial?: LatestApproval;
}) {
  const [comment, setComment] = useState("");
  const [busy, setBusy] = useState<ApprovalDecision | null>(null);
  const [error, setError] = useState("");
  const [latest, setLatest] = useState<LatestApproval>(initial ?? { phase: "loading" });
  const [editing, setEditing] = useState(false);
  // Bumped when focus should go to the summary (after a send, or Cancel).
  const [toSummary, setToSummary] = useState(0);
  const doneRef = useRef<HTMLParagraphElement>(null);
  const errorRef = useRef<HTMLParagraphElement>(null);
  const noteRef = useRef<HTMLTextAreaElement>(null);
  const initialRef = useRef(initial);

  useEffect(() => {
    if (initialRef.current) return;
    let live = true;
    setLatest({ phase: "loading" });
    getLatestPortalApproval(slug, publicId).then(
      (approval) => live && setLatest({ phase: "ready", approval, fresh: false }),
      () => live && setLatest({ phase: "error" }),
    );
    return () => {
      live = false;
    };
  }, [slug, publicId]);
  useEffect(() => {
    if (toSummary) doneRef.current?.focus();
  }, [toSummary]);
  useEffect(() => {
    if (editing) noteRef.current?.focus();
  }, [editing]);
  useEffect(() => {
    if (error === NEED_NOTE) noteRef.current?.focus();
    else if (error) errorRef.current?.focus();
  }, [error]);

  async function decide(decision: ApprovalDecision) {
    if (busy) return;
    // A change request with no note gives the team nothing to act on.
    if (decision === "request_changes" && comment.trim() === "") {
      // Focus here, not only in the effect: a second empty attempt leaves `error`
      // unchanged, so the effect would not run again.
      setError(NEED_NOTE);
      noteRef.current?.focus();
      return;
    }
    setBusy(decision);
    setError("");
    try {
      const approval = await postPortalApproval(slug, publicId, decision, comment);
      setLatest({ phase: "ready", approval, fresh: true });
      setEditing(false);
      setComment("");
      setToSummary((n) => n + 1);
    } catch (err) {
      setError(sendError(err));
    } finally {
      setBusy(null);
    }
  }

  const known = latest.phase === "ready" ? latest.approval : null;
  // Own keys only: a status such as "constructor" must not match an inherited Object member.
  const closed = status !== null && Object.prototype.hasOwnProperty.call(CLOSED_SIGN_OFF, status) ? CLOSED_SIGN_OFF[status] : null;
  const showForm = !closed && (latest.phase === "error" || (latest.phase === "ready" && (known === null || editing)));
  const fresh = latest.phase === "ready" && latest.fresh;

  return (
    <section className="portal__section portal__approval" aria-labelledby="portal-approval">
      <h2 id="portal-approval" className="portal__section-title">
        Sign-off
      </h2>
      {/* One live region for the check, so both "checking" and a failure are announced. Empty once known. */}
      <p className="portal__quiet portal__approval-check" role="status">
        {latest.phase === "loading"
          ? "Checking for an earlier sign-off…"
          : latest.phase === "error"
            ? "We couldn't check whether this has already been signed off."
            : ""}
      </p>
      {known && !editing ? (
        <div className="portal__approval-latest">
          {/* Not a live region: on load it is just page content; after a send or Cancel it takes focus. */}
          <p className={fresh ? "portal__success" : undefined} tabIndex={-1} ref={doneRef}>
            {fresh ? thankYou(known) : approvalSummary(known)}
          </p>
          {closed ? null : (
            <p>
              <button type="button" className="portal__button portal__button--secondary" onClick={() => setEditing(true)}>
                {known.from_you === true ? "Sign off again" : "Add your sign-off"}
              </button>
            </p>
          )}
        </div>
      ) : null}
      {closed && latest.phase !== "loading" ? <p className="portal__quiet">{closed}</p> : null}
      {known && editing && !closed ? <p className="portal__quiet">{approvalSummary(known)}</p> : null}
      {showForm ? (
        <form className="portal__form" onSubmit={(e) => e.preventDefault()}>
          <p>
            Happy with this? Approve it. If you&apos;d like changes, tell us what in the note below and choose Request
            changes.
          </p>
          <label htmlFor="portal-approval-note">Note for the team (optional when approving)</label>
          <textarea
            id="portal-approval-note"
            ref={noteRef}
            aria-invalid={error === NEED_NOTE ? true : undefined}
            aria-describedby={error ? "portal-approval-error" : undefined}
            rows={3}
            maxLength={COMMENT_MAX}
            value={comment}
            onChange={(e) => {
              setComment(e.target.value);
              if (error === NEED_NOTE && e.target.value.trim() !== "") setError("");
            }}
          />
          <p className="portal__actions">
            <button
              type="button"
              className="portal__button"
              disabled={busy !== null}
              aria-busy={busy === "approve"}
              onClick={() => void decide("approve")}
            >
              {busy === "approve" ? "Sending…" : "Approve"}
            </button>
            <button
              type="button"
              className="portal__button portal__button--secondary"
              disabled={busy !== null}
              aria-busy={busy === "request_changes"}
              onClick={() => void decide("request_changes")}
            >
              {busy === "request_changes" ? "Sending…" : "Request changes"}
            </button>
          </p>
          {error ? (
            <p id="portal-approval-error" className="portal__error" role="alert" tabIndex={-1} ref={errorRef}>
              {error}
            </p>
          ) : null}
          {known && editing ? (
            <p>
              <button
                type="button"
                className="portal__link-button"
                disabled={busy !== null}
                onClick={() => {
                  setEditing(false);
                  setError("");
                  setToSummary((n) => n + 1);
                }}
              >
                Cancel
              </button>
            </p>
          ) : null}
        </form>
      ) : null}
    </section>
  );
}
