"""Task 3b2f0a09: the Postgres same-key LOSER replays the winner, deterministically.

The concurrent tests in ``test_idempotency_atomic.py`` race real threads, so a
run can pass without any loser reaching the ``uq_idempotency`` violation (most
losers hit the entry lookup instead). These tests force that branch every time:
the winner's record is committed up front, and the adapter's ENTRY lookup is
made to miss it, exactly as a loser that read before the winner committed. The
request then performs its effect, loses on the unique index, rolls back, and
must return the winner's stored response, with none of its own effect left.

Postgres only: the DynamoDB equivalent is a cancelled ``TransactWriteItems``,
covered by the BOARDS-PRE-2 tests.
"""
from __future__ import annotations

import pytest
import sqlalchemy as sa

from app.extensions import db
from app.idempotency import IdempotencyKey
from app.models import Project
from app.storage import locks as L

BASE = "/api/v1/projects/demo"
TASKS = f"{BASE}/tasks"
RES = f"{BASE}/reservations"
LOCKS = f"{BASE}/locks"


@pytest.fixture
def lost_race(app, monkeypatch):
    """``commit_winner(endpoint, key, body, status)`` stores the winner's record
    and blinds the adapter's entry lookup, so the next keyed request loses."""
    if app._backend != "postgres":
        pytest.skip("Postgres unique-violation branch")
    import sys
    pg_mod = sys.modules[type(app.storage).__module__]

    def commit_winner(endpoint, key, body, status):
        with app.app_context():
            pid = db.session.execute(
                sa.select(Project.id).where(Project.slug == "demo")).scalar_one()
            db.session.add(IdempotencyKey(project_id=pid, endpoint=endpoint,
                                          key=key, response_json=body,
                                          status_code=status))
            db.session.commit()
        # Only the adapter's ENTRY lookup is blinded. ``store_idempotent`` calls
        # the idempotency module's own binding, so it still finds the winner.
        monkeypatch.setattr(pg_mod, "lookup_idempotent", lambda *a, **kw: None)

    return commit_winner


def test_claim_loser_replays_the_winner_and_claims_nothing(client, project, lost_race):
    client.post(TASKS, json={"title": "a", "key": "A-1", "position": 0})
    winner = {"key": "WINNER", "owner": "alice", "marker": "stored"}
    lost_race("claim-next", "k", winner, 200)

    r = client.post(f"{TASKS}/claim-next", json={"agent": "bob"},
                    headers={"Idempotency-Key": "k"})
    assert r.status_code == 200
    assert r.get_json() == winner
    # The loser's own claim was rolled back: A-1 is still free and unowned.
    a1 = client.get(f"{TASKS}/A-1").get_json()
    assert a1["status"] == "todo" and a1["owner"] is None


def test_reserve_loser_replays_the_winner_and_issues_no_number(client, project, lost_race):
    winner = {"namespace": "migration", "value": 41, "marker": "stored"}
    lost_race("reserve", "k", winner, 201)

    r = client.post(RES, json={"namespace": "migration"},
                    headers={"Idempotency-Key": "k"})
    assert r.status_code == 201
    assert r.get_json() == winner
    # No reservation row, and the counter bump was rolled back: the next
    # keyless reservation is the first number, not the second.
    assert client.get(f"{RES}?namespace=migration").get_json() == []
    nxt = client.post(RES, json={"namespace": "migration"})
    assert nxt.status_code == 201 and nxt.get_json()["value"] == 1


def test_lock_loser_replays_the_winner_and_writes_no_lease(client, project, lost_race):
    winner = {"resource": "wave", "holder": "alice", "fence": 7, "marker": "stored"}
    lost_race(L.acquire_idem_endpoint("alice", "wave"), "k", winner, 201)

    r = client.post(LOCKS, json={"resource": "wave", "holder": "alice",
                                 "ttl_seconds": 600},
                    headers={"Idempotency-Key": "k"})
    assert r.status_code == 201
    assert r.get_json() == winner
    # The loser's lease write was rolled back with the rest.
    assert client.get(f"{LOCKS}/wave").status_code == 404
