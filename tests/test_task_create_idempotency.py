"""6183a460: ``POST /projects/{slug}/tasks`` honours ``Idempotency-Key`` on both
backends (``TEST_BACKENDS=postgres,dynamodb``).

A create whose answer was lost is re-sent with the same key and replays the
original 201: one task, the record committed WITH it, scoped per caller.
"""
from __future__ import annotations

import pytest

from tests.test_idempotency_atomic import (  # noqa: F401  (fixture + helpers)
    _post_into_fault, _race, fault_after_commit)

BASE = "/api/v1/projects/demo"
TASKS = f"{BASE}/tasks"


def _titles(client):
    return sorted(t["title"] for t in client.get(f"{TASKS}?limit=200").get_json())


def _hdr(key):
    return {"Idempotency-Key": key}


def test_resend_replays_the_original_201_and_creates_one_task(client, project):
    first = client.post(TASKS, json={"title": "once"}, headers=_hdr("create-key-1"))
    assert first.status_code == 201
    again = client.post(TASKS, json={"title": "once"}, headers=_hdr("create-key-1"))
    assert again.status_code == 201
    assert again.get_json() == first.get_json()
    assert _titles(client) == ["once"]


def test_keyless_creates_are_unchanged(client, project):
    a = client.post(TASKS, json={"title": "same"})
    b = client.post(TASKS, json={"title": "same"})
    assert a.status_code == b.status_code == 201
    assert a.get_json()["public_id"] != b.get_json()["public_id"]
    assert _titles(client) == ["same", "same"]


def test_same_key_different_body_replays_the_first(client, project):
    first = client.post(TASKS, json={"title": "first"}, headers=_hdr("create-key-2"))
    second = client.post(TASKS, json={"title": "second"}, headers=_hdr("create-key-2"))
    assert second.status_code == 201
    assert second.get_json()["public_id"] == first.get_json()["public_id"]
    assert second.get_json()["title"] == "first"
    assert _titles(client) == ["first"]


def test_resend_of_a_create_with_a_task_key_replays_not_409(client, project):
    body = {"title": "keyed", "key": "K-1"}
    first = client.post(TASKS, json=body, headers=_hdr("create-key-3"))
    assert first.status_code == 201
    again = client.post(TASKS, json=body, headers=_hdr("create-key-3"))
    assert again.status_code == 201
    assert again.get_json()["public_id"] == first.get_json()["public_id"]
    # A different key for the same task key is still the ordinary 409.
    assert client.post(TASKS, json=body, headers=_hdr("create-key-4")).status_code == 409
    assert _titles(client) == ["keyed"]


def test_a_different_caller_does_not_replay(app, client, project):
    """The record is scoped by the verified caller (storage-level: the route
    passes ``current_identity()['sub']`` as ``idempotency_principal``)."""
    def make(principal):
        with app.app_context():
            return app.storage.create_task_idempotent(
                "demo", {"title": f"by-{principal}"}, idempotency_key="shared-key",
                idempotency_principal=principal,
                serialize=lambda t: {"public_id": t.public_id})
    a1, a2 = make("alice"), make("alice")
    b = make("bob")
    assert a1.result is not None and a1.replay_body is None
    assert a2.result is None and a2.replay_body == {"public_id": a1.result.public_id}
    assert b.result is not None and b.replay_body is None
    assert b.result.public_id != a1.result.public_id
    assert _titles(client) == ["by-alice", "by-bob"]


def test_post_commit_fault_then_retry_replays_the_same_task(
        client, project, fault_after_commit):
    hdr = _hdr("create-fault-1")
    fault_after_commit["arm"]()
    _post_into_fault(client, TASKS, json={"title": "lost"}, headers=hdr)
    assert fault_after_commit["fired"] == 1
    retry = client.post(TASKS, json={"title": "lost"}, headers=hdr)
    assert retry.status_code == 201
    listed = client.get(TASKS).get_json()
    assert [t["public_id"] for t in listed] == [retry.get_json()["public_id"]]


def test_concurrent_same_key_creates_make_exactly_one_task(app, client, project):
    n = 6

    def create(c, i):
        r = c.post(TASKS, json={"title": f"racer-{i}"}, headers=_hdr("create-race-1"))
        return r.status_code, (r.get_json() or {}).get("public_id")

    results = _race(app, n, create)
    assert [s for s, _ in results] == [201] * n, results
    assert len({pid for _, pid in results}) == 1
    assert len(client.get(TASKS).get_json()) == 1


def test_concurrent_same_key_creates_with_a_task_key_replay(app, client, project):
    n = 6

    def create(c, i):
        r = c.post(TASKS, json={"title": "t", "key": "RACE-1"},
                   headers=_hdr("create-race-2"))
        return r.status_code, (r.get_json() or {}).get("public_id")

    results = _race(app, n, create)
    assert [s for s, _ in results] == [201] * n, results
    assert len({pid for _, pid in results}) == 1
    assert len(client.get(TASKS).get_json()) == 1


def test_over_long_key_is_422_and_nothing_is_created(client, project):
    r = client.post(TASKS, json={"title": "x"}, headers=_hdr("k" * 256))
    assert r.status_code == 422
    assert client.get(TASKS).get_json() == []
    ok = client.post(TASKS, json={"title": "x"}, headers=_hdr("k" * 255))
    assert ok.status_code == 201


def test_a_replay_carries_no_advisories_and_the_stored_body_has_no_money(
        client, project):
    first = client.post(TASKS, json={"title": "adv"}, headers=_hdr("create-key-5"))
    again = client.post(TASKS, json={"title": "adv"}, headers=_hdr("create-key-5"))
    assert "advisories" not in again.get_json()
    assert "X-Spec-Advisory" not in again.headers
    assert first.status_code == again.status_code == 201
