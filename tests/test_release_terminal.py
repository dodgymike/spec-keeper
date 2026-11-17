"""3961c535: release refuses a finished task (done, superseded, cancelled) with
409 already_complete on both backends and changes nothing; claim-next never
hands it out again. Reopening stays explicit via POST /status.
"""
from __future__ import annotations

import pytest

BASE = "/api/v1/projects/demo/tasks"


def _mk(client, key):
    r = client.post(BASE, json={"title": key, "key": key})
    assert r.status_code == 201, r.get_json()


def _finish(client, key, how):
    if how == "done":
        r = client.post(f"{BASE}/{key}/complete", json={"commit_sha": "a" * 40})
        assert r.status_code == 200, r.get_json()
    elif how == "cancelled":
        r = client.post(f"{BASE}/{key}/status", json={"status": "cancelled"})
        assert r.status_code == 200, r.get_json()
    else:  # superseded
        _mk(client, f"{key}-NEW")
        r = client.post(f"{BASE}/{key}-NEW/relations",
                        json={"target": key, "kind": "supersedes"})
        assert r.status_code == 201, r.get_json()


@pytest.mark.parametrize("how", ["done", "superseded", "cancelled"])
def test_release_of_finished_task_is_409_and_writes_nothing(app, client, project, how):
    _mk(client, "FIN-1")
    _finish(client, "FIN-1", how)
    before = client.get(f"{BASE}/FIN-1").get_json()
    with app.app_context():
        head = app.storage.changes_head("demo")

    r = client.post(f"{BASE}/FIN-1/release", json={"reset_to": "todo"})
    assert r.status_code == 409, r.get_json()
    body = r.get_json()
    assert body["code"] == "already_complete"
    assert body["resource"] == "task:FIN-1"
    assert f"already '{how}'" in body["message"]

    after = client.get(f"{BASE}/FIN-1").get_json()
    assert after == before  # status, owner, version, superseded state untouched
    with app.app_context():
        assert app.storage.changes_head("demo") == head
    # claim-next never hands it out.
    claim = client.post(f"{BASE}/claim-next", json={"agent": "bob"})
    if claim.status_code == 200:
        assert claim.get_json()["key"] != "FIN-1"
    else:
        assert claim.status_code == 204


def test_stale_if_match_on_finished_task_is_412_first(app, client, project):
    """If-Match is checked before the terminal guard on both backends."""
    _mk(client, "FIN-2")
    _finish(client, "FIN-2", "done")
    r = client.post(f"{BASE}/FIN-2/release", json={}, headers={"If-Match": '"v1"'})
    assert r.status_code == 412, r.get_json()


def test_reopen_via_status_then_release_works(app, client, project):
    """Reopening stays explicit: POST /status back to in_progress, then release."""
    _mk(client, "FIN-3")
    _finish(client, "FIN-3", "cancelled")
    assert client.post(f"{BASE}/FIN-3/status",
                       json={"status": "in_progress"}).status_code == 200
    r = client.post(f"{BASE}/FIN-3/release", json={})
    assert r.status_code == 200 and r.get_json()["status"] == "todo"


def test_refused_release_keeps_owner_lease_and_lease_history(app, client, project):
    """A claimed task set done through /status keeps its owner and lease; a
    refused release leaves both (and, on Postgres, the lease history rows)
    exactly as they were."""
    _mk(client, "FIN-4")
    assert client.post(f"{BASE}/claim-next", json={"agent": "alice"}).status_code == 200
    assert client.post(f"{BASE}/FIN-4/status", json={"agent": "alice", "status": "done"}).status_code == 200
    before = client.get(f"{BASE}/FIN-4").get_json()
    assert before["owner"] == "alice" and before["lease_expires_at"] is not None

    def lease_rows():
        import sqlalchemy as sa

        from app.extensions import db
        from app.models import Lease, Task
        with app.app_context():
            tid = db.session.execute(
                sa.select(Task.id).where(Task.key == "FIN-4")).scalar_one()
            return [tuple(r) for r in db.session.execute(
                sa.select(Lease.id, Lease.state, Lease.released_at)
                .where(Lease.task_id == tid).order_by(Lease.id))]

    pg = app.config["STORAGE_BACKEND"] == "postgres"
    rows = lease_rows() if pg else None
    r = client.post(f"{BASE}/FIN-4/release", json={"reset_to": "blocked"})
    assert r.status_code == 409 and r.get_json()["code"] == "already_complete"
    assert client.get(f"{BASE}/FIN-4").get_json() == before
    if pg:
        assert lease_rows() == rows
