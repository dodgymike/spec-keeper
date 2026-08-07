"""Regression coverage for the ``release_lock`` predicate fix (task 4f8986ca).

Both storage adapters used to gate a release on ``state = 'active'``. That made
the terminal outcome of "acquire a short-TTL lease, let it really expire, then
release it" depend on whether ``reap_locks`` happened to have run first:

* swept first  -> the row was already ``expired``, so the release's
  ``state = 'active'`` guard never matched -> the release silently no-opped, the
  holder believed it had released cleanly, and ``released_at`` stayed NULL
  forever, with no ``lock_released`` line.
* not swept    -> the row was still (nominally) ``active`` -> the release
  matched, flipped it to ``released``, and stamped ``released_at``.

Same caller, same actions, two different terminal states purely as a function of
sweep timing the caller has no control over and cannot observe. The fix widens
the predicate to the allowlist ``state IN ('active', 'expired')`` (both
adapters' ``release_lock``), so an expired-but-unswept lease is released exactly
like a swept one: a real ``released`` state with a real ``released_at`` stamp,
either way. ``released`` and ``broken`` are deliberately NOT in the allowlist —
a double release stays a silent single-shot (case 4) and a late release cannot
overwrite an admin force-break's audit record (case 5).

What is (still) proved unchanged, and is the actual safety property people
credited to the old ``state = 'active'`` term: the ``holder = :holder AND
fence = :fence`` pair. A stale holder's fence can never equal the incumbent's
(a steal or a self-recovery always burns a strictly greater fence from the
atomic lock-fence counter), so widening the state predicate does NOT let a
stale releaser drop a successor's lease — cases 2 and 3 below are the
regression guard for that.

Driven through the HTTP API wherever possible (mirrors ``tests/test_locks_api.py``
and ``tests/test_locks_parity.py``) so every case runs on BOTH the Postgres and
the DynamoDB adapters via the parametrised ``app``/``client``/``project``
fixtures in ``tests/conftest.py``. The one exception is the sweep itself, which
has no HTTP route (``current_app.storage.reap_locks(...)``, exactly as
``tests/test_locks_observability.py`` calls it) — those spots reach into
``app.app_context()`` for that one call only and otherwise stay on the HTTP
surface. Log-line assertions follow ``tests/test_locks_observability.py``'s
idiom: each log record is one JSON object on the ``app.storage.locks`` logger,
decoded with ``parse``/``events``.

Real sleeps are kept to the minimum needed for genuine TTL expiry
(``ttl_seconds=1`` plus a ~0.2s margin) so the whole module runs in a few
seconds per backend.

Proof command:
``TEST_BACKENDS=postgres,dynamodb DYNAMODB_ENDPOINT_URL=<url> pytest -q tests/test_locks_release_expired.py``
"""
from __future__ import annotations

import json
import logging
import time

import pytest

BASE = "/api/v1/projects/demo"
LOCKS = f"{BASE}/locks"
LOGGER = "app.storage.locks"

# A margin comfortably past ttl_seconds=1 so "expired" is a real, not a
# borderline, fact by the time each test acts on it.
_EXPIRE_WAIT = 1.2


@pytest.fixture()
def lock_log(caplog):
    """Capture the lock event stream at DEBUG, mirroring
    ``tests/test_locks_observability.py``'s ``lock_log`` fixture -- release is
    logged at INFO, but capturing at DEBUG keeps the two files' idiom identical."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    return caplog


def parse(line: str) -> dict:
    """Decode one emitted line. Each is a single JSON object, or nothing is."""
    return json.loads(line)


def records(caplog) -> list[logging.LogRecord]:
    """Only the lines that are lock events."""
    out = []
    for r in caplog.records:
        if r.name != LOGGER:
            continue
        try:
            parse(r.getMessage())
        except ValueError:
            continue
        out.append(r)
    return out


def events(caplog) -> list[str]:
    """The ``lock_event`` values emitted, in order."""
    return [parse(r.getMessage())["lock_event"] for r in records(caplog)]


def fields_for(caplog, event: str) -> dict:
    """The LAST record for ``event``, decoded (mirrors
    ``tests/test_locks_observability.py``'s ``fields`` helper)."""
    hits = [parse(r.getMessage()) for r in records(caplog)
            if parse(r.getMessage())["lock_event"] == event]
    assert hits, f"no {event} line in {[r.getMessage() for r in caplog.records]}"
    return hits[-1]


def record_for(caplog, event: str) -> logging.LogRecord:
    return [r for r in records(caplog)
            if parse(r.getMessage())["lock_event"] == event][-1]


# --------------------------------------------------------------------------- #
# 1. The headline pair: same caller actions -> same observable outcome,
#    whichever sweep timing.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("reap_first", [False, True],
                         ids=["not-reaped-first", "reaped-first"])
def test_release_of_a_really_expired_lease_is_released_with_a_timestamp(
    app, client, project, lock_log, reap_first,
):
    """Acquire with ``ttl_seconds=1``, wait for REAL expiry (not a mocked clock),
    then release. Whether ``reap_locks`` ran in between must not change the
    outcome: both branches of this parametrisation assert the SAME thing, via
    the same assertion block below, so a future divergence cannot be papered
    over by only fixing one branch."""
    resource = f"headline-{reap_first}"
    acquired = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 1}
    ).get_json()
    time.sleep(_EXPIRE_WAIT)

    if reap_first:
        with app.app_context():
            reaped = app.storage.reap_locks("demo")
        assert reaped == 1, "the lease must actually be swept in this branch"

    lock_log.clear()
    resp = client.post(f"{LOCKS}/{resource}/release",
                       json={"fence": acquired["fence"], "holder": "a"})

    # --- shared assertion block: identical in both branches -------------- #
    assert resp.status_code == 204

    got = client.get(f"{LOCKS}/{resource}").get_json()
    assert got["state"] == "released"
    assert got["released_at"] is not None
    assert got["holder"] == "a"
    assert got["fence"] == acquired["fence"]

    # Exactly one lock_released line, either way -- not zero (the old
    # swallowed-no-op bug) and not doubled by the sweep (its own line, if any,
    # was cleared above before the release ran).
    assert events(lock_log) == ["lock_released"]


# --------------------------------------------------------------------------- #
# 2. A stale holder still cannot drop a SUCCESSOR's lease (a steal).
# --------------------------------------------------------------------------- #
def test_a_stale_holder_cannot_release_a_successors_stolen_lease(
    app, client, project, lock_log,
):
    """Agent A acquires with ttl_seconds=1 and lets it really expire; agent B
    then steals it (a genuinely new acquisition with a strictly greater fence).
    A's release, sent with A's OWN old fence, must fail loudly (409
    lock_not_held) -- NOT silently succeed and NOT touch B's lease. This is the
    regression guard for the safety property people wrongly credited to the
    removed ``state = 'active'`` term: it was always the holder+fence pair, not
    the state, that protects a successor -- so widening the state predicate must
    not weaken it."""
    resource = "stolen-from-a"
    a = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 1}
    ).get_json()
    time.sleep(_EXPIRE_WAIT)

    b = client.post(
        LOCKS, json={"resource": resource, "holder": "b", "ttl_seconds": 600}
    )
    assert b.status_code == 201
    b_body = b.get_json()
    assert b_body["holder"] == "b"
    assert b_body["fence"] > a["fence"]           # a genuine steal: strictly greater

    lock_log.clear()
    stale_release = client.post(
        f"{LOCKS}/{resource}/release", json={"fence": a["fence"], "holder": "a"}
    )
    assert stale_release.status_code == 409
    assert stale_release.get_json()["code"] == "lock_not_held"

    # B's lease is completely untouched: still live, same holder, same fence.
    still = client.get(f"{LOCKS}/{resource}").get_json()
    assert still["state"] == "active"
    assert still["holder"] == "b"
    assert still["fence"] == b_body["fence"]
    assert still["released_at"] is None

    # No lock_released line was emitted for A's failed, rejected release.
    assert "lock_released" not in events(lock_log)


# --------------------------------------------------------------------------- #
# 3. Self-recovery variant: A cannot release its OWN new lease with its OWN
#    stale fence.
# --------------------------------------------------------------------------- #
def test_a_stale_fence_cannot_release_the_same_holders_recovered_lease(
    app, client, project, lock_log,
):
    """Agent A acquires with ttl_seconds=1, lets it really expire, then
    RE-acquires (a recovery -- same holder, but a strictly greater fence, since
    an expired lease is always a fresh acquisition, NOT the live idempotent
    re-acquire path that preserves the fence). A's release using the ORIGINAL
    (now stale) fence must be rejected with 409, and must not touch the
    recovered lease -- the fence check protects a holder from itself just as it
    protects it from a different successor."""
    resource = "recovered-by-a"
    first = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 1}
    ).get_json()
    time.sleep(_EXPIRE_WAIT)

    recovered = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 600}
    )
    assert recovered.status_code == 201            # fresh acquisition, not a 200 heartbeat
    recovered_body = recovered.get_json()
    assert recovered_body["fence"] > first["fence"]  # strictly greater, self-recovery

    lock_log.clear()
    stale_release = client.post(
        f"{LOCKS}/{resource}/release",
        json={"fence": first["fence"], "holder": "a"},
    )
    assert stale_release.status_code == 409
    assert stale_release.get_json()["code"] == "lock_not_held"

    still = client.get(f"{LOCKS}/{resource}").get_json()
    assert still["state"] == "active"
    assert still["holder"] == "a"
    assert still["fence"] == recovered_body["fence"]
    assert still["released_at"] is None

    assert "lock_released" not in events(lock_log)


# --------------------------------------------------------------------------- #
# 4. Double release stays a silent single-shot.
# --------------------------------------------------------------------------- #
def test_a_second_release_is_a_silent_no_op(client, project, lock_log):
    """Releasing twice with the same (holder, fence) must be idempotent: the
    second call is a 204 no-op, does NOT emit a second lock_released line, and
    does NOT re-stamp ``released_at`` -- the timestamp is captured after the
    FIRST release and asserted byte-identical after the second. This is the
    ``released``-is-excluded half of the ``state IN (active, expired)``
    allowlist."""
    resource = "release-twice"
    d = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 60}
    ).get_json()

    lock_log.clear()
    first = client.post(f"{LOCKS}/{resource}/release",
                        json={"fence": d["fence"], "holder": "a"})
    assert first.status_code == 204
    assert events(lock_log) == ["lock_released"]

    after_first = client.get(f"{LOCKS}/{resource}").get_json()
    assert after_first["state"] == "released"
    released_at = after_first["released_at"]
    assert released_at is not None

    second = client.post(f"{LOCKS}/{resource}/release",
                         json={"fence": d["fence"], "holder": "a"})
    assert second.status_code == 204
    # No second transition was logged for the already-gone lease.
    assert events(lock_log) == ["lock_released"]

    after_second = client.get(f"{LOCKS}/{resource}").get_json()
    assert after_second["state"] == "released"
    assert after_second["released_at"] == released_at   # NOT re-stamped


# --------------------------------------------------------------------------- #
# 5. A late release must not erase a force-break's audit state.
# --------------------------------------------------------------------------- #
def test_a_late_release_does_not_overwrite_a_force_break(client, project, lock_log):
    """Acquire, then force-break it via the admin HTTP route (``DELETE
    /locks/<resource>``; auth is off in the test app, so this reaches the
    storage layer directly, same as ``tests/test_locks_api.py``'s
    ``test_force_break_204_frees_the_resource_and_emits_a_lock_broken_event``).
    The ORIGINAL holder then releases with its matching holder+fence: the state
    must stay ``broken`` (never flipped back to ``released``), and no
    ``lock_released`` line may be emitted -- ``broken`` is the other deliberate
    exclusion from ``release_lock``'s allowlist, precisely so a late, harmless
    release from the displaced holder cannot erase the admin's audit record.

    The release call itself falls through to the idempotent-no-op fallback
    (holder+fence match, but the WHERE/ConditionExpression's ``state IN
    (active, expired)`` term excludes ``broken``, so zero rows update; the
    fallback then checks ``is_live`` on the current row, and a ``broken`` lease
    is never live) -- so the HTTP response is an INERT 204, not a 409: the
    caller is not "wrong" to have tried, it is just too late to matter, exactly
    like releasing a resource nobody has leased at all."""
    resource = "broken-then-released"
    d = client.post(
        LOCKS, json={"resource": resource, "holder": "wedged", "ttl_seconds": 3600}
    ).get_json()

    broken = client.delete(f"{LOCKS}/{resource}")
    assert broken.status_code == 204

    broken_state = client.get(f"{LOCKS}/{resource}").get_json()
    assert broken_state["state"] == "broken"

    lock_log.clear()
    late_release = client.post(
        f"{LOCKS}/{resource}/release",
        json={"fence": d["fence"], "holder": "wedged"},
    )
    assert late_release.status_code == 204          # inert no-op, see docstring above

    still = client.get(f"{LOCKS}/{resource}").get_json()
    assert still["state"] == "broken"               # NOT flipped to "released"
    assert still["holder"] == "wedged"
    assert still["fence"] == d["fence"]

    assert "lock_released" not in events(lock_log)


# --------------------------------------------------------------------------- #
# 6. Renew is UNCHANGED by this task: it must still refuse to resurrect an
#    expired lease, whether or not the sweep has run.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("reap_first", [False, True],
                         ids=["not-reaped-first", "reaped-first"])
def test_renew_still_refuses_to_resurrect_an_expired_lease(
    app, client, project, reap_first,
):
    """This task widened RELEASE's predicate only. ``LockRenew``'s own docstring
    (``app/blueprints/locks.py``) says a renew must NEVER resurrect an expired
    lease -- a paused holder waking up must not silently reclaim a resource. That
    guarantee must survive this change on BOTH backends and whether or not the
    sweep ran first; without this case nothing stops a future change widening
    renew's predicate the same way release's was widened here."""
    resource = f"renew-stays-dead-{reap_first}"
    d = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 1}
    ).get_json()
    time.sleep(_EXPIRE_WAIT)

    if reap_first:
        with app.app_context():
            reaped = app.storage.reap_locks("demo")
        assert reaped == 1

    resp = client.post(f"{LOCKS}/{resource}/renew",
                       json={"fence": d["fence"], "holder": "a"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lock_not_held"

    still = client.get(f"{LOCKS}/{resource}").get_json()
    assert still["state"] == "expired"
    assert still["holder"] == "a"
    assert still["fence"] == d["fence"]


# --------------------------------------------------------------------------- #
# 7. The acquire_event RECLASSIFICATION this task causes: a late-but-genuine
#    release means the next acquire is NOT a steal (reliability-reviewer F3).
# --------------------------------------------------------------------------- #
def test_a_late_release_reclassifies_the_next_acquire_from_stolen_to_acquired(
    app, client, project, lock_log,
):
    """The persisted ``state`` an acquire reads back (the ``prior`` CTE on
    Postgres, the pre-conditional-write ``GetItem`` on DynamoDB) is an INPUT to
    ``acquire_event`` (``app/storage/locks.py``), so widening ``release_lock``'s
    predicate does not just change what the LATE RELEASE itself returns (204 vs
    the old silent no-op) -- it changes what the NEXT acquire logs, and that feeds
    the deployed CloudWatch alarm on ``lock_stolen``/``lock_broken``/``lock_expired``
    (``infra/terraform/lock_alarms.tf``, threshold 1, SNS).

    Sequence: ``a`` acquires with ``ttl_seconds=1``; wait for REAL expiry; sweep
    (so the persisted row is ``expired``, the harder of the two branches proven
    identical by the headline test above); ``a`` releases LATE -- this is the
    newly-working path, so it must 204 and land ``released``; THEN a DIFFERENT
    holder ``b`` acquires. Because ``a`` genuinely released before ``b`` ever
    touched the resource, this is an ordinary handover, not a collision: ``b``'s
    acquire must log ``lock_acquired`` at INFO, never ``lock_stolen`` -- a false
    WARNING here would train the operator to distrust the one signal LOCK-7
    exists to deliver.

    See the paired control immediately below, which runs the IDENTICAL sequence
    minus the late release: that one must still log ``lock_stolen``, proving the
    reclassification is caused by the release actually landing, not merely by
    time having passed or the sweep having run."""
    resource = "reclassified-after-late-release"
    a = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 1}
    ).get_json()
    time.sleep(_EXPIRE_WAIT)

    with app.app_context():
        assert app.storage.reap_locks("demo") == 1   # persisted row is `expired`

    late_release = client.post(
        f"{LOCKS}/{resource}/release", json={"fence": a["fence"], "holder": "a"}
    )
    assert late_release.status_code == 204
    released = client.get(f"{LOCKS}/{resource}").get_json()
    assert released["state"] == "released"

    lock_log.clear()
    b = client.post(
        LOCKS, json={"resource": resource, "holder": "b", "ttl_seconds": 600}
    )
    assert b.status_code == 201
    b_body = b.get_json()
    assert b_body["holder"] == "b"
    assert b_body["fence"] > a["fence"]

    assert events(lock_log) == ["lock_acquired"]      # NOT lock_stolen
    assert record_for(lock_log, "lock_acquired").levelno == logging.INFO


def test_the_same_sequence_without_the_late_release_still_logs_a_steal(
    app, client, project, lock_log,
):
    """The control for the test immediately above: SAME resource shape, SAME
    real-expiry-then-sweep setup, SAME different holder taking over -- the only
    thing removed is ``a``'s late release. That contrast is the point: without a
    genuine release in between, ``b``'s takeover of an unreleased, merely-expired
    lease is exactly the collision ``lock_stolen`` exists to surface, and must
    stay a WARNING."""
    resource = "not-reclassified-without-release"
    a = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 1}
    ).get_json()
    time.sleep(_EXPIRE_WAIT)

    with app.app_context():
        assert app.storage.reap_locks("demo") == 1

    lock_log.clear()
    b = client.post(
        LOCKS, json={"resource": resource, "holder": "b", "ttl_seconds": 600}
    )
    assert b.status_code == 201
    b_body = b.get_json()
    assert b_body["holder"] == "b"
    assert b_body["fence"] > a["fence"]

    assert events(lock_log) == ["lock_stolen"]
    got = fields_for(lock_log, "lock_stolen")
    assert got["previous_holder"] == "a"
    assert record_for(lock_log, "lock_stolen").levelno == logging.WARNING


# --------------------------------------------------------------------------- #
# 8. DynamoDB-only: an absent/out-of-domain persisted `state` must REFUSE a
#    release, not accept it (data-reviewer P2-4.1).
# --------------------------------------------------------------------------- #
def test_dynamodb_release_refuses_a_corrupted_state_attribute(app, project):
    """Pins the load-bearing rationale (DECISIONS.md) for choosing the ALLOWLIST
    ``state IN (:active, :expired)`` over the task text's ``state <> released AND
    state <> broken``: on Postgres, ``ck_resource_lock_state`` (``app/models.py``)
    CHECKs ``state`` is one of the four ``LOCK_STATES``, so an absent or
    out-of-domain value is unrepresentable there -- this scenario is DynamoDB-only
    BY CONSTRUCTION, which is exactly the point being proved here, not an
    accidental one-backend gap. DynamoDB has no such constraint: a console edit, a
    partial restore, or a future importer could leave an item with no ``state``
    attribute at all. The ``<>`` form would ACCEPT it (neither ``= released`` nor
    ``= broken`` is true of an absent attribute), silently stamping a corrupted
    item ``released``. The allowlist form REFUSES it: DynamoDB's ``IN`` operator
    against a missing attribute evaluates false, so the conditional write fails
    and ``release_lock`` falls through to its idempotent-no-op fallback, which
    checks ``is_live`` on the CURRENT row -- an item with no recognisable ``state``
    is never live, so the release is a silent, inert 204, and the item is left
    exactly as corrupted as it was, never fabricated into ``released``.

    Follows ``tests/test_backfill_relation_mirrors.py``'s convention for a
    genuinely backend-specific test (an explicit ``app._backend`` self-skip with a
    stated reason) rather than inventing a new marker: this is not a
    ``postgres_only``-shaped exception (that marker skips ORM-internal assertions
    ON the DynamoDB param), it is the mirror image -- a scenario that can only be
    constructed AGAINST the DynamoDB param, because Postgres's CHECK constraint
    makes it physically unreachable there."""
    if app._backend != "dynamodb":
        pytest.skip("a state attribute that is absent/out-of-domain is only "
                    "constructible on DynamoDB; Postgres's ck_resource_lock_state "
                    "CHECK constraint makes this state unreachable there.")

    from app.storage import keys as K

    resource = "corrupted-state-attribute"
    with app.app_context():
        acquired = app.storage.acquire_lock(
            "demo", resource, holder="a", ttl_seconds=600
        ).result

    table = app._dynamo_table
    key = {"PK": K.pk("demo"), "SK": K.lock_sk(resource)}
    # Strip `state` off the raw item -- unrepresentable via the HTTP API or the
    # storage layer, which is exactly why this reaches into the table directly.
    table.update_item(Key=key, UpdateExpression="REMOVE #state",
                      ExpressionAttributeNames={"#state": "state"})
    before = table.get_item(Key=key, ConsistentRead=True)["Item"]
    assert "state" not in before

    with app.app_context():
        # Matching holder + fence -- if the allowlist form were the looser `<>`,
        # this would succeed and stamp `released`. It must not raise either: a
        # corrupted item is inert, not an error the caller needs to handle.
        app.storage.release_lock(
            "demo", resource, holder="a", fence=acquired.fence
        )

    after = table.get_item(Key=key, ConsistentRead=True)["Item"]
    assert "state" not in after                        # NOT fabricated into
    assert after.get("released_at") is None             # `released`, ever


# --------------------------------------------------------------------------- #
# 9. Release-then-force-break: the OTHER ordering from case 5 (break-then-
#    release). A late force-break must overwrite a clean release too.
# --------------------------------------------------------------------------- #
def test_a_force_break_after_a_clean_release_overwrites_it(client, project, lock_log):
    """Case 5 covers break-then-release (a late release must not undo a break).
    This is the other order: release cleanly first, THEN force-break. The admin
    escape hatch is unconditional apart from existence (``break_lock``'s own
    docstring/implementation on both adapters), so it overwrites a `released`
    lease exactly as readily as a live or expired one -- ``log_break``'s
    docstring already documents overwriting a non-live victim as harmless tidying,
    and this is the release-flavoured instance of that: the admin's force-break is
    always the terminal word, whichever order the two calls happen to arrive in."""
    resource = "released-then-broken"
    d = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 600}
    ).get_json()

    released = client.post(f"{LOCKS}/{resource}/release",
                           json={"fence": d["fence"], "holder": "a"})
    assert released.status_code == 204
    after_release = client.get(f"{LOCKS}/{resource}").get_json()
    assert after_release["state"] == "released"

    broken = client.delete(f"{LOCKS}/{resource}")
    assert broken.status_code == 204

    still = client.get(f"{LOCKS}/{resource}").get_json()
    assert still["state"] == "broken"                   # overwrites `released`
    assert still["holder"] == "a"
    assert still["fence"] == d["fence"]


# --------------------------------------------------------------------------- #
# 10. Expired-and-NEVER-re-acquired: wrong holder / wrong fence must stay a
#     SILENT no-op (409 is only for a lease somebody else is CURRENTLY holding
#     live -- data-reviewer P2-4.3).
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("reap_first", [False, True],
                         ids=["not-reaped-first", "reaped-first"])
def test_release_of_an_unreacquired_expired_lease_with_the_wrong_holder_is_inert(
    app, client, project, lock_log, reap_first,
):
    """Cases 2 and 3 above only cover the RE-ACQUIRED variants (a successor is
    genuinely live, so a stale release must 409 loudly). This is the variant
    nobody re-acquired: the lease really expired, nothing ever took it over, and
    a release arrives naming the WRONG holder. There is no live lease to protect,
    so failing loudly would be wrong -- the caller is not colliding with anyone,
    it is simply late and mistaken about who it was. Must be 204, not 409; the
    row must stay `expired` with `released_at` untouched (still NULL); and no
    `lock_released` line may be emitted, because nothing was actually released.
    Parity-sensitive: asserted regardless of whether the sweep ran first."""
    resource = f"expired-unreacquired-wrong-holder-{reap_first}"
    d = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 1}
    ).get_json()
    time.sleep(_EXPIRE_WAIT)

    if reap_first:
        with app.app_context():
            assert app.storage.reap_locks("demo") == 1

    lock_log.clear()
    resp = client.post(f"{LOCKS}/{resource}/release",
                       json={"fence": d["fence"], "holder": "someone-else"})
    assert resp.status_code == 204                      # inert, NOT 409

    still = client.get(f"{LOCKS}/{resource}").get_json()
    assert still["state"] == "expired"
    assert still["released_at"] is None
    assert still["holder"] == "a"
    assert still["fence"] == d["fence"]
    assert "lock_released" not in events(lock_log)


@pytest.mark.parametrize("reap_first", [False, True],
                         ids=["not-reaped-first", "reaped-first"])
def test_release_of_an_unreacquired_expired_lease_with_the_wrong_fence_is_inert(
    app, client, project, lock_log, reap_first,
):
    """The other half of case 10's pair: correct holder, WRONG fence, and again
    nobody ever re-acquired the resource. Same must-be-204-not-409 contract, for
    the same reason -- there is nobody currently holding the resource live to
    protect, so a mismatched fence from a stale caller is late, not a collision."""
    resource = f"expired-unreacquired-wrong-fence-{reap_first}"
    d = client.post(
        LOCKS, json={"resource": resource, "holder": "a", "ttl_seconds": 1}
    ).get_json()
    time.sleep(_EXPIRE_WAIT)

    if reap_first:
        with app.app_context():
            assert app.storage.reap_locks("demo") == 1

    lock_log.clear()
    resp = client.post(f"{LOCKS}/{resource}/release",
                       json={"fence": d["fence"] + 1, "holder": "a"})
    assert resp.status_code == 204                      # inert, NOT 409

    still = client.get(f"{LOCKS}/{resource}").get_json()
    assert still["state"] == "expired"
    assert still["released_at"] is None
    assert still["holder"] == "a"
    assert still["fence"] == d["fence"]
    assert "lock_released" not in events(lock_log)
