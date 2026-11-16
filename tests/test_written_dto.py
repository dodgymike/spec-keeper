"""0047dc1e: a task mutation's response describes what THIS call wrote.

DynamoDB used to build the PATCH / POST status / POST release response from a
post-commit re-read, so a racer committing in between leaked its version (and
fields) into another caller's response and ETag — two racers could both report
v4 (seen as a flake of test_concurrent_release_no_lost_version_bump). Postgres
returns the in-transaction DTO. The interleaving is forced deterministically.
"""
from __future__ import annotations

import pytest

from app.storage import keys as K

BASE = "/api/v1/projects/demo/tasks"


def _bump_after_commit(app, monkeypatch):
    """After the mutation commits (on the first post-write load of the task
    partition), commit a rival write that bumps the version and the title."""
    storage = app.storage
    orig = storage._load_task_full
    fired = {"n": 0}

    def wrapped(slug, pubid, **kw):
        if fired["n"] == 0:
            fired["n"] = 1
            app._dynamo_table.update_item(
                Key={"PK": K.pk(slug), "SK": K.task_sk(pubid)},
                UpdateExpression="ADD #v :one SET title = :t",
                ExpressionAttributeNames={"#v": "version"},
                ExpressionAttributeValues={":one": 1, ":t": "rival"})
        return orig(slug, pubid, **kw)
    monkeypatch.setitem(vars(storage), "_load_task_full", wrapped)


@pytest.mark.parametrize("op", ["patch", "status", "release"])
def test_response_describes_the_callers_write_not_a_later_racer(
        app, client, project, monkeypatch, op):
    if app.config["STORAGE_BACKEND"] != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres builds the DTO inside its transaction")
    r = client.post(BASE, json={"title": "orig", "key": "W-1"})
    assert r.status_code == 201
    v0 = r.get_json()["version"]
    _bump_after_commit(app, monkeypatch)
    if op == "patch":
        r = client.patch(f"{BASE}/W-1", json={"title": "mine"})
    elif op == "status":
        r = client.post(f"{BASE}/W-1/status", json={"status": "blocked"})
    else:
        r = client.post(f"{BASE}/W-1/release", json={})
    monkeypatch.undo()
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["version"] == v0 + 1, body
    assert r.headers["ETag"] == f'"v{v0 + 1}"'
    if op == "patch":
        assert body["title"] == "mine"
    elif op == "status":
        assert body["status"] == "blocked"
    else:
        assert body["status"] == "todo" and body["owner"] is None
    # The rival really did commit afterwards.
    assert client.get(f"{BASE}/W-1").get_json()["version"] == v0 + 2
