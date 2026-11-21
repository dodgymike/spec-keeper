/**
 * The epic form's pure logic (BOARDUI-13): create an epic, and edit its title,
 * TL;DR and description. No React, no fetch.
 *
 * The API has no TL;DR field. The board's TL;DR is the first sentence of the
 * description's first paragraph (`extractTldr` in `epicBoard.ts`). So the form
 * splits the stored description at its first paragraph break: "TL;DR" edits the
 * first paragraph, "Details" the rest, and saving joins them with one blank
 * line. The card shows the first sentence of that paragraph, and the form
 * previews exactly that.
 *
 * Epics have no version and ignore `If-Match` (`AGENTS_API.md` → "Projects and
 * epics — no version"). An edit re-reads the epic first and writes nothing
 * when a field the PATCH would write moved since the form opened
 * ({@link staleFields}); the PATCH then sends only the changed fields. That is
 * not a lock (`DECISIONS.md`, BOARDUI-13).
 */
import type { Epic } from "../api/types";
import { extractTldr } from "./epicBoard";
import { codePoints } from "./taskForm";

/**
 * A new epic's key: what every existing key looks like (upper-case letter, then
 * up to 31 upper-case letters, digits, `_` or `-`). The server checks only that
 * it is unique; this keeps it a clean task-ID prefix and a safe URL segment.
 */
export const EPIC_KEY_RE = /^[A-Z][A-Z0-9_-]{0,31}$/;

/** UI bounds for an epic (the server sets none): the task limits, in code points. */
export const EPIC_TITLE_MAX = 512;
export const EPIC_TEXT_MAX = 16384;

export interface EpicDraft {
  /** Only on create; an epic's key never changes. */
  key: string;
  title: string;
  /** The description's first paragraph. */
  tldr: string;
  /** The rest of the description. */
  details: string;
}

export type EpicField = keyof EpicDraft;
export type EpicErrors = Partial<Record<EpicField, string>>;

export const EMPTY_EPIC: EpicDraft = { key: "", title: "", tldr: "", details: "" };

/** Split a stored description at its first paragraph break (a blank line). Leading blank lines are dropped. */
export function splitDescription(description: string | null | undefined): { tldr: string; details: string } {
  const text = (description ?? "").replace(/\r\n?/g, "\n").replace(/^(?:[ \t]*\n)+/, "");
  const m = /\n[ \t]*\n/.exec(text);
  if (!m) return { tldr: text.trimEnd(), details: "" };
  return { tldr: text.slice(0, m.index).trimEnd(), details: text.slice(m.index + m[0].length).replace(/^(?:[ \t]*\n)+/, "") };
}

/** Join the two fields back: one blank line between them; null when both are empty. */
export function joinDescription(tldr: string, details: string): string | null {
  const a = tldr.trim();
  // Details keep their leading indentation (a code block); only trailing whitespace goes.
  const b = details.trim() === "" ? "" : details.replace(/^(?:[ \t]*\n)+/, "").replace(/\s+$/, "");
  if (a === "" && b === "") return null;
  if (b === "") return a;
  if (a === "") return b;
  return `${a}\n\n${b}`;
}

/** What the epic card will show as its TL;DR for these fields. */
export function tldrPreview(draft: Pick<EpicDraft, "tldr" | "details">): string {
  return extractTldr(joinDescription(draft.tldr, draft.details));
}

export function draftFromEpic(epic: Epic): EpicDraft {
  return { key: epic.key, title: epic.title, ...splitDescription(epic.description) };
}

export function validateEpic(draft: EpicDraft, creating: boolean, existingKeys: ReadonlyArray<string>): EpicErrors {
  const errors: EpicErrors = {};
  if (creating) {
    const key = draft.key.trim();
    if (key === "") errors.key = "Enter a key, e.g. BRAND.";
    else if (!EPIC_KEY_RE.test(key)) errors.key = "Start with a capital letter; then capital letters, digits, - or _. 32 at most.";
    else if (existingKeys.includes(key)) errors.key = `Epic ${key} already exists. Pick another key.`;
  }
  const title = draft.title.trim();
  if (title === "") errors.title = "Enter a title.";
  else if (codePoints(title) > EPIC_TITLE_MAX) errors.title = `Keep the title to ${EPIC_TITLE_MAX} characters or fewer.`;
  const description = joinDescription(draft.tldr, draft.details) ?? "";
  if (codePoints(description) > EPIC_TEXT_MAX) {
    errors.details = `Keep the TL;DR and details to ${EPIC_TEXT_MAX.toLocaleString("en-GB")} characters or fewer together.`;
  }
  return errors;
}

/** `POST .../epics` body. The section is the server's default (`backlog`); no client (BOARDUI-9 sets that). */
export function buildEpicCreate(draft: EpicDraft): { key: string; title: string; description?: string } {
  const body: { key: string; title: string; description?: string } = { key: draft.key.trim(), title: draft.title.trim() };
  const description = joinDescription(draft.tldr, draft.details);
  if (description !== null) body.description = description;
  return body;
}

/** `PATCH .../epics/{key}` body: only what changed from `base` (as split by the form). */
export function buildEpicPatch(base: Epic, draft: EpicDraft): { title?: string; description?: string | null } {
  const patch: { title?: string; description?: string | null } = {};
  const title = draft.title.trim();
  if (title !== base.title) patch.title = title;
  const was = splitDescription(base.description);
  // Details compare with trimEnd, not trim: an edit to leading indentation (a code block) is a change.
  if (draft.tldr.trim() !== was.tldr.trim() || draft.details.trimEnd() !== was.details.trimEnd()) {
    patch.description = joinDescription(draft.tldr, draft.details);
  }
  return patch;
}

/**
 * The re-read guard: the fields the patch writes whose stored value moved
 * since the form opened (`seen`). Non-empty → refuse, write nothing.
 */
export function staleFields(seen: Epic, current: Epic, patch: { title?: unknown; description?: unknown }): Array<"title" | "description"> {
  const out: Array<"title" | "description"> = [];
  if (patch.title !== undefined && current.title !== seen.title) out.push("title");
  if (patch.description !== undefined && (current.description ?? null) !== (seen.description ?? null)) out.push("description");
  return out;
}

/**
 * After a stale refusal: for each field the user edited AND the other writer
 * changed, the other writer's value, to show under that field ("Now saved:
 * …") so a save never overwrites text the user has not seen.
 */
export function conflictingFields(draft: EpicDraft, oldBase: Epic, fresh: Epic): Partial<Record<EpicField, string>> {
  const before = draftFromEpic(oldBase);
  const now = draftFromEpic(fresh);
  const out: Partial<Record<EpicField, string>> = {};
  for (const field of ["title", "tldr", "details"] as const) {
    if (draft[field] !== before[field] && now[field] !== before[field]) out[field] = now[field];
  }
  return out;
}

/** After a stale refusal: keep the user's own edits on top of the fresh epic (as `rebaseDraft` does for tasks). */
export function rebaseEpicDraft(draft: EpicDraft, oldBase: Epic, fresh: Epic): EpicDraft {
  const before = draftFromEpic(oldBase);
  const now = draftFromEpic(fresh);
  const out = { ...now };
  for (const field of Object.keys(draft) as EpicField[]) {
    if (field !== "key" && draft[field] !== before[field]) out[field] = draft[field];
  }
  return out;
}

/** The review lines for an epic edit: the title old → new, and which description parts changed. */
export function describeEpicChanges(base: Epic, draft: EpicDraft): Array<{ label: string; from: string; to: string }> {
  const lines: Array<{ label: string; from: string; to: string }> = [];
  if (draft.title.trim() !== base.title) lines.push({ label: "Title", from: base.title, to: draft.title.trim() });
  const was = splitDescription(base.description);
  if (draft.tldr.trim() !== was.tldr.trim()) {
    lines.push({ label: "TL;DR", from: was.tldr.trim() === "" ? "None" : was.tldr.trim(), to: draft.tldr.trim() === "" ? "None (cleared)" : draft.tldr.trim() });
  }
  if (draft.details.trimEnd() !== was.details.trimEnd()) {
    const n = (t: string) => `${codePoints(t.trim()).toLocaleString("en-GB")} characters`;
    lines.push({ label: "Details", from: was.details.trim() === "" ? "None" : n(was.details), to: draft.details.trim() === "" ? "None (cleared)" : n(draft.details) });
  }
  return lines;
}
