import { describe, expect, it } from "vitest";
import { actorParts, actorText, actorTitle, shortActor } from "./authorship";

const SUB = "3f2a1b2c-0d4e-4f60-8a1b-2c3d4e5f6a7b";

describe("authorship display", () => {
  it("leads with the gate's label and shows the verified poster after it", () => {
    expect(actorText("spec-keeper", "reviewer")).toBe("reviewer (via spec-keeper)");
    expect(actorTitle("spec-keeper", "reviewer")).toBe(
      'Verified poster: spec-keeper. Label "reviewer" is unverified.',
    );
  });
  it("shortens a uuid poster inline and keeps it whole in the tooltip", () => {
    expect(shortActor(SUB)).toBe("3f2a1b2c…");
    expect(actorText(SUB, "reviewer")).toBe("reviewer (via 3f2a1b2c…)");
    expect(actorTitle(SUB, "reviewer")).toContain(SUB);
    expect(actorText(SUB, null)).toBe("3f2a1b2c…");
    expect(actorTitle(SUB, null)).toBe(`Verified poster: ${SUB}.`);
  });
  it("shows one name when they agree or one is missing", () => {
    expect(actorText("alice", "alice")).toBe("alice");
    expect(actorText("alice", null)).toBe("alice");
    expect(actorText(null, "planner")).toBe("planner");
    expect(actorText(undefined, undefined)).toBe("—");
    expect(actorText("", "")).toBe("—");
    expect(actorTitle("alice", "alice")).toBeUndefined();
    expect(actorTitle("alice", null)).toBeUndefined();
  });
  it("keeps the verified poster a separate part, so a look-alike label cannot replace it", () => {
    expect(actorParts("spec-keeper", "x (via spec-admin)")).toEqual({
      primary: "x (via spec-admin)",
      via: "spec-keeper",
    });
  });
});
