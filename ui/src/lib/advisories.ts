/**
 * Advisories on successful writes (SPRINT-1, `AGENTS_API.md` → "Advisories on
 * successful writes"). A 2xx write may carry `advisories: [{code, field, phase,
 * enforce_after, message}]`: the write LANDED, and the server is saying that a
 * later phase will refuse the same request (e.g. `sprint_missing`: no sprint
 * now, required once the project's sprint policy is enforced).
 *
 * The write transport (`api/tasksWrite.ts` `send`) takes the array off the
 * record it returns and files it here, keyed by that object, so a task or epic
 * the page stores never carries a stale `advisories` key. Whoever holds the
 * returned object reads them with {@link advisoriesOf}. A copy (`{...task}`)
 * has none: read them at the call site, before spreading.
 *
 * The UI shows them as a calm note, never as an error: nothing failed.
 * `code` is the contract; `message` is server prose that may change, and is
 * never rendered. Known codes get our own copy ({@link advisoryText}); an
 * unknown code gets one generic line naming the code, so a new server code is
 * visible without the UI trusting its prose.
 */

export interface Advisory {
  code: string;
  /** The request field concerned, or null. */
  field: string | null;
  /** `"advisory"` today: accepted and warned. */
  phase: string | null;
  /** Informational `YYYY-MM-DD`, or null. Nothing flips on it. */
  enforce_after: string | null;
  message: string;
}

/** At most this many are kept from one response; at most this many characters of an unknown code's message are shown. */
const MAX_ADVISORIES = 10;
const MESSAGE_MAX = 300;

const store = new WeakMap<object, ReadonlyArray<Advisory>>();

function str(value: unknown, max = 200): string | null {
  return typeof value === "string" && value !== "" ? value.slice(0, max) : null;
}

/** The well-formed entries of a response's `advisories` value; anything else is dropped, never thrown on. */
export function readAdvisories(value: unknown): Advisory[] {
  if (!Array.isArray(value)) return [];
  const out: Advisory[] = [];
  for (const entry of value) {
    if (out.length >= MAX_ADVISORIES) break;
    if (typeof entry !== "object" || entry === null) continue;
    const e = entry as Record<string, unknown>;
    const code = str(e.code, 64);
    if (code === null) continue;
    out.push({
      code,
      field: str(e.field, 64),
      phase: str(e.phase, 32),
      enforce_after: typeof e.enforce_after === "string" && /^\d{4}-\d{2}-\d{2}/.test(e.enforce_after) ? e.enforce_after.slice(0, 10) : null,
      message: str(e.message, MESSAGE_MAX) ?? "",
    });
  }
  return out;
}

/** Files `advisories` against `result` (the transport does this). An empty list files nothing. */
export function rememberAdvisories(result: object, advisories: ReadonlyArray<Advisory>): void {
  if (advisories.length > 0) store.set(result, advisories);
}

/** The advisories the write that returned `result` carried; `[]` for none (or for a copy of it). */
export function advisoriesOf(result: unknown): ReadonlyArray<Advisory> {
  return typeof result === "object" && result !== null ? store.get(result) ?? [] : [];
}

function formatDay(day: string): string {
  const d = new Date(`${day}T00:00:00Z`);
  return Number.isNaN(d.getTime()) ? day : d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
}

/**
 * Our copy for one advisory. `entity` names what was written ("task" or
 * "epic"). Says what happened (it was saved), what will change, and what to do.
 */
export function advisoryText(advisory: Advisory, entity: "task" | "epic"): string {
  const day = advisory.enforce_after ? formatDay(advisory.enforce_after) : null;
  switch (advisory.code) {
    case "sprint_missing":
      if (entity === "task") {
        return day
          ? `Saved without a sprint. Required from ${day}: pick a sprint, or Backlog.`
          : "Saved without a sprint. This project will require one: pick a sprint, or Backlog.";
      }
      return day
        ? `Epic is in no sprint. Required from ${day}: add a sprint, or Backlog.`
        : "Epic is in no sprint. This project will require one: add a sprint, or Backlog.";
    case "reopen_without_flag":
      return `Saved. Reopening a finished ${entity} this way will need an explicit reopen${day ? ` from ${day}` : " later"}.`;
    default:
      return `Saved, with a server note (${advisory.code}).`;
  }
}
