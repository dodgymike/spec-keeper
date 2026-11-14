/**
 * Pure helpers for the task-detail modal (`components/TaskDetailModal.tsx`),
 * kept out of the component so vitest can pin them without a DOM.
 */
import { ApiError } from "../api/client";
import type { Note, TaskRelation } from "../api/types";

/** The `?task=` search param that deep-links the modal. */
export const TASK_PARAM = "task";

/**
 * A task `public_id` is a UUID (`app/models.py` generates `uuid4()`); 8-char
 * prefixes and display keys are NOT accepted here, because the param is
 * interpolated into a request path and an id selector. Anything else is
 * dropped, never echoed back.
 */
const PUBLIC_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** Returns the canonical (lower-case) public_id, or null for a missing/malformed value. */
export function parseTaskParam(raw: string | null | undefined): string | null {
  if (typeof raw !== "string") return null;
  const value = raw.trim().toLowerCase();
  return PUBLIC_ID_RE.test(value) ? value : null;
}

function timeOf(iso: string): number {
  const t = Date.parse(iso);
  return Number.isNaN(t) ? Number.POSITIVE_INFINITY : t;
}

/** Notes oldest-first (chronological). Stable; unparseable timestamps sort last. Never mutates. */
export function sortNotesChronologically(notes: readonly Note[]): Note[] {
  return notes
    .map((note, index) => ({ note, index, t: timeOf(note.created_at) }))
    .sort((a, b) => (a.t === b.t ? a.index - b.index : a.t < b.t ? -1 : 1))
    .map((entry) => entry.note);
}

/**
 * A timestamp as `YYYY-MM-DD HH:MM UTC`. UTC on purpose: operators compare
 * these against server logs and lease expiries, and it keeps output
 * deterministic. Returns null for a missing or unparseable value.
 */
export function formatTimestamp(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return null;
  const d = new Date(t).toISOString();
  return `${d.slice(0, 10)} ${d.slice(11, 16)} UTC`;
}

const RELATION_VERBS: ReadonlyMap<string, string> = new Map([
  ["blocks", "blocks"],
  ["supersedes", "supersedes"],
  ["relates", "relates to"],
]);

/**
 * Renders one relation edge from this task's perspective, e.g. "Blocks T-12" /
 * "T-12 blocks this task". `follow_up` has no documented direction, so it is
 * phrased neutrally ("Follow-up link to/from"). A `Map`, not an object literal,
 * so a kind like `constructor` can never hit a prototype property.
 */
export function describeRelation(relation: TaskRelation): string {
  const kind = String(relation.kind ?? "");
  const incoming = relation.direction === "incoming";
  const verb = RELATION_VERBS.get(kind);
  if (verb === undefined) {
    const label = kind === "follow_up" ? "Follow-up link" : `${kind.replace(/_/g, " ")} link`;
    const cap = `${label.charAt(0).toUpperCase()}${label.slice(1)}`;
    return `${cap} ${incoming ? "from" : "to"} ${relation.task}`;
  }
  if (incoming) return `${relation.task} ${verb} this task`;
  return `${verb.charAt(0).toUpperCase()}${verb.slice(1)} ${relation.task}`;
}

/**
 * A readable message for a failed task fetch. Never surfaces a raw parser
 * error: a Cloudflare WAF block arrives as an HTML 403 with no JSON body.
 */
export function describeTaskLoadError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 0) return "Spec Server API unreachable. Check the network, then retry.";
    if (error.status === 404) return "Task not found in this project (HTTP 404).";
    if (error.status === 401) return "Session expired (HTTP 401). Sign in again.";
    if (error.status === 403) {
      return error.body === undefined
        ? "HTTP 403 with a non-JSON response: usually the edge firewall, not the Spec Server or your permissions."
        : "No read access to this project (HTTP 403).";
    }
    if (error.status >= 200 && error.status < 300) return "Non-JSON response from the Spec Server API.";
    return `Could not load task (HTTP ${error.status}).`;
  }
  return "Could not load task.";
}
