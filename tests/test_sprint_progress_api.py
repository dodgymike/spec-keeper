"""SPRINT-10: ``GET /milestones/{key}/progress`` and ``GET /sprints/{key}/progress``
on both backends (``SPRINTS_DEEPDIVE.md`` §4.1, §4.5; H-S1 A, H-S2 A).
"""
from __future__ import annotations

import pytest

from app.storage import sprint_progress as SPG

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
DATES = {"start_date": "2027-01-04", "end_date": "2027-01-15"}


def _ok(r, code=200):
    assert r.status_code == code, r.get_json()
    return r.get_json()


def _sprint(client, key, milestone="M1", start="2027-01-04"):
    _ok(client.post(f"{API}/sprints", json={"key": key, "name": f"Sprint {key}",
                                            "milestone": milestone, "start_date": start,
                                            "end_date": "2027-02-15"}), 201)


def _task(client, sprint, status="todo", **kw):
    body = {"title": f"t-{sprint}-{status}", "status": status, **kw}
    if sprint is not None:
        body["sprint"] = sprint
    return _ok(client.post(f"{API}/tasks", json=body), 201)


def _counts(body):
    return {k: body[k] for k in ("total", "done", "excluded", "open", "percent_done")}


@pytest.fixture
def board(client, project):
    """M1 <- S1 (closed later), S2 (active), S3 (planned, empty); M2 <- X1."""
    _ok(client.post(f"{API}/milestones", json={"key": "M1", "title": "Brand v1",
                                               "due_date": "2027-03-31"}), 201)
    _ok(client.post(f"{API}/milestones", json={"key": "M2", "title": "Other"}), 201)
    _sprint(client, "S1", start="2027-01-04")
    _sprint(client, "S2", start="2027-01-18")
    _sprint(client, "S3", start="2027-02-01")
    _sprint(client, "X1", milestone="M2")
    for st in ("done", "done", "todo", "in_progress", "cancelled"):
        _task(client, "S1", st)
    for st in ("done", "blocked", "superseded", "deferred"):
        _task(client, "S2", st)
    _task(client, "X1", "done")       # another milestone
    _task(client, "backlog", "todo")  # the backlog: no milestone
    _task(client, None, "todo")       # in no sprint
    return None


def test_milestone_progress_counts_tasks_in_its_sprints(client, board):
    body = _ok(client.get(f"{API}/milestones/M1/progress"))
    assert (body["milestone"], body["title"], body["state"], body["due_date"]) == (
        "M1", "Brand v1", "open", "2027-03-31")
    assert _counts(body) == {"total": 9, "done": 3, "excluded": 2, "open": 4,
                             "percent_done": round(100 * 3 / 7, 1)}
    assert body["by_status"] == {"todo": 1, "in_progress": 1, "blocked": 1, "deferred": 1,
                                 "other": 0}
    rows = {r["sprint"]: r for r in body["by_sprint"]}
    assert [r["sprint"] for r in body["by_sprint"]] == ["S1", "S2", "S3"]
    assert _counts(rows["S1"]) == {"total": 5, "done": 2, "excluded": 1, "open": 2,
                                   "percent_done": 50.0}
    assert _counts(rows["S2"]) == {"total": 4, "done": 1, "excluded": 1, "open": 2,
                                   "percent_done": round(100 / 3, 1)}
    assert _counts(rows["S3"]) == {"total": 0, "done": 0, "excluded": 0, "open": 0,
                                   "percent_done": None}
    assert rows["S3"]["by_status"] == dict.fromkeys((*SPG.OPEN_STATUSES, "other"), 0)
    assert rows["S1"]["state"] == "planned" and rows["S1"]["sprint_id"]


def test_sprint_progress_has_its_own_and_the_milestones(client, board):
    body = _ok(client.get(f"{API}/sprints/S2/progress"))
    assert (body["sprint"], body["kind"], body["milestone"]) == ("S2", "iteration", "M1")
    assert (body["start_date"], body["end_date"]) == ("2027-01-18", "2027-02-15")
    assert _counts(body) == {"total": 4, "done": 1, "excluded": 1, "open": 2,
                             "percent_done": round(100 / 3, 1)}
    assert body["milestone_progress"] == _ok(client.get(f"{API}/milestones/M1/progress"))
    bl = _ok(client.get(f"{API}/sprints/backlog/progress"))
    assert (bl["kind"], bl["milestone"], bl["milestone_progress"]) == ("backlog", None, None)
    assert _counts(bl) == {"total": 1, "done": 0, "excluded": 0, "open": 1, "percent_done": 0.0}


def test_progress_follows_moves_and_closes(client, board):
    """Done work stays in scope through a close; carried work moves sprint
    but stays in the milestone; a move to another milestone descopes it."""
    _ok(client.post(f"{API}/sprints/S1/start"))
    _ok(client.post(f"{API}/sprints/S1/close", json={"carry_over_to": "S2"}))
    body = _ok(client.get(f"{API}/milestones/M1/progress"))
    rows = {r["sprint"]: r for r in body["by_sprint"]}
    assert (rows["S1"]["total"], rows["S1"]["done"], rows["S1"]["state"]) == (3, 2, "closed")
    assert rows["S2"]["total"] == 6 and body["total"] == 9
    # Descope one open task to M2's sprint: it leaves M1 and joins M2.
    t = next(x for x in client.get(f"{API}/tasks?sprint=S2&status=todo").get_json())
    _ok(client.patch(f"{API}/tasks/{t['public_id']}", json={"sprint": "X1"}))
    assert _ok(client.get(f"{API}/milestones/M1/progress"))["total"] == 8
    assert _ok(client.get(f"{API}/milestones/M2/progress"))["total"] == 2
    # Completing work moves the needle immediately (strong reads on both).
    for x in client.get(f"{API}/tasks?sprint=S2&limit=100").get_json():
        if x["status"] not in ("done", "cancelled", "superseded"):
            _ok(client.patch(f"{API}/tasks/{x['public_id']}", json={"status": "done"}))
    body = _ok(client.get(f"{API}/milestones/M1/progress"))
    assert (body["open"], body["percent_done"]) == (0, 100.0)


def test_unknown_and_empty(client, project):
    assert client.get(f"{API}/milestones/nope/progress").status_code == 404
    assert client.get(f"{API}/sprints/nope/progress").status_code == 404
    _ok(client.post(f"{API}/milestones", json={"key": "M1", "title": "t"}), 201)
    body = _ok(client.get(f"{API}/milestones/M1/progress"))
    assert (body["total"], body["percent_done"], body["by_sprint"]) == (0, None, [])
    mid = body["milestone_id"]
    assert _ok(client.get(f"{API}/milestones/{mid}/progress"))["milestone"] == "M1"


def test_only_excluded_work_has_no_percentage(client, project):
    _ok(client.post(f"{API}/milestones", json={"key": "M1", "title": "t"}), 201)
    _sprint(client, "S1")
    _task(client, "S1", "cancelled")
    body = _ok(client.get(f"{API}/sprints/S1/progress"))
    assert (body["total"], body["excluded"], body["percent_done"]) == (1, 1, None)


def test_counts_unit():
    c = SPG.counts([("done", 2), ("todo", 1), ("weird", 1), ("superseded", 1), ("done", 1)])
    assert (c.total, c.done, c.excluded, c.open, c.percent_done) == (6, 3, 1, 2, 60.0)
    assert c.by_status == {"todo": 1, "in_progress": 0, "blocked": 0, "deferred": 0, "other": 1}
    assert sum(c.by_status.values()) == c.open
    assert SPG.counts([]).percent_done is None


def test_progress_routes_are_documented_and_read_only(client):
    paths = client.get("/openapi.json").get_json()["paths"]
    for p in ("/api/v1/projects/{slug}/milestones/{key}/progress",
              "/api/v1/projects/{slug}/sprints/{key}/progress"):
        assert set(paths[p]) == {"get"} or set(paths[p]) - {"parameters"} == {"get"}, p
        assert "404" in paths[p]["get"]["responses"], p



# --------------------------------------------------------------------------- #
# gate round 1
# --------------------------------------------------------------------------- #
def _fresh(app):
    if app._backend == "dynamodb":
        from app.storage.dynamo import DynamoBackend
        with app.app_context():
            return DynamoBackend()
    from app.storage.postgres import PostgresBackend
    return PostgresBackend()


def test_dynamo_task_moved_into_an_earlier_read_sprint_is_still_counted(app, client, board):
    """data P1: the pointer sets are re-read, so a task moved during the read
    from a sprint not yet read to one already read is counted once."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB pointer read order.")
    st = _fresh(app)
    real = st._sprint_task_pubids
    moved = {"done": False}
    s2_task = next(t for t in client.get(f"{API}/tasks?sprint=S2").get_json()
                   if t["status"] == "blocked")

    def hooked(slug, pid, key, budget=None):
        if key == "S2" and not moved["done"]:
            moved["done"] = True
            r = client.patch(f"{API}/tasks/{s2_task['public_id']}", json={"sprint": "S1"})
            assert r.status_code == 200, r.get_json()
        return real(slug, pid, key, budget=budget)
    st._sprint_task_pubids = hooked
    with app.app_context():
        mp = st.milestone_progress(SLUG, "M1")
    assert moved["done"] and mp.counts.total == 9
    rows = {r.sprint.key: r.counts.total for r in mp.by_sprint}
    assert rows == {"S1": 6, "S2": 3, "S3": 0}


def test_sprint_retargeted_during_the_read_keeps_its_own_counts(app, client, board):
    """data P2-a / reliability P3-1: a sprint moved to another milestone between
    its read and its milestone's read still reports its own tasks."""
    st = _fresh(app)
    name = "_milestone_progress"
    real = getattr(st, name)

    def hooked(*a, **kw):
        r = client.patch(f"{API}/sprints/S3", json={"milestone": "M2"})
        assert r.status_code == 200, r.get_json()
        return real(*a, **kw)
    setattr(st, name, hooked)
    _task(client, "S3", "todo")
    with app.app_context():
        sp = st.sprint_progress(SLUG, "S3")
    assert sp.counts.total == 1 and sp.counts.by_status["todo"] == 1
    assert "S3" not in [r.sprint.key for r in sp.milestone.by_sprint]


def test_dynamo_out_of_enum_status_lands_in_other(app, client, board):
    if app._backend != "dynamodb":
        pytest.skip("Only a DynamoDB item can hold an out-of-enum status.")
    from app.storage import keys as K
    t = next(x for x in client.get(f"{API}/tasks?sprint=S1").get_json()
             if x["status"] == "todo")
    app._dynamo_table.update_item(
        Key={"PK": K.pk(SLUG), "SK": K.task_sk(t["public_id"])},
        UpdateExpression="SET #s = :w", ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":w": "weird"})
    row = {r["sprint"]: r for r in _ok(client.get(f"{API}/milestones/M1/progress"))["by_sprint"]}
    assert row["S1"]["by_status"]["other"] == 1 and row["S1"]["by_status"]["todo"] == 0
    assert sum(row["S1"]["by_status"].values()) == row["S1"]["open"]


def test_progress_is_rate_limited_per_person(app, client, board, monkeypatch):
    """reliability P2-1: the two routes share a per-person budget -> 429."""
    import app.api_ratelimit as RL
    calls = {"n": 0}

    def fake(cfg, sub, *, key_prefix="apisub#"):
        if key_prefix != "progress#":
            return False, 0
        calls["n"] += 1
        return (calls["n"] > 2), 7
    monkeypatch.setattr(RL, "check_rate_limit", fake)
    assert client.get(f"{API}/milestones/M1/progress").status_code == 200
    assert client.get(f"{API}/sprints/S1/progress").status_code == 200
    r = client.get(f"{API}/milestones/M1/progress")
    assert r.status_code == 429 and r.headers["Retry-After"] == "7"
