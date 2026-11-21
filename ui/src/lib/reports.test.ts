/** BILLING-6 report helpers: UTC days, the 366-day rule, URL <-> query, durations, status columns, flag copy. */
import { describe, expect, it } from "vitest";

import {
  apiQuery,
  flagCopy,
  formatSeconds,
  formatUtcDay,
  needsBilling,
  paramsFromSearch,
  parseUtcDate,
  problemIsFrom,
  coarserGroups,
  statusHeader,
  utcDayHint,
  presetRange,
  rangeProblem,
  searchFromParams,
  statusColumns,
} from "./reports";

// 21 Nov 2026 00:30 UTC: still the 20th in America/Los_Angeles; presets must use the UTC day.
const NOW = Date.parse("2026-11-21T00:30:00Z");

describe("UTC days", () => {
  it("parses only real calendar days", () => {
    expect(parseUtcDate("2026-11-21")).toBe(Date.UTC(2026, 10, 21));
    expect(parseUtcDate("2026-02-30")).toBeNull();
    expect(parseUtcDate("2026-1-1")).toBeNull();
    expect(parseUtcDate("")).toBeNull();
    expect(parseUtcDate(null)).toBeNull();
  });

  it("presets are UTC days relative to the UTC today", () => {
    expect(presetRange("this_month", NOW)).toEqual({ from: "2026-11-01", to: "2026-11-21" });
    expect(presetRange("last_month", NOW)).toEqual({ from: "2026-10-01", to: "2026-10-31" });
    expect(presetRange("last_30_days", NOW)).toEqual({ from: "2026-10-23", to: "2026-11-21" });
    expect(presetRange("this_year", NOW)).toEqual({ from: "2026-01-01", to: "2026-11-21" });
    expect(presetRange("last_month", Date.parse("2026-01-15T00:00:00Z"))).toEqual({ from: "2025-12-01", to: "2025-12-31" });
  });

  it("formats a day as the UTC day whatever the browser zone", () => {
    expect(formatUtcDay("2026-11-01", "en-GB")).toBe("1 Nov 2026");
  });
});

describe("rangeProblem", () => {
  it("mirrors the server's ReportQuery rules", () => {
    expect(rangeProblem("2026-11-01", "2026-11-30")).toBeNull();
    expect(rangeProblem("2026-11-01", "2026-11-01")).toBeNull();
    expect(rangeProblem("", "2026-11-01")).toBe("from_invalid");
    expect(rangeProblem("2026-11-01", "x")).toBe("to_invalid");
    expect(rangeProblem("2026-11-02", "2026-11-01")).toBe("reversed");
    expect(rangeProblem("1999-12-31", "2000-01-02")).toBe("from_out_of_bounds");
    expect(rangeProblem("2999-12-30", "2999-12-31")).toBe("to_out_of_bounds");
    expect(problemIsFrom("from_out_of_bounds")).toBe(true);
    expect(problemIsFrom("to_out_of_bounds")).toBe(false);
    expect(problemIsFrom("reversed")).toBe(false);
    // 366 days inclusive is allowed, 367 is not (2028 is a leap year).
    expect(rangeProblem("2028-01-01", "2028-12-31")).toBeNull();
    expect(rangeProblem("2027-01-01", "2028-01-02")).toBe("too_long");
    expect(rangeProblem("2027-01-01", "2028-01-01")).toBeNull();
  });
});

describe("URL and API query", () => {
  it("defaults to this UTC month by client, tracked only", () => {
    expect(paramsFromSearch(new URLSearchParams(""), NOW)).toEqual({ from: "2026-11-01", to: "2026-11-21", groupBy: "client", status: false });
  });

  it("round-trips, and an unknown group_by falls back to client", () => {
    const p = paramsFromSearch(new URLSearchParams("from=2026-01-01&to=2026-01-31&group_by=task&include=tracked,status"), NOW);
    expect(p).toEqual({ from: "2026-01-01", to: "2026-01-31", groupBy: "task", status: true });
    expect(paramsFromSearch(searchFromParams(p), NOW)).toEqual(p);
    expect(paramsFromSearch(new URLSearchParams("group_by=evil"), NOW).groupBy).toBe("client");
  });

  it("never sends status with group_by=principal (the server refuses it)", () => {
    const p = paramsFromSearch(new URLSearchParams("from=2026-01-01&to=2026-01-31&group_by=principal&include=status"), NOW);
    expect(p.status).toBe(false);
    expect(apiQuery({ ...p, status: true }).get("include")).toBe("tracked");
  });

  it("builds the API query", () => {
    const q = apiQuery({ from: "2026-11-01", to: "2026-11-30", groupBy: "epic", status: true }, "csv");
    expect(q.toString()).toBe("from=2026-11-01&to=2026-11-30&group_by=epic&include=tracked%2Cstatus&format=csv");
    expect(apiQuery({ from: "2026-11-01", to: "2026-11-30", groupBy: "client", status: false }).has("format")).toBe(false);
  });

  it("knows which queries need billing", () => {
    expect(needsBilling({ from: "", to: "", groupBy: "principal", status: false })).toBe(true);
    expect(needsBilling({ from: "", to: "", groupBy: "client", status: true })).toBe(true);
    expect(needsBilling({ from: "", to: "", groupBy: "task", status: false })).toBe(false);
  });
});

describe("formatSeconds", () => {
  it("is whole minutes, hours not capped at a day", () => {
    expect(formatSeconds(0)).toBe("0 min");
    expect(formatSeconds(59)).toBe("under 1 min");
    expect(formatSeconds(60)).toBe("1 min");
    expect(formatSeconds(3600 + 5 * 60 + 59)).toBe("1 h 05 min");
    expect(formatSeconds(100 * 3600)).toBe("100 h 00 min");
    expect(formatSeconds(-1)).toBe("—");
    expect(formatSeconds("12")).toBe("—");
  });
});

describe("statusColumns and flags", () => {
  it("lists statuses present, in board order", () => {
    expect(statusColumns([{ blocked: 1, todo: 2 }, undefined, { in_progress: 3 }])).toEqual(["todo", "in_progress", "blocked"]);
  });

  it("has plain copy for every server flag", () => {
    expect(flagCopy("provisional")).toBe("Running timer: not priced yet");
    expect(flagCopy("deleted")).toBe("Task deleted");
    expect(flagCopy("no_rate")).toBe("No rate set: priced at 0");
    expect(flagCopy("unattributed")).toBe("No client: not billed");
    expect(flagCopy("some_new_flag")).toBe("some new flag");
    expect(flagCopy("provisional", false)).toBe("Running timer");
    expect(flagCopy("unattributed", true, "client")).toBe("Not billed");
    expect(flagCopy("unattributed", true, "task")).toBe("No client: not billed");
  });
});

describe("copy helpers", () => {
  it("names status columns once (no 'In In progress')", () => {
    expect(statusHeader("in_progress")).toBe("Time: In progress");
    expect(statusHeader("todo")).toBe("Time: To do");
  });

  it("explains a UTC day in local time, and says less on UTC", () => {
    expect(utcDayHint("4:00 PM", "America/Los_Angeles")).toBe("Days are UTC calendar days. A UTC day starts at 4:00 PM in America/Los_Angeles.");
    expect(utcDayHint(null, "UTC")).toBe("Days are UTC calendar days.");
  });

  it("suggests only other coarse groupings", () => {
    expect(coarserGroups("task")).toBe("client, project or epic");
    expect(coarserGroups("client")).toBe("project or epic");
    expect(coarserGroups("epic")).toBe("client or project");
  });
});
