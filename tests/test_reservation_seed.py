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

import re
import threading

import pytest

from app.storage.changelog import CHANGELOG_NAMESPACE
from app.storage.locks import LOCK_FENCE_NAMESPACE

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
