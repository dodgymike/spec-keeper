"""Append-only audit log (ACCESS-2): the rules both adapters share, so each has
exactly one implementation. ``BOARDS_DEEPDIVE.md`` §8.1 and §10; decision H6
("every rate change is audited"). The contract is the "audit log" block in
``app/storage/base.py``; read it first.

An audit entry is written INSIDE the transaction of the change it records, never
on its own, so the change and its record are all-or-nothing:

* Postgres: ``PostgresBackend._audit_add(entry, ...)`` adds the row to the
  caller's open session; the caller's own ``commit`` (or ``rollback``) decides
  both.
* DynamoDB: ``DynamoBackend._audit_put(entry, ...)`` returns ONE ``Put`` action
  that the caller appends to its own ``TransactWriteItems``.

There is no public append method and no update or delete method, on either
backend. What lives here:

* ``new_entry`` validates and normalises an entry (the one place both adapters
  get their stored values from): the actor is the VERIFIED Cognito ``sub`` (a
  canonical lowercase uuid; never a body field or a display name), the entity is
  one of ``models.AUDIT_ENTITY_TYPES`` plus a canonical uuid, the action one of
  ``models.AUDIT_ACTIONS``, and ``before``/``after`` are JSON-object snapshots.
* Snapshots are plain JSON with NO floats (money is integer minor units, H6),
  integers within a signed 64-bit range, no NUL, at most
  ``SNAPSHOT_MAX_BYTES`` of canonical UTF-8 JSON each, nested at most
  ``SNAPSHOT_MAX_DEPTH`` deep, and no key that names a credential or contact
  data (``forbidden_key``). Callers pass an explicit allow-list of the audited
  entity's fields, never a whole request body or DTO, and no free text.
* ``canonical_json`` is the stored text form (sorted keys, no whitespace), so
  both backends store, size-check and return the same document.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from ..models import AUDIT_ACTIONS, AUDIT_ENTITY_TYPES
from .errors import InvalidInput

#: Largest canonical snapshot (``before`` or ``after``), in UTF-8 bytes. Two of
#: these keep a DynamoDB audit item far below the 400 KB item cap.
SNAPSHOT_MAX_BYTES = 16_384
#: Deepest nesting of objects/lists inside a snapshot.
SNAPSHOT_MAX_DEPTH = 8
#: Signed 64-bit, the range of a Postgres BIGINT (money is BIGINT minor units).
_INT_MIN, _INT_MAX = -(2 ** 63), 2 ** 63 - 1
#: Snapshot keys are refused if they name a credential or personal contact
#: data: an audit row is kept for the life of its project, read by every billing
#: holder, and cannot be redacted (append-only). Two tests, both on the key only:
#: ``FORBIDDEN_KEY_FRAGMENTS`` anywhere in the key with separators removed
#: (``e_mail``, ``userEmailAddress``, ``api-key``), and ``FORBIDDEN_KEY_WORDS``
#: as a whole word (split on ``_ - .`` and camelCase, trailing digits and a
#: plural ``s`` stripped: ``tokens``, ``password2``, ``sessionId``). This is a
#: tripwire, not the control: values are not inspected, so callers MUST build
#: snapshots from an explicit allow-list of the entity's fields and never put
#: free text (notes, display labels) in one (per-entity allow-list: follow-up).
FORBIDDEN_KEY_FRAGMENTS = frozenset({"email", "password", "passwd", "secret",
                                     "credential", "apikey", "bearer",
                                     "authorization", "pepper"})
FORBIDDEN_KEY_WORDS = frozenset({"token", "otp", "totp", "pwd", "jwt", "session",
                                 "cookie", "phone", "invite"})
#: The two scopes an audit entry can live under.
SCOPE_PROJECT = "project"
SCOPE_CLIENT = "client"
#: c3cd9384 (human decision 2026-11-20): deleting a project that has project-
#: scope audit entries erases them, so it is refused (``NotPermitted`` -> 403)
#: unless the route says the caller is a human with billing on the project.
#: Fixed text, safe to return verbatim on both backends.
AUDITED_PROJECT_DELETE_MSG = (
    "This project has audit-log entries. Deleting it erases them, which needs "
    "a human caller (spec-humans) with billing on this project."
)

_WORD_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")


@dataclass(frozen=True)
class AuditEntry:
    """A validated entry, ready for either adapter to persist. ``before_json`` /
    ``after_json`` are the canonical JSON text (``None`` when absent)."""
    public_id: str
    actor_sub: str
    entity_type: str
    entity_id: str
    action: str
    before_json: str | None
    after_json: str | None
    at: datetime


def now() -> datetime:
    """The server clock, aware UTC (the only clock an entry may carry)."""
    return datetime.now(timezone.utc)


def _canonical_uuid(v) -> bool:
    try:
        return isinstance(v, str) and str(uuid.UUID(v)) == v
    except (ValueError, AttributeError, TypeError):
        return False


def require_actor(sub) -> str:
    """The actor is the VERIFIED Cognito ``sub``: a canonical lowercase uuid."""
    if not _canonical_uuid(sub):
        raise InvalidInput("audit actor_sub must be the verified user id "
                           "(a canonical lowercase uuid).")
    return sub


def require_entity_type(entity_type) -> str:
    if entity_type not in AUDIT_ENTITY_TYPES:
        raise InvalidInput("audit entity_type must be one of: "
                           + ", ".join(AUDIT_ENTITY_TYPES) + ".")
    return entity_type


def entity_id_ok(entity_id) -> bool:
    """True iff ``entity_id`` is a canonical lowercase uuid (it is a key
    segment on DynamoDB, so nothing else may reach a key)."""
    return _canonical_uuid(entity_id)


def _key_words(key: str) -> set[str]:
    words = set()
    for part in re.split(r"[_\-.\s]+", key):
        for w in [*_WORD_RE.findall(part), part]:
            w = re.sub(r"\d+$", "", w.lower())
            words.update({w, w[:-1] if w.endswith("s") else w})
    return words


def forbidden_key(key: str) -> bool:
    """True iff a snapshot key names a credential or contact data (see above)."""
    compact = re.sub(r"[^a-z0-9]", "", key.lower())
    return (any(f in compact for f in FORBIDDEN_KEY_FRAGMENTS)
            or bool(_key_words(key) & FORBIDDEN_KEY_WORDS))


def _check_value(v, depth: int, field: str) -> None:
    if depth > SNAPSHOT_MAX_DEPTH:
        raise InvalidInput(f"audit {field} is nested too deeply.")
    if v is None or isinstance(v, bool):
        return
    if isinstance(v, int):
        if not _INT_MIN <= v <= _INT_MAX:
            raise InvalidInput(f"audit {field} holds an integer outside 64 bits.")
        return
    if isinstance(v, float):
        raise InvalidInput(f"audit {field} must not hold a float "
                           "(money is integer minor units).")
    if isinstance(v, str):
        if "\x00" in v:
            raise InvalidInput(f"audit {field} must not contain NUL.")
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidInput(f"audit {field} must be valid UTF-8.") from None
        return
    if isinstance(v, (list, tuple)):
        for x in v:
            _check_value(x, depth + 1, field)
        return
    if isinstance(v, dict):
        for k, x in v.items():
            if not isinstance(k, str):
                raise InvalidInput(f"audit {field} keys must be strings.")
            _check_value(k, depth + 1, field)
            if forbidden_key(k):
                raise InvalidInput(f"audit {field} must not hold a credential "
                                   "or an email address.")
            _check_value(x, depth + 1, field)
        return
    raise InvalidInput(f"audit {field} must be plain JSON (object, list, string, "
                       "integer, boolean or null).")


def canonical_json(snapshot, field: str) -> str | None:
    """Validate a snapshot and return its canonical JSON text (``None`` for
    ``None``). A snapshot is a JSON OBJECT: the audited entity's fields."""
    if snapshot is None:
        return None
    if not isinstance(snapshot, dict):
        raise InvalidInput(f"audit {field} must be an object or null.")
    _check_value(snapshot, 1, field)
    text = json.dumps(snapshot, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    if len(text.encode("utf-8")) > SNAPSHOT_MAX_BYTES:
        raise InvalidInput(f"audit {field} is larger than {SNAPSHOT_MAX_BYTES} bytes.")
    return text


def new_entry(*, actor_sub, entity_type, entity_id, action, before=None,
              after=None, at: datetime | None = None) -> AuditEntry:
    """Validate one entry. ``create`` has only ``after``, ``delete`` only
    ``before``, ``update`` both. ``at`` defaults to the server clock; pass the
    audited write's own timestamp to make the two equal. Raises ``InvalidInput``."""
    require_actor(actor_sub)
    require_entity_type(entity_type)
    if not entity_id_ok(entity_id):
        raise InvalidInput("audit entity_id must be a canonical lowercase uuid.")
    if action not in AUDIT_ACTIONS:
        raise InvalidInput("audit action must be one of: "
                           + ", ".join(AUDIT_ACTIONS) + ".")
    before_json = canonical_json(before, "before")
    after_json = canonical_json(after, "after")
    want_before, want_after = action != "create", action != "delete"
    if (before_json is not None) != want_before or (after_json is not None) != want_after:
        raise InvalidInput("audit create has only 'after', delete only 'before', "
                           "update both.")
    at = now() if at is None else at
    if not isinstance(at, datetime) or at.tzinfo is None:
        raise InvalidInput("audit 'at' must be an aware datetime.")
    return AuditEntry(public_id=str(uuid.uuid4()), actor_sub=actor_sub,
                      entity_type=entity_type, entity_id=entity_id, action=action,
                      before_json=before_json, after_json=after_json,
                      at=at.astimezone(timezone.utc))


def parse_scope(project, client_id) -> tuple[str, str]:
    """Exactly one of ``project`` (a slug) or ``client_id`` (a client
    ``public_id``) names where an entry lives."""
    if (project is None) == (client_id is None):
        raise InvalidInput("an audit entry belongs to exactly one of a project "
                           "or a client.")
    return (SCOPE_PROJECT, project) if project is not None else (SCOPE_CLIENT, client_id)
