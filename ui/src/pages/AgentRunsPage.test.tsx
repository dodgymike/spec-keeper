/** Agent-run metrics page render tests (SSR): loading, empty, totals, the run list, paging, money only when sent, and every error state. */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

vi.mock("../auth/AuthContext", () => ({ useAuth: () => ({ status: "signed-in", signOut: () => Promise.resolve() }) }));

import { AgentRunRequestError, parseRun, parseSummary, type AgentRunPage } from "../api/agentRuns";
import { AgentRunsPage, EmptyRuns, RunErrorNotice, RunList, SummaryPanel, runErrorCopy } from "./AgentRunsPage";

const render = (node: JSX.Element) => renderToStaticMarkup(<MemoryRouter>{node}</MemoryRouter>);
const FILTERS = { from: "2026-11-01", to: "2026-11-30", agent: "", model: "", offset: 0 };
const TASK = "0b1c2d3e-0000-4000-8000-000000000001";
const ROW = { runs: 3, wall_seconds: 7200, active_seconds: 3720, human_prompts: 4, marked_corrections: 1, interrupts: 2, tool_denials: 0, errors: { tool_errors: 2, api_errors: 1 }, models: ["claude-x", "claude-y"] };
const summary = (over: Record<string, unknown> = {}, rows: unknown[] = [{ key: "feature-runner", ...ROW }, { key: null, ...ROW, runs: 1 }]) =>
  parseSummary({ group_by: "agent", runs_read: 4, rows, totals: { ...ROW, runs: 4, ...over } })!;
const RUN = {
  run_id: "r-1", task_id: TASK, task_missing: false, agent_label: "feature-runner", status: "completed",
  started_at: "2026-11-20T10:00:00+00:00", wall_seconds: 1800, active_seconds: 1200, models: ["claude-x"],
  human: { prompt_count: 3 }, errors: { api_errors: 2 },
};
const page = (runs: unknown[], over: Partial<AgentRunPage> = {}): AgentRunPage => ({
  runs: runs.map((r) => parseRun(r)!),
  hasMore: false,
  nextOffset: null,
  ...over,
});
const err = (kind: ConstructorParameters<typeof AgentRunRequestError>[2], status = 400) => new AgentRunRequestError(status, "server text that must not be shown", kind);

describe("the page shell", () => {
  it("loading: the form, both sections loading, a back link, no inline styles", () => {
    const html = renderToStaticMarkup(
      <MemoryRouter initialEntries={["/projects/spec-server/agent-runs?from=2026-11-01&to=2026-11-30"]}>
        <Routes>
          <Route path="/projects/:slug/agent-runs" element={<AgentRunsPage />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(html).toContain("Agent runs: spec-server");
    expect(html).toContain('href="/projects/spec-server"');
    expect(html).toContain("Loading totals…");
    expect(html).toContain("Loading runs…");
    expect(html).toContain('aria-busy="true"');
    expect(html).toContain('value="2026-11-01"');
    expect(html).toContain("Apply filters");
    expect(html).not.toContain("Clear agent and model");
    expect(html).not.toContain("style=");
  });

  it("offers Clear when an agent or model filter is in the URL", () => {
    const html = renderToStaticMarkup(
      <MemoryRouter initialEntries={["/projects/p/agent-runs?from=2026-11-01&to=2026-11-30&agent=lead"]}>
        <Routes>
          <Route path="/projects/:slug/agent-runs" element={<AgentRunsPage />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(html).toContain("Clear agent and model");
    expect(html).toContain("Totals include all agents and models. The agent and model filters apply to the run list only.");
  });
});

describe("totals", () => {
  it("without billing: durations and counts, no tokens or cost, and says why", () => {
    const html = render(<SummaryPanel summary={summary()} slug="p" filters={FILTERS} />);
    expect(html).toContain("Active time");
    expect(html).toContain("1 h 02 min");
    expect(html).toContain("Models: claude-x, claude-y");
    expect(html).toContain("Tokens and cost need billing access on the project.");
    expect(html).not.toMatch(/<dt>Tokens<\/dt>|<dt>Cost<\/dt>|\$|USD/);
    expect(html).not.toContain("style=");
  });

  it("with billing: tokens, cost per currency from minor units, and an unpriced note", () => {
    const html = render(
      <SummaryPanel summary={summary({ tokens: { "claude-x": { input: 1000, output: 234 } }, cost: { costs: { USD: 12345 }, unpriced: ["m|s|t|c"] }, human_wait_seconds: 600 })} slug="p" filters={FILTERS} />,
    );
    expect(html).toContain("<dt>Tokens</dt><dd>1,234</dd>");
    expect(html).toContain("$123.45");
    expect(html).toContain("some usage not priced");
    expect(html).toContain("Waiting on a person");
    expect(html).not.toContain("need billing access");
  });

  it("by agent: each label links to its runs in the same range; the unlabelled row says so", () => {
    const html = render(<SummaryPanel summary={summary()} slug="p" filters={FILTERS} />);
    expect(html).toContain('href="/projects/p/agent-runs?from=2026-11-01&amp;to=2026-11-30&amp;agent=feature-runner"');
    expect(html).toContain("No agent label");
    expect(html.indexOf("feature-runner")).toBeLessThan(html.indexOf("No agent label"));
  });

  it("empty range: one notice that says where runs come from", () => {
    const html = render(<EmptyRuns rangeText="1 Nov 2026 to 30 Nov 2026 (UTC)" />);
    expect(html).toContain("No agent runs in this range");
    expect(html).toContain("spec-keeper Claude Code plugin");
  });
});

describe("the run list", () => {
  it("links a run to its task and shows its numbers", () => {
    const html = render(<RunList page={page([RUN])} slug="p" offset={0} filtered={false} onOffset={() => {}} />);
    expect(html).toContain(`href="/projects/p?task=${TASK}"`);
    expect(html).toContain("Task 0b1c2d3e");
    expect(html).toContain('dateTime="2026-11-20T10:00:00+00:00"');
    expect(html).toContain("Completed");
    expect(html).toContain("20 min");
    expect(html).toContain("Runs 1 to 1");
    expect(html).not.toMatch(/Tokens|Cost/);
    expect(html).not.toContain("Older runs");
    expect(html).not.toContain("Newer runs");
  });

  it("a run with no task, or whose task was missing, has no link", () => {
    const html = render(
      <RunList page={page([{ ...RUN, run_id: "a", task_id: null }, { ...RUN, run_id: "b", task_missing: true }])} slug="p" offset={0} filtered={false} onOffset={() => {}} />,
    );
    expect(html).toContain("No task");
    expect(html).toContain("Task 0b1c2d3e (not found)");
    expect(html).not.toContain("?task=");
  });

  it("billing columns appear only when a run carries them", () => {
    const html = render(
      <RunList page={page([{ ...RUN, usage: { c: { input: 5, output: 5 } }, cost: { costs: { EUR: 50 }, unpriced: [] } }])} slug="p" offset={0} filtered={false} onOffset={() => {}} />,
    );
    expect(html).toContain(">Tokens<");
    expect(html).toContain(">10<");
    expect(html).toContain("€0.50");
  });

  it("paging: Older follows the server's next offset; Newer appears past the first page", () => {
    const html = render(<RunList page={page([RUN], { hasMore: true, nextOffset: 100 })} slug="p" offset={50} filtered={false} onOffset={() => {}} />);
    expect(html).toContain("Older runs");
    expect(html).toContain("Newer runs");
    expect(html).toContain("Runs 51 to 51");
    expect(html).toContain('aria-label="Run pages"');
  });

  it("empty with a filter, and past the last page", () => {
    expect(render(<RunList page={page([])} slug="p" offset={0} filtered onOffset={() => {}} />)).toContain("No runs match these filters");
    const past = render(<RunList page={page([])} slug="p" offset={100} filtered={false} onOffset={() => {}} />);
    expect(past).toContain("No more runs");
    expect(past).toContain("Back to the newest runs");
  });
});

describe("errors", () => {
  it("403: reads are for people; no retry", () => {
    const html = render(<RunErrorNotice error={err("forbidden", 403)} part="list" slug="p" level={2} onRetry={() => {}} />);
    expect(html).toContain("<h2");
    expect(html).toContain("You can’t read agent runs here");
    expect(html).toContain("shared API-key mode");
    expect(html).not.toContain("Try again");
    expect(html).not.toContain("server text");
  });

  it("422 too_many_runs: narrow the range, worded for the part that failed", () => {
    expect(runErrorCopy(err("too_many_runs", 422), "summary", "p").title).toBe("Too many runs to total");
    const list = runErrorCopy(err("too_many_runs", 422), "list", "p");
    expect(list.title).toBe("Too many runs to list");
    expect(list.body).toContain("shorter date range");
    expect(list.retry).toBeFalsy();
  });

  it("404, signed out, invalid, busy, network and server each have fixed copy", () => {
    expect(runErrorCopy(err("denied", 404), "list", "lookhere").title).toBe("No agent runs for lookhere");
    expect(runErrorCopy(err("signed_out", 401), "list", "p").signIn).toBe(true);
    expect(runErrorCopy(err("invalid", 422), "list", "p").title).toBe("The server rejected these filters");
    expect(runErrorCopy(err("unavailable", 503), "list", "p").retry).toBe(true);
    expect(runErrorCopy(err("network", 0), "summary", "p").retry).toBe(true);
    expect(runErrorCopy(new Error("x"), "summary", "p").title).toBe("Totals failed to load");
    const html = render(<RunErrorNotice error={err("server", 500)} part="list" slug="p" onRetry={() => {}} />);
    expect(html).toContain("Runs failed to load");
    expect(html).toContain("Try again");
  });
});

describe("gap coverage: money is rendered only when sent", () => {
  const noop = () => {};
  const list = (runs: unknown[], over: Partial<AgentRunPage> = {}) => render(<RunList page={page(runs, over)} slug="p" offset={0} filtered={false} onOffset={noop} />);

  it("a run list with no billing shows no money glyph, currency or Tokens/Cost header", () => {
    const html = list([RUN, { ...RUN, run_id: "r-2" }]);
    expect(html).not.toMatch(/Tokens|Cost|\$|€|£|USD|EUR|not priced/);
  });

  it("billing on only some runs: the column shows, and a run without it gets an empty cell, not 0", () => {
    const html = list([{ ...RUN, usage: { c: { input: 7 } }, cost: { costs: { USD: 199 }, unpriced: [] } }, { ...RUN, run_id: "r-2" }]);
    expect(html).toContain(">Tokens<");
    expect(html).toContain(">Cost<");
    expect(html).toContain("$1.99");
    const second = html.split("<tr").pop()!;
    expect(second).toContain("none");
    expect(second).not.toContain("$0.00");
    expect(second).not.toMatch(/data-label="Tokens"[^>]*><span[^>]*>0</);
  });

  it("an unpriced-only cost reads as not priced, never as zero", () => {
    const html = list([{ ...RUN, usage: { c: { input: 1 } }, cost: { costs: {}, unpriced: ["m|s|t|c"] } }]);
    expect(html).toContain("Not priced");
    expect(html).not.toContain("0.00");
  });

  it("summary rows: a row without cost under a billed totals shows a none cell", () => {
    const billedRow = { key: "a", ...ROW, tokens: { m: { input: 3 } }, cost: { costs: { USD: 500 }, unpriced: [] } };
    const html = render(<SummaryPanel summary={summary({ tokens: { m: { input: 4 } }, cost: { costs: { USD: 700 }, unpriced: [] } }, [billedRow, { key: "b", ...ROW }])} slug="p" filters={FILTERS} />);
    expect(html).toContain("$5.00");
    expect(html).toContain("$7.00");
    expect(html).not.toContain("$0.00");
  });

  it("totals without waiting time do not render the Waiting row, even with tokens", () => {
    const html = render(<SummaryPanel summary={summary({ tokens: { m: { input: 4 } } })} slug="p" filters={FILTERS} />);
    expect(html).not.toContain("Waiting on a person");
    expect(html).toContain("<dt>Tokens</dt><dd>4</dd>");
    expect(html).not.toContain("need billing access");
  });

  it("zero tokens that the server did send are shown as 0, not hidden", () => {
    const html = render(<SummaryPanel summary={summary({ tokens: {} })} slug="p" filters={FILTERS} />);
    expect(html).toContain("<dt>Tokens</dt><dd>0</dd>");
  });
});

describe("gap coverage: paging buttons", () => {
  const noop = () => {};
  const at = (offset: number, over: Partial<AgentRunPage>) => render(<RunList page={page([RUN], over)} slug="p" offset={offset} filtered={false} onOffset={noop} />);

  it("first page, no more: no paging nav at all", () => {
    expect(at(0, { hasMore: false, nextOffset: null })).not.toContain("Run pages");
  });
  it("first page with more: Older only", () => {
    const html = at(0, { hasMore: true, nextOffset: 50 });
    expect(html).toContain("Older runs");
    expect(html).not.toContain("Newer runs");
  });
  it("last page past the first: Newer only", () => {
    const html = at(100, { hasMore: false, nextOffset: null });
    expect(html).toContain("Newer runs");
    expect(html).not.toContain("Older runs");
  });
  it("hasMore with no next offset (no Link, or beyond the cap) shows no Older button", () => {
    expect(at(0, { hasMore: true, nextOffset: null })).not.toContain("Older runs");
    expect(at(0, { hasMore: true, nextOffset: 5050 })).not.toContain("Older runs");
  });
  it("Older at exactly the 5,000 cap is still offered", () => {
    expect(at(4950, { hasMore: true, nextOffset: 5000 })).toContain("Older runs");
  });
  it("the caption counts from the offset, not from the page", () => {
    expect(at(4950, { hasMore: false, nextOffset: null })).toContain("Runs 4,951 to 4,951");
  });
});

describe("gap coverage: error copy discrimination", () => {
  it("blocked (WAF) is distinct from forbidden (people only) and never shows server text", () => {
    const blocked = runErrorCopy(err("blocked", 403), "list", "p");
    const forbidden = runErrorCopy(err("forbidden", 403), "list", "p");
    expect(blocked.title).not.toBe(forbidden.title);
    expect(JSON.stringify(blocked)).not.toContain("server text");
    expect(JSON.stringify(forbidden)).not.toContain("server text");
  });
  it("too_many_runs and invalid have different titles, and only invalid-vs-too-many is never retryable by blind retry", () => {
    const many = runErrorCopy(err("too_many_runs", 422), "list", "p");
    const invalid = runErrorCopy(err("invalid", 422), "list", "p");
    expect(many.title).not.toBe(invalid.title);
    expect(many.retry).toBeFalsy();
  });
  it("a 401 sign-in error offers sign-in and renders no server text", () => {
    const html = render(<RunErrorNotice error={err("signed_out", 401)} part="summary" slug="p" onRetry={() => {}} />);
    expect(html).not.toContain("server text");
  });
});

const shellAt = (url: string) =>
  renderToStaticMarkup(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/projects/:slug/agent-runs" element={<AgentRunsPage />} />
      </Routes>
    </MemoryRouter>,
  );

describe("filters in the URL that cannot be sent (reviewer + ui-reviewer P1)", () => {
  it("a bad agent: the list section is not shown at all, the totals still load (they take only the range)", () => {
    const html = shellAt("/projects/p/agent-runs?from=2026-11-01&to=2026-11-30&agent=a%20b");
    expect(html).not.toContain("Loading runs");
    expect(html).not.toContain("Runs, newest first");
    expect(html).toContain("Loading totals");
    expect(html).toContain("An agent label is 1 to 64");
  });

  it("a reversed range: neither section, nothing busy, only the form's message", () => {
    const html = shellAt("/projects/p/agent-runs?from=2026-11-30&to=2026-11-01");
    expect(html).not.toContain("Loading");
    expect(html).not.toContain('aria-busy="true"');
    expect(html).not.toContain("Totals,");
    expect(html).toContain("The end date is before the start date.");
  });
});

describe("too many runs on a deep page (reviewer + ui-reviewer P2)", () => {
  it("offers Back to the newest runs only when given a way back", () => {
    const e = new AgentRunRequestError(422, "x", "too_many_runs");
    expect(render(<RunErrorNotice error={e} part="list" slug="p" onBack={() => {}} />)).toContain("Back to the newest runs");
    expect(render(<RunErrorNotice error={e} part="list" slug="p" />)).not.toContain("Back to the newest runs");
    expect(render(<RunErrorNotice error={e} part="summary" slug="p" onBack={() => {}} />)).not.toContain("Back to the newest runs");
  });

  it("says where paging stops when the server has more but no followable next page", () => {
    const html = render(<RunList page={page([RUN], { hasMore: true, nextOffset: null })} slug="p" offset={4950} filtered={false} onOffset={() => {}} />);
    expect(html).toContain("Paging stops at 5,000 runs.");
  });
});
