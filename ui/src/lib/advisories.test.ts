import { describe, expect, it } from "vitest";

import { advisoriesOf, advisoryText, readAdvisories, rememberAdvisories } from "./advisories";

describe("readAdvisories", () => {
  it("keeps well-formed entries and drops malformed ones without throwing", () => {
    const out = readAdvisories([
      { code: "sprint_missing", field: "sprint", phase: "advisory", enforce_after: "2026-12-01", message: "m" },
      null,
      "str",
      42,
      { field: "x" },
      { code: "" },
      { code: 7 },
    ]);
    expect(out).toEqual([{ code: "sprint_missing", field: "sprint", phase: "advisory", enforce_after: "2026-12-01", message: "m" }]);
  });
  it("returns [] for non-arrays", () => {
    for (const v of [undefined, null, {}, "x", 3]) expect(readAdvisories(v)).toEqual([]);
  });
  it("caps the count at 10", () => {
    expect(readAdvisories(Array.from({ length: 25 }, () => ({ code: "a" })))).toHaveLength(10);
  });
  it("validates enforce_after as a date and trims it to the day", () => {
    const e = (v: unknown) => readAdvisories([{ code: "a", enforce_after: v }])[0].enforce_after;
    expect(e("2026-12-01T10:00:00Z")).toBe("2026-12-01");
    expect(e("soon")).toBeNull();
    expect(e("<b>2026-12-01")).toBeNull();
    expect(e(20261201)).toBeNull();
    expect(e(undefined)).toBeNull();
  });
  it("caps message length and defaults missing optional fields", () => {
    const [a] = readAdvisories([{ code: "a", message: "x".repeat(1000) }]);
    expect(a.message).toHaveLength(300);
    expect(a.field).toBeNull();
    expect(a.phase).toBeNull();
    expect(readAdvisories([{ code: "a" }])[0].message).toBe("");
  });
});

describe("remember / advisoriesOf", () => {
  it("is readable on the object, absent on a spread copy and on non-objects", () => {
    const rec = { a: 1 };
    const adv = readAdvisories([{ code: "sprint_missing" }]);
    rememberAdvisories(rec, adv);
    expect(advisoriesOf(rec)).toEqual(adv);
    expect(advisoriesOf({ ...rec })).toEqual([]);
    expect(advisoriesOf(null)).toEqual([]);
    expect(advisoriesOf("x")).toEqual([]);
  });
  it("files nothing for an empty list", () => {
    const rec = {};
    rememberAdvisories(rec, []);
    expect(advisoriesOf(rec)).toEqual([]);
  });
});

describe("advisoryText", () => {
  const adv = (over: object) => ({ code: "sprint_missing", field: null, phase: null, enforce_after: null, message: "", ...over });
  it("sprint_missing for a task, with and without a date", () => {
    expect(advisoryText(adv({ enforce_after: "2026-12-01" }), "task")).toBe(
      "Saved without a sprint. Required from 1 Dec 2026: pick a sprint, or Backlog.",
    );
    expect(advisoryText(adv({}), "task")).toBe("Saved without a sprint. This project will require one: pick a sprint, or Backlog.");
  });
  it("sprint_missing for an epic", () => {
    const t = advisoryText(adv({ enforce_after: "2026-12-01" }), "epic");
    expect(t).toBe("Epic is in no sprint. Required from 1 Dec 2026: add a sprint, or Backlog.");
    expect(advisoryText(adv({}), "epic")).toBe("Epic is in no sprint. This project will require one: add a sprint, or Backlog.");
  });
  it("unknown code shows a generic line naming the code, never the server's prose", () => {
    expect(advisoryText(adv({ code: "weird", message: "Heads up" }), "task")).toBe("Saved, with a server note (weird).");
    expect(advisoryText(adv({ code: "weird" }), "task")).toBe("Saved, with a server note (weird).");
  });
});
