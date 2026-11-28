/** HUMANAUTH: the refresh call carries an abort signal; other Cognito calls do not. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { REFRESH_TIMEOUT_MS, refreshTokens } from "./cognito";

afterEach(() => vi.unstubAllGlobals());

describe("refreshTokens", () => {
  it("passes an AbortSignal to fetch and has a bounded timeout", async () => {
    vi.stubGlobal("window", {});
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ AuthenticationResult: { AccessToken: "a", IdToken: "i" } }),
    }));
    vi.stubGlobal("fetch", fetchMock);
    await refreshTokens("R");
    const init = (fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1];
    expect(init.signal).toBeInstanceOf(AbortSignal);
    expect(REFRESH_TIMEOUT_MS).toBe(8000);
  });
});
