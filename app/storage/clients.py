"""Shared client rules for BOTH storage adapters (CLIENT-2).

No database code lives here: the validators, the fixed error messages and the
deterministic sort order that Postgres and DynamoDB must agree on. CLIENT-3's
schema, CLIENT-6's import and CLIENT-7's copy_backend call the same helpers.
"""
from __future__ import annotations

import re
import unicodedata
import uuid

from .errors import InvalidInput, NotFound, NotPermitted

#: The ONE message for an unknown, unattached, archived-on-attach, stranded or
#: malformed client id. It never names the id (no existence oracle).
CLIENT_NOT_FOUND = "Client not found."
#: Detach refused: a project, epic or task still names the client.
CLIENT_REFERENCED = ("Client is still set on this project, one of its epics or "
                     "one of its tasks; clear those first.")
#: Detach/attach lost a race with another attach/detach of the same attachment.
CLIENT_DETACH_BUSY = ("Client attachment was changed by a concurrent request; "
                      "retry.")
#: A currency change lost a race with an attach (8f18886d): the client gained a
#: project the caller's billing check did not cover. Retryable; the retry
#: re-runs the check against the new attachments.
CLIENT_ATTACH_CHANGED = ("Client attachments changed during the currency "
                         "update; retry.")

#: ACCESS-5: a principal can be linked to one client only; re-linking it to
#: another needs the old link removed first (never a silent move).
CLIENT_MEMBER_TAKEN = "Principal is already linked to another client."
#: DynamoDB only, after its retry budget: the link kept changing underneath.
CLIENT_MEMBER_BUSY = "Client membership was changed by a concurrent request; retry."

#: The ONE attribute name an override is stored under on a DynamoDB project
#: META / EPIC / TASK item. The detach reference check reads exactly this; CLIENT-4
#: MUST store the override under this name or detach will not see it.
CLIENT_ATTR = "client_id"

#: What a client may be shown (H3): hours, or hours + amounts. Default off.
PORTAL_SETTINGS_KEYS = frozenset({"show_hours", "show_amounts"})

_CURRENCY_RE = re.compile(r"\A[A-Z]{3}\Z")
_FIELDS = frozenset({"name", "currency", "portal_settings"})
_NAME_MAX = 255


def validate_currency(v) -> str:
    if not isinstance(v, str) or not _CURRENCY_RE.match(v):
        raise ValueError("currency must be a 3-letter upper-case ISO 4217 code.")
    return v


def validate_portal_settings(v) -> dict | None:
    """``None`` means the defaults (show nothing). Otherwise a dict of allow-listed
    keys with real boolean values; ``show_amounts`` needs ``show_hours``. Returns
    a NEW plain dict."""
    if v is None:
        return None
    if not isinstance(v, dict):
        raise ValueError("portal_settings must be an object or null.")
    if not set(v) <= PORTAL_SETTINGS_KEYS:
        raise ValueError("portal_settings has an unknown key.")
    for val in v.values():
        if type(val) is not bool:
            raise ValueError("portal_settings values must be booleans.")
    if v.get("show_amounts") and not v.get("show_hours"):
        raise ValueError("portal_settings show_amounts requires show_hours.")
    return dict(v)


def validate_client_fields(data, *, partial: bool) -> dict:
    """Validate and clean a create (``partial=False``) or patch body."""
    if not isinstance(data, dict):
        raise ValueError("client fields must be an object.")
    if not set(data) <= _FIELDS:
        raise ValueError("unknown client field.")
    if not partial:
        for req in ("name", "currency"):
            if req not in data:
                raise ValueError(f"{req} is required.")
    out: dict = {}
    if "name" in data:
        n = data["name"]
        if not isinstance(n, str) or not n.strip() or len(n.strip()) > _NAME_MAX:
            raise ValueError("name must be a non-empty string of at most 255 characters.")
        if any(unicodedata.category(ch).startswith("C") for ch in n):
            raise ValueError("name must not contain control or non-printable characters.")
        out["name"] = n.strip()
    if "currency" in data:
        out["currency"] = validate_currency(data["currency"])
    if "portal_settings" in data:
        out["portal_settings"] = validate_portal_settings(data["portal_settings"])
    return out


def sort_clients(dtos) -> list:
    """The one order both adapters return clients in (never ORDER BY name in
    SQL: collation differs from Python's)."""
    return sorted(dtos, key=lambda d: (d.name.casefold(), d.name, d.public_id))


def parse_client_id(v) -> str:
    """Canonical lowercase uuid string, else ``NotFound(CLIENT_NOT_FOUND)``."""
    if isinstance(v, str):
        try:
            if str(uuid.UUID(v)) == v:
                return v
        except (ValueError, AttributeError, TypeError):
            pass
    raise NotFound(CLIENT_NOT_FOUND)


def parse_member_sub(v) -> str:
    """A client user's principal: the same rule as ``keys.require_principal_sub``
    (and the Postgres ``ck_client_members_principal``), so both backends refuse
    the same values with ``InvalidInput`` (422) rather than a key or CHECK error."""
    from .keys import require_principal_sub
    try:
        return require_principal_sub(v)
    except ValueError as exc:
        raise InvalidInput(str(exc)) from None


def sort_client_members(dtos) -> list:
    return sorted(dtos, key=lambda d: d.principal_sub)


# --------------------------------------------------------------------------- #
# CLIENT-4: the override cascade.
# --------------------------------------------------------------------------- #
def override_rejected() -> InvalidInput:
    """The ONE error for an override write (``client_id`` on a project, epic or
    task) naming a client that is unknown, not attached to that project, being
    detached, or malformed: 422 with the fixed ``CLIENT_NOT_FOUND`` body, never
    the id. A 422, not CLIENT-3's 404: the URL names a project/epic/task that
    exists, and a 404 there would read as "that entity is gone". Both adapters
    raise exactly this, AFTER the project/epic/task lookups (their 404s win)."""
    return InvalidInput(CLIENT_NOT_FOUND)


def parse_override_client_id(v) -> str | None:
    """``None`` clears the override; anything else must be a canonical uuid
    string, else ``override_rejected()`` (same body as unknown/unattached)."""
    if v is None:
        return None
    if not isinstance(v, str) or len(v) != 36:  # canonical uuid length; bounds work
        raise override_rejected()
    try:
        return parse_client_id(v)
    except NotFound:
        raise override_rejected() from None


#: cb325a28: the fixed 403 for a write that would change a task's effective client
#: without billing on the project, or (6f8752fc) that sets any explicit task/epic
#: override or creates a task whose effective client is not the project's, or
#: (90788b5e) clears an existing task/epic override with null. Decided
#: after the client id is parsed and before it is resolved through the attachment,
#: on both backends.
CLIENT_CHANGE_NEEDS_BILLING = (
    "Setting or changing which client this work is for needs billing on this project "
    "(role manager, or billing: true).")


def change_refused() -> NotPermitted:
    """cb325a28: the ONE refusal for a write that would change an effective client
    when the caller lacks billing (``client_change_allowed=False``)."""
    return NotPermitted(CLIENT_CHANGE_NEEDS_BILLING)


def effective_client_id(task_override: str | None, epic_override: str | None,
                        project_override: str | None) -> str | None:
    """``task ?? epic ?? project``: computed on read, never stored (a project PATCH
    would otherwise rewrite every task). Callers pass the epic override only for an
    epic in the task's OWN project."""
    return task_override or epic_override or project_override or None


# --------------------------------------------------------------------------- #
# CLIENT-6: the JSON import's project header (L9). Pure: both adapters call it
# on the project as they read it, then apply ``patch`` their own way.
# --------------------------------------------------------------------------- #
#: The project fields a JSON import applies besides ``client_id``.
IMPORT_PROJECT_FIELDS = ("name", "description", "default_branch")
#: ``failed[].task_key_or_line`` for a project header that was not applied.
IMPORT_PROJECT_ROW = "project"
#: A project PATCH needs admin; so does changing the same fields by import.
PROJECT_FIELDS_NEED_ADMIN = (
    "Changing the project's name, description, default_branch or client_id "
    "needs admin on this project; those fields were not imported.")


def project_import_plan(head: dict, stored: dict, *, fields_allowed: bool,
                        client_allowed: bool) -> tuple[dict, list]:
    """``(patch, failed)`` for a JSON import's ``project`` header.

    ``stored`` is the project as read (``client_id`` as a public id or None).
    ``patch`` holds only fields that CHANGE, so re-importing an unchanged
    document writes nothing; ``patch["client_id"]`` is a parsed public id or
    None, still to be resolved through the attachment by the adapter. An absent
    key leaves the field alone. A change the caller may not make is reported in
    ``failed`` and left out: admin first (as PATCH), then billing (cb325a28,
    the project's client is effect-gated), then a malformed id."""
    patch: dict = {}
    failed: list[dict] = []
    head = head or {}

    def _fail(msg):
        failed.append({"task_key_or_line": IMPORT_PROJECT_ROW, "error": msg})

    changed = {k: head[k] for k in IMPORT_PROJECT_FIELDS
               if k in head and head[k] != stored.get(k)}
    if changed:
        if fields_allowed:
            patch.update(changed)
        else:
            _fail(PROJECT_FIELDS_NEED_ADMIN)
    if "client_id" in head:
        try:
            cid = parse_override_client_id(head["client_id"])
        except InvalidInput:
            _fail(CLIENT_NOT_FOUND)
        else:
            if cid != stored.get("client_id"):
                if not fields_allowed:
                    if not changed:
                        _fail(PROJECT_FIELDS_NEED_ADMIN)
                elif not client_allowed:
                    _fail(CLIENT_CHANGE_NEEDS_BILLING)
                else:
                    patch["client_id"] = cid
    return patch, failed


# --------------------------------------------------------------------------- #
# ACCESS-6: client-scoped reads (BOARDS_DEEPDIVE §6.2-6.3, H2/H3).
# --------------------------------------------------------------------------- #
# A read with ``client_scope=<client public_id>`` (the server's own value,
# ``helpers.client_read_scope``; never ``?client=``) returns only what that
# client may see, decided inside each adapter before pagination:
#   * a task or epic is visible iff its EFFECTIVE client equals the scope;
#   * anything out of scope answers exactly like a missing one (same NotFound
#     message, built from the caller's own ident), so it is no existence oracle;
#   * a visible task under an epic the client cannot see appears ungrouped
#     (``epic_key`` None), and filtering by such an epic is the missing-epic 404;
#   * a relation is listed only when its OTHER end is visible too.
# ``client_scope=None`` (every non-client caller) changes nothing.
def in_scope(effective: str | None, scope: str | None) -> bool:
    """True when ``scope`` is None (unconfined) or the effective client equals
    it. An entity with NO effective client is never in a client's scope."""
    return scope is None or (effective is not None and effective == scope)


def scoped_epic_key(epic_key: str | None, visible_epics, scope: str | None):
    """The ``epic_key`` a scoped reader is shown: None for an epic outside the
    scope (the task appears ungrouped), else unchanged."""
    if scope is None or epic_key is None or epic_key in visible_epics:
        return epic_key
    return None
