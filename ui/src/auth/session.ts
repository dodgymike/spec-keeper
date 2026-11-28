/**
 * Framework-agnostic auth session singleton. Holds the access/id tokens **in
 * memory only** (never in any storage) and the Cognito refresh token in memory
 * AND in `sessionStorage` (one key, tab-scoped), so a reload or a discarded tab
 * restores the session silently instead of showing the sign-in screen (operator
 * decision 2026-11-28, DEC-HUMANAUTH-REFRESH-SESSIONSTORAGE; it reverses HA-4's
 * memory-only rule, see `ui/SECURITY.md`, "Auth tokens: access/id in memory, refresh token in sessionStorage"). It drives them via the
 * stateless Cognito-IDP client in `cognito.ts` (native WebAuthn passkeys +
 * email-OTP - no Hosted UI, no OAuth/PKCE redirect).
 *
 * Boot: when Cognito is configured and a refresh token is stored, the status
 * starts as "restoring" and `restoreSession()` (called once by `AuthProvider`)
 * trades it for fresh tokens. The UI shows a neutral splash meanwhile, never
 * the sign-in screen. Storage is a convenience, never a correctness
 * dependency: every access is guarded like `lib/rememberedEmail.ts`.
 *
 * Refresh failures: only a Cognito `NotAuthorizedException` (the refresh token
 * is expired or revoked) signs a signed-in user out. TRANSIENT failures (network
 * `TypeError`, an abort/timeout - the refresh fetch is bounded by
 * `REFRESH_TIMEOUT_MS` = 8 s - a Cognito 5xx, `TooManyRequestsException`,
 * `LimitExceededException`) get ONE retry after `REFRESH_RETRY_DELAY_MS`, then
 * the session is kept. Any OTHER error (a deterministic 4xx, a plain Error) is
 * not retried and also keeps the session. The exception is the boot restore,
 * where there is no session to keep: any final failure drops the stored token
 * and goes signed-out. A session epoch (bumped by sign-out and by a new
 * sign-in) makes a late refresh result harmless: it is discarded.
 *
 * `client.ts` (the API client) is a plain module, not a React component, so
 * it talks to this singleton directly via `getAccessToken()` /
 * `recoverFromUnauthorized()` rather than through the React context.
 * `auth/AuthContext.tsx` wraps this same singleton for React consumers
 * (header user chip, settings page) via `subscribe()`. `pages/LoginPage.tsx`
 * and `pages/JoinPage.tsx` drive the sign-in/sign-up ceremonies directly via
 * `cognito.ts` and hand the result to `adoptTokens()`.
 */
import * as cognito from "./cognito";
import type { AuthenticationResult, Passkey } from "./cognito";

export interface AuthUser {
  email?: string;
  sub?: string;
  /**
   * The signed-in user's Cognito group memberships, read from the DECODED
   * (NOT signature-verified) ID token's `cognito:groups` claim. Used ONLY to
   * decide which UI to show (e.g. the admin console); the server re-checks the
   * group on every admin call, so this is a convenience, never the security
   * boundary — never trust it as an authorization source.
   */
  groups: string[];
}

/**
 * The Cognito group that gates the admin console. Overridable via
 * `VITE_ADMIN_GROUP` to match a pool that renamed the group (backend knob
 * `AUTH_GROUP_ADMIN`); defaults to the project standard `spec-admins`.
 */
export function adminGroup(): string {
  const value = import.meta.env.VITE_ADMIN_GROUP;
  return value && value.trim() !== "" ? value.trim() : "spec-admins";
}

/**
 * The Cognito group that grants read+write (claim/complete tasks). Overridable
 * via `VITE_WRITE_GROUP` to match a pool that renamed the group (backend knob
 * `AUTH_GROUP_WRITE`, `app/config.py:271`); defaults to the project standard
 * `spec-writers`. Mirrors {@link adminGroup} — the admin console offers to grant
 * this group, so a hardcoded literal would silently grant a non-existent group
 * on any deployment that customized `AUTH_GROUP_WRITE`.
 */
export function writeGroup(): string {
  const value = import.meta.env.VITE_WRITE_GROUP;
  return value && value.trim() !== "" ? value.trim() : "spec-writers";
}

/** True when `user` is in the admin group (UI gate only — server re-checks). */
export function isAdminUser(user: AuthUser | null): boolean {
  return Boolean(user && user.groups.includes(adminGroup()));
}

/**
 * True when `user` is in the write group or the admin group, mirroring the
 * server, where admin implies write (`app/config.py` `AUTH_GROUP_ADMIN` =>
 * {read, write, admin}). Readers and users with no known group get `false`.
 * `null` (signed out, or auth disabled in local dev) also gets `false`. A caller
 * that should allow writes when auth is off must check that itself, e.g.
 * `status === "disabled" || isWriterUser(user)`: the local server accepts
 * unauthenticated writes, unlike the admin-only gates in AppLayout and
 * CoordinationPage, which deliberately stay hidden there.
 *
 * COSMETIC ONLY: it decides whether to show write controls (e.g. board move
 * handles), never whether a write is allowed. The server enforces on every
 * call. It reads only the global Cognito groups from the unverified ID token,
 * so it does NOT see per-project membership: when `PROJECT_ISOLATION_ENFORCED`
 * is on, a writer whose role on a given project is `reader` still gets `true`
 * here and a 403 from the server, which the UI must handle. Not every 403 is a
 * permission verdict: the edge WAF also answers 403 (an HTML page, no JSON
 * body) when it blocks a request body, so do not drop to read-only on that.
 */
export function isWriterUser(user: AuthUser | null): boolean {
  return Boolean(user && (user.groups.includes(writeGroup()) || user.groups.includes(adminGroup())));
}

/** Extract the `cognito:groups` claim (array of strings) from decoded claims. */
function readGroups(claims: Record<string, unknown>): string[] {
  const raw = claims["cognito:groups"];
  if (Array.isArray(raw)) {
    return raw.filter((g): g is string => typeof g === "string");
  }
  return [];
}

/**
 * `restoring`: Cognito is configured and a stored refresh token is being
 * exchanged at boot. Not signed in, not signed out: render a neutral splash,
 * never the sign-in screen and never a redirect.
 */
export type AuthStatus = "disabled" | "restoring" | "signed-out" | "signed-in";

export interface AuthState {
  status: AuthStatus;
  user: AuthUser | null;
  error?: string;
  /**
   * True right after an OTP/recovery-style sign-in (email-OTP recovery, or
   * `/join` onboarding) completes, so the App shell can offer passkey
   * enrolment. `LoginPage`/`JoinPage` unmount the instant `adoptTokens()`
   * flips `status` to "signed-in" (App only renders them while signed-out /
   * on `/join*`), so the offer has to live at the App level - see
   * `App.tsx`'s `PasskeyOfferScreen`.
   */
  pendingPasskeyOffer: boolean;
}

interface TokenSet {
  accessToken: string;
  idToken: string;
  refreshToken?: string;
  /** Epoch ms. */
  expiresAt: number;
}

type Listener = (state: AuthState) => void;

/** sessionStorage key for the refresh token. The ONLY thing this module ever stores. */
const REFRESH_KEY = "spec.auth.refresh";

/** Delay before the single retry of a transiently failed refresh. */
export const REFRESH_RETRY_DELAY_MS = 1000;

function readStoredRefreshToken(): string | null {
  try {
    const raw = window.sessionStorage.getItem(REFRESH_KEY);
    return raw ? raw : null;
  } catch {
    return null; // storage unavailable (private mode, no window) - nothing to restore.
  }
}

function storeRefreshToken(token: string): void {
  try {
    window.sessionStorage.setItem(REFRESH_KEY, token);
  } catch {
    /* storage unavailable - the session just won't survive a reload. */
  }
}

function dropStoredRefreshToken(): void {
  try {
    window.sessionStorage.removeItem(REFRESH_KEY);
  } catch {
    /* storage unavailable - nothing to clear. */
  }
}

function initialStatus(): AuthStatus {
  if (!cognito.isCognitoConfigured()) return "disabled";
  return readStoredRefreshToken() !== null ? "restoring" : "signed-out";
}

let tokens: TokenSet | null = null;
/**
 * Bumped by clearTokens() (sign-out) and adoptTokens() (a new ceremony sign-in),
 * never by a refresh's own applyTokens. A refresh captures it at start and
 * discards its result if it moved, so a late result can neither resurrect a
 * signed-out session nor sign out / overwrite a newer one.
 */
let sessionEpoch = 0;
let authState: AuthState = {
  status: initialStatus(),
  user: null,
  pendingPasskeyOffer: false,
};
const listeners = new Set<Listener>();

function setState(next: AuthState): void {
  authState = next;
  listeners.forEach((listener) => listener(authState));
}

export function getState(): AuthState {
  return authState;
}

export function subscribe(listener: Listener): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function isCognitoConfigured(): boolean {
  return cognito.isCognitoConfigured();
}

function applyTokens(result: AuthenticationResult, pendingPasskeyOffer: boolean, knownRefreshToken?: string): void {
  const claims = cognito.decodeJwtPayload(result.IdToken);
  // Only the refresh token is ever persisted; access and id tokens never are.
  if (result.RefreshToken) storeRefreshToken(result.RefreshToken);
  tokens = {
    accessToken: result.AccessToken,
    idToken: result.IdToken,
    // RefreshToken is only returned on the initial authentication, not on refresh.
    refreshToken: result.RefreshToken ?? knownRefreshToken ?? tokens?.refreshToken,
    expiresAt: Date.now() + (result.ExpiresIn ?? 3600) * 1000,
  };
  setState({
    status: "signed-in",
    user: {
      email: typeof claims.email === "string" ? claims.email : undefined,
      sub: typeof claims.sub === "string" ? claims.sub : undefined,
      groups: readGroups(claims),
    },
    pendingPasskeyOffer,
  });
}

/**
 * Apply a completed ceremony's tokens (passkey sign-in, email-OTP, sign-up).
 * Pass `{ offerPasskey: true }` for OTP/recovery-style sign-ins (email-OTP
 * recovery, `/join` onboarding) where the user may not have a passkey yet;
 * omit it (or pass `false`) for ordinary passkey sign-in.
 */
export function adoptTokens(result: AuthenticationResult, options?: { offerPasskey?: boolean }): void {
  // A new ceremony: supersede any in-flight refresh and inherit nothing from the
  // previous session (a result with no RefreshToken must not keep the old one).
  sessionEpoch++;
  refreshInFlight = null;
  tokens = null;
  if (!result.RefreshToken) dropStoredRefreshToken();
  applyTokens(result, options?.offerPasskey ?? false);
}

/** Dismiss the post-sign-in passkey offer (App.tsx's `PasskeyOfferScreen`). */
export function dismissPasskeyOffer(): void {
  if (!authState.pendingPasskeyOffer) return;
  setState({ ...authState, pendingPasskeyOffer: false });
}

function clearTokens(): void {
  sessionEpoch++;
  refreshInFlight = null;
  tokens = null;
  dropStoredRefreshToken();
}

const EXPIRY_SKEW_MS = 30_000;

// Single-flight refresh: a page can have more than one caller triggering
// getAccessToken()/recoverFromUnauthorized() near-simultaneously; without
// de-duplication both would POST the same refresh token concurrently.
let refreshInFlight: Promise<string | undefined> | null = null;

/** True only when Cognito says the refresh token itself is dead (expired/revoked). */
function isRefreshTokenRejected(err: unknown): boolean {
  return err instanceof cognito.CognitoError && err.cognitoType === "NotAuthorizedException";
}

/** Worth one retry: network failure, abort/timeout, 5xx, throttling. Anything else is deterministic. */
function isTransient(err: unknown): boolean {
  if (err instanceof TypeError) return true;
  if (err instanceof cognito.CognitoError) {
    return (
      err.status >= 500 ||
      err.cognitoType === "TooManyRequestsException" ||
      err.cognitoType === "LimitExceededException"
    );
  }
  const name = (err as { name?: unknown } | null)?.name;
  return name === "TimeoutError" || name === "AbortError";
}

function signedOutState(): void {
  clearTokens();
  setState({ status: "signed-out", user: null, pendingPasskeyOffer: false });
}

/**
 * Exchange the refresh token for fresh tokens (single-flight).
 *
 * Classification: `NotAuthorizedException` signs out. Transient errors
 * (see `isTransient`) get one retry after `REFRESH_RETRY_DELAY_MS`; any other
 * error is not retried. After a final failure a signed-in session is left as it
 * was (tokens kept, a later call tries again) and `undefined` is returned.
 * During the boot restore there is no session to keep, so any final failure
 * signs out and drops the stored token. If the session epoch moved while we
 * waited (sign-out, or a new sign-in) the result - success or error - is
 * discarded: no applyTokens, no sign-out, no storage write.
 */
async function refresh(): Promise<string | undefined> {
  if (refreshInFlight) return refreshInFlight;
  const epoch = sessionEpoch;
  const restoring = authState.status === "restoring";
  const refreshToken = restoring ? readStoredRefreshToken() : tokens?.refreshToken;
  if (!refreshToken) {
    if (restoring) signedOutState();
    return undefined;
  }
  const attempt = (async (): Promise<string | undefined> => {
    for (let tries = 0; ; tries++) {
      try {
        const result = await cognito.refreshTokens(refreshToken);
        if (epoch !== sessionEpoch) return undefined;
        // A silent token refresh never changes whether a passkey offer is
        // pending - carry the current value forward rather than resetting it.
        applyTokens(result, authState.pendingPasskeyOffer, refreshToken);
        return tokens?.accessToken;
      } catch (err) {
        if (epoch !== sessionEpoch) return undefined;
        if (isRefreshTokenRejected(err)) {
          signedOutState();
          return undefined;
        }
        if (tries === 0 && isTransient(err)) {
          await new Promise<void>((resolve) => setTimeout(resolve, REFRESH_RETRY_DELAY_MS));
          if (epoch !== sessionEpoch) return undefined;
          continue;
        }
        if (restoring) signedOutState();
        return undefined;
      }
    }
  })();
  refreshInFlight = attempt;
  void attempt.finally(() => {
    if (refreshInFlight === attempt) refreshInFlight = null;
  });
  return attempt;
}

let restorePromise: Promise<void> | null = null;

/**
 * Boot restore: when the status is "restoring", exchange the stored refresh
 * token once. Idempotent (StrictMode double-invokes effects): later calls
 * return the same promise, and `refresh()` is single-flight besides. A no-op
 * when there is nothing to restore.
 */
export function restoreSession(): Promise<void> {
  if (authState.status !== "restoring") return Promise.resolve();
  restorePromise ??= refresh().then(() => undefined);
  return restorePromise;
}

/**
 * Current access token, silently refreshing first if it's expired or about
 * to expire (or joining the boot restore while "restoring"). Returns
 * `undefined` when Cognito isn't configured (callers fall back to
 * `VITE_DEV_TOKEN`), when there is no session, or when a refresh failed
 * transiently (the session is kept; the next call tries again).
 */
export async function getAccessToken(): Promise<string | undefined> {
  if (!cognito.isCognitoConfigured()) return undefined;
  if (authState.status === "restoring") return refresh();
  if (tokens && tokens.expiresAt - EXPIRY_SKEW_MS > Date.now()) {
    return tokens.accessToken;
  }
  return refresh();
}

/**
 * Called by `client.ts` on a 401: try one silent refresh. Signs out (no
 * redirect - `App.tsx` renders `LoginPage` for `status === "signed-out"`) only
 * when there is no refresh token or Cognito rejected it; after a transient
 * refresh failure the session is kept and `undefined` is returned.
 */
export async function recoverFromUnauthorized(): Promise<string | undefined> {
  if (!cognito.isCognitoConfigured()) return undefined;
  const refreshed = await refresh();
  if (refreshed) return refreshed;
  if (authState.status === "signed-in" && tokens?.refreshToken) return undefined; // transient
  if (authState.status !== "signed-out") signedOutState();
  return undefined;
}

/** Best-effort GlobalSignOut, then clear the local session. No redirect. */
export async function signOut(): Promise<void> {
  const accessToken = tokens?.accessToken;
  if (accessToken) {
    await cognito.globalSignOut(accessToken);
  }
  clearTokens();
  setState({
    status: cognito.isCognitoConfigured() ? "signed-out" : "disabled",
    user: null,
    pendingPasskeyOffer: false,
  });
}

async function requireAccessToken(): Promise<string> {
  const accessToken = await getAccessToken();
  if (!accessToken) {
    throw new Error("Not signed in.");
  }
  return accessToken;
}

/** Enrol a new passkey for the signed-in user (Settings, or post-OTP onboarding). */
export async function enrolPasskey(): Promise<void> {
  const accessToken = await requireAccessToken();
  await cognito.enrolPasskey(accessToken);
}

/** List the signed-in user's registered passkeys (Settings -> Security). */
export async function listPasskeys(): Promise<Passkey[]> {
  const accessToken = await requireAccessToken();
  return cognito.listPasskeys(accessToken);
}

/** Remove one of the signed-in user's passkeys (Settings -> Security). */
export async function deletePasskey(credentialId: string): Promise<void> {
  const accessToken = await requireAccessToken();
  await cognito.deletePasskey(accessToken, credentialId);
}
