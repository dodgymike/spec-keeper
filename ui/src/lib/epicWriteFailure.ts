/**
 * Copy for a failed epic write (BOARDUI-13). Epic writes share the task
 * writes' transport and typed errors, so most cases defer to
 * `taskWriteFailure`; the epic-specific ones come first:
 * - `EpicStaleError` (the re-read showed the epic changed: nothing written),
 * - 409 on create (the key exists),
 * - 404 (the epic or project is gone; the re-read throws a plain `ApiError`).
 */
import { ApiError } from "../api/client";
import { EpicCheckError, EpicStaleError } from "../api/epicsWrite";
import { splitDescription } from "./epicForm";
import { TaskConflictError, TaskNotFoundError } from "../api/tasksWrite";
import { sprintFailure } from "./sprintChoice";
import { taskWriteFailure, type TaskWriteRecovery } from "./taskForm";
import type { EpicErrors } from "./epicForm";

export interface EpicWriteFailure {
  kind: "stale" | "exists" | "gone" | "unknown" | "other";
  message: string;
  recovery: TaskWriteRecovery | "reload_epic";
  fields: EpicErrors;
  /** SPRINT-17: an error for the Sprints field (a sprint refusal of the create). */
  sprint?: string;
}

export function epicWriteFailure(err: unknown, action: "created" | "saved", key: string): EpicWriteFailure {
  const none = action === "created" ? "Nothing was created." : "Nothing was saved.";
  if (err instanceof EpicStaleError) {
    return {
      kind: "stale",
      message: `Not saved: someone changed this epic's ${movedParts(err)} since you opened it. Their version is shown under each field you edited. Compare, then review and save again.`,
      recovery: "reload_epic",
      fields: {},
    };
  }
  if (err instanceof EpicCheckError) {
    return {
      kind: "other",
      message: `Couldn't check the epic before saving (HTTP ${err.status || "no response"}), so nothing was saved. Try again.`,
      recovery: "edit",
      fields: {},
    };
  }
  const sf = sprintFailure(err, none, "epic");
  if (sf) {
    return { kind: "other", message: sf.message, recovery: sf.kind === "sprint_required" ? "edit" : "reload_sprints", fields: {}, sprint: sf.field };
  }
  if (action === "created" && err instanceof TaskConflictError) {
    return { kind: "exists", message: `Epic ${key} already exists. Pick another key. ${none}`, recovery: "reload_epics", fields: { key: `Epic ${key} already exists.` } };
  }
  if (err instanceof TaskNotFoundError || (err instanceof ApiError && err.status === 404)) {
    return {
      kind: "gone",
      message: action === "created" ? `This project no longer exists, or you can't see it. ${none}` : `Epic ${key} no longer exists, or you can't see it. ${none}`,
      recovery: "reload_epics",
      fields: {},
    };
  }
  const f = taskWriteFailure(err, action);
  // The task copy names a task; an epic's unknown outcome is safe to check by reloading the epics.
  const message =
    f.recovery === "reconcile"
      ? `${f.message.replace("The task may have been created.", "The epic may have been created.")} The epics have been reloaded: check before trying again.`
      : f.kind === "blocked"
        ? f.message.replace("Edit the title or description", "Edit the title, TL;DR or details")
        : f.message;
  return {
    kind: f.recovery === "reconcile" ? "unknown" : "other",
    message,
    recovery: f.recovery === "reconcile" ? "reload_epics" : f.recovery,
    fields: {},
  };
}

/** Which parts the other writer changed, in the form's own words: "title", "TL;DR", "details", joined with "and". */
export function movedParts(err: Pick<EpicStaleError, "seen" | "current">): string {
  const parts: string[] = [];
  if (err.current.title !== err.seen.title) parts.push("title");
  const a = splitDescription(err.seen.description);
  const b = splitDescription(err.current.description);
  if (a.tldr.trim() !== b.tldr.trim()) parts.push("TL;DR");
  if (a.details.trimEnd() !== b.details.trimEnd()) parts.push("details");
  // Whitespace-only differences in the stored text: still the description, so say so plainly.
  if (parts.length === 0) parts.push("text");
  return parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
}
