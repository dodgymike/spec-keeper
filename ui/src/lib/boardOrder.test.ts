/** BOARDUI-14: reorder planning within a column. */
import { describe, expect, it } from "vitest";

import { POSITION_STEP, planReorder } from "./boardOrder";

const col = (...ps: number[]) => ps.map((p, i) => ({ public_id: `t${i}`, position: p }));

describe("planReorder", () => {
  it("lands strictly between distinct neighbours", () => {
    expect(planReorder(col(100, 200, 300), 2, 1)).toEqual({ position: 150, landedIndex: 1 });
    expect(planReorder(col(100, 200, 300), 0, 1)).toEqual({ position: 250, landedIndex: 1 });
  });
  it("goes a step past the end at the top or bottom", () => {
    expect(planReorder(col(100, 200, 300), 2, 0)).toEqual({ position: 100 - POSITION_STEP, landedIndex: 0 });
    expect(planReorder(col(100, 200, 300), 0, 2)).toEqual({ position: 300 + POSITION_STEP, landedIndex: 2 });
  });
  it("is null when the card would not move, or for a bad index", () => {
    expect(planReorder(col(100, 200), 1, 1)).toBeNull();
    expect(planReorder(col(100), 0, 1)).toBeNull();
    expect(planReorder(col(100, 200), 5, 0)).toBeNull();
    // A drop on the card just below: the final index equals the current one.
    expect(planReorder(col(100, 200, 300), 0, 0)).toBeNull();
  });
  it("in a run of equal positions, moves to the near edge of the run and says where it landed", () => {
    // t0..t3 all at 1000, t4 at 2000. Moving t3 up one has no room: it goes before the whole run.
    const c = col(1000, 1000, 1000, 1000, 2000);
    expect(planReorder(c, 3, 2)).toEqual({ position: 1000 - POSITION_STEP, landedIndex: 0 });
    // Moving t1 down one: after the run, before t4.
    expect(planReorder(c, 1, 2)).toEqual({ position: 1500, landedIndex: 3 });
  });
  it("with a smaller distinct value below the run, lands between it and the run", () => {
    const c = col(500, 1000, 1000, 1000);
    expect(planReorder(c, 3, 2)).toEqual({ position: 750, landedIndex: 1 });
  });
});
