"""Shared client rules for BOTH storage adapters (CLIENT-2).

No database code lives here: the validators, the fixed error messages and the
deterministic sort order that Postgres and DynamoDB must agree on. CLIENT-3's
schema, CLIENT-6's import and CLIENT-7's copy_backend call the same helpers.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import re
import unicodedata
import uuid
from datetime import timezone

from .errors import InvalidInput, NotFound, NotPermitted

_log = logging.getLogger(__name__)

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
#: The same race for the PORTAL-3 portal-settings write (neutral wording: it is
#: not a currency update). Retryable: list it in ``blueprints.clients._RETRYABLE_409``.
CLIENT_SETTINGS_CHANGED = ("Client attachments changed during the update; "
                           "retry.")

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
#: Per (client, project) pair (task 18b3aaaf, human decision 2026-11-22): the
#: settings live on the ATTACHMENT (Postgres ``project_clients.portal_settings``,
#: DynamoDB the ``PCLIENT#`` item), never on the client, and only
#: ``set_client_portal_settings`` writes them.
PORTAL_SETTINGS_KEYS = frozenset({"show_hours", "show_amounts"})

#: The ``PCLIENT#`` attribute holding a DynamoDB attachment's settings. An
#: attachment item WITHOUT it predates task 18b3aaaf and inherits the client
#: item's legacy ``portal_settings`` (frozen: nothing writes that any more), so
#: nothing visible changed at deploy. Every attach writes it explicitly (``{}``
#: = hidden), so a newly attached project never inherits.
PCLIENT_SETTINGS_ATTR = "portal_settings"

_CURRENCY_RE = re.compile(r"\A[A-Z]{3}\Z")
#: ``portal_settings`` is NOT a client field (task 18b3aaaf): it is per project.
_FIELDS = frozenset({"name", "currency"})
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


def portal_settings_out(v) -> dict | None:
    """The DTO form of stored settings, the SAME on both backends: ``None`` for
    absent, NULL or empty (the defaults, everything hidden), else a new dict."""
    return dict(v) if v else None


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


# --------------------------------------------------------------------------- #
# ACCESS-7: note visibility (BOARDS_DEEPDIVE §6.3, §10 "Note visibility").
# --------------------------------------------------------------------------- #
# Every task and epic note is ``internal`` (staff and agents only, the default)
# or ``client`` (also shown to a client who can see the task or epic). Postgres
# stores a NOT NULL column with server default 'internal' and a CHECK; DynamoDB
# stores the ``visibility`` attribute, and an ABSENT attribute (every note
# written before ACCESS-7, so no backfill) reads as internal. A scoped read
# (``client_scope`` set) returns client notes only, filtered in the adapter.
NOTE_INTERNAL = "internal"
NOTE_CLIENT = "client"
NOTE_VISIBILITIES = (NOTE_INTERNAL, NOTE_CLIENT)
#: The DynamoDB attribute a note's visibility is stored under.
NOTE_VISIBILITY_ATTR = "visibility"


def note_visibility_for_write(v) -> str:
    """The visibility a note write stores: omitted/None is internal; anything
    other than the two values is ``InvalidInput`` (the schema rejects it first)."""
    if v is None:
        return NOTE_INTERNAL
    if v not in NOTE_VISIBILITIES:
        raise InvalidInput("visibility must be 'internal' or 'client'.")
    return v


def stored_note_visibility(v) -> str:
    """The visibility a STORED note reads as. Only the exact value ``client`` is
    client-visible; absent (a pre-ACCESS-7 DynamoDB note) or anything else is
    internal, so an unexpected value fails closed."""
    return NOTE_CLIENT if v == NOTE_CLIENT else NOTE_INTERNAL


def scoped_notes(notes, scope: str | None) -> list:
    """The notes a reader with ``scope`` is shown: all of them when unconfined
    (``scope`` None), else only the client-visible ones, order kept."""
    if scope is None:
        return list(notes)
    return [n for n in notes if n.visibility == NOTE_CLIENT]


# --------------------------------------------------------------------------- #
# PORTAL-2: client history clip (human decision 2a1e9051).
# --------------------------------------------------------------------------- #
#: The attribute a DynamoDB project META / EPIC / TASK item stores its
#: ``client_changed_at`` marker under (Postgres: the column of the same name).
CHANGED_ATTR = "client_changed_at"


def _aware(dt):
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def client_since(task_marker, task_override: bool, has_epic: bool, epic_marker,
                 epic_override: bool, project_marker):
    """The moment a task's EFFECTIVE client last became what it is now, or
    ``None`` when unknown (the caller then shows a client no history at all).

    Each level stores a marker, written atomically with the value that changes it:
    a project's/epic's ``client_id``; a task's ``client_id`` or ``epic_id``. Only
    the levels on the task's CURRENT effective path can decide who the effective
    client is: the task, then (if it has no override of its own) its epic, then
    (if that has none either, or there is no epic) the project. Any earlier change
    of the effective client was therefore a change at some level now on that path,
    and moved that level's marker, so the max of the path's markers is never
    earlier than the last change. A task that moved epics moved its OWN marker. A
    marker missing on the path (a row from before the migration) means unknown:
    fail closed. ``has_epic`` is True when the task's epic exists in its project;
    the ``*_override`` flags say the level holds its own ``client_id``."""
    if task_marker is None:
        return None
    since = _aware(task_marker)
    if task_override:
        return since
    if has_epic:
        if epic_marker is None:
            return None
        since = max(since, _aware(epic_marker))
        if epic_override:
            return since
    if project_marker is None:
        return None
    return max(since, _aware(project_marker))


def clip_intervals(dtos, since) -> list:
    """Status intervals a client may see: those that ended after ``since``, with
    ``entered_at`` raised to ``since`` (a straddling interval shows only its part
    since the task became the client's). ``since`` None (unknown) shows none."""
    if since is None:
        return []
    return [d if _aware(d.entered_at) >= since
            else dataclasses.replace(d, entered_at=since)
            for d in dtos if _aware(d.left_at) > since]


def epic_since(epic_marker, epic_override: bool, project_marker):
    """``client_since`` for an EPIC: its own marker when it holds its own
    ``client_id``, else the max of its marker and the project's. ``None`` =
    unknown (fail closed)."""
    if epic_marker is None:
        return None
    since = _aware(epic_marker)
    if epic_override:
        return since
    if project_marker is None:
        return None
    return max(since, _aware(project_marker))


def log_history_unknown(read: str) -> None:
    """One WARNING JSON line when a client-scoped read found ``since`` unknown
    (it then shows no history). ``client_event`` first and nothing else: never a
    sub, client, project or task. Callers log once per call."""
    _log.warning(json.dumps({"client_event": "client_history_unknown", "read": read},
                            separators=(",", ":")))


def log_write_exhausted(write: str) -> None:
    """One WARNING JSON line when a client write ran out of attempts (503).
    ``client_event`` first and nothing else: never a sub, client, project or task."""
    _log.warning(json.dumps({"client_event": "client_write_exhausted", "write": write},
                            separators=(",", ":")))


def _raise_to(v, since):
    """``v`` raised to ``since`` (``None`` stays ``None``); ``v`` itself, in its
    own form, when it is already at or after ``since``."""
    if v is None:
        return None
    return v if _aware(v) >= since else since


def clamp_task_times(dto, since):
    """What a client may see of a task's timestamps: nothing before the task
    became its own (human decisions 2a1e9051 and 2026-11-21 "clip both").
    ``since`` known: ``created_at``, ``status_entered_at``, ``completed_at`` and
    ``updated_at`` are raised to it. ``since`` unknown: ``created_at``, ``updated_at``,
    the status clock and the completion time are hidden (``None``).
    ``status_seconds`` (per-status durations, which reach back before the
    hand-over) is always emptied; no client schema serializes it either."""
    if since is None:
        return dataclasses.replace(dto, status_entered_at=None, completed_at=None,
                                   created_at=None, updated_at=None, status_seconds={})
    return dataclasses.replace(
        dto, status_entered_at=_raise_to(dto.status_entered_at, since),
        completed_at=_raise_to(dto.completed_at, since),
        updated_at=_raise_to(dto.updated_at, since),
        created_at=_raise_to(dto.created_at, since), status_seconds={})


def clip_notes(notes, since, scope: str | None) -> list:
    """The notes a reader with ``scope`` is shown, clipped at the hand-over: all
    of them when unconfined; else only client-visible notes written AFTER
    ``since`` (unknown: none) and not stamped with a different client."""
    if scope is None:
        return list(notes)
    if since is None:
        return []
    return [n for n in notes
            if n.visibility == NOTE_CLIENT and _aware(n.created_at) > since
            and (n.client_id is None or n.client_id == scope)]


def clamp_relation_time(created_at, since):
    """A relation's ``created_at`` as a client sees it: raised to ``since``;
    ``None`` when ``since`` is unknown (the edge is kept)."""
    return None if since is None else _raise_to(created_at, since)


# --------------------------------------------------------------------------- #
# PORTAL-2: client approvals / client notes.
# --------------------------------------------------------------------------- #
APPROVAL_DECISIONS = ("approve", "request_changes")
#: The event type an approval is also recorded as on the staff event feed.
APPROVAL_EVENT = "client_approval"
#: Cap on an approval comment; the HTTP schema imports this as its limit, so
#: an item stays far below 400 KB.
APPROVAL_COMMENT_MAX = 10_000


def require_client_scope(scope) -> str:
    """A client-only write needs a client scope; without one it is refused as a
    missing task would be never revealed: ``NotPermitted``."""
    if not scope:
        raise NotPermitted("A client scope is required.")
    return scope


def validate_approval(data) -> tuple[str, str | None]:
    """``(decision, comment)`` of an approval body, else ``InvalidInput``."""
    if not isinstance(data, dict):
        raise InvalidInput("approval must be an object.")
    decision = data.get("decision")
    if decision not in APPROVAL_DECISIONS:
        raise InvalidInput("decision must be 'approve' or 'request_changes'.")
    comment = data.get("comment")
    if comment is not None:
        if not isinstance(comment, str) or len(comment) > APPROVAL_COMMENT_MAX:
            raise InvalidInput("comment must be a string of at most "
                               f"{APPROVAL_COMMENT_MAX} characters.")
        if "\x00" in comment:
            raise InvalidInput("comment must not contain NUL.")
    return decision, comment


def validate_client_note_body(body) -> str:
    if not isinstance(body, str) or not body.strip() or "\x00" in body:
        raise InvalidInput("body must be a non-empty string.")
    return body
