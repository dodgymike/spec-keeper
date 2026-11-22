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
    assert _call(app, "sprint_history", SLUG, "epic", e.public_id, entity_key="E1") == []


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


# --------------------------------------------------------------------------- #
# gate fixes: actor redaction, torn-free reads, drift, storage paging
# --------------------------------------------------------------------------- #
from tests.test_status_history_api import (  # noqa: E402  (fixtures + identities)
    MANAGER, STAFF, WRITER, _jproject, _patch_jwks, japp, jh, rsa_key)

_ = (_patch_jwks, japp, jh, rsa_key)


def test_actor_follows_the_status_history_rule(japp, jh):
    """security + reviewer P1: billing holders and the mover see the actor;
    everyone else gets null on all three routes."""
    c = japp.test_client()
    slug, pub = _jproject(c, jh)
    api = f"/api/v1/projects/{slug}"
    w = jh["writer"]
    assert c.post(f"{api}/milestones", json={"key": "M1", "title": "M"}, headers=w).status_code == 201
    for k in ("S1", "S2"):
        assert c.post(f"{api}/sprints", headers=w, json={
            "key": k, "name": k, "milestone": "M1", "start_date": "2027-01-04",
            "end_date": "2027-01-15"}).status_code == 201
    for k in ("S1", "S2"):
        assert c.patch(f"{api}/tasks/J-1", json={"sprint": k}, headers=w).status_code == 200

    def actors(path, who):
        r = c.get(f"{api}{path}", headers=jh[who])
        assert r.status_code == 200, r.get_json()
        return [x["actor_sub"] for x in r.get_json() if x["left_at"]]
    for path in ("/tasks/J-1/sprint-history", "/sprints/S1/history"):
        assert actors(path, "manager") == [WRITER]
        assert actors(path, "writer") == [WRITER]       # own move
        for who in ("staff", "reader", "admin_agent"):
            assert actors(path, who) == [None], (path, who)
    assert c.get(f"{api}/tasks/J-1/sprint-history", headers=jh["client"]).status_code == 404
    _ = (MANAGER, STAFF, pub)


def _private(app):
    return type(app.storage)(table=app.storage.table_name) \
        if app._backend == "dynamodb" else type(app.storage)()


def test_a_move_between_the_reads_never_tears_the_history(app, project):
    """data-reviewer P1 / reliability P2-1: a move lands between the closed
    read and the open read; the result is re-read, never 'S2 open, S1 lost'."""
    from app.storage import sprint_membership as SMod
    _plan(app, "S1", "S2")
    t = _call(app, "create_task", SLUG, {"title": "a", "sprint": "S1"})
    reader = _private(app)
    real = reader.list_sprint_memberships
    fired = []

    def racing(*a, **kw):
        out = real(*a, **kw)
        if not fired:
            fired.append(1)
            with app.app_context():
                app.storage.update_task(SLUG, t.public_id, {"sprint": "S2"}, None)
        return out
    reader.list_sprint_memberships = racing
    with app.app_context():
        rows = reader.sprint_history(SLUG, "task", t.public_id)
    assert fired and [(r.sprint_key, r.left_at is None) for r in rows] == [
        ("S1", False), ("S2", True)]
    assert SMod.HISTORY_READ_ATTEMPTS >= 2


def test_dynamo_epic_pointer_drift_uses_one_fallback(app, project):
    """A lost pointer (L7): the open row and the later closed row agree on
    joined_at (the epic's created_at), and the read does not 500."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB drift")
    from app.storage import keys as K
    _plan(app, "S1")
    e = _call(app, "create_epic", SLUG, {"key": "E1", "title": "e", "sprints": ["S1"]})
    app._dynamo_table.delete_item(Key={"PK": K.pk(SLUG),
                                       "SK": K.sprint_item_sk("S1", "epic", e.public_id)})
    [open_row] = _call(app, "sprint_history", SLUG, "epic", e.public_id, entity_key="E1")
    _call(app, "remove_epic_sprint", SLUG, "E1", "S1")
    [closed] = _call(app, "sprint_history", SLUG, "epic", e.public_id, entity_key="E1")
    assert open_row.joined_at == closed.joined_at and closed.left_at is not None


def test_past_members_are_paged_in_storage_in_one_total_order(app, project):
    _plan(app, "S1", "S2")
    ids = []
    for i in range(5):
        t = _call(app, "create_task", SLUG, {"title": f"t{i}", "sprint": "S1"})
        _call(app, "update_task", SLUG, t.public_id, {"sprint": "S2"}, None)
        ids.append(t.public_id)

    def page(**kw):
        return _eventually(lambda: _call(app, "list_sprint_past_members", SLUG, "S1", **kw).total,
                           5) and _call(app, "list_sprint_past_members", SLUG, "S1", **kw)
    full = page(limit=100, offset=0)
    assert full.total == 5 and sorted(r.entity_pubid for r in full.items) == sorted(ids)
    parts = [page(limit=2, offset=o).items for o in (0, 2, 4)]
    assert [r for p in parts for r in p] == full.items
    assert [len(p) for p in parts] == [2, 2, 1]
