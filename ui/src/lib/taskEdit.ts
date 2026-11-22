/**
 * The task edit mode's pure logic (BOARDUI-12). No React, no fetch.
 *
 * - {@link draftFromTask}: the form's starting values, from the task as read.
 * - {@link validateEdit}: the create rules (`validateTaskDraft`) plus the owner's.
 * - {@link buildPatch}: only the fields that changed, so `PATCH .../tasks/{id}`
 *   (sent with `If-Match` from the version read) touches nothing else.
 * - {@link describeChanges} / {@link epicMoveClient}: what the review step says.
 *
 * Never sent: `agent`. The PATCH is ownership-guarded (a task held by another
 * owner is 409 `lease_not_held` unless the caller is a project admin or
 * manager), and `agent` is an unverified assertion: sending the holder's name
 * would walk past that guard. The dashboard lets the server decide.
 *
 * Sprint (SPRINT-17): `sprint` is sent only when it changed, as a key,
 * `"backlog"` or `null`. Sending the task's own sprint back is harmless (the
 * server changes nothing, even for a closed sprint), but it is never sent.
 */
import type { Sprint } from "../api/sprints";
import type { TaskPatchBody } from "../api/tasksWrite";
import type { Epic, Priority, Project, Task } from "../api/types";
import { clientName, type ClientNames } from "./clientCascade";
import { sprintLabel } from "./sprintChoice";
import { codePoints, validateTaskDraft, type FieldErrors, type TaskDraft } from "./taskForm";

/** `app/schemas.py` `TASK_OWNER_MAX_LEN` (code points) and `TASK_OWNER_MAX_BYTES` (UTF-8). */
export const OWNER_MAX = 200;
export const OWNER_MAX_BYTES = 512;

export interface EditDraft extends TaskDraft {
  /** An agent slug, or `""` for no owner. */
  owner: string;
}

export type EditField = keyof EditDraft;
export type EditErrors = FieldErrors & { owner?: string };

export function draftFromTask(task: Task): EditDraft {
  return {
    title: task.title,
    description: task.description ?? "",
    epicKey: task.epic_key ?? "",
    priority: task.priority ?? "",
    component: task.component ?? "",
    sprint: task.sprint ?? "",
    owner: task.owner ?? "",
  };
}

/**
 * After a re-read (a 412, or a lost answer): the draft on top of the fresh
 * record. A field the user changed keeps their value; every other field takes
 * the fresh one, so a concurrent change to a field they did not touch is never
 * sent back as its old value (which would silently undo it).
 */
export function rebaseDraft(draft: EditDraft, oldBase: Task, fresh: Task): EditDraft {
  const before = draftFromTask(oldBase);
  const now = draftFromTask(fresh);
  const out = { ...now };
  for (const field of Object.keys(draft) as EditField[]) {
    if (draft[field] !== before[field]) out[field] = draft[field];
  }
  return out;
}

/** True when `text` holds an unpaired UTF-16 surrogate (the server refuses it: not valid UTF-8). */
function hasLoneSurrogate(text: string): boolean {
  return /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(text);
}

/**
 * The server's owner rules (`TASK_OWNER_VALIDATORS`): 1-200 characters, at
 * most 512 UTF-8 bytes, valid UTF-8, no NUL. An empty field means "no owner"
 * and is sent as `null`, never `""` (which the server refuses).
 */
export function ownerError(owner: string): string | undefined {
  const value = owner.trim();
  if (value === "") return undefined;
  if (hasLoneSurrogate(value) || value.includes("\u0000")) return "Use plain text for the owner.";
  if (codePoints(value) > OWNER_MAX || new TextEncoder().encode(value).length > OWNER_MAX_BYTES) {
    return `Keep the owner to ${OWNER_MAX} characters or fewer.`;
  }
  return undefined;
}

/**
 * The create rules plus the owner's. An epic the loaded list does not have is
 * an error only when the user CHOSE it: a task whose own epic is missing from
 * a lagging list can still be edited without touching its epic.
 */
export function validateEdit(draft: EditDraft, base: Task, epics: ReadonlyArray<Pick<Epic, "key">>): EditErrors {
  const known = draft.epicKey === (base.epic_key ?? "") ? [...epics, { key: draft.epicKey }] : epics;
  const errors: EditErrors = validateTaskDraft(draft, known);
  const owner = ownerError(draft.owner);
  if (owner) errors.owner = owner;
  return errors;
}

/** The PATCH body: only what differs from `base`. Empty optional fields are sent as `null`. */
export function buildPatch(base: Task, draft: EditDraft): TaskPatchBody {
  // Compare trimmed with trimmed: a stored value padded with spaces (possible through the API) that the
  // user did not touch is never rewritten.
  const patch: TaskPatchBody = {};
  const title = draft.title.trim();
  if (title !== base.title.trim()) patch.title = title;
  const description = draft.description.trim() === "" ? null : draft.description;
  if (draft.description !== (base.description ?? "") && !(description === null && (base.description ?? "").trim() === "")) {
    patch.description = description;
  }
  const epic = draft.epicKey === "" ? null : draft.epicKey;
  if (epic !== (base.epic_key ?? null)) patch.epic_key = epic;
  const priority = draft.priority === "" ? null : (draft.priority as Priority);
  if (priority !== (base.priority ?? null)) patch.priority = priority;
  const component = draft.component.trim() === "" ? null : draft.component.trim();
  if ((component ?? "") !== (base.component ?? "").trim()) patch.component = component;
  const owner = draft.owner.trim() === "" ? null : draft.owner.trim();
  if ((owner ?? "") !== (base.owner ?? "").trim()) patch.owner = owner;
  const sprint = draft.sprint === "" ? null : draft.sprint;
  if (sprint !== (base.sprint ?? null)) patch.sprint = sprint;
  return patch;
}

export function isEmptyPatch(patch: TaskPatchBody): boolean {
  return Object.keys(patch).length === 0;
}

/** Finished tasks are not "held": the server's ownership guard skips them. */
const FINISHED = new Set(["done", "superseded", "cancelled"]);

/** Who holds the task against the PATCH ownership guard, or null when anyone with write may change it. */
export function heldBy(task: Pick<Task, "owner" | "status">): string | null {
  return task.owner && !FINISHED.has(task.status) ? task.owner : null;
}

function override(value: string | null | undefined): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

/**
 * The task's effective client before and after moving it from `fromKey` to
 * `toKey` (`null` = no epic), when the move changes it; otherwise null. A task
 * with its own client override keeps it wherever it goes. The server requires
 * billing for exactly this case (decision cb325a28).
 */
export function epicMoveClient(
  task: Pick<Task, "client_id">,
  fromKey: string | null,
  toKey: string | null,
  epics: ReadonlyArray<Pick<Epic, "key" | "client_id">>,
  project: Pick<Project, "client_id"> | null | undefined,
): { from: string | null; to: string | null } | null {
  if (override(task.client_id) !== null) return null;
  const of = (key: string | null) => {
    const epic = key === null ? undefined : epics.find((e) => e.key === key);
    return override(epic?.client_id) ?? override(project?.client_id);
  };
  const from = of(fromKey);
  const to = of(toKey);
  return from === to ? null : { from, to };
}

export interface ChangeLine {
  label: string;
  from: string;
  to: string;
}


function epicLabel(key: string | null | undefined, epics: ReadonlyArray<Pick<Epic, "key" | "title">>): string {
  if (!key) return "No epic";
  const epic = epics.find((e) => e.key === key);
  return epic ? `${epic.key} – ${epic.title}` : key;
}

/** One line per changed field, old → new, for the review step. A long description is summarised, not echoed. */
export function describeChanges(
  base: Task,
  patch: TaskPatchBody,
  epics: ReadonlyArray<Pick<Epic, "key" | "title">>,
  sprints: ReadonlyArray<Sprint> = [],
): ChangeLine[] {
  const lines: ChangeLine[] = [];
  const chars = (t: string) => `${codePoints(t).toLocaleString("en-GB")} characters`;
  if (patch.title !== undefined) lines.push({ label: "Title", from: base.title, to: patch.title });
  if (patch.description !== undefined) {
    const before = base.description ?? "";
    const after = patch.description ?? "";
    lines.push({
      label: "Description",
      from: before.trim() === "" ? "Empty" : chars(before),
      to: after === "" ? "Cleared" : `Edited, ${chars(after)}`,
    });
  }
  if (patch.epic_key !== undefined) lines.push({ label: "Epic", from: epicLabel(base.epic_key, epics), to: epicLabel(patch.epic_key, epics) });
  if (patch.sprint !== undefined) lines.push({ label: "Sprint", from: sprintLabel(base.sprint, sprints), to: sprintLabel(patch.sprint, sprints) });
  if (patch.priority !== undefined) lines.push({ label: "Priority", from: base.priority ?? "No priority", to: patch.priority ?? "No priority" });
  if (patch.component !== undefined) lines.push({ label: "Component", from: base.component ?? "No component", to: patch.component ?? "No component" });
  if (patch.owner !== undefined) lines.push({ label: "Owner", from: base.owner ?? "No owner", to: patch.owner ?? "No owner" });
  return lines;
}

/** Owners already on the project's tasks, sorted: suggestions for the Owner field, and the spelling check. */
export function knownOwners(tasks: ReadonlyArray<Pick<Task, "owner">>): string[] {
  const seen = new Set<string>();
  for (const t of tasks) if (typeof t.owner === "string" && t.owner.trim() !== "") seen.add(t.owner.trim());
  return [...seen].sort((a, b) => a.localeCompare(b));
}

/**
 * The consequences the review step states before Save, beyond the field list:
 * a client change from an epic move (and that it needs billing unless the
 * caller holds it), and what an owner change does and does not do.
 */
export function editConsequences(
  base: Task,
  patch: TaskPatchBody,
  epics: ReadonlyArray<Pick<Epic, "key" | "client_id">>,
  project: Pick<Project, "client_id"> | null | undefined,
  names: ClientNames,
  billing: boolean | null,
  owners: ReadonlyArray<string> = [],
): string[] {
  const out: string[] = [];
  if (patch.epic_key !== undefined) {
    const move = epicMoveClient(base, base.epic_key ?? null, patch.epic_key ?? null, epics, project);
    if (move) {
      const name = (id: string | null) => (id === null ? "no client" : clientName(id, names));
      out.push(
        `Its client changes from ${name(move.from)} to ${name(move.to)}. Time already logged on this task moves too, in reports and billing.` +
          (billing === true
            ? ""
            : billing === false
              ? " You don't have billing access on this project, so the server will refuse this. Pick another epic or ask a manager."
              : " This needs billing access on this project (manager or billing member)."),
      );
    }
  }
  if (patch.owner !== undefined) {
    if (patch.owner === null) out.push("Unassigns the task. An agent working on it is not told to stop.");
    else {
      const open = !FINISHED.has(base.status);
      out.push(
        `Assigns the task to ${patch.owner}.` +
          (open ? ` Until it is done, only ${patch.owner} or a project manager can change it.` : "") +
          ` This starts no lease and does not notify ${patch.owner}.` +
          (base.owner ? ` ${base.owner} is not told to stop.` : ""),
      );
      if (owners.length > 0 && !owners.includes(patch.owner)) {
        // "Loaded": the page may hold a filtered or capped list, so this cannot speak for the whole project.
        out.push(`No loaded task is owned by ${patch.owner}. Check the spelling.`);
      }
    }
  }
  return out;
}
