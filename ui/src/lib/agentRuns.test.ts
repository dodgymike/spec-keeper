import { describe, expect, it } from "vitest";

import { summaryProblem, filterProblem, filtersFromSearch, problemField, rangeInstants, runQuery, runStatusLabel, searchFromFilters } from "./agentRuns";

const NOW = Date.UTC(2026, 10, 29, 15, 0, 0);

describe("filters in the URL", () => {
  it("defaults to the last 30 UTC days, no agent, no model, offset 0", () => {
    expect(filtersFromSearch(new URLSearchParams(""), NOW)).toEqual({ from: "2026-10-31", to: "2026-11-29", agent: "", model: "", offset: 0 });
  });

  it("round-trips, leaving out empty filters and a zero offset", () => {
    const f = { from: "2026-11-01", to: "2026-11-30", agent: "feature-runner", model: "claude-x", offset: 100 };
    const s = searchFromFilters(f);
    expect(s.toString()).toBe("from=2026-11-01&to=2026-11-30&agent=feature-runner&model=claude-x&offset=100");
    expect(filtersFromSearch(s, NOW)).toEqual(f);
    expect(searchFromFilters({ ...f, agent: "", model: "", offset: 0 }).toString()).toBe("from=2026-11-01&to=2026-11-30");
  });

  it("a malformed range falls back; a bad offset is 0; a deep one is capped at 5,000", () => {
    const f = filtersFromSearch(new URLSearchParams("from=nope&to=2026-11-30&offset=-3"), NOW);
    expect(f.from).toBe("2026-10-31");
    expect(f.offset).toBe(0);
    expect(filtersFromSearch(new URLSearchParams("offset=99999"), NOW).offset).toBe(5000);
  });
});

describe("filterProblem", () => {
  const ok = { from: "2026-11-01", to: "2026-11-30", agent: "", model: "", offset: 0 };
  it("accepts a valid range of any length", () => {
    expect(filterProblem(ok)).toBeNull();
    expect(filterProblem({ ...ok, from: "2020-01-01" })).toBeNull();
  });
  it("refuses a reversed range and names the field", () => {
    const p = filterProblem({ ...ok, from: "2026-12-01" })!;
    expect(p).toBe("reversed");
    expect(problemField(p)).toBe("to");
  });
  it("checks agent and model with the server's rules", () => {
    expect(filterProblem({ ...ok, agent: "feature-runner.v2_x" })).toBeNull();
    expect(filterProblem({ ...ok, agent: "-lead" })).toBe("agent_invalid");
    expect(filterProblem({ ...ok, agent: "a b" })).toBe("agent_invalid");
    expect(filterProblem({ ...ok, model: "claude-opus@2026/x:1" })).toBeNull();
    expect(filterProblem({ ...ok, model: "has space" })).toBe("model_invalid");
    expect(problemField("model_invalid")).toBe("model");
  });
});

describe("the API range", () => {
  it("is half-open: To is included, so the end is the next UTC midnight", () => {
    expect(rangeInstants("2026-11-01", "2026-11-30")).toEqual({ from: "2026-11-01T00:00:00Z", to: "2026-12-01T00:00:00Z" });
    expect(rangeInstants("2026-12-31", "2026-12-31")).toEqual({ from: "2026-12-31T00:00:00Z", to: "2027-01-01T00:00:00Z" });
  });
  it("runQuery leaves out empty filters", () => {
    expect(runQuery({ from: "2026-11-01", to: "2026-11-01", agent: "", model: "m", offset: 50 })).toEqual({
      from: "2026-11-01T00:00:00Z",
      to: "2026-11-02T00:00:00Z",
      model: "m",
      offset: 50,
    });
  });
});

it("labels every server run status and passes an unknown one through", () => {
  expect(["running", "blocked", "completed", "released", "aborted"].map(runStatusLabel)).toEqual(["Running", "Blocked", "Completed", "Released", "Aborted"]);
  expect(runStatusLabel("some_new")).toBe("some new");
});

describe("gap coverage: rangeInstants To-included rollover", () => {
  const to = (d: string) => rangeInstants("2026-01-01", d).to;
  it("month ends roll to the 1st of the next month", () => {
    expect(to("2026-01-31")).toBe("2026-02-01T00:00:00Z");
    expect(to("2026-04-30")).toBe("2026-05-01T00:00:00Z");
    expect(to("2026-11-30")).toBe("2026-12-01T00:00:00Z");
  });
  it("February: non-leap 28 to Mar 1; leap 28 to 29 and 29 to Mar 1; 1900-style century non-leap", () => {
    expect(to("2027-02-28")).toBe("2027-03-01T00:00:00Z");
    expect(to("2028-02-28")).toBe("2028-02-29T00:00:00Z");
    expect(to("2028-02-29")).toBe("2028-03-01T00:00:00Z");
    expect(to("2100-02-28")).toBe("2100-03-01T00:00:00Z");
  });
  it("year end rolls the year, and a mid-month day is just +1 (never the same day)", () => {
    expect(to("2026-12-31")).toBe("2027-01-01T00:00:00Z");
    expect(to("2026-06-15")).toBe("2026-06-16T00:00:00Z");
    expect(to("2026-06-15")).not.toBe("2026-06-15T00:00:00Z");
  });
  it("from is that day's own midnight, unshifted", () => {
    expect(rangeInstants("2026-03-01", "2026-03-01")).toEqual({ from: "2026-03-01T00:00:00Z", to: "2026-03-02T00:00:00Z" });
  });
  it("the upper bound of the validated range still maps", () => {
    expect(rangeInstants("2999-12-29", "2999-12-30").to).toBe("2999-12-31T00:00:00Z");
  });
});

describe("gap coverage: offset in the URL", () => {
  const off = (q: string) => filtersFromSearch(new URLSearchParams(q), NOW).offset;
  it("5000 is kept, deeper is capped, junk is 0", () => {
    expect(off("offset=5000")).toBe(5000);
    expect(off("offset=5001")).toBe(5000);
    expect(off("offset=99999")).toBe(5000);
    expect(off("offset=123456")).toBe(0); // six digits is junk, never a deep page
    expect(off("offset=1e3")).toBe(0);
    expect(off("offset=12.5")).toBe(0);
    expect(off("offset=")).toBe(0);
  });
  it("runQuery never moves the offset", () => {
    expect(runQuery({ from: "2026-11-01", to: "2026-11-01", agent: "", model: "", offset: 5000 }).offset).toBe(5000);
  });
});

describe("summaryProblem: the totals depend on the range only", () => {
  const ok = { from: "2026-11-01", to: "2026-11-30", agent: "", model: "", offset: 0 };
  it("ignores a bad agent or model, refuses a bad range", () => {
    expect(summaryProblem({ ...ok, agent: "a b", model: "x y" })).toBeNull();
    expect(summaryProblem({ ...ok, from: "2026-12-01" })).toBe("reversed");
    expect(summaryProblem({ ...ok, from: "" })).toBe("from_invalid");
  });
});
