"""adde6a5b: a DynamoDB /complete that loses a race the caller did not cause
retries internally instead of returning 412 — parity with Postgres.

Postgres serialises /complete on the row lock, so a completion racing an
unrelated write (or a transaction conflict) simply waits and returns 200.
DynamoDB used to make ONE TransactWriteItems attempt and report any
cancellation that was not a finished task or another owner as 412. Now:

* no If-Match + a racing versioned write  -> re-read, retry, 200 (both backends);
* a transient cancellation (TransactionConflict / throttling), If-Match or not
  -> re-read, retry, 200;
* out of attempts, or a non-retryable cancellation -> 503, nothing written;
* a STALE If-Match is still 412, a finished task / another owner still 409.

The racing-write tests run on both backends via the ``interleave`` fixture of
``test_unversioned_clobber`` (the write lands between the completion's read and
its write on DynamoDB; on Postgres it waits on the row lock). The injected
cancellations are DynamoDB-only by nature.
"""
from __future__ import annotations

import pytest
from flask import current_app

from tests.test_unversioned_clobber import interleave  # noqa: F401 (fixture)

BASE = "/api/v1/projects/demo/tasks"
SHA = "a" * 40


def _claimed(client, key="CP-1"):
    assert client.post(BASE, json={"title": "t", "key": key}).status_code == 201
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _completed_events(app):
    with app.app_context():
        return len(app.storage.list_events(
            "demo", {"event_type": "completed", "offset": 0, "limit": 50}))


def _complete(client, key="CP-1", **headers):
    return client.post(f"{BASE}/{key}/complete",
                       json={"agent": "alice", "commit_sha": SHA,
                             "test_summary": "ok"}, headers=headers)


def test_complete_without_if_match_racing_a_patch_succeeds(app, client, project,
                                                           interleave):
    claimed = _claimed(client)

    def side():
        return app.test_client().patch(f"{BASE}/CP-1",
                                       json={"agent": "alice", "description": "other"}).status_code
    finish = interleave(side)
    r = _complete(client)
    assert r.status_code == 200, r.get_json()
    assert finish() == 200
    final = client.get(f"{BASE}/CP-1").get_json()
    assert final["status"] == "done"
    assert final["description"] == "other"          # the racing write survived
    assert final["version"] == claimed["version"] + 2
    assert [c["sha"] for c in final["commits"]] == [SHA]


def test_complete_with_stale_if_match_after_a_racing_patch_is_412(
        app, client, project, interleave):
    """The authorised carve-out: a caller whose If-Match the racing write made
    stale still gets 412 (on Postgres the PATCH waits for our lock instead, so
    ours wins with 200; either way nothing is lost)."""
    claimed = _claimed(client)

    def side():
        return app.test_client().patch(f"{BASE}/CP-1",
                                       json={"agent": "alice", "description": "other"}).status_code
    finish = interleave(side)
    r = _complete(client, **{"If-Match": f'"v{claimed["version"]}"'})
    assert finish() == 200
    final = client.get(f"{BASE}/CP-1").get_json()
    assert final["description"] == "other"
    if app._backend == "dynamodb":
        assert r.status_code == 412, r.get_json()
        assert final["status"] == "in_progress"
        assert final["commits"] == []
    else:
        assert r.status_code == 200, r.get_json()
        assert final["status"] == "done"


@pytest.mark.parametrize("if_match", [False, True])
def test_complete_keeps_a_concurrent_jira_write_back(app, client, project,
                                                     interleave, if_match):
    claimed = _claimed(client)

    def side():
        with app.app_context():
            current_app.storage.record_jira_sync("demo", "CP-1", issue_key="SPEC-9")
    finish = interleave(side)
    # A Jira write-back bumps no version, so a current If-Match still holds.
    headers = {"If-Match": f'"v{claimed["version"]}"'} if if_match else {}
    r = _complete(client, **headers)
    assert r.status_code == 200, r.get_json()
    finish()
    final = client.get(f"{BASE}/CP-1").get_json()
    assert final["status"] == "done"
    assert final["jira_issue_key"] == "SPEC-9"
    assert _completed_events(app) == 1


@pytest.mark.parametrize("if_match", [False, True])
def test_complete_racing_a_heartbeat_succeeds(app, client, project, interleave,
                                              if_match):
    """A renew bumps no version: complete (even with a current If-Match) is
    200 on both backends and the lease ends cleared. The renew itself is 200
    (it landed first, DynamoDB) or 409 (it waited for the completion,
    Postgres)."""
    claimed = _claimed(client)

    def side():
        return app.test_client().post(
            f"{BASE}/CP-1/renew", json={"agent": "alice", "lease_ttl": 3600}
        ).status_code
    finish = interleave(side)
    headers = {"If-Match": f'"v{claimed["version"]}"'} if if_match else {}
    r = _complete(client, **headers)
    assert r.status_code == 200, r.get_json()
    assert finish() in (200, 409)
    final = client.get(f"{BASE}/CP-1").get_json()
    assert final["status"] == "done"
    assert final["owner"] is None
    assert final["lease_expires_at"] is None
    assert final["version"] == claimed["version"] + 1


def test_complete_racing_release_and_reclaim_by_another_is_409(app, client, project,
                                                              interleave):
    """No If-Match: while alice's complete is in flight her task is released
    and bob claims it. The retry must never complete bob's task.

    DynamoDB-only by construction: on Postgres alice's locked read makes the
    release wait until her completion commits (it then 409s already_complete),
    so this interleaving cannot occur there."""
    if app._backend != "dynamodb":
        pytest.skip("interleaving only possible without a row lock")
    _claimed(client)

    def side():
        c = app.test_client()
        assert c.post(f"{BASE}/CP-1/release", json={"agent": "alice", "reset_to": "todo"}).status_code == 200
        assert c.post(f"{BASE}/claim-next", json={"agent": "bob"}).status_code == 200
    finish = interleave(side)
    r = _complete(client)
    finish()
    final = client.get(f"{BASE}/CP-1").get_json()
    assert r.status_code == 409, r.get_json()
    assert r.get_json()["code"] == "lease_not_held"
    assert final["status"] == "in_progress"
    assert final["owner"] == "bob"
    assert final["commits"] == []
    assert _completed_events(app) == 0


def test_complete_by_a_stranger_racing_nothing_is_still_409(app, client, project):
    _claimed(client)
    r = client.post(f"{BASE}/CP-1/complete", json={"agent": "mallory"})
    assert r.status_code == 409, r.get_json()
    assert r.get_json()["code"] == "lease_not_held"


# --------------------------------------------------------------------------- #
# Injected cancellations (DynamoDB-only)
# --------------------------------------------------------------------------- #
def _inject(app, monkeypatch, codes, times):
    """Make the next ``times`` completion transactions cancel with ``codes``
    (task item first). Returns a counter of how many were intercepted."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: transaction cancellation reasons")
    from app.storage.errors import Conflict
    storage = app.storage
    orig = storage._transact
    seen = {"n": 0}

    def fake(puts, raw=()):
        item = puts[0][0]
        if item.get("type") == "task" and item.get("status") == "done":
            seen["n"] += 1
            if seen["n"] <= times:
                exc = Conflict("transaction condition failed")
                exc.cancellation_reasons = (
                    [{"Code": codes[0]}] + [{"Code": "None"}] * (len(puts) - 1))
                raise exc
        return orig(puts, raw)
    monkeypatch.setitem(vars(storage), "_transact", fake)
    return seen


@pytest.mark.parametrize("code", ["TransactionConflict", "ThrottlingError",
                                  "ProvisionedThroughputExceeded"])
@pytest.mark.parametrize("if_match", [False, True])
def test_transient_cancellation_is_retried_not_412(app, client, project,
                                                   monkeypatch, code, if_match):
    claimed = _claimed(client)
    seen = _inject(app, monkeypatch, [code], times=2)
    headers = {"If-Match": f'"v{claimed["version"]}"'} if if_match else {}
    r = _complete(client, **headers)
    assert r.status_code == 200, r.get_json()
    assert seen["n"] == 3
    final = client.get(f"{BASE}/CP-1").get_json()
    assert final["status"] == "done"
    assert final["version"] == claimed["version"] + 1     # one bump, not three
    assert [c["sha"] for c in final["commits"]] == [SHA]
    assert _completed_events(app) == 1


def test_out_of_attempts_is_503_and_writes_nothing(app, client, project,
                                                   monkeypatch):
    from app.storage.dynamo import _UNGUARDED_ATTEMPTS
    claimed = _claimed(client)
    head = client.get("/api/v1/projects/demo/changes/head").get_json()["cursor"]
    seen = _inject(app, monkeypatch, ["TransactionConflict"], times=10**6)
    monkeypatch.setattr("app.storage.dynamo._txn_backoff", lambda attempt: None)
    r = _complete(client)
    monkeypatch.undo()
    assert r.status_code == 503, r.get_data(as_text=True)[:300]
    assert seen["n"] == _UNGUARDED_ATTEMPTS
    final = client.get(f"{BASE}/CP-1").get_json()
    assert final["status"] == "in_progress"
    assert final["version"] == claimed["version"]
    assert final["commits"] == []
    assert _completed_events(app) == 0
    changes = client.get(f"/api/v1/projects/demo/changes?since={head}").get_json()
    assert changes["changes"] == []
    # A retry-safe 503: re-sending succeeds once the backend recovers.
    assert _complete(client).status_code == 200


def test_non_retryable_cancellation_is_503_at_once(app, client, project,
                                                   monkeypatch):
    _claimed(client)
    seen = _inject(app, monkeypatch, ["ValidationError"], times=10**6)
    r = _complete(client)
    monkeypatch.undo()
    assert r.status_code == 503, r.get_data(as_text=True)[:300]
    assert seen["n"] == 1
    assert client.get(f"{BASE}/CP-1").get_json()["status"] == "in_progress"
