"""Clients and project attachments (CLIENT-3), over CLIENT-2's storage.

Routes:

  * ``GET    /api/v1/clients``                               list (``include_archived``, ``limit``, ``offset``)
  * ``POST   /api/v1/clients``                               create -> 201
  * ``GET    /api/v1/clients/<client_id>``                   one client
  * ``PATCH  /api/v1/clients/<client_id>``                   rename / change currency
  * ``POST   /api/v1/clients/<client_id>/archive``           archive (idempotent; never deleted)
  * ``GET    /api/v1/projects/<slug>/clients``               the project's attached clients
  * ``PUT    /api/v1/projects/<slug>/clients/<client_id>``   attach (idempotent) -> 204
  * ``DELETE /api/v1/projects/<slug>/clients/<client_id>``   detach -> 204
  * ``PUT    /api/v1/projects/<slug>/clients/<client_id>/portal-settings``  the H3 opt-in
    (PORTAL-3), per (client, project) pair (task 18b3aaaf): billing on THIS project; audited
    on it

Who may call what (task f19561be, decision recorded in DECISIONS.md):

  * Clients are GLOBAL on the shared server (H1), so every route that names a
    client by id, lists all clients or writes one is restricted to the
    **client manager**: a token whose groups grant ``admin`` (``spec-admins``),
    a valid key in ``API_KEYS`` mode, or anyone in the open local mode. A project
    ``manager`` membership does NOT qualify: it is project-scoped, and a client
    list would let a manager of project A enumerate the clients of project B.
  * Attach and detach additionally need **billing on that project**
    (``caller_has_project_billing(slug, "write")``, no global-admin bypass): the
    attachment decides which projects a client is tied to, which is
    client-visible configuration under H1. So a bare ``spec-admins`` token, an
    admin agent included, cannot bind a client to a project, and ``API_KEYS``
    mode (no identity, no billing) cannot attach at all.
  * Changing a client's **currency** (``PATCH /clients/<id>`` with ``currency``
    in the body) additionally needs billing (``write``) on EVERY project the
    client is attached to (decision a2, task 8f18886d); an unattached client
    needs only the client manager. A plain global admin cannot change the
    currency of an attached client. A name-only PATCH keeps the manager rule.
    The check is fenced against a concurrent attach (``attached_within``), and
    losing that race is a retryable 409.
  * Everyone else gets ``404 Client not found.``, byte-identical to an unknown or
    malformed id, never a 403: these routes resolve ids globally and would
    otherwise be an existence oracle over every client. A missing or invalid
    token is still a 401, which says nothing about any client.
  * The one exception is ``GET /projects/<slug>/clients``: any caller with
    ``read`` on the project (per-project isolation applies). Its rows carry
    ``portal_settings`` only for a caller holding billing on THAT project
    (``caller_has_project_billing``, no global-admin bypass), applied by the
    ``money_field`` marker on ``ProjectClientOut`` at dump time. There are no client
    principals yet (ACCESS-5); its fail-closed route allow-list must not admit
    this route, which lists every client on the project.

The gate is the blueprint's first ``before_request`` hook, so it runs before
any body is parsed: a non-manager gets the same 404 whatever it sends. It
covers every route on this blueprint except the GET named in
``_PROJECT_READ_ENDPOINTS``, so a route added later is gated by default.

Errors: ``ValueError`` from ``app/storage/clients.py`` -> 422 with its fixed
message. ``409`` on detach is either "still referenced" (not retryable until the
references are cleared) or "changed by a concurrent request" (retryable; sent
with ``Retry-After: 1``), and attach can return the retryable one too. A detach
retried after a lost response returns 404: detach is deliberately not
idempotent, because an idempotent 204 for an unattached id would be an oracle.
"""
from __future__ import annotations

from flask import current_app, request
from flask.views import MethodView
from flask_smorest import Blueprint, abort

from ..helpers import (
    _verify_cognito_caller,
    caller_has_project_billing,
    current_identity,
    money_route,
    list_page_response,
    require_api_key,
    require_project_perm,
)
from ..schemas import (
    ClientIn,
    ClientPortalSettingsIn,
    ClientOut,
    ClientPatch,
    ClientQuery,
    ProjectClientOut,
    ProjectClientQuery,
)
from ..storage import clients as CL
from ..storage.errors import Conflict, NotFound

blp = Blueprint(
    "clients", __name__, url_prefix="/api/v1",
    description=(
        "Clients of the studio and their attachment to projects (CLIENT-3). Global "
        "client operations are for client managers (global admins) only."
    ),
)

_PERM_ADMIN = "admin"

_LIST_HEADERS = {
    "X-Has-More": {
        "description": '"true" when more rows exist beyond this page. Follow `Link`; never '
                       "compute the next offset from `limit`.",
        "schema": {"type": "string", "enum": ["true", "false"]},
    },
    "X-Total-Count": {"description": "Rows matching the query, all pages.",
                      "schema": {"type": "string"}},
    "Link": {"description": 'Relative next-page link (rel="next"), present only when '
                            'X-Has-More is "true".', "schema": {"type": "string"}},
}

_CLIENT_OUT_MANY = ClientOut(many=True)
_PROJECT_CLIENT_OUT_MANY = ProjectClientOut(many=True)


def caller_is_client_manager() -> bool:
    """True iff the caller may use the global client operations.

    Cognito: the verified token's groups grant ``admin`` (401 on a missing or
    invalid token). No Cognito: ``require_api_key`` decides (open local mode
    passes; ``API_KEYS`` mode needs a valid key, else 401)."""
    cfg = current_app.config
    issuer = cfg.get("COGNITO_ISSUER")
    if not issuer:
        require_api_key(required=_PERM_ADMIN)
        return True
    return _PERM_ADMIN in _verify_cognito_caller(cfg, issuer)


#: The ONLY endpoints the gate lets through to their own project-read check. An
#: explicit list, so a route added later is gated by default.
_PROJECT_READ_ENDPOINTS = frozenset({"clients.ProjectClients"})
#: PORTAL-3: the ONE endpoint gated by project BILLING instead of the global
#: client manager (H3: a project manager opts a client in, not a global admin;
#: a global admin without billing cannot). Its own ``money_route("write")`` is
#: the first thing that runs on it; the gate below stays out of its way.
_PROJECT_BILLING_ENDPOINTS = frozenset({"clients.ProjectClientPortalSettings"})


@blp.before_request
def _client_manager_gate():
    """First hook. Every route except ``_PROJECT_READ_ENDPOINTS`` GET/HEAD needs a
    client manager; attach/detach (any route with a ``<slug>``) additionally need
    billing on THAT project, because which client is bound to which project is
    client-visible configuration (H1). Every denial is the unknown-client 404."""
    rule = request.url_rule
    if (request.method == "OPTIONS" and rule is not None
            and getattr(rule, "provide_automatic_options", False)):
        return None
    if request.method in ("GET", "HEAD") and request.endpoint in _PROJECT_READ_ENDPOINTS:
        return None
    if request.method == "PUT" and request.endpoint in _PROJECT_BILLING_ENDPOINTS:
        return None
    if not caller_is_client_manager():
        raise NotFound(CL.CLIENT_NOT_FOUND)
    slug = (request.view_args or {}).get("slug")
    if slug is not None and not caller_has_project_billing(slug, "write"):
        raise NotFound(CL.CLIENT_NOT_FOUND)
    return None


def _page(schema, rows, args):
    """Slice an already fully-sorted list into one page with the list headers."""
    offset, limit = args["offset"], args["limit"]
    return list_page_response(schema, rows[offset:offset + limit + 1], args,
                              total=len(rows))


def _call_422(fn, *a, **kw):
    """Map the storage validator's ``ValueError`` (fixed messages) to 422."""
    try:
        return fn(*a, **kw)
    except ValueError as exc:
        abort(422, message=str(exc))


#: The 409s a caller may simply retry; only these carry ``Retry-After``.
_RETRYABLE_409 = frozenset({CL.CLIENT_DETACH_BUSY, CL.CLIENT_ATTACH_CHANGED,
                            CL.CLIENT_SETTINGS_CHANGED})


def _call_409(fn, *a, **kw):
    """Add ``Retry-After`` to a retryable 409; other 409s pass through."""
    try:
        return fn(*a, **kw)
    except Conflict as exc:
        if str(exc) in _RETRYABLE_409:
            abort(409, message=str(exc), headers={"Retry-After": "1"})
        raise


def _require_currency_billing(cid: str) -> frozenset:
    """Decision a2 (8f18886d): changing a client's currency needs billing
    (``write``) on EVERY project the client is attached to now; an unattached
    client needs only the client manager the gate already checked. The refusal is
    the unknown-client 404 the gate gives, never a 403. Returns the
    ``(slug, project public_id)`` pairs checked, which the write then fences on
    (``attached_within``), so an attach landing between this check and the write,
    including onto a project re-created under a checked slug, is a retryable 409,
    never a silent bypass."""
    projects = current_app.storage.list_client_projects(cid)
    for slug, _pid in projects:
        if not caller_has_project_billing(slug, "write"):
            raise NotFound(CL.CLIENT_NOT_FOUND)
    return frozenset(projects)


def _portal_view(ps) -> dict:
    """The H3 flags, each on only when stored as exactly ``True``; amounts need hours."""
    ps = ps if isinstance(ps, dict) else {}
    hours = ps.get("show_hours") is True
    return {"show_hours": hours, "show_amounts": hours and ps.get("show_amounts") is True}


def _project_row(c) -> dict:
    """``portal_settings`` is always built here and stripped on dump for a caller
    without billing on the URL's project (``schemas.money_field``, 4410e910)."""
    return {"public_id": c.public_id, "name": c.name, "currency": c.currency,
            "archived_at": c.archived_at, "created_at": c.created_at,
            "updated_at": c.updated_at, "portal_settings": _portal_view(c.portal_settings)}


@blp.route("/clients")
class ClientsCollection(MethodView):
    @blp.arguments(ClientQuery, location="query")
    @blp.response(200, ClientOut(many=True), headers=_LIST_HEADERS)
    def get(self, args):
        """List every client, sorted by name. Client managers only (else 404).

        On DynamoDB this reads an eventually consistent index, so a client
        created or archived a moment ago may briefly be missing or still listed
        (``GET /clients/{id}`` is consistent)."""
        rows = current_app.storage.list_clients(include_archived=args["include_archived"])
        return _page(_CLIENT_OUT_MANY, rows, args)

    @blp.arguments(ClientIn)
    @blp.response(201, ClientOut)
    def post(self, data):
        """Create a client. Client managers only (else 404). ``portal_settings`` is
        not accepted here (422): it starts at the defaults, which show the client
        nothing."""
        return _call_422(current_app.storage.create_client, data)


@blp.route("/clients/<client_id>")
class ClientItem(MethodView):
    @blp.response(200, ClientOut)
    def get(self, client_id):
        """One client. 404 for an unknown or malformed id, or a caller who is not
        a client manager, with one identical body."""
        return current_app.storage.get_client(CL.parse_client_id(client_id))

    @blp.arguments(ClientPatch)
    @blp.response(200, ClientOut)
    def patch(self, data, client_id):
        """Rename a client or change its currency. Client managers only.

        A body that names ``currency`` (even the current value) also needs
        billing on EVERY project the client is attached to, else the same 404 as
        an unknown client. Send only the fields you change: a rename that echoes
        ``currency`` is held to the currency rule. 409 with ``Retry-After`` when
        the client was attached to another project during the update; the retry
        re-runs the billing check."""
        cid = CL.parse_client_id(client_id)
        if "currency" not in data:
            return _call_422(current_app.storage.update_client, cid, data)
        within = _require_currency_billing(cid)
        return _call_422(_call_409, current_app.storage.update_client, cid, data,
                         attached_within=within)


@blp.route("/clients/<client_id>/archive")
class ClientArchive(MethodView):
    @blp.response(200, ClientOut)
    def post(self, client_id):
        """Archive a client (idempotent; clients are never deleted). It stays
        attached and listed on its projects but can no longer be attached."""
        return current_app.storage.archive_client(CL.parse_client_id(client_id))


@blp.route("/projects/<slug>/clients")
class ProjectClients(MethodView):
    @blp.arguments(ProjectClientQuery, location="query")
    @blp.response(200, ProjectClientOut(many=True), headers=_LIST_HEADERS)
    def get(self, args, slug):
        """The clients attached to a project, sorted by name (archived ones too).
        Needs ``read`` on the project. ``portal_settings`` only for billing holders."""
        require_project_perm(slug, "read")
        rows = current_app.storage.list_project_clients(slug)
        return _page(_PROJECT_CLIENT_OUT_MANY, [_project_row(c) for c in rows], args)


@blp.route("/projects/<slug>/clients/<client_id>")
class ProjectClientItem(MethodView):
    @blp.response(204)
    def put(self, slug, client_id):
        """Attach a client (idempotent). 404 for an unknown, archived or malformed
        client, one body. 409 busy is retryable."""
        _call_409(current_app.storage.attach_client, slug, client_id)
        return ""

    @blp.response(204)
    def delete(self, slug, client_id):
        """Detach a client. 409 while the project, an epic or a task still names
        it, or (retryable) when a concurrent attach/detach won. 404 for an
        unattached client, including a retry after a lost response. On DynamoDB
        a detach that cannot finish within its deadline is a retryable 503."""
        _call_409(current_app.storage.detach_client, slug, client_id)
        return ""


@blp.route("/projects/<slug>/clients/<client_id>/portal-settings")
class ProjectClientPortalSettings(MethodView):
    @money_route("write")
    @blp.arguments(ClientPortalSettingsIn)
    @blp.response(200, ProjectClientOut)
    @blp.alt_response(404, description=(
        "No billing on this project (the missing-project 404), or the client is unknown "
        "or not attached here (Client not found.)."))
    @blp.alt_response(409, description=(
        "Retryable (Retry-After): the attachment kept changing under concurrent writes."))
    @blp.alt_response(422, description="show_amounts without show_hours, or a non-boolean.")
    def put(self, data, slug, client_id):
        """Set what this client sees of time and money on ITS PORTAL FOR THIS
        PROJECT (H3): ``{"show_hours": bool, "show_amounts": bool}``; amounts
        need hours.

        Per (client, project) pair (human decision 2026-11-22, task 18b3aaaf):
        it writes only this project's setting; the client's other projects are
        untouched, and a project attached later starts hidden. Needs billing
        (``write``) on this project (a human manager, or a member granted
        billing; a global admin without billing cannot); billing elsewhere is
        neither needed nor enough. Anyone else gets the missing-project 404.
        Audited on this project (``audit_log``, entity ``client``, the two flags
        before and after, the verified sub). A same-value write is a no-op. 409
        with ``Retry-After`` when the attachment kept changing under concurrent
        writes."""
        cid = CL.parse_client_id(client_id)
        sub = (current_identity() or {}).get("sub")
        if not sub:  # billing implies a verified human; belt and braces
            raise NotFound(CL.CLIENT_NOT_FOUND)
        c = _call_422(_call_409, current_app.storage.set_client_portal_settings,
                      slug, cid, {"show_hours": data["show_hours"],
                                  "show_amounts": data["show_amounts"]},
                      actor_sub=sub)
        return _project_row(c)

