"""Seeding a brand-new reservation namespace (``initial_value``).

Field report that motivated this: four parallel agents independently minted
MOBILE-21/23/24 on the same day because task KEYS had no dispenser. The fix is a
``task-key-MOBILE`` namespace — but a fresh counter starts at 1, colliding with
the hand-minted MOBILE-1..28, and the only workaround was burning 28 throwaway
reservations in a loop. ``initial_value`` is that seed done properly.

Semantics under test:

* ``initial_value`` is the highest number ALREADY IN USE, so the first value
  handed back is ``initial_value + 1`` — seeding 28 returns 29. Default 0 keeps
  the historic "a fresh namespace starts at 1".
* It applies ONLY when the counter does not yet exist. On an established
  namespace it is IGNORED — not an error, and above all never a rewind.
* **Monotonicity is the invariant.** A counter that can move backwards destroys
  the collision-proof guarantee the endpoint exists to make, so the seed lives
  only in the create arm of the one atomic statement each backend already used
  (Postgres ``INSERT ... VALUES (:seed + 1) ON CONFLICT DO UPDATE``; DynamoDB
  ``SET current_value = if_not_exists(current_value, :seed) + :one``). Never a
  read-then-write.

Everything here goes through the HTTP API, so the parametrised ``app`` fixture
runs the whole file against BOTH backends (parity is a hard rule).
"""
from __future__ import annotations

import logging
import re
import threading

import pytest

from app.storage.base import RESERVE_SEED_MAX
from app.storage.changelog import CHANGELOG_NAMESPACE
from app.storage.locks import LOCK_FENCE_NAMESPACE

#: The exact substring both adapters' "backstop" warning carries — the
#: audit-row ``attribute_not_exists``/``uq_reservation_value`` collision retry
#: (``app/services.py:221`` for Postgres, ``app/storage/dynamo.py:1739`` for
#: DynamoDB). A healthy race must NEVER trip this: the whole point of the
#: atomic upsert is that no two callers are ever handed the same value in the
#: first place, so this backstop firing means the counter DID hand out a
#: duplicate that only got silently corrected by a retry — see
#: ``test_autoseed_racing_first_call_never_collides_or_lowballs`` below.
_COLLISION_RETRY_SUBSTRING = "collided with an existing reservation; retrying"

PROJ = "/api/v1/projects/demo"


def _reserve(client, namespace, **kw):
    return client.post(f"{PROJ}/reservations", json={"namespace": namespace, **kw})


def _orphan_audit_rows(app, namespace, count):
    """Build the "counter absent, audit rows present" state P1-A exploits.

    Reserves ``count`` numbers through the real HTTP API -- creating audit
    rows 1..count and a counter sitting at ``count`` -- then deletes JUST the
    counter row for ``namespace``, per backend, so the namespace looks
    brand-new to ``reserve_number`` while 1..count are already occupied.
    """
    c = app.test_client()
    for _ in range(count):
        resp = c.post(f"{PROJ}/reservations", json={"namespace": namespace})
        assert resp.status_code == 201, resp.get_json()

    if app._backend == "postgres":
        import sqlalchemy as sa

        from app.extensions import db

        with app.app_context():
            db.session.execute(
                sa.text("DELETE FROM counters WHERE namespace = :ns"),
                {"ns": namespace},
            )
            db.session.commit()
    else:
        from app.storage import keys as K

        app._dynamo_table.delete_item(
            Key={"PK": K.pk("demo"), "SK": K.counter_sk(namespace)}
        )

    # Guard against a silently-failed orphan: a setup bug here would make the
    # tests built on it pass vacuously (counter still present -> no P1-A path
    # is even exercised).
    remaining = {c_["namespace"] for c_ in app.test_client().get(f"{PROJ}/counters").get_json()}
    assert namespace not in remaining, (
        f"setup failed: counter {namespace!r} still present after orphan-delete "
        f"({remaining!r}) -- a test built on this helper cannot be trusted"
    )


# --------------------------------------------------------------------------- #
# Seed semantics: initial_value is the last number USED, first value is seed + 1
# --------------------------------------------------------------------------- #
def test_seed_fresh_namespace_returns_seed_plus_one(client, project):
    """The reporter's exact need: seed 28, get 29 — no collision with
    MOBILE-1..28 — and keep counting from there."""
    first = _reserve(client, "task-key-MOBILE", initial_value=28)
    assert first.status_code == 201, first.get_json()
    assert first.get_json()["value"] == 29

    second = _reserve(client, "task-key-MOBILE")
    assert second.get_json()["value"] == 30

    counters = client.get(f"{PROJ}/counters").get_json()
    assert {"namespace": "task-key-MOBILE", "current_value": 30} in counters


def test_seed_zero_and_omitted_are_the_historic_behaviour(client, project):
    """Default 0 -> first value 1: existing callers see no change at all."""
    assert _reserve(client, "migration").get_json()["value"] == 1
    assert _reserve(client, "table", initial_value=0).get_json()["value"] == 1


def test_seed_one_returns_two(client, project):
    """Boundary: the smallest non-zero seed skips exactly one number."""
    assert _reserve(client, "queue", initial_value=1).get_json()["value"] == 2


def test_seed_is_per_namespace(client, project):
    """Seeding one namespace does not disturb another."""
    assert _reserve(client, "task-key-MOBILE", initial_value=28).get_json()["value"] == 29
    assert _reserve(client, "task-key-WEB").get_json()["value"] == 1


# --------------------------------------------------------------------------- #
# The invariant: an established counter NEVER moves backwards
# --------------------------------------------------------------------------- #
def test_seed_ignored_on_existing_namespace(client, project):
    """A seed aimed at a live counter is ignored, not an error — and the counter
    keeps climbing rather than rewinding to the seed."""
    assert _reserve(client, "migration").get_json()["value"] == 1
    assert _reserve(client, "migration").get_json()["value"] == 2

    ignored = _reserve(client, "migration", initial_value=100)
    assert ignored.status_code == 201, ignored.get_json()
    assert ignored.get_json()["value"] == 3  # 3, NOT 101 and NOT 1


def test_seed_cannot_rewind_a_counter(client, project):
    """The dangerous direction: a LOWER seed against a counter that has already
    passed it. The value must still increase."""
    _reserve(client, "migration", initial_value=50)          # -> 51
    low = _reserve(client, "migration", initial_value=1)     # seed ignored
    assert low.get_json()["value"] == 52

    counters = {c["namespace"]: c["current_value"]
                for c in client.get(f"{PROJ}/counters").get_json()}
    assert counters["migration"] == 52


def test_values_are_strictly_increasing_across_mixed_seeds(client, project):
    """A long sequence of calls with wildly different seeds is monotonic."""
    values = [
        _reserve(client, "mixed", initial_value=s).get_json()["value"]
        for s in (10, 0, 999, 3, 1_000_000_000, 7)
    ]
    assert values == [11, 12, 13, 14, 15, 16]
    assert values == sorted(set(values))


# --------------------------------------------------------------------------- #
# Concurrency: N threads racing the FIRST call to a brand-new namespace
# --------------------------------------------------------------------------- #
def test_racing_first_call_to_new_namespace_is_collision_proof(app, project):
    """The whole point of the change. N threads hit a namespace that does not
    exist yet, each passing a DIFFERENT initial_value.

    Whichever creates the counter wins the seed; every other caller falls into
    the increment arm of the same atomic statement. So: all values distinct
    (no collision), all strictly above the winning seed (no rewind), and the
    block is contiguous (nothing lost or double-allocated). Because the seeds
    differ, exactly one of them must have been applied — a read-then-write
    implementation would interleave and either duplicate a value or lower the
    counter."""
    n = 20
    # Spread 1000 apart (100, 1100, 2100, ..., 19100), NOT a contiguous
    # 100..119 block: a clobbering read-then-write implementation (read
    # current_value, write max(current_value, seed) + 1 for each seed in
    # whatever order the threads happen to run) would still pass every
    # assertion below if the seeds were contiguous and exactly n wide, because
    # the resulting values would coincidentally also land in 101..120. Spacing
    # them out means a clobber instead scatters values across the ~19000-wide
    # range, which the contiguous-block assertion below catches deterministically.
    seeds = [100 + i * 1000 for i in range(n)]
    values: list[int] = []
    errors: list[str] = []
    lock = threading.Lock()

    def worker(idx):
        c = app.test_client()
        resp = c.post(f"{PROJ}/reservations",
                      json={"namespace": "race-seed", "reserved_by": f"a{idx}",
                            "initial_value": seeds[idx]})
        with lock:
            if resp.status_code != 201:
                errors.append(f"{resp.status_code} {resp.get_json()}")
            else:
                values.append(resp.get_json()["value"])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(values) == n
    assert len(set(values)) == n                      # distinct: no collision

    winning_seed = min(values) - 1
    assert winning_seed in seeds                      # exactly one seed applied
    assert min(values) >= min(seeds) + 1              # never below the lowest seed
    assert all(v > winning_seed for v in values)      # never a rewind
    # contiguous block starting at winning_seed + 1
    assert sorted(values) == list(range(winning_seed + 1, winning_seed + 1 + n))

    counters = {c["namespace"]: c["current_value"]
                for c in app.test_client().get(f"{PROJ}/counters").get_json()}
    assert counters["race-seed"] == max(values)


def test_racing_seed_against_an_existing_counter_never_rewinds(app, project):
    """Same race, but the counter already exists and sits at 5. Every seed is
    higher than 5 and every one must be ignored: the counter climbs 6..25."""
    c0 = app.test_client()
    for _ in range(5):
        c0.post(f"{PROJ}/reservations", json={"namespace": "warm"})

    n = 20
    values: list[int] = []
    lock = threading.Lock()

    def worker(idx):
        c = app.test_client()
        resp = c.post(f"{PROJ}/reservations",
                      json={"namespace": "warm", "initial_value": 500 + idx})
        assert resp.status_code == 201, resp.get_json()
        with lock:
            values.append(resp.get_json()["value"])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(values) == list(range(6, 6 + n))  # distinct, contiguous, no seed applied


# --------------------------------------------------------------------------- #
# P1-A: seeding into a range already occupied by orphaned audit rows
# (counter absent, reservations 1..N already exist -- see _orphan_audit_rows)
# --------------------------------------------------------------------------- #
def test_seed_into_shallow_occupied_range_walks_past_it(app, client, project):
    """Occupied range (1..3) is shallower than the retry bound, so a SINGLE
    call must clear it in one round-trip.

    Today: Postgres 500s (the counter bump and the audit-row insert share one
    transaction, so the rollback undoes the bump and every retry recomputes
    the same doomed value); DynamoDB 409s on the very first call (the ADD and
    the audit-row transact are two round-trips per call, and this test makes
    only one call, so the self-heal-across-calls behaviour never gets a
    chance to run). Both are red until the implementer's bounded, single-call
    internal retry lands."""
    ns = "shallow-occupied"
    _orphan_audit_rows(app, ns, 3)  # audit rows at 1, 2, 3; counter absent

    resp = _reserve(client, ns, initial_value=1)
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["value"] == 4

    counters = {c["namespace"]: c["current_value"]
                for c in client.get(f"{PROJ}/counters").get_json()}
    assert counters[ns] == 4


def test_seed_into_deeply_occupied_range_409s_then_recovers(app, client, project):
    """The parity assertion: occupy MORE values than one call's retry bound
    can clear, so the FIRST call must 409 (never 500) with a TRUTHFUL
    actionable message, and repeated identical calls must still make forward
    progress and eventually succeed on BOTH backends.

    Wording history: this test originally asserted ``"seed higher" in
    message.lower()``. The reliability-reviewer EMPIRICALLY PROVED that advice
    was inert: attempt 0's failed audit-row insert already committed the
    counter bump (Postgres: attempt 0 runs on the caller's own session and
    only a RETRY, attempt>=1, uses an autonomous transaction, but by the time
    this call's first 409 is returned the counter row unconditionally exists
    either way; DynamoDB: the per-item ADD is unconditional and always
    committed before the audit-row transact is even attempted) -- so from the
    very first failed attempt onward, ``initial_value`` is STRUCTURALLY
    ignored (``:seed + 1`` / ``if_not_exists(current_value, :seed)`` appear
    ONLY in the create arm of the upsert, see ``reserve_number``'s
    docstring). A higher seed after a 409 does not help; it just 409s again
    and burns another 8 values off the counter. The message was rewritten to
    state the TRUE remedy (repeat the identical request) instead. Do not
    "helpfully" restore the seed-higher advice -- it is false once the
    counter exists, which is always true by the time a caller sees this 409.
    """
    from app.storage.base import RESERVE_OCCUPIED_MAX_ATTEMPTS

    ns = "deep-occupied"
    depth = RESERVE_OCCUPIED_MAX_ATTEMPTS + 4
    _orphan_audit_rows(app, ns, depth)

    responses = []
    success = None
    for _ in range(6):
        resp = _reserve(client, ns, initial_value=0)
        responses.append(resp)
        if resp.status_code == 201:
            success = resp
            break

    first = responses[0]
    assert first.status_code == 409, first.get_json()
    message = (first.get_json() or {}).get("message", "")
    # Stable substring for the TRUE remedy the implementer's 409 message must
    # contain.
    assert "repeat this request" in message.lower(), message
    # The message legitimately contains the phrase "higher 'initial_value'"
    # inside a NEGATION ("will NOT help") -- assert on the negation itself
    # rather than the raw phrase, so a truthful message is not accidentally
    # failed by this check.
    assert "will not help" in message.lower(), message

    assert success is not None, (
        "expected a 201 within 6 identical retries as the counter walks past "
        f"the occupied range; got statuses {[r.status_code for r in responses]}"
    )
    assert success.get_json()["value"] > depth

    assert all(r.status_code < 500 for r in responses), (
        [r.status_code for r in responses]
    )


@pytest.mark.postgres_only
def test_non_collision_integrity_error_not_masked_as_occupied_409(app, client, project, monkeypatch):
    """RES-1 P2-3 (reviewer): ``reserve_number`` retries ONLY the
    ``uq_reservation_value`` unique violation branch of the audit-row insert
    (``app/services.py``, compares ``exc.orig.diag.constraint_name`` against
    ``RESERVATION_VALUE_UQ`` from ``app/models.py``); any OTHER
    ``IntegrityError`` (e.g. a ``task_id`` FK violation) must propagate
    unchanged rather than being silently retried and misreported as the
    occupied-range 409.

    Forces a non-``uq_reservation_value`` ``IntegrityError`` out of the audit
    row's ``db.session.flush()`` by monkeypatching it directly (there is no
    reachable HTTP input that trips a real FK violation here, since
    ``task_key`` is resolved to a real ``task_id`` -- or 404s -- before
    ``reserve_number`` is ever called), and asserts the branch is NOT
    retried: exactly one attempt (one ``flush()`` call), not the 8-attempt
    occupied-range retry loop."""
    from sqlalchemy.exc import IntegrityError

    from app.extensions import db

    class _FakeDiag:
        constraint_name = "fk_reservation_task_id"  # deliberately NOT uq_reservation_value

    class _FakeOrig(Exception):
        diag = _FakeDiag()

    calls = {"n": 0}

    def _boom(*a, **kw):
        calls["n"] += 1
        raise IntegrityError("INSERT INTO reservations ...", {}, _FakeOrig())

    monkeypatch.setattr(db.session, "flush", _boom)
    # So the unhandled IntegrityError surfaces as a real HTTP response (Flask's
    # default TESTING behaviour re-raises instead) rather than propagating out
    # of the test client call -- we want to assert on the RESPONSE, not on
    # exception identity.
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)

    resp = _reserve(client, "fk-crash-ns")

    assert resp.status_code != 409, resp.get_json(silent=True)
    body = resp.get_data(as_text=True)
    assert "repeat this request" not in body.lower()
    assert calls["n"] == 1, (
        f"non-collision IntegrityError must not be retried; flush() was "
        f"called {calls['n']} times (expected exactly 1, i.e. NOT the "
        f"8-attempt occupied-range retry loop)"
    )


def test_dynamo_non_collision_cancellation_not_masked_as_occupied_409(app, client, project, monkeypatch):
    """RES-1 P1-3 (a backend-parity break, flagged by all four gates):
    ``app/storage/dynamo.py:_transact_raw`` used to map EVERY
    ``TransactionCanceledException`` to a bare ``Conflict``, so
    ``reserve_number``'s occupied-range retry loop treated a THROTTLE the same
    as a genuine value collision -- 8 transact attempts, the counter burned
    0->8, and a wrong "occupied range" 409 for a namespace with ZERO actually
    occupied values.

    Now ``_transact_raw`` attaches the raw ``CancellationReasons`` (one entry
    per ``TransactItems`` element, e.g.
    ``[{'Code': 'ConditionalCheckFailed', ...}, {'Code': 'None'}]``) to the
    ``Conflict`` it raises, and ``reserve_number`` only retries when reason
    index 0 (the audit-row Put) is ``ConditionalCheckFailed``; any other
    reason (throttling, a transaction conflict, validation) raises
    ``BackendUnavailable`` immediately instead of being misdiagnosed as an
    occupied value.

    Injects a ``Conflict`` carrying a ``ThrottlingError`` cancellation reason
    (index 0) from ``_transact`` -- the ADD-then-transact split means the
    counter ADD (an unconditional, un-mocked call against the real DynamoDB
    Local table) has already happened before the mocked transact fails, so a
    genuine single-attempt failure still advances the counter by exactly one,
    never eight."""
    if app._backend != "dynamodb":
        pytest.skip("exercises the DynamoDB-specific _transact_raw cancellation shape.")

    from app.storage.errors import Conflict

    ns = "throttle-cancel-ns"
    calls = {"n": 0}

    def _fake_transact(puts):
        calls["n"] += 1
        conflict = Conflict("transaction condition failed")
        # Shape measured against DynamoDB Local: one entry per TransactItems
        # element (index 0 = the audit-row Put, index 1 = the event Put).
        conflict.cancellation_reasons = [
            {"Code": "ThrottlingError", "Message": "simulated throttle"},
            {"Code": "None"},
        ]
        raise conflict

    monkeypatch.setattr(app.storage, "_transact", _fake_transact)

    resp = _reserve(client, ns)

    assert resp.status_code != 409, resp.get_json(silent=True)
    assert resp.status_code >= 500, resp.get_json(silent=True)
    assert calls["n"] == 1, (
        f"a non-collision cancellation must not be retried; _transact was "
        f"called {calls['n']} times (expected exactly 1, i.e. NOT the "
        f"8-attempt occupied-range retry loop)"
    )

    counters = {c["namespace"]: c["current_value"]
                for c in client.get(f"{PROJ}/counters").get_json()}
    assert counters[ns] == 1, (
        "the counter ADD is unconditional and already committed before the "
        "mocked transact failure -- exactly one attempt means exactly one "
        f"ADD, not eight; got {counters.get(ns)!r}"
    )


def test_max_seed_on_a_fresh_namespace(client, project):
    """Regression anchor, NOT red-first: anchors the INT4-headroom claim
    (app/schemas.py ``validate.Range(min=0, max=1_000_000_000)``) against a
    genuinely FRESH namespace -- every existing seed test seeds a namespace
    that is either already fresh-and-small or mid-sequence, none exercise the
    maximum seed on its very first use. Expected to PASS today; it is a
    guard against a future regression, not a bug this run is proving."""
    ns = "max-seed-fresh"
    first = _reserve(client, ns, initial_value=1_000_000_000)
    assert first.status_code == 201, first.get_json()
    assert first.get_json()["value"] == 1_000_000_001

    second = _reserve(client, ns)
    assert second.get_json()["value"] == 1_000_000_002

    counters = {c["namespace"]: c["current_value"]
                for c in client.get(f"{PROJ}/counters").get_json()}
    assert counters[ns] == 1_000_000_002


# --------------------------------------------------------------------------- #
# Validation (Marshmallow -> 422 -> OpenAPI)
# --------------------------------------------------------------------------- #
def test_negative_seed_rejected(client, project):
    resp = _reserve(client, "migration", initial_value=-1)
    assert resp.status_code == 422, resp.get_json()


def test_oversized_seed_rejected(client, project):
    resp = _reserve(client, "migration", initial_value=1_000_000_001)
    assert resp.status_code == 422, resp.get_json()


def test_non_integer_seed_rejected(client, project):
    assert _reserve(client, "migration", initial_value="lots").status_code == 422
    assert _reserve(client, "migration", initial_value=1.5).status_code == 422
    assert _reserve(client, "migration", initial_value=None).status_code == 422
    assert _reserve(client, "migration", initial_value="28").status_code == 422  # strict


def test_rejected_seed_does_not_create_the_counter(client, project):
    """A 422 must not have touched the counter — the namespace is still fresh,
    so a later legitimate seed still applies."""
    assert _reserve(client, "task-key-MOBILE", initial_value=-5).status_code == 422
    assert client.get(f"{PROJ}/counters").get_json() == []
    assert _reserve(client, "task-key-MOBILE", initial_value=28).get_json()["value"] == 29


# --------------------------------------------------------------------------- #
# P1-B: `namespace` must not be able to seed the server's OWN internal
# counters (the lock fence, the change-log sequence) -- they share the same
# counters keyspace as user reservations.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("namespace", [LOCK_FENCE_NAMESPACE, CHANGELOG_NAMESPACE])
def test_reserved_internal_namespaces_rejected(client, project, namespace):
    """Both with and without ``initial_value``, reserving against an internal
    namespace must 422 and must NOT disturb the internal counter.

    Red today on both backends: e.g.
    ``{"namespace": "lock-fence", "initial_value": 1000000000}`` -> 201,
    value 1000000001, after which the next real lock acquire is handed
    fence 1000000002."""
    plain = _reserve(client, namespace)
    assert plain.status_code == 422, plain.get_json()
    # NSCHARSET: the reserved-name denylist is an exact-match on
    # ``_validate_namespace``, wholly independent of the charset regex widened
    # to admit ':' and '/' -- assert the actual reserved-namespace wording so
    # a regression that instead 422s via the (unrelated) charset validator
    # would be caught rather than passing vacuously on status code alone.
    plain_errors = plain.get_json()["errors"]["json"]["namespace"]
    assert any("reserved for internal server use" in msg for msg in plain_errors), plain_errors

    seeded = _reserve(client, namespace, initial_value=1_000_000_000)
    assert seeded.status_code == 422, seeded.get_json()
    seeded_errors = seeded.get_json()["errors"]["json"]["namespace"]
    assert any("reserved for internal server use" in msg for msg in seeded_errors), seeded_errors

    reservations = client.get(f"{PROJ}/reservations",
                              query_string={"namespace": namespace}).get_json()
    assert reservations == []

    counters = {c["namespace"] for c in client.get(f"{PROJ}/counters").get_json()}
    assert namespace not in counters


def test_namespace_length_and_charset_validated(client, project):
    """``namespace`` is currently an unvalidated bare ``fields.Str`` (no
    length cap, no charset restriction, backed by an unbounded ``Text``
    column on both backends) -- every case below is accepted (201) today, so
    every assertion in the first half is red. Allowed shape: first char
    ``[A-Za-z0-9]``, remainder ``[A-Za-z0-9._:/-]``, max 64 chars -- ':' and
    '/' were added (NSCHARSET) to admit the 'lock:<repo-relative-path>'
    convention a live external consumer uses to treat ``reserve_number`` as a
    poor-man's file mutex; '#' stays excluded (it is the DynamoDB sort-key
    delimiter -- see ``ReservationIn.namespace``'s comment in
    ``app/schemas.py``).

    Also covers the trailing-newline HIGH finding (security / data-reviewer
    P2-1 / reliability F6): the charset regex used to be anchored with
    ``^...$``, and Python's ``$`` matches immediately BEFORE a trailing
    newline (not just end-of-string), so ``{"namespace": "migration\\n"}``
    was accepted as 201 -- a distinct counter that renders identically to
    the real 'migration' namespace in ``GET /counters`` and injects a raw
    newline into the 'reserved ...' event message (log-injection adjacent).
    Now anchored ``\\A...\\Z`` (no such exception), so these must all 422."""
    invalid = [
        "",              # empty
        "   ",           # whitespace-only
        "a" * 65,        # over the 64-char cap
        "mig ration",    # embedded space
        "a b",           # space
        "migration\n",   # trailing newline -- exploited the old $-vs-\Z gap
        "lock-fence\n",  # trailing newline on a RESERVED internal namespace
        "a\r",           # trailing carriage return
        "\nmigration",   # leading newline
        "lock:a#b",      # '#' remains excluded even alongside the new chars
        "a#b",           # '#' remains excluded, plain case
        ":foo",          # leading non-alphanumeric -- ':' now legal, but not first
        "/foo",          # leading non-alphanumeric -- '/' now legal, but not first
        ".foo",          # leading non-alphanumeric -- '.'
        "-foo",          # leading non-alphanumeric -- '-'
    ]
    for ns in invalid:
        resp = _reserve(client, ns)
        assert resp.status_code == 422, (ns, resp.get_json())

    # None of the rejected newline-bearing namespaces above may have slipped
    # a counter into existence (e.g. as its stripped/truncated form).
    counters = {c["namespace"] for c in client.get(f"{PROJ}/counters").get_json()}
    assert not any("\n" in ns or "\r" in ns for ns in counters), counters
    assert "migration" not in counters  # the 422s must not have created it either

    # Legitimate shapes already in use elsewhere in this file / the suite
    # must keep working, PLUS the new ':' / '/' shapes NSCHARSET admits.
    legit = [
        "migration", "task-key-MOBILE", "race-seed", "a.b_c-1",
        "mig/ration",                              # '/' anywhere but first char
        "lock:gen_mic",                            # ':'-only case
        "lock:pcb-ecp5-fx3-board/gen/gen_mic.py",  # the real external consumer
    ]
    for ns in legit:
        resp = _reserve(client, ns)
        assert resp.status_code == 201, (ns, resp.get_json())

    # The 64-char cap did not move with the charset widening: an over-length
    # namespace built purely from the NEW characters still 422s, while the
    # exact boundary (64 chars) still 201s.
    base = "lock:a/" + "b" * 57  # 64 chars total
    assert len(base) == 64
    resp_ok = _reserve(client, base)
    assert resp_ok.status_code == 201, (base, resp_ok.get_json())

    over = base + "c"  # 65 chars
    assert len(over) == 65
    resp_over = _reserve(client, over)
    assert resp_over.status_code == 422, (over, resp_over.get_json())


def test_seed_documented_in_openapi(client, project):
    spec = client.get("/openapi.json").get_json()
    prop = spec["components"]["schemas"]["ReservationIn"]["properties"]["initial_value"]
    assert prop["minimum"] == 0
    assert prop["maximum"] == 1_000_000_000
    assert "initial_value + 1" in prop["description"]
    assert "IGNORED" in prop["description"]


def test_autoseed_documented_in_openapi(client, project):
    """RES-SEED (2b): /openapi.json is the contract agents actually consume, so
    the auto-seed behaviour and BOTH 409 causes must be pinned there -- not just
    in AGENTS_API.md, which no client parses. Without this, a future edit could
    silently drop the auto-seed sentence (leaving the old, now-false "Default 0
    (first value 1)" reading) or drop the non-retryable 409, which would steer a
    generic retry-on-409 client into an infinite loop on a deterministic error."""
    spec = client.get("/openapi.json").get_json()

    prop = spec["components"]["schemas"]["ReservationIn"]["properties"]["initial_value"]
    desc = prop["description"]
    # Pin the SUBSTANTIVE clauses, not merely the word "auto-seed" -- that
    # string appears in two sentences, so asserting on it alone still passes
    # when the mechanism sentence is removed (verified by mutation).
    assert "auto-seeds from the highest matching" in desc, desc   # the mechanism
    assert "not a collision guarantee" in desc, desc              # the caveat
    assert "never " in desc and "retroactive" in desc, desc       # birth-only
    assert "SUPPRESSES auto-seed" in desc, desc                   # the escape hatch
    # The old absolute claim must NOT have come back.
    assert "Default 0 (first value 1)." not in desc, desc

    # Both 409 causes, with their OPPOSITE remedies, on the route that emits them.
    r409 = (spec["paths"]["/api/v1/projects/{slug}/reservations"]["post"]
            ["responses"]["409"]["description"])
    assert "repeat" in r409.lower(), r409          # occupied range -> retry
    assert "initial_value" in r409, r409           # scan cap -> do NOT retry


def test_namespace_pattern_documented_in_openapi(client, project):
    """NSCHARSET: the OpenAPI document (the interface contract agents actually
    read) must still render 200, and the ``ReservationIn.namespace`` JSON
    Schema ``pattern`` must be the WIDENED regex, round-tripped through
    OpenAPI/JSON serialisation intact -- a mangled regex in the spec would be a
    silent break invisible to the HTTP-level accept/reject tests above.

    Scope note (raised by the security gate, P2): this asserts the pattern
    compiles under **Python** ``re``, which is the semantics the SERVER
    validates with. It deliberately does NOT claim the emitted pattern is
    compilable by a JSON Schema validator -- JSON Schema specifies ECMA-262,
    which has no ``\\A``/``\\Z``, so a JS consumer of ``/openapi.json`` cannot
    use this pattern. That gap is PRE-EXISTING (the ``\\A...\\Z`` anchoring
    shipped with RES-1 P1-B and is deliberate: Python's ``$`` matches before a
    trailing newline, which is how ``lock-fence\\n`` was once accepted as a
    201), so it is filed as a follow-up (RES-OPENAPI-REGEX) rather than fixed
    under a deploy-blocking charset change.

    Do NOT describe that gap as simply "failing closed" -- an earlier revision
    of this docstring did, and the security gate showed it is wrong in the one
    direction that matters. Under ECMA-262 ``\\A``/``\\Z`` are identity escapes
    (literal ``A``/``Z``) and ``pattern`` is UNANCHORED, so the emitted regex
    reads as a search for ``A[A-Za-z0-9][A-Za-z0-9._:/-]*Z`` anywhere in the
    string. Verified with node 20: it rejects ``migration`` and
    ``lock:a/b.py`` (closed, as claimed) but ACCEPTS ``xxx#Aa/bZ###`` -- i.e. a
    client-side validator would green-light a namespace containing ``#``, the
    very character whose exclusion is the security control. It fails closed for
    legitimate values and does not enforce the ``#`` exclusion at all. (That is
    the NON-``u`` behaviour; a validator compiling with the ``u``/``v`` flag
    instead gets a ``SyntaxError`` on ``\\A``, so the constraint is either a
    hard error or silently dropped depending on the library -- a third
    outcome, none of them useful.) Only the server-side Python validation is
    authoritative, which is why this is a P2 follow-up and not a blocker."""
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    spec = resp.get_json()
    prop = spec["components"]["schemas"]["ReservationIn"]["properties"]["namespace"]
    pattern = prop["pattern"]
    assert ":" in pattern
    assert "/" in pattern
    # The pattern itself must still compile (proves it round-tripped through
    # OpenAPI/JSON serialisation intact rather than being mangled).
    compiled = re.compile(pattern)
    assert compiled.match("lock:pcb-ecp5-fx3-board/gen/gen_mic.py")
    assert compiled.match("mig/ration")
    assert not compiled.match("a#b")


# --------------------------------------------------------------------------- #
# RES-SEED (2b): auto-seed a brand-new namespace from the max existing task
# key matching its prefix -- no ``initial_value`` required from the caller.
#
# Semantics under test (see ``app/storage/base.py`` for the shared pure
# helpers both adapters call):
#
# * The namespace's ``-``-boundary suffixes are candidate task-key prefixes.
#   Each candidate must first pass the FREE syntactic shape gate
#   (``shaped_prefix_candidates`` / ``_PREFIX_SHAPE_RE`` -- an ALL-CAPS
#   alphanumeric-with-hyphens shape, zero storage reads) before it is worth
#   a read at all. The match against real task keys is PROJECT-WIDE and
#   prefix-based -- it does NOT depend on an epic row of that name existing.
# * If ANY shape-gate-surviving candidate has a matching ``<prefix>-<n>``
#   task key somewhere in the project, the seed is the highest such ``n``.
# * A caller-supplied non-zero ``initial_value`` SUPPRESSES auto-seed
#   entirely -- it is taken as-is, never ``max()``-combined with the
#   derived seed (see ``TestAutoSeedExplicitSeedInteraction`` below).
# * If NO candidate survives the shape gate (e.g. ``lock:...`` or plain
#   ``migration``), behaviour is byte-identical to before this feature
#   existed (first value 1, ``initial_value`` semantics unchanged) --
#   crucially, NOT EVEN THE COUNTER PROBE runs; this is a guaranteed
#   zero-read no-op, not merely "the task table is not scanned".
# * Only fires when the namespace's counter does not yet exist -- an
#   established counter is NEVER retroactively bumped.
# --------------------------------------------------------------------------- #
def _epic(client, key):
    resp = client.post(f"{PROJ}/epics", json={"key": key, "title": key})
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def _mktask(client, key=None, **kw):
    resp = client.post(f"{PROJ}/tasks", json={"title": key or "untitled", "key": key, **kw})
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


class TestAutoSeedMatchesExistingTaskKeyPrefix:
    """Case 1: the reported bug. A namespace decorated around a prefix that
    matches existing task keys must seed from that prefix's highest task
    number, on both backends -- regardless of whether an epic of that name
    exists (there is no epic gate; the match is project-wide task-key
    prefix matching)."""

    def test_task_key_prefix_shape(self, client, project):
        """The exact field report: epic AUTH, task AUTH-8, first-ever
        ``task-key-AUTH`` reservation must return 9, never 8 (a collision
        with the pre-existing task) and never 1 (ignoring it entirely)."""
        _epic(client, "AUTH")
        _mktask(client, "AUTH-8", epic_key="AUTH")

        resp = _reserve(client, "task-key-AUTH")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 9

        # and it keeps counting from there, unaffected by further auto-seed
        # logic (the counter now exists).
        assert _reserve(client, "task-key-AUTH").get_json()["value"] == 10

    def test_longer_decoration_prefix_shape(self, client, project):
        """A longer decorated namespace (``epic-task-key-DOCS``) must still
        match via its ``-``-boundary suffix ``DOCS``."""
        _epic(client, "DOCS")
        _mktask(client, "DOCS-3", epic_key="DOCS")

        resp = _reserve(client, "epic-task-key-DOCS")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 4

    def test_plain_suffix_shape(self, client, project):
        """The namespace IS the epic key, undecorated -- the trivial
        single-candidate case."""
        _epic(client, "MOBILE")
        _mktask(client, "MOBILE-15", epic_key="MOBILE")

        resp = _reserve(client, "MOBILE")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 16


class TestAutoSeedShapeGateRejectionIsHistoricBehaviour:
    """Case 2: when no candidate prefix survives the free syntactic shape
    gate (a lowercase or path-shaped namespace such as ``lock:...`` or
    plain ``migration``), behaviour is UNCHANGED -- first value 1 -- even in
    the presence of unrelated numeric-keyed tasks elsewhere in the project.
    This passes because the SHAPE GATE rejects the candidate before any
    task-key match is attempted, not because no epic of that name exists."""

    def test_lock_style_namespace_with_unrelated_numeric_tasks(self, client, project):
        _epic(client, "OTHER")
        _mktask(client, "OTHER-99", epic_key="OTHER")

        resp = _reserve(client, "lock:pcb-ecp5-fx3-board/gen/gen_mic.py")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 1

    def test_plain_migration_namespace_with_unrelated_numeric_tasks(self, client, project):
        _epic(client, "OTHER")
        _mktask(client, "OTHER-99", epic_key="OTHER")

        resp = _reserve(client, "migration")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 1


def test_autoseed_only_at_creation_never_retroactive(client, project):
    """Case 3: a namespace already reserved once is a live counter -- a task
    matching its prefix created AFTERWARD must never bump it."""
    resp = _reserve(client, "task-key-ONLYAT")
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["value"] == 1

    _epic(client, "ONLYAT")
    _mktask(client, "ONLYAT-50", epic_key="ONLYAT")

    resp = _reserve(client, "task-key-ONLYAT")
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["value"] == 2  # NOT 51


class TestAutoSeedExplicitSeedInteraction:
    """Case 4 (SECOND-ROUND BEHAVIOUR CHANGE): a caller-supplied, non-zero
    ``initial_value`` now SUPPRESSES auto-seed entirely -- it is taken as-is,
    never ``max()``-combined with the derived seed. Previously (round 1) the
    effective seed was ``max(caller initial_value, auto_seed)``; the second
    round's adjudication is that an explicit seed is the caller stating the
    high-water mark outright, so their word is taken and the auto-seed scan
    is skipped -- see ``app/storage/base.py``'s RES-SEED module docstring and
    ``AGENTS_API.md`` -> 'Seed a namespace over pre-existing numbering'."""

    def test_explicit_seed_above_autoseed_is_used_as_is(self, client, project):
        _epic(client, "HI")
        _mktask(client, "HI-5", epic_key="HI")

        resp = _reserve(client, "task-key-HI", initial_value=20)
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 21  # initial_value + 1, auto-seed skipped

    def test_explicit_seed_below_autoseed_suppresses_autoseed_entirely(self, client, project):
        """A caller-supplied ``initial_value`` LOWER than what auto-seed would
        have derived is no longer bumped up to the derived value -- auto-seed
        does not run at all once an explicit non-zero seed is present."""
        _epic(client, "LO")
        _mktask(client, "LO-30", epic_key="LO")

        resp = _reserve(client, "task-key-LO", initial_value=2)
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 3  # initial_value + 1, NOT 31 (auto-seed skipped)


def test_autoseed_racing_first_call_never_collides_or_lowballs(app, project, caplog):
    """Case 5 -- THE CONCURRENCY PROOF. N threads race the FIRST-EVER
    reservation on a namespace that auto-seeds from an existing task-key
    prefix. Every caller independently computes the SAME auto_seed (the task
    table is unchanged during the race), so if the implementation degraded to
    read-max-then-write, EVERY racer would compute ``value = seed + 1`` and
    they would all collide on the same number. The atomic upsert must instead
    treat the auto_seed as a mere HINT into the create arm of the SAME
    single-statement allocation the plain claim race already relies on: only
    the winning create observes the seed, everyone else falls into the
    increment arm -- so the outcome must be N DISTINCT values, forming a
    contiguous block starting strictly above the pre-existing task number.

    DISCRIMINATION NOTE (reliability-reviewer, round 2): the distinct/
    contiguous assertions alone do NOT discriminate a correct atomic seed from
    a broken check-then-set materialisation -- the ``attribute_not_exists``/
    ``uq_reservation_value`` audit-row guard plus the bounded in-request retry
    (``app/services.py``, ``app/storage/dynamo.py``) silently absorbs a
    duplicate the counter handed out and walks the caller onto a fresh number,
    so ``distinct == n`` and a contiguous block survive even when the counter
    itself briefly regressed. The assertion that actually catches that is
    ``assert collisions == []`` below: a genuinely atomic seed never trips the
    backstop AT ALL, so the "collided ... retrying" warning must never fire.
    A ``threading.Barrier`` forces full overlap of all n callers' POSTs so the
    race is exercised deterministically rather than by luck of scheduling
    (measured overlap swung 4/20-14/20 across runs without it)."""
    c0 = app.test_client()
    epic = c0.post(f"{PROJ}/epics", json={"key": "RACE", "title": "RACE"})
    assert epic.status_code == 201, epic.get_json()
    seeded_task = c0.post(f"{PROJ}/tasks",
                          json={"title": "t", "key": "RACE-42", "epic_key": "RACE"})
    assert seeded_task.status_code == 201, seeded_task.get_json()

    n = 20
    barrier = threading.Barrier(n)
    values: list[int] = []
    errors: list[str] = []
    lock = threading.Lock()

    def worker(idx):
        c = app.test_client()
        barrier.wait()  # force maximum overlap: all n POSTs fire together
        resp = c.post(f"{PROJ}/reservations",
                      json={"namespace": "task-key-RACE", "reserved_by": f"a{idx}"})
        with lock:
            if resp.status_code != 201:
                errors.append(f"{resp.status_code} {resp.get_json()}")
            else:
                values.append(resp.get_json()["value"])

    with caplog.at_level(logging.WARNING):
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    collisions = [r for r in caplog.records
                  if _COLLISION_RETRY_SUBSTRING in r.getMessage()]

    assert errors == []
    assert len(values) == n
    assert len(set(values)) == n                       # distinct: no collision
    assert min(values) == 43                            # strictly above the seed (42)
    assert sorted(values) == list(range(43, 43 + n))    # contiguous, no gaps/dupes
    # THE discriminating assertion: the atomic seed must never have needed the
    # collision backstop -- if it fired, the counter silently handed out a
    # duplicate that was only corrected after the fact.
    assert collisions == [], (
        f"the collision-retry backstop fired {len(collisions)} time(s) during "
        f"the auto-seed race -- the counter handed out at least one duplicate "
        f"value that was silently absorbed by the retry loop, meaning the "
        f"auto-seed materialisation is not truly atomic: "
        f"{[r.getMessage() for r in collisions]}"
    )

    counters = {c["namespace"]: c["current_value"]
                for c in app.test_client().get(f"{PROJ}/counters").get_json()}
    assert counters["task-key-RACE"] == max(values)


class TestAutoSeedSkipsUnparsableOrKeylessTasks:
    """Case 6: a non-numeric suffix must be ignored rather than crashing or
    being truncated, and a keyless task (``key`` absent/None) must not break
    the scan -- especially on DynamoDB, where the attribute is simply
    absent from the item rather than present-and-null."""

    def test_non_numeric_suffix_is_ignored_not_truncated(self, client, project):
        _epic(client, "RULEPERF")
        _mktask(client, "RULEPERF-3", epic_key="RULEPERF")
        _mktask(client, "RULEPERF-9c", epic_key="RULEPERF")  # must NOT parse as 9

        resp = _reserve(client, "task-key-RULEPERF")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 4  # from RULEPERF-3, NOT 10 (9c -> 9 + 1)

    def test_keyless_task_does_not_break_the_scan(self, client, project):
        _epic(client, "RULEPERF")
        _mktask(client, "RULEPERF-5", epic_key="RULEPERF")
        _mktask(client, key=None, epic_key="RULEPERF")  # keyless task

        resp = _reserve(client, "task-key-RULEPERF")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 6


# --------------------------------------------------------------------------- #
# Case 7 (secondary): unit coverage of the three pure helpers directly.
# --------------------------------------------------------------------------- #
class TestTaskKeyPrefixCandidates:
    def test_no_dash_yields_itself_only(self):
        from app.storage.base import task_key_prefix_candidates
        assert task_key_prefix_candidates("migration") == ["migration"]

    def test_task_key_style_namespace(self):
        from app.storage.base import task_key_prefix_candidates
        assert task_key_prefix_candidates("task-key-AUTH") == [
            "task-key-AUTH", "key-AUTH", "AUTH",
        ]

    def test_longer_decoration(self):
        from app.storage.base import task_key_prefix_candidates
        assert task_key_prefix_candidates("epic-task-key-DOCS") == [
            "epic-task-key-DOCS", "task-key-DOCS", "key-DOCS", "DOCS",
        ]


class TestParseTaskKey:
    def test_parses_prefix_and_number(self):
        from app.storage.base import parse_task_key
        assert parse_task_key("AUTH-8") == ("AUTH", 8)

    def test_multi_dash_prefix(self):
        from app.storage.base import parse_task_key
        assert parse_task_key("task-key-AUTH-8") == ("task-key-AUTH", 8)

    def test_non_numeric_suffix_does_not_parse(self):
        from app.storage.base import parse_task_key
        assert parse_task_key("RULEPERF-9c") is None

    def test_no_dash_does_not_parse(self):
        from app.storage.base import parse_task_key
        assert parse_task_key("NODASH") is None


class TestMaxTaskKeyNumber:
    def test_finds_max_among_matching_prefixes(self):
        from app.storage.base import max_task_key_number
        keys = ["AUTH-3", "AUTH-8", "AUTH-1", "OTHER-99"]
        assert max_task_key_number(keys, {"AUTH"}) == 8

    def test_ignores_non_matching_prefixes(self):
        from app.storage.base import max_task_key_number
        keys = ["OTHER-99"]
        assert max_task_key_number(keys, {"AUTH"}) == 0

    def test_skips_none_and_unparsable(self):
        from app.storage.base import max_task_key_number
        keys = [None, "RULEPERF-9c", "RULEPERF-3"]
        assert max_task_key_number(keys, {"RULEPERF"}) == 3

    def test_empty_iterable_returns_zero(self):
        from app.storage.base import max_task_key_number
        assert max_task_key_number([], {"AUTH"}) == 0


class TestShapedPrefixCandidates:
    """Case 8: direct unit coverage of the free (zero-storage-read) shape
    gate. 'Accept' means the given string survives AS A CANDIDATE of itself
    (it has no other '-'-boundary suffixes to interfere); 'reject' means the
    given string never appears in its own candidate list — for a namespace
    like ``task-key-AUTH`` a shorter suffix (``AUTH``) may still legitimately
    survive even though the namespace itself is rejected."""

    def test_accepts_valid_shapes(self):
        from app.storage.base import shaped_prefix_candidates
        assert shaped_prefix_candidates("AUTH") == ["AUTH"]
        assert "SEC-FIX" in shaped_prefix_candidates("SEC-FIX")
        assert shaped_prefix_candidates("P0") == ["P0"]

    def test_rejects_decorated_or_lowercase_shapes(self):
        from app.storage.base import shaped_prefix_candidates
        assert "task-key-AUTH" not in shaped_prefix_candidates("task-key-AUTH")
        assert "key-AUTH" not in shaped_prefix_candidates("key-AUTH")
        assert shaped_prefix_candidates("lock:foo") == []
        assert shaped_prefix_candidates("migration") == []
        assert shaped_prefix_candidates("Auth") == []
        assert shaped_prefix_candidates("") == []


# --------------------------------------------------------------------------- #
# Round-2 gap: the seed clamp (RESERVE_SEED_MAX) applies to the AUTO-SEED path
# too, not just the explicit `initial_value` field validator -- an
# out-of-range numeric suffix on a real task key must be SKIPPED by the scan,
# never poison the derived seed. Epic-independent (the epic gate was removed).
# --------------------------------------------------------------------------- #
class TestAutoSeedSkipsKeysAboveReserveSeedMax:
    def test_key_above_max_is_skipped_entirely(self, client, project):
        """A task keyed with a numeric suffix ABOVE RESERVE_SEED_MAX must not
        be used as a seed at all -- the first-ever reservation must NOT 500
        (Postgres) and must NOT return RESERVE_SEED_MAX + 1 (DynamoDB); it
        must fall back to the historic first-value-1 behaviour."""
        _mktask(client, f"AUTH-{RESERVE_SEED_MAX + 987654321}")

        resp = _reserve(client, "task-key-AUTH")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 1

    def test_key_exactly_at_max_is_used(self, client, project):
        """The boundary itself is a legitimate seed."""
        _mktask(client, f"AUTH-{RESERVE_SEED_MAX}")

        resp = _reserve(client, "task-key-AUTH")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == RESERVE_SEED_MAX + 1

    def test_key_one_above_max_is_skipped(self, client, project):
        """One past the boundary is already out of range."""
        _mktask(client, f"AUTH-{RESERVE_SEED_MAX + 1}")

        resp = _reserve(client, "task-key-AUTH")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 1

    def test_in_range_key_still_wins_over_an_out_of_range_sibling(self, client, project):
        """An out-of-range key coexisting with a legitimate in-range key must
        not suppress the legitimate one -- the scan simply skips the
        unusable row and keeps the valid max."""
        _mktask(client, "AUTH-8")
        _mktask(client, f"AUTH-{RESERVE_SEED_MAX + 1}")

        resp = _reserve(client, "task-key-AUTH")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 9


# --------------------------------------------------------------------------- #
# Round-2 gap: HTTP-level proof of the shape gate -- lowercase / path-shaped /
# plain namespaces must never auto-seed even with matching-looking tasks
# present, and must do so touching the task table ZERO times. Also the
# multi-segment, epic-independent case the removed epic gate used to drop.
# --------------------------------------------------------------------------- #
def _spy_on_autoseed_task_read(app, monkeypatch):
    """Monkeypatches the ONE call-site each backend's ``_auto_seed`` uses to
    touch the task table for its scan (never the cheap counter-existence
    probe), and returns a mutable ``{"n": <count>}`` the caller can assert on
    after making requests. Precise rather than a blanket "no reads at all"
    patch, so it does not also (mis)count unrelated reads (project lookup,
    idempotency, the counter-existence probe itself) that legitimately happen
    on every reservation regardless of auto-seed."""
    calls = {"n": 0}
    if app._backend == "postgres":
        from app.storage.postgres import PostgresBackend
        orig = PostgresBackend._escape_like

        def spy(value):
            calls["n"] += 1
            return orig(value)

        monkeypatch.setattr(PostgresBackend, "_escape_like", staticmethod(spy))
    else:
        from app.storage.dynamo import DynamoBackend
        orig = DynamoBackend._query

        def spy(self, *, max_items=None, **kwargs):
            if kwargs.get("ExpressionAttributeNames") == {"#k": "key"}:
                calls["n"] += 1
            return orig(self, max_items=max_items, **kwargs)

        monkeypatch.setattr(DynamoBackend, "_query", spy)
    return calls


class TestAutoSeedShapeGateHttpLevel:
    def test_lowercase_and_path_shaped_and_plain_namespaces_never_autoseed(
        self, app, client, project, monkeypatch,
    ):
        """Matching-looking tasks exist under an UPPERCASE prefix, but every
        namespace under test is itself lowercase/path-shaped/plain, so none
        of them ever survive the shape gate -- zero task reads, first value 1
        in every case."""
        _mktask(client, "PCB-3")   # uppercase, matching-looking, but irrelevant
        _mktask(client, "MIGRATION-5")

        calls = _spy_on_autoseed_task_read(app, monkeypatch)

        for ns in (
            "lock:pcb-ecp5-fx3-board/gen/gen_mic.py",
            "migration",
        ):
            resp = _reserve(client, ns)
            assert resp.status_code == 201, (ns, resp.get_json())
            assert resp.get_json()["value"] == 1, (ns, resp.get_json())

        assert calls["n"] == 0, (
            f"the shape gate must reject these namespaces with ZERO task-table "
            f"reads; the auto-seed scan ran {calls['n']} time(s)"
        )

    def test_multi_segment_prefix_autoseeds_without_an_epic_row(self, client, project):
        """SEC-FIX-11 case: the namespace's SUFFIX (not the whole decorated
        string) matches a real task-key prefix that has NO corresponding epic
        row at all -- the removed epic gate used to silently drop this."""
        _mktask(client, "SEC-FIX-11")  # deliberately no epic_key, no epic row

        resp = _reserve(client, "task-key-SEC-FIX")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 12


# --------------------------------------------------------------------------- #
# Round-2 gap: the literal example from the task filing -- initial_value:5
# against a pre-existing AUTH-40 must return 6, never 41 (auto-seed fully
# suppressed by an explicit non-zero seed, not max()-combined).
# --------------------------------------------------------------------------- #
def test_explicit_seed_suppresses_autoseed_literal_example(client, project):
    _mktask(client, "AUTH-40")

    resp = _reserve(client, "task-key-AUTH", initial_value=5)
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["value"] == 6  # NOT 41


# --------------------------------------------------------------------------- #
# Round-2 gap: Unicode digits must not parse as decimal — \d is Unicode-aware
# but _TASK_KEY_RE deliberately restricts to ASCII [0-9] only.
# --------------------------------------------------------------------------- #
def test_unicode_digit_suffix_does_not_parse_as_a_task_number():
    from app.storage.base import parse_task_key
    # U+0668 ARABIC-INDIC DIGIT EIGHT -- str.isdigit()/int() would happily
    # read this as 8; ASCII-only [0-9] must not.
    assert parse_task_key("AUTH-٨") is None


def test_unicode_digit_suffix_does_not_autoseed_over_http(client, project):
    """The end-to-end proof: a task keyed with an Arabic-Indic '8' suffix
    must not be picked up by the auto-seed scan at all -- first value stays
    1, never 9."""
    _mktask(client, "AUTH-٨")

    resp = _reserve(client, "task-key-AUTH")
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["value"] == 1


# --------------------------------------------------------------------------- #
# Optional (DynamoDB-only): the auto-seed reads must be strongly consistent.
# DynamoDB Local can't observe eventual-consistency lag, so this only proves
# the KWARG is actually sent -- see app/storage/dynamo.py's _auto_seed
# docstring for why that matters on real AWS.
# --------------------------------------------------------------------------- #
def test_dynamo_autoseed_reads_use_consistent_read(app, client, project, monkeypatch):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-specific: asserts ConsistentRead=True is sent.")

    from app.storage import keys as K
    from app.storage.dynamo import DynamoBackend

    _mktask(client, "CONS-8")

    seen = {"get_consistent": [], "query_consistent": []}
    orig_get = DynamoBackend._get
    orig_query = DynamoBackend._query

    def spy_get(self, pk, sk, *, consistent=False):
        if sk == K.counter_sk("task-key-CONS"):
            seen["get_consistent"].append(consistent)
        return orig_get(self, pk, sk, consistent=consistent)

    def spy_query(self, *, max_items=None, **kwargs):
        if kwargs.get("ExpressionAttributeNames") == {"#k": "key"}:
            seen["query_consistent"].append(kwargs.get("ConsistentRead"))
        return orig_query(self, max_items=max_items, **kwargs)

    monkeypatch.setattr(DynamoBackend, "_get", spy_get)
    monkeypatch.setattr(DynamoBackend, "_query", spy_query)

    resp = _reserve(client, "task-key-CONS")
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["value"] == 9

    assert seen["get_consistent"] == [True], seen
    assert seen["query_consistent"] == [True], seen


# --------------------------------------------------------------------------- #
# Round-3 gap: the scan cap (RESERVE_AUTOSEED_MAX_ITEMS) and the just-landed
# DynamoDB/Postgres population-parity fix for it had zero test coverage.
# Postgres's SQL ``LIKE '<prefix>-%'`` predicate already scoped the cap to
# prefix-MATCHING task-key rows only; the DynamoDB ``FilterExpression`` used
# to cap on EVERY task in the project regardless of prefix, so an unrelated
# flood of non-matching tasks could trip the fail-closed 409 even though the
# real matched population was tiny. The fix pushes a ``begins_with`` key
# predicate into DynamoDB's ``FilterExpression`` (``key_match`` in
# ``app/storage/dynamo.py``'s ``_auto_seed``) so both backends count the SAME
# matched population against the cap.
# --------------------------------------------------------------------------- #
def _patch_autoseed_cap(monkeypatch, cap):
    """Patches ``RESERVE_AUTOSEED_MAX_ITEMS`` in BOTH adapter modules.

    Both adapters do ``from .base import RESERVE_AUTOSEED_MAX_ITEMS``, which
    binds a plain module-level name -- patching ``app.storage.base`` does
    NOTHING, since each adapter's own module global is what the running code
    actually reads. Patching both modules unconditionally is harmless: only
    the module backing the ``app`` fixture's active backend is ever
    exercised in a given parametrised run."""
    import app.storage.dynamo as dynamo_mod
    import app.storage.postgres as postgres_mod

    monkeypatch.setattr(postgres_mod, "RESERVE_AUTOSEED_MAX_ITEMS", cap)
    monkeypatch.setattr(dynamo_mod, "RESERVE_AUTOSEED_MAX_ITEMS", cap)


class TestAutoSeedCapCountsOnlyPrefixMatchingTasks:
    """The parity-fix regression test (Gate A). A flood of NON-matching tasks
    (a different prefix AND keyless tasks -- keyless matters specifically on
    DynamoDB, where the ``key`` attribute is simply absent rather than
    present-and-null) must never count against the cap for an unrelated
    namespace; only the ONE task actually matching the ``CAP-`` prefix does."""

    def test_cap_ignores_non_matching_tasks(self, client, project, monkeypatch):
        _patch_autoseed_cap(monkeypatch, 5)

        _mktask(client, "CAP-3")            # the one MATCHING task
        for i in range(10):
            _mktask(client, f"ZZZ-{i}")     # different prefix -- non-matching
        for _ in range(9):
            _mktask(client, key=None)       # keyless -- non-matching

        resp = _reserve(client, "task-key-CAP")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 4  # from CAP-3, unaffected by the flood


# --------------------------------------------------------------------------- #
# Round-3 gap: the fail-closed cap itself (reliability-reviewer's F3) had no
# coverage -- the boundary, the 409 (and that it does NOT burn a counter),
# and the documented recovery via an explicit ``initial_value``.
# --------------------------------------------------------------------------- #
class TestAutoSeedCapFailsClosed:
    def test_at_cap_boundary_succeeds(self, client, project, monkeypatch):
        """Exactly AT the cap (3 matching rows, cap=3) must not mis-fire --
        the boundary itself is still a legitimate, fully-served scan."""
        _patch_autoseed_cap(monkeypatch, 3)
        _mktask(client, "AUTH-1")
        _mktask(client, "AUTH-2")
        _mktask(client, "AUTH-8")

        resp = _reserve(client, "task-key-AUTH")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 9

    def test_over_cap_fails_closed_and_does_not_burn_a_counter(
        self, client, project, monkeypatch,
    ):
        """One row past the cap must fail CLOSED (409), never silently seed
        low -- and the failed call must not create/bump the counter (no
        partial state left behind for a call that never succeeded)."""
        _patch_autoseed_cap(monkeypatch, 3)
        _mktask(client, "AUTH-1")
        _mktask(client, "AUTH-2")
        _mktask(client, "AUTH-3")
        _mktask(client, "AUTH-8")

        resp = _reserve(client, "task-key-AUTH")
        assert resp.status_code == 409, resp.get_json()

        namespaces = {c["namespace"] for c in client.get(f"{PROJ}/counters").get_json()}
        assert "task-key-AUTH" not in namespaces, (
            "a failed auto-seed scan must not burn a counter for the "
            f"namespace it failed to seed: {namespaces!r}"
        )

    def test_explicit_initial_value_recovers_after_the_409(
        self, client, project, monkeypatch,
    ):
        """The documented remedy the 409 message names: an explicit
        ``initial_value`` skips the scan entirely and succeeds."""
        _patch_autoseed_cap(monkeypatch, 3)
        _mktask(client, "AUTH-1")
        _mktask(client, "AUTH-2")
        _mktask(client, "AUTH-3")
        _mktask(client, "AUTH-8")

        resp = _reserve(client, "task-key-AUTH")
        assert resp.status_code == 409, resp.get_json()

        resp = _reserve(client, "task-key-AUTH", initial_value=8)
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["value"] == 9


# --------------------------------------------------------------------------- #
# Round-3 gap: the zero-read guarantee for a shape-gate-rejected namespace
# must hold for BOTH reads ``_auto_seed`` can perform when it does NOT
# short-circuit -- the counter-existence probe AND the task-key scan -- not
# merely the task scan already covered by ``_spy_on_autoseed_task_read``
# above. Reuses that same precise per-call-site spy technique (and the
# DynamoDB ``ConsistentRead`` test's ``_get``/``_query`` filtering) so an
# UNRELATED read elsewhere in the request (project lookup, idempotency
# check, the atomic counter upsert the reservation itself performs AFTER
# auto-seed returns) is never miscounted as an auto-seed read.
# --------------------------------------------------------------------------- #
def _spy_on_autoseed_reads(app, monkeypatch):
    calls = {"n": 0}
    if app._backend == "postgres":
        from sqlalchemy.orm import Session

        orig = Session.execute

        def spy(self, statement, *a, **kw):
            text = str(statement).strip().upper()
            if text.startswith("SELECT") and "COUNTERS" in text:
                calls["n"] += 1  # the counter-existence probe
            elif text.startswith("SELECT") and "TASKS" in text and "KEY" in text:
                calls["n"] += 1  # the task-key scan
            return orig(self, statement, *a, **kw)

        monkeypatch.setattr(Session, "execute", spy)
    else:
        from app.storage.dynamo import DynamoBackend

        orig_get = DynamoBackend._get
        orig_query = DynamoBackend._query

        def spy_get(self, pk, sk, *, consistent=False):
            if isinstance(sk, str) and sk.startswith("COUNTER#"):
                calls["n"] += 1  # the counter-existence probe
            return orig_get(self, pk, sk, consistent=consistent)

        def spy_query(self, *, max_items=None, **kwargs):
            if kwargs.get("ExpressionAttributeNames") == {"#k": "key"}:
                calls["n"] += 1  # the task-key scan
            return orig_query(self, max_items=max_items, **kwargs)

        monkeypatch.setattr(DynamoBackend, "_get", spy_get)
        monkeypatch.setattr(DynamoBackend, "_query", spy_query)
    return calls


class TestAutoSeedShapeGateZeroReadGuarantee:
    def test_shape_gate_rejection_touches_storage_zero_times(
        self, app, client, project, monkeypatch,
    ):
        _mktask(client, "PCB-3")  # uppercase, matching-looking, but irrelevant

        calls = _spy_on_autoseed_reads(app, monkeypatch)

        for ns in (
            "lock:pcb-ecp5-fx3-board/gen/gen_mic.py",
            "migration",
        ):
            resp = _reserve(client, ns)
            assert resp.status_code == 201, (ns, resp.get_json())
            assert resp.get_json()["value"] == 1, (ns, resp.get_json())

        assert calls["n"] == 0, (
            f"the shape gate must reject these namespaces before EITHER the "
            f"counter probe or the task scan runs; auto-seed touched storage "
            f"{calls['n']} time(s)"
        )
