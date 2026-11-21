/**
 * Reordering cards within a board column (BOARDUI-14). Pure, no React, no fetch.
 *
 * A column shows its cards sorted by `position` (`StatusBoard`), ties in the
 * server's list order. A move writes ONE task: `PATCH {position}` with
 * `If-Match`, never a renumbering of the column (that would PATCH many tasks,
 * bump their versions under the agents holding them, and fail on every held
 * one). So a card lands strictly between the positions of its new neighbours.
 *
 * Many tasks share the default position (1000), and nothing fits strictly
 * between two equal positions. Then the card goes to the nearest place it can
 * reach: just before (moving up) or just after (moving down) the whole run of
 * equal positions. {@link planReorder} returns where it actually lands, so the
 * announcement is always true ("now 1 of 12").
 */
export interface Positioned {
  public_id: string;
  position: number;
}

/** Distance kept from the ends of a column, and the step past a single neighbour. */
export const POSITION_STEP = 1000;

export interface ReorderPlan {
  /** The position to PATCH. */
  position: number;
  /** The card's index in the column once moved (0-based), with the column re-sorted. */
  landedIndex: number;
}

/**
 * Plan moving `column[from]` so it ends at index `to` (0-based, in the column
 * without the card: its final index). Null when it would not move, or when no
 * position fits (floats exhausted between its new neighbours).
 * `column` must be in display order (position ascending, ties as shown).
 */
export function planReorder(column: ReadonlyArray<Positioned>, from: number, to: number): ReorderPlan | null {
  if (from < 0 || from >= column.length) return null;
  const target = Math.max(0, Math.min(column.length - 1, to));
  if (target === from) return null;
  const rest = column.filter((_, i) => i !== from);
  // Index in `rest` the card should be inserted before.
  const at = target;
  const prev = at > 0 ? rest[at - 1].position : null;
  const next = at < rest.length ? rest[at].position : null;
  let position: number;
  if (prev === null && next === null) return null;
  if (prev === null) position = (next as number) - POSITION_STEP;
  else if (next === null) position = prev + POSITION_STEP;
  else if (prev < next) position = midpoint(prev, next);
  else {
    // A run of equal positions: no room inside it. Go to the near edge of the run.
    const tie = prev; // === next
    if (target < from) {
      // Moving up: before the whole run.
      const below = rest.filter((c) => c.position < tie).map((c) => c.position);
      position = below.length ? midpoint(Math.max(...below), tie) : tie - POSITION_STEP;
    } else {
      const above = rest.filter((c) => c.position > tie).map((c) => c.position);
      position = above.length ? midpoint(tie, Math.min(...above)) : tie + POSITION_STEP;
    }
  }
  if (!Number.isFinite(position) || position === column[from].position) return null;
  const moved = { ...column[from], position };
  // Where it lands: after every card with a smaller-or-equal position that precedes it in a stable sort.
  const landed = [...rest, moved].map((c, i) => ({ c, i }));
  landed.sort((a, b) => a.c.position - b.c.position || (a.c === moved ? 1 : b.c === moved ? -1 : a.i - b.i));
  // Ties: the server orders equal positions by id; a moved card never lands inside a tie (strict midpoints / edges).
  const landedIndex = landed.findIndex((x) => x.c === moved);
  return { position, landedIndex };
}

/** The midpoint, or null-safe fallback when floats run out of room between `a < b`. */
function midpoint(a: number, b: number): number {
  const m = a + (b - a) / 2;
  return m > a && m < b ? m : NaN;
}
