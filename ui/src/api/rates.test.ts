/**
 * BILLING-7 rate client: 404 means "no billing" (never "missing project"),
 * every request is `cache: "no-store"`, every POST carries the caller's
 * Idempotency-Key, a POST resolves to the public_id only (a replay has no
 * money), and `Link` is followed only on the same list path. Fake fetch.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../auth/session", () => ({
  isCognitoConfigured: vi.fn(() => true),
  getAccessToken: vi.fn(() => Promise.resolve("tok-1")),
  recoverFromUnauthorized: vi.fn(() => Promise.resolve(undefined)),
}));

import { RateRequestError, createRate, listProjectClients, listRates, newRateKey, probeRateAccess } from "./rates";

type Resp = [number, string, Record<string, string>?];

function stubFetch(...responses: Resp[]) {
  const fn = vi.fn();
  for (const [status, body, headers = {}] of responses) {
    fn.mockResolvedValueOnce({
      status,
      ok: status >= 200 && status < 300,
      text: () => Promise.resolve(body),
      headers: new Headers(headers),
    } as unknown as Response);
  }
  (globalThis as unknown as { fetch: typeof fn }).fetch = fn;
  return fn;
}

const RATE = {
  public_id: "r1", scope_type: "project", scope_id: "p1", rate_kind: "tracked", amount_minor_per_hour: 9500,
  currency: "GBP", effective_from: "2026-11-21T10:00:00Z", created_by_sub: "me", created_at: "2026-11-21T10:00:00Z",
};
const NOT_FOUND = JSON.stringify({ message: "Project 'lookhere' not found." });

afterEach(() => vi.restoreAllMocks());

describe("probeRateAccess", () => {
  it("billing on a 200, asking for one row with no-store", async () => {
    const f = stubFetch([200, JSON.stringify([RATE])]);
    expect(await probeRateAccess("lookhere")).toBe("billing");
    const [url, init] = f.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/projects\/lookhere\/rates\?limit=1$/);
    expect(init.cache).toBe("no-store");
    expect(init.headers.Authorization).toBe("Bearer tok-1");
  });

  it("denied on the missing-project 404, a JSON 403 or a 401", async () => {
    stubFetch([404, NOT_FOUND]);
    expect(await probeRateAccess("lookhere")).toBe("denied");
    stubFetch([403, JSON.stringify({ message: "Forbidden" })]);
    expect(await probeRateAccess("lookhere")).toBe("denied");
    stubFetch([401, JSON.stringify({ message: "x" })]);
    expect(await probeRateAccess("lookhere")).toBe("denied");
  });

  it("unknown when the server could not be asked, so nothing is offered", async () => {
    stubFetch([500, "oops"]);
    expect(await probeRateAccess("lookhere")).toBe("unknown");
    const f = vi.fn().mockRejectedValue(new TypeError("offline"));
    (globalThis as unknown as { fetch: typeof f }).fetch = f;
    expect(await probeRateAccess("lookhere")).toBe("unknown");
  });

  it("refuses a dot-only slug before any request", async () => {
    const f = stubFetch();
    expect(await probeRateAccess("..")).toBe("unknown");
    expect(f).not.toHaveBeenCalled();
  });
});

describe("listRates", () => {
  it("filters by scope and follows Link on the same path only", async () => {
    const f = stubFetch(
      [200, JSON.stringify([RATE]), { "X-Has-More": "true", Link: '</api/v1/projects/lookhere/rates?offset=1000&limit=1000&scope_type=epic&scope_id=e1>; rel="next"' }],
      [200, JSON.stringify([{ ...RATE, public_id: "r2" }]), { "X-Has-More": "false" }],
    );
    const res = await listRates("lookhere", { type: "epic", id: "e1" });
    expect(res).toEqual({ rates: [RATE, { ...RATE, public_id: "r2" }], truncated: false });
    const first = new URL(f.mock.calls[0][0]);
    expect(first.searchParams.get("scope_type")).toBe("epic");
    expect(first.searchParams.get("scope_id")).toBe("e1");
    expect(f.mock.calls[1][0]).toMatch(/offset=1000/);
    for (const call of f.mock.calls) expect(call[1].cache).toBe("no-store");
  });

  it("stops (truncated) at a Link to another path or origin, without sending the token there", async () => {
    const f = stubFetch([200, JSON.stringify([RATE]), { "X-Has-More": "true", Link: '<https://evil.example/api/v1/projects/lookhere/rates>; rel="next"' }]);
    expect((await listRates("lookhere", { type: "project", id: "p1" })).truncated).toBe(true);
    expect(f).toHaveBeenCalledTimes(1);
  });

  it("a client history uses the client route; its 404 is client_denied", async () => {
    const f = stubFetch([404, JSON.stringify({ message: "Client not found." })]);
    const err = await listRates("lookhere", { type: "client", id: "c1" }).catch((e) => e);
    expect(f.mock.calls[0][0]).toMatch(/\/projects\/lookhere\/clients\/c1\/rates\?limit=1000$/);
    expect(err).toBeInstanceOf(RateRequestError);
    expect(err.kind).toBe("client_denied");
  });

  it("the project 404 on a client route is still denied", async () => {
    stubFetch([404, NOT_FOUND]);
    expect((await listRates("lookhere", { type: "client", id: "c1" }).catch((e) => e)).kind).toBe("denied");
  });
});

describe("createRate", () => {
  it("sends the scope, the money as an integer and the Idempotency-Key; resolves to public_id only", async () => {
    const f = stubFetch([201, JSON.stringify({ public_id: "r9", scope_type: "task", scope_id: "t1" })]);
    const id = await createRate("lookhere", { type: "task", id: "t1" }, { rate_kind: "tracked", amount_minor_per_hour: 12000, currency: "GBP" }, "k-1");
    expect(id).toBe("r9");
    const [url, init] = f.mock.calls[0];
    expect(url).toMatch(/\/projects\/lookhere\/rates$/);
    expect(init.method).toBe("POST");
    expect(init.headers["Idempotency-Key"]).toBe("k-1");
    expect(init.cache).toBe("no-store");
    expect(JSON.parse(init.body)).toEqual({ scope_type: "task", scope_id: "t1", rate_kind: "tracked", amount_minor_per_hour: 12000, currency: "GBP" });
  });

  it("a client rate goes to the client route without scope fields; effective_from when given", async () => {
    const f = stubFetch([201, JSON.stringify({ public_id: "r9" })]);
    await createRate("lookhere", { type: "client", id: "c1" }, { rate_kind: "agent", amount_minor_per_hour: 1, currency: "EUR", effective_from: "2026-12-01T09:00:00.000Z" }, "k-2");
    expect(f.mock.calls[0][0]).toMatch(/\/projects\/lookhere\/clients\/c1\/rates$/);
    expect(JSON.parse(f.mock.calls[0][1].body)).toEqual({ rate_kind: "agent", amount_minor_per_hour: 1, currency: "EUR", effective_from: "2026-12-01T09:00:00.000Z" });
  });

  it("refuses to POST without a key, or with one over 255 bytes", async () => {
    const f = stubFetch();
    const scope = { type: "project" as const, id: "p1" };
    const rate = { rate_kind: "tracked", amount_minor_per_hour: 1, currency: "GBP" };
    expect((await createRate("lookhere", scope, rate, "").catch((e) => e)).kind).toBe("invalid");
    expect((await createRate("lookhere", scope, rate, "é".repeat(128)).catch((e) => e)).kind).toBe("invalid");
    expect(f).not.toHaveBeenCalled();
    expect(new TextEncoder().encode(newRateKey()).length).toBeLessThanOrEqual(255);
  });

  it("maps refusals to kinds and codes", async () => {
    const scope = { type: "epic" as const, id: "e1" };
    const rate = { rate_kind: "tracked", amount_minor_per_hour: 1, currency: "GBP" };
    const cases: [number, string, string, string | null][] = [
      [404, NOT_FOUND, "denied", null],
      [404, JSON.stringify({ message: "Epic not found." }), "scope_missing", null],
      [422, JSON.stringify({ message: "Rate currency must be the client's currency." }), "invalid", "currency_mismatch"],
      [422, JSON.stringify({ message: "This scope has no client, so a rate on it has no currency. Set one." }), "invalid", "no_client"],
      [403, JSON.stringify({ message: "Forbidden" }), "forbidden", null],
      [403, "<html>blocked</html>", "blocked", null],
      [503, JSON.stringify({ message: "busy" }), "server", null],
    ];
    for (const [status, body, kind, code] of cases) {
      stubFetch([status, body]);
      const err = await createRate("lookhere", scope, rate, "k").catch((e) => e);
      expect([err.kind, err.code]).toEqual([kind, code]);
    }
  });

  it("a network failure is kind network (the rate may have been saved)", async () => {
    const f = vi.fn().mockRejectedValue(new TypeError("offline"));
    (globalThis as unknown as { fetch: typeof f }).fetch = f;
    const err = await createRate("lookhere", { type: "project", id: "p1" }, { rate_kind: "tracked", amount_minor_per_hour: 1, currency: "GBP" }, "k").catch((e) => e);
    expect(err.kind).toBe("network");
  });
});

describe("listProjectClients", () => {
  it("keeps only well-formed client rows", async () => {
    stubFetch([200, JSON.stringify([{ public_id: "c1", name: "Acme", currency: "GBP", archived_at: null }, { name: "bad" }])]);
    expect(await listProjectClients("lookhere")).toEqual([{ public_id: "c1", name: "Acme", currency: "GBP", archived_at: null }]);
  });
});
