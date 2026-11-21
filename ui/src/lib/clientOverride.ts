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
  if (inheritedId === null) return "Inherit: no client";
  return `Inherit: ${clientName(inheritedId, names)}`;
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

/** "moves to X", or "loses its client" when the destination is no client. */
function movesTo(afterId: string | null, afterName: string): string {
  return afterId === null ? "loses its client" : `moves to ${afterName}`;
}

function effectiveName(id: string | null, names: ClientNames): string {
  return id === null ? "no client" : clientName(id, names);
}

/**
 * The confirmation for changing the override `from` to `to`. `inheritedId` is
 * what `null` resolves to at this level (null for a project).
 *
 * Reports resolve a task's client from the CURRENT cascade when they are read
 * (nothing is snapshotted per time entry: `app/storage/report.py`), so the
 * consequence says that time already logged moves with the change. When the
 * effective client does not change (pinning the inherited client, or clearing
 * an override equal to it), it says so instead of claiming a move.
 */
export function confirmOverrideCopy(
  subject: OverrideSubject,
  from: string | null,
  to: string | null,
  inheritedId: string | null,
  names: ClientNames,
): { question: string; consequence: string } {
  const toName = to === null ? null : clientName(to, names);
  const after = effectiveName(subject.level === "project" ? to : to ?? inheritedId, names);
  if (subject.level === "project") {
    const question =
      to === null
        ? "Remove this project's client?"
        : from === null
          ? `Set this project's client to ${toName}?`
          : `Change this project's client from ${clientName(from, names)} to ${toName}?`;
    return {
      question,
      consequence: `Every task that has no client of its own and is in an epic with no client of its own ${movesTo(to, after)}, including time already logged on it.`,
    };
  }
  const what = `${subject.level} ${subject.name}`;
  const inherited = effectiveName(inheritedId, names);
  const question =
    to === null
      ? `Clear ${what}'s own client? It will inherit ${inherited}.`
      : from === null
        ? `Set ${what}'s client to ${toName}? It currently inherits ${inherited}.`
        : `Change ${what}'s client from ${clientName(from, names)} to ${toName}?`;
  const before = from ?? inheritedId;
  const parent = subject.level === "task" ? "epic or project" : "project";
  let consequence: string;
  if (before === (to ?? inheritedId)) {
    consequence =
      to === null
        ? `Its client stays ${after}, and from now on follows the ${parent}.`
        : `Its client stays ${after}, but no longer follows the ${parent}.`;
  } else if (subject.level === "task") {
    consequence = `Time already logged on this task ${movesTo(to ?? inheritedId, after)} too, in reports and billing.`;
  } else {
    consequence = `Every task in epic ${subject.name} without its own client ${movesTo(to ?? inheritedId, after)}, including time already logged on it.`;
  }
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

function cap(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function clientWriteFailure(kind: ClientWriteErrorKind, level: OverrideLevel): { message: string; recovery: OverrideRecovery } {
  const it = level === "project" ? "this project" : `this ${level}`;
  switch (kind) {
    case "no_billing":
      return {
        message: "You need billing access on this project (manager or billing member) to change clients. Nothing was changed.",
        recovery: "no_billing",
      };
    case "stale":
      return {
        message: `${cap(it)} changed since you opened it. Reloaded: check its client and try again. Nothing was changed.`,
        recovery: "reload",
      };
    case "not_attached":
      return {
        message: "That client is no longer attached to this project. Client list reloaded. Nothing was changed.",
        recovery: "reload_clients",
      };
    case "held":
      return { message: "Task is claimed by another owner. Nothing was changed.", recovery: "none" };
    case "gone":
      return { message: `${cap(it)} no longer exists, or you can no longer see it.`, recovery: "reload" };
    case "signed_out":
      return { message: "Your session has ended. Sign in again, then retry.", recovery: "sign_in" };
    case "blocked":
      return { message: "The request was blocked before it reached the server. Nothing was changed.", recovery: "none" };
    case "invalid":
      return { message: "That client can't be used here. Nothing was changed.", recovery: "none" };
    default:
      return {
        message: "The server did not confirm the change. Reloaded to show the saved client.",
        recovery: "reload",
      };
  }
}
