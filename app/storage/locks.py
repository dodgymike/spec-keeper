"""Shared, backend-neutral semantics for advisory resource leases (LOCK-2/LOCK-3).

Both adapters import from here so the *rules* — TTL clamping, and the derivation
of a lease's EFFECTIVE state from its stored state plus its expiry — have exactly
ONE implementation. Two independent re-derivations, one per adapter, is precisely
how the parity bugs in ``CLAUDE.md`` ("Backend parity") get written.

Why an *effective* state at all
-------------------------------
Expiry is enforced INLINE by the conditional write on every acquire
(``AGENT_MUTEX_DEEPDIVE.md`` §4.6) — never by a sweep. The persisted ``state``
column/attribute is therefore only hygiene, and whether a given expired lease has
already been flipped to ``expired`` depends on whether a reaper happened to run.
On Postgres a reaper can flip it; on DynamoDB the ``ttl`` attribute only ever
*deletes* (GC, lag up to ~48 h, ``infra/terraform/dynamodb.tf:196-203``). If
callers saw the raw stored state, the SAME lease would read ``active`` on one
backend and ``expired`` on the other purely as a function of sweep timing. So
every read path reports ``effective_state``: an ``active`` row whose
``expires_at`` has passed reads ``expired`` on BOTH backends, immediately and
deterministically.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..models import (
    LOCK_ACTIVE,
    LOCK_BROKEN,
    LOCK_EXPIRED,
    LOCK_RELEASED,
    LOCK_STATES,
)

__all__ = [
    "LOCK_FENCE_NAMESPACE",
    "LOCK_ACTIVE",
    "LOCK_RELEASED",
    "LOCK_EXPIRED",
    "LOCK_BROKEN",
    "LOCK_STATES",
    "DEFAULT_TTL_SECONDS",
    "MAX_TTL_SECONDS",
    "clamp_ttl",
    "as_utc",
    "effective_state",
    "is_live",
    "expiry_epoch",
]

# The counter namespace the monotonic fence is allocated from (§4.2).
#
# ONE project-global namespace, not one per resource: fencing only requires the
# fence to strictly increase across successive acquisitions of the SAME resource,
# which a project-global monotone counter trivially satisfies. Per-resource
# namespaces would create an unbounded set of counter items for no added
# guarantee. Accepted trade-off: fences are not dense per resource (resource A
# may see 7, 19, 44) — irrelevant, only ordering matters.
#
# The fence comes from the counter PRIMITIVE directly — the ``_next_change_seq``
# pattern (``app/services.py`` / ``DynamoBackend._next_change_seq``) — and NEVER
# from ``reserve_number()``, which writes a Reservation audit row + an Event per
# call and would pollute ``GET /reservations`` (and burn 2 extra WCU) on every
# single acquire. Never read-max-plus-one on either backend.
LOCK_FENCE_NAMESPACE = "lock-fence"

# §4.5 fallbacks. The Postgres adapter reads the live Flask config
# (LOCK_DEFAULT_TTL / LOCK_MAX_TTL); the DynamoDB adapter reads os.environ, as it
# does for every other setting. Both fall back to these, so the two backends
# clamp identically even with nothing configured.
#
# The default is deliberately SHORTER than LEASE_DEFAULT_TTL=1800: a task lease
# blocks only that task, a resource lease blocks every agent that needs the
# resource. The max is a hard cap so one runaway agent cannot park `deploy:prod`
# for a day. An over-long request is CLAMPED, never rejected (§4.5), and the
# granted ttl_seconds is reported back so the caller learns what it actually got.
DEFAULT_TTL_SECONDS = 900     # 15 min
MAX_TTL_SECONDS = 3600        # 1 h


def clamp_ttl(ttl: int | None, *, default: int, maximum: int) -> int:
    """Resolve and clamp a requested TTL into ``1..maximum`` seconds.

    ``None`` -> ``default``. Above ``maximum`` -> ``maximum`` (clamped, not
    rejected). At or below zero -> 1, so a lease is never born already expired
    (which would make an acquire instantly stealable and the CHECK constraint
    ``ttl_seconds > 0`` unsatisfiable)."""
    resolved = default if ttl is None else int(ttl)
    if resolved > maximum:
        resolved = maximum
    if resolved < 1:
        resolved = 1
    return resolved


def as_utc(value: datetime | None) -> datetime | None:
    """Normalise a timestamp to an aware UTC ``datetime``.

    Naive input is *interpreted* as UTC (everything this app stores is UTC), so a
    row read back from a legacy/naive column still compares correctly against
    ``datetime.now(timezone.utc)`` instead of raising ``TypeError``."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def effective_state(state: str, expires_at: datetime | None,
                    now: datetime | None = None) -> str:
    """The state a caller observes: ``active`` decays to ``expired`` past expiry.

    ``released`` and ``broken`` are terminal and pass through unchanged — an
    explicitly released lease must never be reported as merely ``expired``."""
    if state != LOCK_ACTIVE:
        return state
    now = as_utc(now) or datetime.now(timezone.utc)
    exp = as_utc(expires_at)
    if exp is None or exp <= now:
        return LOCK_EXPIRED
    return LOCK_ACTIVE


def is_live(state: str, expires_at: datetime | None,
            now: datetime | None = None) -> bool:
    """True iff the lease is held right now (``active`` AND not yet expired).

    This is the single predicate behind "is this resource taken?" — the 409 vs
    204 decision on release, and the default filter on list."""
    return effective_state(state, expires_at, now) == LOCK_ACTIVE


# DynamoDB `ttl` grace: how long past `expires_at` the item is retained before
# the table's TTL sweeper may delete it (`ttl` attribute, dynamodb.tf:200-203).
#
# GC ONLY — never correctness. Two reasons for the grace rather than
# ttl == expires_at: (1) TTL deletion lags up to ~48 h anyway, so a tight value
# buys nothing; (2) a dead lease's holder/fence is the forensic record LOCK-7
# reports on, and on Postgres the row is retained indefinitely. A generous grace
# keeps `include_expired` listings equivalent on both backends over any realistic
# observation window.
_TTL_GRACE = timedelta(days=7)


def expiry_epoch(expires_at: datetime) -> int:
    """Unix epoch seconds for the DynamoDB ``ttl`` attribute (expiry + grace)."""
    return int((as_utc(expires_at) + _TTL_GRACE).timestamp())
