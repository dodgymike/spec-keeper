"""BOARDS-PRE-6: POST /tasks/{id}/release honours If-Match on both backends.

A stale ``If-Match`` is 412 and writes nothing; a matching one releases and bumps
the version; no header keeps the old unconditional behaviour. Every test runs on
both backends (the ``app`` fixture is backend-parametrised).
"""
from __future__ import annotations

BASE = "/api/v1/projects/demo/tasks"


def _claimed(client, key="REL-1"):
    assert client.post(BASE, json={"title": key, "key": key}).status_code == 201
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["key"] == key and body["owner"] == "alice"
    return body


def _head(app):
    with app.app_context():
        return app.storage.changes_head("demo")


def _changes_since(app, since):
    with app.app_context():
        return app.storage.list_changes("demo", since, 1000)


def _active_leases(app, key):
    """Postgres only: active lease-history rows for the task (DynamoDB keeps the
    lease inline on the task item, so there is no row to count)."""
    import sqlalchemy as sa

    from app.extensions import db
    from app.models import Lease, LeaseState, Task
    with app.app_context():
        task = db.session.execute(sa.select(Task).where(Task.key == key)).scalar_one()
        return db.session.execute(
            sa.select(sa.func.count()).select_from(Lease).where(
                Lease.task_id == task.id, Lease.state == LeaseState.active)
        ).scalar_one()


def test_release_with_stale_if_match_is_412_and_writes_nothing(app, client, project):
    t = _claimed(client)
    head = _head(app)
    if app.config["STORAGE_BACKEND"] == "postgres":
        assert _active_leases(app, "REL-1") == 1
    stale = t["version"] - 1
    r = client.post(f"{BASE}/REL-1/release", json={},
                    headers={"If-Match": f'"v{stale}"'})
    assert r.status_code == 412, r.get_json()
    after = client.get(f"{BASE}/REL-1").get_json()
    assert after["version"] == t["version"]
    assert after["owner"] == "alice"
    assert after["status"] == "in_progress"
    # Nothing written: no change entry, no seq burned, the lease row untouched.
    assert _head(app) == head
    assert _changes_since(app, head) == []
    if app.config["STORAGE_BACKEND"] == "postgres":
        assert _active_leases(app, "REL-1") == 1
    # The next good release lands at exactly head + 1 (no gap left by the 412).
    ok = client.post(f"{BASE}/REL-1/release", json={},
                     headers={"If-Match": f'"v{t["version"]}"'})
    assert ok.status_code == 200, ok.get_json()
    assert [c.seq for c in _changes_since(app, head)] == [head + 1]
    if app.config["STORAGE_BACKEND"] == "postgres":
        assert _active_leases(app, "REL-1") == 0


def test_release_with_matching_if_match_succeeds(app, client, project):
    t = _claimed(client)
    r = client.post(f"{BASE}/REL-1/release", json={},
                    headers={"If-Match": f'"v{t["version"]}"'})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["status"] == "todo"
    assert body["owner"] is None
    assert body["version"] == t["version"] + 1
    assert r.headers["ETag"] == f'"v{t["version"] + 1}"'


def test_release_without_if_match_is_unchanged(app, client, project):
    t = _claimed(client)
    # A concurrent change bumps the version; a release with no header still wins.
    assert client.patch(f"{BASE}/REL-1", json={"agent": "alice", "title": "edited"}).status_code == 200
    r = client.post(f"{BASE}/REL-1/release", json={"agent": "alice", "reset_to": "blocked"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["status"] == "blocked"
    assert r.get_json()["version"] == t["version"] + 2


def test_release_after_concurrent_patch_with_old_if_match_is_412(app, client, project):
    """The board drag-back case: a card read at v<n>, someone edits the task,
    then the stale card is dragged back -> 412, the edit survives."""
    t = _claimed(client)
    assert client.patch(f"{BASE}/REL-1", json={"agent": "alice", "title": "edited"}).status_code == 200
    r = client.post(f"{BASE}/REL-1/release", json={},
                    headers={"If-Match": f'"v{t["version"]}"'})
    assert r.status_code == 412, r.get_json()
    after = client.get(f"{BASE}/REL-1").get_json()
    assert after["title"] == "edited" and after["owner"] == "alice"
