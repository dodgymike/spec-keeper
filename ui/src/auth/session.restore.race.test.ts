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
let cognito: typeof import("./cognito");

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
  cognito = await import("./cognito");
  return import("./session");
}
const res = (id: string, extra: Record<string, unknown> = {}) => ({
  AccessToken: `acc-${id}`,
  IdToken: id,
  ExpiresIn: 3600,
  ...extra,
});
const notAuthorized = () => new cognito.CognitoError("expired", "NotAuthorizedException", 400);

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

describe("session epoch: restore pending then a new sign-in", () => {
  it("a late refresh SUCCESS for user A does not replace user B", async () => {
    const s = await load("RA");
    const d = deferred();
    m.refreshTokens.mockReturnValue(d.promise);
    const p = s.restoreSession();
    s.adoptTokens(res("B", { RefreshToken: "RB" }));
    d.resolve(res("A"));
    await p;
    expect(s.getState().status).toBe("signed-in");
    expect(s.getState().user?.sub).toBe("sub-B");
    expect(map.get(KEY)).toBe("RB");
  });

  it("a late NotAuthorized for user A does not sign user B out", async () => {
    const s = await load("RA");
    const d = deferred();
    m.refreshTokens.mockReturnValue(d.promise);
    const p = s.restoreSession();
    s.adoptTokens(res("B", { RefreshToken: "RB" }));
    d.reject(notAuthorized());
    await p;
    expect(s.getState().status).toBe("signed-in");
    expect(s.getState().user?.sub).toBe("sub-B");
    expect(map.get(KEY)).toBe("RB");
  });

  it("the next getAccessToken does not join the stale in-flight refresh", async () => {
    const s = await load("RA");
    const d = deferred();
    m.refreshTokens.mockReturnValue(d.promise);
    void s.restoreSession();
    s.adoptTokens(res("B", { RefreshToken: "RB" }));
    expect(await s.getAccessToken()).toBe("acc-B");
    expect(m.refreshTokens).toHaveBeenCalledTimes(1);
  });
});

describe("session epoch: sign-out mid-restore", () => {
  it("a late success stays signed-out with empty storage", async () => {
    const s = await load("RA");
    const d = deferred();
    m.refreshTokens.mockReturnValue(d.promise);
    const p = s.restoreSession();
    await s.signOut();
    d.resolve(res("A", { RefreshToken: "RA2" }));
    await p;
    expect(s.getState().status).toBe("signed-out");
    expect(map.has(KEY)).toBe(false);
  });

  it("a late NotAuthorized stays signed-out with empty storage", async () => {
    const s = await load("RA");
    const d = deferred();
    m.refreshTokens.mockReturnValue(d.promise);
    const p = s.restoreSession();
    await s.signOut();
    d.reject(notAuthorized());
    await p;
    expect(s.getState().status).toBe("signed-out");
    expect(map.has(KEY)).toBe(false);
  });
});

describe("session epoch: signed-in refresh", () => {
  it("sign-out during the retry sleep wins over a retry that would succeed", async () => {
    const s = await load();
    s.adoptTokens(res("A", { RefreshToken: "RA", ExpiresIn: 1 }));
    m.refreshTokens.mockRejectedValueOnce(new TypeError("Failed to fetch")).mockResolvedValue(res("A2"));
    const p = s.getAccessToken();
    await vi.advanceTimersByTimeAsync(10);
    await s.signOut();
    await vi.advanceTimersByTimeAsync(s.REFRESH_RETRY_DELAY_MS * 2);
    expect(await p).toBeUndefined();
    expect(m.refreshTokens).toHaveBeenCalledTimes(1);
    expect(s.getState().status).toBe("signed-out");
    expect(map.has(KEY)).toBe(false);
  });
});

describe("classification", () => {
  it("a deterministic 4xx is not retried and keeps a signed-in session", async () => {
    const s = await load();
    s.adoptTokens(res("A", { RefreshToken: "RA", ExpiresIn: 1 }));
    m.refreshTokens.mockRejectedValue(new cognito.CognitoError("bad", "InvalidParameterException", 400));
    expect(await s.getAccessToken()).toBeUndefined();
    expect(m.refreshTokens).toHaveBeenCalledTimes(1);
    expect(s.getState().status).toBe("signed-in");
    expect(map.get(KEY)).toBe("RA");
  });

  it("a deterministic 4xx during restore signs out and drops the token", async () => {
    const s = await load("RA");
    m.refreshTokens.mockRejectedValue(new cognito.CognitoError("bad", "InvalidParameterException", 400));
    await s.restoreSession();
    expect(m.refreshTokens).toHaveBeenCalledTimes(1);
    expect(s.getState().status).toBe("signed-out");
    expect(map.has(KEY)).toBe(false);
  });

  it("an abort/timeout DOMException is transient: one retry", async () => {
    const s = await load("RA");
    m.refreshTokens
      .mockRejectedValueOnce(new DOMException("timed out", "TimeoutError"))
      .mockResolvedValue(res("A"));
    const p = s.restoreSession();
    await vi.advanceTimersByTimeAsync(s.REFRESH_RETRY_DELAY_MS);
    await p;
    expect(m.refreshTokens).toHaveBeenCalledTimes(2);
    expect(s.getState().status).toBe("signed-in");
  });

  it("LimitExceededException is transient: one retry", async () => {
    const s = await load("RA");
    m.refreshTokens
      .mockRejectedValueOnce(new cognito.CognitoError("limit", "LimitExceededException", 400))
      .mockResolvedValue(res("A"));
    const p = s.restoreSession();
    await vi.advanceTimersByTimeAsync(s.REFRESH_RETRY_DELAY_MS);
    await p;
    expect(m.refreshTokens).toHaveBeenCalledTimes(2);
  });

  it("a hung refresh that the fetch timeout aborts ends the restore signed-out", async () => {
    const s = await load("RA");
    m.refreshTokens.mockImplementation(
      () =>
        new Promise((_, reject) =>
          setTimeout(() => reject(new DOMException("timed out", "TimeoutError")), cognito.REFRESH_TIMEOUT_MS),
        ),
    );
    const p = s.restoreSession();
    await vi.advanceTimersByTimeAsync((cognito.REFRESH_TIMEOUT_MS + s.REFRESH_RETRY_DELAY_MS) * 2);
    await p;
    expect(s.getState().status).toBe("signed-out");
    expect(map.has(KEY)).toBe(false);
  });
});

describe("adoptTokens refresh-token handling", () => {
  it("a result with no RefreshToken drops the stored one and does not inherit", async () => {
    const s = await load();
    s.adoptTokens(res("A", { RefreshToken: "RA" }));
    expect(map.get(KEY)).toBe("RA");
    s.adoptTokens(res("B"));
    expect(map.has(KEY)).toBe(false);
    // no inherited refresh token: an expired-session refresh has nothing to send.
    vi.setSystemTime(Date.now() + 2 * 3600 * 1000);
    expect(await s.getAccessToken()).toBeUndefined();
    expect(m.refreshTokens).not.toHaveBeenCalled();
  });

  it("a refresh (Cognito omits RefreshToken) keeps the known one", async () => {
    const s = await load();
    s.adoptTokens(res("A", { RefreshToken: "RA", ExpiresIn: 1 }));
    m.refreshTokens.mockResolvedValue(res("A2"));
    expect(await s.getAccessToken()).toBe("acc-A2");
    expect(m.refreshTokens).toHaveBeenCalledWith("RA");
    expect(map.get(KEY)).toBe("RA");
  });
});
