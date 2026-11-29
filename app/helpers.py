"""Shared request helpers: lookups, optimistic-lock checks, auth.

Auth precedence ladder (AUTH-2, group model per AUTH-10), evaluated per request
in ``require_api_key``:

1. ``COGNITO_ISSUER`` configured -> require & validate a Cognito RS256 JWT and
   enforce the per-method/-resource permission derived from the token's Cognito
   *group* membership (401 on missing/invalid/expired token, 403 on a valid
   token whose groups do not grant the required permission).
2. else ``API_KEYS`` configured -> the legacy static bearer-token check.
3. else -> open (the local-only default; behaviour unchanged).

Group -> permission model (a user's effective permissions are the union over its
Cognito groups, read from the verified ``cognito:groups`` access-token claim):
    spec-admins  -> {read, write, admin}
    spec-writers -> {read, write}
    spec-readers -> {read}
A token carrying no known group grants no permissions (403 on anything needing
read or above).

Method + blueprint -> required permission:
    GET / HEAD (any resource)                         -> read
    mutations on the projects / agents blueprints     -> admin
    all other mutations (tasks, epics, reservations,  -> write
        ports, log, chains)

The JWKS is fetched once and cached (TTL + refresh-on-unknown-kid) so a burst of
requests cannot turn into a burst of outbound JWKS fetches. Signatures are pinned
to RS256, defeating ``alg=none``/HS-with-the-RSA-key confusion attacks.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from contextlib import contextmanager
from typing import NoReturn
from urllib.parse import quote, urlencode

import sqlalchemy as sa
from flask import Response, current_app, g, has_request_context, request
from flask_smorest import abort

from .extensions import db
from .models import Epic, Project, Task
from .storage.errors import NotFound as _StorageNotFound
from .storage.errors import NotPermitted as _StorageNotPermitted

#: Blueprints whose *mutations* are administrative (project/agent management).
_ADMIN_BLUEPRINTS = frozenset({"projects", "agents"})

#: Permission tokens used by the group model (union'd across a user's groups).
_PERM_READ = "read"
_PERM_WRITE = "write"
_PERM_ADMIN = "admin"

#: Membership role -> granted permission set (ISO-4). Mirrors the global group
#: model so a project role grants the same permission tokens require_api_key uses.
#: ACCESS-4 adds the lookhere human roles: ``staff`` grants exactly what
#: ``writer`` does on every existing route, and ``manager`` the same plus the
#: two project-scoped powers that are deliberately NOT permission tokens here:
#: managing staff members (``authorize_members_route``) and ``billing``
#: (``member_has_billing``). ``billing`` is kept OUT of this map on purpose. It is
#: never a global-group permission, so it must never flow through
#: ``require_api_key``/``require_project_perm``, where ``spec-admins`` would
#: satisfy it.
_ROLE_PERMISSIONS = {
    "reader": frozenset({_PERM_READ}),
    "writer": frozenset({_PERM_READ, _PERM_WRITE}),
    "admin": frozenset({_PERM_READ, _PERM_WRITE, _PERM_ADMIN}),
    "staff": frozenset({_PERM_READ, _PERM_WRITE}),
    "manager": frozenset({_PERM_READ, _PERM_WRITE}),
}

#: The membership role that carries billing and staff-management (ACCESS-4).
ROLE_MANAGER = "manager"
#: The only role a project manager (who is not a global admin) may assign (6.4).
ROLE_STAFF = "staff"


# --------------------------------------------------------------------------- #
# Auth entry point + precedence ladder
# --------------------------------------------------------------------------- #
def require_api_key(required: str | None = None) -> None:
    """Enforce auth per the precedence ladder documented in the module header.

    Called at the top of every blueprint handler. By default it DERIVES the
    required permission from the live ``request`` (method + blueprint). Pass an
    explicit ``required`` permission (``"read"`` / ``"write"`` / ``"admin"``) to
    OVERRIDE that derivation — e.g. the admin-invites endpoints gate BOTH their
    GET and POST on ``"admin"`` (listing/minting invites is admin-only, not the
    default ``read`` a GET would otherwise require). When auth is disabled (the
    local-only default) this is a no-op regardless of ``required``."""
    cfg = current_app.config
    issuer = cfg.get("COGNITO_ISSUER")
    if issuer:
        _require_cognito_jwt(cfg, issuer, required)
        return

    keys = cfg.get("API_KEYS") or []
    if not keys:
        return
    token = _bearer_token()
    if token not in keys:
        abort(401, message="Missing or invalid bearer token.")


def _bearer_token() -> str | None:
    """Extract the token from an ``Authorization: Bearer <token>`` header."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip() or None
    return None


def _require_cognito_jwt(cfg, issuer: str, required: str | None = None) -> None:
    granted = _verify_cognito_caller(cfg, issuer)
    required = required or _required_permission(cfg)
    if required not in granted:
        _abort_group_denied(required)


def _verify_cognito_caller(cfg, issuer: str) -> frozenset[str]:
    """Verify the bearer JWT and return the caller's GLOBAL permission set.

    401 on a missing/invalid token. Stashes the verified claims on ``g`` and
    applies the per-principal throttle, exactly as before the ACCESS-4 split."""
    token = _bearer_token()
    if not token:
        abort(401, message="Missing bearer token.")
    claims = _hook_verified(token) or _decode_and_verify(token, cfg, issuer)
    # Stash the verified claims so handlers can identify the caller (e.g. the
    # HA-5 admin endpoints refuse to block/delete/demote the caller themselves).
    # Never populated from an unverified source — only from a passed signature.
    g.cognito_claims = claims
    _enforce_principal_throttle(cfg, claims)  # SEC-DOS-2: per-sub, fail-open
    # ACCESS-5: the authoritative client confinement. Every authenticated route
    # verifies here, so no route off the allow-list can serve a client even if
    # the early app-level hook (``client_confinement_hook``) was skipped.
    _confine_client(claims, cfg, throttle=False)
    return _global_permissions(claims, cfg)


def _global_permissions(claims: dict, cfg) -> frozenset[str]:
    """The GLOBAL permission set of verified ``claims`` (pure; no I/O)."""
    if _token_is_client(claims, cfg):
        # A client holds NO global permission, whatever other groups its token
        # carries: every permission-based check (client manager, admin routes,
        # the group gate) treats it as having none.
        return frozenset()
    return frozenset(
        _effective_permissions(_token_groups(claims, cfg), _group_permissions(cfg))
    )


def _abort_group_denied(required: str) -> NoReturn:
    abort(
        403,
        message=(
            f"Token's Cognito groups do not grant '{required}' "
            "(required for this request)."
        ),
    )


def _enforce_principal_throttle(cfg, claims: dict) -> None:
    """Per-authenticated-principal (per ``sub``) API throttle (SEC-DOS-2).

    An ADDITIVE limiter layered AFTER token verification (it does NOT change auth
    or isolation logic): keyed on the VERIFIED access-token ``sub`` only (never a
    request header/body/param), applied to the authenticated ``/api/v1`` data
    plane so one token/tenant cannot exhaust the single stage-wide API Gateway
    budget shared across ALL tokens.

    FAILS OPEN — the limiter is disabled unless ``API_RATELIMIT_TABLE`` is
    configured, and any counter/DynamoDB error allows the request (see
    :mod:`app.api_ratelimit`). On breach -> 429 with a ``Retry-After`` header.

    Global admins (``AUTH_GROUP_ADMIN``) are EXEMPT: they are a small, trusted
    operator set and must never be throttled while doing recovery work."""
    from .api_ratelimit import check_rate_limit

    sub = claims.get("sub")
    if not sub:
        return  # no verified principal to key on -> nothing to throttle
    admin_group = cfg.get("AUTH_GROUP_ADMIN", "spec-admins")
    if admin_group in _token_groups(claims, cfg) and not _token_is_client(claims, cfg):
        return  # global admins exempt (trusted operators); never a client token
    limited, retry_after = check_rate_limit(cfg, sub)
    if limited:
        abort(
            429,
            message="API rate limit exceeded for this principal; slow down.",
            headers={"Retry-After": str(retry_after)},
        )


def _required_permission(cfg) -> str:
    """Map the current request (method + blueprint) to a required permission."""
    method = request.method.upper()
    if method in {"GET", "HEAD", "OPTIONS"}:
        return _PERM_READ
    if request.blueprint in _ADMIN_BLUEPRINTS:
        return _PERM_ADMIN
    return _PERM_WRITE


def _group_permissions(cfg) -> dict[str, frozenset[str]]:
    """The group -> permission-set map (group names are configurable)."""
    return {
        cfg.get("AUTH_GROUP_ADMIN", "spec-admins"): frozenset(
            {_PERM_READ, _PERM_WRITE, _PERM_ADMIN}
        ),
        cfg.get("AUTH_GROUP_WRITE", "spec-writers"): frozenset(
            {_PERM_READ, _PERM_WRITE}
        ),
        cfg.get("AUTH_GROUP_READ", "spec-readers"): frozenset({_PERM_READ}),
    }


def _token_groups(claims: dict, cfg) -> list[str]:
    """Read Cognito groups from the *verified* claims only (never from a header).

    Cognito delivers ``cognito:groups`` as a JSON list on the access token; we
    also tolerate a bare string. Anything else -> no groups (no permissions)."""
    raw = claims.get(cfg.get("AUTH_GROUPS_CLAIM", "cognito:groups"))
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [str(g) for g in raw]
    return []


def _effective_permissions(
    groups: list[str], mapping: dict[str, frozenset[str]]
) -> set[str]:
    """Union the permission sets of all recognised groups the token carries."""
    perms: set[str] = set()
    for g in groups:
        perms |= mapping.get(g, frozenset())
    return perms


# --------------------------------------------------------------------------- #
# JWT verification (RS256, pinned) + audience / token_use checks
# --------------------------------------------------------------------------- #
def _default_jwks_uri(issuer: str) -> str:
    return issuer.rstrip("/") + "/.well-known/jwks.json"


def _decode_and_verify(token: str, cfg, issuer: str) -> dict:
    """Verify signature (RS256 only), issuer, exp/nbf, then audience + token_use.

    Raises (via ``abort``) 401 on any failure. Never logs the token."""
    import jwt  # lazy: keeps the import optional when auth is off

    jwks_uri = cfg.get("COGNITO_JWKS_URI") or _default_jwks_uri(issuer)
    ttl = cfg.get("JWKS_CACHE_TTL", 3600)
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        abort(401, message="Malformed authentication token.")
    kid = header.get("kid")
    if not kid:
        abort(401, message="Authentication token missing key id.")

    min_refresh = cfg.get("JWKS_MIN_REFRESH_INTERVAL", 30)
    public_key = _get_jwks_cache(jwks_uri, ttl, min_refresh).public_key(kid)
    if public_key is None:
        abort(401, message="Unknown token signing key.")

    try:
        claims = jwt.decode(
            token,
            key=public_key,
            algorithms=["RS256"],  # pin RS256: rejects alg=none / HS confusion
            issuer=issuer,
            leeway=cfg.get("AUTH_LEEWAY", 0),
            options={"verify_aud": False, "require": ["exp", "iat"]},
        )
    except jwt.PyJWTError:
        abort(401, message="Invalid or expired authentication token.")

    _check_audience(claims, cfg)
    _check_token_use(claims, cfg)
    return claims


def _check_audience(claims: dict, cfg) -> None:
    allowed = cfg.get("COGNITO_AUDIENCE") or []
    if not allowed:
        return
    candidates: set[str] = set()
    aud = claims.get("aud")
    if isinstance(aud, str):
        candidates.add(aud)
    elif isinstance(aud, (list, tuple)):
        candidates.update(str(a) for a in aud)
    if claims.get("client_id"):
        candidates.add(str(claims["client_id"]))
    if candidates.isdisjoint(allowed):
        abort(401, message="Token audience is not allowed.")


def _check_token_use(claims: dict, cfg) -> None:
    expected = cfg.get("COGNITO_TOKEN_USE")
    if not expected:
        return
    if claims.get("token_use") != expected:
        abort(401, message="Unexpected token_use claim.")


# --------------------------------------------------------------------------- #
# Cached JWKS (TTL + refresh-on-unknown-kid). Keyed by URI so distinct app
# configs (and tests) keep independent caches; a hot cache serves requests
# without any outbound fetch (guards against a JWKS-fetch DoS).
# --------------------------------------------------------------------------- #
def _http_get_json(uri: str) -> dict:
    import json
    import urllib.request

    req = urllib.request.Request(uri, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 (https URI)
        return json.loads(resp.read().decode("utf-8"))


class _JWKSCache:
    def __init__(self, uri: str, ttl: float, min_refresh: float = 30.0) -> None:
        self.uri = uri
        self.ttl = ttl
        # Minimum seconds between refetches driven by an *unknown kid* (as
        # opposed to TTL expiry). Bounds a "flood of bogus kids" into at most
        # one outbound JWKS fetch per interval, so a caller cannot amplify
        # unauthenticated requests into a JWKS-endpoint DoS. Key rotation is
        # still picked up within this window (and immediately on TTL expiry).
        self.min_refresh = min_refresh
        self._keys: dict[str, dict] = {}
        self._fetched = 0.0
        self._last_attempt = 0.0
        self._lock = threading.Lock()

    def _load(self) -> None:
        data = _http_get_json(self.uri)
        self._keys = {
            jwk["kid"]: jwk for jwk in data.get("keys", []) if jwk.get("kid")
        }
        self._fetched = time.monotonic()

    def public_key(self, kid: str):
        import jwt

        with self._lock:
            now = time.monotonic()
            cold = not self._keys
            expired = (now - self._fetched) > self.ttl
            unknown_kid = kid not in self._keys
            cooldown_ok = (now - self._last_attempt) >= self.min_refresh
            # Always (re)load when cold or past TTL; for an unknown kid on an
            # otherwise-fresh cache, only refetch if the cooldown has elapsed.
            if cold or expired or (unknown_kid and cooldown_ok):
                self._last_attempt = now
                try:
                    self._load()
                except Exception:  # keep serving stale keys on a fetch blip
                    pass
            jwk = self._keys.get(kid)
            if jwk is None:
                return None
            return jwt.PyJWK.from_dict(jwk).key


_JWKS_CACHES: dict[str, _JWKSCache] = {}
_JWKS_CACHES_LOCK = threading.Lock()


def _get_jwks_cache(uri: str, ttl: float, min_refresh: float = 30.0) -> _JWKSCache:
    with _JWKS_CACHES_LOCK:
        cache = _JWKS_CACHES.get(uri)
        if cache is None or cache.ttl != ttl or cache.min_refresh != min_refresh:
            cache = _JWKSCache(uri, ttl, min_refresh)
            _JWKS_CACHES[uri] = cache
        return cache


def _reset_jwks_cache() -> None:
    """Test hook: drop all cached JWKS."""
    with _JWKS_CACHES_LOCK:
        _JWKS_CACHES.clear()


def current_identity() -> dict | None:
    """Return the verified caller's ``{"sub", "username"}`` from the JWT, or None.

    Populated by ``_require_cognito_jwt`` from the *verified* access token only.
    ``None`` when Cognito auth is off (the local-only default) — callers that use
    this for a self-action guardrail therefore no-op safely in local dev, where
    the admin endpoints 501 anyway (no pool configured)."""
    claims = getattr(g, "cognito_claims", None)
    if not claims:
        return None
    return {"sub": claims.get("sub"), "username": claims.get("username")}


def caller_is_global_admin() -> bool:
    """True when the VERIFIED caller carries the global admin (spec-admins) group.

    Reads ONLY the verified access token (``g.cognito_claims``) — never a request
    body/header. False when Cognito auth is off (no verified claims) or the caller
    is not a platform super-admin. Used by the ISO-4 per-project enforcement to
    let a platform admin bypass project membership."""
    claims = getattr(g, "cognito_claims", None)
    if not claims:
        return False
    cfg = current_app.config
    if _token_is_client(claims, cfg):
        return False  # ACCESS-5: a client token is never an admin
    admin_group = cfg.get("AUTH_GROUP_ADMIN", "spec-admins")
    return admin_group in _token_groups(claims, cfg)


def human_group(cfg) -> str:
    """The configured human-marker group name (``AUTH_GROUP_HUMAN``)."""
    return (cfg.get("AUTH_GROUP_HUMAN") or "").strip() or "spec-humans"


def caller_is_human() -> bool:
    """True only when the caller is positively marked HUMAN (53e2f746).

    The marker is membership of ``AUTH_GROUP_HUMAN`` (default ``spec-humans``) in
    the VERIFIED access token's ``cognito:groups`` — never a request body, header,
    or the e-mail suffix (user-writable). Per auth mode:

    - **Cognito JWT** (``COGNITO_ISSUER`` set): the group test above. No verified
      claims on ``g`` (``require_api_key`` not yet run, or the call failed) =>
      False — fail closed.
    - **Static ``API_KEYS``** (issuer unset, keys set): **False**. A shared key
      carries no identity, so nothing can prove a human is calling.
    - **Fully open** (neither set — the local-only dev default): **True**. Open
      mode already grants every permission, admin included, to any caller, so
      treating the caller as human widens nothing; it lets local dev exercise
      human-only paths.

    Fails closed on a misconfiguration: if ``AUTH_GROUP_HUMAN`` names one of the
    permission groups (admin/write/read), every reader/writer would read as human,
    so the marker is ignored and this returns False under JWT auth."""
    cfg = current_app.config
    if cfg.get("COGNITO_ISSUER"):
        claims = getattr(g, "cognito_claims", None)
        if not claims:
            return False
        marker = human_group(cfg)
        if marker in _group_permissions(cfg):
            current_app.logger.error(
                "AUTH_GROUP_HUMAN=%r collides with a permission group; "
                "caller_is_human() fails closed", marker,
            )
            return False
        return marker in _token_groups(claims, cfg)
    if cfg.get("API_KEYS"):
        return False
    return True


#: Default Cognito group a CLIENT principal will carry (``BOARDS_DEEPDIVE.md``
#: §6.2), overridable with ``AUTH_GROUP_CLIENT``. ACCESS-5: a token carrying it
#: is confined to ``CLIENT_ALLOWED_ENDPOINTS`` (everything else 404s).
CLIENT_GROUP = "spec-clients"


def client_group(cfg) -> str:
    """The configured client-marker group name (``AUTH_GROUP_CLIENT``)."""
    return (cfg.get("AUTH_GROUP_CLIENT") or "").strip() or CLIENT_GROUP


def caller_is_client() -> bool:
    """True when the VERIFIED caller is a client-role principal (STATUSLOG-9).

    The redaction hook for client-facing reads: a serializer that must never
    reach a client (e.g. status-history ``actor_sub``/``actor_label``) switches
    to its client allow-list schema when this is true. Read from the verified
    token's ``cognito:groups`` only (``AUTH_GROUP_CLIENT``, default
    ``CLIENT_GROUP``), never a body or header. If it names a permission group,
    every reader is redacted: that misconfiguration fails closed.
    A token carrying the client group is a client even if it ALSO carries a
    permission group (redact on doubt). Under Cognito with no verified claims on
    ``g`` this answers True (fail closed: redact). Static ``API_KEYS`` and open
    local mode have no client principals: False.

    ACCESS-5 keeps the test on the group (not on ``client_members``): the group
    is what confines the token (``_confine_client``), so a client with no link
    yet is still a client. Every client-facing redaction rests on this one
    predicate: directly (status history) or through ``client_read_scope``,
    which is non-None only when this is true (ACCESS-7 keys the client
    serializers on the scope)."""
    cfg = current_app.config
    if cfg.get("COGNITO_ISSUER"):
        claims = getattr(g, "cognito_claims", None)
        if not claims:
            return True
        return client_group(cfg) in _token_groups(claims, cfg)
    return False


# --------------------------------------------------------------------------- #
# ACCESS-5: client principals and their confinement (BOARDS_DEEPDIVE §6.2, H2)
# --------------------------------------------------------------------------- #
#: The ONLY ``(endpoint, method)`` pairs a client-group token may reach. Every
#: other route -- including any route added later -- answers a client exactly
#: as an unknown URL does (404), whatever memberships or other groups the
#: token carries. HEAD is checked as GET. Fail closed: a portal route
#: (PORTAL-2) must be added here explicitly, and only after its serializer is a
#: client allow-list (ACCESS-7) and its reads are client-scoped (ACCESS-6).
#: Deliberately NOT here: ``clients.ProjectClients`` (``GET
#: /projects/{slug}/clients`` lists every client on a project: CLIENT-3).
#: PORTAL-2: the client portal (``app/blueprints/portal.py``, ``/api/v1/portal``)
#: is the ONLY project data a client reaches. Each entry is pinned by
#: ``scoped_reads.SCOPE_TESTED_ENDPOINTS`` (reads) or
#: ``scoped_reads.CLIENT_WRITE_ENDPOINTS`` (the two writes).
PORTAL_CLIENT_ENDPOINTS = frozenset({
    ("portal.PortalProjects", "GET"),
    ("portal.PortalProject", "GET"),
    ("portal.PortalTasks", "GET"),
    ("portal.PortalEpics", "GET"),
    ("portal.PortalTask", "GET"),
    ("portal.PortalTaskRelations", "GET"),
    ("portal.PortalTaskStatusHistory", "GET"),
    ("portal.PortalTaskComments", "POST"),
    ("portal.PortalTaskApprovals", "POST"),
    ("portal.PortalTaskApprovals", "GET"),
    ("portal.PortalBilling", "GET"),  # PORTAL-3
})

CLIENT_ALLOWED_ENDPOINTS = frozenset({
    ("health.healthz", "GET"),
    ("health.readyz", "GET"),
    ("api-docs.openapi_json", "GET"),
}) | PORTAL_CLIENT_ENDPOINTS


def _client_not_found() -> NoReturn:
    """The client confinement denial: byte-identical to an unknown URL's 404
    (flask-smorest's ``{"code": 404, "status": "Not Found"}``), so it reveals
    neither that the route exists nor anything about the resource named."""
    abort(404)


def _token_is_client(claims: dict, cfg) -> bool:
    return client_group(cfg) in _token_groups(claims, cfg)


def _confine_client(claims: dict, cfg, *, throttle: bool = True) -> None:
    """404 a VERIFIED client-group token on any route off the allow-list.

    ``throttle``: apply the per-principal throttle before the 404, so a confined
    client is rate-limited like any caller (the route-level path has already
    throttled and passes False). Each denial logs one WARN line with the
    endpoint and method only (never the token or the sub): a user who sees 404
    everywhere is most likely in the client group by mistake, and group changes
    apply only when their access token is refreshed."""
    if not _token_is_client(claims, cfg):
        return
    method = request.method.upper()
    if method == "HEAD":
        method = "GET"
    if (request.endpoint, method) not in CLIENT_ALLOWED_ENDPOINTS:
        if throttle:
            _enforce_principal_throttle(cfg, claims)
        current_app.logger.warning(
            "client_confined endpoint=%s method=%s", request.endpoint, method)
        _client_not_found()


def _hook_verified(token: str):
    """The claims ``client_confinement_hook`` verified for THIS token in THIS
    request, or None if it did not run. If its verification failed, re-raise
    that same failure, so a token the hook could not verify is never verified
    differently later in the request (that would let a client reach body
    parsing before the backstop confines it)."""
    cached = getattr(g, "_hook_auth", None)
    if cached is None or cached[0] != token:
        return None
    if isinstance(cached[1], Exception):
        raise cached[1]
    return cached[1]


def client_confinement_hook() -> None:
    """App-level ``before_request`` (registered in ``create_app`` before every
    blueprint): confine a client token BEFORE routing errors, blueprint hooks or
    request-body parsing can answer differently (405, 422, a blueprint's own
    404 body), so a client sees one uniform 404 off the allow-list.

    Only under Cognito, and only for a token whose signature verifies: groups
    are read from VERIFIED claims, never an unverified payload or a header. A
    token that does not verify is left to the route's own auth (401), or to a
    public route, exactly as before. The outcome (claims, or the failure) is
    kept on ``g._hook_auth`` only, never ``g.cognito_claims``, so a public route
    still sees no identity; the route's own ``require_api_key`` reuses it rather
    than verifying twice, and re-applies ``_confine_client``."""
    from werkzeug.exceptions import HTTPException

    cfg = current_app.config
    issuer = cfg.get("COGNITO_ISSUER")
    if not issuer:
        return
    token = _bearer_token()
    if not token:
        return
    try:
        claims = _decode_and_verify(token, cfg, issuer)
    except HTTPException as exc:
        g._hook_auth = (token, exc)
        return
    g._hook_auth = (token, claims)
    _confine_client(claims, cfg)


def caller_client_member():
    """The VERIFIED client caller's ``client_members`` link, or None.

    None unless Cognito is on, the verified token carries the client group and
    has a ``sub``, and that sub is linked. Never read from a body or header."""
    cfg = current_app.config
    if not cfg.get("COGNITO_ISSUER"):
        return None
    claims = getattr(g, "cognito_claims", None)
    if not claims or not _token_is_client(claims, cfg):
        return None
    sub = claims.get("sub")
    if not sub:
        return None
    return current_app.storage.get_client_member(sub)


#: ACCESS-6: per-request ``{slug: client public_id}`` the client gate verified.
_CLIENT_SCOPE_ENV = "spec.client_scope"


def _client_project_scope(slug: str) -> str | None:
    """The client ``public_id`` through which the VERIFIED client caller sees
    project ``slug``, or None when it may not see it (see
    ``client_can_see_project``, which is this predicate as a bool)."""
    link = caller_client_member()
    if link is None:
        return None
    try:
        client = current_app.storage.get_client(link.client_id)
    except _StorageNotFound:
        return None
    if client.archived_at is not None:
        return None
    if not current_app.storage.client_attached(slug, link.client_id):
        return None
    return link.client_id


def client_can_see_project(slug: str) -> bool:
    """True iff the VERIFIED client caller may see project ``slug`` (H2).

    Visibility comes ONLY from the caller's ``client_members`` link plus a
    CURRENT attachment of that client to the project, re-read on every call
    (never cached, never from a membership). Fails closed: not a client, no
    verified sub, no link, an unknown or ARCHIVED client (CLIENT-3: a user of an
    archived client loses portal access), or no attachment -> False. May raise
    ``BackendUnavailable`` (503); never catch it to decide visibility."""
    return _client_project_scope(slug) is not None


def _require_client_project(slug: str, perm: str) -> None:
    """The project gate for a client caller (reached only on an allow-listed
    route). Clients read; they never write or administer through a project
    gate. Every denial is the missing-project 404, so a client cannot tell a
    project it may not see from one that does not exist.

    ACCESS-6: on success the client id the gate verified is kept on ``g`` for
    THIS project, so ``client_read_scope`` confines the reads that follow to
    exactly the client the gate checked (no second, racing link read). It is
    kept per REQUEST (``request.environ``, keyed by slug), never on ``g``, which
    an outer app context shares across requests (see ``project_money_visible``);
    a failed gate clears that slug's entry."""
    scopes = request.environ.setdefault(_CLIENT_SCOPE_ENV, {})
    scopes.pop(slug, None)
    scope = _client_project_scope(slug) if perm == _PERM_READ else None
    if scope is None:
        # 257ba424: endpoint only -- never the sub, the client or the slug.
        logging.getLogger(__name__).info(
            "client_scope_denied endpoint=%s method=%s", request.endpoint, request.method)
        raise _StorageNotFound(f"Project '{slug}' not found.")
    scopes[slug] = scope


def verified_client_scopes() -> dict:
    """257ba424: ``{slug: client public id}`` the client project gate verified in
    THIS request (empty for every non-client caller)."""
    return dict(request.environ.get(_CLIENT_SCOPE_ENV) or {})


def client_read_scope(slug: str) -> str | None:
    """ACCESS-6: the client every read of project ``slug`` must be confined to,
    or None for a caller who is not a client (staff, agents, static keys, open
    local mode: unconfined, exactly as before).

    Routes do not call this themselves: they use
    ``app.scoped_reads.scoped_reads(slug)``, which runs the gate, calls this and
    passes the result as ``client_scope=`` to every read (257ba424). A client caller gets the client id
    that gate verified (link + live, unarchived client + current attachment);
    the storage layer then returns only rows whose EFFECTIVE client equals it.
    It is the server's own value, never a request parameter: ``?client=`` is a
    reader-chosen filter (CLIENT-5) and is never confinement. Fails closed: a
    client caller with no verified scope for THIS project (the gate did not run,
    or ran for another slug) gets the missing-project 404."""
    if not caller_is_client():
        return None
    held = (request.environ.get(_CLIENT_SCOPE_ENV) or {}).get(slug)
    if not held:
        raise _StorageNotFound(f"Project '{slug}' not found.")
    return held


def require_client_task_ident(scope: str | None, ident: str) -> None:
    """ACCESS-7 (security P2-1): a client names a task by its ``public_id``
    only. Task keys are never shown to a client (``ClientTaskOut``), and a key
    accepted as an ident would let a client probe ``PREFIX-1..N`` and count the
    gaps between its own keys (other clients' tasks). So for a client scope any
    ident that is not a canonical lowercase uuid is the SAME missing-task
    NotFound the storage read raises for that ident, on both backends. No-op
    for every non-client caller (``scope`` None)."""
    if scope is None:
        return
    try:
        canonical = str(uuid.UUID(ident)) == ident
    except (ValueError, AttributeError, TypeError):
        canonical = False
    if not canonical:
        raise _StorageNotFound(f"Task '{ident}' not found.")


#: ACCESS-7: the one refusal for a non-human writing a client-visible note.
CLIENT_NOTE_NEEDS_HUMAN = ("Only a human may write a note clients can see "
                           "(visibility 'client').")


def require_client_note_writer(data) -> None:
    """ACCESS-7 (BOARDS_DEEPDIVE §6.5: agents comment ``internal`` only): a
    note with ``visibility: client`` needs ``caller_is_human()`` (the verified
    ``spec-humans`` marker under Cognito; true in open local mode; false with
    static ``API_KEYS``, which carry no identity). Anyone else gets 403 with
    ``CLIENT_NOTE_NEEDS_HUMAN``. Internal notes are unaffected. Clients never
    reach a note write at all (every write gate is their missing-project 404).

    For the STUDIO note routes only. A portal comment route (PORTAL-3) must not
    reuse it: it needs its own verified-client-principal gate that forces
    ``visibility: client`` and never takes ``author``/label text from the body."""
    if data.get("visibility") == "client" and not caller_is_human():
        raise _StorageNotPermitted(CLIENT_NOTE_NEEDS_HUMAN)


#: ACCESS-7 (security P2-2): task-list filters on a field a client is never
#: shown. A client sending one gets a 422 shaped like marshmallow's unknown-field
#: error, whatever the value, so it cannot use the filter as an oracle. It is a
#: DENIAL, not indistinguishable from an unknown parameter (those are ignored,
#: and a value failing validation gets the schema's own message): it reveals
#: only field names the public OpenAPI document already lists (257ba424 note).
CLIENT_DENIED_TASK_FILTERS = ("owner", "priority", "tag", "sprint")  # SPRINT-8: redacted


def reject_client_task_filters(scope: str | None, args) -> None:
    """422 ``Unknown field.`` for each ``CLIENT_DENIED_TASK_FILTERS`` key in
    ``args`` when the caller has a client ``scope``; no-op otherwise."""
    if scope is None:
        return
    bad = sorted(k for k in CLIENT_DENIED_TASK_FILTERS if k in args)
    if bad:
        abort(422, errors={"query": {k: ["Unknown field."] for k in bad}})


def require_project_perm(slug: str, perm: str) -> None:
    """Global capability gate + per-project authorization (ISO-4).

    ALWAYS applies the existing global group gate first — this call SUBSUMES
    ``require_api_key(required=perm)``, so the platform-wide Cognito-group check
    (spec-readers/writers/admins) still applies exactly as today (401 on a
    missing/invalid token, 403 when the token's groups do not grant ``perm``).

    THEN, only when ``PROJECT_ISOLATION_ENFORCED`` is on, additionally require the
    VERIFIED caller to be a member of ``slug`` whose role grants ``perm``
    (reader=>read, writer=>read+write, admin=>read+write+admin). A platform
    super-admin (global ``spec-admins``) bypasses membership. A denial hides
    project existence from non-members: a read (``perm="read"``) 404s — routed
    through the SAME storage ``NotFound`` path so it is byte-identical to a
    genuinely-missing project — and a write/admin denial 403s.

    Fails CLOSED: when enforcement is on and the caller's identity is
    absent/unverifiable (no verified ``sub``), access is denied (404/403 per
    ``perm``), never allowed — mirroring the self-guard in
    ``app/blueprints/admin.py``. When enforcement is OFF the membership branch is
    skipped entirely, so behaviour == ``require_api_key(required=perm)`` == today.

    The caller identity is read ONLY from the verified token, NEVER from a request
    body/header/param.

    ACCESS-5: a client-group token never passes on a membership or a global
    group (both would be a misconfiguration for a client). Its only way in is
    ``_require_client_project``: read, on a project its client is attached to."""
    cfg = current_app.config
    if cfg.get("COGNITO_ISSUER"):
        granted = _verify_cognito_caller(cfg, cfg["COGNITO_ISSUER"])
        if _token_is_client(g.cognito_claims, cfg):
            _require_client_project(slug, perm)
            return
        if perm not in granted:
            _abort_group_denied(perm)
    else:
        require_api_key(required=perm)

    if not current_app.config.get("PROJECT_ISOLATION_ENFORCED"):
        return  # dormant: identical to require_api_key(required=perm)

    # Platform super-admin bypasses per-project membership entirely.
    if caller_is_global_admin():
        return

    sub = (current_identity() or {}).get("sub")
    if not sub:
        _deny_project_access(slug, perm)  # fail closed: no verified identity

    membership = current_app.storage.get_membership(slug, sub)
    if membership is None or perm not in _ROLE_PERMISSIONS.get(membership.role, frozenset()):
        _deny_project_access(slug, perm)


def effective_project_permissions(membership) -> frozenset[str]:
    """The caller's effective permissions on a project, given their ``membership``.

    Call AFTER ``require_project_perm`` (it relies on the claims that stashes).
    Same rules as that gate: the verified token's global permission set (empty for
    a client token, as in ``_verify_cognito_caller``), intersected with the role's
    permissions when ``PROJECT_ISOLATION_ENFORCED`` is on and the caller is not a
    global admin. Route-specific extra gates are NOT reflected. Read-only."""
    cfg = current_app.config
    claims = getattr(g, "cognito_claims", None) or {}
    perms = _global_permissions(claims, cfg)
    if cfg.get("PROJECT_ISOLATION_ENFORCED") and not caller_is_global_admin():
        role = getattr(membership, "role", None)
        perms = perms & _ROLE_PERMISSIONS.get(role, frozenset())
    return perms


def _deny_project_access(slug: str, perm: str) -> NoReturn:
    """Deny a per-project access decision (ISO-4), hiding existence from non-members.

    Reads -> 404 raised via the storage ``NotFound`` path so the response is
    byte-identical to a genuinely-missing project (existence is not leaked);
    writes/admin -> 403."""
    if perm == _PERM_READ:
        raise _StorageNotFound(f"Project '{slug}' not found.")
    abort(403, message="You are not a member of this project.")


# --------------------------------------------------------------------------- #
# ACCESS-4: the billing permission and manager-scoped member management.
# --------------------------------------------------------------------------- #
def _auth_is_open(cfg) -> bool:
    """True only in the documented local-only mode: no Cognito and no API_KEYS.

    Every route is already open there and no principal exists to check."""
    return not cfg.get("COGNITO_ISSUER") and not (cfg.get("API_KEYS") or [])


def member_has_billing(membership) -> bool:
    """The single definition of "holds billing" for a membership record.

    Billing is held iff the member's role is ``manager`` OR it carries an explicit
    ``billing`` grant. Pure function of the stored membership. Global groups play
    no part (decision H1)."""
    if membership is None:
        return False
    return membership.role == ROLE_MANAGER or bool(getattr(membership, "billing", False))


def membership_grants(membership, perm: str) -> bool:
    """True iff a stored membership's role grants ``perm`` on its project.

    Pure function of the membership record (no token, no global group). ACCESS-8
    uses it to re-check, at approval, that an invite's sender still holds the
    standing that let them send it."""
    if membership is None:
        return False
    return perm in _ROLE_PERMISSIONS.get(membership.role, frozenset())


def _caller_membership(slug: str):
    """The VERIFIED caller's membership of ``slug``, or None.

    None when there is no verified ``sub``, the caller is not a member, or the
    project does not exist. A missing project and a non-member are
    indistinguishable here on purpose, so callers cannot build an existence
    oracle from it."""
    sub = (current_identity() or {}).get("sub")
    if not sub:
        return None
    try:
        return current_app.storage.get_membership(slug, sub)
    except _StorageNotFound:
        return None


def caller_has_project_billing(slug: str, perm: str = _PERM_READ) -> bool:
    """True iff the caller may see or touch money on project ``slug``.

    This is the non-aborting predicate for serializers and exports that must drop
    amount, rate or per-person-duration fields instead of failing the request.
    ``require_project_billing`` is the route gate built on it.

    Rules, all fail-closed:
      * the caller must be HUMAN (``caller_is_human``: the ``spec-humans``
        marker in the VERIFIED token, 53e2f746). Checked first, before any
        membership read, so no membership grant, whoever made it, lets an
        agent hold billing (decision of 2026-11-19, task 7dd9ba19);
      * the caller must NOT be a client (``caller_is_client``, ACCESS-5): clients
        are humans but hold no billing (H3: they see nothing by default);
      * a membership of ``slug`` whose role grants ``perm`` AND that holds
        billing (``member_has_billing``);
      * the verified token's global groups must still grant ``perm``;
      * global ``spec-admins`` grants NOTHING here: no bypass (decision H1);
      * no verified identity (API_KEYS mode, a missing token) -> False.
    The one exception is the local-only open mode (no Cognito, no API_KEYS),
    where every route is open, there is no principal, and ``caller_is_human``
    is True: True.

    May raise ``BackendUnavailable`` (503). Never catch it to decide visibility:
    a swallowed storage error must not grant, nor silently strip fields."""
    cfg = current_app.config
    if not caller_is_human():
        return False
    if caller_is_client():
        return False  # ACCESS-5 / H3: a client holds no billing, human or not
    if _auth_is_open(cfg):
        return True
    claims = getattr(g, "cognito_claims", None)
    if not claims:
        return False
    granted = _effective_permissions(_token_groups(claims, cfg), _group_permissions(cfg))
    if perm not in granted:
        return False
    membership = _caller_membership(slug)
    if membership is None:
        return False
    if perm not in _ROLE_PERMISSIONS.get(membership.role, frozenset()):
        return False
    return member_has_billing(membership)


#: Default Cognito group of the positive AGENT marker (9e76b046), overridable
#: with ``AUTH_GROUP_AGENT``. Grants no permission.
AGENT_GROUP = "spec-agents"
#: The 403 for a verified writer whose token lacks the agent marker while
#: ``AUTH_REQUIRE_AGENT_GROUP`` is on. Groups are read from the access token, so
#: a token minted before the caller was added carries none until it is renewed.
AGENT_MARKER_MISSING_MSG = (
    "This token does not carry the agent marker group. If you are an agent, "
    "re-authenticate: a new token carries your current groups.")


def agent_group(cfg) -> str:
    """The configured agent-marker group name (``AUTH_GROUP_AGENT``)."""
    return (cfg.get("AUTH_GROUP_AGENT") or "").strip() or AGENT_GROUP


def _agent_marker_collides(cfg) -> bool:
    """The agent marker names a permission, human or client group: it would
    mark every such caller an agent, so it is ignored (fail closed)."""
    return agent_group(cfg) in (set(_group_permissions(cfg))
                                | {human_group(cfg), client_group(cfg)})


def require_agent_writer(slug: str) -> str:
    """TELEM-2: the ONE writer gate of agent-run telemetry (``caller_is_agent``;
    DECISIONS.md, TELEM-1 "Who writes"). Returns the run owner: the VERIFIED
    token's ``sub``, never a body field. In this order:

    1. auth-open local mode (no Cognito, no API_KEYS): allowed, owner ``local``;
    2. ``require_project_perm(slug, "write")`` (its 401/403/404; a client token
       already got the confinement 404, no ``agent-runs`` route being allowed);
    3. shared ``API_KEYS`` mode (issuer unset, keys set): 403 even with a valid
       key -- no per-principal identity to own a run;
    4. a ``spec-humans`` caller: 403;
    5. 9e76b046 (decision 2026-11-21), the POSITIVE marker: a caller whose
       verified groups carry ``AUTH_GROUP_AGENT`` (default ``spec-agents``) is
       an agent. One that does not is refused (403) when
       ``AUTH_REQUIRE_AGENT_GROUP`` is on. While it is off (the rollout window:
       the group may not exist yet, or not be backfilled), the TELEM-2 negative
       rule still applies -- neither human nor client is an agent -- and a
       WARNING is logged for each such write, so the operator can see who is
       still unmarked before switching it on. A misconfigured marker (it names
       a permission, human or client group) is a 403 whatever the switch.

    Keep the rule in this one function."""
    from .storage.agent_runs import LOCAL_OWNER
    cfg = current_app.config
    if _auth_is_open(cfg):
        return LOCAL_OWNER
    require_project_perm(slug, _PERM_WRITE)
    if not cfg.get("COGNITO_ISSUER"):
        abort(403, message="Agent-run telemetry needs a per-principal Cognito identity.")
    if caller_is_human():
        abort(403, message="Only agents write agent-run telemetry.")
    if caller_is_client():  # unreachable: confinement 404s first. Fail closed.
        _client_not_found()
    sub = (current_identity() or {}).get("sub")
    if not sub:
        abort(401, message="Missing verified identity.")
    marker = agent_group(cfg)
    if _agent_marker_collides(cfg):
        current_app.logger.error(
            "AUTH_GROUP_AGENT=%r collides with a permission, human or client group; "
            "agent-run writes fail closed", marker)
        abort(403, message="Only agents write agent-run telemetry.")
    claims = getattr(g, "cognito_claims", None) or {}
    if marker not in _token_groups(claims, cfg):
        if cfg.get("AUTH_REQUIRE_AGENT_GROUP"):
            # Its own message (reliability F4): an agent whose token predates
            # the backfill can tell "re-authenticate" from "not an agent".
            abort(403, message=AGENT_MARKER_MISSING_MSG)
        # The sub is truncated: enough to find the identity, not the whole id.
        current_app.logger.warning(json.dumps({
            "agent_marker": "fallback", "group": marker,
            "sub_prefix": str(sub)[:8], "project": slug}, sort_keys=True))
    return str(sub)


#: CCPLUGIN-12: the fixed 403 of an agent (or a shared API key) on a run READ.
RUN_READ_HUMANS_ONLY = ("Agent-run reads are for people on the project. An agent reads "
                        "its own run with GET .../agent-runs/{run_id}/ack.")


def require_run_reader(slug: str) -> None:
    """CCPLUGIN-12/13 (H-P3): the ONE gate of the agent-run list, detail and
    summary. In this order:

    1. auth-open local mode: allowed;
    2. ``require_project_perm(slug, "read")`` (401/403, the non-member 404; a
       client token already got the confinement 404: no ``agent-runs`` route
       is on ``CLIENT_ALLOWED_ENDPOINTS``);
    3. a client (unreachable after 2; fail closed): the confinement 404;
    4. not a verified HUMAN (an agent, shared ``API_KEYS`` mode): 403. Agents
       read only their own run's ``{seq, status}`` (``.../ack``, gated by
       ``require_agent_writer``), never others' runs (§7.4).

    What a reader sees inside is the ``money_field`` strip: tokens, cost and
    prompt data only with billing on ``slug`` (``response_may_carry_money``)."""
    cfg = current_app.config
    if _auth_is_open(cfg):
        return
    require_project_perm(slug, _PERM_READ)
    if caller_is_client():
        _client_not_found()
    if not caller_is_human():
        abort(403, message=RUN_READ_HUMANS_ONLY)


def require_project_billing(slug: str, perm: str = _PERM_READ) -> None:
    """Route gate for every money, rate and time-entry route (ACCESS-4/ACCESS-11).

    Call it INSTEAD of ``require_project_perm``. It runs the same global group
    gate first (401/403 exactly as ``require_api_key(required=perm)``), then
    requires ``caller_has_project_billing(slug, perm)``. A membership that holds
    billing is a membership, so it also covers per-project isolation. The global
    admin bypass does NOT apply, and a caller without the ``spec-humans`` marker
    (an agent) is denied whatever its membership says (7dd9ba19).

    A denial is a 404 raised through the storage ``NotFound`` path. That body is
    byte-identical to a genuinely missing project for reads AND writes, so a
    caller without billing cannot tell whether the project, or its money,
    exists."""
    require_api_key(required=perm)
    if not caller_has_project_billing(slug, perm):
        raise _StorageNotFound(f"Project '{slug}' not found.")


#: Request-environ counter set by ``money_withheld``; non-zero forces the strip.
_MONEY_WITHHELD_ENV = "spec.money_withheld"


@contextmanager
def money_withheld():
    """Inside this block, every ``money_field`` is stripped, whoever the caller is
    (b25d80dc).

    For a dump that is STORED and later served to a caller other than the one
    whose billing was checked: an idempotency replay body is stored once and
    replayed verbatim, to any caller who sends the same key, and after the
    original caller may have lost billing (``app/idempotency.py:
    withhold_money``). Nestable. Outside a request it changes nothing:
    ``response_may_carry_money`` is already False there."""
    if not has_request_context():
        yield
        return
    env = request.environ
    prev = env.get(_MONEY_WITHHELD_ENV, 0)
    env[_MONEY_WITHHELD_ENV] = prev + 1
    try:
        yield
    finally:
        env[_MONEY_WITHHELD_ENV] = prev


def response_may_carry_money() -> bool:
    """True iff the CURRENT response may include money-marked fields (4410e910).

    The decision behind ``schemas.BillingGatedSchema``: a field marked with
    ``schemas.money_field`` is dumped only when this is True. It is
    ``caller_has_project_billing`` on the URL's ``<slug>``, computed once per
    request and cached on the request. Fail-closed: False outside a request context
    (a CLI or script dump), inside ``money_withheld``, and on a route with no ``<slug>`` (no project, so
    nobody can hold billing for it) unless that route declared the projects its
    response aggregates (``declare_money_projects``, BILLING-5: then billing on
    EVERY declared project is required). The decision is about the URL's project:
    a route that dumps another project's rows must not rely on the marker.

    May raise ``BackendUnavailable`` (503), as ``caller_has_project_billing``
    does. It is never caught here: a storage error must neither grant nor
    silently strip."""
    if not has_request_context():
        return False
    if request.environ.get(_MONEY_WITHHELD_ENV):
        return False
    view_args = request.view_args or {}
    if "slug" not in view_args:
        # BILLING-5: a slug-less route may carry money only for the projects it
        # declared (``declare_money_projects``), and only while the caller holds
        # billing on EVERY one of them. Nothing declared: strip (fail closed).
        declared = request.environ.get(_MONEY_PROJECTS_ENV)
        return bool(declared) and all(project_money_visible(s) for s in declared)
    slug = view_args.get("slug")
    if not isinstance(slug, str) or not slug:
        return False
    return project_money_visible(slug)


def project_money_visible(slug: str) -> bool:
    """``caller_has_project_billing(slug)`` (read), cached once per request.

    The one cache behind ``response_may_carry_money``, so a view that decides
    what to compute with it and the dump-time strip can never disagree. False
    outside a request. May raise ``BackendUnavailable`` (503)."""
    if not has_request_context():
        return False
    # Cached on the REQUEST (its WSGI environ), not on ``g``: ``g`` belongs to the
    # app context, which an outer ``app.app_context()`` shares across requests,
    # so a ``g`` cache could hand one caller's answer to the next.
    cache = request.environ.setdefault("spec.money_visible", {})
    if slug not in cache:
        cache[slug] = caller_has_project_billing(slug)
    return cache[slug]


#: Request-environ key set by ``declare_money_projects`` (BILLING-5). Not
#: reachable from a request header: WSGI puts headers under ``HTTP_*`` keys.
_MONEY_PROJECTS_ENV = "spec.money_projects"


def declare_money_projects(slugs) -> bool:
    """Declare the projects a SLUG-LESS response aggregates money from (BILLING-5,
    the cross-project report). Returns the verdict ``response_may_carry_money``
    then gives: True iff ``slugs`` is non-empty and the caller holds billing on
    EVERY one (each checked here, through the same per-request cache). Ignored
    on a route with a ``<slug>`` (the URL's project decides there). It never
    widens what a caller may see: a slug-less route that also dumps rows of a
    project it did not declare must not rely on the marker for them."""
    if not has_request_context():
        return False
    declared = tuple(dict.fromkeys(s for s in slugs if isinstance(s, str) and s))
    request.environ[_MONEY_PROJECTS_ENV] = declared
    return bool(declared) and all(project_money_visible(s) for s in declared)


def client_change_allowed(slug: str, data, keys: tuple = ("client_id",)) -> bool:
    """CLIENT-4 / cb325a28: may this write change a task's EFFECTIVE client?

    Human decision 2026-11-20: gate the EFFECT, not the field. Any write that
    would change a task's effective client (an override on the task, its epic or
    the project, or moving the task to another epic) needs billing on the project
    (``caller_has_project_billing(slug, "write")``: no global-admin bypass, so
    agents, ``API_KEYS`` callers and bare global admins have none). A write that
    leaves it unchanged needs only write. Storage decides "would change" inside
    its transaction (it sees the state being written) and refuses with
    ``NotPermitted(CL.CLIENT_CHANGE_NEEDS_BILLING)`` (403) when this is False.

    6f8752fc (human decision 2026-11-20) tightens it: a non-null ``client_id`` on
    a task or epic (create or PATCH) needs billing whatever its value, and so
    does creating a task whose effective client (``epic ?? project``) is not the
    project's own; task create therefore passes ``("client_id", "epic_key")``.
    90788b5e (human decision 2026-11-21) closes the rest: ``client_id: null``
    over an EXISTING task or epic override needs billing too, whatever its
    effect; ``null`` where there is no override is a no-op and needs write.

    Returns True without a membership read when the body carries none of
    ``keys``: such a write cannot change an effective client."""
    if not any(k in data for k in keys):
        return True
    return caller_has_project_billing(slug, _PERM_WRITE)


# --------------------------------------------------------------------------- #
# ACCESS-11: the money guard is STRUCTURAL, so a new route cannot forget it.
#
# Every route whose URL carries a word in ``MONEY_PATH_SEGMENTS`` must be guarded,
# either by registering its whole blueprint with ``guard_money_blueprint`` (the
# preferred form for the TIME/BILLING/PORTAL blueprints) or by decorating each
# view method with ``money_route``. ``tests/test_money_isolation.py`` walks the
# app's URL map and fails on any money-segment route that is neither, so the
# omission is a red test rather than a silent leak. Both forms call
# ``require_project_billing`` and nothing else: no admin bypass, and the denial
# is the byte-identical missing-project 404.
# --------------------------------------------------------------------------- #
#: Words that mark a route as money, rate, time-entry, report or portal-billing
#: data. ``is_money_rule`` splits every STATIC segment of a URL rule (and the
#: options of an ``<any(...)>`` converter) into lowercase word tokens, on
#: ``-``/``_``/``.`` and camelCase boundaries, and matches each token here: so
#: ``time-entries``, ``time_entry``, ``billing-summary``, ``rate-cards`` and
#: ``TimeSheet`` all count. Add to this set, never remove, when a new money word
#: appears. The URL walk is a backstop, not the classification itself: the
#: blueprint registry in ``tests/test_money_isolation.py`` makes every new
#: blueprint declare money or not.
MONEY_PATH_SEGMENTS = frozenset({
    "amount", "amounts", "billable", "billing", "budget", "budgets", "cost",
    "costs", "estimate", "estimates", "expense", "expenses", "hour", "hours",
    "invoice", "invoices", "money", "payment", "payments", "portal", "price",
    "prices", "pricing", "rate", "rates", "report", "reports", "time",
    "timer", "timers", "timesheet", "timesheets", "worklog", "worklogs",
})

#: Attribute set on a guarded view method or a guarded blueprint.
_MONEY_GUARD_ATTR = "__money_guarded__"
#: Attribute on a guarded blueprint holding its guard hook (for the order check).
_MONEY_GUARD_HOOK_ATTR = "__money_guard_hook__"
_PERM_RANK = {_PERM_READ: 0, _PERM_WRITE: 1, _PERM_ADMIN: 2}


def _money_perm_for_method(method: str, perm: str | None = None) -> str:
    """Reads need ``read``; every other method needs ``write``.

    An explicit ``perm`` can only RAISE that requirement, never lower it, so
    ``money_route("read")`` on a POST still needs ``write``."""
    derived = _PERM_READ if method in ("GET", "HEAD") else _PERM_WRITE
    if perm is None:
        return derived
    if perm not in _PERM_RANK:
        raise ValueError(f"unknown permission {perm!r}")
    return max(perm, derived, key=_PERM_RANK.__getitem__)


def _require_money_access(perm: str | None) -> None:
    """Gate the CURRENT request as a money request on its ``<slug>``.

    A route with no ``slug`` view arg is not project-scoped, so it cannot hold
    a billing membership: it fails closed with the same missing-project 404."""
    slug = (request.view_args or {}).get("slug")
    if not slug:
        raise _StorageNotFound("Project '' not found.")
    require_project_billing(slug, _money_perm_for_method(request.method, perm))


def money_route(perm: str | None = None):
    """Decorator for one money view method (ACCESS-11).

    Put it OUTERMOST (above ``@blp.arguments``/``@blp.response``) so the guard
    runs before body parsing: a caller without billing gets the 404 whatever it
    sends. ``perm`` defaults to ``read`` for GET/HEAD and ``write`` otherwise,
    and can only raise that (the same holds for ``guard_money_blueprint``); an
    unknown ``perm`` is a ``ValueError``. Money input schemas must keep
    marshmallow's default ``unknown=RAISE`` (or require a field): the URL-walk
    test's invalid body is what proves the decorator order, since
    ``functools.wraps`` would copy the marker up through a wrong order."""
    import functools

    if perm is not None and perm not in _PERM_RANK:
        raise ValueError(f"unknown permission {perm!r}")

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            _require_money_access(perm)
            return fn(*args, **kwargs)
        setattr(wrapper, _MONEY_GUARD_ATTR, True)
        return wrapper
    return deco


def guard_money_blueprint(blp, perm: str | None = None):
    """Guard EVERY route of ``blp`` as a money route (ACCESS-11). Returns ``blp``.

    Call it BEFORE the blueprint is registered and before any other
    ``before_request`` on it: the URL-walk test requires the guard to be the
    blueprint's FIRST hook, so nothing can answer or read the body ahead of it.
    A route added to the blueprint later is covered without anyone remembering
    to decorate it. Only Flask's AUTOMATIC ``OPTIONS`` answer (CORS preflight:
    an ``Allow`` header from the URL rule, no data, no token) passes through; a
    view-defined ``options`` handler is guarded like any other method.

    The guard checks billing on the URL's ``<slug>`` only. Every money route
    must still look its rows up scoped to that project, never by a bare id."""
    if perm is not None and perm not in _PERM_RANK:
        raise ValueError(f"unknown permission {perm!r}")

    def _guard():
        rule = request.url_rule
        if (request.method == "OPTIONS" and rule is not None
                and getattr(rule, "provide_automatic_options", False)):
            return None
        _require_money_access(perm)
        return None
    blp.before_request(_guard)
    setattr(blp, _MONEY_GUARD_ATTR, True)
    setattr(blp, _MONEY_GUARD_HOOK_ATTR, _guard)
    return blp


#: PORTAL-2: the CLIENT-PORTAL guard, the second audited alternative to the
#: money guard. ``portal`` is a money word (``MONEY_PATH_SEGMENTS``), so every
#: ``/api/v1/portal`` route is a money rule; it cannot sit behind
#: ``guard_money_blueprint`` because a client never holds billing. Instead its
#: blueprint is registered through ``guard_client_portal_blueprint``, whose
#: hook (the blueprint's FIRST ``before_request``) admits a VERIFIED
#: client-group token only: no Cognito (open mode, static ``API_KEYS``: no
#: client principals exist) and every non-client token (global admins, admin
#: agents, billing holders, managers) get the unknown-URL 404, byte-identical,
#: before any body is parsed. ``tests/test_money_isolation.py`` accepts this
#: guard only on the blueprints it lists by name and walks every rule.
_PORTAL_GUARD_ATTR = "__client_portal_guarded__"
_PORTAL_GUARD_HOOK_ATTR = "__client_portal_guard_hook__"


def guard_client_portal_blueprint(blp):
    """Admit a verified client token only on every route of ``blp``. Returns ``blp``.

    Call before registration and before any other hook. A missing or invalid
    token is the usual 401 (``_verify_cognito_caller``), which says nothing a
    public OpenAPI document does not; a verified NON-client token is
    ``_client_not_found`` (the unknown-URL 404). Only Flask's automatic
    ``OPTIONS`` passes through. Money in a portal response is still each
    route's own decision (H3: only a manager's per-client opt-in)."""
    def _guard():
        rule = request.url_rule
        if (request.method == "OPTIONS" and rule is not None
                and getattr(rule, "provide_automatic_options", False)):
            return None
        cfg = current_app.config
        issuer = cfg.get("COGNITO_ISSUER")
        if not issuer:
            _client_not_found()
        _verify_cognito_caller(cfg, issuer)
        if not _token_is_client(g.cognito_claims, cfg):
            _client_not_found()
        return None
    blp.before_request(_guard)
    setattr(blp, _PORTAL_GUARD_ATTR, True)
    setattr(blp, _PORTAL_GUARD_HOOK_ATTR, _guard)
    return blp


def is_client_portal_guarded(app, rule) -> bool:
    """True iff ``rule``'s blueprint was registered through
    ``guard_client_portal_blueprint`` and that guard is its FIRST hook."""
    bp_name = rule.endpoint.rpartition(".")[0]
    bp = app.blueprints.get(bp_name) if bp_name else None
    if bp is None or not getattr(bp, _PORTAL_GUARD_ATTR, False):
        return False
    hooks = app.before_request_funcs.get(bp_name) or []
    return bool(hooks) and hooks[0] is getattr(bp, _PORTAL_GUARD_HOOK_ATTR, None)


_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_SPLIT_RE = re.compile(r"[-_.]+")
_ANY_CONVERTER_RE = re.compile(r"^<any\((.*)\)(?::[^>]*)?>$")


_CONVERTER_RE = re.compile(r"<[^>]*>")


def _segment_tokens(seg: str) -> list[str]:
    """Lowercase word tokens of one URL rule segment.

    The options of an ``<any(a, b)>`` converter count as words; any other
    converter is dropped, including one embedded in a segment such as
    ``<cid>-billing`` or ``billing.<fmt>``."""
    m = _ANY_CONVERTER_RE.match(seg)
    if m:
        words = [w.strip().strip("'\"") for w in m.group(1).split(",")]
    else:
        words = [_CONVERTER_RE.sub("-", seg)]
    out: list[str] = []
    for w in words:
        out.extend(t for t in _TOKEN_SPLIT_RE.split(_CAMEL_RE.sub(r"\1-\2", w).lower()) if t)
    return out


def is_money_rule(rule) -> bool:
    """True iff a werkzeug URL ``rule`` has a word token in ``MONEY_PATH_SEGMENTS``."""
    return any(
        tok in MONEY_PATH_SEGMENTS
        for seg in rule.rule.strip("/").split("/")
        for tok in _segment_tokens(seg)
    )


def is_money_guarded(app, rule) -> bool:
    """True iff every method of ``rule`` passes the money guard.

    Either the rule's blueprint was registered via ``guard_money_blueprint`` and
    that guard is the blueprint's first ``before_request`` hook, or every
    method's view function (MethodView method, or a plain view function)
    carries the ``money_route`` marker. ``OPTIONS`` is exempt only when Flask
    answers it automatically."""
    bp_name = rule.endpoint.rpartition(".")[0]
    bp = app.blueprints.get(bp_name) if bp_name else None
    if bp is not None and getattr(bp, _MONEY_GUARD_ATTR, False):
        # Flask keys a nested blueprint's hooks by its DOTTED name (the
        # endpoint prefix), not ``bp.name``.
        hooks = app.before_request_funcs.get(bp_name) or []
        return bool(hooks) and hooks[0] is getattr(bp, _MONEY_GUARD_HOOK_ATTR, None)
    view = app.view_functions.get(rule.endpoint)
    if view is None:
        return False
    view_class = getattr(view, "view_class", None)
    if view_class is None:
        return bool(getattr(view, _MONEY_GUARD_ATTR, False))
    # HEAD dispatches to ``get`` and Flask answers OPTIONS itself, UNLESS the
    # view defines its own ``head``/``options``: then that method must be
    # guarded like any other.
    exempt = set()
    if not hasattr(view_class, "head"):
        exempt.add("HEAD")
    if getattr(rule, "provide_automatic_options", False) and not hasattr(view_class, "options"):
        exempt.add("OPTIONS")
    methods = (rule.methods or set()) - exempt
    return bool(methods) and all(
        getattr(getattr(view_class, m.lower(), None), _MONEY_GUARD_ATTR, False)
        for m in methods
    )


# --------------------------------------------------------------------------- #
# TIME-4: the OWN-TIME guard, the one audited alternative to the money guard.
#
# A person's OWN time is not someone else's money: staff start, stop and read
# their own timers and entries without billing (human decision of 2026-11-16,
# "My time"). Everyone else's entries still need billing, but that is a
# per-request choice the view makes (``caller_has_project_billing``), so these
# routes cannot sit behind the billing-only ``guard_money_blueprint``. This
# guard is their structural gate instead, and ``tests/test_money_isolation.py``
# accepts it only on blueprints it lists by name, with a behavioural walk of
# its own. It never grants anything the money guard would deny to a caller who
# is not acting on their own data:
#   * the global group gate first (401/403, ``require_api_key``);
#   * a VERIFIED sub, else 401: no body, header or ``API_KEYS`` identity, and
#     none in local open mode either (time needs a person to book it to);
#   * a HUMAN caller (``caller_is_human``), else the missing-project 404 on a
#     project route (oracle-safe, as the money guard) and 403 on a ``/me``
#     route (there is no project to hide). Agents never track time (H10);
#   * on a project route, a membership of ``<slug>`` whose role grants the
#     method's permission, else the missing-project 404, byte-identical, for
#     reads AND writes. No global-admin bypass and no ``PROJECT_ISOLATION_
#     ENFORCED`` dependence (decision H1), exactly as billing;
#   * the sub must be a canonical Cognito uuid, else 401.
# The view then serves the caller's OWN rows, or anyone's only after
# ``caller_has_project_billing``.
# --------------------------------------------------------------------------- #
_TIME_GUARD_ATTR = "__own_time_guarded__"
_TIME_GUARD_HOOK_ATTR = "__own_time_guard_hook__"
_NO_PERSON = ("Time tracking needs a signed-in person (a verified Cognito user); "
              "API keys and open mode carry no identity.")


#: cfd836f3: own-time endpoints whose global group gate is ``read`` although
#: they are a POST. ``POST /me/timer/stop`` only ever CLOSES the caller's own
#: running entry (never starts one, never touches anyone else's), so a person
#: moved to ``spec-readers`` is never left with a timer they cannot stop. The
#: human check and the verified sub below still apply in full.
_OWN_TIME_READ_GATE = frozenset({("timers.MyTimerStop", "POST")})


def _require_own_time_access() -> str:
    """Gate the current request as an own-time request. Returns the verified sub."""
    from .storage.errors import InvalidInput
    from .storage.timers import require_principal

    perm = _money_perm_for_method(request.method)
    if (request.endpoint, request.method) in _OWN_TIME_READ_GATE:
        perm = _PERM_READ
    require_api_key(required=perm)
    sub = (current_identity() or {}).get("sub")
    if not sub:
        abort(401, message=_NO_PERSON)
    slug = (request.view_args or {}).get("slug")
    if slug is None:
        if not caller_is_human():
            abort(403, message="Only a person tracks time; agents never do.")
    else:
        if not caller_is_human():
            raise _StorageNotFound(f"Project '{slug}' not found.")
        membership = _caller_membership(slug)
        if membership is None or perm not in _ROLE_PERMISSIONS.get(membership.role, frozenset()):
            raise _StorageNotFound(f"Project '{slug}' not found.")
    try:
        return require_principal(sub)
    except InvalidInput:
        abort(401, message=_NO_PERSON)


def caller_sees_project_without_membership() -> bool:
    """True iff the caller can read EVERY project regardless of membership:
    ``PROJECT_ISOLATION_ENFORCED`` off, or a global ``spec-admins`` caller (the
    ISO-4 bypass in ``require_project_perm``). The global group gate is the
    route's own job."""
    if not current_app.config.get("PROJECT_ISOLATION_ENFORCED"):
        return True
    return caller_is_global_admin()


def caller_can_see_project(slug: str) -> bool:
    """True iff the VERIFIED caller can read project ``slug`` at all: it sees
    every project (``caller_sees_project_without_membership``) or holds a
    membership of it (any role). cfd836f3: ``/me/timer``, ``/me/timer/stop`` and
    the ``409 timer_running`` show a running entry only in a project the caller
    can still see, so a removed person sees nothing of it, while a global admin
    or an isolation-off caller keeps seeing a timer TIME-5 auto-started for them
    in a project they are not a member of. May raise ``BackendUnavailable``
    (503): never swallow it into a grant."""
    if caller_sees_project_without_membership():
        return True
    return _caller_membership(slug) is not None


def own_time_sub() -> str:
    """The verified, canonical sub the own-time guard admitted for this request."""
    return g.own_time_sub


def guard_own_time_blueprint(blp):
    """Guard EVERY route of ``blp`` with the own-time gate (TIME-4). Returns ``blp``.

    Call it before the blueprint is registered and before any other
    ``before_request`` on it (the URL walk requires it to be the FIRST hook).
    Flask's automatic ``OPTIONS`` answer passes through, as for the money guard."""
    def _guard():
        rule = request.url_rule
        if (request.method == "OPTIONS" and rule is not None
                and getattr(rule, "provide_automatic_options", False)):
            return None
        g.own_time_sub = _require_own_time_access()
        return None
    blp.before_request(_guard)
    setattr(blp, _TIME_GUARD_ATTR, True)
    setattr(blp, _TIME_GUARD_HOOK_ATTR, _guard)
    return blp


def is_own_time_guarded(app, rule) -> bool:
    """True iff ``rule``'s blueprint was registered via ``guard_own_time_blueprint``
    and that guard is the blueprint's FIRST ``before_request`` hook."""
    bp_name = rule.endpoint.rpartition(".")[0]
    bp = app.blueprints.get(bp_name) if bp_name else None
    if bp is None or not getattr(bp, _TIME_GUARD_ATTR, False):
        return False
    hooks = app.before_request_funcs.get(bp_name) or []
    return bool(hooks) and hooks[0] is getattr(bp, _TIME_GUARD_HOOK_ATTR, None)


#: Project membership roles that may change a task held by another owner
#: (1db68968 / 5d0a60ff, authorised 2026-11-17: "a project admin/manager").
_OWNER_OVERRIDE_ROLES = frozenset({"admin", ROLE_MANAGER})


def caller_is_project_admin_or_manager(slug: str) -> bool:
    """True iff the VERIFIED caller is a global ``spec-admins`` caller or a
    member of ``slug`` with role ``admin`` or ``manager``. False with no
    verified identity (API_KEYS and the open local mode). The route's
    ``require_project_perm(slug, "write")`` must already have run. May raise
    ``BackendUnavailable`` (503) on the membership read: never a grant.

    Used for task-owner override (below) and for setting a project's sprint
    policy (SPRINT-12, H-S6 "project admin or manager")."""
    if not current_app.config.get("COGNITO_ISSUER"):
        return False
    if caller_is_global_admin():
        return True
    membership = _caller_membership(slug)
    return membership is not None and membership.role in _OWNER_OVERRIDE_ROLES


def caller_may_override_task_owner(slug: str) -> bool:
    """True iff the VERIFIED caller may release / set the status of / PATCH a
    task held by another owner without being that owner (1db68968 / 5d0a60ff).

    * A global ``spec-admins`` caller -> True. It already bypasses project
      membership everywhere (ISO-4), so it is an admin of every project.
    * A member of ``slug`` whose role is ``admin`` or ``manager`` -> True.
    * Anyone else -> False, including every caller with no verified identity:
      API_KEYS mode (a shared key names nobody) and the local open mode. Those
      callers prove ownership by asserting the owner's agent slug, or take the
      task over with a release that sends ``If-Match``.

    Identity comes ONLY from the verified token (never the body). The route's
    ``require_project_perm(slug, "write")`` must already have run. May raise
    ``BackendUnavailable`` (503) on the membership read: never swallow it into a
    grant."""
    return caller_is_project_admin_or_manager(slug)


def caller_is_billing_grantor() -> bool:
    """True iff the verified caller may grant ``manager`` or ``billing``.

    The caller's verified ``sub`` must be in ``BILLING_GRANTOR_SUBS``. Empty by
    default, so nobody can grant them: fail closed. A global ``spec-admins`` group
    is NOT enough (decision H1). Open local mode -> True. API_KEYS mode has no
    identity -> False."""
    cfg = current_app.config
    if _auth_is_open(cfg):
        return True
    sub = (current_identity() or {}).get("sub")
    return bool(sub) and sub in (cfg.get("BILLING_GRANTOR_SUBS") or frozenset())


def caller_may_write_model_prices() -> bool:
    """The GLOBAL half of the model-price write gate (task 7e71f6fa).

    Model prices are one server-wide table: a row added through any project
    prices every project's agent runs. So billing on the URL's project (the
    money blueprint's first hook, which must already have passed) is necessary
    but not enough: the caller must also be a global admin (``spec-admins``) AND
    a billing grantor (``BILLING_GRANTOR_SUBS``, the server-wide human money
    authority; empty by default, so nobody: fail closed). Open local mode ->
    True (storage then refuses the missing verified actor with 422, as a rate
    create does). API_KEYS mode has no identity -> False."""
    cfg = current_app.config
    if _auth_is_open(cfg):
        return True
    return caller_is_global_admin() and caller_is_billing_grantor()


def authorize_members_route(slug: str) -> str:
    """Authorize a ``/projects/<slug>/members`` call. Returns ``"admin"`` or ``"manager"``.

    * A global admin (``spec-admins``) -> ``"admin"``, exactly as before ACCESS-4.
      Granting ``manager``/``billing`` is further restricted by the blueprint via
      ``caller_is_billing_grantor``.
    * Otherwise, a token whose groups grant ``write`` AND whose verified ``sub``
      is a ``manager`` member of ``slug`` -> ``"manager"``. The blueprint then
      limits it to staff members without billing.
    * Anyone else -> the SAME 403 body as before ACCESS-4 ("... do not grant
      'admin' ..."). It does not depend on whether ``slug`` exists, so no
      existence oracle.

    Open and API_KEYS modes are unchanged: ``require_api_key(required="admin")``."""
    cfg = current_app.config
    issuer = cfg.get("COGNITO_ISSUER")
    if not issuer:
        require_api_key(required=_PERM_ADMIN)
        return "admin"
    granted = _verify_cognito_caller(cfg, issuer)
    if _PERM_ADMIN in granted:
        return "admin"
    if _PERM_WRITE in granted:
        membership = _caller_membership(slug)
        if membership is not None and membership.role == ROLE_MANAGER:
            return "manager"
    _abort_group_denied(_PERM_ADMIN)


def get_project_or_404(slug: str) -> Project:
    project = db.session.execute(
        sa.select(Project).where(Project.slug == slug)
    ).scalar_one_or_none()
    if project is None:
        abort(404, message=f"Project '{slug}' not found.")
    return project


def get_epic_or_404(project_id: int, key: str) -> Epic:
    epic = db.session.execute(
        sa.select(Epic).where(Epic.project_id == project_id, Epic.key == key)
    ).scalar_one_or_none()
    if epic is None:
        abort(404, message=f"Epic '{key}' not found.")
    return epic


def get_task_or_404(project_id: int, ident: str) -> Task:
    """Look up a task by human key first, then public_id."""
    task = db.session.execute(
        sa.select(Task).where(Task.project_id == project_id, Task.key == ident)
    ).scalar_one_or_none()
    if task is None:
        task = db.session.execute(
            sa.select(Task).where(
                Task.project_id == project_id, Task.public_id == ident
            )
        ).scalar_one_or_none()
    if task is None:
        abort(404, message=f"Task '{ident}' not found.")
    return task


def check_if_match(task: Task) -> None:
    """Enforce optimistic locking. If the client sent If-Match it must equal
    the current task version, otherwise 412. If absent, the write proceeds
    (lenient for non-concurrent callers), matching simple agent usage."""
    if_match = request.headers.get("If-Match")
    if if_match is None:
        return
    expected = if_match.strip().strip('"').lstrip("v")
    if str(task.version) != expected:
        abort(
            412,
            message=(
                f"Version conflict: task is at v{task.version}, "
                f"you sent If-Match {if_match!r}. Re-read and retry."
            ),
        )


def etag_headers(task) -> dict:
    """Build the ETag header from anything carrying a ``version`` (ORM or DTO)."""
    return {"ETag": f'"v{task.version}"'}


def expected_version_from_request() -> str | None:
    """Parse the ``If-Match`` request header into a bare version token.

    Returns the value with an optional leading weak marker ``W/``, surrounding
    quotes and a leading ``v`` stripped (e.g. ``'"v3"'`` and ``'W/"v3"'`` both ->
    ``'3'``), or ``None`` when the header is absent. A proxy that compresses the
    body (Cloudflare) weakens the ETag it forwards and the client echoes it back;
    the tag is a version number, so weak and strong mean the same. ``W/`` is
    case-sensitive (RFC 7232), as in ``_IF_MATCH_VERSION_RE``. The
    storage layer compares this against the task's current version and raises
    ``VersionConflict`` (-> 412) on mismatch — preserving the old lenient
    behaviour where a missing header skips the check.
    """
    if_match = request.headers.get("If-Match")
    if if_match is None:
        return None
    value = if_match.strip()
    if value.startswith("W/"):
        value = value[2:]
    return value.strip('"').lstrip("v")


#: SPRINT-4: the shape of a version ``If-Match`` (``"v3"``, ``v3``, ``"3"`` or
#: ``3``, optionally weak ``W/"v3"``) and its upper bound (a Postgres INTEGER
#: column; DynamoDB stores a Number). The weak form is accepted because a proxy
#: that compresses the body (Cloudflare does) may weaken the ETag it forwards; the
#: tag is a version number, so weak and strong mean the same thing here.
_IF_MATCH_VERSION_RE = re.compile(r'(?:W/)?"v?([0-9]{1,10})"|v?([0-9]{1,10})')
_IF_MATCH_VERSION_MAX = 2**31 - 1


def parsed_version_from_request() -> str | None:
    """Parse ``If-Match`` into a canonical decimal version string, or ``None``
    when the header is absent (milestones and sprints, SPRINT-4).

    Stricter than :func:`expected_version_from_request`: the header must be one
    version (``"v<n>"``, ``v<n>``, ``"<n>"``, ``<n>`` or a weak ``W/"v<n>"``, at
    most 10 digits and at most 2**31-1). Anything else (a list, ``*``, junk) can
    never match a stored version, so it is a 412 here, before storage sees it,
    with a message that says not to retry the same header (a stale version's 412
    says "Version conflict"). The header is never echoed back. Leading zeros are
    normalised (``v03`` is 3)."""
    raw = request.headers.get("If-Match")
    if raw is None:
        return None
    m = _IF_MATCH_VERSION_RE.fullmatch(raw.strip())
    digits = m and (m.group(1) or m.group(2))
    if not digits or int(digits) > _IF_MATCH_VERSION_MAX:
        abort(412, message='If-Match must be one version, e.g. If-Match: "v3". This '
                           "header can never match: do not retry it; send the ETag "
                           "of a fresh GET.")
    return str(int(digits))


def verified_actor() -> tuple[str | None, str | None]:
    """``(sub, label)`` of the verified caller, for ``created_by_*`` stamps.

    Read from the verified token only (``current_identity()``), never from a
    request body or header: ``(None, None)`` when auth is off or in shared
    ``API_KEYS`` mode, where there is no per-principal identity."""
    identity = current_identity() or {}
    sub, label = identity.get("sub"), identity.get("username")
    return (str(sub) if sub else None), (str(label) if label else None)


# --------------------------------------------------------------------------- #
# List-truncation headers (GET .../tasks, GET .../events)
# --------------------------------------------------------------------------- #
_log = logging.getLogger(__name__)


def list_page_response(schema, items, flt, *, total=None):
    """Serialize a bare-array list page and signal truncation in headers.

    The two list endpoints this backs (``GET .../tasks``, ``GET .../events``)
    must keep a bare JSON array body — four external consumers parse it as
    one, so an envelope is forbidden — and instead signal truncation entirely
    via response headers.

    ``items`` must already be over-fetched by one row by the caller (i.e. the
    storage call was made with ``limit + 1``), so ``has_more`` is derived from
    whether that extra row came back, never from a second count/scan.

    Byte budget: ``LIST_MAX_BYTES`` (app/config.py) is the response-side twin
    of ``MAX_CONTENT_LENGTH`` — deployed, Lambda's 6 MB synchronous response
    payload cap binds, and exceeding it surfaces as a bare API Gateway 500 on
    a perfectly valid query. The whole page is encoded once (fast path); only
    when that is over budget do we fall back to encoding each item once and
    accumulating an EXACT running total (the ``+1`` per-item separator
    accounting is exact, not conservative, now that the separators below are
    pinned to match ``jsonify``'s single-byte ``","``), dropping items off the
    END until it fits and forcing ``has_more`` True.

    A SINGLE item that alone exceeds the budget is emitted ALONE as a page of
    one (``has_more`` forced True) rather than ever aborting 413: 413ing a
    list page is a dead end an oversize item would make PERMANENT — the
    ``Link`` offset would advance onto it and every subsequent request would
    413 again, so every item after it becomes unreachable at any ``limit``,
    forever. This is reachable in practice, not merely theoretical: the task
    LIST projection (``TaskListOut``) removes the DOMINANT unbounded per-row
    cost (``notes``/``commits``), but it is NOT bounded overall — ``proof_cmd``,
    ``component``, ``key``, and ``epic_key`` are uncapped strings and ``tags``
    is an uncapped list of uncapped strings (see ``app/schemas.py``; adding
    length caps to those is tracked separately), so the real per-row ceiling
    is ``MAX_CONTENT_LENGTH``/DynamoDB's 400 KB item limit on the write side,
    not this projection. ``EventOut.payload`` is an UNBOUNDED dict and
    ``GET /events`` still carries it whole per row, so a single outsize event
    payload (or, in principle, an outsize task row) can still hit this path.
    Every trim/oversize event is logged (never silent) — see the
    ``_log`` calls below, structured like ``app/storage/locks.py``'s
    ``log_lock_event``.
    """
    limit, offset = flt["limit"], flt["offset"]
    page = items[:limit]
    has_more = len(items) > limit

    dumped = schema.dump(page)
    max_bytes = current_app.config["LIST_MAX_BYTES"]
    # Separators pinned to match jsonify -> DefaultJSONProvider.response()
    # (",", ":"), and a trailing "\n" appended, so a list body is
    # byte-identical in formatting to every other endpoint's jsonify body
    # (current_app.json.dumps alone uses Python's default ", "/": " and no
    # trailing newline, which is ~6-9.4% larger and inconsistent).
    body = current_app.json.dumps(dumped, separators=(",", ":")) + "\n"
    if len(body.encode("utf-8")) > max_bytes:
        kept: list = []
        running = 2  # the enclosing "[" + "]"
        oversize_item = False
        for item in dumped:
            item_bytes = (
                len(current_app.json.dumps(item, separators=(",", ":")).encode("utf-8"))
                + 1  # +1 separator (exact: the compact "," is one byte)
            )
            if not kept and running + item_bytes > max_bytes:
                # This single item alone exceeds the budget -- page-of-one,
                # never 413 (see the docstring above).
                kept.append(item)
                has_more = True
                oversize_item = True
                break
            if running + item_bytes > max_bytes:
                has_more = True
                break
            running += item_bytes
            kept.append(item)
        dumped = kept
        body = current_app.json.dumps(dumped, separators=(",", ":")) + "\n"

        log_fields = {
            "project": request.view_args.get("slug") if request.view_args else None,
            "path": request.path,
            "limit": limit,
            "returned": len(dumped),
            "bytes": len(body.encode("utf-8")),
            "max_bytes": max_bytes,
        }
        if oversize_item:
            _log.error("%s", json.dumps({"list_event": "item_over_budget", **log_fields}))
        else:
            _log.warning("%s", json.dumps({"list_event": "page_trimmed", **log_fields}))

    headers = {"X-Has-More": "true" if has_more else "false"}
    if total is not None:
        headers["X-Total-Count"] = str(total)
    if has_more:
        # A RELATIVE URI-reference (request.path + a re-encoded query string),
        # NEVER an absolute URL built from Host/base_url: the client-controlled
        # Host header must never be reflected into a response header. RFC 8288
        # permits a relative target. quote(..., safe="/") header-injection-
        # guards the PATH itself (a slug has no charset validator today, so it
        # may carry CR/LF/`<`/`>`/`;` — unescaped, that either breaks the
        # header outright with a raw newline, ValueError -> 500, or lets a
        # crafted slug forge extra `Link` target/param structure); urlencode()
        # does the same job for the QUERY STRING, percent-encoding any CR/LF/
        # `<`/`>` a free-text filter (q/tag/owner/epic) might carry. Together
        # they are a deliberate defence against response-header injection /
        # breaking the `<...>` Link delimiters.
        #
        # Built from ``flt`` (the Marshmallow-VALIDATED TaskQuery/EventQuery
        # dict), never from raw ``request.args``: the latter echoes every
        # unvalidated client query param straight into a response header, and
        # ``dict(request.args)`` on a MultiDict silently collapses repeated
        # params to their last value. ``flt``'s keys already match the query
        # param names 1:1 (no schema in this file uses ``data_key``), so this
        # round-trips every filter field losslessly.
        params = {k: v for k, v in flt.items() if k not in ("limit", "offset")}
        params["offset"] = str(offset + len(dumped))
        params["limit"] = str(limit)
        path = quote(request.path, safe="/")
        headers["Link"] = f'<{path}?{urlencode(params)}>; rel="next"'

    return Response(body, mimetype="application/json"), 200, headers
