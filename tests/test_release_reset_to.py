"""6bd5fecf: ``POST .../release`` resets only to an OPEN status.

``reset_to`` used to accept any status. A terminal one (done, superseded,
cancelled) finished an open task while skipping complete's ownership guard and
recording no commit. It is now validated against the open statuses (todo,
in_progress, blocked, deferred) by the ``ReleaseIn`` schema, so the request is
422'd before it reaches either storage adapter — identical on both backends,
and nothing is written.
"""
from __future__ import annotations

import pytest

BASE = "/api/v1/projects/demo/tasks"


def _claimed(client, key="RS-1"):
    assert client.post(BASE, json={"title": "t", "key": key}).status_code == 201
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


@pytest.mark.parametrize("reset_to", ["done", "superseded", "cancelled", "bogus"])
def test_release_to_a_non_open_status_is_422_and_writes_nothing(app, client, project,
                                                               reset_to):
    claimed = _claimed(client)
    with app.app_context():
        head = app.storage.changes_head("demo")
    r = client.post(f"{BASE}/RS-1/release", json={"reset_to": reset_to})
    assert r.status_code == 422, r.get_json()
    assert "reset_to" in str(r.get_json())
    after = client.get(f"{BASE}/RS-1").get_json()
    assert after["status"] == "in_progress"
    assert after["owner"] == "alice"
    assert after["version"] == claimed["version"]
    assert after["lease_expires_at"] is not None
    assert after["commits"] == []
    with app.app_context():
        assert app.storage.changes_head("demo") == head


@pytest.mark.parametrize("reset_to", ["todo", "in_progress", "blocked", "deferred"])
def test_release_to_an_open_status_still_works(app, client, project, reset_to):
    claimed = _claimed(client)
    r = client.post(f"{BASE}/RS-1/release", json={"agent": "alice", "reset_to": reset_to})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["status"] == reset_to
    assert body["owner"] is None
    assert body["lease_expires_at"] is None
    assert body["version"] == claimed["version"] + 1


def test_release_defaults_to_todo(app, client, project):
    _claimed(client)
    r = client.post(f"{BASE}/RS-1/release", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["status"] == "todo"


def test_422_is_decided_before_if_match_and_the_finished_guard(app, client, project):
    """Body validation runs first, so a terminal reset_to is 422 even with a
    stale If-Match or on an already-finished task (no write either way)."""
    _claimed(client)
    r = client.post(f"{BASE}/RS-1/release", json={"reset_to": "done"},
                    headers={"If-Match": '"v999"'})
    assert r.status_code == 422, r.get_json()
    assert client.post(f"{BASE}/RS-1/complete",
                       json={"agent": "alice"}).status_code == 200
    r = client.post(f"{BASE}/RS-1/release", json={"reset_to": "cancelled"})
    assert r.status_code == 422, r.get_json()
    assert client.get(f"{BASE}/RS-1").get_json()["status"] == "done"


def test_openapi_lists_only_open_reset_to_values(client):
    spec = client.get("/openapi.json").get_json()
    schema = spec["components"]["schemas"]["ReleaseIn"]["properties"]["reset_to"]
    assert sorted(schema["enum"]) == ["blocked", "deferred", "in_progress", "todo"]
