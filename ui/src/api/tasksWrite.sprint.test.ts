import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => true),
  getAccessToken: vi.fn(() => Promise.resolve("tok-1")),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve("tok-2")),
}));

import { advisoriesOf } from "../lib/advisories";
import { patchTask, writeJson } from "./tasksWrite";

const REF = { public_id: "11111111-2222-3333-4444-555555555555", version: 7 };

function stub(status: number, body: string) {
  const fn = vi.fn().mockResolvedValue({ status, ok: status < 300, text: () => Promise.resolve(body) });
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}
afterEach(() => vi.clearAllMocks());

describe("advisories on a 2xx write", () => {
  const adv = [{ code: "sprint_missing", field: "sprint", phase: "advisory", enforce_after: "2026-12-01", message: "m" }, "junk"];
  it("strips the key, files the parsed advisories, and a spread copy has none", async () => {
    stub(200, JSON.stringify({ ...REF, version: 8, title: "t", advisories: adv }));
    const result = await patchTask("p", REF, { title: "t" });
    expect("advisories" in result).toBe(false);
    expect(advisoriesOf(result)).toHaveLength(1);
    expect(advisoriesOf(result)[0].code).toBe("sprint_missing");
    expect(advisoriesOf({ ...result })).toEqual([]);
  });
  it("leaves a response without advisories untouched", async () => {
    stub(200, JSON.stringify({ ...REF, version: 8 }));
    const result = await patchTask("p", REF, { title: "t" });
    expect(advisoriesOf(result)).toEqual([]);
  });
  it("tolerates a malformed advisories value", async () => {
    stub(200, JSON.stringify({ ...REF, advisories: "nope" }));
    const result = await patchTask("p", REF, { title: "t" });
    expect("advisories" in result).toBe(false);
    expect(advisoriesOf(result)).toEqual([]);
  });
  it("sends sprint null in a PATCH body", async () => {
    const fn = stub(200, JSON.stringify(REF));
    await patchTask("p", REF, { sprint: null });
    expect(JSON.parse(String((fn.mock.calls[0] as [string, RequestInit])[1].body))).toEqual({ sprint: null });
  });
});

describe("DELETE", () => {
  it("sends no body and no Content-Type, still Accept/Authorization", async () => {
    const fn = stub(200, JSON.stringify({ key: "E", sprints: [] }));
    await writeJson("DELETE", "/api/v1/projects/p/epics/E/sprints/S1", undefined);
    const init = (fn.mock.calls[0] as [string, RequestInit & { headers: Record<string, string> }])[1];
    expect(init.method).toBe("DELETE");
    expect(init.body).toBeUndefined();
    expect(init.headers["Content-Type"]).toBeUndefined();
    expect(init.headers.Accept).toBe("application/json");
    expect(init.headers.Authorization).toBe("Bearer tok-1");
  });
  it("a body-bearing write still sets Content-Type", async () => {
    const fn = stub(200, "{}");
    await writeJson("POST", "/api/v1/projects/p/epics/E/sprints", { sprint: "S1" });
    expect((fn.mock.calls[0] as [string, { headers: Record<string, string> }])[1].headers["Content-Type"]).toBe("application/json");
  });
});
