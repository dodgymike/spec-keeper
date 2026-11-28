/**
 * HUMANAUTH: refresh-token persistence (sessionStorage only), boot restore, and
 * refresh-failure classification in `session.ts`. Module state is a singleton, so
 * every test resets modules and re-imports after stubbing storage. Default node
 * env: `window` is stubbed by hand.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  refreshTokens: vi.fn(),
  globalSignOut: vi.fn(async () => undefined),
}));

vi.mock("./cognito", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./cognito")>();
  return {
    ...actual,
    isCognitoConfigured: () => true,
    refreshTokens: m.refreshTokens,
    globalSignOut: m.globalSignOut,
    decodeJwtPayload: () => ({ email: "a@b.example", sub: "sub-1", "cognito:groups": [] }),
  };
});

const KEY = "spec.auth.refresh";
const ACCESS = "ACCESS-TOKEN-SECRET-aaa";
const ID = "ID-TOKEN-SECRET-bbb";
const REFRESH = "REFRESH-TOKEN-ccc";

interface FakeStorage {
  map: Map<string, string>;
  getItem: ReturnType<typeof vi.fn>;
  setItem: ReturnType<typeof vi.fn>;
  removeItem: ReturnType<typeof vi.fn>;
}

function fakeStorage(): FakeStorage {
  const map = new Map<string, string>();
  return {
    map,
    getItem: vi.fn((k: string) => map.get(k) ?? null),
    setItem: vi.fn((k: string, v: string) => void map.set(k, v)),
    removeItem: vi.fn((k: string) => void map.delete(k)),
  };
}

let session: FakeStorage;
let local: FakeStorage;
let cognito: typeof import("./cognito");

function result(extra: Record<string, unknown> = {}) {
  return { AccessToken: ACCESS, IdToken: ID, ExpiresIn: 3600, ...extra };
}

async function load(stored?: string) {
  vi.resetModules();
  session = fakeStorage();
  local = fakeStorage();
  if (stored) session.map.set(KEY, stored);
  vi.stubGlobal("window", { sessionStorage: session, localStorage: local });
  cognito = await import("./cognito");
  return import("./session");
}

function transient(kind: "network" | "5xx" | "throttle") {
  if (kind === "network") return new TypeError("Failed to fetch");
  if (kind === "5xx") return new cognito.CognitoError("boom", "InternalErrorException", 503);
  return new cognito.CognitoError("slow down", "TooManyRequestsException", 400);
}
const notAuthorized = () => new cognito.CognitoError("expired", "NotAuthorizedException", 400);

beforeEach(() => {
  vi.useFakeTimers();
  m.refreshTokens.mockReset();
  m.globalSignOut.mockClear();
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("boot restore", () => {
  it("starts restoring with a stored token, then signs in", async () => {
    const s = await load(REFRESH);
    expect(s.getState().status).toBe("restoring");
    m.refreshTokens.mockResolvedValue(result());
    await s.restoreSession();
    expect(m.refreshTokens).toHaveBeenCalledWith(REFRESH);
    expect(s.getState().status).toBe("signed-in");
    expect(s.getState().pendingPasskeyOffer).toBe(false);
    expect(session.map.get(KEY)).toBe(REFRESH);
  });

  it("starts signed-out with nothing stored", async () => {
    const s = await load();
    expect(s.getState().status).toBe("signed-out");
    await s.restoreSession();
    expect(m.refreshTokens).not.toHaveBeenCalled();
  });

  it("is idempotent and getAccessToken joins the same in-flight refresh", async () => {
    const s = await load(REFRESH);
    m.refreshTokens.mockResolvedValue(result());
    const a = s.restoreSession();
    const b = s.restoreSession();
    const token = s.getAccessToken();
    await Promise.all([a, b]);
    expect(await token).toBe(ACCESS);
    expect(m.refreshTokens).toHaveBeenCalledTimes(1);
  });

  it("NotAuthorizedException signs out and drops the stored token", async () => {
    const s = await load(REFRESH);
    m.refreshTokens.mockRejectedValue(notAuthorized());
    await s.restoreSession();
    expect(s.getState().status).toBe("signed-out");
    expect(session.map.has(KEY)).toBe(false);
    expect(m.refreshTokens).toHaveBeenCalledTimes(1);
  });

  it("a transient failure retries once, then signs out and drops the token", async () => {
    const s = await load(REFRESH);
    m.refreshTokens.mockRejectedValue(transient("network"));
    const p = s.restoreSession();
    await vi.advanceTimersByTimeAsync(s.REFRESH_RETRY_DELAY_MS);
    await p;
    expect(m.refreshTokens).toHaveBeenCalledTimes(2);
    expect(s.getState().status).toBe("signed-out");
    expect(session.map.has(KEY)).toBe(false);
  });

  it("a transient failure that recovers on the retry signs in", async () => {
    const s = await load(REFRESH);
    m.refreshTokens.mockRejectedValueOnce(transient("5xx")).mockResolvedValue(result());
    const p = s.restoreSession();
    await vi.advanceTimersByTimeAsync(s.REFRESH_RETRY_DELAY_MS);
    await p;
    expect(s.getState().status).toBe("signed-in");
  });
});

describe("refresh failure classification (signed in)", () => {
  async function signedInExpired() {
    const s = await load();
    s.adoptTokens(result({ RefreshToken: REFRESH, ExpiresIn: 1 }));
    m.refreshTokens.mockReset();
    return s;
  }

  it.each(["network", "5xx", "throttle"] as const)("%s keeps the session after one retry", async (kind) => {
    const s = await signedInExpired();
    m.refreshTokens.mockRejectedValue(transient(kind));
    const p = s.getAccessToken();
    await vi.advanceTimersByTimeAsync(s.REFRESH_RETRY_DELAY_MS);
    expect(await p).toBeUndefined();
    expect(m.refreshTokens).toHaveBeenCalledTimes(2);
    expect(s.getState().status).toBe("signed-in");
    expect(session.map.get(KEY)).toBe(REFRESH);
  });

  it("an unexpected error is not retried and keeps the session", async () => {
    const s = await signedInExpired();
    m.refreshTokens.mockRejectedValue(new Error("Cognito did not return refreshed tokens."));
    const p = s.getAccessToken();
    await vi.advanceTimersByTimeAsync(s.REFRESH_RETRY_DELAY_MS);
    await p;
    expect(m.refreshTokens).toHaveBeenCalledTimes(1);
    expect(s.getState().status).toBe("signed-in");
  });

  it("a later call can still refresh after a transient failure", async () => {
    const s = await signedInExpired();
    m.refreshTokens.mockRejectedValue(transient("network"));
    const p = s.getAccessToken();
    await vi.advanceTimersByTimeAsync(s.REFRESH_RETRY_DELAY_MS);
    await p;
    m.refreshTokens.mockReset();
    m.refreshTokens.mockResolvedValue(result());
    expect(await s.getAccessToken()).toBe(ACCESS);
  });

  it("NotAuthorizedException signs out with no retry", async () => {
    const s = await signedInExpired();
    m.refreshTokens.mockRejectedValue(notAuthorized());
    expect(await s.getAccessToken()).toBeUndefined();
    expect(m.refreshTokens).toHaveBeenCalledTimes(1);
    expect(s.getState().status).toBe("signed-out");
    expect(session.map.has(KEY)).toBe(false);
  });

  it("recoverFromUnauthorized does not sign out after a transient failure", async () => {
    const s = await signedInExpired();
    m.refreshTokens.mockRejectedValue(transient("5xx"));
    const p = s.recoverFromUnauthorized();
    await vi.advanceTimersByTimeAsync(s.REFRESH_RETRY_DELAY_MS);
    expect(await p).toBeUndefined();
    expect(s.getState().status).toBe("signed-in");
    expect(session.map.get(KEY)).toBe(REFRESH);
  });

  it("recoverFromUnauthorized signs out on NotAuthorizedException", async () => {
    const s = await signedInExpired();
    m.refreshTokens.mockRejectedValue(notAuthorized());
    expect(await s.recoverFromUnauthorized()).toBeUndefined();
    expect(s.getState().status).toBe("signed-out");
    expect(session.map.has(KEY)).toBe(false);
  });

  it("recoverFromUnauthorized signs out when there is no refresh token at all", async () => {
    const s = await load();
    s.adoptTokens(result()); // no RefreshToken
    expect(await s.recoverFromUnauthorized()).toBeUndefined();
    expect(s.getState().status).toBe("signed-out");
    expect(m.refreshTokens).not.toHaveBeenCalled();
  });
});

describe("storage", () => {
  it("signOut clears the stored token", async () => {
    const s = await load();
    s.adoptTokens(result({ RefreshToken: REFRESH }));
    expect(session.map.get(KEY)).toBe(REFRESH);
    await s.signOut();
    expect(session.map.has(KEY)).toBe(false);
    expect(s.getState().status).toBe("signed-out");
  });

  it("never throws when storage throws", async () => {
    vi.resetModules();
    const boom = () => {
      throw new Error("SecurityError");
    };
    vi.stubGlobal("window", { sessionStorage: { getItem: boom, setItem: boom, removeItem: boom } });
    const s = await import("./session");
    expect(s.getState().status).toBe("signed-out");
    expect(() => s.adoptTokens(result({ RefreshToken: REFRESH }))).not.toThrow();
    expect(s.getState().status).toBe("signed-in");
    await expect(s.signOut()).resolves.toBeUndefined();
    await expect(s.restoreSession()).resolves.toBeUndefined();
  });

  it("never throws when there is no window at all (node)", async () => {
    vi.resetModules();
    vi.unstubAllGlobals();
    const s = await import("./session");
    expect(s.getState().status).toBe("signed-out");
    expect(() => s.adoptTokens(result({ RefreshToken: REFRESH }))).not.toThrow();
  });

  it("stores ONLY the refresh token, under one key, in sessionStorage only", async () => {
    const s = await load(REFRESH);
    m.refreshTokens.mockResolvedValue(result());
    await s.restoreSession(); // restore
    s.adoptTokens(result({ RefreshToken: "REFRESH-2" })); // sign-in
    m.refreshTokens.mockResolvedValue(result({ ExpiresIn: 1 }));
    vi.setSystemTime(Date.now() + 3_600_000);
    await s.getAccessToken(); // refresh
    const calls = [...session.setItem.mock.calls, ...local.setItem.mock.calls];
    expect(calls.length).toBeGreaterThan(0);
    for (const [key, value] of calls) {
      expect(key).toBe(KEY);
      expect(String(value)).not.toContain(ACCESS);
      expect(String(value)).not.toContain(ID);
    }
    expect(local.setItem).not.toHaveBeenCalled();
    expect([...session.map.keys()]).toEqual([KEY]);
    expect(session.map.get(KEY)).toBe("REFRESH-2");
  });
});
