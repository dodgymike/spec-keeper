"""Per-IP fixed-window DynamoDB rate limiter for the public signup routes (HA-7).

A small, atomic fixed-window counter mirroring the bird ``common.ratelimit``
primitive. Keyed on the SOURCE IP ONLY (never the email), so it adds uniform
latency across all email values and is NOT an enumeration oracle. It complements
(does not replace) any edge/CDN throttle.

DEGRADE POSTURE (SEC-FIX-13): the durable DynamoDB counter is the primary in-app
floor, but it must NOT fail *fully* open. Two degrade modes are distinguished:

  * table UNSET (``SIGNUP_RATELIMIT_TABLE`` empty) — the limiter is DELIBERATELY
    disabled (local dev / a deployment that leans on the edge throttle). Fail open
    quietly; this is a config choice, not an incident.
  * table SET but the DynamoDB call ERRORS (e.g. attacker-induced throughput
    pressure) — the limiter is DEGRADED. We must not silently allow unbounded
    volume: emit a WARNING (so a flood-under-DDB-failure is observable) AND apply a
    weak process-local best-effort soft cap. This soft cap is per-Lambda-INSTANCE
    and in-memory (resets on cold start, no cross-instance coordination) — it is
    intentionally weak. The DETERMINISTIC backstop is SEC-FIX-14's per-route
    API-Gateway throttle; this is app-layer defense-in-depth only.

Independently, the ``/signup`` route runs Turnstile verification AFTER this floor
(blueprints/signup ordering), so a fail-open here NEVER bypasses Turnstile: a
bot without a valid solve is still dropped when the limiter degrades.

Purity: :func:`fixed_window_incr` takes a boto3 ``Table``, so unit tests drive it
with an in-memory fake; :func:`rate_limited` resolves the table from app config.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

_log = logging.getLogger(__name__)

# Process-cached boto3 Table, keyed by table name; tests may inject a fake via
# ``set_table_factory``.
_TABLE_CACHE: dict = {}
_TABLE_FACTORY = None

# Process-local best-effort soft-cap counters, engaged ONLY on the DEGRADE path
# (durable limiter configured but erroring). Keyed by ``<prefix><ip>#<window>``.
# Per-instance + in-memory => intentionally weak; see the module docstring and
# SEC-FIX-14 for the deterministic edge backstop.
_DEGRADE_COUNTS: dict = {}


def set_table_factory(factory) -> None:
    """Test/DI hook: ``factory(cfg) -> table_or_None`` overrides table resolution."""
    global _TABLE_FACTORY
    _TABLE_FACTORY = factory
    _TABLE_CACHE.clear()
    _DEGRADE_COUNTS.clear()


def _degrade_soft_cap(cfg, key: str) -> bool:
    """Best-effort process-local fixed-window counter used ONLY when the durable
    limiter DEGRADES. Returns True iff ``key`` is over the (generous) per-instance
    degrade budget for the current window.

    Deliberately weak: it lives in this Lambda instance's memory, resets on cold
    start, and does not coordinate across concurrent instances — so it is a coarse
    floor, NOT the primary control. Its job is only to stop a single degraded
    instance from allowing *unbounded* volume; the deterministic backstop is
    SEC-FIX-14's per-route API-Gateway throttle. The default degrade budget is much
    higher than the normal cap so a transient DynamoDB blip never falsely blocks a
    legitimate signup burst."""
    window_s = int(cfg.get("SIGNUP_RATELIMIT_WINDOW_S", 60))
    normal_max = int(cfg.get("SIGNUP_RATELIMIT_MAX", 5))
    cap = int(cfg.get("SIGNUP_RATELIMIT_DEGRADE_MAX", max(normal_max, 1) * 10))
    now = int(time.time())
    window = now // int(window_s)
    slot = f"{key}#{window}"
    # Opportunistic bound on memory: drop everything once the map grows large
    # (stale windows are worthless anyway). Coarse but keeps the floor O(1)-ish.
    if len(_DEGRADE_COUNTS) > 4096:
        _DEGRADE_COUNTS.clear()
    _DEGRADE_COUNTS[slot] = _DEGRADE_COUNTS.get(slot, 0) + 1
    return _DEGRADE_COUNTS[slot] > cap


def _default_table(cfg):
    name = cfg.get("SIGNUP_RATELIMIT_TABLE")
    if not name:
        return None
    if name in _TABLE_CACHE:
        return _TABLE_CACHE[name]
    import boto3  # lazy: keep boto3 off the import path when the limiter is unused

    kwargs = {}
    if cfg.get("AWS_REGION"):
        kwargs["region_name"] = cfg["AWS_REGION"]
    if cfg.get("DYNAMODB_ENDPOINT_URL"):
        kwargs["endpoint_url"] = cfg["DYNAMODB_ENDPOINT_URL"]
    table = boto3.resource("dynamodb", **kwargs).Table(name)
    _TABLE_CACHE[name] = table
    return table


def _resolve_table(cfg):
    if _TABLE_FACTORY is not None:
        return _TABLE_FACTORY(cfg)
    return _default_table(cfg)


def fixed_window_incr(table, key: str, window_s: int, *, now: Optional[int] = None) -> int:
    """Atomically increment and return the counter for ``key`` in the current
    fixed window. One ``UpdateItem`` with ``ADD count :one`` returns the new
    value; a fresh ``ttl`` (2 windows out) lets DynamoDB GC the bucket."""
    now = int(time.time()) if now is None else int(now)
    window = now // int(window_s)
    pk = f"{key}#{window}"
    resp = table.update_item(
        Key={"pk": pk},
        UpdateExpression="ADD #c :one SET #ttl = :ttl",
        ExpressionAttributeNames={"#c": "count", "#ttl": "ttl"},
        ExpressionAttributeValues={":one": 1, ":ttl": now + int(window_s) * 2},
        ReturnValues="UPDATED_NEW",
    )
    return int(resp.get("Attributes", {}).get("count", 0))


def rate_limited(cfg, ip: str, *, key_prefix: str = "sig#ip#") -> bool:
    """Return True iff ``ip`` is OVER its per-window budget for a signup route.

    Email-independent (keyed on the source IP only). ``key_prefix`` keeps the
    intake (``sig#ip#``) and validate (``val#ip#``) budgets independent so a
    magic-link click never eats a submission's allowance.

    Degrade posture (SEC-FIX-13): an UNSET table fails open quietly (limiter
    deliberately disabled); a DynamoDB ERROR on a CONFIGURED table is a DEGRADE —
    it logs a WARNING (observable) and falls back to a weak process-local soft cap
    rather than silently allowing unbounded volume. Either way Turnstile still
    gates ``/signup`` downstream, and SEC-FIX-14's edge throttle is the
    deterministic backstop."""
    if not ip:
        return False
    key = f"{key_prefix}{ip}"
    try:
        table = _resolve_table(cfg)
        if table is None:
            return False  # limiter deliberately disabled (unset) -> fail open
        max_attempts = int(cfg.get("SIGNUP_RATELIMIT_MAX", 5))
        window_s = int(cfg.get("SIGNUP_RATELIMIT_WINDOW_S", 60))
        count = fixed_window_incr(table, key, window_s)
        if count > max_attempts:
            _log.warning("signup: rate limited source IP (%d>%d)", count, max_attempts)
            return True
    except Exception:  # noqa: BLE001 — durable limiter DEGRADED (DDB/infra error)
        # Do NOT fail fully open: make the degrade observable (a flood under a
        # DynamoDB failure must be visible) and apply the best-effort soft cap.
        # Turnstile still gates /signup, and SEC-FIX-14's API-GW throttle is the
        # deterministic backstop — this soft cap is per-instance/weak by design.
        _log.warning(
            "signup: rate-limit store DEGRADED; applying process-local soft cap "
            "(Turnstile still enforced, edge throttle is the backstop)",
            exc_info=True,
        )
        try:
            return _degrade_soft_cap(cfg, key)
        except Exception:  # noqa: BLE001 — the floor itself must never break signup
            _log.warning("signup: degrade soft-cap failed; failing open", exc_info=True)
            return False
    return False
