"""BOARDS-PRE-2: the idempotency record commits WITH the write it guards.

The DynamoDB adapter used to commit claim-next / reserve / lock-acquire and only
THEN put the ``IDEM#`` record in a separate write. A fault between the two (a
Lambda timeout, a dropped connection) left the effect with no record, so the
client's retry with the same ``Idempotency-Key`` performed it AGAIN: a second
claimed task, a second burned reservation number, a re-acquire answered 200
with a pushed-out expiry instead of the original 201.

These tests inject a fault immediately AFTER each backend's durable commit point
(DynamoDB: after ``TransactWriteItems`` returns; Postgres: after
``session.commit``), discard the response as a timed-out client would, retry with
the same key, and require the retry to replay exactly one effect. They run on
both backends (``TEST_BACKENDS=postgres,dynamodb``).
"""
from __future__ import annotations

import threading

import pytest

from app.extensions import db

BASE = "/api/v1/projects/demo"
TASKS = f"{BASE}/tasks"
RES = f"{BASE}/reservations"
LOCKS = f"{BASE}/locks"


class _InjectedTimeout(Exception):
    """Stands in for a timeout that lands after the commit, before the response."""


@pytest.fixture
def fault_after_commit(app, monkeypatch):
    """``arm()`` makes the NEXT durable commit succeed and then raise.

    Returns a dict whose ``fired`` count lets each test prove the fault actually
    landed on the path under test (a fault that never fires proves nothing)."""
    state = {"armed": False, "fired": 0}

    def _maybe_fire():
        if state["armed"]:
            state["armed"] = False
            state["fired"] += 1
            raise _InjectedTimeout("injected after commit")

    if app._backend == "dynamodb":
        # Patch the LIVE adapter instance, not a ``DynamoBackend`` imported here:
        # other test modules re-import ``app.*`` modules, so the class this file
        # would import is not guaranteed to be the one ``app.storage`` was built
        # from (in a full-suite run a class-level patch silently missed).
        storage = app.storage
        orig = storage._transact_raw  # bound method

        def wrapped(actions):
            orig(actions)
            _maybe_fire()

        monkeypatch.setattr(storage, "_transact_raw", wrapped)
    else:
        session_cls = type(db.session)
        orig = session_cls.commit

        def wrapped(self, *a, **kw):
            orig(self, *a, **kw)
            _maybe_fire()

        monkeypatch.setattr(session_cls, "commit", wrapped)

    def arm():
        state["armed"] = True

    state["arm"] = arm
    return state


def _post_into_fault(client, url, **kw):
    """POST with the fault armed; the caller never sees a usable response."""
    try:
        resp = client.post(url, **kw)
    except _InjectedTimeout:
        return
    assert resp.status_code >= 500, resp.get_json()


def _in_progress(client):
    rows = client.get(f"{TASKS}?status=in_progress").get_json()
    return sorted(r["key"] for r in rows)


# --------------------------------------------------------------------------- #
# Fault after commit, then retry with the same key
# --------------------------------------------------------------------------- #
def test_claim_retry_after_post_commit_fault_returns_the_same_task(
        client, project, fault_after_commit):
    client.post(TASKS, json={"title": "a1", "key": "A-1", "position": 0})
    client.post(TASKS, json={"title": "a2", "key": "A-2", "position": 1})
    hdr = {"Idempotency-Key": "claim-fault-1"}

    fault_after_commit["arm"]()
    _post_into_fault(client, f"{TASKS}/claim-next", json={"agent": "alice"},
                     headers=hdr)
    assert fault_after_commit["fired"] == 1

    retry = client.post(f"{TASKS}/claim-next", json={"agent": "alice"}, headers=hdr)
    assert retry.status_code == 200
    got = retry.get_json()
    # Exactly ONE task was claimed, and the retry names it.
    assert _in_progress(client) == [got["key"]]
    assert got["owner"] == "alice"
    # The replayed body describes the committed item, version included.
    assert client.get(f"{TASKS}/{got['key']}").get_json()["version"] == got["version"]

    # A second retry is byte-for-byte the same replay.
    again = client.post(f"{TASKS}/claim-next", json={"agent": "alice"}, headers=hdr)
    assert again.status_code == 200 and again.get_json() == got

    # The other task is still free.
    other = client.post(f"{TASKS}/claim-next", json={"agent": "bob"})
    assert other.status_code == 200
    assert {got["key"], other.get_json()["key"]} == {"A-1", "A-2"}


def test_reserve_retry_after_post_commit_fault_burns_no_second_number(
        client, project, fault_after_commit):
    hdr = {"Idempotency-Key": "reserve-fault-1"}
    body = {"namespace": "migration"}

    fault_after_commit["arm"]()
    _post_into_fault(client, RES, json=body, headers=hdr)
    assert fault_after_commit["fired"] == 1

    retry = client.post(RES, json=body, headers=hdr)
    assert retry.status_code == 201
    assert retry.get_json()["value"] == 1

    rows = client.get(f"{RES}?namespace=migration").get_json()
    assert [r["value"] for r in rows] == [1]

    # No number was burned by the retry: the next keyless reservation is 2.
    nxt = client.post(RES, json=body)
    assert nxt.status_code == 201 and nxt.get_json()["value"] == 2


def test_lock_acquire_retry_after_post_commit_fault_replays_the_201(
        client, project, fault_after_commit):
    hdr = {"Idempotency-Key": "lock-fault-1"}
    body = {"resource": "deploy:prod", "holder": "alice", "ttl_seconds": 600}

    fault_after_commit["arm"]()
    _post_into_fault(client, LOCKS, json=body, headers=hdr)
    assert fault_after_commit["fired"] == 1

    held = client.get(f"{LOCKS}/deploy:prod").get_json()

    retry = client.post(LOCKS, json=body, headers=hdr)
    # A replay of the ORIGINAL acquire: still 201 (not a 200 re-acquire), the
    # same fence, and an expiry that was NOT pushed out by the retry.
    assert retry.status_code == 201
    got = retry.get_json()
    assert got["fence"] == held["fence"]
    assert got["expires_at"] == held["expires_at"]
    assert client.get(f"{LOCKS}/deploy:prod").get_json()["expires_at"] == held["expires_at"]


# --------------------------------------------------------------------------- #
# Concurrency: the idempotency item in the transaction keeps exactly-one-winner
# --------------------------------------------------------------------------- #
def _race(app, n, fn):
    results, lock = [], threading.Lock()
    barrier = threading.Barrier(n)

    def worker(i):
        c = app.test_client()
        barrier.wait()
        out = fn(c, i)
        with lock:
            results.append(out)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_concurrent_claims_with_distinct_keys_never_collide(app, client, project):
    n = 6
    for i in range(n):
        client.post(TASKS, json={"title": f"t{i}", "key": f"D-{i}", "position": i})

    def claim(c, i):
        r = c.post(f"{TASKS}/claim-next", json={"agent": f"agent-{i}"},
                   headers={"Idempotency-Key": f"distinct-{i}"})
        return r.status_code, (r.get_json() or {}).get("key")

    results = _race(app, n, claim)
    assert all(s == 200 for s, _ in results), results
    keys = [k for _, k in results]
    assert len(set(keys)) == n
    assert _in_progress(client) == sorted(keys)


def _postgres_same_key_xfail(app, request):
    if app._backend == "postgres":
        # Postgres' store_idempotent rolls the loser's transaction back on the
        # unique violation but the adapter still returns the loser's own (now
        # un-claimed / un-reserved) result. Out of scope here (postgres.py is
        # BOARDS-PRE-1's file); filed as a follow-up.
        request.applymarker(pytest.mark.xfail(
            reason="Postgres same-key concurrent loser returns a rolled-back result",
            strict=False))


def test_concurrent_claims_with_the_same_key_claim_exactly_one(app, client,
                                                               project, request):
    _postgres_same_key_xfail(app, request)
    n = 6
    for i in range(n):
        client.post(TASKS, json={"title": f"t{i}", "key": f"S-{i}", "position": i})

    def claim(c, i):
        r = c.post(f"{TASKS}/claim-next", json={"agent": "alice"},
                   headers={"Idempotency-Key": "same-key"})
        return r.status_code, r.get_json()

    results = _race(app, n, claim)
    assert all(s == 200 for s, _ in results), results
    keys = {body["key"] for _, body in results}
    assert len(keys) == 1
    assert _in_progress(client) == sorted(keys)


def test_concurrent_reserves_with_the_same_key_record_exactly_one(app, client,
                                                                  project, request):
    _postgres_same_key_xfail(app, request)
    n = 6

    def reserve(c, i):
        r = c.post(RES, json={"namespace": "q"},
                   headers={"Idempotency-Key": "same-res-key"})
        return r.status_code, r.get_json()

    results = _race(app, n, reserve)
    assert all(s == 201 for s, _ in results), results
    values = {body["value"] for _, body in results}
    assert len(values) == 1
    rows = client.get(f"{RES}?namespace=q").get_json()
    assert [r["value"] for r in rows] == sorted(values)


def test_concurrent_keyed_lock_acquires_have_exactly_one_winner(app, client, project):
    n = 6

    def acquire(c, i):
        r = c.post(LOCKS, json={"resource": "wave", "holder": f"h{i}",
                                "ttl_seconds": 600},
                   headers={"Idempotency-Key": f"lk-{i}"})
        return r.status_code

    codes = sorted(_race(app, n, acquire))
    assert codes == [201] + [409] * (n - 1), codes
