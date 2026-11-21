/**
 * The client cascade for read-only display (CLIENT-8). Pure, no React, no fetch.
 *
 * The server's rule (`AGENTS_API.md` → "Clients and project attachments"):
 * `effective = task.client_id ?? epic.client_id ?? project.client_id`, where
 * each `client_id` is an override and `null` means "inherit".
 *
 * Which value wins:
 * - A REST row's `effective_client_id` is used when the row has one. The server
 *   computes it on every read, so it is never staler than the row itself.
 * - Otherwise (a change-feed snapshot carries the overrides only) the effective
 *   client is computed here from the overrides of the levels we hold.
 *
 * Where it comes from (`source`) is always read from the overrides: the nearest
 * level whose override names the effective client. When neither the epic nor
 * the project we hold names it (for example an epic list that lags a project
 * change for a moment on DynamoDB), the source is `"inherited"`: we know it is
 * not set on this level, but not which level above set it.
 */
import type { Epic, Project, Task } from "../api/types";

/** `self` = set on the level being shown; the others = inherited from that level. */
export type ClientSource = "self" | "epic" | "project" | "inherited";

export interface EffectiveClient {
  /** The effective client's `public_id`, or null when the work has no client. */
  id: string | null;
  /** Null exactly when `id` is null. */
  source: ClientSource | null;
}

type Override = string | null | undefined;

const NONE: EffectiveClient = { id: null, source: null };

function present(value: Override): value is string {
  return typeof value === "string" && value !== "";
}

/** The first non-null override, as the server's `??` chain. */
function cascade(...levels: Override[]): string | null {
  for (const level of levels) if (present(level)) return level;
  return null;
}

/** The project is the top of the cascade: its client is always its own. */
export function projectClient(project: Pick<Project, "client_id"> | null | undefined): EffectiveClient {
  return present(project?.client_id) ? { id: project.client_id, source: "self" } : NONE;
}

/** An epic's client: its own override, else the project's. */
export function epicClient(
  epic: Pick<Epic, "client_id" | "effective_client_id">,
  project: Pick<Project, "client_id"> | null | undefined,
): EffectiveClient {
  const id = epic.effective_client_id !== undefined ? epic.effective_client_id : cascade(epic.client_id, project?.client_id);
  if (!present(id)) return NONE;
  if (present(epic.client_id)) return { id, source: "self" };
  if (project?.client_id === id) return { id, source: "project" };
  return { id, source: "inherited" };
}

/** A task's client: its own override, else its epic's, else the project's. */
export function taskClient(
  task: Pick<Task, "client_id" | "effective_client_id">,
  epic: Pick<Epic, "client_id"> | null | undefined,
  project: Pick<Project, "client_id"> | null | undefined,
): EffectiveClient {
  const id =
    task.effective_client_id !== undefined
      ? task.effective_client_id
      : cascade(task.client_id, epic?.client_id, project?.client_id);
  if (!present(id)) return NONE;
  if (present(task.client_id)) return { id, source: "self" };
  if (epic?.client_id === id) return { id, source: "epic" };
  if (project?.client_id === id) return { id, source: "project" };
  return { id, source: "inherited" };
}

/** A client's display label, from `GET /projects/{slug}/clients`. */
export interface ClientLabel {
  name: string;
  archived: boolean;
}

/**
 * The project's client names. `idle`: nothing on the page names a client, so
 * they were not asked for (and a "Client" row is not worth showing).
 */
export type ClientNames =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "ready"; byId: ReadonlyMap<string, ClientLabel> }
  | { status: "error" };

/** The text shown for a client id. Never the raw id: a name the list does not have is "Unknown client". */
export function clientName(id: string, names: ClientNames | undefined): string {
  if (names?.status === "loading") return "Loading client…";
  if (!names || names.status !== "ready") return "Client name unavailable";
  const label = names.byId.get(id);
  if (!label) return "Unknown client";
  return label.archived ? `${label.name} (archived)` : label.name;
}

/**
 * Where the effective client comes from, in words. `level` is what is being
 * shown ("task", "epic"); `epicKey` names the epic a task inherits from.
 */
export function describeClientSource(
  source: ClientSource,
  level: "task" | "epic" | "project",
  epicKey?: string | null,
): string {
  switch (source) {
    case "self":
      return `Set on this ${level}`;
    case "epic":
      return epicKey ? `Inherited from epic ${epicKey}` : "Inherited from the epic";
    case "project":
      return "Inherited from the project";
    default:
      return "Inherited";
  }
}

/** True when anything on the page names a client, so the names are worth fetching. */
export function anyClient(
  project: Pick<Project, "client_id"> | null | undefined,
  epics: ReadonlyArray<Pick<Epic, "client_id" | "effective_client_id">>,
  tasks: ReadonlyArray<Pick<Task, "client_id" | "effective_client_id">>,
): boolean {
  if (present(project?.client_id)) return true;
  const named = (row: { client_id?: Override; effective_client_id?: Override }) =>
    present(row.client_id) || present(row.effective_client_id);
  return epics.some(named) || tasks.some(named);
}
