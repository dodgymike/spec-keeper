"""c5fb5e4b: on DynamoDB, a PATCH / status / release sent with a CURRENT
If-Match whose transaction is cancelled for a transient reason
(TransactionConflict, throttling) re-reads and retries instead of returning
412 — parity with Postgres, which serialises on the row lock and returns 200.

A genuinely stale If-Match is still 412: the retry re-reads, and the re-read's
If-Match check decides. Out of attempts is a retry-safe 503 with nothing
written. ``/complete`` already behaves this way (adde6a5b,
``tests/test_complete_retry.py``); this covers the three routes that go through
``DynamoBackend._retry_unguarded``.

The cancellations are injected, so these tests are DynamoDB-only by nature
(Postgres has no transient transaction cancellation to inject), except the
Postgres parity arm of e0d057e8 at the bottom: a non-version backend failure
under a current If-Match is never 412 on either backend.
"""
from __future__ import annotations

import pytest

BASE = "/api/v1/projects/demo/tasks"

_OPS = {
    "patch": lambda c, key, h: c.patch(f"{BASE}/{key}", json={"description": "new", "agent": "alice"},
                                       headers=h),
    "status": lambda c, key, h: c.post(f"{BASE}/{key}/status",
                                       json={"status": "blocked", "note": "n",
                                             "agent": "alice"},
                                       headers=h),
    "release": lambda c, key, h: c.post(f"{BASE}/{key}/release",
                                        json={"reset_to": "todo"}, headers=h),
}
_EXPECT = {
    "patch": lambda t: t["description"] == "new" and t["owner"] == "alice",
    "status": lambda t: t["status"] == "blocked" and t["status_note"] == "n",
    "release": lambda t: t["status"] == "todo" and t["owner"] is None,
}


def _claimed(client, key="IT-1"):
    assert client.post(BASE, json={"title": "t", "key": key}).status_code == 201
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _inject(app, monkeypatch, code, times, before_raise=None):
    """Cancel the next ``times`` task-item transactions with ``code`` on the
    task item. ``before_raise`` (optional) runs once, un-intercepted, just
    before the first injected cancellation — used to land a racing write."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: transaction cancellation reasons")
    from app.storage.errors import Conflict
    storage = app.storage
    orig = storage._transact
    seen = {"n": 0, "passthrough": False}

    def fake(puts, raw=()):
        item = puts[0][0]
        if seen["passthrough"] or item.get("type") != "task":
            return orig(puts, raw)
        seen["n"] += 1
        if seen["n"] <= times:
            if before_raise is not None and seen["n"] == 1:
                seen["passthrough"] = True
                try:
                    before_raise()
                finally:
                    seen["passthrough"] = False
            exc = Conflict("transaction condition failed")
            exc.cancellation_reasons = (
                [{"Code": code}] + [{"Code": "None"}] * (len(puts) - 1))
            raise exc
        return orig(puts, raw)
    monkeypatch.setitem(vars(storage), "_transact", fake)
    return seen


@pytest.mark.parametrize("op", sorted(_OPS))
@pytest.mark.parametrize("code", ["TransactionConflict", "ThrottlingError",
                                  "ProvisionedThroughputExceeded"])
def test_current_if_match_transient_cancellation_is_retried_not_412(
        app, client, project, monkeypatch, op, code):
    claimed = _claimed(client)
    head = client.get("/api/v1/projects/demo/changes/head").get_json()["cursor"]
    seen = _inject(app, monkeypatch, code, times=2)
    r = _OPS[op](client, "IT-1", {"If-Match": f'"v{claimed["version"]}"'})
    assert r.status_code == 200, r.get_json()
    assert seen["n"] == 3                       # two cancelled, the third won
    monkeypatch.undo()
    final = client.get(f"{BASE}/IT-1").get_json()
    assert _EXPECT[op](final), final
    assert final["version"] == claimed["version"] + 1     # one bump, not three
    # Exactly one change entry: the cancelled attempts wrote nothing.
    changes = client.get(f"/api/v1/projects/demo/changes?since={head}").get_json()
    assert [(c["entity_type"], c["version"]) for c in changes["changes"]] == [
        ("task", claimed["version"] + 1)], changes


@pytest.mark.parametrize("op", sorted(_OPS))
def test_stale_if_match_behind_a_transient_cancellation_is_still_412(
        app, client, project, monkeypatch, op):
    """A versioned write lands while ours is cancelled as TransactionConflict.
    The retry re-reads, the If-Match check sees the moved version: 412, and
    our change is not applied."""
    claimed = _claimed(client)

    def racing_patch():
        r = app.test_client().patch(f"{BASE}/IT-1",
                                     json={"title": "other", "agent": "alice"})
        assert r.status_code == 200, r.get_json()
    seen = _inject(app, monkeypatch, "TransactionConflict", times=1,
                   before_raise=racing_patch)
    r = _OPS[op](client, "IT-1", {"If-Match": f'"v{claimed["version"]}"'})
    assert r.status_code == 412, r.get_json()
    assert seen["n"] == 1                       # never re-attempted the write
    monkeypatch.undo()
    final = client.get(f"{BASE}/IT-1").get_json()
    assert final["title"] == "other"
    assert final["version"] == claimed["version"] + 1     # only the racer's bump
    assert final["owner"] == "alice" and final["status"] == "in_progress"
    assert final.get("description") != "new"


@pytest.mark.parametrize("op", sorted(_OPS))
def test_current_if_match_out_of_attempts_is_503_and_writes_nothing(
        app, client, project, monkeypatch, op):
    from app.storage.dynamo import _UNGUARDED_ATTEMPTS
    claimed = _claimed(client)
    head = client.get("/api/v1/projects/demo/changes/head").get_json()["cursor"]
    seen = _inject(app, monkeypatch, "TransactionConflict", times=10**6)
    monkeypatch.setattr("app.storage.dynamo._txn_backoff", lambda attempt: None)
    r = _OPS[op](client, "IT-1", {"If-Match": f'"v{claimed["version"]}"'})
    monkeypatch.undo()
    assert r.status_code == 503, r.get_data(as_text=True)[:300]
    assert seen["n"] == _UNGUARDED_ATTEMPTS
    final = client.get(f"{BASE}/IT-1").get_json()
    assert final["version"] == claimed["version"]
    assert final["owner"] == "alice" and final["status"] == "in_progress"
    changes = client.get(f"/api/v1/projects/demo/changes?since={head}").get_json()
    assert changes["changes"] == []
    # Retry-safe: re-sending the same If-Match succeeds once the backend recovers.
    r2 = _OPS[op](client, "IT-1", {"If-Match": f'"v{claimed["version"]}"'})
    assert r2.status_code == 200, r2.get_json()


@pytest.mark.parametrize("op", sorted(_OPS))
def test_non_retryable_cancellation_under_if_match_is_503_and_writes_nothing(
        app, client, project, monkeypatch, op):
    """e0d057e8 (human-authorised 2026-11-17): a non-retryable cancellation
    (ValidationError, e.g. an item-size limit) under a CURRENT If-Match is not a
    version conflict, so it is a retry-safe 503 after ONE attempt, never a 412,
    and nothing is written. 412 means only that the If-Match is stale."""
    claimed = _claimed(client)
    head = client.get("/api/v1/projects/demo/changes/head").get_json()["cursor"]
    seen = _inject(app, monkeypatch, "ValidationError", times=10**6)
    r = _OPS[op](client, "IT-1", {"If-Match": f'"v{claimed["version"]}"'})
    monkeypatch.undo()
    assert r.status_code == 503, r.get_data(as_text=True)[:300]
    # The neutral SEC-FIX-6 body: the cancellation codes never reach the client.
    assert r.get_json()["message"] == "Backend temporarily unavailable."
    assert seen["n"] == 1                       # not retried: it cannot succeed
    final = client.get(f"{BASE}/IT-1").get_json()
    assert final["version"] == claimed["version"]
    assert final["owner"] == "alice" and final["status"] == "in_progress"
    changes = client.get(f"/api/v1/projects/demo/changes?since={head}").get_json()
    assert changes["changes"] == []
    # Retry-safe: the same If-Match is still current, so a re-send succeeds.
    r2 = _OPS[op](client, "IT-1", {"If-Match": f'"v{claimed["version"]}"'})
    assert r2.status_code == 200, r2.get_json()
    assert _EXPECT[op](r2.get_json()), r2.get_json()


@pytest.mark.parametrize("op", sorted(_OPS))
def test_non_version_backend_failure_under_if_match_is_never_412_on_postgres(
        app, client, project, monkeypatch, op):
    """Parity arm of e0d057e8. Postgres has no transaction cancellation to
    inject, so fail the write's own change-feed insert with a non-retryable
    driver error under a CURRENT If-Match. Postgres does not map it to 412
    either: it is an unhandled storage error (500, as the AGENTS_API.md
    optimistic-locking section states) and the transaction rolls back,
    so nothing is written."""
    if app._backend != "postgres":
        pytest.skip("Postgres arm; the DynamoDB arm is the test above")
    import sqlalchemy.exc as sa_exc

    claimed = _claimed(client)
    head = client.get("/api/v1/projects/demo/changes/head").get_json()["cursor"]

    def boom(*a, **k):
        raise sa_exc.DataError("INSERT INTO changes", {}, Exception("value too long"))
    monkeypatch.setattr("app.storage.postgres.record_change", boom)
    try:
        r = _OPS[op](client, "IT-1", {"If-Match": f'"v{claimed["version"]}"'})
        status = r.status_code
    except sa_exc.DataError:        # TESTING propagates unhandled errors
        status = 500
    monkeypatch.undo()
    assert status != 412 and status >= 500, status
    final = client.get(f"{BASE}/IT-1").get_json()
    assert final["version"] == claimed["version"]
    assert final["owner"] == "alice" and final["status"] == "in_progress"
    changes = client.get(f"/api/v1/projects/demo/changes?since={head}").get_json()
    assert changes["changes"] == []
    r2 = _OPS[op](client, "IT-1", {"If-Match": f'"v{claimed["version"]}"'})
    assert r2.status_code == 200, r2.get_json()
