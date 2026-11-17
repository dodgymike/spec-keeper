"""STATUSLOG-7: task DELETE is version-conditioned / row-locked on both backends.

* N concurrent DELETEs of one task: exactly one 204, the rest 404, and exactly one
  delete tombstone in the change feed (DynamoDB used to give every racer 204 and
  write N tombstones; Postgres could fail the second flush).
* DELETE racing PATCH: never a 5xx, and the task ends up gone (data-reviewer found
  a Postgres deadlock -> 500 on this race, 784a8cfe).
* Claim / reclaim version pin (DynamoDB only: GSI candidate staleness).
The delete tests run on both backends.
"""
from __future__ import annotations

import threading

import pytest

from app.storage import keys as K

BASE = "/api/v1/projects/demo/tasks"


def _race(app, fns):
    barrier = threading.Barrier(len(fns))
    out, errors, lock = [], [], threading.Lock()

    def run(fn):
        c = app.test_client()
        try:
            barrier.wait(timeout=30)
            r = fn(c)
            with lock:
                out.append(r.status_code)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=run, args=(f,)) for f in fns]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a racer hung"
    assert not errors, errors
    return out


def _mk(client, key):
    r = client.post(BASE, json={"title": key, "key": key})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _tombstones(app, pubid):
    with app.app_context():
        return [c for c in app.storage.list_changes("demo", 0, 10000)
                if c.entity_pubid == pubid and c.op == "delete"]


def test_concurrent_deletes_one_204_rest_404_one_tombstone(app, client, project):
    t = _mk(client, "DEL-1")
    codes = _race(app, [lambda c: c.delete(f"{BASE}/DEL-1")] * 4)
    assert sorted(codes) == [204, 404, 404, 404], codes
    assert client.get(f"{BASE}/DEL-1").status_code == 404
    assert len(_tombstones(app, t["public_id"])) == 1


def test_delete_superseder_racing_patch_of_superseded_never_5xx(app, client, project):
    """data-reviewer (STATUSLOG-7): DELETE X while X supersedes Y, racing a PATCH
    of Y. The delete's FK action rewrites Y's superseded_by pointer; on Postgres
    it used to take the change counter before that row lock and deadlock."""
    for i in range(30):
        x, y = f"SX-{i}", f"SY-{i}"
        _mk(client, x)
        _mk(client, y)
        assert client.post(f"{BASE}/{x}/relations",
                           json={"target": y, "kind": "supersedes"}).status_code == 201
        codes = _race(app, [
            lambda c, k=x: c.delete(f"{BASE}/{k}"),
            lambda c, k=y: c.patch(f"{BASE}/{k}", json={"title": "edited"}),
        ])
        assert sorted(codes) == [200, 204], (i, codes)
        assert client.get(f"{BASE}/{x}").status_code == 404
        assert client.get(f"{BASE}/{y}").get_json()["title"] == "edited"


def test_dynamodb_delete_non_retryable_rejection_is_503_and_writes_nothing(
        app, client, project, monkeypatch):
    if app.config["STORAGE_BACKEND"] != "dynamodb":
        pytest.skip("DynamoDB-only: transaction cancellation reasons")
    from app.storage.errors import Conflict
    t = _mk(client, "DV-1")
    storage = app.storage

    def reject(actions):
        exc = Conflict("transaction condition failed")
        exc.cancellation_reasons = [{"Code": "ValidationError"}, {"Code": "None"}]
        raise exc
    monkeypatch.setitem(vars(storage), "_transact_raw", reject)
    r = client.delete(f"{BASE}/DV-1")
    monkeypatch.undo()
    assert r.status_code == 503, r.get_data(as_text=True)[:300]
    assert client.get(f"{BASE}/DV-1").status_code == 200
    assert _tombstones(app, t["public_id"]) == []


def test_delete_racing_patch_never_5xx(app, client, project):
    for i in range(8):
        key = f"DP-{i}"
        _mk(client, key)
        codes = _race(app, [
            lambda c, k=key: c.delete(f"{BASE}/{k}"),
            lambda c, k=key: c.patch(f"{BASE}/{k}", json={"title": "edited"}),
        ])
        assert all(code < 500 for code in codes), (i, codes)
        assert 204 in codes, (i, codes)
        assert client.get(f"{BASE}/{key}").status_code == 404


# --------------------------------------------------------------------------- #
# Claim / reclaim version pin (STATUSLOG-7 race tests; the pin itself landed in
# BOARDS-PRE-2). DynamoDB only: Postgres has no eventually consistent candidate
# index — its claim is a FOR UPDATE SKIP LOCKED select of the live row.
# --------------------------------------------------------------------------- #
def _bump_version_on_first_claim_write(app, monkeypatch, key, extra_set=None):
    """Wrap ``_transact_raw``: on its FIRST call, bump the target task's version
    (an unrelated concurrent write, status unchanged) before delegating, so the
    claim's ``#v = :expv`` pin fails once. Returns the call counter."""
    storage = app.storage
    orig = storage._transact_raw
    calls = {"n": 0}

    def wrapped(actions):
        calls["n"] += 1
        if calls["n"] == 1:
            with app.app_context():
                base = storage._get_task_base("demo", key, consistent=True)
            upd = "ADD #v :one"
            names, vals = {"#v": "version"}, {":one": 1}
            if extra_set:
                upd += " SET " + ", ".join(f"{k} = :{k}" for k in extra_set)
                vals.update({f":{k}": v for k, v in extra_set.items()})
            app._dynamo_table.update_item(
                Key={"PK": K.pk("demo"), "SK": K.task_sk(base["public_id"])},
                UpdateExpression=upd, ExpressionAttributeNames=names,
                ExpressionAttributeValues=vals)
        return orig(actions)
    monkeypatch.setitem(vars(storage), "_transact_raw", wrapped)
    return calls


def _version(client, key):
    return client.get(f"{BASE}/{key}").get_json()["version"]


def test_claim_candidate_whose_version_moved_is_reread_and_won(app, client, project,
                                                               monkeypatch):
    if app.config["STORAGE_BACKEND"] != "dynamodb":
        pytest.skip("DynamoDB-only: GSI candidate staleness")
    _mk(client, "CL-1")
    v0 = _version(client, "CL-1")
    calls = _bump_version_on_first_claim_write(app, monkeypatch, "CL-1")
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    monkeypatch.undo()
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["key"] == "CL-1" and r.get_json()["owner"] == "alice"
    assert calls["n"] == 2  # pinned write failed once, re-read, won
    assert _version(client, "CL-1") == v0 + 2  # the rival bump + the claim


def test_reclaim_candidate_whose_version_moved_is_reread_and_won(app, client, project,
                                                                 monkeypatch):
    if app.config["STORAGE_BACKEND"] != "dynamodb":
        pytest.skip("DynamoDB-only: GSI candidate staleness")
    _mk(client, "CL-2")
    assert client.post(f"{BASE}/claim-next", json={"agent": "bob"}).status_code == 200
    # Expire bob's lease directly (as if it had lapsed).
    with app.app_context():
        base = app.storage._get_task_base("demo", "CL-2", consistent=True)
    app._dynamo_table.update_item(
        Key={"PK": K.pk("demo"), "SK": K.task_sk(base["public_id"])},
        UpdateExpression="SET lease_expires_at = :past",
        ExpressionAttributeValues={":past": "2000-01-01T00:00:00+00:00"})
    v0 = _version(client, "CL-2")
    calls = _bump_version_on_first_claim_write(app, monkeypatch, "CL-2")
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    monkeypatch.undo()
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["key"] == "CL-2" and r.get_json()["owner"] == "alice"
    assert calls["n"] == 2
    assert _version(client, "CL-2") == v0 + 2


def test_claim_candidate_renewed_meanwhile_is_skipped_after_reread(app, client, project,
                                                                   monkeypatch):
    """The rival write also renews the lease into the future: after the failed
    pinned write the re-read shows the candidate is no longer reclaimable, so it
    is skipped (204), never stolen."""
    if app.config["STORAGE_BACKEND"] != "dynamodb":
        pytest.skip("DynamoDB-only: GSI candidate staleness")
    _mk(client, "CL-3")
    assert client.post(f"{BASE}/claim-next", json={"agent": "bob"}).status_code == 200
    with app.app_context():
        base = app.storage._get_task_base("demo", "CL-3", consistent=True)
    app._dynamo_table.update_item(
        Key={"PK": K.pk("demo"), "SK": K.task_sk(base["public_id"])},
        UpdateExpression="SET lease_expires_at = :past",
        ExpressionAttributeValues={":past": "2000-01-01T00:00:00+00:00"})
    calls = _bump_version_on_first_claim_write(
        app, monkeypatch, "CL-3",
        extra_set={"lease_expires_at": "2999-01-01T00:00:00+00:00"})
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    monkeypatch.undo()
    assert r.status_code == 204, r.get_data(as_text=True)[:300]
    assert client.get(f"{BASE}/CL-3").get_json()["owner"] == "bob"
