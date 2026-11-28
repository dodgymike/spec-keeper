import type {
  AdminAgent,
  AdminAgentStats,
  AdminApproveIn,
  AdminUnblockResult,
  AdminUser,
  AdminUsersQuery,
  ChainRun,
  ChangesHead,
  ChangesPage,
  Counter,
  Decision,
  EnrollRedeemOut,
  Enrollment,
  EnrollmentIn,
  EnrollmentMint,
  Epic,
  EventListParams,
  Invite,
  InviteIn,
  InviteMint,
  LockListParams,
  Member,
  Project,
  ProjectEvent,
  ProjectHeads,
  ProjectNote,
  ProjectNoteListParams,
  ProjectFoldersDoc,
  ProjectFoldersResult,
  ProjectFolderWire,
  ResourceLock,
  SignupRequestIn,
  Task,
  TaskListParams,
  TaskRelation,
} from "./types";

import { getAccessToken, isCognitoConfigured, recoverFromUnauthorized } from "../auth/session";

const API_BASE = import.meta.env.VITE_API_BASE ?? "http://localhost:8080";

/**
 * Auth seam (HA-4): when Cognito is configured (`VITE_COGNITO_REGION` +
 * `VITE_COGNITO_CLIENT_ID` + `VITE_COGNITO_USER_POOL_ID`), returns the live
 * access token from `auth/session.ts` (refreshing first if it's near
 * expiry). Otherwise falls back to the dev-only `VITE_DEV_TOKEN` env var -
 * the local-dev ergonomics this project has always relied on, unchanged
 * when Cognito isn't set up.
 */
async function getToken(): Promise<string | undefined> {
  if (isCognitoConfigured()) {
    return getAccessToken();
  }
  return import.meta.env.VITE_DEV_TOKEN || undefined;
}

export class ApiError extends Error {
  status: number;
  body: unknown;

  constructor(status: number, message: string, body: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

interface RequestOptions {
  method?: string;
  // `object` (not `Record<string, ...>`) so any params interface (e.g.
  // TaskListParams) is assignable without needing its own index signature.
  params?: object;
  body?: unknown;
  headers?: Record<string, string>;
  /**
   * Skip the Authorization header (and the 401 silent-refresh retry) entirely.
   * For PUBLIC endpoints a signed-out caller must reach without a session — e.g.
   * the agent-enrollment redeem (ONBOARD-5), which a brand-new agent hits before
   * it holds any credential. Keeps a stray token from leaking onto a public call.
   */
  noAuth?: boolean;
  /**
   * Fetch cache mode. The client portal's billing summary sends `no-store` so
   * the browser never keeps client money in its HTTP cache, whatever headers
   * an intermediary adds (PORTAL-5). Defaults to the browser's own behaviour.
   */
  cache?: RequestCache;
}

function buildUrl(path: string, params?: object): string {
  const url = new URL(path.replace(/^\//, ""), API_BASE.replace(/\/?$/, "/"));
  if (params) {
    for (const [key, value] of Object.entries(params as Record<string, unknown>)) {
      if (value !== undefined) url.searchParams.set(key, String(value));
    }
  }
  return url.toString();
}

/**
 * Core fetch wrapper: base URL, JSON handling, auth header, error shape.
 *
 * On a 401 with Cognito configured, tries one silent token refresh and
 * retries the request once; if Cognito rejects the refresh token, `session.ts`
 * clears the session to `signed-out` (a transient refresh failure keeps the
 * session instead; no redirect - `App.tsx` then renders the
 * native `LoginPage`), so callers here just see the original 401 surfaced
 * as an `ApiError`, never a blank screen or a retry loop - `_retried`
 * bounds this to a single attempt).
 */
async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  return (await requestWithHeaders<T>(path, options)).data;
}

/**
 * `request`, but also returns the response headers (for `ETag`). Exported for
 * the client portal (`portal/api.ts`), which wraps it in a path lock so it can
 * only ever reach `/api/v1/portal/...`; staff code keeps using `request`.
 */
export async function requestWithHeaders<T>(
  path: string,
  options: RequestOptions = {},
  _retried = false,
): Promise<{ data: T; headers: Headers | undefined }> {
  const { method = "GET", params, body, headers = {}, noAuth = false, cache } = options;

  const finalHeaders: Record<string, string> = {
    Accept: "application/json",
    ...headers,
  };
  if (body !== undefined) {
    finalHeaders["Content-Type"] = "application/json";
  }
  if (!noAuth) {
    const token = await getToken();
    if (token) {
      finalHeaders["Authorization"] = `Bearer ${token}`;
    }
  }

  let response: Response;
  try {
    response = await fetch(buildUrl(path, params), {
      method,
      headers: finalHeaders,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      ...(cache ? { cache } : {}),
    });
  } catch (cause) {
    throw new ApiError(0, "Network error contacting the Spec Server API.", cause);
  }

  if (response.status === 401 && !_retried && !noAuth && isCognitoConfigured()) {
    const refreshedToken = await recoverFromUnauthorized();
    if (refreshedToken) {
      return requestWithHeaders<T>(path, options, true);
    }
  }

  const text = await response.text();
  let data: unknown;
  try {
    data = text ? JSON.parse(text) : undefined;
  } catch {
    // A non-JSON body - typically the edge WAF's HTML 403 page, which carries
    // no JSON at all. Surface it as an ApiError (body `undefined`) rather than a
    // raw `SyntaxError`, so callers can show a readable message.
    throw new ApiError(
      response.status,
      response.ok
        ? `Non-JSON response from the Spec Server API (HTTP ${response.status}).`
        : `HTTP ${response.status} (non-JSON response).`,
      undefined,
    );
  }

  if (!response.ok) {
    const message =
      (typeof data === "object" && data !== null && "message" in data && String((data as { message: unknown }).message)) ||
      `Request failed with status ${response.status}`;
    throw new ApiError(response.status, message, data);
  }

  // `headers` may be absent on a hand-rolled test double; treat that as "no headers".
  return { data: data as T, headers: response.headers };
}

// ---- Per-user project folders ---------------------------------------------
// `GET` returns the caller's layout (`{"folders":[],"version":0}` when nothing
// is saved). `PUT` replaces it whole and REQUIRES `If-Match: "v<n>"`: 412 on a
// stale version, 428 when the header is missing, 422 on validation failure.
// Both surface as `ApiError` with that status; callers own the 412 refetch.

/** The `"v<n>"` entity tag for a folders document version. */
export function folderEtag(version: number): string {
  return `"v${version}"`;
}

function withEtag(
  doc: ProjectFoldersDoc,
  headers: Headers | undefined,
): ProjectFoldersResult {
  const header = headers?.get?.("ETag") ?? null;
  return {
    folders: Array.isArray(doc?.folders) ? doc.folders : [],
    version: typeof doc?.version === "number" ? doc.version : 0,
    // Prefer the server's header; fall back to the body version (same value).
    etag: header || folderEtag(typeof doc?.version === "number" ? doc.version : 0),
  };
}

export async function getProjectFolders(): Promise<ProjectFoldersResult> {
  const { data, headers } = await requestWithHeaders<ProjectFoldersDoc>("/api/v1/me/project-folders");
  return withEtag(data, headers);
}

/** Replace the caller's whole folder layout. `ifMatch` is the ETag of the version being replaced. */
export async function putProjectFolders(
  folders: ProjectFolderWire[],
  ifMatch: string,
): Promise<ProjectFoldersResult> {
  const { data, headers } = await requestWithHeaders<ProjectFoldersDoc>("/api/v1/me/project-folders", {
    method: "PUT",
    body: { folders },
    headers: { "If-Match": ifMatch },
  });
  return withEtag(data, headers);
}

export function listProjects(): Promise<Project[]> {
  return request<Project[]>("/api/v1/projects");
}

export function getProject(slug: string): Promise<Project> {
  return request<Project>(`/api/v1/projects/${encodeURIComponent(slug)}`);
}

export function listEpics(slug: string): Promise<Epic[]> {
  return request<Epic[]>(`/api/v1/projects/${encodeURIComponent(slug)}/epics`);
}

/** `GET /projects/{slug}/epics/{key}`: one epic (BOARDUI-9 re-reads it before changing its client). */
export function getEpic(slug: string, key: string): Promise<Epic> {
  return request<Epic>(`/api/v1/projects/${encodeURIComponent(slug)}/epics/${encodeURIComponent(key)}`);
}

export function listTasks(slug: string, params?: TaskListParams): Promise<Task[]> {
  return request<Task[]>(`/api/v1/projects/${encodeURIComponent(slug)}/tasks`, {
    params,
  });
}

/**
 * One task by `public_id` (or key) - the DETAIL projection (`TaskOut`), which
 * still carries `notes` and `commits` in full. List rows (`listTasks`) omit
 * both, so anything that shows a task's notes/commits must come through here.
 */
export async function getTask(slug: string, ident: string): Promise<Task> {
  return request<Task>(taskItemPath(slug, ident));
}

/** Every relation edge touching one task (outgoing + incoming); not part of `getTask`. */
export async function listTaskRelations(slug: string, ident: string): Promise<TaskRelation[]> {
  return request<TaskRelation[]>(`${taskItemPath(slug, ident)}/relations`);
}

/**
 * `/api/v1/projects/<slug>/tasks/<ident>`, each part one encoded segment.
 * `encodeURIComponent` leaves `.`/`..` intact and `new URL()` would fold them
 * away, walking the request off the task route - so a dot-only part is refused
 * (as a rejection: both callers are `async`), mirroring `lockResourcePath`.
 */
function taskItemPath(slug: string, ident: string): string {
  for (const part of [slug, ident]) {
    if (/^\.*$/.test(part)) {
      throw new ApiError(0, "Refusing to address a task with an empty or dot-only path segment.", { slug, ident });
    }
  }
  return `/api/v1/projects/${encodeURIComponent(slug)}/tasks/${encodeURIComponent(ident)}`;
}

/** Current reservation-counter value per namespace (e.g. `dynamo-gsi -> 5`). */
export function listCounters(slug: string): Promise<Counter[]> {
  return request<Counter[]>(`/api/v1/projects/${encodeURIComponent(slug)}/counters`);
}

/**
 * Advisory resource leases (`app/blueprints/locks.py`). Needs only `read`
 * permission, so any signed-in user can see what is held.
 *
 * NOTE the default is LIVE-ONLY: the server filters `state = active AND
 * expires_at > now` at its own clock. Pass `include_expired` to also see
 * expired / released / broken leases - which the dashboard does, because a
 * lease that has lapsed unnoticed is precisely what an operator is looking for
 * and the live-only filter hides exactly those rows.
 */
export function listLocks(slug: string, params?: LockListParams): Promise<ResourceLock[]> {
  return request<ResourceLock[]>(`/api/v1/projects/${encodeURIComponent(slug)}/locks`, { params });
}

/**
 * Encode a lease resource for the `<path:resource>` URL segment that the four
 * per-resource lease routes carry.
 *
 * `encodeURIComponent` over the WHOLE name would turn every `/` into `%2F`, but
 * the server's route deliberately wants REAL slashes - `app/schemas.py`:
 * "Slashes and colons elsewhere are explicitly fine - `deploy:prod`,
 * `worktree:/abs/path` and `path:app/blueprints/tasks.py` all round-trip" - and
 * `%2F` is exactly what proxies in front of the API normalise inconsistently.
 * So: encode per segment and rejoin on `/`. Every other risky character (`%`,
 * `:`, `?`, `#`) is still escaped, and the path converter still sees the
 * slashes it was written for.
 *
 * The dot-segment guard is a security boundary, not tidiness. `buildUrl` resolves
 * the path through `new URL()`, which strips `.` and `..` segments (and, per the
 * WHATWG URL spec, treats `%2e` as a dot for that check - so percent-encoding
 * them does NOT help). A resource name is chosen by whoever acquired the lease,
 * so without this a hostile name carrying enough `..` segments to pop back past
 * `api/v1/projects/<slug>/locks/` could walk an admin's "Break" click OFF the
 * locks route and fire its DELETE at an unrelated endpoint (e.g.
 * `/api/v1/admin/users/<victim>`). Such a name is pathological, so refusing to
 * address it is the right trade: it costs the ability to break a lease nobody
 * sane created, and it makes the traversal unreachable.
 *
 * `/^\.+$/` is deliberately BROADER than the spec's definition (which is only
 * `.`/`..` and their `%2e` spellings): `...` is a harmless name that this also
 * refuses. Over-approximating in the safe direction costs nothing and leaves no
 * room for a proxy with its own idea of dot-segment folding.
 */
function lockResourcePath(resource: string): string {
  return resource
    .split("/")
    .map((segment) => {
      if (/^\.+$/.test(segment)) {
        throw new ApiError(0, `Refusing to address a lease resource containing a '${segment}' path segment.`, {
          resource,
        });
      }
      return encodeURIComponent(segment);
    })
    .join("/");
}

/**
 * The path for one lease's item routes, with the locks prefix VERIFIED to have
 * survived URL normalisation.
 *
 * `lockResourcePath` blocks the known dot-segment vector on the way in; this is
 * the backstop on the way out, and it is a whitelist on the RESULT rather than a
 * blacklist on the input. It re-runs the same `new URL()` normalisation that
 * `buildUrl` will apply and refuses the call if the request no longer points
 * inside `/locks/` — so a normalisation quirk we did not predict (or a proxy that
 * percent-decodes twice and recovers a `..` from `%252e`) still cannot redirect
 * an admin's DELETE onto an unrelated route.
 *
 * Resolved against a bare root so the check is about the relative path's own
 * traversal, independent of whatever path prefix `API_BASE` carries.
 */
function lockItemPath(slug: string, resource: string): string {
  const prefix = `/api/v1/projects/${encodeURIComponent(slug)}/locks/`;
  const path = `${prefix}${lockResourcePath(resource)}`;
  if (!new URL(path, "https://spec-server.invalid/").pathname.startsWith(prefix)) {
    throw new ApiError(0, "Refusing to address a lease resource that escapes the locks path.", {
      resource,
    });
  }
  return path;
}

/**
 * Force-break a lease - ADMIN ONLY (`spec-admins`; the server re-checks the
 * group, this client is never the boundary) and strictly the human escape
 * hatch. Agents must never call it: a wedged holder is already handled by TTL +
 * steal-on-expiry. Always audited as a `lock_broken` event naming who broke it,
 * whose lease it was, its fence, and `reason`.
 *
 * `async` so the `lockResourcePath` guard surfaces as a REJECTION rather than a
 * synchronous throw - a caller doing `breakLock(...).catch(...)` must not be
 * bypassed by it.
 */
export async function breakLock(slug: string, resource: string, reason?: string): Promise<void> {
  return request<void>(lockItemPath(slug, resource), {
    method: "DELETE",
    params: reason ? { reason } : undefined,
  });
}

/** Project-wide notes feed (`app/blueprints/log.py`), newest first, tagged by scope. */
export function listProjectNotes(slug: string, params?: ProjectNoteListParams): Promise<ProjectNote[]> {
  return request<ProjectNote[]>(`/api/v1/projects/${encodeURIComponent(slug)}/notes`, { params });
}

/** Append-only event stream (`app/blueprints/log.py`), newest first. */
export function listEvents(slug: string, params?: EventListParams): Promise<ProjectEvent[]> {
  return request<ProjectEvent[]>(`/api/v1/projects/${encodeURIComponent(slug)}/events`, { params });
}

/** ADR-style decision records (`app/blueprints/log.py`), newest first. */
export function listDecisions(slug: string): Promise<Decision[]> {
  return request<Decision[]>(`/api/v1/projects/${encodeURIComponent(slug)}/decisions`);
}

/**
 * Chain runs for one task (`app/blueprints/chains.py`). NOTE: as of this
 * writing the backend only exposes `POST .../tasks/{ident}/chain-runs`
 * (start a run) - there is no `GET` list route, so this call currently
 * 404/405s. Kept so the activity feed picks it up automatically once the
 * backend gains the list endpoint; callers must treat failures as "no
 * chain-run data available" rather than a hard error.
 */
export function listChainRuns(slug: string, taskIdent: string): Promise<ChainRun[]> {
  return request<ChainRun[]>(
    `/api/v1/projects/${encodeURIComponent(slug)}/tasks/${encodeURIComponent(taskIdent)}/chain-runs`
  );
}

/** A single chain run (and its steps), by run public_id. */
export function getChainRun(slug: string, runId: string): Promise<ChainRun> {
  return request<ChainRun>(
    `/api/v1/projects/${encodeURIComponent(slug)}/chain-runs/${encodeURIComponent(runId)}`
  );
}

// ---- Delta change feed (UI-DELTA-*) ------------------------------------
// The incremental sync feed. `getChangesHead` reports the tip cursor +
// oldest-retained seq; `getChanges` returns one ascending page since a cursor.
// These are plain reads (bearer-authed like the rest); the cache + apply logic
// lives in `../lib/deltaCache.ts`; the tick that consumes them is
// `deltaSync` / `useDeltaRefresh` (UI-DELTA-8).

/** Current tip of a project's change feed (cursor + oldest retained seq). */
export function getChangesHead(slug: string): Promise<ChangesHead> {
  return request<ChangesHead>(`/api/v1/projects/${encodeURIComponent(slug)}/changes/head`);
}

/**
 * Batched head-cursor map for the caller's visible projects (UI-DELTA-10). ONE
 * request replaces the N per-project `getChangesHead` polls a multi-project
 * dashboard would otherwise fan out; the server scopes the map to member projects
 * (isolation), so a non-member's head is never present. Returns `slug -> head`.
 */
export function getProjectsHeads(): Promise<Record<string, ChangesHead>> {
  return request<ProjectHeads>("/api/v1/projects/heads").then((r) => r.heads);
}

/**
 * One ascending page of changes strictly after `since` (0 = from the start),
 * capped at `limit` entries. Inspect `truncated` to page and
 * `full_resync_required` to decide whether the page is applicable at all.
 */
export function getChanges(slug: string, since: number, limit: number): Promise<ChangesPage> {
  return request<ChangesPage>(`/api/v1/projects/${encodeURIComponent(slug)}/changes`, {
    params: { since, limit },
  });
}

// ---- Admin console (HA-5-UI / UI-9) ------------------------------------
// All admin endpoints are gated server-side on the spec-admins group; the UI
// only shows them to admins but the server is the real boundary. Endpoints
// answer 501 when the pool/invites table is unconfigured (local dev) — callers
// surface that as a normal ApiError.

/** List pool users (humans AND agents). `?status=pending|active` filters by derived status. */
export function listAdminUsers(params?: AdminUsersQuery): Promise<AdminUser[]> {
  return request<AdminUser[]>("/api/v1/admin/users", { params });
}

/** Approve a pending user by granting a read/write group (default spec-readers). */
export function approveUser(username: string, body?: AdminApproveIn): Promise<void> {
  return request<void>(`/api/v1/admin/users/${encodeURIComponent(username)}/approve`, {
    method: "POST",
    body: body ?? {},
  });
}

/** Block a user: disables the Cognito account and strips its spec-* groups. */
export function blockUser(username: string): Promise<void> {
  return request<void>(`/api/v1/admin/users/${encodeURIComponent(username)}/block`, { method: "POST" });
}

/** Re-enable a previously blocked/rejected user. Groups are NOT restored — the
 *  result's `needs_approval` says whether an /approve is still required. */
export function unblockUser(username: string): Promise<AdminUnblockResult> {
  return request<AdminUnblockResult>(`/api/v1/admin/users/${encodeURIComponent(username)}/unblock`, { method: "POST" });
}

/** Promote a user to admin (adds spec-admins). */
export function promoteUser(username: string): Promise<void> {
  return request<void>(`/api/v1/admin/users/${encodeURIComponent(username)}/promote`, { method: "POST" });
}

/** Demote an admin (removes spec-admins). Refuses self-demote / last admin (409). */
export function demoteUser(username: string): Promise<void> {
  return request<void>(`/api/v1/admin/users/${encodeURIComponent(username)}/demote`, { method: "POST" });
}

/** Hard-delete a user (AdminDeleteUser). Refuses self-delete (409). */
export function deleteUser(username: string): Promise<void> {
  return request<void>(`/api/v1/admin/users/${encodeURIComponent(username)}`, { method: "DELETE" });
}

/**
 * List AGENTS — the server-authoritative inventory (AUTH-11): each Cognito pool
 * user on the agent domain, LEFT-JOINed to its enrollment rows. Replaces the
 * UI's email-domain reverse-engineering; carries no tokens/passwords. Enrollment
 * metadata degrades to `[]` when the enrollments table is unconfigured.
 */
export function getAgents(): Promise<AdminAgent[]> {
  return request<AdminAgent[]>("/api/v1/admin/agents");
}

/**
 * Server-computed agent stats aggregated across EVERY project (AUTH-11): per-agent
 * activity, a per-project rollup, and pool totals. Replaces the UI's per-project
 * `listTasks` + `listProjectNotes` fan-out — the storage-port reads page to
 * completion server-side, so there is no client FETCH_LIMIT truncation.
 */
export function getAgentStats(): Promise<AdminAgentStats> {
  return request<AdminAgentStats>("/api/v1/admin/agents/stats");
}

/** List ACTIVE invites — hashes/status/expiry only, never the plaintext code. */
export function listInvites(): Promise<Invite[]> {
  return request<Invite[]>("/api/v1/admin/invites");
}

/** Mint a single-use invite; the plaintext code + join URL come back ONCE. */
export function mintInvite(body: InviteIn): Promise<InviteMint> {
  return request<InviteMint>("/api/v1/admin/invites", { method: "POST", body });
}

// ---- Agent enrollment + membership (ONBOARD-4) -------------------------
// Admin-only, gated server-side on the spec-admins / project-admin permission.
// Enrollment endpoints answer 501 when AGENT_ENROLLMENTS_TABLE is unconfigured
// (local dev) — callers surface that as a normal ApiError.

/**
 * List agent-enrollment tokens (metadata + the SHA-256 `token_hash` revocation
 * handle — NEVER the plaintext token). `?project_slug=` scopes to one project.
 */
export function listEnrollments(projectSlug?: string): Promise<Enrollment[]> {
  return request<Enrollment[]>("/api/v1/admin/agent-enrollments", {
    params: projectSlug ? { project_slug: projectSlug } : undefined,
  });
}

/**
 * Mint a single-use agent-enrollment token; the plaintext token + URL come back
 * ONCE. When `project_slug` names a not-yet-existing project the server CREATES
 * it (using the optional `project_name`) and sets `project_created` on the
 * response (ONBOARD-7).
 */
export function mintEnrollment(body: EnrollmentIn): Promise<EnrollmentMint> {
  return request<EnrollmentMint>("/api/v1/admin/agent-enrollments", { method: "POST", body });
}

/** Revoke an enrollment token by its `token_hash` (the list's revocation handle). Idempotent. */
export function revokeEnrollment(tokenHash: string): Promise<void> {
  return request<void>(`/api/v1/admin/agent-enrollments/${encodeURIComponent(tokenHash)}`, {
    method: "DELETE",
  });
}

/**
 * PUBLIC single-use enrollment redeem (ONBOARD-3 / ONBOARD-5, UNAUTHENTICATED).
 * A brand-new agent posts the token it was handed; the server BURNS it (single
 * use) and provisions a real Cognito credential, returning working creds + a
 * setup recipe EXACTLY ONCE. Sends NO bearer token (`noAuth`) — the caller holds
 * nothing but the token. A bad/used/expired token is a generic 400; 429 is
 * rate-limited. Never persist the response: it carries a one-time password.
 */
export function redeemEnrollment(token: string): Promise<EnrollRedeemOut> {
  return request<EnrollRedeemOut>("/api/v1/agent-enrollments/redeem", {
    method: "POST",
    body: { token },
    noAuth: true,
  });
}

/** List a project's members (principal -> role). A global admin, or a manager of that project (ACCESS-4); 403 otherwise. */
export function listMembers(slug: string): Promise<Member[]> {
  return request<Member[]>(`/api/v1/projects/${encodeURIComponent(slug)}/members`);
}

/** Remove a project member by their Cognito `principal_sub` (idempotent). */
export function removeMember(slug: string, principalSub: string): Promise<void> {
  return request<void>(
    `/api/v1/projects/${encodeURIComponent(slug)}/members/${encodeURIComponent(principalSub)}`,
    { method: "DELETE" }
  );
}

/**
 * HA-7 public access-request intake (UNAUTHENTICATED). The server always
 * answers with a uniform 202 regardless of whether the address is eligible, so
 * the caller must NOT branch on the response — it reveals nothing about
 * existence. Any non-2xx is surfaced as an ApiError for the retry affordance.
 */
export function requestAccess(body: SignupRequestIn): Promise<void> {
  return request<void>("/api/v1/signup", { method: "POST", body });
}
