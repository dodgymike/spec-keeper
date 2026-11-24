/**
 * Create and edit milestones and sprints (SPRINT-22): the forms' pure logic.
 * No React, no fetch. `components/PlanFormDialog.tsx` renders either spec.
 *
 * Contracts: `AGENTS_API.md` → "Milestones — versioned, unlike epics" and
 * "Sprints — versioned, one active per project". Both carry `version` and honour
 * `If-Match`, so (unlike epics) an edit needs no re-read guard: a stale save is
 * a 412 with nothing written, and the dialog re-reads and keeps the user's edits.
 *
 * Dates are calendar days (`YYYY-MM-DD`), sent exactly as the date input gives
 * them. Nothing here turns one into a `Date` in the browser's time zone: dates
 * compare as strings (ISO order is date order) and display in UTC, so a sprint
 * never moves a day for someone west of Greenwich.
 *
 * Server text is compared, never rendered.
 */
import { ApiError } from "../api/client";
import type { Milestone, MilestoneCreateBody, MilestonePatchBody } from "../api/milestones";
import type { Sprint, SprintCreateBody, SprintPatchBody } from "../api/sprints";
import { TaskConflictError, TaskForbiddenError, TaskNetworkError, TaskNotFoundError, TaskVersionConflictError } from "../api/tasksWrite";
import { stateLabel } from "./sprintBoard";
import { codePoints } from "./taskForm";

/** A milestone or sprint key (the server's `milestones.KEY_RE`). Case is kept: `v1.0` and `V1.0` differ. */
export const PLAN_KEY_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
/** Sprint keys the server reserves, in any case (`app/storage/sprints.py` `RESERVED_KEYS`). */
export const RESERVED_SPRINT_KEYS: readonly string[] = ["backlog", "none", "active"];

export const MILESTONE_TITLE_MAX = 500;
export const MILESTONE_DESCRIPTION_MAX = 20000;
export const SPRINT_NAME_MAX = 200;
export const SPRINT_GOAL_MAX = 4000;

export type PlanDraft = Record<string, string>;
export type PlanErrors = Partial<Record<string, string>>;

export interface PlanFieldSpec {
  name: string;
  label: string;
  type: "text" | "textarea" | "date" | "select";
  required: boolean;
  /** In code points; the input's `maxLength` is twice this (UTF-16), the check is exact. */
  max: number;
  hint?: string;
  /** Key only: shown on create, never editable. */
  createOnly?: boolean;
  rows?: number;
}

export interface ChangeLine {
  label: string;
  from: string;
  to: string;
}

/** What a create or a PATCH answers with: a milestone or a sprint. */
export type PlanItem = Milestone | Sprint;

export interface PlanSpec<T extends PlanItem, C, P extends object> {
  noun: "milestone" | "sprint";
  Noun: "Milestone" | "Sprint";
  /** The text fields the edge firewall can block, in words ("title or description"). */
  textWords: string;
  fields: readonly PlanFieldSpec[];
  draftOf(item: T): PlanDraft;
  empty(defaults?: PlanDraft): PlanDraft;
  /** Field → why it can't change on this item now (read-only with that hint). */
  locked(base: T | undefined): PlanErrors;
  validate(draft: PlanDraft, base: T | undefined, existingKeys: ReadonlyArray<string>): PlanErrors;
  buildCreate(draft: PlanDraft): C;
  buildPatch(base: T, draft: PlanDraft): P;
  describe(base: T, draft: PlanDraft): ChangeLine[];
  /** After a lost create answer: is the item that now has this key the one we sent? Every field compared. */
  sameAsSent(found: T, body: C): boolean;
  /** After a lost PATCH answer: does the item now hold every value we sent? */
  patchLanded(fresh: T, patch: P): boolean;
}

// --- shared checks -----------------------------------------------------------

/** A real calendar day as `YYYY-MM-DD` (years 0001-9999, what the server's date field takes). */
export function isIsoDate(value: string): boolean {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!m) return false;
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  if (y < 1) return false;
  // setUTCFullYear, not Date.UTC (which maps years 0-99 to 1900-1999); UTC, never local time.
  const t = new Date(0);
  t.setUTCFullYear(y, mo - 1, d);
  return t.getUTCFullYear() === y && t.getUTCMonth() === mo - 1 && t.getUTCDate() === d;
}

/** "16 Nov 2026" for a `YYYY-MM-DD` day, read in UTC so it never shifts by a day; the raw value if not a date. */
export function formatDay(iso: string | null | undefined): string {
  if (!iso) return "None";
  if (!isIsoDate(iso)) return iso;
  const d = new Date(`${iso}T00:00:00Z`);
  return d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
}

/**
 * Characters the server refuses in a title or name: control (tabs and line
 * breaks included), format (bidi overrides, zero-width), private-use, line and
 * paragraph separators, lone surrogates. ZWJ and emoji tag characters are allowed.
 */
export function hasBadNameChars(text: string): boolean {
  for (const ch of text) {
    if (ch === "‍") continue;
    const cp = ch.codePointAt(0) ?? 0;
    if (cp >= 0xe0020 && cp <= 0xe007f) continue;
    if (/[\p{Cc}\p{Cf}\p{Co}\p{Zl}\p{Zp}\p{Cs}]/u.test(ch)) return true;
  }
  return false;
}

/** NUL or a lone surrogate: neither backend can store it (description, goal). */
export function hasUnstorable(text: string): boolean {
  for (const ch of text) if (ch === "\u0000" || /\p{Cs}/u.test(ch)) return true;
  return false;
}

/** Long text as sent: trailing whitespace dropped (leading indentation kept); null when blank. */
export function longText(text: string): string | null {
  return text.trim() === "" ? null : text.replace(/\s+$/, "");
}

function keyError(noun: "milestone" | "sprint", key: string, existing: ReadonlyArray<string>): string | undefined {
  if (key === "") return noun === "milestone" ? "Enter a key, e.g. v1." : "Enter a key, e.g. S12.";
  if (!PLAN_KEY_RE.test(key)) return "Use up to 64 letters, digits, dots, hyphens or underscores, starting with a letter or digit.";
  if (noun === "sprint" && RESERVED_SPRINT_KEYS.includes(key.toLowerCase())) return `"${key}" is reserved. Pick another key.`;
  if (existing.includes(key)) return `${noun === "milestone" ? "Milestone" : "Sprint"} ${key} already exists. Pick another key.`;
  return undefined;
}

function nameError(label: "title" | "name", value: string, max: number): string | undefined {
  const v = value.trim();
  if (v === "") return `Enter a ${label}.`;
  if (codePoints(v) > max) return `Keep the ${label} to ${max} characters or fewer.`;
  if (hasBadNameChars(v)) return `Remove tabs, line breaks and invisible formatting characters from the ${label}.`;
  return undefined;
}

function textError(label: string, value: string, max: number): string | undefined {
  const v = longText(value) ?? "";
  if (codePoints(v) > max) return `Keep the ${label} to ${max.toLocaleString("en-GB")} characters or fewer.`;
  if (hasUnstorable(v)) return `The ${label} contains a character that can't be stored. Remove it and try again.`;
  return undefined;
}

const DATE_FORMAT = "Enter a date as YYYY-MM-DD, e.g. 2027-01-04.";
const short = (t: string | null | undefined) => (t == null || t.trim() === "" ? "None" : `${codePoints(t.trim()).toLocaleString("en-GB")} characters`);

// --- milestones ----------------------------------------------------------------

export const milestoneSpec: PlanSpec<Milestone, MilestoneCreateBody, MilestonePatchBody> = {
  noun: "milestone",
  Noun: "Milestone",
  textWords: "title or description",
  fields: [
    {
      name: "key",
      label: "Key",
      type: "text",
      required: true,
      max: 64,
      createOnly: true,
      hint: "Letters, digits, . - _, e.g. v1.0. Can't be changed later.",
    },
    { name: "title", label: "Title", type: "text", required: true, max: MILESTONE_TITLE_MAX },
    { name: "due_date", label: "Due date", type: "date", required: false, max: 10, hint: "For information only. Nothing happens on this date." },
    { name: "description", label: "Description", type: "textarea", required: false, max: MILESTONE_DESCRIPTION_MAX, rows: 4 },
  ],
  draftOf: (m) => ({ key: m.key, title: m.title, description: m.description ?? "", due_date: m.due_date ?? "" }),
  empty: (d = {}) => ({ key: "", title: "", description: "", due_date: "", ...d }),
  locked: () => ({}),
  validate(draft, base, existing) {
    const e: PlanErrors = {};
    if (!base) e.key = keyError("milestone", draft.key.trim(), existing);
    e.title = nameError("title", draft.title, MILESTONE_TITLE_MAX);
    if (draft.due_date !== "" && !isIsoDate(draft.due_date)) e.due_date = DATE_FORMAT;
    e.description = textError("description", draft.description, MILESTONE_DESCRIPTION_MAX);
    return prune(e);
  },
  buildCreate(draft) {
    const body: MilestoneCreateBody = { key: draft.key.trim(), title: draft.title.trim() };
    const d = longText(draft.description);
    if (d !== null) body.description = d;
    if (draft.due_date !== "") body.due_date = draft.due_date;
    return body;
  },
  buildPatch(base, draft) {
    // Only a field the user changed is sent: untouched server text (say a trailing newline) is never rewritten.
    const was = milestoneSpec.draftOf(base);
    const p: MilestonePatchBody = {};
    if (draft.title !== was.title && draft.title.trim() !== base.title) p.title = draft.title.trim();
    const d = longText(draft.description);
    if (draft.description !== was.description && d !== (base.description ?? null)) p.description = d;
    const due = draft.due_date === "" ? null : draft.due_date;
    if (due !== (base.due_date ?? null)) p.due_date = due;
    return p;
  },
  describe(base, draft) {
    const p = milestoneSpec.buildPatch(base, draft);
    const lines: ChangeLine[] = [];
    if (p.title !== undefined) lines.push({ label: "Title", from: base.title, to: p.title });
    if (p.due_date !== undefined) lines.push({ label: "Due date", from: formatDay(base.due_date), to: p.due_date === null ? "None (cleared)" : formatDay(p.due_date) });
    if (p.description !== undefined) lines.push({ label: "Description", from: short(base.description), to: p.description === null ? "None (cleared)" : short(p.description) });
    return lines;
  },
  sameAsSent: (m, b) =>
    m.version === 1 &&
    m.title === b.title && (m.description ?? null) === (b.description ?? null) && (m.due_date ?? null) === (b.due_date ?? null),
  patchLanded: (m, p) =>
    (p.title === undefined || m.title === p.title) &&
    (p.description === undefined || (m.description ?? null) === p.description) &&
    (p.due_date === undefined || (m.due_date ?? null) === p.due_date) &&
    (p.state === undefined || m.state === p.state),
};

// --- sprints -------------------------------------------------------------------

/** Why a sprint's dates and milestone can't change now (the server's rules), by field. */
export function sprintLocks(s: Pick<Sprint, "kind" | "state" | "key"> | undefined): PlanErrors {
  if (!s) return {};
  if (s.kind === "backlog") {
    const why = "The backlog sprint has no dates or milestone.";
    return { start_date: why, end_date: why, milestone: why };
  }
  const out: PlanErrors = {};
  if (s.state !== "planned" && s.state !== "active") {
    const why = `Dates can't change: ${s.key} is ${stateLabel(s.state).toLowerCase()}. Only a planned or active sprint can be re-dated.`;
    out.start_date = why;
    out.end_date = why;
  }
  if (s.state !== "planned") out.milestone = `The milestone can't change: ${s.key} is ${stateLabel(s.state).toLowerCase()}. Only a planned sprint can move to another milestone.`;
  return out;
}

export const sprintSpec: PlanSpec<Sprint, SprintCreateBody, SprintPatchBody> = {
  noun: "sprint",
  Noun: "Sprint",
  textWords: "name or goal",
  fields: [
    {
      name: "key",
      label: "Key",
      type: "text",
      required: true,
      max: 64,
      createOnly: true,
      hint: "Letters, digits, . - _, e.g. S12. Can't be changed later. Reserved: backlog, none, active.",
    },
    { name: "name", label: "Name", type: "text", required: true, max: SPRINT_NAME_MAX },
    { name: "milestone", label: "Milestone", type: "select", required: true, max: 64, hint: "Open milestones only." },
    { name: "start_date", label: "Start date", type: "date", required: true, max: 10 },
    {
      name: "end_date",
      label: "End date",
      type: "date",
      required: true,
      max: 10,
      hint: "On or after the start date. Calendar days (YYYY-MM-DD), no time zone.",
    },
    { name: "goal", label: "Goal", type: "textarea", required: false, max: SPRINT_GOAL_MAX, rows: 3 },
  ],
  draftOf: (s) => ({ key: s.key, name: s.name, goal: s.goal ?? "", start_date: s.start_date ?? "", end_date: s.end_date ?? "", milestone: s.milestone ?? "" }),
  empty: (d = {}) => ({ key: "", name: "", goal: "", start_date: "", end_date: "", milestone: "", ...d }),
  locked: sprintLocks,
  validate(draft, base, existing) {
    const e: PlanErrors = {};
    const lock = sprintLocks(base);
    if (!base) e.key = keyError("sprint", draft.key.trim(), existing);
    e.name = nameError("name", draft.name, SPRINT_NAME_MAX);
    if (!lock.milestone && draft.milestone === "") e.milestone = "Pick a milestone.";
    if (!lock.start_date) {
      if (draft.start_date === "") e.start_date = "Enter a start date.";
      else if (!isIsoDate(draft.start_date)) e.start_date = DATE_FORMAT;
      if (draft.end_date === "") e.end_date = "Enter an end date.";
      else if (!isIsoDate(draft.end_date)) e.end_date = DATE_FORMAT;
      // ISO days compare as strings: no Date, no time zone.
      else if (!e.start_date && draft.end_date < draft.start_date) e.end_date = "The end date must be on or after the start date.";
    }
    e.goal = textError("goal", draft.goal, SPRINT_GOAL_MAX);
    return prune(e);
  },
  buildCreate(draft) {
    const body: SprintCreateBody = {
      key: draft.key.trim(),
      name: draft.name.trim(),
      start_date: draft.start_date,
      end_date: draft.end_date,
      milestone: draft.milestone,
    };
    const g = longText(draft.goal);
    if (g !== null) body.goal = g;
    return body;
  },
  buildPatch(base, draft) {
    const lock = sprintLocks(base);
    // Only a field the user changed is sent (as for milestones).
    const was = sprintSpec.draftOf(base);
    const p: SprintPatchBody = {};
    if (draft.name !== was.name && draft.name.trim() !== base.name) p.name = draft.name.trim();
    const g = longText(draft.goal);
    if (draft.goal !== was.goal && g !== (base.goal ?? null)) p.goal = g;
    if (!lock.start_date) {
      if (draft.start_date !== (base.start_date ?? "")) p.start_date = draft.start_date;
      if (draft.end_date !== (base.end_date ?? "")) p.end_date = draft.end_date;
    }
    if (!lock.milestone && draft.milestone !== (base.milestone ?? "")) p.milestone = draft.milestone;
    return p;
  },
  describe(base, draft) {
    const p = sprintSpec.buildPatch(base, draft);
    const lines: ChangeLine[] = [];
    if (p.name !== undefined) lines.push({ label: "Name", from: base.name, to: p.name });
    if (p.milestone !== undefined) lines.push({ label: "Milestone", from: base.milestone ?? "None", to: p.milestone });
    if (p.start_date !== undefined) lines.push({ label: "Start date", from: formatDay(base.start_date), to: formatDay(p.start_date) });
    if (p.end_date !== undefined) lines.push({ label: "End date", from: formatDay(base.end_date), to: formatDay(p.end_date) });
    if (p.goal !== undefined) lines.push({ label: "Goal", from: short(base.goal), to: p.goal === null ? "None (cleared)" : short(p.goal) });
    return lines;
  },
  // version 1: never edited since its create, so an item someone has changed is not claimed as ours.
  sameAsSent: (s, b) =>
    s.version === 1 &&
    s.kind !== "backlog" &&
    s.name === b.name &&
    (s.goal ?? null) === (b.goal ?? null) &&
    s.start_date === b.start_date &&
    s.end_date === b.end_date &&
    s.milestone === b.milestone,
  patchLanded: (s, p) =>
    (p.name === undefined || s.name === p.name) &&
    (p.goal === undefined || (s.goal ?? null) === p.goal) &&
    (p.start_date === undefined || s.start_date === p.start_date) &&
    (p.end_date === undefined || s.end_date === p.end_date) &&
    (p.milestone === undefined || s.milestone === p.milestone),
};

/** "sprint S1" → "Sprint S1": a message's first word. */
function cap(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function prune(e: PlanErrors): PlanErrors {
  const out: PlanErrors = {};
  for (const [k, v] of Object.entries(e)) if (v !== undefined) out[k] = v;
  return out;
}

// --- after a stale save --------------------------------------------------------

/** For each field the user edited AND the other writer changed: the other writer's value ("Now saved: …"). */
export function conflictingPlanFields(draft: PlanDraft, before: PlanDraft, now: PlanDraft): PlanErrors {
  const out: PlanErrors = {};
  for (const f of Object.keys(draft)) {
    if (f === "key") continue;
    if (draft[f] !== before[f] && now[f] !== before[f] && now[f] !== draft[f]) out[f] = now[f];
  }
  return out;
}

/** The user's own edits on top of the fresh item; every field they did not touch takes the fresh value. */
export function rebasePlanDraft(draft: PlanDraft, before: PlanDraft, now: PlanDraft): PlanDraft {
  const out = { ...now };
  for (const f of Object.keys(draft)) if (f !== "key" && draft[f] !== before[f]) out[f] = draft[f];
  return out;
}

// --- failures ------------------------------------------------------------------

export interface PlanWriteFailure {
  kind: "stale" | "exists" | "gone" | "unknown" | "blocked" | "read_only" | "locked" | "invalid" | "signed_out" | "other";
  /** Ends by saying what was (not) written. */
  message: string;
  fields: PlanErrors;
  /** Re-read the item and keep the user's edits on top (412, or a state rule the page's copy was behind on). */
  reread: boolean;
  /** The milestone list is behind (a milestone closed or gone): the page reloads it. */
  reloadMilestones: boolean;
}

/** Server field names → the form's (the same names; listed so an unknown one is recognised). */
const KNOWN_FIELDS = new Set(["key", "title", "description", "due_date", "name", "goal", "start_date", "end_date", "milestone"]);

/** The server's exact texts (compared, never rendered). */
export const MILESTONE_NOT_FOUND = "Milestone not found.";
export const END_BEFORE_START = "end_date must not be before start_date.";

/**
 * Copy for a failed milestone or sprint create/save. `key` is the item's key;
 * `milestone` the milestone the form sent (sprints).
 */
export function planWriteFailure(
  err: unknown,
  spec: Pick<PlanSpec<PlanItem, unknown, object>, "noun" | "Noun" | "textWords">,
  action: "created" | "saved",
  key: string,
  milestone = "",
): PlanWriteFailure {
  const none = action === "created" ? "Nothing was created." : "Nothing was saved.";
  const f = (kind: PlanWriteFailure["kind"], message: string, fields: PlanErrors = {}, extra: Partial<PlanWriteFailure> = {}): PlanWriteFailure => ({
    kind,
    message,
    fields,
    reread: false,
    reloadMilestones: false,
    ...extra,
  });
  const it = `${spec.noun} ${key}`;
  if (err instanceof TaskForbiddenError) {
    if (err.blockedByEdge) {
      return f(
        "blocked",
        `The site's firewall blocked this text before it reached the Spec Server. It blocks some text that looks like shell commands or code. Edit the ${spec.textWords} and try again. ${none}`,
      );
    }
    return f("read_only", `You don't have write access to this project. ${none} Ask a project admin for writer access.`);
  }
  if (err instanceof TaskVersionConflictError) {
    return f("stale", `Not saved: someone changed ${it} since you opened it. Their version is shown under each field you also edited. Check, then review and save again.`, {}, { reread: true });
  }
  if (err instanceof TaskConflictError) {
    switch (err.code) {
      case "sprint_not_open":
        return f("locked", `${cap(it)} is no longer planned or active, so its dates can't change. It has been reloaded. ${none}`, { start_date: "Dates can't change now." }, { reread: true });
      case "sprint_not_planned":
        return f("locked", `${cap(it)} has started, so it can't move to another milestone. It has been reloaded. ${none}`, { milestone: "The milestone can't change now." }, { reread: true });
      case "sprint_is_backlog":
        return f("locked", `The backlog sprint has no dates or milestone. ${none}`, {}, { reread: true });
      case "milestone_closed":
        return f(
          "invalid",
          `Milestone ${milestone || "you picked"} is closed, so no sprint can target it. The milestone list has been reloaded: pick an open one. ${none}`,
          { milestone: "This milestone is closed. Pick an open one." },
          { reloadMilestones: true },
        );
      case "milestone_has_open_sprints":
        return f("other", `Sprints still target milestone ${key}. Close or cancel them first. ${none}`);
    }
    if (action === "created") return f("exists", `${spec.Noun} ${key} already exists. Pick another key. ${none}`, { key: `${spec.Noun} ${key} already exists.` });
    return f("other", `Conflict (HTTP 409). ${none} Close this, reload the page and try again.`);
  }
  if (err instanceof TaskNotFoundError) {
    if (spec.noun === "sprint" && err.message === MILESTONE_NOT_FOUND) {
      return f("invalid", `That milestone no longer exists. The milestone list has been reloaded: pick another. ${none}`, { milestone: "This milestone no longer exists. Pick another." }, { reloadMilestones: true });
    }
    return f("gone", action === "created" ? `This project no longer exists, or you can't see it. ${none}` : `${spec.Noun} ${key} no longer exists, or you can't see it. ${none}`);
  }
  const maybe = action === "created" ? `The ${spec.noun} may have been created.` : "Your changes may have been saved.";
  if (err instanceof TaskNetworkError) return f("unknown", `No response from the Spec Server. ${maybe}`);
  if (err instanceof ApiError) {
    if (err.status === 401) return f("signed_out", `Your session ended. Sign in again. ${none}`);
    if (err.status === 422) {
      if (err.message === END_BEFORE_START) return f("invalid", `The end date is before the start date. ${none}`, { end_date: "The end date must be on or after the start date." });
      if (/reserved/i.test(err.message)) return f("invalid", `That key is reserved. Pick another key. ${none}`, { key: `"${key}" is reserved. Pick another key.` });
      const json = (err.body as { errors?: { json?: unknown } } | null)?.errors?.json;
      const names = typeof json === "object" && json !== null ? Object.keys(json) : [];
      const fields: PlanErrors = {};
      for (const n of names) if (KNOWN_FIELDS.has(n)) fields[n] = "The server refused this value. Change it and try again.";
      if (names.some((n) => !KNOWN_FIELDS.has(n))) {
        return f("invalid", `The server didn't accept a field this page sent; the dashboard may be out of date. Copy what you typed, reload the page and try again. ${none}`, fields);
      }
      if (Object.keys(fields).length > 0) return f("invalid", `The server refused a value. Check the marked fields and try again. ${none}`, fields);
      return f("invalid", `The Spec Server refused this (HTTP 422). Check the fields and try again. ${none}`);
    }
    if (err.status >= 200 && err.status < 300) return f("unknown", `The Spec Server's answer (HTTP ${err.status}) could not be read. ${maybe}`);
    if (err.status === 0) return f("other", `This couldn't be sent. Reload the page and try again. ${none}`);
    if (err.status >= 500) return f("unknown", `Spec Server error (HTTP ${err.status}). ${maybe}`);
    if (err.status === 429) return f("other", `Too many requests. Wait a minute and try again. ${none}`);
    return f("other", `The server refused this (HTTP ${err.status}). ${none} Reload the page and try again.`);
  }
  return f("unknown", `Unexpected error. ${maybe}`);
}

// --- close / reopen a milestone --------------------------------------------------

export interface MilestoneStateOutcome {
  kind: "done" | "refused" | "read_only" | "reread" | "unknown";
  message: string;
}

/** The sprints that keep a milestone from closing: planned, active or closing ones that target it. */
export function blockingSprints(key: string, sprints: ReadonlyArray<Pick<Sprint, "key" | "milestone" | "state" | "kind">>): string[] {
  return sprints
    .filter((s) => s.kind !== "backlog" && s.milestone === key && (s.state === "planned" || s.state === "active" || s.state === "closing"))
    .map((s) => `${s.key} (${stateLabel(s.state).toLowerCase()})`);
}

/** A failed close or reopen. `blockers` comes from {@link blockingSprints} on the page's sprint list. */
export function milestoneStateFailure(err: unknown, key: string, to: "open" | "closed", blockers: ReadonlyArray<string>): MilestoneStateOutcome {
  const verb = to === "closed" ? "closed" : "reopened";
  if (err instanceof TaskConflictError && err.code === "milestone_has_open_sprints") {
    const list = blockers.length > 0 ? ` (${blockers.join(", ")})` : "";
    return {
      kind: "refused",
      message: `Not closed: sprints still target ${key}${list}. Close or cancel them first, or move a planned one to another milestone.`,
    };
  }
  if (err instanceof TaskVersionConflictError) return { kind: "reread", message: `Not ${verb}: ${key} changed since you loaded it. It has been reloaded: check it and try again.` };
  if (err instanceof TaskForbiddenError && !err.blockedByEdge) return { kind: "read_only", message: `Not ${verb}: you don't have write access to this project.` };
  if (err instanceof TaskForbiddenError) return { kind: "refused", message: `Not ${verb}: the site's firewall blocked the request. Reload and try again.` };
  if (err instanceof TaskNotFoundError) return { kind: "refused", message: `Not ${verb}: milestone ${key} no longer exists, or you can't see it.` };
  if (err instanceof TaskNetworkError || (err instanceof ApiError && err.status >= 500)) return { kind: "unknown", message: "" };
  if (err instanceof ApiError && err.status === 401) return { kind: "refused", message: `Not ${verb}: your session ended. Sign in again.` };
  if (!(err instanceof ApiError)) return { kind: "refused", message: `Not ${verb}: unexpected error. Reload the page and check ${key}.` };
  return { kind: "refused", message: `Not ${verb}: the server refused this (HTTP ${err.status || "no response"}). Reload the page and try again.` };
}

/** After a create on the board or a milestone: how to start it, and whether another sprint is in the way. */
export function startHint(created: Pick<Sprint, "key">, sprints: ReadonlyArray<Pick<Sprint, "key" | "kind" | "state">>): string {
  const active = sprints.find((s) => s.kind !== "backlog" && s.key !== created.key && (s.state === "active" || s.state === "closing"));
  if (!active) return `${created.key} is planned.`;
  return `${created.key} is planned. ${active.key} is active, and only one sprint can be active: close ${active.key} before starting ${created.key}.`;
}

/**
 * The sprint form's Milestone choices: OPEN milestones only, by key, labelled
 * "v1 – Launch (due 31 Dec 2026)". A sprint's current milestone that is closed
 * is not offered; the dialog still shows it as chosen ("(not open)").
 */
export function milestoneChoices(milestones: ReadonlyArray<Pick<Milestone, "key" | "title" | "state" | "due_date">>): Array<{ value: string; label: string }> {
  return milestones
    .filter((m) => m.state === "open" && PLAN_KEY_RE.test(m.key))
    .map((m) => ({ value: m.key, label: `${m.key} – ${m.title}${m.due_date && isIsoDate(m.due_date) ? ` (due ${formatDay(m.due_date)})` : ""}` }));
}
