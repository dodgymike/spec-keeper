"""39d1ef7d: a task write must not undo a concurrent lease renewal (or Jira
write-back) — parity across both backends.

``renew_task_lease`` and ``record_jira_sync`` change attributes IN PLACE without
bumping ``version``. On DynamoDB, PATCH / status / release used to write the
whole task item guarded only on ``version``: one that read BEFORE a renew passed
the guard and put the OLD ``lease_expires_at`` back, so claim-next could reclaim
a task whose holder had just heartbeated. Postgres keeps the renewal because its
ORM writes only the changed columns under the row lock.

Each test interleaves the side write BETWEEN the mutation's (strong / locked)
read and its write, deterministically:

* DynamoDB: the side write runs to completion inside that window (nothing
  blocks), so the mutation's guarded Put must lose and re-read.
* Postgres: the side write blocks on the row lock until the mutation commits,
  then applies on top of it.

Either way the final row must hold BOTH writes.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest
from flask import current_app

BASE = "/api/v1/projects/demo/tasks"


def _as_utc(iso):
    dt = datetime.fromisoformat(iso) if isinstance(iso, str) else iso
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _claimed_task(client, key="CL-1"):
    assert client.post(BASE, json={"title": "t", "key": key}).status_code == 201
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice", "lease_ttl": 60})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


@pytest.fixture
def interleave(app, monkeypatch):
    """``interleave(side)`` arms ONE run of ``side()`` (in its own thread)
    right after the next mutation's guarded read of the task, and returns a
    ``finish()`` that joins it and returns its result."""
    state = {}

    def arm(side):
        state["side"] = side
        state["fired"] = False

        def fire():
            if state.get("fired") or "side" not in state:
                return
            state["fired"] = True
            out = {}

            def run():
                try:
                    out["result"] = state["side"]()
                except BaseException as exc:  # surfaced by finish()
                    out["error"] = exc
            t = threading.Thread(target=run)
            t.start()
            if app._backend == "dynamodb":
                # Nothing blocks on DynamoDB: let the side write commit inside
                # the window, before the mutation's Put.
                t.join(timeout=30)
                assert not t.is_alive(), "side write hung"
            else:
                # Postgres: the side write blocks on our row lock; give it a
                # moment to get there, then let the mutation commit.
                t.join(timeout=0.5)
            state["thread"], state["out"] = t, out

        if app._backend == "dynamodb":
            from app.storage.dynamo import DynamoBackend
            orig = DynamoBackend._get_task_base

            def wrapped(self, slug, ident, *, consistent=False):
                base = orig(self, slug, ident, consistent=consistent)
                if consistent:
                    fire()
                return base
            monkeypatch.setattr(DynamoBackend, "_get_task_base", wrapped)
        else:
            from app.storage.postgres import PostgresBackend
            orig = PostgresBackend._task

            def wrapped(self, project_id, ident, *a, **kw):
                task = orig(self, project_id, ident, *a, **kw)
                if kw.get("for_update"):
                    fire()
                return task
            monkeypatch.setattr(PostgresBackend, "_task", wrapped)

        def finish():
            assert state.get("fired"), "the side write never ran"
            state["thread"].join(timeout=30)
            assert not state["thread"].is_alive(), "side write hung"
            if "error" in state["out"]:
                raise state["out"]["error"]
            return state["out"].get("result")
        return finish
    return arm


def _renew(app, ttl=3600):
    def side():
        r = app.test_client().post(f"{BASE}/CL-1/renew",
                                   json={"agent": "alice", "lease_ttl": ttl})
        assert r.status_code == 200, r.get_json()
        return _as_utc(r.get_json()["lease_expires_at"])
    return side


@pytest.mark.parametrize("if_match", [False, True])
def test_patch_keeps_a_concurrent_lease_renewal(app, client, project, interleave,
                                                if_match):
    claimed = _claimed_task(client)
    finish = interleave(_renew(app))
    headers = {"If-Match": f'"v{claimed["version"]}"'} if if_match else {}
    r = client.patch(f"{BASE}/CL-1", json={"agent": "alice", "title": "edited"}, headers=headers)
    # Renew bumps no version, so an If-Match taken before it still holds: 200 on
    # both backends, never a 412 the caller could not have caused.
    assert r.status_code == 200, r.get_json()
    renewed = finish()
    final = client.get(f"{BASE}/CL-1").get_json()
    assert final["title"] == "edited"
    assert final["owner"] == "alice"
    assert final["version"] == claimed["version"] + 1
    assert _as_utc(final["lease_expires_at"]) == renewed


def test_status_write_keeps_a_concurrent_lease_renewal(app, client, project,
                                                       interleave):
    claimed = _claimed_task(client)
    finish = interleave(_renew(app))
    r = client.post(f"{BASE}/CL-1/status", json={"agent": "alice", "status": "blocked", "note": "x"})
    assert r.status_code == 200, r.get_json()
    renewed = finish()
    final = client.get(f"{BASE}/CL-1").get_json()
    assert final["status"] == "blocked"
    assert final["version"] == claimed["version"] + 1
    assert _as_utc(final["lease_expires_at"]) == renewed


def test_renewed_lease_is_not_reclaimable_after_a_racing_patch(app, client, project,
                                                              interleave):
    """The agent-visible symptom: a short claim lease, renewed long while a PATCH
    is in flight, must not be reclaimed by another agent once the ORIGINAL lease
    would have expired."""
    import time
    assert client.post(BASE, json={"title": "t", "key": "CL-1"}).status_code == 201
    assert client.post(f"{BASE}/claim-next",
                       json={"agent": "alice", "lease_ttl": 3}).status_code == 200
    finish = interleave(_renew(app))
    assert client.patch(f"{BASE}/CL-1", json={"agent": "alice", "title": "e"}).status_code == 200
    finish()
    time.sleep(3.5)  # past the ORIGINAL 3 s lease
    r = client.post(f"{BASE}/claim-next", json={"agent": "bob"})
    assert r.status_code == 204, r.get_json()
    assert client.get(f"{BASE}/CL-1").get_json()["owner"] == "alice"


def test_release_racing_a_renewal_still_releases(app, client, project, interleave):
    """Release clears the lease by design; a renewal racing it must not leave a
    released task holding a lease. (On Postgres the renew waits for the release
    and then 409s, on DynamoDB it lands first and the release re-reads; either
    way the end state is the same.)"""
    claimed = _claimed_task(client)

    def side():
        return app.test_client().post(
            f"{BASE}/CL-1/renew", json={"agent": "alice", "lease_ttl": 3600}
        ).status_code
    finish = interleave(side)
    r = client.post(f"{BASE}/CL-1/release", json={"agent": "alice", "reset_to": "todo"})
    assert r.status_code == 200, r.get_json()
    assert finish() in (200, 409)
    final = client.get(f"{BASE}/CL-1").get_json()
    assert final["status"] == "todo"
    assert final["owner"] is None
    assert final["lease_expires_at"] is None
    assert final["version"] == claimed["version"] + 1


def test_patch_keeps_a_concurrent_jira_write_back(app, client, project, interleave):
    _claimed_task(client)

    def side():
        with app.app_context():
            current_app.storage.record_jira_sync("demo", "CL-1", issue_key="SPEC-7")
    finish = interleave(side)
    assert client.patch(f"{BASE}/CL-1", json={"agent": "alice", "title": "edited"}).status_code == 200
    finish()
    final = client.get(f"{BASE}/CL-1").get_json()
    assert final["title"] == "edited"
    assert final["jira_issue_key"] == "SPEC-7"


def test_if_match_still_412s_when_the_version_really_moved(app, client, project,
                                                          interleave):
    """The retry under If-Match is only for unversioned attributes: a racing
    VERSIONED write still makes a stale If-Match 412 on both backends."""
    claimed = _claimed_task(client)

    def side():
        return app.test_client().patch(f"{BASE}/CL-1",
                                       json={"agent": "alice", "description": "other"}).status_code
    finish = interleave(side)
    r = client.patch(f"{BASE}/CL-1", json={"agent": "alice", "title": "mine"},
                     headers={"If-Match": f'"v{claimed["version"]}"'})
    side_code = finish()
    assert side_code == 200
    final = client.get(f"{BASE}/CL-1").get_json()
    assert final["description"] == "other"
    if app._backend == "dynamodb":
        # Deterministic here: the side PATCH committed inside our window, so the
        # re-read's If-Match check must refuse. A retry that skipped it would
        # return 200 with both writes applied — exactly the bug this guards.
        assert r.status_code == 412, r.get_json()
        assert final["title"] == "t"
        assert final["version"] == claimed["version"] + 1
    else:
        # Postgres: our locked read wins and the side PATCH waits for it.
        assert r.status_code == 200, r.get_json()
        assert final["title"] == "mine"
        assert final["version"] == claimed["version"] + 2


def test_patch_does_not_restore_a_cleared_superseded_by(app, client, project,
                                                       interleave):
    """The ``superseded_by`` pin: deleting a supersedes edge clears the pointer
    on the destination without a version bump; a PATCH of the destination
    racing it must not put the pointer back. (The pointer is in no DTO, so this
    reads the raw DynamoDB item; on Postgres it is an FK column the PATCH never
    writes.)"""
    assert client.post(BASE, json={"title": "new", "key": "SRC-1"}).status_code == 201
    assert client.post(BASE, json={"title": "old", "key": "CL-1"}).status_code == 201
    r = client.post(f"{BASE}/SRC-1/relations",
                    json={"kind": "supersedes", "target": "CL-1"})
    assert r.status_code in (200, 201), r.get_json()

    def side():
        r = app.test_client().delete(
            f"{BASE}/SRC-1/relations?target=CL-1&kind=supersedes")
        assert r.status_code in (200, 204), r.get_data(as_text=True)[:300]
    finish = interleave(side)
    assert client.patch(f"{BASE}/CL-1", json={"title": "edited"}).status_code == 200
    finish()
    final = client.get(f"{BASE}/CL-1").get_json()
    assert final["title"] == "edited"
    if app._backend == "dynamodb":
        from app.storage import keys as K
        with app.app_context():
            item = current_app.storage._get(K.pk("demo"),
                                            K.task_sk(final["public_id"]),
                                            consistent=True)
        assert "superseded_by" not in item
    else:
        from app.models import Task, db
        with app.app_context():
            t = db.session.query(Task).filter_by(key="CL-1").one()
            assert t.superseded_by_task_id is None


def test_null_typed_pins_write_first_time(app, client, project, monkeypatch):
    """The absent-or-NULL branch: an item whose unversioned attributes are
    stored NULL-typed (e.g. imported) must pass the pin on the FIRST attempt,
    never loop to a 503."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: NULL-typed attribute representation")
    from app.storage import keys as K
    body = client.post(BASE, json={"title": "t", "key": "CL-1"}).get_json()
    table = app._dynamo_table
    table.update_item(
        Key={"PK": K.pk("demo"), "SK": K.task_sk(body["public_id"])},
        UpdateExpression="SET #l = :n, #j = :n, #e = :n, #s = :n",
        ExpressionAttributeNames={"#l": "lease_expires_at", "#j": "jira_issue_key",
                                  "#e": "jira_sync_error", "#s": "superseded_by"},
        ExpressionAttributeValues={":n": None})
    backoffs = []
    monkeypatch.setattr("app.storage.dynamo._txn_backoff", backoffs.append)
    r = client.patch(f"{BASE}/CL-1", json={"title": "edited"})
    assert r.status_code == 200, r.get_json()
    assert backoffs == []


@pytest.mark.parametrize("op", ["patch", "status", "release"])
@pytest.mark.parametrize("if_match", [False, True])
def test_pin_lost_every_attempt_is_503_and_writes_nothing(app, client, project,
                                                          monkeypatch, op,
                                                          if_match):
    """Exhaustion: a write whose pinned guard is lost on every attempt ends in a
    retry-safe 503 with nothing written (no version bump, no change entry), with
    or without If-Match."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: injected cancellation")
    from app.storage import dynamo as D
    from app.storage.errors import Conflict
    claimed = _claimed_task(client)
    head = client.get("/api/v1/projects/demo/changes/head").get_json()
    storage = app.storage
    calls = {"n": 0}

    def fake(puts, raw=()):
        calls["n"] += 1
        exc = Conflict("transaction condition failed")
        exc.cancellation_reasons = [{"Code": "ConditionalCheckFailed"},
                                    {"Code": "None"}]
        raise exc
    monkeypatch.setitem(vars(storage), "_transact", fake)
    monkeypatch.setattr(D, "_txn_backoff", lambda attempt: None)
    headers = {"If-Match": f'"v{claimed["version"]}"'} if if_match else {}
    if op == "patch":
        r = client.patch(f"{BASE}/CL-1", json={"agent": "alice", "title": "x"}, headers=headers)
    elif op == "status":
        r = client.post(f"{BASE}/CL-1/status", json={"agent": "alice", "status": "blocked"},
                        headers=headers)
    else:
        r = client.post(f"{BASE}/CL-1/release", json={"agent": "alice", "reset_to": "todo"},
                        headers=headers)
    monkeypatch.undo()
    assert r.status_code == 503, r.get_data(as_text=True)[:300]
    assert calls["n"] == D._UNGUARDED_ATTEMPTS
    final = client.get(f"{BASE}/CL-1").get_json()
    assert final["version"] == claimed["version"]
    assert final["status"] == "in_progress"
    r = client.get(f"/api/v1/projects/demo/changes?since={head['cursor']}")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["changes"] == []          # no change entry written
