/** Render tests for the Milestones page pieces (SPRINT-19); SSR-only. The effects are covered by the headless flow. */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => false),
  getAccessToken: vi.fn(() => Promise.resolve(undefined)),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { ApiError } from "../api/client";
import type { Milestone, MilestoneProgress } from "../api/milestones";
import { MilestoneCard, progressReadError } from "./MilestonesPage";

const ms = (o: Partial<Milestone> = {}): Milestone => ({
  public_id: "m1", key: "v1.0", title: "Launch", description: null, due_date: null, state: "open",
  version: 1, created_at: "", updated_at: "", ...o,
});
const by = { todo: 1, in_progress: 0, blocked: 0, deferred: 0, other: 0 };
const prog = (o: Partial<MilestoneProgress> = {}): MilestoneProgress => ({
  milestone: "v1.0", milestone_id: "m1", title: "Launch", state: "open", due_date: null,
  total: 5, done: 3, excluded: 1, open: 1, by_status: by, percent_done: 75,
  by_sprint: [
    { sprint: "S 1/x", sprint_id: "s1", name: "First", state: "active", start_date: "2026-11-02", end_date: "2026-11-13",
      total: 5, done: 3, excluded: 1, open: 1, by_status: by, percent_done: 75 },
  ],
  ...o,
});

function render(p: Partial<Parameters<typeof MilestoneCard>[0]> = {}) {
  return renderToStaticMarkup(
    <MemoryRouter>
      <MilestoneCard slug="my proj" milestone={ms()} progress={prog()} source="browser" server={null} onRetry={() => {}} open={false} {...p} />
    </MemoryRouter>,
  );
}

describe("progressReadError", () => {
  it("429 no retry, 503 retry, 404 no retry, other retry", () => {
    expect(progressReadError(new ApiError(429, "x", null))).toEqual({ message: "Server count rate-limited (30 a minute per person). Reload the page in a minute.", retry: false });
    expect(progressReadError(new ApiError(503, "x", null))).toEqual({ message: "Server count timed out.", retry: true });
    expect(progressReadError(new ApiError(404, "x", null))).toEqual({ message: expect.stringContaining("no longer exists"), retry: false });
    expect(progressReadError(new ApiError(500, "x", null))).toEqual({ message: "Server count failed.", retry: true });
    expect(progressReadError(new Error("net"))).toEqual({ message: "Server count failed.", retry: true });
  });
});

describe("MilestoneCard", () => {
  it("escapes title and key as text", () => {
    const html = render({ milestone: ms({ title: "<img src=x onerror=1>", key: "<b>k</b>" }) });
    expect(html).not.toContain("<img");
    expect(html).not.toContain("<b>k");
    expect(html).toContain("&lt;img src=x onerror=1&gt;");
    expect(html).toContain("&lt;b&gt;k&lt;/b&gt;");
  });
  it("shows Open / Closed", () => {
    expect(render()).toContain(">Open<");
    expect(render({ milestone: ms({ state: "closed" }) })).toContain(">Closed<");
  });
  it("marks an open past-due milestone overdue, not a closed one", () => {
    const over = render({ milestone: ms({ due_date: "2000-01-01" }) });
    expect(over).toContain("milestone-card__due--overdue");
    expect(over).toMatch(/Overdue \d+d · due 1 Jan 2000/);
    const closed = render({ milestone: ms({ due_date: "2000-01-01", state: "closed" }) });
    expect(closed).toContain("Was due 1 Jan 2000");
    expect(closed).not.toContain("--overdue");
    expect(render({ milestone: ms({ due_date: "2999-01-01" }) })).not.toContain("--overdue");
  });
  it("renders a native progress with value/max and aria-labelledby the title", () => {
    const html = render();
    expect(html).toMatch(/<progress[^>]*max="4"/);
    expect(html).toMatch(/<progress[^>]*value="3"/);
    const title = /<h2[^>]*id="([^"]+)"/.exec(html)![1];
    expect(html).toContain(`aria-labelledby="${title}"`);
    expect(html).toContain("75% · 3/4 done");
    expect(html).not.toContain("style=");
  });
  it("renders no progress bar when nothing is countable; none renders no bar", () => {
    const html = render({ progress: prog({ total: 2, excluded: 2, done: 0, open: 0, percent_done: null, by_sprint: [] }) });
    expect(html).not.toContain("<progress");
    expect(html).toContain("All 2 cancelled/superseded");
    expect(html).toContain("2 cancelled/superseded, not counted");
    expect(html).toContain("No sprints.");
    expect(html).not.toContain("<details");
    expect(render({ progress: null })).not.toContain("<progress");
  });
  it("source copy", () => {
    expect(render({ source: "server" })).toContain("Server count.");
    expect(render({ source: "partial" })).toContain("May be low: partial task list.");
    const b = render({ source: "browser" });
    expect(b).not.toContain("Server count.");
    expect(b).not.toContain("May be low");
  });
  it("server error with and without a retry button", () => {
    const withRetry = render({ server: { status: "error", message: "Busy <now>", retry: true } });
    expect(withRetry).toContain('role="alert"');
    expect(withRetry).toContain("Busy &lt;now&gt;");
    expect(withRetry).toContain("Try again");
    const noRetry = render({ server: { status: "error", message: "Rate limited", retry: false } });
    expect(noRetry).toContain("Rate limited");
    expect(noRetry).not.toContain("Try again");
    const loading = render({ server: { status: "loading" } });
    expect(loading).toContain("Loading server count…");
    expect(loading).toMatch(/<p[^>]*role="status"[^>]*>Loading server count…/);
  });
  it("the selected card carries aria-current, others do not", () => {
    expect(render({ open: true })).toContain('aria-current="true"');
    expect(render({ open: false })).not.toContain("aria-current");
  });
  it("Sprints details open only when open", () => {
    expect(render({ open: true })).toMatch(/<details[^>]*\sopen=""/);
    expect(render({ open: false })).not.toMatch(/<details[^>]*\sopen/);
    expect(render()).toContain("Sprints (1)");
  });
  it("sprint links go to the board, encoded", () => {
    expect(render()).toContain('href="/boards/my%20proj?sprint=S%201%2Fx"');
  });
});

describe("MilestoneCard writer controls (SPRINT-22)", () => {
  const writer = { onEdit: vi.fn(), onNewSprint: vi.fn(), setState: vi.fn(), blockers: [] };
  it("a reader sees none", () => {
    const html = render();
    expect(html).not.toContain("data-milestone-edit");
    expect(html).not.toContain("Close milestone");
  });
  it("an open milestone: Edit, New sprint, Close", () => {
    const html = render({ writer });
    expect(html).toContain('data-milestone-edit="v1.0"');
    expect(html).toContain('data-milestone-new-sprint="v1.0"');
    expect(html).toContain("Close milestone…");
  });
  it("a closed milestone: Edit and Reopen, no New sprint", () => {
    const html = render({ writer, milestone: ms({ state: "closed" }) });
    expect(html).toContain("Reopen milestone…");
    expect(html).not.toContain("data-milestone-new-sprint");
  });
});
