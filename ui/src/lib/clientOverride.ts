/**
 * The client override editor's pure logic (BOARDUI-9): which clients can be
 * chosen, what the confirmation says, and what to do after a failed write.
 * No React, no fetch.
 *
 * A level's override is `client_id`; `null` means "inherit" (for a project,
 * "no client"). See `clientCascade.ts` for how the effective client is computed
 * and `api/clients.ts` for the writes.
 */
import type { ClientWriteErrorKind } from "../api/clients";
import { clientName, type ClientNames } from "./clientCascade";

export type OverrideLevel = "project" | "epic" | "task";

/** One choice in the editor's select. `id: null` is "inherit" (project: "no client"). */
export interface OverrideChoice {
  id: string | null;
  label: string;
}

/** The label of "what null means" at this level, naming the inherited client when there is one. */
export function inheritLabel(level: OverrideLevel, inheritedId: string | null, names: ClientNames): string {
  if (level === "project") return "No client";
  if (inheritedId === null) return "Inherit (no client)";
  return `Inherit (${clientName(inheritedId, names)})`;
}

/**
 * The editor's choices: "inherit" first, then the attached clients by name.
 * Archived clients are not offered as a NEW choice (they cannot be attached
 * again, and a new override should name a live client), but the current
 * override stays in the list even when it is archived or no longer attached, so
 * the select always shows what is stored.
 */
export function overrideChoices(
  level: OverrideLevel,
  current: string | null,
  inheritedId: string | null,
  names: ClientNames,
): OverrideChoice[] {
  const choices: OverrideChoice[] = [{ id: null, label: inheritLabel(level, inheritedId, names) }];
  const live: OverrideChoice[] = [];
  if (names.status === "ready") {
    for (const [id, label] of names.byId) if (!label.archived) live.push({ id, label: label.name });
  }
  live.sort((a, b) => a.label.localeCompare(b.label));
  if (current !== null && !live.some((c) => c.id === current)) live.unshift({ id: current, label: clientName(current, names) });
  return choices.concat(live);
}

/** What is being edited, for the copy: `{ level: "task", name: "T-3" }`; a project's name is not used. */
export interface OverrideSubject {
  level: OverrideLevel;
  name: string;
}

function subjectText(subject: OverrideSubject): string {
  return subject.level === "project" ? "this project" : `${subject.level} ${subject.name}`;
}

/**
 * The confirmation question for changing `from` to `to` (both overrides). Says
 * what the work will bill to afterwards, and for a project or epic that the
 * change reaches every task that inherits from it.
 */
export function confirmOverrideCopy(
  subject: OverrideSubject,
  from: string | null,
  to: string | null,
  inheritedId: string | null,
  names: ClientNames,
): { question: string; consequence: string } {
  const what = subjectText(subject);
  const toName = to === null ? null : clientName(to, names);
  let question: string;
  if (subject.level === "project") {
    question =
      to === null
        ? "Remove this project's client?"
        : from === null
          ? `Set this project's client to ${toName}?`
          : `Change this project's client from ${clientName(from, names)} to ${toName}?`;
  } else if (to === null) {
    question = `Clear the client set on ${what}? It will inherit ${inheritedId === null ? "no client" : clientName(inheritedId, names)}.`;
  } else if (from === null) {
    question = `Set ${what} to ${toName}? It inherits ${inheritedId === null ? "no client" : clientName(inheritedId, names)} now.`;
  } else {
    question = `Change the client set on ${what} from ${clientName(from, names)} to ${toName}?`;
  }
  const consequence =
    subject.level === "task"
      ? "This changes which client this task's work, and its time, is for."
      : `Every task in ${what} that does not set its own client changes with it.`;
  return { question, consequence };
}

/** What the editor and its page do after a failed write. */
export type OverrideRecovery =
  /** Re-read the row (and the board): it changed, or the outcome is unknown. */
  | "reload"
  /** Re-read the client list: the chosen client is no longer attached. */
  | "reload_clients"
  /** Stop offering the editor here: the caller does not hold billing. */
  | "no_billing"
  /** The session ended: sign in again. */
  | "sign_in"
  /** Nothing to re-read: edit and try again. */
  | "none";

export function clientWriteFailure(kind: ClientWriteErrorKind, level: OverrideLevel): { message: string; recovery: OverrideRecovery } {
  const it = level === "project" ? "this project" : `this ${level}`;
  switch (kind) {
    case "no_billing":
      return {
        message: "Changing which client work is for needs billing on this project (a manager, or billing access). Nothing was changed.",
        recovery: "no_billing",
      };
    case "stale":
      return {
        message: `Someone changed ${it} since you opened it. It has been reloaded: check its client and try again.`,
        recovery: "reload",
      };
    case "not_attached":
      return {
        message: "That client is not attached to this project any more. The client list has been reloaded. Nothing was changed.",
        recovery: "reload_clients",
      };
    case "held":
      return { message: "Another owner holds this task, so you can't change it. Nothing was changed.", recovery: "none" };
    case "gone":
      return { message: `${it[0].toUpperCase()}${it.slice(1)} no longer exists, or you can no longer see it.`, recovery: "reload" };
    case "signed_out":
      return { message: "Your session has ended. Sign in again, then retry.", recovery: "sign_in" };
    case "blocked":
      return { message: "The request was blocked before it reached the server. Nothing was changed.", recovery: "none" };
    case "invalid":
      return { message: "That client can't be used here. Nothing was changed.", recovery: "none" };
    default:
      return {
        message: "Couldn't confirm the change. It has been reloaded to show what was saved; try again if needed.",
        recovery: "reload",
      };
  }
}
