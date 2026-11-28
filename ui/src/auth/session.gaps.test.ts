/**
 * HUMANAUTH: session-epoch guard. A refresh result (success OR error) that lands
 * after a sign-out or a new sign-in must be discarded; and failure
 * classification for the signed-in / restoring paths.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({ refreshTokens: vi.fn(), globalSignOut: vi.fn(async () => undefined) }));
vi.mock("./cognito", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./cognito")>();
  return {
    ...actual,
    isCognitoConfigured: () => true,
    refreshTokens: m.refreshTokens,
    globalSignOut: m.globalSignOut,
    decodeJwtPayload: (jwt: string) => ({ email: `${jwt}@b.example`, sub: `sub-${jwt}`, "cognito:groups": [] }),
  };
});

const KEY = "spec.auth.refresh";
let map: Map<string, string>;

async function load(stored?: string) {
  vi.resetModules();
  map = new Map<string, string>();
  if (stored) map.set(KEY, stored);
  vi.stubGlobal("window", {
    sessionStorage: {
      getItem: (k: string) => map.get(k) ?? null,
      setItem: (k: string, v: string) => void map.set(k, v),
      removeItem: (k: string) => void map.delete(k),
    },
  });
  return import("./session");
}
const res = (id: string, extra: Record<string, unknown> = {}) => ({
  AccessToken: `acc-${id}`,
  IdToken: id,
  ExpiresIn: 3600,
  ...extra,
});

function deferred() {
  let resolve!: (v: unknown) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise((a, b) => {
    resolve = a;
    reject = b;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.useFakeTimers();
  m.refreshTokens.mockReset();
  m.globalSignOut.mockClear();
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("gap closers (refreshInFlight clears, restore keeps refresh token, plain Error, abort)", () => {
  it("after adoptTokens, a refresh needed later is NOT joined to the stale in-flight one", async () => {
    const s = await load("RA");
    const d = deferred();
    m.refreshTokens.mockReturnValueOnce(d.promise);
    void s.restoreSession();
    s.adoptTokens(res("B", { RefreshToken: "RB", ExpiresIn: 1 })); // already inside the 30 s skew
    m.refreshTokens.mockResolvedValueOnce(res("B2"));
    expect(await s.getAccessToken()).toBe("acc-B2");
    expect(m.refreshTokens).toHaveBeenCalledTimes(2);
    expect(m.refreshTokens).toHaveBeenLastCalledWith("RB");
  });

  it("after signOut, a new restore-less refresh is not joined to the stale in-flight one", async () => {
    const s = await load("RA");
    const d = deferred();
    m.refreshTokens.mockReturnValueOnce(d.promise);
    void s.restoreSession();
    await s.signOut();
    s.adoptTokens(res("C", { RefreshToken: "RC", ExpiresIn: 1 }));
    m.refreshTokens.mockResolvedValueOnce(res("C2"));
    expect(await s.getAccessToken()).toBe("acc-C2");
  });

  it("signOut alone clears the in-flight refresh: getAccessToken after it does not wait on the hung request", async () => {
    const s = await load();
    s.adoptTokens(res("A", { RefreshToken: "RA", ExpiresIn: 1 }));
    const d = deferred(); // never settled
    m.refreshTokens.mockReturnValueOnce(d.promise);
    void s.getAccessToken();
    await s.signOut();
    let settled = false;
    void s.getAccessToken().then(() => (settled = true));
    await vi.advanceTimersByTimeAsync(0);
    expect(settled).toBe(true);
  });

  it("a restore keeps the stored refresh token so the NEXT silent refresh can use it", async () => {
    const s = await load("RA");
    m.refreshTokens.mockResolvedValueOnce(res("A", { ExpiresIn: 1 }));
    await s.restoreSession();
    m.refreshTokens.mockResolvedValueOnce(res("A2"));
    expect(await s.getAccessToken()).toBe("acc-A2");
    expect(m.refreshTokens).toHaveBeenLastCalledWith("RA");
  });

  it("a plain Error (non-network, non-Cognito) is NOT retried", async () => {
    const s = await load();
    s.adoptTokens(res("A", { RefreshToken: "RA", ExpiresIn: 1 }));
    m.refreshTokens.mockRejectedValue(new Error("Cognito did not return refreshed tokens."));
    const p = s.getAccessToken();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(await p).toBeUndefined();
    expect(m.refreshTokens).toHaveBeenCalledTimes(1);
    expect(s.getState().status).toBe("signed-in");
  });

  it("an AbortError is retried once", async () => {
    const s = await load();
    s.adoptTokens(res("A", { RefreshToken: "RA", ExpiresIn: 1 }));
    m.refreshTokens.mockRejectedValueOnce(new DOMException("aborted", "AbortError"));
    m.refreshTokens.mockResolvedValueOnce(res("A2"));
    const p = s.getAccessToken();
    await vi.advanceTimersByTimeAsync(2000);
    expect(await p).toBe("acc-A2");
    expect(m.refreshTokens).toHaveBeenCalledTimes(2);
  });
});
