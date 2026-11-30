import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { parseReport } from "../api/reports";
import { AgentTimeSection } from "./ReportsPage";

const RANGE = { from: "2026-11-01", to: "2026-11-30", start: "2026-11-01T00:00:00+00:00", end: "2026-11-21T12:00:00+00:00" };
const report = parseReport({ range: RANGE, generated_at: "x", include: ["tracked"], projects: ["lookhere"], rounding: "half_even_per_row", truncated: false, view: "own", rows: [], totals: { seconds: 0 } } as never) as never;

const cleanups: Array<() => void> = [];
vi.mock("react", async (orig) => {
  const real = await orig<typeof import("react")>();
  return { ...real, default: real, useEffect: (fn: () => void | (() => void)) => { if (cleanups.length) return; const c = fn(); if (typeof c === "function") cleanups.push(c); } };
});

describe("agent time effect (SSR with effects run inline)", () => {
  afterEach(() => vi.restoreAllMocks());
  it("fetches per-task with the report's start/end instants and aborts on cleanup", async () => {
    const f = vi.fn(() => new Promise<Response>(() => {}));
    vi.stubGlobal("fetch", f);
    renderToStaticMarkup(<MemoryRouter><AgentTimeSection report={report} scope={{ kind: "project", slug: "lookhere" }} /></MemoryRouter>);
    await vi.waitFor(() => expect(f).toHaveBeenCalledTimes(1));
    const [url, init] = f.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("group_by=task");
    expect(url).toContain(encodeURIComponent(RANGE.start));
    expect(url).toContain(encodeURIComponent(RANGE.end));
    expect(url).not.toContain("2026-11-30");
    cleanups.forEach((c) => c());
    expect(init.signal!.aborted).toBe(true);
    vi.unstubAllGlobals();
  });
});
