import { describe, expect, it } from "vitest";

import type { Sprint } from "../api/sprints";
import { withAddedSprint } from "./useSprints";

const sp = (key: string) => ({ key }) as unknown as Sprint;

describe("withAddedSprint (SPRINT-22)", () => {
  it("adds a created sprint to its own project's list", () => {
    const prev = { slug: "a", sprints: [sp("S1")], failed: false };
    expect(withAddedSprint(prev, sp("S2"), "a").sprints?.map((s) => s.key)).toEqual(["S1", "S2"]);
  });
  it("never adds to another project's list (a late answer after a project switch)", () => {
    const prev = { slug: "b", sprints: [sp("S1")], failed: false };
    expect(withAddedSprint(prev, sp("S2"), "a")).toBe(prev);
  });
  it("no duplicate, nothing before the first load", () => {
    const prev = { slug: "a", sprints: [sp("S1")], failed: false };
    expect(withAddedSprint(prev, sp("S1"), "a")).toBe(prev);
    const empty = { slug: "a", sprints: null, failed: false };
    expect(withAddedSprint(empty, sp("S2"), "a")).toBe(empty);
  });
});
