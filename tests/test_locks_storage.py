"""Storage-layer tests for advisory resource leases (LOCK-2 / LOCK-3).

These drive ``current_app.storage.*`` DIRECTLY rather than over HTTP, because the
HTTP surface is LOCK-4 and does not exist yet. They still run against BOTH
backends via the parametrised ``app`` fixture, which is the point: every
guarantee here is a *conditional write* guarantee, and a conditional write that
holds on only one backend is a bug, not a backend difference (``CLAUDE.md``
"Backend parity").

The contract under test is ``AGENT_MUTEX_DEEPDIVE.md`` sections 4.1-4.6 and the
operation/primitive table in 4.8.
"""
from __future__ import annotations

import threading
import time
from dataclasses import fields

import pytest

from app.storage.dto import LockDTO
from app.storage.errors import Conflict, LockHeld, LockNotHeld, NotFound
from app.storage.locks import (
    LOCK_ACTIVE,
    LOCK_BROKEN,
    LOCK_EXPIRED,
    LOCK_FENCE_NAMESPACE,
    LOCK_RELEASED,
    MAX_TTL_SECONDS,
)

RES = "deploy:prod"


@pytest.fixture()
def store(app, project):
    """The storage adapter, inside an app context (the Postgres adapter needs
    one for ``db.session``)."""
    with app.app_context():
        yield app.storage


# --- acquire -------------------------------------------------------------- #
def test_acquire_returns_a_live_lease(store):
    dto = store.acquire_lock("demo", RES, holder="deploy-coordinator",
                             ttl_seconds=300, note="wave 1").result
    assert isinstance(dto, LockDTO)
    assert dto.resource == RES
    assert dto.holder == "deploy-coordinator"
    assert dto.state == LOCK_ACTIVE
    assert dto.ttl_seconds == 300
    assert dto.note == "wave 1"
    assert dto.released_at is None
    assert dto.fence >= 1
    assert dto.is_new is True
    delta = (dto.expires_at - dto.acquired_at).total_seconds()
    assert delta == pytest.approx(300, abs=5)


def test_acquire_uses_default_ttl_when_unspecified(store):
    dto = store.acquire_lock("demo", RES, holder="a").result
    assert dto.ttl_seconds == 900


def test_ttl_above_the_cap_is_clamped_not_rejected(store):
    """Section 4.5: an over-long request is CLAMPED and the granted ttl reported
    back, so one runaway agent cannot park a resource for a day."""
    dto = store.acquire_lock("demo", RES, holder="a", ttl_seconds=86400).result
    assert dto.ttl_seconds == MAX_TTL_SECONDS == 3600


def test_second_holder_is_refused_with_lock_held(store):
    first = store.acquire_lock("demo", RES, holder="agent-one",
                               ttl_seconds=300).result
    with pytest.raises(LockHeld) as exc:
        store.acquire_lock("demo", RES, holder="agent-two", ttl_seconds=300)
    err = exc.value
    assert isinstance(err, Conflict)
    assert err.code == "lock_held"
    assert err.holder == "agent-one"
    assert err.fence == first.fence
    assert err.expires_at == first.expires_at
    assert store.get_lock("demo", RES).holder == "agent-one"


def test_reacquire_by_same_holder_keeps_the_fence_and_extends(store):
    """Section 4.3: not reentrant, but idempotent. Same fence, later expiry,
    is_new False (so LOCK-4 answers 200, not 201)."""
    first = store.acquire_lock("demo", RES, holder="a", ttl_seconds=60).result
    time.sleep(0.01)
    again = store.acquire_lock("demo", RES, holder="a", ttl_seconds=300).result
    assert again.fence == first.fence
    assert again.is_new is False
    assert again.expires_at > first.expires_at
    assert again.acquired_at == first.acquired_at
    assert again.ttl_seconds == 300


def test_expired_lease_is_stolen_inline_with_a_greater_fence(store):
    """Section 4.6: crash recovery is TTL + steal-on-expiry via the SAME
    conditional write. No reaper runs here, and none is needed."""
    first = store.acquire_lock("demo", RES, holder="crashed",
                               ttl_seconds=1).result
    time.sleep(1.2)
    assert store.get_lock("demo", RES).state == LOCK_EXPIRED
    stolen = store.acquire_lock("demo", RES, holder="next", ttl_seconds=60).result
    assert stolen.holder == "next"
    assert stolen.is_new is True
    assert stolen.fence > first.fence
    assert stolen.state == LOCK_ACTIVE


def test_acquire_on_unknown_project_is_not_found(store):
    with pytest.raises(NotFound):
        store.acquire_lock("nope", RES, holder="a")


# --- fencing tokens (4.2) ------------------------------------------------- #
def test_fence_is_strictly_monotonic_across_cycles(store):
    seen = []
    for i in range(6):
        dto = store.acquire_lock("demo", RES, holder="h%d" % i,
                                 ttl_seconds=60).result
        seen.append(dto.fence)
        store.release_lock("demo", RES, holder="h%d" % i, fence=dto.fence)
    assert seen == sorted(seen)
    assert len(set(seen)) == len(seen), seen


def test_fence_is_monotonic_across_different_resources(store):
    """One project-global lock-fence namespace, not one per resource."""
    a = store.acquire_lock("demo", "res:a", holder="h", ttl_seconds=60).result
    b = store.acquire_lock("demo", "res:b", holder="h", ttl_seconds=60).result
    assert b.fence > a.fence


def test_fence_does_not_pollute_the_reservations_audit(store):
    """THE 4.2 landmine: the fence comes from the counter PRIMITIVE, never from
    reserve_number(), which writes a Reservation audit row + an Event per call
    and would make GET /reservations useless."""
    for i in range(3):
        d = store.acquire_lock("demo", "r%d" % i, holder="h",
                               ttl_seconds=60).result
        store.release_lock("demo", "r%d" % i, holder="h", fence=d.fence)
    assert store.list_reservations("demo", None) == []
    counters = {c.namespace: c.current_value for c in store.list_counters("demo")}
    assert counters.get(LOCK_FENCE_NAMESPACE, 0) >= 3


# --- renew (4.1) ---------------------------------------------------------- #
def test_renew_extends_the_expiry(store):
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=60).result
    renewed = store.renew_lock("demo", RES, holder="a", fence=d.fence,
                               ttl_seconds=600)
    assert renewed.expires_at > d.expires_at
    assert renewed.fence == d.fence
    assert renewed.ttl_seconds == 600
    assert renewed.state == LOCK_ACTIVE


def test_renew_rejects_a_different_holder(store):
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=60).result
    with pytest.raises(LockNotHeld) as exc:
        store.renew_lock("demo", RES, holder="impostor", fence=d.fence)
    assert exc.value.code == "lock_not_held"
    assert isinstance(exc.value, Conflict)
    assert store.get_lock("demo", RES).expires_at == d.expires_at


def test_renew_rejects_a_stale_fence(store):
    """The concrete correctness win of fencing: a stale holder cannot extend a
    lease that has already been re-acquired by somebody else."""
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=60).result
    with pytest.raises(LockNotHeld):
        store.renew_lock("demo", RES, holder="a", fence=d.fence + 1)


def test_renew_never_resurrects_an_expired_lease(store):
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=1).result
    time.sleep(1.2)
    with pytest.raises(LockNotHeld):
        store.renew_lock("demo", RES, holder="a", fence=d.fence)


def test_renew_of_an_unleased_resource_is_lock_not_held(store):
    with pytest.raises(LockNotHeld):
        store.renew_lock("demo", "never-leased", holder="a", fence=1)


def test_renew_ttl_is_clamped(store):
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=60).result
    renewed = store.renew_lock("demo", RES, holder="a", fence=d.fence,
                               ttl_seconds=999999)
    assert renewed.ttl_seconds == MAX_TTL_SECONDS


# --- release (4.1) -------------------------------------------------------- #
def test_release_is_idempotent(store):
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=60).result
    assert store.release_lock("demo", RES, holder="a", fence=d.fence) is None
    assert store.release_lock("demo", RES, holder="a", fence=d.fence) is None
    assert store.get_lock("demo", RES).state == LOCK_RELEASED


def test_release_of_a_never_leased_resource_is_idempotent(store):
    assert store.release_lock("demo", "never-leased", holder="a",
                              fence=1) is None


def test_release_by_a_non_holder_fails_loudly_and_the_lease_survives(store):
    """Releasing another agent's lease must NEVER silently succeed."""
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=60).result
    with pytest.raises(LockNotHeld) as exc:
        store.release_lock("demo", RES, holder="impostor", fence=d.fence)
    assert exc.value.code == "lock_not_held"
    still = store.get_lock("demo", RES)
    assert still.state == LOCK_ACTIVE
    assert still.holder == "a"


def test_release_with_a_stale_fence_cannot_drop_the_successors_lease(store):
    """A paused holder that wakes after its lease was stolen must not be able to
    release the lease its successor now legitimately owns."""
    old = store.acquire_lock("demo", RES, holder="a", ttl_seconds=1).result
    time.sleep(1.2)
    new = store.acquire_lock("demo", RES, holder="b", ttl_seconds=60).result
    with pytest.raises(LockNotHeld):
        store.release_lock("demo", RES, holder="a", fence=old.fence)
    live = store.get_lock("demo", RES)
    assert live.holder == "b"
    assert live.fence == new.fence
    assert live.state == LOCK_ACTIVE


def test_releasing_your_own_expired_lease_succeeds(store):
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=1).result
    time.sleep(1.2)
    assert store.release_lock("demo", RES, holder="a", fence=d.fence) is None
    assert store.get_lock("demo", RES).state == LOCK_RELEASED


def test_release_frees_the_resource_immediately(store):
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=600).result
    store.release_lock("demo", RES, holder="a", fence=d.fence)
    nxt = store.acquire_lock("demo", RES, holder="b", ttl_seconds=60).result
    assert nxt.holder == "b"
    assert nxt.fence > d.fence
    assert nxt.is_new is True


# --- force-break (4.1), the admin escape hatch ---------------------------- #
def test_break_lock_frees_the_resource_and_invalidates_the_old_holder(store):
    d = store.acquire_lock("demo", RES, holder="wedged", ttl_seconds=3600).result
    assert store.break_lock("demo", RES, broken_by="admin",
                            reason="wedged") is None
    assert store.get_lock("demo", RES).state == LOCK_BROKEN
    with pytest.raises(LockNotHeld):
        store.renew_lock("demo", RES, holder="wedged", fence=d.fence)
    took = store.acquire_lock("demo", RES, holder="fresh", ttl_seconds=60).result
    assert took.holder == "fresh"
    assert took.fence > d.fence


def test_break_lock_on_an_absent_resource_is_not_found(store):
    with pytest.raises(NotFound):
        store.break_lock("demo", "never-leased", broken_by="admin")


# --- read paths ----------------------------------------------------------- #
def test_get_lock_returns_none_for_an_unleased_resource(store):
    assert store.get_lock("demo", "never-leased") is None


def test_get_lock_on_unknown_project_is_not_found(store):
    with pytest.raises(NotFound):
        store.get_lock("nope", RES)


def test_list_locks_defaults_to_live_only(store):
    store.acquire_lock("demo", "res:live", holder="a", ttl_seconds=600)
    store.acquire_lock("demo", "res:dead", holder="a", ttl_seconds=1)
    gone = store.acquire_lock("demo", "res:gone", holder="b",
                              ttl_seconds=600).result
    store.release_lock("demo", "res:gone", holder="b", fence=gone.fence)
    time.sleep(1.2)

    assert [d.resource for d in store.list_locks("demo")] == ["res:live"]
    everything = store.list_locks("demo", include_expired=True)
    assert [d.resource for d in everything] == ["res:dead", "res:gone",
                                                "res:live"]
    by_res = {d.resource: d.state for d in everything}
    assert by_res == {"res:dead": LOCK_EXPIRED, "res:gone": LOCK_RELEASED,
                      "res:live": LOCK_ACTIVE}


def test_list_locks_filters_by_holder(store):
    store.acquire_lock("demo", "res:a", holder="alice", ttl_seconds=600)
    store.acquire_lock("demo", "res:b", holder="bob", ttl_seconds=600)
    got = [d.resource for d in store.list_locks("demo", holder="alice")]
    assert got == ["res:a"]
    assert store.list_locks("demo", holder="nobody") == []


def test_list_locks_on_unknown_project_is_not_found(store):
    with pytest.raises(NotFound):
        store.list_locks("nope")


# --- reaping is hygiene ONLY (4.6) ---------------------------------------- #
def test_reap_marks_expired_but_changes_nothing_observable(store):
    store.acquire_lock("demo", RES, holder="a", ttl_seconds=1)
    time.sleep(1.2)
    before = store.get_lock("demo", RES)
    assert before.state == LOCK_EXPIRED

    assert store.reap_locks("demo") == 1
    after = store.get_lock("demo", RES)
    assert after == before
    assert store.reap_locks("demo") == 0


def test_reap_does_not_touch_a_live_lease(store):
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=600).result
    assert store.reap_locks("demo") == 0
    live = store.get_lock("demo", RES)
    assert live.state == LOCK_ACTIVE
    assert live.fence == d.fence


# --- the concurrency proof: exactly one winner ---------------------------- #
def test_single_winner_when_n_threads_race_for_one_resource(app, project):
    """THE test. N threads acquire the SAME resource at once: exactly one wins,
    the rest get lock_held naming that one winner. Must hold on Postgres
    (ON CONFLICT ... WHERE, which re-reads the latest committed row) and on
    DynamoDB (conditional PutItem) alike."""
    n = 8
    winners = []
    losers = []
    other = []
    guard = threading.Lock()
    start = threading.Barrier(n)

    def worker(idx):
        try:
            start.wait(timeout=10)
            with app.app_context():
                dto = app.storage.acquire_lock(
                    "demo", RES, holder="agent-%d" % idx,
                    ttl_seconds=600).result
            with guard:
                winners.append((dto.holder, dto.fence))
        except LockHeld as exc:
            with guard:
                losers.append(exc)
        except BaseException as exc:
            with guard:
                other.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert other == [], other
    assert len(winners) == 1, winners
    assert len(losers) == n - 1
    winner_holder, winner_fence = winners[0]
    assert set(e.holder for e in losers) == {winner_holder}
    assert set(e.fence for e in losers) == {winner_fence}
    assert all(e.code == "lock_held" for e in losers)

    with app.app_context():
        held = app.storage.get_lock("demo", RES)
    assert held.holder == winner_holder
    assert held.fence == winner_fence


def test_concurrent_reacquire_by_one_holder_never_splits_the_fence(app, project):
    """N threads, ONE holder, one resource: every call must succeed and there
    must be exactly one lease at the end (4.3 under a retry storm)."""
    n = 6
    fences = []
    errors = []
    guard = threading.Lock()
    start = threading.Barrier(n)

    def worker():
        try:
            start.wait(timeout=10)
            with app.app_context():
                dto = app.storage.acquire_lock(
                    "demo", RES, holder="same-agent", ttl_seconds=600).result
            with guard:
                fences.append(dto.fence)
        except BaseException as exc:
            with guard:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == [], errors
    assert len(fences) == n
    with app.app_context():
        held = app.storage.get_lock("demo", RES)
    assert held.fence in set(fences)


# --- injection posture: resource is caller-controlled text ---------------- #
@pytest.mark.parametrize("resource", [
    "path:app/blueprints/tasks.py",
    "'; DROP TABLE resource_locks; --",
    "a' OR '1'='1",
    "attribute_not_exists(PK) OR holder = :holder",
    "LOCK#nested#separators",
    "unicode spaces & %s %(x)s {braces}",
])
def test_hostile_resource_names_are_data_not_code(store, resource):
    """resource binds as a parameter / key value on both backends and is never
    formatted into SQL or a DynamoDB expression. A hostile name must round-trip
    verbatim, stay isolated from other resources, and break nothing."""
    d = store.acquire_lock("demo", resource, holder="a", ttl_seconds=60).result
    assert d.resource == resource
    assert store.get_lock("demo", resource).resource == resource
    with pytest.raises(LockHeld):
        store.acquire_lock("demo", resource, holder="b", ttl_seconds=60)
    assert store.get_lock("demo", "unrelated") is None
    store.release_lock("demo", resource, holder="a", fence=d.fence)
    canary = store.acquire_lock("demo", "canary", holder="a",
                                ttl_seconds=60).result
    assert canary.resource == "canary"


# --- parity of the serialized shape --------------------------------------- #
def test_lock_dto_shape_is_identical_across_backends(store):
    """The house parity test: same fields, same python types, both adapters."""
    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=60,
                           note="n").result
    assert [f.name for f in fields(LockDTO)] == [
        "resource", "holder", "fence", "state", "acquired_at", "expires_at",
        "ttl_seconds", "released_at", "note", "is_new",
    ]
    assert isinstance(d.resource, str)
    assert isinstance(d.holder, str)
    assert isinstance(d.fence, int)
    assert isinstance(d.state, str)
    assert isinstance(d.ttl_seconds, int)
    assert d.released_at is None
    for ts in (d.acquired_at, d.expires_at):
        assert ts.tzinfo is not None
        assert ts.utcoffset().total_seconds() == 0


# --- Option A1: one row per resource, mutated in place (Postgres) --------- #
@pytest.mark.postgres_only
def test_option_a1_keeps_exactly_one_row_per_resource(store):
    """Schema Option A1 (4.8): acquire/steal/release mutate ONE row in place,
    no append-only history rows, which is what keeps the Postgres statement
    isomorphic to the single DynamoDB conditional write."""
    import sqlalchemy as sa

    from app.extensions import db
    from app.models import ResourceLock

    d = store.acquire_lock("demo", RES, holder="a", ttl_seconds=1).result
    time.sleep(1.2)
    store.acquire_lock("demo", RES, holder="b", ttl_seconds=1)
    time.sleep(1.2)
    c = store.acquire_lock("demo", RES, holder="c", ttl_seconds=60).result
    store.release_lock("demo", RES, holder="c", fence=c.fence)

    rows = db.session.execute(
        sa.select(ResourceLock).where(ResourceLock.resource == RES)
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].holder == "c"
    assert rows[0].fence > d.fence
