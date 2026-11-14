import { describe, expect, it } from "vitest";

import { ApiError } from "../api/client";
import type { Note } from "../api/types";
import {
  describeRelation,
  describeTaskLoadError,
  formatTimestamp,
  parseTaskParam,
  sortNotesChronologically,
} from "./taskDetail";

const ID = "5749115e-8de1-464e-8a3a-01a062d546cf";

describe("parseTaskParam", () => {
  it("accepts a public_id and canonicalises case and surrounding space", () => {
    expect(parseTaskParam(ID)).toBe(ID);
    expect(parseTaskParam(` ${ID.toUpperCase()} `)).toBe(ID);
  });

  it.each([
    null,
    undefined,
    "",
    "5749115e",
    "T-12",
    `${ID}x`,
    `${ID}/../admin`,
    `"><script>alert(1)</script>`,
    `${ID}"] , [x="`,
    "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz",
  ])("rejects %s", (raw) => {
    expect(parseTaskParam(raw)).toBeNull();
  });
});

describe("sortNotesChronologically", () => {
  const note = (body: string, created_at: string): Note => ({ author: "a", body, created_at });

  it("orders oldest first, stably, with unparseable timestamps last, without mutating", () => {
    const input = [
      note("c", "2026-11-03T00:00:00+00:00"),
      note("bad", "not a date"),
      note("a", "2026-11-01T00:00:00+00:00"),
      note("b1", "2026-11-02T00:00:00+00:00"),
      note("b2", "2026-11-02T00:00:00+00:00"),
    ];
    const copy = [...input];
    expect(sortNotesChronologically(input).map((n) => n.body)).toEqual(["a", "b1", "b2", "c", "bad"]);
    expect(input).toEqual(copy);
  });
});

describe("formatTimestamp", () => {
  it("formats in UTC", () => {
    expect(formatTimestamp("2026-11-14T09:05:59+02:00")).toBe("2026-11-14 07:05 UTC");
  });
  it("returns null for missing or invalid input", () => {
    expect(formatTimestamp(null)).toBeNull();
    expect(formatTimestamp(undefined)).toBeNull();
    expect(formatTimestamp("nope")).toBeNull();
  });
});

describe("describeRelation", () => {
  it("phrases outgoing and incoming edges from this task's side", () => {
    expect(describeRelation({ direction: "outgoing", kind: "blocks", task: "T-2", created_at: "" })).toBe("Blocks T-2");
    expect(describeRelation({ direction: "incoming", kind: "blocks", task: "T-2", created_at: "" })).toBe(
      "T-2 blocks this task",
    );
    expect(describeRelation({ direction: "outgoing", kind: "relates", task: "T-3", created_at: "" })).toBe(
      "Relates to T-3",
    );
    expect(describeRelation({ direction: "outgoing", kind: "follow_up", task: "T-5", created_at: "" })).toBe(
      "Follow-up link to T-5",
    );
    expect(describeRelation({ direction: "incoming", kind: "follow_up", task: "T-5", created_at: "" })).toBe(
      "Follow-up link from T-5",
    );
    expect(describeRelation({ direction: "outgoing", kind: "new_kind", task: "T-4", created_at: "" })).toBe(
      "New kind link to T-4",
    );
  });

  it("never resolves a kind through the object prototype, and survives a null kind", () => {
    expect(describeRelation({ direction: "outgoing", kind: "constructor", task: "T-6", created_at: "" })).toBe(
      "Constructor link to T-6",
    );
    expect(describeRelation({ direction: "outgoing", kind: "toString", task: "T-6", created_at: "" })).toBe(
      "ToString link to T-6",
    );
    expect(() =>
      describeRelation({ direction: "outgoing", kind: null as unknown as string, task: "T-6", created_at: "" }),
    ).not.toThrow();
  });
});

describe("describeTaskLoadError", () => {
  it("explains a non-JSON 403 as an edge block, not a permissions problem", () => {
    expect(describeTaskLoadError(new ApiError(403, "x", undefined))).toMatch(/edge firewall/);
    expect(describeTaskLoadError(new ApiError(403, "x", { message: "no" }))).toBe(
      "No read access to this project (HTTP 403).",
    );
  });
  it("maps network, 404, 401 and other statuses to readable text", () => {
    expect(describeTaskLoadError(new ApiError(0, "x", null))).toMatch(/reach/);
    expect(describeTaskLoadError(new ApiError(404, "x", {}))).toMatch(/not found/);
    expect(describeTaskLoadError(new ApiError(401, "x", {}))).toMatch(/Sign in/);
    expect(describeTaskLoadError(new ApiError(500, "x", {}))).toBe("Could not load task (HTTP 500).");
    expect(describeTaskLoadError(new ApiError(200, "x", undefined))).toBe("Non-JSON response from the Spec Server API.");
  });
  it("never surfaces a raw parser error", () => {
    expect(describeTaskLoadError(new SyntaxError("Unexpected token '<'"))).toBe("Could not load task.");
  });
});
