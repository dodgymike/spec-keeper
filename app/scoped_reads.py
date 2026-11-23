"""Client confinement that cannot be forgotten (task 257ba424; ACCESS-6
architecture P1-2, reliability F1, security P2-2; ACCESS-7 architecture round 2).

``client_scope=`` on the nine scoped storage reads defaults to ``None``
(unconfined), so a route that forgot to pass it would hand a client unscoped
rows; until now only the route allow-list stood in the way. Four layers close
that without touching the ~85 internal, never-client-reachable callers:

1. **One facade.** ``scoped_reads(slug)`` runs the project read gate, takes
   ``helpers.client_read_scope(slug)`` (the server's own value) and exposes the
   nine reads (plus ``get_project``) with that scope always passed. It applies
   the ACCESS-7 client rules (a task named by public id only; no filter on a
   redacted field) and picks the staff or client schema (``serialize``). Every
   scoped read route uses it.
2. **A deny-by-default guard on the storage object** (``install_scope_guard``,
   done in ``create_app``). Inside a request carrying a VERIFIED client token,
   every public storage method is refused (``ClientScopeRefused``, a 404,
   logged ``client_event=client_storage_denied``) except the nine scoped reads
   called with EXACTLY the scope the gate verified for that project (anything
   else, ``None`` included, is ``client_unscoped_read``) and the client-safe
   set ``CLIENT_SAFE_STORAGE``, each constrained to the caller's OWN arguments
   (its own sub, its own linked client, a project the gate verified; ``ping``
   takes none). A composite route that makes one facade read and then any raw
   read fails closed per CALL. The original method is looked up on the CLASS at
   call time, so a class-level patch still applies and stays guarded.
   Out-of-request callers and every non-client request are untouched.
3. **A response backstop** (``client_scope_backstop``, the LAST app
   ``after_request``, so it runs first and its 404 still gets the CORS
   headers). A client 2xx is replaced by the uniform unknown-URL 404, and
   ``client_event=client_scope_unused`` is logged, unless the endpoint is in
   ``CLIENT_UNSCOPED_ENDPOINTS`` or a facade read was made for every project
   the gate verified. Keyed on the client TOKEN, not on the slug gate, so a
   route with no ``<slug>`` gate is covered too. Every method: a client write's
   storage call is refused by the guard (layer 2) before anything commits.
4. **A registry.** ``SCOPE_TESTED_ENDPOINTS`` lists the endpoints whose client
   confinement is pinned by tests; a test refuses any other endpoint on
   ``helpers.CLIENT_ALLOWED_ENDPOINTS`` (whatever its URL) and any non-GET.

PORTAL-2 opens the client portal (``app/blueprints/portal.py``) on top of this:

* ``client_projects()``: the ONE slugless client read (the portal projects
  list). It reads the caller's own link, lists that client's attachments
  (``list_client_projects``, own link only) and runs the client project gate
  for each, so every project returned was verified and read through the
  facade; it records a per-endpoint marker so an EMPTY list is a 200, for
  ``CLIENT_PROJECT_LIST_ENDPOINTS`` only.
* Two client WRITES (``CLIENT_WRITE_ENDPOINTS``), each a CLIENT-SCOPED storage
  method (``append_client_note``, ``record_client_approval``:
  ``CLIENT_SCOPED_WRITES``; the sign-off read ``list_client_approvals`` is in
  ``SCOPED_READS``). The guard admits a write only with exactly the verified
  scope AND only on an endpoint in ``CLIENT_WRITE_ENDPOINTS``, and each re-checks
  the task's effective client INSIDE its own write (one transaction), so a
  hand-over racing the request writes nothing. A client request that calls
  any other write (``append_task_note``, ``create_event``) is refused before
  anything commits. The author and ``agent_sub`` are always the verified
  caller (L8, H11); the comment and approval are stamped with the client they
  were made as.

The staff routes in ``tasks``/``epics`` stay off ``CLIENT_ALLOWED_ENDPOINTS``.
"""
from __future__ import annotations

import functools
import inspect
import json
import logging

from flask import current_app, g, has_request_context, jsonify, request

from . import helpers
from .storage.errors import NotFound

log = logging.getLogger(__name__)

#: ``request.environ`` key: the set of slugs a facade read was made for.
_SCOPE_USED_ENV = "spec.client_scope_used"

#: The client-scoped storage READS the guard and the facade cover: ACCESS-6's
#: scoped reads plus PORTAL-2's sign-off read, each taking ``client_scope=``
#: keyword-only. The writes are ``CLIENT_SCOPED_WRITES``; both are ``SCOPED_CALLS``.
SCOPED_READS = ("list_client_approvals", "client_billing_inputs",
                "list_tasks", "list_tasks_page", "get_task", "list_task_notes",
                "list_relations", "list_task_status_intervals", "list_epics",
                "get_epic", "list_epic_notes")

#: PORTAL-2: the two client-scoped WRITES. Admitted like the scoped reads
#: (exactly the verified scope) AND only on an endpoint in
#: ``CLIENT_WRITE_ENDPOINTS`` (architecture round 2 N1): a read route that
#: calls one is refused (``client_storage_denied``) before anything commits.
CLIENT_SCOPED_WRITES = ("append_client_note", "record_client_approval")

#: Every storage method that takes ``client_scope=`` (the registry test pins it).
SCOPED_CALLS = SCOPED_READS + CLIENT_SCOPED_WRITES

#: Storage methods a client request may call without a scope, each only with
#: the caller's OWN arguments (``_safe_call_allowed``): the client project
#: gate's lookups (``helpers._client_project_scope``), the project itself, and
#: the readiness ping (``/readyz`` is client allow-listed).
CLIENT_SAFE_STORAGE = frozenset({"get_client_member", "get_client", "client_attached",
                                 "get_project", "ping", "list_client_projects",
                                 "client_portal_settings"})

#: The event type a client approval is ALSO recorded as on the staff event
#: feed (H11: no new task status). Reserved: ``POST /events`` refuses
#: ``client_*`` types (``schemas.RESERVED_EVENT_PREFIX``).
CLIENT_APPROVAL_EVENT = "client_approval"

#: ``request.environ`` key: the slugless project-list marker.
_PROJECT_LIST_ENV = "spec.client_project_list"

#: ``request.environ`` key: the client id of the caller's own link, recorded
#: when the gate's ``get_client_member(own sub)`` returns.
_CLIENT_LINK_ENV = "spec.client_link"

#: Allow-listed endpoints that read no project data, so carry no scope.
CLIENT_UNSCOPED_ENDPOINTS = frozenset({
    ("health.healthz", "GET"), ("health.readyz", "GET"),
    ("api-docs.openapi_json", "GET"),
})

#: Endpoints whose client confinement (scoping, no oracle, the client
#: allow-list serializer, public-id idents) is pinned by tests. An endpoint may
#: join ``helpers.CLIENT_ALLOWED_ENDPOINTS`` only once it is here (or in
#: ``CLIENT_UNSCOPED_ENDPOINTS``); GET only.
SCOPE_TESTED_ENDPOINTS = frozenset({
    ("tasks.TasksCollection", "GET"), ("tasks.TaskItem", "GET"),
    ("tasks.TaskNotes", "GET"), ("tasks.TaskStatusHistory", "GET"),
    ("epics.EpicsCollection", "GET"), ("epics.EpicItem", "GET"),
    ("epics.EpicNotes", "GET"), ("tasks.TaskRelations", "GET"),
    # PORTAL-2 (tests/test_portal.py)
    ("portal.PortalProjects", "GET"), ("portal.PortalProject", "GET"),
    ("portal.PortalTasks", "GET"), ("portal.PortalEpics", "GET"),
    ("portal.PortalTask", "GET"), ("portal.PortalTaskRelations", "GET"),
    ("portal.PortalTaskStatusHistory", "GET"), ("portal.PortalTaskApprovals", "GET"),
    ("portal.PortalBilling", "GET"),  # PORTAL-3 (tests/test_portal_billing.py)
})

#: PORTAL-2: the client WRITE endpoints. Each writes only through a
#: client-scoped storage write (``CLIENT_SCOPED_WRITES``, re-checked in the write), so
#: any other storage write is refused before it commits; the backstop alone
#: could not stop a write (it runs after the handler).
CLIENT_WRITE_ENDPOINTS = frozenset({
    ("portal.PortalTaskComments", "POST"), ("portal.PortalTaskApprovals", "POST"),
})

#: PORTAL-2: the slugless endpoint whose EMPTY answer is still a 200, when
#: ``client_projects()`` ran for it (architecture gate, 257ba424 round 3).
CLIENT_PROJECT_LIST_ENDPOINTS = frozenset({("portal.PortalProjects", "GET")})


def _client_event(event: str, **fields) -> None:
    """One JSON line, ``client_event`` first (the ``locks.log_lock_event``
    convention: a value can never forge a field). Endpoint and method only:
    never the sub, the client or the project."""
    record = {"client_event": event, **{k: v for k, v in fields.items() if v is not None}}
    log.error(json.dumps(record, separators=(",", ":")))


def _verified_client_request() -> bool:
    """True inside a request whose VERIFIED token carries the client group:
    the route's own verification (``g.cognito_claims``) or, for a route that
    never authenticates, the confinement hook's (``g._hook_auth``, set only for
    a token whose signature verified). No verified claims means not a client
    here; an unverified client token never reaches a route (ACCESS-5)."""
    if not has_request_context():
        return False
    cfg = current_app.config
    if not cfg.get("COGNITO_ISSUER"):
        return False
    claims = getattr(g, "cognito_claims", None)
    if not claims:
        hook = getattr(g, "_hook_auth", None)
        claims = hook[1] if isinstance(hook, tuple) and isinstance(hook[1], dict) else None
    return bool(claims) and helpers._token_is_client(claims, cfg)


class ClientScopeRefused(NotFound):
    """The guard's refusal: a ``NotFound`` (so the same 404 handler and body),
    but its own type, so an ``except NotFound`` that would swallow a refusal
    into a silently degraded 2xx can be found by grep (reliability R3)."""


def _refuse(event: str, name: str):
    _client_event(event, read=name, endpoint=request.endpoint, method=request.method)
    # The ROUTE's own slug (what the caller sent in the URL), never an argument
    # of the refused call; a slugless route gets the unknown-URL 404.
    slug = (request.view_args or {}).get("slug")
    if slug is None:
        from werkzeug.exceptions import NotFound as HTTPNotFound
        raise HTTPNotFound()
    raise ClientScopeRefused(f"Project '{slug}' not found.")


def _arg(args, kwargs, pos: int, name: str):
    return args[pos] if len(args) > pos else kwargs.get(name)


def _safe_call_allowed(name: str, args, kwargs) -> bool:
    """A ``CLIENT_SAFE_STORAGE`` call is allowed only with the caller's own
    arguments (security round 2 P2-B)."""
    if name == "ping":
        return True
    if name == "get_client_member":
        claims = getattr(g, "cognito_claims", None) or {}
        return bool(claims.get("sub")) and _arg(args, kwargs, 0, "principal_sub") == claims["sub"]
    own = request.environ.get(_CLIENT_LINK_ENV)
    if name == "get_client":
        return bool(own) and _arg(args, kwargs, 0, "client_id") == own
    if name == "client_attached":
        return bool(own) and _arg(args, kwargs, 1, "client_id") == own
    if name == "get_project":
        return _arg(args, kwargs, 0, "slug") in helpers.verified_client_scopes()
    if name == "list_client_projects":
        return bool(own) and _arg(args, kwargs, 0, "client_id") == own
    if name == "client_portal_settings":  # task 18b3aaaf: own client, own project
        return (bool(own) and _arg(args, kwargs, 1, "client_id") == own
                and _arg(args, kwargs, 0, "slug") in helpers.verified_client_scopes())
    return False


def _public_methods(storage) -> list[str]:
    cls = type(storage)
    return [n for n in dir(cls) if not n.startswith("_")
            and callable(getattr(cls, n, None)) and not isinstance(getattr(cls, n), type)]


def install_scope_guard(storage) -> None:
    """Wrap every public storage method ON THIS INSTANCE: layer 2 of the module
    docstring. ``type(storage)`` and private helpers are untouched. The method
    run is looked up on the class at CALL time, so a class-level test patch
    applies (and stays guarded); an instance-level patch replaces the wrapper
    for that method on that instance (test-only, and reverted by monkeypatch).
    Every method in ``SCOPED_CALLS`` takes ``client_scope`` keyword-only and
    the slug first."""
    cls = type(storage)
    for name in _public_methods(storage):

        @functools.wraps(getattr(cls, name))
        def guarded(*args, _name=name, **kwargs):
            if _verified_client_request():
                if _name in CLIENT_SCOPED_WRITES and (
                        request.endpoint, request.method) not in CLIENT_WRITE_ENDPOINTS:
                    _refuse("client_storage_denied", _name)
                if _name in SCOPED_CALLS:
                    want = helpers.verified_client_scopes().get(_arg(args, kwargs, 0, "slug"))
                    if not want or kwargs.get("client_scope") != want:
                        _refuse("client_unscoped_read", _name)
                elif _name not in CLIENT_SAFE_STORAGE \
                        or not _safe_call_allowed(_name, args, kwargs):
                    _refuse("client_storage_denied", _name)
            fn = inspect.getattr_static(cls, _name).__get__(storage, cls)
            result = fn(*args, **kwargs)
            if _name == "get_client_member" and result is not None \
                    and _verified_client_request():
                request.environ[_CLIENT_LINK_ENV] = result.client_id
            return result

        setattr(storage, name, guarded)


class _ScopedReads:
    """The scoped reads of one project, bound to the caller's scope. Build it
    only through ``scoped_reads(slug)``.

    ``scope`` is the client public id the project gate verified, or ``None``
    for every non-client caller (staff, agents, static keys, open local mode),
    for whom every method behaves exactly like the plain storage call."""

    def __init__(self, slug: str, scope: str | None):
        self.slug = slug
        self.scope = scope

    @property
    def is_client(self) -> bool:
        return self.scope is not None

    def _store(self):
        if self.scope is not None:
            request.environ.setdefault(_SCOPE_USED_ENV, set()).add(self.slug)
        return current_app.storage

    def _ident(self, ident: str) -> str:
        helpers.require_client_task_ident(self.scope, ident)  # public id only
        return ident

    # --- project -------------------------------------------------------- #
    def get_project(self):
        """The project itself (already checked visible by the gate). The ONE
        sanctioned way to answer a client about a project without a task or
        epic read."""
        return self._store().get_project(self.slug)

    # --- tasks ---------------------------------------------------------- #
    def list_tasks_page(self, flt: dict):
        helpers.reject_client_task_filters(self.scope, flt)
        return self._store().list_tasks_page(self.slug, flt, client_scope=self.scope)

    def list_tasks(self, flt: dict):
        helpers.reject_client_task_filters(self.scope, flt)
        return self._store().list_tasks(self.slug, flt, client_scope=self.scope)

    def get_task(self, ident: str):
        return self._store().get_task(self.slug, self._ident(ident), client_scope=self.scope)

    def list_task_notes(self, ident: str):
        return self._store().list_task_notes(self.slug, self._ident(ident),
                                             client_scope=self.scope)

    def list_relations(self, ident: str):
        return self._store().list_relations(self.slug, self._ident(ident),
                                            client_scope=self.scope)

    def list_task_status_intervals(self, task_pubid: str):
        return self._store().list_task_status_intervals(self.slug, task_pubid,
                                                        client_scope=self.scope)

    # --- epics ---------------------------------------------------------- #
    def list_epics(self):
        return self._store().list_epics(self.slug, client_scope=self.scope)

    def get_epic(self, key: str):
        return self._store().get_epic(self.slug, key, client_scope=self.scope)

    def list_epic_notes(self, key: str):
        return self._store().list_epic_notes(self.slug, key, client_scope=self.scope)

    # --- client writes (PORTAL-2) ---------------------------------------- #
    def _require_client(self):
        if not self.is_client:  # the portal guard admits client tokens only
            raise NotFound(f"Project '{self.slug}' not found.")

    def client_comment(self, ident: str, body: str):
        """A client's comment on a task it can see: ``visibility: client``,
        the verified caller as author, stamped with the client; the scope is
        re-checked inside the write."""
        self._require_client()
        return self._store().append_client_note(self.slug, self._ident(ident), body,
                                                client_scope=self.scope)

    def client_approval(self, ident: str, decision: str, comment: str | None):
        """A client's approve / request-changes (H11: no task field changes)."""
        self._require_client()
        return self._store().record_client_approval(
            self.slug, self._ident(ident), {"decision": decision, "comment": comment},
            client_scope=self.scope)

    def client_billing_inputs(self, start, end):
        """PORTAL-3: the client's own closed, clipped tracked slices and what
        pricing them needs (``storage.client_billing``), or ``None`` when no
        manager opted the client in (H3). The opt-in is decided HERE, from the
        client the storage read returns, so money inputs are never handed to a
        route for a client that is not opted in (architecture P2-2), and the
        flags and the priced data come from the same read (P2-3)."""
        self._require_client()
        inp = self._store().client_billing_inputs(self.slug, client_scope=self.scope,
                                                  start=start, end=end)
        ps = inp.client.portal_settings if isinstance(inp.client.portal_settings, dict) else {}
        return inp if ps.get("show_hours") is True else None

    def client_approvals(self, ident: str, *, limit: int, offset: int):
        """The task's sign-offs made AS the caller's client, newest first."""
        self._require_client()
        return self._store().list_client_approvals(self.slug, self._ident(ident),
                                                   client_scope=self.scope,
                                                   limit=limit, offset=offset)

    # --- output --------------------------------------------------------- #
    def serialize(self, obj, client_schema, *, staff=None):
        """The client allow-list (``client_schema.dump`` as a Response, which
        bypasses the route's staff ``@blp.response`` schema) for a client;
        otherwise ``staff`` (default ``obj``) unchanged for smorest. A portal
        route declares its ``Client*Out`` in ``@blp.response`` instead."""
        if self.is_client:
            return jsonify(client_schema.dump(obj))
        return obj if staff is None else staff


def scoped_reads(slug: str) -> _ScopedReads:
    """The read gate for ``slug`` (``helpers.require_project_perm(slug,
    "read")``: 404 for a client that may not see it) and the facade bound to
    the scope it verified."""
    helpers.require_project_perm(slug, "read")
    return _ScopedReads(slug, helpers.client_read_scope(slug))


def _client_reads(slug: str) -> _ScopedReads:
    """The client project gate for ``slug`` WITHOUT re-verifying the token
    (the portal guard verified it this request; re-verifying would count one
    throttle hit per project). Client callers only."""
    helpers._require_client_project(slug, "read")
    return _ScopedReads(slug, helpers.client_read_scope(slug))


def portal_reads(slug: str) -> _ScopedReads:
    """PORTAL-2: ``scoped_reads(slug)`` for a portal route, whose blueprint
    guard has already verified a CLIENT token this request (so no second
    verification or throttle hit). Anything else is the unknown-URL 404."""
    if not _verified_client_request():
        from werkzeug.exceptions import NotFound as HTTPNotFound
        raise HTTPNotFound()
    return _client_reads(slug)


def client_projects() -> list:
    """PORTAL-2: the projects the VERIFIED client caller may see now, each
    re-checked through the client project gate (client not archived, project
    attached) and read through the facade. ``[]`` when unlinked. Only a
    project the gate refuses is skipped (its ``NotFound``); a guard refusal or
    a backend failure propagates, never a silently shorter list."""
    if not _verified_client_request():
        from werkzeug.exceptions import NotFound as HTTPNotFound
        raise HTTPNotFound()
    request.environ[_PROJECT_LIST_ENV] = (request.endpoint, request.method)
    link = helpers.caller_client_member()  # records the own link for the guard
    if link is None:
        return []
    out = []
    for slug, _pid in current_app.storage.list_client_projects(link.client_id):
        try:
            out.append(_client_reads(slug).get_project())
        except ClientScopeRefused:
            raise
        except NotFound:
            continue
    return out


def client_scope_backstop(response):
    """App ``after_request`` (registered LAST, so it runs first): see layer 3."""
    if not (200 <= response.status_code < 300) or not _verified_client_request():
        return response
    if (request.endpoint, request.method if request.method != "HEAD" else "GET") \
            in CLIENT_UNSCOPED_ENDPOINTS:
        return response
    verified = {s for s, v in helpers.verified_client_scopes().items() if v}
    used = request.environ.get(_SCOPE_USED_ENV) or set()
    key = (request.endpoint, request.method if request.method != "HEAD" else "GET")
    listed = (key in CLIENT_PROJECT_LIST_ENDPOINTS
              and request.environ.get(_PROJECT_LIST_ENV) == (request.endpoint, request.method))
    if (used or listed) and verified <= used:
        return response
    _client_event("client_scope_unused", endpoint=request.endpoint, method=request.method)
    response.close()
    from werkzeug.exceptions import NotFound as HTTPNotFound
    return current_app.make_response(current_app.handle_user_exception(HTTPNotFound()))
