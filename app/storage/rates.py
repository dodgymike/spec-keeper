"""Effective-dated billing rates (BILLING-2): the rules both adapters share, so
each has exactly one implementation. ``BOARDS_DEEPDIVE.md`` §8.1; decisions H6
(integer minor units, one currency per client, effective-dated, not
retroactive, managers only, every change audited), H7 (cascade client ->
project -> epic -> task, most specific wins; kinds ``tracked``,
``status:<s>``, ``agent``, the last two off by default) and H8 (the agent rate
defaults to 0). The contract is the "rates (BILLING-2)" block in
``app/storage/base.py``; read it first.

What lives here (no database code):

* ``validate_new`` -- the one validator of a new rate's fields;
* the fixed error messages, safe to return verbatim on both backends;
* ``snapshot`` -- the audit snapshot, built from an explicit field allow-list
  (never the request body or the whole DTO);
* ``chain`` -- the scopes to try, most specific first;
* ``sort_rows`` -- the one history order both adapters return, whatever the
  database collation; ``newest`` -- the reference "rate in force at T" rule.
  The adapters answer that with an indexed read instead, and the parity tests
  check both adapters against ``newest``.

A rate is INSERT-ONLY. Changing a rate is a new row with a later (or, to correct
a mistake, an explicitly back-dated) ``effective_from``; nothing is ever
updated or deleted, and each row has exactly one audit entry (entity ``rate``,
entity id = the rate's ``public_id``, action ``create``). The history of a
scope is therefore its rate rows, read with ``list_rates``.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone

from ..models import RATE_KINDS, RATE_SCOPE_TYPES
from . import clients as CL
from .errors import InvalidInput, NotFound

SCOPE_CLIENT = "client"
SCOPE_PROJECT = "project"
SCOPE_EPIC = "epic"
SCOPE_TASK = "task"
SCOPE_TYPES = frozenset(RATE_SCOPE_TYPES)
#: H7: the order ``resolve_rate`` tries scopes in; the first with a rate wins.
SPECIFICITY = (SCOPE_TASK, SCOPE_EPIC, SCOPE_PROJECT, SCOPE_CLIENT)

KIND_TRACKED = "tracked"
KIND_AGENT = "agent"
KIND_STATUS_PREFIX = "status:"
KINDS = frozenset(RATE_KINDS)

#: Largest accepted amount, in minor units per hour. Far below BIGINT and below
#: 2**53, so the value is exact in JSON clients too; no real rate comes near it.
MAX_AMOUNT_MINOR_PER_HOUR = 10 ** 12
#: ``effective_from`` must fall in these years (as report ranges do), so a
#: typo like year 20260 cannot shadow every later rate.
_YEAR_MIN, _YEAR_MAX = 2000, 2999

_FIELDS = frozenset({"scope_type", "scope_id", "rate_kind",
                     "amount_minor_per_hour", "currency", "effective_from"})
_REQUIRED = _FIELDS - {"effective_from"}

#: Fixed messages. None names an id, an amount or the client's currency.
RATE_NO_CLIENT = ("This scope has no client, so a rate on it has no currency. "
                  "Set a client on it (or on the project) first.")
RATE_CURRENCY_MISMATCH = "Rate currency must be the client's currency."
RATE_UNKNOWN_FIELD = ("A rate accepts only scope_type, scope_id, rate_kind, "
                      "amount_minor_per_hour, currency and effective_from.")
#: ``resolve_rate`` names a client the project is not attached to (security
#: P2-1): never read another client's rates through this project.
RATE_CLIENT_NOT_ATTACHED = "client_id is not a client attached to this project."
#: BILLING-3: a keyed create names the project whose partition holds the record.
RATE_IDEM_NEEDS_PROJECT = ("An idempotent rate create needs the project its "
                           "Idempotency-Key is recorded under.")
#: The idempotency endpoint prefix of a rate create (``create_idem_endpoint``).
CREATE_ENDPOINT = "rate-create"
EPIC_NOT_FOUND = "Epic not found."
TASK_NOT_FOUND = "Task not found."


def create_idem_endpoint(sub: str, scope_type: str, scope_id: str) -> str:
    """The idempotency endpoint of a rate create (BILLING-3), scoped by the
    creator AND the scope (the ``timers.start_idem_endpoint`` pattern): a key
    reused by another person, or for another scope, misses the stored record
    and takes a real write. Hashed, so it is a fixed 76 characters on both
    backends whatever the ids."""
    digest = hashlib.sha256(
        f"{sub}\x00{scope_type}\x00{scope_id}".encode("utf-8")).hexdigest()
    return f"{CREATE_ENDPOINT}:{digest}"


def idem_slug(scope_type: str, slug, idempotency_slug) -> str:
    """The project slug a keyed create records its ``Idempotency-Key`` under:
    the rate's own project for a project/epic/task rate (``idempotency_slug``
    must be omitted or equal it), and ``idempotency_slug`` for a client rate,
    which has no project of its own (the route's URL project; BILLING-3). The
    scope-versus-slug argument rules are checked here too, so they hold before
    any replay."""
    if scope_type == SCOPE_CLIENT:
        if slug is not None:
            raise InvalidInput("A client rate belongs to no project; "
                               "send no project slug.")
        if idempotency_slug is None:
            raise InvalidInput(RATE_IDEM_NEEDS_PROJECT)
        return idempotency_slug
    if slug is None:
        raise InvalidInput("A project, epic or task rate needs its project slug.")
    if idempotency_slug not in (None, slug):
        raise InvalidInput(RATE_IDEM_NEEDS_PROJECT)
    return slug


def _canonical_uuid(v) -> bool:
    try:
        return isinstance(v, str) and str(uuid.UUID(v)) == v
    except (ValueError, AttributeError, TypeError):
        return False


def require_kind(kind) -> str:
    if kind not in KINDS:
        raise InvalidInput("rate_kind must be 'tracked', 'agent' or "
                           "'status:<task status>'.")
    return kind


def require_scope_type(scope_type) -> str:
    if scope_type not in SCOPE_TYPES:
        raise InvalidInput("scope_type must be one of: "
                           + ", ".join(RATE_SCOPE_TYPES) + ".")
    return scope_type


def require_at(at, field: str = "at") -> datetime:
    if not isinstance(at, datetime) or at.tzinfo is None:
        raise InvalidInput(f"{field} must be an aware datetime.")
    at = at.astimezone(timezone.utc)
    if not _YEAR_MIN <= at.year <= _YEAR_MAX:
        raise InvalidInput(f"{field} must be in the years {_YEAR_MIN}-{_YEAR_MAX}.")
    return at


def scope_id_ok(scope_id) -> bool:
    """True iff ``scope_id`` is a canonical lowercase uuid."""
    return _canonical_uuid(scope_id)


def require_scope_id(scope_type: str, scope_id) -> str:
    """A scope id is a canonical lowercase uuid; anything else is the scope's
    fixed 404 (it can name nothing, and must never reach a DynamoDB key)."""
    if _canonical_uuid(scope_id):
        return scope_id
    raise NotFound(not_found_message(scope_type))


def require_optional_id(v, field: str) -> str | None:
    if v is None or _canonical_uuid(v):
        return v
    raise InvalidInput(f"{field} must be a canonical lowercase uuid.")


def not_found_message(scope_type: str, slug: str | None = None) -> str:
    if scope_type == SCOPE_CLIENT:
        return CL.CLIENT_NOT_FOUND
    if scope_type == SCOPE_EPIC:
        return EPIC_NOT_FOUND
    if scope_type == SCOPE_TASK:
        return TASK_NOT_FOUND
    return f"Project '{slug}' not found." if slug else "Project not found."


def validate_new(data) -> dict:
    """Validate a new rate's fields; returns a NEW dict. Raises ``InvalidInput``
    (422) for a bad field and ``NotFound`` (404) for a malformed scope id.
    ``effective_from`` is optional (default: the write's own time, i.e. not
    retroactive); an explicit past value is an audited back-dated correction."""
    if not isinstance(data, dict):
        raise InvalidInput("A rate must be an object.")
    if set(data) - _FIELDS:  # fixed text: never echo caller-chosen keys
        raise InvalidInput(RATE_UNKNOWN_FIELD)
    missing = _REQUIRED - set(data)
    if missing:
        raise InvalidInput("Missing rate field(s): " + ", ".join(sorted(missing)) + ".")
    scope_type = require_scope_type(data["scope_type"])
    amount = data["amount_minor_per_hour"]
    if (isinstance(amount, bool) or not isinstance(amount, int)
            or not 0 <= amount <= MAX_AMOUNT_MINOR_PER_HOUR):
        raise InvalidInput("amount_minor_per_hour must be an integer from 0 to "
                           f"{MAX_AMOUNT_MINOR_PER_HOUR} (minor units, never a float).")
    try:
        currency = CL.validate_currency(data["currency"])
    except ValueError as exc:
        raise InvalidInput(str(exc)) from None
    eff = data.get("effective_from")
    clean = {
        "scope_type": scope_type,
        "rate_kind": require_kind(data["rate_kind"]),
        "amount_minor_per_hour": amount,
        "currency": currency,
        "effective_from": None if eff is None else require_at(eff, "effective_from"),
    }
    clean["scope_id"] = require_scope_id(scope_type, data["scope_id"])
    return clean


def check_currency(clean: dict, client_currency: str | None) -> None:
    """``client_currency`` is the scope's effective client's currency at write
    time (``None``: the scope has no client). Checked, never stored back."""
    if client_currency is None:
        raise InvalidInput(RATE_NO_CLIENT)
    if clean["currency"] != client_currency:
        raise InvalidInput(RATE_CURRENCY_MISMATCH)


def snapshot(rate) -> dict:
    """The audit ``after`` snapshot of a new rate: an explicit allow-list of its
    fields (no free text, no actor: the entry's ``actor_sub`` is the creator).
    Timestamps are fixed-width UTC strings so both backends store equal JSON."""
    return {
        "public_id": rate.public_id,
        "scope_type": rate.scope_type,
        "scope_id": rate.scope_id,
        "rate_kind": rate.rate_kind,
        "amount_minor_per_hour": int(rate.amount_minor_per_hour),
        "currency": rate.currency,
        "effective_from": ts(rate.effective_from),
        "created_at": ts(rate.created_at),
    }


def ts(dt: datetime) -> str:
    """Fixed-width sortable UTC: ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` (the DynamoDB
    key form, ``keys.interval_ts``)."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def chain(*, task_id=None, epic_id=None, project_id=None, client_id=None):
    """``[(scope_type, scope_id), ...]`` most specific first, skipping ``None``."""
    ids = {SCOPE_TASK: task_id, SCOPE_EPIC: epic_id, SCOPE_PROJECT: project_id,
           SCOPE_CLIENT: client_id}
    return [(s, ids[s]) for s in SPECIFICITY if ids[s] is not None]


def _order_key(r):
    return (r.effective_from, r.created_at, r.public_id)


def sort_rows(rows):
    """The ONE history order on both backends: by scope type, scope id, kind,
    then ``(effective_from, created_at, public_id)`` ascending. Sorted here,
    in Python, so a Postgres collation can never reorder it."""
    return sorted(rows, key=lambda r: (r.scope_type, r.scope_id, r.rate_kind,
                                       *_order_key(r)))


def newest(rows, at: datetime):
    """The rate in force at ``at`` among ``rows`` of ONE scope and kind: the
    newest ``effective_from <= at``, ties broken by the newest ``(created_at,
    public_id)`` (a same-instant correction wins). ``None`` when none is."""
    live = [r for r in rows if r.effective_from <= at]
    return max(live, key=_order_key) if live else None
