/**
 * Milestone progress, computed in the browser (SPRINT-19; the same rules as
 * the server's `GET .../milestones/{key}/progress`, `AGENTS_API.md` → "Read
 * progress (SPRINT-10)"). No React, no fetch.
 *
 * A milestone's scope is every task whose CURRENT sprint targets it, in any
 * sprint state. `done` counts `done`; `excluded` counts `cancelled` and
 * `superseded` (out of the denominator); everything else is `open`, split by
 * status. `percent_done` = 100 * done / (total - excluded), one decimal, null
 * when nothing is countable. `by_sprint` lists every sprint that targets the
 * milestone, empty ones included, in sprint-list order.
 *
 * Why in the browser: the page already holds every task through the delta
 * feed, and the server's progress read costs about one read unit per task and
 * is rate-limited. {@link cacheMayBeIncomplete} says when the loaded list
 * cannot be trusted (the hydrate is capped), which is the only time the page
 * asks the server, once per page load.
 */
import type { MilestoneProgress, ProgressByStatus, ProgressCounts, SprintProgressRow, Milestone } from "../api/milestones";
import type { Sprint } from "../api/sprints";
import type { Task } from "../api/types";

const OPEN_STATUSES = ["todo", "in_progress", "blocked", "deferred"] as const;

function emptyCounts(): ProgressCounts {
  return { total: 0, done: 0, excluded: 0, open: 0, by_status: { todo: 0, in_progress: 0, blocked: 0, deferred: 0, other: 0 }, percent_done: null };
}

function add(c: ProgressCounts, status: string): void {
  c.total++;
  if (status === "done") c.done++;
  else if (status === "cancelled" || status === "superseded") c.excluded++;
  else {
    c.open++;
    const k = (OPEN_STATUSES as readonly string[]).includes(status) ? (status as keyof ProgressByStatus) : "other";
    c.by_status[k]++;
  }
}

/**
 * One decimal, like the server's Python `round(100.0 * done / denom, 1)`: an
 * exact tie rounds to the EVEN tenth (1/16 = 6.25% -> 6.2, not 6.3). Identical
 * to the server for every denominator below 2000 (above that Python rounds a
 * float, not the exact decimal); the browser never counts past the 1000-task
 * hydrate cap, so a browser card never disagrees with a server one. Null when
 * nothing is countable.
 */
export function percentDone(done: number, total: number, excluded: number): number | null {
  const denom = total - excluded;
  if (!(denom > 0)) return null;
  const num = 1000 * done;
  let q = Math.floor(num / denom);
  const r = num - q * denom;
  if (2 * r > denom || (2 * r === denom && q % 2 === 1)) q++;
  return q / 10;
}

function finish(c: ProgressCounts): ProgressCounts {
  c.percent_done = percentDone(c.done, c.total, c.excluded);
  return c;
}

/** Progress for every milestone, keyed by milestone key. */
export function computeProgress(
  milestones: ReadonlyArray<Milestone>,
  sprints: ReadonlyArray<Sprint>,
  tasks: ReadonlyArray<Pick<Task, "status" | "sprint">>,
): Map<string, MilestoneProgress> {
  const out = new Map<string, MilestoneProgress>();
  const rows = new Map<string, SprintProgressRow>();
  for (const m of milestones) {
    out.set(m.key, {
      milestone: m.key,
      milestone_id: m.public_id ?? null,
      title: m.title,
      state: m.state,
      due_date: m.due_date,
      ...emptyCounts(),
      by_sprint: [],
    });
  }
  for (const s of sprints) {
    if (s.kind === "backlog" || s.milestone === null) continue;
    const mp = out.get(s.milestone);
    if (!mp) continue;
    const row: SprintProgressRow = {
      sprint: s.key,
      sprint_id: s.public_id ?? null,
      name: s.name,
      state: s.state,
      start_date: s.start_date,
      end_date: s.end_date,
      ...emptyCounts(),
    };
    mp.by_sprint.push(row);
    rows.set(s.key, row);
  }
  const milestoneOf = new Map<string, string>();
  for (const s of sprints) if (s.kind !== "backlog" && s.milestone !== null && out.has(s.milestone)) milestoneOf.set(s.key, s.milestone);
  for (const t of tasks) {
    if (!t.sprint) continue;
    const mk = milestoneOf.get(t.sprint);
    const row = rows.get(t.sprint);
    if (!mk || !row) continue;
    add(out.get(mk)!, t.status);
    add(row, t.status);
  }
  for (const mp of out.values()) {
    finish(mp);
    mp.by_sprint.forEach(finish);
  }
  return out;
}

/**
 * True when the loaded task list may be missing tasks, so computed counts
 * could be low: the hydrate fetched a full page (`HYDRATE_TASK_LIMIT`), or
 * tasks predate `sprint` (an old server: every `sprint` undefined).
 */
export function cacheMayBeIncomplete(tasks: ReadonlyArray<Pick<Task, "sprint">>, hydrateLimit: number): boolean {
  return tasks.length >= hydrateLimit || (tasks.length > 0 && tasks.every((t) => t.sprint === undefined));
}

/** "75% · 30/40 done" (percent first: what a manager reads first); "No tasks" / "All 3 cancelled/superseded" when nothing is countable. */
export function progressLine(c: Pick<ProgressCounts, "done" | "total" | "excluded" | "percent_done">): string {
  const denom = c.total - c.excluded;
  if (denom <= 0) return c.total === 0 ? "No tasks" : `All ${c.total} cancelled/superseded`;
  return `${c.percent_done ?? 0}% · ${c.done}/${denom} done`;
}

/** The sprint table's Done cell: "2/4 (50%)", or "—" when nothing is countable. */
export function doneCell(c: Pick<ProgressCounts, "done" | "total" | "excluded" | "percent_done">): string {
  const denom = c.total - c.excluded;
  return denom <= 0 ? "—" : `${c.done}/${denom} (${c.percent_done ?? 0}%)`;
}

/**
 * Due-date wording relative to `today` (YYYY-MM-DD, UTC): "Due 31 Mar 2027";
 * an open milestone past it says how far it slipped, "Overdue 8d · due 15 Nov
 * 2026" (text, not just colour); a closed one past it "Was due …".
 */
export function dueLine(due: string | null, state: string, today: string): string | null {
  if (!due) return null;
  const day = due.slice(0, 10);
  const d = new Date(`${day}T00:00:00Z`);
  const t = new Date(`${today}T00:00:00Z`);
  if (Number.isNaN(d.getTime()) || Number.isNaN(t.getTime())) return null;
  const text = d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
  if (day < today) {
    if (state === "open") return `Overdue ${Math.round((t.getTime() - d.getTime()) / 86_400_000)}d · due ${text}`;
    return `Was due ${text}`;
  }
  return `Due ${text}`;
}

/** Open milestones first (soonest due first, undated last), then closed ones; by key within. */
export function orderMilestones(ms: ReadonlyArray<Milestone>): Milestone[] {
  const rank = (m: Milestone) => (m.state === "open" ? 0 : 1);
  return [...ms].sort(
    (a, b) =>
      rank(a) - rank(b) ||
      (a.due_date ?? "9999").localeCompare(b.due_date ?? "9999") ||
      a.key.localeCompare(b.key),
  );
}

/**
 * Which ONE milestone the server is asked about: none while the loaded task
 * list is complete; else the chosen one (`?milestone=`) when it exists, else
 * the first open one in display order.
 */
export function serverReadKey(
  incomplete: boolean,
  selected: string | null,
  ordered: ReadonlyArray<Pick<Milestone, "key" | "state">>,
): string | null {
  if (!incomplete) return null;
  if (selected !== null && ordered.some((m) => m.key === selected)) return selected;
  return ordered.find((m) => m.state === "open")?.key ?? null;
}

/**
 * The server read's budget for one page load: each (project, milestone) is
 * asked at most once, whatever re-renders, refreshes or polls happen; only an
 * explicit retry (`force`) asks again. `begin` answers whether to send.
 */
export class ProgressReadLedger {
  private asked = new Set<string>();

  begin(slug: string, key: string, force = false): boolean {
    const id = `${slug}\u0000${key}`;
    if (this.asked.has(id) && !force) return false;
    this.asked.add(id);
    return true;
  }
}
