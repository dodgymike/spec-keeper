/**
 * Epic writes for the dashboard (BOARDUI-13): create, and edit title/description.
 *
 * Epics have no version and ignore `If-Match` (`AGENTS_API.md` → "Projects and
 * epics — no version, `If-Match` ignored"), so there is nothing to send. An
 * edit re-reads the epic first and writes nothing when a field it would write
 * moved since the form opened (`EpicStaleError`), as BOARDUI-9's client writes
 * do. That narrows the lost-update window to the gap between the re-read and
 * the PATCH; it is not a lock, and on DynamoDB the re-read is eventually
 * consistent. Server-side follow-up: 3f354e2a (a precondition for every epic
 * PATCH field). Failures are the typed errors of `tasksWrite.ts` (403
 * `TaskForbiddenError` with `blockedByEdge`, 404, 409, 0 network), so
 * `taskWriteFailure` maps them to copy.
 */
import { ApiError, getEpic } from "./client";
import { writeJson } from "./tasksWrite";
import type { Epic } from "./types";
import { staleFields } from "../lib/epicForm";

/** The epic changed since the form opened: nothing was written. */
export class EpicStaleError extends ApiError {
  readonly fields: ReadonlyArray<"title" | "description">;
  /** What the form opened with, and what the re-read found. */
  readonly seen: Epic;
  readonly current: Epic;

  constructor(fields: ReadonlyArray<"title" | "description">, seen: Epic, current: Epic) {
    super(412, "The epic changed since it was read.", undefined);
    this.name = "EpicStaleError";
    this.fields = fields;
    this.seen = seen;
    this.current = current;
  }
}

/** The re-read before the PATCH failed (not a 404): the PATCH was never sent, so nothing was written. */
export class EpicCheckError extends ApiError {
  constructor(cause: ApiError) {
    super(cause.status, cause.message, cause.body);
    this.name = "EpicCheckError";
  }
}

function segment(part: string): string {
  if (/^\.*$/.test(part) || /[/\\]/.test(part)) {
    throw new ApiError(0, "Refusing an empty, dot-only or slash-containing path segment.", { part });
  }
  return encodeURIComponent(part);
}

/** `POST .../epics`. 409 when the key exists. `sprints` (SPRINT-6): the starting set; 409 `sprint_not_open`, 404 for an unknown one. */
export async function createEpic(
  slug: string,
  body: { key: string; title: string; description?: string; sprints?: string[] },
): Promise<Epic> {
  return writeJson<Epic>("POST", `/api/v1/projects/${segment(slug)}/epics`, body);
}

/**
 * `PATCH .../epics/{key}` with only the changed fields, after a re-read:
 * rejects with {@link EpicStaleError} (no write) when a field it writes moved
 * since `seen`.
 */
export async function updateEpic(slug: string, seen: Epic, patch: { title?: string; description?: string | null }): Promise<Epic> {
  const path = `/api/v1/projects/${segment(slug)}/epics/${segment(seen.key)}`;
  let current: Epic;
  try {
    current = await getEpic(slug, seen.key);
  } catch (err) {
    // A 404 means the epic is gone; anything else means we could not check, and wrote nothing.
    if (err instanceof ApiError && err.status !== 404) throw new EpicCheckError(err);
    throw err;
  }
  const moved = staleFields(seen, current, patch);
  if (moved.length > 0) throw new EpicStaleError(moved, seen, current);
  return writeJson<Epic>("PATCH", path, patch);
}
