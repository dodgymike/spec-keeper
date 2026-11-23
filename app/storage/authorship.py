"""Verified authorship for notes and events (BOARDS_DEEPDIVE L8; ACCESS-7,
human decision b139a8f3 option (a), 2026-11-21).

Shared by BOTH storage adapters, so the rule cannot diverge. Both follow the
status interval's ``actor_sub`` / ``actor_label`` pattern: one VERIFIED value,
read only from the validated token on ``g`` (``helpers.current_identity``,
never a body or header), and one ASSERTED display label.

* **Notes** (the decision): ``author`` is the verified caller (the token's
  ``username``, else its ``sub``; on the deployed email-username pool the
  username IS the sub, an opaque uuid); ``author_label`` is the ``author`` the
  request sent, unverified. A read-only gate's verdict posted by its caller
  keeps the gate's name in the label. Without a verified token (auth off,
  static ``API_KEYS``, CLI) ``author`` is the asserted value, as before L8.
* **Events**: ``agent`` stays the ASSERTED value, exactly as before L8, and
  the verified caller's ``sub`` is the new ``agent_sub``. Not a verified
  ``agent``: ``claimed`` / ``completed`` events start and stop a person's
  automatic timer (TIME-5), so a verified actor with a timestamp is per-person
  time, which the events read shows only to billing holders or the caller
  themselves (TIME-4, as status history does).

``DERIVE`` is the default of the copier-only keyword parameters
(``author_label=`` / ``agent_sub=``): a trusted offline copier
(``scripts/copy_backend.py``) passes the source row's value through instead.
No HTTP schema can reach those parameters.
"""
from __future__ import annotations

#: "Derive from the request" (the default). Anything else is a value copied
#: verbatim by a trusted out-of-request caller.
DERIVE = object()


def _identity() -> dict:
    try:
        from flask import has_request_context
        if not has_request_context():
            return {}
        from ..helpers import current_identity
        return current_identity() or {}
    except RuntimeError:  # pragma: no cover - no app context
        return {}


def verified_caller() -> str | None:
    """The verified caller's username (else its ``sub``), or ``None`` when no
    verified token is present (auth off, static keys, no request context)."""
    ident = _identity()
    who = ident.get("username") or ident.get("sub")
    return str(who) if who else None


def verified_sub() -> str | None:
    """The verified caller's ``sub``, or ``None`` without a verified token."""
    sub = _identity().get("sub")
    return str(sub) if sub else None


def note_author(asserted, author_label=DERIVE) -> tuple[str | None, str | None]:
    """``(author, author_label)`` for a note write."""
    label = None if asserted is None else str(asserted)
    author = verified_caller() or label
    if author_label is not DERIVE:  # trusted copier: keep the source's label
        label = author_label
    return author, label


def event_agent_sub(agent_sub=DERIVE) -> str | None:
    """The ``agent_sub`` an event write stores."""
    return verified_sub() if agent_sub is DERIVE else agent_sub


def matches(flt_value, *stored) -> bool:
    """A notes ``?author=`` filter matches the verified ``author`` OR the
    ``author_label`` (a filter is not authorization: "notes by reviewer" must
    still find a gate's notes posted by its caller)."""
    return any(v is not None and v == flt_value for v in stored)
