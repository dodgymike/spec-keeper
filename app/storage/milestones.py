"""SPRINT-2: shared rules for the Milestone entity (``SPRINTS_DEEPDIVE.md`` §4.1).

A milestone is a per-project target ("Client X brand refresh v1") that sprints
(SPRINT-3) aim at. This module holds everything both adapters must agree on so
the two backends behave identically: field validation, fixed messages, the
patchable field set, the list order and the actor-label cap.

* ``key`` matches :data:`KEY_RE` (no ``#``, so it is safe inside a DynamoDB
  sort key, L5), is unique per project and IMMUTABLE.
* ``state`` is ``open`` or ``closed``. Whether a milestone may close while a
  sprint still targets it is SPRINT-4's rule (sprints do not exist yet).
* ``version`` starts at 1 and every update bumps it; ``expected_version`` (a
  parsed ``If-Match``) that does not match is ``VersionConflict`` (412).
* No delete (close it instead); a project delete takes its milestones.
* Actors come from the verified identity, never the body: the caller passes
  ``actor_sub``/``actor_label``; both are nullable (open local mode).
"""
from __future__ import annotations

import re
from datetime import date, datetime

from .errors import Conflict, InvalidInput, NotFound, VersionConflict

#: The key shape. Shared with sprints (SPRINT-3).
#: Always applied with ``fullmatch``: ``$`` alone also matches before a final
#: newline, which Postgres's CHECK would refuse (a parity break).
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
KEY_MESSAGE = ("key must be 1-64 characters: letters, digits, '.', '_' or '-', "
               "starting with a letter or digit.")
STATE_OPEN = "open"
STATE_CLOSED = "closed"
STATES = (STATE_OPEN, STATE_CLOSED)
TITLE_MAX = 500
DESCRIPTION_MAX = 20000
#: ``created_by_sub``/``created_by_label`` caps (display/audit only).
ACTOR_MAX = 256
#: The fields an update may change. ``key`` is immutable; ``version`` and the
#: timestamps are server-owned.
PATCHABLE = ("title", "description", "due_date", "state")
_CREATE_FIELDS = ("key", *PATCHABLE)


def not_found() -> NotFound:
    """The fixed 404. Never echoes the identifier (it may be arbitrary text)."""
    return NotFound("Milestone not found.")


def duplicate(key: str) -> Conflict:
    return Conflict(f"Milestone '{key}' already exists.")


def version_conflict(current: int, expected: str) -> VersionConflict:
    return VersionConflict(
        f"Version conflict: milestone is at v{current}, you sent If-Match "
        f"{str(expected)[:32]!r}. Re-read and retry.")


def check_version(current: int, expected: str | None) -> None:
    if expected is not None and str(current) != str(expected):
        raise version_conflict(current, expected)


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def public_id_ok(ident) -> bool:
    """A canonical lowercase uuid. Both adapters resolve ``ident`` as a KEY
    first and, only if no key matches and it has this shape, as a
    ``public_id``: a key may itself look like a uuid (``KEY_RE`` allows it)."""
    return isinstance(ident, str) and _UUID_RE.fullmatch(ident) is not None


def key_ok(key) -> bool:
    return isinstance(key, str) and KEY_RE.fullmatch(key) is not None


def require_key(key) -> str:
    if not key_ok(key):
        raise InvalidInput(KEY_MESSAGE)
    return key


def require_storable(name: str, v: str) -> str:
    """Refuse text one backend cannot store: Postgres ``text`` rejects NUL, and a
    lone surrogate cannot be encoded as UTF-8 (a 500 on Postgres, stored as-is on
    DynamoDB Local) -- a parity break, so both answer 422 here (SPRINT-4)."""
    if "\x00" in v:
        raise InvalidInput(f"{name} must not contain NUL characters.")
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidInput(f"{name} must be valid Unicode text (no lone surrogates).") from None
    return v


def _title(v) -> str:
    if not isinstance(v, str) or not v.strip():
        raise InvalidInput("title is required and must be a non-empty string.")
    require_storable("title", v)
    if len(v) > TITLE_MAX:
        raise InvalidInput(f"title must be at most {TITLE_MAX} characters.")
    return v


def _description(v):
    if v is None:
        return None
    if not isinstance(v, str):
        raise InvalidInput("description must be a string or null.")
    require_storable("description", v)
    if len(v) > DESCRIPTION_MAX:
        raise InvalidInput(f"description must be at most {DESCRIPTION_MAX} characters.")
    return v


def _due_date(v):
    if v is None:
        return None
    if isinstance(v, datetime):  # a datetime IS a date subclass: refuse it
        raise InvalidInput("due_date must be a calendar date (YYYY-MM-DD).")
    if isinstance(v, date):
        return v
    if isinstance(v, str) and len(v) == 10:
        try:
            return date.fromisoformat(v)
        except ValueError:
            pass
    raise InvalidInput("due_date must be a calendar date (YYYY-MM-DD).")


def _state(v) -> str:
    if v not in STATES:
        raise InvalidInput("state must be 'open' or 'closed'.")
    return v


_CHECKS = {"title": _title, "description": _description,
           "due_date": _due_date, "state": _state}


def _unknown(fields) -> InvalidInput:
    """Bounded echo: at most 5 names, 64 characters each."""
    names = sorted(str(f)[:64] for f in fields)[:5]
    more = "" if len(fields) <= 5 else ", ..."
    return InvalidInput(f"Unknown milestone field(s): {', '.join(names)}{more}.")


def validate_new(data: dict) -> dict:
    """The clean create fields: ``key`` and ``title`` required, ``state``
    defaults to ``open``. Unknown fields are ``InvalidInput``."""
    if not isinstance(data, dict):
        raise InvalidInput("A milestone must be an object.")
    unknown = set(data) - set(_CREATE_FIELDS)
    if unknown:
        raise _unknown(unknown)
    clean = {"key": require_key(data.get("key")), "title": _title(data.get("title"))}
    clean["description"] = _description(data.get("description"))
    clean["due_date"] = _due_date(data.get("due_date"))
    clean["state"] = _state(data.get("state", STATE_OPEN))
    return clean


def validate_patch(patch: dict) -> dict:
    """The clean update fields (any subset of :data:`PATCHABLE`). ``key`` is
    immutable; anything else is ``InvalidInput``. ``title``/``state`` may not
    be null; ``description``/``due_date`` may (clears them)."""
    if not isinstance(patch, dict):
        raise InvalidInput("A milestone update must be an object.")
    if "key" in patch:
        raise InvalidInput("A milestone key cannot be changed.")
    unknown = set(patch) - set(PATCHABLE)
    if unknown:
        raise _unknown(unknown)
    return {k: _CHECKS[k](v) for k, v in patch.items()}


def actor(value) -> str | None:
    """Cap an actor value; empty -> ``None``."""
    if value is None:
        return None
    text = str(value)[:ACTOR_MAX]
    return text or None


def require_state_filter(state):
    if state is not None and state not in STATES:
        raise InvalidInput("state must be 'open' or 'closed'.")
    return state


def sort_rows(rows):
    """List order, identical on both backends: by ``key`` (unique per project)."""
    return sorted(rows, key=lambda m: m.key)
