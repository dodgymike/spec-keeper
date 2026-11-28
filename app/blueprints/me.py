"""Per-caller ("me") resources — data that belongs to the VERIFIED caller, not to
any project.

  * ``GET /api/v1/me/project-folders`` — the caller's project-folder layout.
  * ``PUT /api/v1/me/project-folders`` — replace it whole (``If-Match`` required).

IDENTITY: the layout is keyed on the server-verified caller ONLY — the Cognito
access token's ``sub`` (``current_identity()``, the same key the ISO membership
code uses). It is never read from a request body, header or query param, so one
user can never name, read or overwrite another's layout. When Cognito auth is
OFF (the local-only default, or the shared-``API_KEYS`` mode, neither of which has
a per-principal identity) every caller is the single fixed principal
``LOCAL_PRINCIPAL`` — one shared layout, exactly as those modes already have one
shared identity everywhere else.

VISIBILITY is enforced at READ time with the SAME rule ``GET /projects`` uses
(``projects._visible_projects`` — membership when ``PROJECT_ISOLATION_ENFORCED``
is on, everything when off, global admins see all): a slug the caller cannot
currently see is filtered out of every folder on ``GET`` and of every ``PUT``
response. A REQUESTED slug the caller cannot see is silently DROPPED on ``PUT``
(identically for one that does not exist), so a response depends only on the
caller's own visible set — which ``GET /projects`` already discloses — and
carries no existence oracle. A revoked membership or a deleted project therefore
disappears from the layout on the next read.

PRESERVED HIDDEN SLUGS: a client can only ever send back the filtered layout it
was shown, so a naive replace would permanently unfile every project hidden at
that moment (a temporarily revoked membership, a demoted admin, an isolation
flip). ``PUT`` therefore re-attaches stored slugs that still EXIST but are
currently HIDDEN from the caller to the folder with the same ``id`` (dropped if
that folder was deleted, or past the 2000-slug cap — silently, never a 422,
since a 422 caused by hidden slugs would itself disclose them). They are never
returned while hidden. The merge reads the stored document and requires its
version to equal ``If-Match`` (else 412), and the write is the same single
conditional statement, so the merge cannot lose a concurrent update.

PERMISSION: every authenticated role (reader/writer/admin) may manage its OWN
layout — it is a personal preference, not project data — so both verbs gate on
``read``, overriding the method-derived default (a PUT would otherwise need
``write``).

EVENTS: none. Event/change streams are per-PROJECT and readable by that
project's members; a personal layout is not project data, and emitting it there
would disclose one user's private organisation (and folder names) to others.
"""
from __future__ import annotations

import json
import re

from flask import current_app
from flask.views import MethodView
from flask_smorest import Blueprint, abort
from werkzeug.exceptions import UnprocessableEntity

from ..helpers import current_identity, expected_version_from_request, require_api_key
from ..schemas import PROJECT_FOLDERS_MAX_SLUGS, ProjectFoldersIn, ProjectFoldersOut
from ..storage.errors import VersionConflict
from .projects import _visible_projects

blp = Blueprint(
    "me", __name__, url_prefix="/api/v1/me",
    description="Per-caller data (keyed on the verified identity, not a project).",
)

# The single principal used when there is no per-user verified identity (Cognito
# auth off: local dev, or shared API_KEYS). Not a valid Cognito ``sub`` (those are
# UUIDs), so it can never alias a real user's layout.
LOCAL_PRINCIPAL = "local"

# Largest expected version we will hand to storage: ``version`` is a Postgres
# INTEGER, and anything this large cannot match a real version anyway.
_MAX_VERSION = 2**31 - 2
# ASCII digits only, bounded: ``str.isdigit()`` accepts e.g. "²" (a legal Latin-1
# header byte) which ``int()`` then rejects, and >4300 digits trips Python's
# int-string limit — both were 500s.
_VERSION_RE = re.compile(r"[0-9]{1,10}")
# Largest ``errors`` tree echoed in a 422 (see ``_unprocessable``).
_MAX_ERRORS_BYTES = 16 * 1024


def _first_message(errors) -> str | None:
    """The first human-readable leaf of a marshmallow ``errors`` tree."""
    if isinstance(errors, str):
        return errors
    if isinstance(errors, list):
        for e in errors:
            m = _first_message(e)
            if m:
                return m
    if isinstance(errors, dict):
        for k in sorted(errors, key=str):
            m = _first_message(errors[k])
            if m:
                return m
    return None


@blp.errorhandler(UnprocessableEntity)
def _unprocessable(err):
    """This route's 422: the standard flask-smorest envelope (``code``,
    ``status``, ``errors``) PLUS a top-level ``message`` — the first validation
    message, written for a human — because the dashboard shows it to the user.
    Additive and scoped to this blueprint, so no other route's 422 changes."""
    data = getattr(err, "data", None) or {}
    errors = data.get("messages") or data.get("errors")
    message = data.get("message") or _first_message(errors) or "Invalid folder layout."
    if len(message) > 300:
        message = message[:300] + "..."
    body = {"code": 422, "status": "Unprocessable Entity", "message": message}
    # Bound the echo: an ``errors`` tree can reflect caller input (e.g. thousands
    # of unknown keys) and this runs pre-auth, so past a few KB send only the
    # message rather than amplifying the request into a multi-MB response.
    if errors is not None:
        if len(json.dumps(errors, default=str)) <= _MAX_ERRORS_BYTES:
            body["errors"] = errors
        else:
            body["errors_truncated"] = True
    return body, 422, data.get("headers") or {}


def _caller_principal() -> str:
    """The verified caller's ``sub`` (Cognito on), else ``LOCAL_PRINCIPAL``.

    Must be called AFTER ``require_api_key`` so ``g.cognito_claims`` is set. Fails
    CLOSED: Cognito on but no ``sub`` on the verified token -> 401, never a
    fallback to the shared principal."""
    if current_app.config.get("COGNITO_ISSUER"):
        sub = (current_identity() or {}).get("sub")
        if not sub:
            abort(401, message="Verified token carries no 'sub'; cannot identify caller.")
        return str(sub)
    return LOCAL_PRINCIPAL


def _filtered(folders: list, visible: set[str]) -> list:
    return [
        {**f, "projects": [s for s in f.get("projects", []) if s in visible]}
        for f in folders
    ]


def _merge_hidden(new: list, stored: list, hidden: set[str]) -> list:
    """Re-attach stored slugs that exist but are hidden from the caller, to the
    folder with the same id; drop them if that folder is gone or the total cap
    would be exceeded. ``new`` holds only visible slugs, so no duplicate can
    arise."""
    extra_by_id = {
        f.get("id"): [s for s in f.get("projects", []) if s in hidden]
        for f in stored
    }
    budget = PROJECT_FOLDERS_MAX_SLUGS - sum(len(f["projects"]) for f in new)
    out = []
    for f in new:
        extra = extra_by_id.get(f["id"], [])[:max(budget, 0)]
        budget -= len(extra)
        out.append({**f, "projects": f["projects"] + extra} if extra else f)
    return out


def _respond(folders: list, version: int):
    return (
        {"folders": folders, "version": version},
        200,
        # Per-user document: never let a shared cache serve it to someone else.
        {"ETag": f'"v{version}"', "Cache-Control": "private, no-store"},
    )


@blp.route("/project-folders")
class MyProjectFolders(MethodView):
    @blp.response(200, ProjectFoldersOut)
    def get(self):
        """Get the caller's project-folder layout.

        Returns ``{"folders": [...], "version": n}`` with ``ETag: "v<n>"``; a
        caller who has never saved one gets ``{"folders": [], "version": 0}``.
        Every folder's ``projects`` is filtered to the projects the caller can
        CURRENTLY see (the ``GET /projects`` rule), so revoked access never
        reveals a project. Projects in no folder are "unfiled" — the client
        derives them from ``GET /projects``."""
        require_api_key(required="read")
        principal = _caller_principal()
        storage = current_app.storage
        doc = storage.get_project_folders(principal)
        visible = {p.slug for p in _visible_projects(storage)}
        return _respond(_filtered(doc.folders, visible), doc.version)

    @blp.arguments(ProjectFoldersIn)
    @blp.response(200, ProjectFoldersOut)
    @blp.alt_response(412, description=(
        "If-Match does not match the current version — re-GET and retry."))
    @blp.alt_response(428, description="If-Match header is required.")
    def put(self, data):
        """Replace the caller's whole project-folder layout.

        ``If-Match: "v<n>"`` is REQUIRED (``"v0"`` for a caller with no layout
        yet; a weak ``W/"v<n>"`` is accepted as the same): missing -> 428,
        stale -> 412. Of concurrent PUTs on the same
        version exactly one wins. Folder ``id``s that are valid UUIDs are kept;
        a folder without one is assigned one (ids are normalised to canonical
        lowercase 8-4-4-4-12). Array order is authoritative (``position`` is
        renumbered 0..n-1). Requested slugs the caller cannot currently see —
        including ones that do not exist — are silently dropped, so the 200 body
        is exactly what a subsequent GET returns. Stored slugs of projects that
        still exist but are currently hidden from the caller are kept in their
        folder (by id), never returned while hidden. Readers, writers and admins
        may all manage their own layout."""
        require_api_key(required="read")
        principal = _caller_principal()
        raw = expected_version_from_request()
        if raw is None:
            abort(428, message='If-Match is required: send the current ETag, e.g. If-Match: "v0".')
        if not _VERSION_RE.fullmatch(raw) or int(raw) > _MAX_VERSION:
            abort(412, message="If-Match does not match the current version.")
        expected = int(raw)
        storage = current_app.storage
        stored = storage.get_project_folders(principal)
        if stored.version != expected:
            raise VersionConflict(
                f"Version conflict: project folders are at v{stored.version}, you "
                f'sent If-Match "v{expected}". Re-read and retry.')
        projects = storage.list_projects()
        existing = {p.slug for p in projects}
        visible = {p.slug for p in _visible_projects(storage, projects)}
        folders = _merge_hidden(_filtered(data["folders"], visible),
                                stored.folders, existing - visible)
        # The conditional write is still the authority: a write that lands
        # between the read above and this one bumps the version -> 412 here.
        doc = storage.put_project_folders(principal, folders,
                                          expected_version=expected)
        return _respond(_filtered(doc.folders, visible), doc.version)
