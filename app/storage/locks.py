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

import functools
import hashlib
import json
import logging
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
    "LOCK_ACQUIRE_ENDPOINT",
    "acquire_idem_endpoint",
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
    "LOCK_EVENT_LEVELS",
    "acquire_event",
    "log_lock_event",
    "log_acquire",
    "log_renew",
    "log_release",
    "log_break",
    "log_expired",
    "log_reaped",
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

# The idempotency "endpoint" discriminator for acquire, and the scoping applied
# to it. Both adapters call ``acquire_idem_endpoint`` so the scope is derived
# ONCE — a second re-derivation per adapter is exactly the parity bug this
# module exists to prevent, and here it would be a silent MUTEX bug rather than
# a cosmetic one.
LOCK_ACQUIRE_ENDPOINT = "lock-acquire"


def acquire_idem_endpoint(holder: str, resource: str) -> str:
    """The idempotency endpoint for an acquire, scoped to ``(holder, resource)``.

    Why scope at all
    ----------------
    A stored replay keyed on ``(project, "lock-acquire", key)`` alone is fine for
    a number dispenser and BROKEN for a mutex. One agent reusing a single
    ``Idempotency-Key`` across two different resources would be replayed the
    first lease's ``201`` and walk away believing it holds a lease on the second
    resource that it never acquired; a second agent reusing the same key would be
    handed a ``201`` naming a foreign holder. Folding both into the endpoint makes
    a replay only ever able to return the caller's OWN lease on the resource it
    actually asked for — every other combination misses the stored row and takes
    the real conditional write, so the 409 it deserves.

    Why it is HASHED rather than concatenated
    -----------------------------------------
    The scope has to be bounded, because on both backends it lands inside an
    INDEXED key, not a free text column:

    * DynamoDB — the item's sort key is ``IDEM#<endpoint>#<key>``
      (``app/storage/keys.py:idempotency_sk``) and a sort key is capped at **1024
      bytes**. A plain ``lock-acquire:<holder>:<resource>`` reaches
      ``12 + 1 + 512 + 1 + 1019 = 1545`` bytes — ``LOCK_HOLDER_MAX_LEN``
      (``app/schemas.py``) bounds holder at 200 CHARACTERS, and holder is now
      ALSO byte-bounded by ``LOCK_HOLDER_MAX_BYTES`` (512 bytes — a POLICY bound,
      not derived from ``resource``'s own byte cap; see that constant's docstring
      in ``app/schemas.py``), so a multi-byte holder is now at most 512 bytes,
      down from the 800 the character cap alone permitted. Still well over the
      1024-byte cap before the client's key is even appended, and DynamoDB
      rejects it with a ``ValidationException`` (a 503, not a lease). This is the
      HARD constraint, and it is what forced hashing.

      Even an EMPTY holder does not save it: ``resource`` alone accounts for
      ``12 + 1 + 0 + 1 + 1019 = 1033 > 1024``. So hashing stays mandatory
      regardless of what ``holder`` is bounded to — shrinking the holder cap
      further would not let a future reader reopen this decision.
    * Postgres — ``endpoint``/``key`` are ``sa.Text``, but the
      ``uq_idempotency(project_id, endpoint, key)`` UNIQUE constraint is a btree,
      whose index entries cap near **2704 bytes** (⅓ of an 8 KiB page). This
      bound is DATA-DEPENDENT, not a clean threshold: entries may be compressed,
      so a long but compressible key can slip under it while an incompressible
      one of the same length fails. Postgres was never the binding constraint —
      but "fails only for some inputs" is a worse contract than a fixed size.

    So concatenating would move the LOCK-4 length problem rather than solve it,
    and would break the two backends at different thresholds with different
    errors — a parity violation on its own. A SHA-256 digest keeps the endpoint a
    fixed 77 chars (``"lock-acquire:" + 64 hex``) on both backends regardless of
    input, which is what makes the observable behaviour identical.

    The digest is a collision-resistance device, not a secret: it never leaves
    the storage layer and is never returned to a caller.

    The encoding is LENGTH-PREFIXED, not merely separator-joined, so the two
    fields cannot alias onto one another: ``(holder="a:b", resource="c")`` and
    ``(holder="a", resource="b:c")`` must hash differently. A bare separator
    would only achieve that if the separator were impossible in BOTH fields, and
    it is not — ``resource`` is charset-restricted (``LOCK_RESOURCE_PATTERN``,
    ``app/schemas.py``) but ``holder`` is validated for LENGTH ONLY, so a holder
    containing the separator would make the join ambiguous. Prefixing the
    holder's length makes the encoding injective for arbitrary input, which is
    what lets this function promise safety to any caller rather than only to the
    HTTP layer that happens to validate its inputs today.
    """
    payload = f"{len(holder)}\x00{holder}\x00{resource}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{LOCK_ACQUIRE_ENDPOINT}:{digest}"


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


# --------------------------------------------------------------------------- #
# Observability (LOCK-7)
# --------------------------------------------------------------------------- #
#
# WHY THIS LIVES HERE, next to the semantics rather than in either adapter: a lock
# transition is only *classifiable* in the storage layer (only it can see the lease
# that a steal displaced), but a log line that differs between the two backends is
# the same class of parity bug as a behaviour that differs. One formatter and one
# classifier, called by both adapters, makes divergence impossible by construction
# rather than by review.
#
# WHAT THIS IS NOT: it is not an audit trail and nothing depends on it. These lines
# are emitted AFTER the authoritative conditional write has already committed, they
# are never awaited, and a logging failure cannot change the outcome of an acquire.
# The durable record of a lease is the row/item itself (holder + fence + state);
# the durable record of a force-break is task 47cf218b's job, not this one.
_log = logging.getLogger(__name__)

#: The lease-lifecycle taxonomy and the level each transition is worth.
#:
#: The levels ARE the design. Only two transitions mean something went wrong, and
#: they are the only two above INFO:
#:
#:  * ``lock_stolen``  — a DIFFERENT holder took over a lease whose TTL had already
#:    run out. Someone died, hung, or stopped heartbeating while holding the
#:    resource; a second agent has now started work the first may believe it is
#:    still doing. Note ``lock_recovered`` (same holder re-taking its own lapsed
#:    lease) is deliberately NOT this: see ``acquire_event``.
#:  * ``lock_broken``  — a human overrode a lease with the admin escape hatch.
#:    Privileged, rare, and the one transition an agent must never cause.
#:
#: ``lock_expired`` (found stale by the sweep) sits at WARNING too, one notch of
#: nuance below: it means a holder never released, but nobody has collided with it.
#:
#: Heartbeats are DEBUG on purpose: a renew fires every TTL/3 for the whole life of
#: a deploy wave, so at INFO it would drown the two lines that matter. Likewise an
#: idempotent re-acquire, which is just a heartbeat by another route. A normal
#: acquire/release pair stays at INFO — rare enough to be a useful timeline, quiet
#: enough not to be noise.
#:
#: Consequence worth knowing before hunting for missing lines: nothing in ``app/``
#: configures a log level, so under the deployed Lambda's default the DEBUG
#: transitions (``lock_renewed``, ``lock_reacquired``) are NOT emitted at all. That
#: is the intent — they exist for a local run or a deliberately lowered level, not
#: for production log volume.
LOCK_EVENT_LEVELS = {
    "lock_acquired": logging.INFO,
    "lock_reacquired": logging.DEBUG,
    "lock_recovered": logging.INFO,
    "lock_stolen": logging.WARNING,
    "lock_renewed": logging.DEBUG,
    "lock_released": logging.INFO,
    "lock_broken": logging.WARNING,
    "lock_expired": logging.WARNING,
    "lock_reaped": logging.INFO,
}


#: Cap on any single logged string value. ``reason`` (force-break) and ``note``
#: accept up to ``MAX_TEXT_LEN`` = 16 KiB, and a 16 KiB WARNING is log-ingestion
#: cost and an unreadable record, not observability. Chosen ABOVE
#: ``LOCK_RESOURCE_MAX_LEN`` (500) and ``LOCK_HOLDER_MAX_LEN`` (200) on purpose, so
#: the two fields a human uses to identify *which* lease this was are never
#: truncated — two resources sharing a truncated prefix would be indistinguishable
#: in the log, which is a forensic own-goal. In practice only ``reason`` is ever cut.
_VALUE_MAX_CHARS = 512


def _value(value):
    """Coerce one field to a bounded, JSON-serialisable value.

    Ints and bools pass through as JSON numbers/booleans, so a consumer can compare
    them numerically instead of parsing text. Timestamps become aware-UTC ISO
    strings. Everything else becomes a string, truncated to ``_VALUE_MAX_CHARS``."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, datetime):
        return as_utc(value).isoformat()
    text = str(value)
    if len(text) > _VALUE_MAX_CHARS:
        text = text[:_VALUE_MAX_CHARS] + "...[truncated]"
    return text


def _as_int(value):
    """``int`` or ``None`` — coercion belongs INSIDE the contained helpers, never at
    a call site, where an odd value would raise after the write has committed.
    Accepts a DynamoDB ``Decimal`` as readily as an ``int``."""
    return None if value is None else int(value)


def _ts(value):
    """A datetime or ``None``, from either adapter's raw representation.

    Postgres hands back a ``datetime``; DynamoDB stores an ISO-8601 string. Parsing
    the string HERE rather than at the call site keeps the coercion inside the
    containment guard — a malformed stored timestamp (a console edit, a restore, a
    future importer) then costs one log line instead of turning a committed acquire
    into a 500 for a caller that actually holds the lease."""
    if value is None or isinstance(value, datetime):
        return as_utc(value)
    return as_utc(datetime.fromisoformat(str(value)))


def _never_raises(fn):
    """Contain a telemetry helper so it can lose a line but never a lease.

    Every one of these runs AFTER its caller's authoritative conditional write has
    committed. An exception escaping would hand the caller a 500 for a lease it
    actually HOLDS — and a holder that believes its acquire failed never releases,
    wedging the resource for a full TTL. That is precisely the failure this whole
    primitive exists to prevent, so it must not be reachable from a log line. The
    guard wraps the classification and coercion too, not just the emit: those run on
    values read back from a row/item and are the likelier thing to surprise us."""
    @functools.wraps(fn)
    def guarded(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 — telemetry may lose a line, never a lease
            try:
                _log.exception("lock telemetry failed in %s", fn.__name__)
            except Exception:  # noqa: BLE001 — logging itself failed; nothing left
                pass
        return None
    return guarded


@_never_raises
def log_lock_event(event: str, *, project: str, **fields) -> None:
    """Emit ONE line for a lease transition, as a single JSON object.

    Shape: ``{"lock_event": "lock_stolen", "project": "spec-server", "resource":
    ..., ...}``, with ``lock_event`` always first and ``None`` fields dropped so a
    record carries only what applies to its event.

    JSON rather than ``key=value``, for one security reason that outweighs
    greppability: `resource`, `holder` and `reason` are all caller-supplied text,
    and `LOCK_RESOURCE_PATTERN` permits ``=``. In a ``key=value`` line a caller
    could name a resource ``lock_event=lock_stolen`` and manufacture a spurious
    steal alarm — or flood them until the operator stops trusting the one signal
    this task exists to deliver. Encoded as JSON, a value's own quotes come back
    escaped (``\\"``), so no field value can ever produce the byte sequence that
    identifies a real field, and ``$.lock_event`` matches the field and only the
    field. ``ensure_ascii`` (the default) additionally escapes every non-ASCII
    character, which is what neutralises U+2028/U+2029 — line terminators some log
    viewers split on that a bare "escape control characters" pass would miss.

    ALERTING CONTRACT: match on the ``lock_event`` FIELD (a JSON metric filter, or
    ``parse``/``fields`` in Logs Insights). Do NOT alarm on a bare substring: a
    substring filter is not anchored to a field and, unlike this encoding, reads
    caller-controlled text as if it were one. The field name is a stable external
    contract — renaming it silently breaks alerting that lives outside this repo."""
    record = {"lock_event": event, "project": _value(project)}
    for key, value in fields.items():
        if value is not None:
            record[key] = _value(value)
    _log.log(LOCK_EVENT_LEVELS.get(event, logging.INFO), "%s", json.dumps(record))


def acquire_event(*, is_new: bool, holder: str | None = None,
                  prior_holder: str | None = None, prior_state: str | None = None,
                  prior_expires_at: datetime | None = None,
                  now: datetime | None = None) -> str:
    """Classify a SUCCESSFUL acquire as fresh / re-acquire / recovery / steal.

    This function is the only thing standing between an operator and alert fatigue,
    so it separates three things a cruder "did it take over an expired lease?" test
    would lump together as one WARNING:

    * ``lock_stolen`` — a DIFFERENT holder took over an expired lease. Two agents
      were candidates for the same resource and the first one is unaccounted for:
      the collision case, and the only one worth paging on.
    * ``lock_recovered`` — the SAME holder re-took its OWN lapsed lease. Protocol
      sloppiness (work outran the TTL and the heartbeat was missed) but nothing
      collided, and it is the commonest benign way a lease expires. Paging on this
      would train the operator to ignore ``lock_stolen``, which is the one signal
      this whole feature exists to deliver — so it is INFO.
    * ``lock_acquired`` — free, or the prior lease was ``released``/``broken``,
      i.e. its holder gave it up on purpose. Nothing to see.

    Deliberately keyed on the EFFECTIVE prior state, not the persisted one, so the
    classification cannot depend on whether a reaper happened to have flipped the
    row to ``expired`` first — otherwise the same steal would log ``lock_stolen``
    on an unswept backend and ``lock_acquired`` on a swept one, which is exactly
    the parity trap ``effective_state`` exists to close."""
    if not is_new:
        return "lock_reacquired"
    if prior_state is None:
        return "lock_acquired"
    if effective_state(prior_state, prior_expires_at, now) != LOCK_EXPIRED:
        return "lock_acquired"
    return "lock_recovered" if prior_holder == holder else "lock_stolen"


@_never_raises
def log_acquire(project: str, lock, *, prior_holder: str | None = None,
                prior_fence=None, prior_state: str | None = None,
                prior_expires_at: datetime | None = None,
                now: datetime | None = None) -> None:
    """Log the outcome of a successful acquire (``lock`` is the resulting DTO).

    A steal or a self-recovery additionally carries the displaced holder, BOTH
    fences and ``overdue_seconds`` — how long the dead lease had been past its TTL.
    That number is the one an operator actually needs: a few seconds overdue means
    the TTL is too short for the work (raise it, or heartbeat faster), while minutes
    or hours overdue means the holder is wedged or gone.

    Raw values are welcome — the timestamp and integer coercions happen HERE, inside
    the containment guard, because they run on values read back from a row/item and
    a surprise in one of them must not reach a caller that already holds the lease."""
    prior_expires_at = _ts(prior_expires_at)
    event = acquire_event(is_new=lock.is_new, holder=lock.holder,
                          prior_holder=prior_holder, prior_state=prior_state,
                          prior_expires_at=prior_expires_at, now=now)
    fields = {
        "resource": lock.resource,
        "holder": lock.holder,
        "fence": lock.fence,
        "ttl_seconds": lock.ttl_seconds,
        "expires_at": lock.expires_at,
    }
    if event in ("lock_stolen", "lock_recovered"):
        fields["previous_holder"] = prior_holder
        fields["previous_fence"] = _as_int(prior_fence)
        fields["overdue_seconds"] = _overdue_seconds(prior_expires_at, now)
    log_lock_event(event, project=project, **fields)


def _overdue_seconds(expires_at: datetime | None,
                     now: datetime | None = None) -> int | None:
    """Whole seconds a lease is past its expiry, or ``None`` if it is not."""
    exp = as_utc(expires_at)
    if exp is None:
        return None
    ref = as_utc(now) or datetime.now(timezone.utc)
    overdue = (ref - exp).total_seconds()
    return int(overdue) if overdue >= 0 else None


@_never_raises
def log_renew(project: str, lock) -> None:
    """Log a heartbeat (DEBUG — one per TTL/3 for the life of the lease)."""
    log_lock_event("lock_renewed", project=project, resource=lock.resource,
                   holder=lock.holder, fence=lock.fence,
                   ttl_seconds=lock.ttl_seconds, expires_at=lock.expires_at)


@_never_raises
def log_release(project: str, resource: str, *, holder: str, fence) -> None:
    """Log a clean release. Only the path that actually flipped a live lease logs;
    the idempotent no-op (already gone) is not a transition and stays silent."""
    log_lock_event("lock_released", project=project, resource=resource,
                   holder=holder, fence=_as_int(fence))


@_never_raises
def log_break(project: str, resource: str, *, broken_by: str,
              previous_holder: str | None = None, previous_fence=None,
              previous_state: str | None = None,
              previous_expires_at: datetime | None = None,
              reason: str | None = None, now: datetime | None = None) -> None:
    """Log a force-break: WHO broke it, WHOSE lease it was, and what state that
    lease was in.

    ``previous_state`` is the distinction that matters when reading this later:
    breaking an already-expired or already-RELEASED lease is harmless tidying, while
    breaking a live one yanks a resource out from under an agent that is still
    working and still believes it holds the lease (its next renew will 409 — §4.7).
    So it is the victim's REAL stored state, decayed through ``effective_state`` —
    never assumed to be ``active``. Force-break is unconditional apart from
    existence, so a released-but-not-yet-expired lease is a perfectly ordinary
    victim, and reporting that one as ``active`` would send an operator hunting for
    an agent that had already finished.

    Until task 47cf218b persists ``broken_by`` on the row/item, this line and the
    blueprint's ``lock_broken`` event are the ONLY records of who broke a lease.
    Neither is durable-by-construction; that task, not this one, fixes that."""
    previous_expires_at = _ts(previous_expires_at)
    log_lock_event(
        "lock_broken", project=project, resource=resource, broken_by=broken_by,
        previous_holder=previous_holder, previous_fence=_as_int(previous_fence),
        previous_state=(effective_state(previous_state or LOCK_ACTIVE,
                                        previous_expires_at, now)
                        if previous_holder is not None else None),
        reason=reason,
    )


@_never_raises
def log_expired(project: str, resource: str, *, holder: str, fence,
                expires_at: datetime | None, now: datetime | None = None) -> None:
    """Log one stale lease found by the sweep: a holder that never released.

    WARNING, because a lease reaching this point means an agent finished (or died)
    without releasing — the wedged-holder-nobody-noticed failure mode this is here
    to surface. It cannot alarm-storm: the sweep flips the row to ``expired``, so
    the same stale lease is only ever reported once. The warning is retractable,
    though: a lease reported here may still be released afterwards (`release_lock`
    now admits a stored `expired` row), so a later ``lock_released`` for the same
    ``(resource, holder, fence)`` retracts it — ``state=released`` with
    ``released_at > expires_at`` is the benign triage outcome, not a second
    anomaly."""
    expires_at = _ts(expires_at)
    log_lock_event("lock_expired", project=project, resource=resource,
                   holder=holder, fence=_as_int(fence), expires_at=expires_at,
                   overdue_seconds=_overdue_seconds(expires_at, now))


@_never_raises
def log_reaped(project: str, *, reaped: int) -> None:
    """Log the sweep summary (also the CLI's machine-readable receipt)."""
    log_lock_event("lock_reaped", project=project, reaped=int(reaped))
