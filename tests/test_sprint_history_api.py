"""SPRINT-7: sprint history reads for tasks, epics and sprints, on both
backends (``SPRINTS_DEEPDIVE.md`` §4.4, §5.1, §5.2).

The task and epic histories return the closed intervals plus the OPEN one(s)
synthesized from the current membership, built identically by both adapters;
the sprint history lists past members. All three page with the ``Link`` /
``X-Has-More`` / ``X-Total-Count`` contract.
"""
from __future__ import annotations

import time

import pytest

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _plan(app, *keys):
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    for k in keys:
        _call(app, "create_sprint", SLUG, {
            "key": k, "name": f"Sprint {k}", "start_date": "2027-01-04",
            "end_date": "2027-01-15", "milestone": "M1"})


def _eventually(fn, want, *, tries=40):
    """The DynamoDB sprint-history GSI is eventually consistent."""
    got = None
    for _ in range(tries):
        got = fn()
        if got == want:
            return got
        time.sleep(0.05)
    return got


def test_task_history_closed_then_open(app, client, project):
    _plan(app, "S1", "S2")
    t = client.post(f"{API}/tasks", json={"title": "a", "key": "T-1", "sprint": "S1"}).get_json()
    v = client.patch(f"{API}/tasks/{t['public_id']}", json={"sprint": "S2"}).get_json()
    r = client.get(f"{API}/tasks/T-1/sprint-history")
    assert r.status_code == 200 and r.headers["X-Has-More"] == "false"
    assert r.headers["X-Total-Count"] == "2"
    closed, opened = r.get_json()
    assert (closed["sprint"], closed["left_reason"], closed["to_sprint"], closed["entity_version"],
            closed["entity_type"], closed["entity_id"], closed["entity_key"]) == (
        "S1", "moved", "S2", t["version"], "task", t["public_id"], "T-1")
    assert closed["joined_at"] == t["sprint_entered_at"]
    assert closed["left_at"] == v["sprint_entered_at"]
    assert closed["sprint_id"] == _call(app, "get_sprint", SLUG, "S1").public_id
    assert (opened["sprint"], opened["left_at"], opened["left_reason"], opened["to_sprint"],
            opened["entity_version"], opened["actor_sub"]) == ("S2", None, None, None, None, None)
    assert opened["joined_at"] == v["sprint_entered_at"]
    assert opened["sprint_id"] == _call(app, "get_sprint", SLUG, "S2").public_id


def test_task_history_empty_paged_and_404(app, client, project):
    _plan(app, "S1", "S2", "S3")
    t = client.post(f"{API}/tasks", json={"title": "a"}).get_json()
    assert client.get(f"{API}/tasks/{t['public_id']}/sprint-history").get_json() == []
    for k in ("S1", "S2", "S3", None):
        client.patch(f"{API}/tasks/{t['public_id']}", json={"sprint": k})
    r = client.get(f"{API}/tasks/{t['public_id']}/sprint-history?limit=2")
    assert [row["sprint"] for row in r.get_json()] == ["S1", "S2"]
    assert r.headers["X-Has-More"] == "true" and "offset=2" in r.headers["Link"]
    r = client.get(f"{API}/tasks/{t['public_id']}/sprint-history?limit=2&offset=2")
    assert [row["sprint"] for row in r.get_json()] == ["S3"]
    assert r.get_json()[0]["left_reason"] == "removed" and r.headers["X-Has-More"] == "false"
    assert client.get(f"{API}/tasks/nope/sprint-history").status_code == 404
    assert client.get(f"{API}/tasks/{t['public_id']}/sprint-history?limit=0").status_code == 422


def test_deleted_task_history_is_404(app, client, project):
    _plan(app, "S1")
    t = client.post(f"{API}/tasks", json={"title": "a", "sprint": "S1"}).get_json()
    assert client.delete(f"{API}/tasks/{t['public_id']}").status_code == 204
    assert client.get(f"{API}/tasks/{t['public_id']}/sprint-history").status_code == 404


def test_epic_history_with_several_open_rows(app, client, project):
    _plan(app, "S1", "S2", "S3")
    e = client.post(f"{API}/epics", json={"key": "E1", "title": "e",
                                          "sprints": ["S1", "S2"]}).get_json()
    client.post(f"{API}/epics/E1/sprints", json={"sprint": "S3"})
    client.delete(f"{API}/epics/E1/sprints/S1")
    rows = client.get(f"{API}/epics/E1/sprint-history").get_json()
    assert [(r["sprint"], r["left_reason"], r["left_at"] is None) for r in rows] == [
        ("S1", "removed", False), ("S2", None, True), ("S3", None, True)]
    assert all(r["entity_type"] == "epic" and r["entity_id"] == e["public_id"]
               and r["entity_version"] is None for r in rows)
    assert rows[0]["joined_at"] == rows[1]["joined_at"]
    assert rows[1]["sprint_id"] == _call(app, "get_sprint", SLUG, "S2").public_id
    assert client.get(f"{API}/epics/nope/sprint-history").status_code == 404


def test_storage_history_is_identical_shape(app, project):
    _plan(app, "S1")
    t = _call(app, "create_task", SLUG, {"title": "a", "sprint": "S1"})
    [row] = _call(app, "sprint_history", SLUG, "task", t.public_id)
    assert (row.sprint_key, row.left_at, row.joined_at) == ("S1", None, t.sprint_entered_at)
    assert _call(app, "sprint_history", SLUG, "task", "not-a-uuid") == []
    e = _call(app, "create_epic", SLUG, {"key": "E1", "title": "e"})
    assert _call(app, "sprint_history", SLUG, "epic", e.public_id) == []


def test_sprint_past_members(app, client, project):
    _plan(app, "S1", "S2", "S10")
    a = client.post(f"{API}/tasks", json={"title": "a", "sprint": "S1"}).get_json()
    b = client.post(f"{API}/tasks", json={"title": "b", "sprint": "S1"}).get_json()
    s10 = client.post(f"{API}/tasks", json={"title": "c", "sprint": "S10"}).get_json()
    client.post(f"{API}/epics", json={"key": "E1", "title": "e", "sprints": ["S1"]})
    client.patch(f"{API}/tasks/{a['public_id']}", json={"sprint": "S2"})
    client.patch(f"{API}/tasks/{s10['public_id']}", json={"sprint": None})
    client.delete(f"{API}/epics/E1/sprints/S1")
    client.delete(f"{API}/tasks/{b['public_id']}")

    def members(q=""):
        return [(r["entity_type"], r["left_reason"])
                for r in client.get(f"{API}/sprints/S1/history{q}").get_json()]
    assert _eventually(members, [("task", "moved"), ("epic", "removed"),
                                 ("task", "deleted")]) == [
        ("task", "moved"), ("epic", "removed"), ("task", "deleted")]
    assert members("?kind=epic") == [("epic", "removed")]
    assert members("?kind=task&limit=1") == [("task", "moved")]
    r = client.get(f"{API}/sprints/S1/history?limit=1")
    assert r.headers["X-Has-More"] == "true" and r.headers["X-Total-Count"] == "3"
    rows = client.get(f"{API}/sprints/S1/history").get_json()
    first_left = rows[0]["left_at"]
    after = client.get(f"{API}/sprints/S1/history",
                       query_string={"start": rows[1]["left_at"]}).get_json()
    assert len(after) == 2 and all(x["left_at"] >= rows[1]["left_at"] for x in after)
    before = client.get(f"{API}/sprints/S1/history",
                        query_string={"end": first_left}).get_json()
    assert [x["left_at"] for x in before] == [first_left]
    # S10 never leaks into S1 (and the reverse).
    assert _eventually(lambda: [x["entity_id"] for x in client.get(
        f"{API}/sprints/S10/history").get_json()], [s10["public_id"]]) == [s10["public_id"]]
    assert client.get(f"{API}/sprints/S2/history").get_json() == []
    assert client.get(f"{API}/sprints/nope/history").status_code == 404
    assert client.get(f"{API}/sprints/S1/history?kind=bogus").status_code == 422
    assert client.get(f"{API}/sprints/S1/history",
                      query_string={"start": "2027-01-02T00:00:00+00:00",
                                    "end": "2027-01-01T00:00:00+00:00"}).status_code == 422
    sid = _call(app, "get_sprint", SLUG, "S1").public_id
    assert len(client.get(f"{API}/sprints/{sid}/history").get_json()) == 3


def test_openapi_lists_the_routes(client):
    paths = client.get("/openapi.json").get_json()["paths"]
    for p in ("/api/v1/projects/{slug}/tasks/{ident}/sprint-history",
              "/api/v1/projects/{slug}/epics/{key}/sprint-history",
              "/api/v1/projects/{slug}/sprints/{key}/history"):
        assert "get" in paths[p], p
