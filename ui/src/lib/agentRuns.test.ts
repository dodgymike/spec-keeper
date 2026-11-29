import { describe, expect, it } from "vitest";

import { filterProblem, filtersFromSearch, problemField, rangeInstants, runQuery, runStatusLabel, searchFromFilters } from "./agentRuns";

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
