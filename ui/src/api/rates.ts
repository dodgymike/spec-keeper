/**
 * Rate calls for the dashboard (BILLING-7), over the BILLING-3 routes
 * (`app/blueprints/rates.py`, `AGENTS_API.md` → "Rates (billing only)"):
 *
 * - `GET  /projects/<slug>/rates?scope_type&scope_id`: the project's project,
 *   epic and task rates, in history order.
 * - `POST /projects/<slug>/rates`: a new project, epic or task rate.
 * - `GET`/`POST /projects/<slug>/clients/<client_id>/rates`: a client's rates.
 * - `GET  /projects/<slug>/clients`: the clients attached to the project (any
 *   reader), used only to learn a scope's currency.
 *
 * WHO. Only a person who holds billing on the project (a `manager`, or a member
 * with `billing: true`, in `spec-humans`). Everyone else, a global admin and
 * every agent included, gets the missing-project 404 (`kind: "denied"`): the
 * server never says 403 for this, so a 404 here is "no access", never "this
 * project does not exist". The client routes answer `404 Client not found.`
 * (`kind: "client_denied"`) when the client is also attached to a project where
 * you do not hold billing.
 *
 * MONEY HYGIENE. Every request is `cache: "no-store"`, so no rate response is
 * kept in the browser's HTTP cache, and nothing here writes to storage. Nothing
 * logs a token or a response body. Failures are {@link RateRequestError}s with a
 * `kind`; `message` is diagnostic: map `kind` to copy, never render `message`.
 *
 * WRITES. Rates are insert-only: there is no edit or delete, a change is a new
 * rate. Every POST carries an `Idempotency-Key` (the caller owns it, so a retry
 * of the same form after a lost response replays instead of adding a second
 * rate). A replay's body omits the money fields, so a POST resolves to the new
 * rate's `public_id` only: re-read the list for the rest.
 */
import { ApiError } from "./client";
import { nextLink } from "./timers";

import { getAccessToken, isCognitoConfigured, recoverFromUnauthorized } from "../auth/session";

const API_BASE = import.meta.env.VITE_API_BASE ?? "http://localhost:8080";

/** Rows per list page (the server's maximum). */
export const RATE_LIST_PAGE_SIZE = 1000;
/** Pages a list follows before it stops and reports `truncated`. */
export const RATE_LIST_MAX_PAGES = 5;

/** `app/schemas.py` `RateOut`. The money fields are absent for a caller without billing. */
export interface Rate {
  public_id: string;
  scope_type: "client" | "project" | "epic" | "task";
  scope_id: string;
  /** tracked, agent, or status:<task status>. */
  rate_kind?: string;
  /** Integer minor units of `currency` per hour (pence for GBP). */
  amount_minor_per_hour?: number;
  currency?: string;
  effective_from: string;
  created_by_sub: string;
  created_at: string;
}

/** A client attached to the project (`ProjectClientOut`, the fields read here). */
export interface ProjectClient {
  public_id: string;
  name: string;
  currency: string;
  archived_at: string | null;
}

export type RateScope =
  | { type: "project" | "epic" | "task"; id: string }
  | { type: "client"; id: string };

export interface NewRate {
  rate_kind: string;
  amount_minor_per_hour: number;
  currency: string;
  /** UTC ISO instant; omit for "now" (the server's default, never retroactive). */
  effective_from?: string;
}

export type RateErrorKind =
  /** 404 on the project's rate routes: no billing on this project (or no such project; the server does not say which). */
  | "denied"
  /** 404 `Client not found.`: the client is not attached here, or is also on a project where you lack billing. */
  | "client_denied"
  /** 404 `Epic not found.` / `Task not found.`: the scope no longer exists. */
  | "scope_missing"
  /** JSON 403: the global group gate (no write access for a POST). */
  | "forbidden"
  /** 401: not signed in (or a session that could not be refreshed). */
  | "signed_out"
  /** The edge WAF's non-JSON 403 page. */
  | "blocked"
  /** 422: the server refused the input (`code` says which, when known). */
  | "invalid"
  /** No HTTP answer: a POST MAY have been saved. Retry with the same key. */
  | "network"
  /** 5xx (503: not saved, safe to retry) or anything else. */
  | "server";

/** Known 422 reasons, mapped from the server's fixed messages. */
export type RateInvalidCode = "currency_mismatch" | "no_client" | "no_identity" | "other";

export class RateRequestError extends ApiError {
  readonly kind: RateErrorKind;
  readonly code: RateInvalidCode | null;

  constructor(status: number, message: string, body: unknown, kind: RateErrorKind, code: RateInvalidCode | null = null) {
    super(status, message, body);
    this.name = "RateRequestError";
    this.kind = kind;
    this.code = code;
  }
}

/** True when `err` is a {@link RateRequestError} of one of `kinds`. */
export function isRateError(err: unknown, ...kinds: RateErrorKind[]): err is RateRequestError {
  return err instanceof RateRequestError && (kinds.length === 0 || kinds.includes(err.kind));
}

// --- calls ---------------------------------------------------------------------

export type RateAccess = "billing" | "denied" | "unknown";

/**
 * Does the caller hold billing on `slug`? One `GET .../rates?limit=1`; the row it
 * may return is discarded. `denied` for the missing-project 404, a 401 or a
 * JSON 403; `unknown` when the server could not be asked (offer nothing then).
 */
export async function probeRateAccess(slug: string): Promise<RateAccess> {
  try {
    await sendUrl<unknown>("GET", `${apiUrl(projectPath(slug, "rates"))}?limit=1`);
    return "billing";
  } catch (err) {
    return isRateError(err, "denied", "signed_out", "forbidden") ? "denied" : "unknown";
  }
}

export interface RateListResult {
  rates: Rate[];
  /** True when more rows exist than were followed, or a `Link` could not be followed safely. */
  truncated: boolean;
}

/** The history of one project, epic or task scope, or of a client. Follows `Link`, never computes offsets. */
export async function listRates(slug: string, scope: RateScope): Promise<RateListResult> {
  const path = scope.type === "client" ? projectPath(slug, "clients", scope.id, "rates") : projectPath(slug, "rates");
  const params = new URLSearchParams({ limit: String(RATE_LIST_PAGE_SIZE) });
  if (scope.type !== "client") {
    params.set("scope_type", scope.type);
    params.set("scope_id", scope.id);
  }
  let url: string | null = `${apiUrl(path)}?${params.toString()}`;
  const rates: Rate[] = [];
  for (let page = 0; url && page < RATE_LIST_MAX_PAGES; page += 1) {
    const res: SendResult<unknown> = await sendUrl<unknown>("GET", url, undefined, {}, false, scope.type === "client");
    if (Array.isArray(res.data)) rates.push(...res.data.filter(isRate));
    if (res.headers?.get("X-Has-More") !== "true") return { rates, truncated: false };
    const next = nextLink(res.headers?.get("Link") ?? null);
    url = next !== null ? resolveListUrl(next, path) : null;
    if (url === null) return { rates, truncated: true };
  }
  return { rates, truncated: url !== null };
}

/**
 * Add a rate (insert-only). `idempotencyKey` must be reused for a retry of the
 * SAME rate and replaced for a different one. Resolves to the new rate's
 * `public_id` (a replay carries no money fields; re-read the list).
 */
export async function createRate(slug: string, scope: RateScope, rate: NewRate, idempotencyKey: string): Promise<string> {
  if (!idempotencyKey || new TextEncoder().encode(idempotencyKey).length > 255) {
    throw new RateRequestError(0, "Refusing a rate POST without a valid Idempotency-Key.", undefined, "invalid", "other");
  }
  const isClient = scope.type === "client";
  const path = isClient ? projectPath(slug, "clients", scope.id, "rates") : projectPath(slug, "rates");
  const body: Record<string, unknown> = isClient ? { ...rate } : { scope_type: scope.type, scope_id: scope.id, ...rate };
  if (body.effective_from === undefined) delete body.effective_from;
  const { data } = await sendUrl<unknown>("POST", apiUrl(path), body, { "Idempotency-Key": idempotencyKey }, false, isClient);
  if (!isObject(data) || typeof data.public_id !== "string") {
    throw new RateRequestError(201, "Unexpected rate response shape from the Spec Server API.", undefined, "server");
  }
  return data.public_id;
}

/** `GET /projects/<slug>/clients` (any reader): the attached clients and their currencies. */
export async function listProjectClients(slug: string): Promise<ProjectClient[]> {
  const { data } = await sendUrl<unknown>("GET", `${apiUrl(projectPath(slug, "clients"))}?limit=1000`);
  return Array.isArray(data) ? data.filter(isProjectClient) : [];
}

/** A fresh `Idempotency-Key` for one rate. */
export function newRateKey(): string {
  const c = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto;
  if (c?.randomUUID) return `rate-${c.randomUUID()}`;
  return `rate-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

// --- helpers -------------------------------------------------------------------

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function isRate(value: unknown): value is Rate {
  return (
    isObject(value) &&
    typeof value.public_id === "string" &&
    typeof value.scope_type === "string" &&
    typeof value.scope_id === "string" &&
    typeof value.effective_from === "string" &&
    typeof value.created_at === "string"
  );
}

function isProjectClient(value: unknown): value is ProjectClient {
  return isObject(value) && typeof value.public_id === "string" && typeof value.name === "string" && typeof value.currency === "string";
}

/** `/api/v1/projects/<slug>/<parts...>`; an empty, dot-only or slash-containing part is refused. */
function projectPath(slug: string, ...parts: string[]): string {
  for (const part of [slug, ...parts]) {
    if (/^\.*$/.test(part) || /[/\\]/.test(part)) {
      throw new RateRequestError(0, "Refusing an empty, dot-only or slash-containing path segment.", undefined, "invalid", "other");
    }
  }
  return `/api/v1/projects/${[slug, ...parts].map(encodeURIComponent).join("/")}`;
}

function apiUrl(path: string): string {
  return new URL(path.replace(/^\//, ""), API_BASE.replace(/\/?$/, "/")).toString();
}

/** A `next` link on the API's origin and the same list path, absolute; else null (the token never leaves). */
function resolveListUrl(next: string, path: string): string | null {
  try {
    const target = new URL(next, apiUrl(path));
    const expected = new URL(apiUrl(path));
    return target.origin === expected.origin && target.pathname === expected.pathname ? target.href : null;
  } catch {
    return null;
  }
}

async function getToken(): Promise<string | undefined> {
  if (isCognitoConfigured()) return getAccessToken();
  return import.meta.env.VITE_DEV_TOKEN || undefined;
}

interface SendResult<T> {
  data: T;
  headers: Headers | undefined;
}

async function sendUrl<T>(
  method: string,
  url: string,
  body?: object,
  extra: Record<string, string> = {},
  retried = false,
  clientRoute = false,
): Promise<SendResult<T>> {
  const headers: Record<string, string> = { Accept: "application/json", ...extra };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const token = await getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;

  let response: Response;
  try {
    response = await fetch(url, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      cache: "no-store",
    });
  } catch (cause) {
    throw new RateRequestError(0, "Network error contacting the Spec Server API.", cause, "network");
  }

  if (response.status === 401 && !retried && isCognitoConfigured()) {
    if (await recoverFromUnauthorized()) return sendUrl<T>(method, url, body, extra, true, clientRoute);
  }

  const text = await response.text();
  let data: unknown;
  let parsed = true;
  try {
    data = text ? JSON.parse(text) : undefined;
  } catch {
    parsed = false;
    data = undefined;
  }

  if (response.ok) {
    if (!parsed) throw new RateRequestError(response.status, `Non-JSON response (HTTP ${response.status}).`, undefined, "server");
    return { data: data as T, headers: response.headers };
  }
  throw toRateError(response.status, data, parsed, clientRoute);
}

function toRateError(status: number, data: unknown, parsed: boolean, clientRoute: boolean): RateRequestError {
  const obj = isObject(data) ? data : {};
  const message = typeof obj.message === "string" ? obj.message : `Request failed with status ${status}`;
  if (status === 401) return new RateRequestError(status, message, data, "signed_out");
  if (status === 403) return new RateRequestError(status, message, data, parsed ? "forbidden" : "blocked");
  if (status === 404) {
    if (/^(Epic|Task) not found\.$/.test(message)) return new RateRequestError(status, message, data, "scope_missing");
    if (clientRoute && message === "Client not found.") return new RateRequestError(status, message, data, "client_denied");
    return new RateRequestError(status, message, data, "denied");
  }
  if (status === 422) {
    const code: RateInvalidCode = /currency must be the client's currency/i.test(message)
      ? "currency_mismatch"
      : /has no client/i.test(message)
        ? "no_client"
        : /actor_sub/i.test(message)
          ? "no_identity"
          : "other";
    return new RateRequestError(status, message, data, "invalid", code);
  }
  return new RateRequestError(status, message, data, status === 0 ? "network" : "server");
}
