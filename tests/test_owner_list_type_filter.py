"""5a96bfd4: the task list read by owner keeps only task items.

On DynamoDB, GSI2 also carries TIME-2 time entries (``P#<slug>#TUSER#<sub>``).
A '#' in a slug or owner can make an owner partition (``P#<slug>#OWN#<owner>``)
the same string as a time-entry partition, and the owner filter alone let any
item carrying a matching ``owner`` attribute through. Now only ``type == task``
items are ever served as task rows. On Postgres time entries live in their own
table, so the same assertions simply pin the expected result (parity).
"""
from __future__ import annotations

from urllib.parse import quote

from app.storage import keys as K

BASE = "/api/v1/projects/demo/tasks"
OWNER = "alice#TUSER#sub-1"  # an owner string that collides with a time partition


def _seed_colliding_time_items(app):
    """Time-entry-shaped items built from the REAL key functions: one in a time
    partition that is the same string as OWNER's GSI2 owner partition (the
    collision is asserted, not assumed), carrying a matching owner attribute;
    and one that also sits in the project's todo GSI1 partition, so the status
    path is exercised too."""
    time_pk = K.gsi2_time_user_pk("demo#OWN#alice", "sub-1")
    assert time_pk == K.gsi2_owner_pk("demo", OWNER)
    common = {"PK": K.pk("demo"), "type": "time_entry", "owner": OWNER,
              "status": "todo", "title": "not a task", "version": 1, "position": 0,
              "created_at": "2026-11-16T00:00:00+00:00",
              "updated_at": "2026-11-16T00:00:00+00:00"}
    pid1 = "00000000-0000-4000-8000-00000000dea1"
    pid2 = "00000000-0000-4000-8000-00000000dea2"
    app._dynamo_table.put_item(Item={**common, "SK": K.time_entry_sk(pid1),
                                     "public_id": pid1, "GSI2PK": time_pk,
                                     "GSI2SK": "TASK#zzzz"})
    app._dynamo_table.put_item(Item={**common, "SK": K.time_entry_sk(pid2),
                                     "public_id": pid2,
                                     "GSI1PK": K.gsi1_status_pk("demo", "todo"),
                                     "GSI1SK": K.gsi1_sk(0, 0.0, pid2)})


def test_owner_list_returns_only_tasks(app, client, project):
    r = client.post(BASE, json={"title": "real", "key": "OWN-1"})
    assert r.status_code == 201, r.get_json()
    assert client.patch(f"{BASE}/OWN-1", json={"owner": OWNER}).status_code == 200
    if app.config["STORAGE_BACKEND"] == "dynamodb":
        _seed_colliding_time_items(app)
    r = client.get(f"{BASE}?owner={quote(OWNER, safe='')}")
    got = r.get_json()
    assert [t["key"] for t in got] == ["OWN-1"], got
    assert r.headers["X-Total-Count"] == "1"  # the total counts only tasks
    # The status-filtered and unfiltered list paths are equally clean.
    assert [t["key"] for t in client.get(f"{BASE}?status=todo").get_json()] == ["OWN-1"]
    assert [t["key"] for t in client.get(BASE).get_json()] == ["OWN-1"]
