"""SPRINT-9: close a sprint with carry-over, and the same sweep on cancel, on
both backends (``SPRINTS_DEEPDIVE.md`` §5.3, decision H-S10 A).

Covers: the H-S10 default target and its 422; finished tasks staying; history,
versions and epic membership of carried work; the active slot released at
``closed`` (DynamoDB ``SPACTIVE`` deleted in that transaction, so
``?sprint=active`` is empty on both); resumable chunked sweeps (budget, injected
cancellations, a Postgres deadlock) and a close racing task moves.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from boto3.dynamodb.conditions import Key

from app.storage import keys as K
from app.storage import sprint_close as SC_
from app.storage.errors import BackendUnavailable

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
DATES = {"start_date": "2027-01-04", "end_date": "2027-01-15"}


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _sprint(client, key, milestone="M1"):
    r = client.post(f"{API}/sprints", json={"key": key, "name": key, "milestone": milestone,
                                            **DATES})
    assert r.status_code == 201, r.get_json()


def _milestone(client, key="M1"):
    assert client.post(f"{API}/milestones", json={"key": key, "title": key}).status_code == 201


def _task(client, title, sprint, status="todo", **kw):
    r = client.post(f"{API}/tasks", json={"title": title, "sprint": sprint, "status": status,
                                          **kw})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _get(client, path):
    r = client.get(f"{API}{path}")
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _version(client, key):
    return _get(client, f"/sprints/{key}")["version"]


def _close(client, key, target=None, if_match=None, confirm=None):
    body = {} if target is None else {"carry_over_to": target}
    if confirm is not None:
        body["confirm_cross_milestone"] = confirm
    headers = {"If-Match": f'"v{if_match}"'} if if_match is not None else {}
    return client.post(f"{API}/sprints/{key}/close", json=body, headers=headers)


@pytest.fixture
def plan(client, project):
    """M1 with S1 (active) and S2 (planned); a mix of tasks in S1."""
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    assert client.post(f"{API}/sprints/S1/start").status_code == 200
    made = {t: _task(client, t, "S1", st) for t, st in (
        ("open1", "todo"), ("open2", "in_progress"), ("blocked", "blocked"),
        ("done", "done"), ("gone", "cancelled"))}
    return made


def _titles(client, query):
    return sorted(t["title"] for t in _get(client, f"/tasks?{query}&limit=1000"))


def test_close_carries_unfinished_work_and_releases_the_slot(app, client, plan):
    v = _version(client, "S1")
    r = _close(client, "S1", "S2", if_match=v)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert (body["state"], body["carry_over_to"], body["version"]) == ("closed", "S2", v + 2)
    assert body["closed_at"] and r.headers["ETag"] == f'"v{v + 2}"'
    assert (body["carried"], body["stayed_done"], body["stayed_excluded"],
            body["complete"]) == (3, 1, 1, True)
    assert _titles(client, "sprint=S2") == ["blocked", "open1", "open2"]
    assert _titles(client, "sprint=S1") == ["done", "gone"]
    # Every carried task bumped its version and wrote one interval.
    for title in ("open1", "open2", "blocked"):
        before = plan[title]
        now = _get(client, f"/tasks/{before['public_id']}")
        assert now["version"] == before["version"] + 1 and now["sprint"] == "S2"
        assert now["status"] == before["status"]
        rows = _get(client, f"/tasks/{before['public_id']}/sprint-history")
        assert [(x["sprint"], x["left_reason"], x["to_sprint"], x["entity_version"])
                for x in rows if x["left_at"]] == [
            ("S1", "carried_over", "S2", before["version"])]
    # The slot is free on both backends: ?sprint=active is empty, S2 can start.
    assert _titles(client, "sprint=active") == []
    assert _get(client, "/sprints?state=active&kind=iteration") == []
    if app._backend == "dynamodb":
        guard = app._dynamo_table.get_item(
            Key={"PK": K.pk(SLUG), "SK": K.sprint_active_sk()}, ConsistentRead=True)
        assert "Item" not in guard
    assert client.post(f"{API}/sprints/S2/start").status_code == 200
    assert _titles(client, "sprint=active") == ["blocked", "open1", "open2"]


def test_close_changes_reach_the_change_feed(client, plan):
    since = client.get(f"{API}/changes/head").get_json()["cursor"]
    assert _close(client, "S1", "S2").status_code == 200
    feed = client.get(f"{API}/changes", query_string={"since": since}).get_json()
    snaps = {c["entity_pubid"]: c["snapshot"] for c in feed["changes"]
             if c["entity_type"] == "task"}
    for title in ("open1", "open2", "blocked"):
        assert snaps[plan[title]["public_id"]]["sprint"] == "S2"


def test_default_target_is_the_one_other_planned_sprint(client, plan):
    r = _close(client, "S1")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["carry_over_to"] == "S2"


def test_no_target_with_unfinished_work_is_422_and_writes_nothing(client, plan):
    _sprint(client, "S3")   # two planned sprints: never guess
    v = _version(client, "S1")
    r = _close(client, "S1")
    assert r.status_code == 422 and r.get_json()["code"] == "carry_over_target_required"
    got = _get(client, "/sprints/S1")
    assert (got["state"], got["version"]) == ("active", v)
    assert _titles(client, "sprint=S1") == ["blocked", "done", "gone", "open1", "open2"]


def test_no_target_needed_when_nothing_is_unfinished(client, project):
    _milestone(client)
    _sprint(client, "S1")
    client.post(f"{API}/sprints/S1/start")
    _task(client, "d", "S1", "done")
    r = _close(client, "S1")
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert (body["state"], body["carry_over_to"], body["carried"], body["stayed_done"]) == (
        "closed", None, 0, 1)


def test_backlog_and_other_milestone_targets(client, plan):
    _milestone(client, "M2")
    _sprint(client, "X1", milestone="M2")
    # Leaving the milestone needs the confirmation (a7044f66).
    r = _close(client, "S1", "backlog", confirm=True)
    assert r.status_code == 200, r.get_json()
    assert _titles(client, "sprint=backlog") == ["blocked", "open1", "open2"]


@pytest.mark.parametrize("target, status, code", [
    ("nope", 422, "carry_over_target_invalid"),
    ("S1", 422, "carry_over_target_invalid"),
    ("a#b", 422, None),
])
def test_bad_targets_write_nothing(client, plan, target, status, code):
    v = _version(client, "S1")
    r = _close(client, "S1", target)
    assert r.status_code == status, r.get_json()
    if code:
        assert r.get_json()["code"] == code
    assert _version(client, "S1") == v


def test_target_not_open_is_sprint_not_open(client, plan):
    _sprint(client, "S3")
    client.post(f"{API}/sprints/S3/cancel")
    r = _close(client, "S1", "S3")
    assert r.status_code == 409 and r.get_json()["code"] == "sprint_not_open"
    assert _get(client, "/sprints/S1")["state"] == "active"


def test_state_errors_and_stale_if_match(client, plan):
    r = _close(client, "S2")
    assert r.status_code == 409 and r.get_json()["code"] == "sprint_not_active"
    client.post(f"{API}/sprints", json={"kind": "backlog"})
    r = _close(client, "backlog")
    assert r.status_code == 409 and r.get_json()["code"] == "sprint_is_backlog"
    assert _close(client, "nope").status_code == 404
    v = _version(client, "S1")
    assert _close(client, "S1", "S2", if_match=v - 1).status_code == 412
    assert _get(client, "/sprints/S1")["state"] == "active"
    r = client.post(f"{API}/sprints/S1/close", json={"version": v})
    assert r.status_code == 422
    assert _close(client, "S1", "S2", if_match=v).status_code == 200
    # A close re-sent after it finished: GET it.
    r = _close(client, "S1", "S2", if_match=v)
    assert r.status_code == 409 and r.get_json()["code"] == "sprint_not_active"


def test_epic_with_a_carried_task_joins_the_target(client, plan):
    for key, sprints in (("EA", ["S1"]), ("EB", ["S1"])):
        assert client.post(f"{API}/epics", json={"key": key, "title": key,
                                                 "sprints": sprints}).status_code == 201
    _task(client, "ea-open", "S1", epic_key="EA")
    _task(client, "eb-done", "S1", "done", epic_key="EB")
    assert _close(client, "S1", "S2").status_code == 200
    assert _get(client, "/epics/EA")["sprints"] == ["S1", "S2"]   # S1 stays as history
    assert _get(client, "/epics/EB")["sprints"] == ["S1"]
    assert [e["key"] for e in _get(client, "/sprints/S2/items?kind=epic")] == ["EA"]


def test_resume_after_a_partial_close(app, client, project):
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    _sprint(client, "S3")
    client.post(f"{API}/sprints/S1/start")
    ids = [_task(client, f"t{i:02}", "S1")["public_id"] for i in range(25)]
    first = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=1)
    assert (first.complete, first.carried, first.sprint.state) == (False, SC_.CHUNK, "closing")
    # While closing: nothing joins, it still holds the slot, its milestone stays open.
    left = _get(client, "/tasks?sprint=S1&limit=1000")
    assert len(left) == 25 - SC_.CHUNK and len(_titles(client, "sprint=S2")) == SC_.CHUNK
    r = client.patch(f"{API}/tasks/{left[0]['public_id']}", json={"sprint": "S1"})
    assert r.status_code == 200   # already a member: a no-op
    r = client.post(f"{API}/tasks", json={"title": "late", "sprint": "S1"})
    assert r.status_code == 409 and r.get_json()["code"] == "sprint_not_open"
    assert len(_titles(client, "sprint=active")) == 25 - SC_.CHUNK
    r = client.patch(f"{API}/milestones/M1", json={"state": "closed"})
    assert r.status_code == 409
    assert client.post(f"{API}/sprints/S3/start").get_json()["code"] == "sprint_active_exists"
    # A different target while the recorded one is open: 409.
    r = _close(client, "S1", "S3")
    assert r.status_code == 409 and r.get_json()["code"] == "close_in_progress"
    assert r.get_json()["carry_over_to"] == "S2"
    # Re-sent with no target and a STALE If-Match: resumes with the recorded one.
    r = _close(client, "S1", if_match=1)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert (body["state"], body["carried"], body["complete"]) == ("closed", 25 - SC_.CHUNK,
                                                                   True)
    assert len(_titles(client, "sprint=S2")) == 25
    for pid in ids:
        rows = [x for x in _get(client, f"/tasks/{pid}/sprint-history") if x["left_at"]]
        assert [(x["sprint"], x["left_reason"]) for x in rows] == [("S1", "carried_over")]


def test_current_sprint_is_found_by_active_then_closing_query(app, client, project):
    """AGENTS_API.md: the current sprint is the iteration in `active` OR `closing`;
    query `?state=active&kind=iteration`, then `?state=closing&kind=iteration`, and
    at most one of the two is non-empty."""
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    client.post(f"{API}/sprints/S1/start")
    for i in range(25):
        _task(client, f"t{i:02}", "S1")

    def keys(state):
        return [s["key"] for s in _get(client, f"/sprints?state={state}&kind=iteration")]

    assert (keys("active"), keys("closing")) == (["S1"], [])
    first = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=1)
    assert (first.complete, first.sprint.state) == (False, "closing")
    assert (keys("active"), keys("closing")) == ([], ["S1"])
    assert _close(client, "S1").status_code == 200
    assert (keys("active"), keys("closing")) == ([], [])


def test_out_of_time_answers_202(client, plan, monkeypatch):
    monkeypatch.setattr(SC_, "TIME_BUDGET_S", 0.0)
    r = _close(client, "S1", "S2")
    assert r.status_code == 202, r.get_json()
    assert (r.get_json()["state"], r.get_json()["complete"]) == ("closing", False)
    monkeypatch.undo()
    r = _close(client, "S1")
    assert r.status_code == 200 and r.get_json()["carried"] == 3


def test_recorded_target_closed_meanwhile_takes_a_new_one(app, client, plan):
    _sprint(client, "S3")
    first = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=0)
    assert first.sprint.state == "closing" and first.carried == 0
    client.post(f"{API}/sprints/S2/cancel")   # the recorded target is gone
    r = _close(client, "S1")
    assert r.status_code == 200, r.get_json()   # the default (S3) replaces it
    assert r.get_json()["carry_over_to"] == "S3"
    assert _titles(client, "sprint=S3") == ["blocked", "open1", "open2"]


def test_recorded_target_closed_and_no_default_is_422(app, client, plan):
    first = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=0)
    assert first.sprint.state == "closing"
    client.post(f"{API}/sprints/S2/cancel")
    r = _close(client, "S1")
    assert r.status_code == 422 and r.get_json()["code"] == "carry_over_target_required"
    r = _close(client, "S1", "backlog", confirm=True)
    assert r.status_code == 200 and r.get_json()["carry_over_to"] == "backlog"


# --------------------------------------------------------------------------- #
# cancel reuses the sweep
# --------------------------------------------------------------------------- #
def test_cancel_moves_unfinished_tasks(client, project):
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    a = _task(client, "a", "S1")
    _task(client, "b", "S1", "done")
    v = _version(client, "S1")
    r = client.post(f"{API}/sprints/S1/cancel", headers={"If-Match": f'"v{v}"'})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert (body["state"], body["carry_over_to"], body["carried"], body["stayed_done"],
            body["version"]) == ("cancelled", "S2", 1, 1, v + 1)
    rows = [x for x in _get(client, f"/tasks/{a['public_id']}/sprint-history") if x["left_at"]]
    assert [(x["sprint"], x["left_reason"], x["to_sprint"]) for x in rows] == [
        ("S1", "sprint_cancelled", "S2")]
    again = client.post(f"{API}/sprints/S1/cancel")
    assert again.status_code == 409 and again.get_json()["code"] == "sprint_not_planned"


def test_cancel_without_a_target_is_422_before_anything(client, project):
    _milestone(client)
    _sprint(client, "S1")
    _task(client, "a", "S1")
    r = client.post(f"{API}/sprints/S1/cancel")
    assert r.status_code == 422 and r.get_json()["code"] == "carry_over_target_required"
    assert _get(client, "/sprints/S1")["state"] == "planned"
    r = client.post(f"{API}/sprints/S1/cancel", json={"carry_over_to": "backlog"})
    assert r.status_code == 200 and r.get_json()["carried"] == 1


def test_cancel_resumes(app, client, project):
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    for i in range(12):
        _task(client, f"t{i}", "S1")
    first = _call(app, "cancel_sprint", SLUG, "S1", max_chunks=1)
    assert (first.complete, first.sprint.state, first.carried) == (False, "cancelled", SC_.CHUNK)
    r = client.post(f"{API}/sprints/S1/cancel")
    assert r.status_code == 200 and r.get_json()["carried"] == 12 - SC_.CHUNK


# --------------------------------------------------------------------------- #
# failures mid-sweep
# --------------------------------------------------------------------------- #
class _FlakyClient:
    """Wraps a boto3 client: TransactWriteItems calls with at least ``min_items``
    items fail with ``code`` while ``fails`` remain."""

    def __init__(self, real, fails, code, min_items=6):
        self._real, self.fails, self.code, self.min_items = real, fails, code, min_items
        self.calls = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    index = -1   # which action the injected reason names (-1: the META guard)

    def transact_write_items(self, **kw):
        from botocore.exceptions import ClientError
        items = kw["TransactItems"]
        if len(items) >= self.min_items and self.fails:
            self.fails -= 1
            self.calls += 1
            reasons = [{"Code": "None"}] * len(items)
            reasons[self.index] = {"Code": self.code}
            raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                         "Message": "injected"},
                               "CancellationReasons": reasons}, "TransactWriteItems")
        return self._real.transact_write_items(**kw)


def _fresh_dynamo(app):
    from app.storage.dynamo import DynamoBackend
    with app.app_context():
        return DynamoBackend()


def test_dynamo_injected_cancellations_are_retried(app, client, plan):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only fault injection.")
    st = _fresh_dynamo(app)
    st._client = _FlakyClient(st._client, fails=3, code="TransactionConflict")
    with app.app_context():
        res = st.close_sprint(SLUG, "S1", "S2")
    assert res.complete and res.carried == 3 and st._client.calls == 3


def test_dynamo_persistent_cancellation_is_503_and_resumable(app, client, plan):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only fault injection.")
    st = _fresh_dynamo(app)
    st._client = _FlakyClient(st._client, fails=100, code="TransactionConflict", min_items=8)
    with app.app_context(), pytest.raises(BackendUnavailable):
        st.close_sprint(SLUG, "S1", "S2")
    assert _get(client, "/sprints/S1")["state"] == "closing"
    assert _titles(client, "sprint=S1") == ["blocked", "done", "gone", "open1", "open2"]
    r = _close(client, "S1")
    assert r.status_code == 200 and r.get_json()["carried"] == 3


def test_postgres_deadlock_mid_sweep_is_503_and_resumable(app, client, project, monkeypatch):
    if app._backend != "postgres":
        pytest.skip("Postgres-only fault injection.")
    from sqlalchemy.exc import OperationalError

    from app.storage.postgres import PostgresBackend

    class _Orig(Exception):
        sqlstate = "40P01"
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    client.post(f"{API}/sprints/S1/start")
    for i in range(15):
        _task(client, f"t{i:02}", "S1")
    st = PostgresBackend()
    real = st._move_task_sprint
    seen = {"n": 0}

    def flaky(*a, **kw):
        seen["n"] += 1
        if seen["n"] == SC_.CHUNK + 1:   # the first task of the second chunk
            raise OperationalError("UPDATE tasks", {}, _Orig("deadlock detected"))
        return real(*a, **kw)
    st._move_task_sprint = flaky
    with app.app_context(), pytest.raises(BackendUnavailable):
        st.close_sprint(SLUG, "S1", "S2")
    # The first chunk is kept, the second rolled back whole.
    assert len(_titles(client, "sprint=S2")) == SC_.CHUNK
    assert _get(client, "/sprints/S1")["state"] == "closing"
    r = _close(client, "S1")
    assert r.status_code == 200 and r.get_json()["carried"] == 15 - SC_.CHUNK


def test_postgres_task_join_deadlock_is_503(app, client, project):
    if app._backend != "postgres":
        pytest.skip("Postgres-only fault injection.")
    from sqlalchemy.exc import OperationalError

    from app.storage.postgres import PostgresBackend

    class _Orig(Exception):
        sqlstate = "55P03"
    st = PostgresBackend()

    def boom(*a, **kw):
        raise OperationalError("SELECT", {}, _Orig("lock timeout"))
    st._create_task = boom
    st._update_task = boom
    with app.app_context():
        with pytest.raises(BackendUnavailable):
            st.create_task(SLUG, {"title": "t"})
        with pytest.raises(BackendUnavailable):
            st.update_task(SLUG, "x", {"title": "t"}, None)


# --------------------------------------------------------------------------- #
# races
# --------------------------------------------------------------------------- #
def _resend_until_done(client, key, attempts=20):
    for _ in range(attempts):
        r = _close(client, key)
        if r.status_code == 200 or (r.status_code == 409
                                    and r.get_json().get("code") == "sprint_not_active"):
            return r
        assert r.status_code in (202, 503), r.get_json()
    raise AssertionError("close never finished")


def test_close_racing_task_moves_never_deadlocks_or_double_moves(app, client, project):
    _milestone(client)
    for k in ("S1", "S2", "S3"):
        _sprint(client, k)
    client.post(f"{API}/sprints/S1/start")
    ids = [_task(client, f"t{i:02}", "S1")["public_id"] for i in range(30)]
    movers = ids[::2]
    errors = []
    barrier = threading.Barrier(2)

    def close():
        barrier.wait()
        c = app.test_client()
        r = c.post(f"{API}/sprints/S1/close", json={"carry_over_to": "S2"})
        if r.status_code not in (200, 202, 503):
            errors.append(("close", r.status_code, r.get_json()))

    def move():
        barrier.wait()
        c = app.test_client()
        for pid in movers:
            for _ in range(10):
                r = c.patch(f"{API}/tasks/{pid}", json={"sprint": "S3"})
                if r.status_code == 200 or (r.status_code == 409 and r.get_json().get(
                        "code") == "sprint_not_open"):
                    break
                if r.status_code != 503:
                    errors.append(("move", r.status_code, r.get_json()))
                    break
    threads = [threading.Thread(target=close), threading.Thread(target=move)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert not errors, errors
    _resend_until_done(client, "S1")
    assert _get(client, "/sprints/S1")["state"] == "closed"
    s2, s3 = _titles(client, "sprint=S2"), _titles(client, "sprint=S3")
    assert not set(s2) & set(s3) and len(s2) + len(s3) == 30
    assert _titles(client, "sprint=S1") == []
    for pid in ids:
        task = _get(client, f"/tasks/{pid}")
        rows = [x for x in _get(client, f"/tasks/{pid}/sprint-history") if x["left_at"]]
        # Exactly one interval for S1, and it names where the task went.
        s1 = [x for x in rows if x["sprint"] == "S1"]
        assert len(s1) == 1, rows
        if s1[0]["to_sprint"] == "S3":
            assert s1[0]["left_reason"] == "moved" and pid in movers
        else:
            assert s1[0]["left_reason"] in ("carried_over", "moved")
        assert task["sprint"] in ("S2", "S3")


def test_two_racing_closes_move_each_task_once(app, client, project):
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    client.post(f"{API}/sprints/S1/start")
    ids = [_task(client, f"t{i:02}", "S1")["public_id"] for i in range(25)]
    out = []
    barrier = threading.Barrier(3)

    def close():
        barrier.wait()
        r = app.test_client().post(f"{API}/sprints/S1/close", json={"carry_over_to": "S2"})
        out.append((r.status_code, (r.get_json() or {}).get("code"),
                    (r.get_json() or {}).get("carried")))
    threads = [threading.Thread(target=close) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    for status, code, _ in out:
        assert status in (200, 202, 503) or (status == 409 and code == "sprint_not_active"), out
    _resend_until_done(client, "S1")
    assert sum(c or 0 for s, _, c in out if s in (200, 202)) <= 25
    assert len(_titles(client, "sprint=S2")) == 25
    for pid in ids:
        rows = [x for x in _get(client, f"/tasks/{pid}/sprint-history") if x["left_at"]]
        assert len(rows) == 1, rows


def test_dynamo_pointers_follow_the_sweep(app, client, plan):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only key check.")
    assert _close(client, "S1", "S2").status_code == 200
    rows = app._dynamo_table.query(
        KeyConditionExpression=Key("PK").eq(K.pk(SLUG)) & Key("SK").begins_with("SPITEM#"),
        ConsistentRead=True)["Items"]
    by = {}
    for r in rows:
        by.setdefault(r["sprint_key"], set()).add(r["entity_pubid"])
    assert by.get("S2") == {plan[t]["public_id"] for t in ("open1", "open2", "blocked")}
    assert by.get("S1") == {plan[t]["public_id"] for t in ("done", "gone")}


# --------------------------------------------------------------------------- #
# gate round 2
# --------------------------------------------------------------------------- #
def _count_calls(st, name):
    """Count calls of one method on a FRESH backend instance (never the shared
    app.storage)."""
    real = getattr(st, name)
    seen = {"n": 0}

    def wrapped(*a, **kw):
        seen["n"] += 1
        return real(*a, **kw)
    setattr(st, name, wrapped)
    return seen


def test_dynamo_task_guard_loss_reruns_the_chunk(app, client, plan):
    """reliability P2-1: a cancellation at a TASK index (not the META guard,
    which _send_txn absorbs) re-reads the chunk and retries it."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only fault injection.")
    st = _fresh_dynamo(app)
    st._client = _FlakyClient(st._client, fails=2, code="ConditionalCheckFailed", min_items=8)
    st._client.index = 2
    from app.storage import dynamo as dyn
    ops_calls = {"n": 0}
    real = dyn._DynSweep._move_chunk

    class Counting(dyn._DynSweep):
        def _move_chunk(self, *a, **kw):
            ops_calls["n"] += 1
            return real(self, *a, **kw)
    with app.app_context():
        ops = Counting(st, SLUG, "S1", SC_.CLOSE)
        res = SC_.run(ops, action=SC_.CLOSE, ref="S2", expected_version=None,
                      budget=SC_.Budget())
    assert res.complete and res.carried == 3 and ops_calls["n"] == 3
    for title in ("open1", "open2", "blocked"):
        rows = [x for x in _get(client, f"/tasks/{plan[title]['public_id']}/sprint-history")
                if x["left_at"]]
        assert len(rows) == 1, rows


def test_dynamo_swept_check_loss_restarts_bounded(app, client, plan):
    """A cancellation at index 0 (the swept-sprint check) is a Restart, bounded
    by RESTARTS, then a retry-safe 503; a plain re-send then finishes."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only fault injection.")
    st = _fresh_dynamo(app)
    st._client = _FlakyClient(st._client, fails=100, code="ConditionalCheckFailed",
                              min_items=8)
    st._client.index = 0
    with app.app_context(), pytest.raises(BackendUnavailable):
        st.close_sprint(SLUG, "S1", "S2")
    assert st._client.calls == SC_.RESTARTS
    r = _close(client, "S1")
    assert r.status_code == 200 and r.get_json()["carried"] == 3


def test_resume_with_dead_target_and_nothing_left_closes(app, client, plan):
    """reviewer P1 (parity): the recorded target is gone, nothing is
    unfinished and there is no default: the close finishes on both."""
    _sprint(client, "S3")
    _sprint(client, "S4")
    first = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=0)
    assert first.sprint.state == "closing"
    assert client.post(f"{API}/sprints/S2/cancel").status_code == 200
    for t in ("open1", "open2", "blocked"):
        assert client.patch(f"{API}/tasks/{plan[t]['public_id']}",
                            json={"status": "cancelled"}).status_code == 200
    r = _close(client, "S1")
    assert r.status_code == 200 and r.get_json()["state"] == "closed", r.get_json()


def test_budget_spent_on_the_last_chunk_still_closes(app, client, project):
    """data P1-1 (parity): exactly CHUNK tasks and one chunk of budget: both
    backends finish (200, closed), the budget is checked only for real work."""
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    client.post(f"{API}/sprints/S1/start")
    for i in range(SC_.CHUNK):
        _task(client, f"t{i}", "S1")
    res = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=1)
    assert (res.complete, res.sprint.state, res.carried) == (True, "closed", SC_.CHUNK)


def test_full_chunk_with_ten_epics_commits(app, client, project):
    """data P2-3: the largest chunk (10 tasks, 10 epics joining the target)
    fits one transaction; every epic joins and gets one change entry."""
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    client.post(f"{API}/sprints/S1/start")
    for i in range(SC_.CHUNK):
        assert client.post(f"{API}/epics", json={"key": f"E{i}", "title": "e",
                                                 "sprints": ["S1"]}).status_code == 201
        _task(client, f"t{i}", "S1", epic_key=f"E{i}")
    since = client.get(f"{API}/changes/head").get_json()["cursor"]
    res = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=1)
    assert res.complete and res.carried == SC_.CHUNK
    for i in range(SC_.CHUNK):
        assert _get(client, f"/epics/E{i}")["sprints"] == ["S1", "S2"]
    feed = client.get(f"{API}/changes", query_string={"since": since}).get_json()["changes"]
    kinds = [c["entity_type"] for c in feed]
    assert kinds.count("task") == SC_.CHUNK and kinds.count("epic") == SC_.CHUNK
    seqs = [c["seq"] for c in feed]
    assert seqs == sorted(set(seqs))


def test_dynamo_chunks_are_bounded_by_bytes(app, client, project, monkeypatch):
    """data P2-2: big task bodies split a chunk under the transaction cap."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only bound.")
    monkeypatch.setattr(SC_, "CHUNK_BYTES", 15_000)
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    client.post(f"{API}/sprints/S1/start")
    for i in range(4):
        _task(client, f"t{i}", "S1", description="x" * 10_000)
    res = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=2)
    assert (res.complete, res.carried) == (False, 2)   # one task per chunk
    assert _close(client, "S1").get_json()["carried"] == 2


def test_dynamo_close_survives_a_missing_or_foreign_guard(app, client, plan):
    """data P3-4: a lost SPACTIVE guard does not block the close; a guard
    naming another sprint is left alone."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only guard drift.")
    t = app._dynamo_table
    key = {"PK": K.pk(SLUG), "SK": K.sprint_active_sk()}
    guard = t.get_item(Key=key, ConsistentRead=True)["Item"]
    t.put_item(Item={**guard, "sprint_key": "OTHER"})
    assert _close(client, "S1", "S2").status_code == 200
    assert t.get_item(Key=key, ConsistentRead=True)["Item"]["sprint_key"] == "OTHER"
    t.delete_item(Key=key)
    _sprint(client, "S9")
    assert client.post(f"{API}/sprints/S2/start").status_code == 200
    t.delete_item(Key=key)   # drift: S2 active with no guard
    assert _close(client, "S2", "S9").status_code == 200
    assert "Item" not in t.get_item(Key=key, ConsistentRead=True)


def test_target_less_start_then_unfinished_work_is_a_stateful_422(app, client, project):
    """reliability P2-3: a reopen after a target-less start: the 422 carries
    the new state, and a re-send with a target finishes."""
    _milestone(client)
    _sprint(client, "S1")
    client.post(f"{API}/sprints/S1/start")
    d = _task(client, "d", "S1", "done")
    # Stop a target-less close after its start (a crash before finish), on a
    # fresh backend instance, never the shared one.
    if app._backend == "dynamodb":
        from app.storage.dynamo import _DynSweep as Ops
        st = _fresh_dynamo(app)
    else:
        from app.storage.postgres import PostgresBackend
        from app.storage.postgres import _PgSweep as Ops
        st = PostgresBackend()

    class Crash(Ops):
        def finish(self, cur):
            raise BackendUnavailable("injected crash before finish")
    with app.app_context(), pytest.raises(BackendUnavailable):
        SC_.run(Crash(st, SLUG, "S1", SC_.CLOSE), action=SC_.CLOSE, ref=None,
                expected_version=None, budget=SC_.Budget())
    got = _get(client, "/sprints/S1")
    assert (got["state"], got["carry_over_to"]) == ("closing", None)
    r = client.post(f"{API}/tasks/{d['public_id']}/status",
                    json={"status": "todo", "reopen": True})
    assert r.status_code == 200, r.get_json()
    r = _close(client, "S1")
    assert r.status_code == 422, r.get_json()
    assert (r.get_json()["code"], r.get_json()["state"]) == ("carry_over_target_required",
                                                            "closing")
    r = _close(client, "S1", "backlog", confirm=True)
    assert r.status_code == 200 and r.get_json()["carried"] == 1


def test_postgres_join_lock_timeout_is_503_for_every_join_path(app, client, project):
    """data P1 / reliability NEW-1: a join that waits past the 5 s lock timeout
    (here behind a row lock held on another connection) is a retry-safe 503
    with nothing written, for epic create, task create and task PATCH."""
    if app._backend != "postgres":
        pytest.skip("Postgres lock wait.")
    import sqlalchemy as sa

    from app.extensions import db
    _milestone(client)
    _sprint(client, "S1")
    t = _task(client, "t", None)
    with app.app_context():
        conn = db.engine.connect()
        trans = conn.begin()
        conn.execute(sa.text("SELECT id FROM sprints WHERE key = 'S1' FOR UPDATE"))
        try:
            r = client.post(f"{API}/epics", json={"key": "E1", "title": "e", "sprints": ["S1"]})
            assert r.status_code == 503, r.get_json()
            r = client.post(f"{API}/tasks", json={"title": "u", "sprint": "S1"})
            assert r.status_code == 503, r.get_json()
            r = client.patch(f"{API}/tasks/{t['public_id']}", json={"sprint": "S1"})
            assert r.status_code == 503, r.get_json()
        finally:
            trans.rollback()
            conn.close()
    assert client.get(f"{API}/epics/E1").status_code == 404
    assert _titles(client, "sprint=S1") == []


# --------------------------------------------------------------------------- #
# a7044f66: closing OUT of the milestone needs confirm_cross_milestone
# --------------------------------------------------------------------------- #
def _refused(r, target, target_milestone):
    assert r.status_code == 409, r.get_json()
    body = r.get_json()
    assert body["code"] == "carry_over_cross_milestone"
    assert (body["carry_over_to"], body["milestone"], body["target_milestone"]) == (
        target, "M1", target_milestone)
    assert "confirm_cross_milestone" in body["message"]


def _untouched(client, plan, key="S1", state="active", version=None):
    got = _get(client, f"/sprints/{key}")
    assert got["state"] == state
    if version is not None:
        assert got["version"] == version
    assert _titles(client, f"sprint={key}") == ["blocked", "done", "gone", "open1", "open2"]
    for t in plan.values():
        assert _get(client, f"/tasks/{t['public_id']}")["version"] == t["version"]


def test_close_to_backlog_needs_confirmation(client, plan):
    v = _version(client, "S1")
    _refused(_close(client, "S1", "backlog", if_match=v), "backlog", None)
    _untouched(client, plan, version=v)
    r = _close(client, "S1", "backlog", if_match=v, confirm=True)
    assert r.status_code == 200, r.get_json()
    assert _titles(client, "sprint=backlog") == ["blocked", "open1", "open2"]


def test_close_into_another_milestone_needs_confirmation(client, plan):
    _milestone(client, "M2")
    _sprint(client, "X1", milestone="M2")
    v = _version(client, "S1")
    _refused(_close(client, "S1", "X1", if_match=v), "X1", "M2")
    _untouched(client, plan, version=v)
    r = _close(client, "S1", "X1", if_match=v, confirm=True)
    assert r.status_code == 200, r.get_json()
    assert _titles(client, "sprint=X1") == ["blocked", "open1", "open2"]


def test_same_milestone_target_needs_no_confirmation(client, plan):
    assert _close(client, "S1", "S2").status_code == 200


def test_confirm_false_is_the_same_as_absent(client, plan):
    _refused(_close(client, "S1", "backlog", confirm=False), "backlog", None)


def test_stale_if_match_is_412_before_the_cross_milestone_409(client, plan):
    v = _version(client, "S1")
    r = _close(client, "S1", "backlog", if_match=v + 5)
    assert r.status_code == 412, r.get_json()
    _untouched(client, plan, version=v)


def test_invalid_target_is_422_before_the_cross_milestone_409(client, plan):
    assert _close(client, "S1", "nope").status_code == 422


@pytest.mark.parametrize("bad", ["true", 1, 0, "yes", [], {}])
def test_non_boolean_confirmation_is_422(client, plan, bad):
    r = _close(client, "S1", "backlog", confirm=bad)
    assert r.status_code == 422, r.get_json()
    _untouched(client, plan)


def test_null_confirmation_is_422(client, plan):
    # Sent raw: ``_close(confirm=None)`` omits the field.
    r = client.post(f"{API}/sprints/S1/close",
                    json={"carry_over_to": "backlog", "confirm_cross_milestone": None})
    assert r.status_code == 422, r.get_json()
    assert "confirm_cross_milestone" in str(r.get_json())
    _untouched(client, plan)


def test_cancel_does_not_take_the_field(client, project):
    _milestone(client)
    _sprint(client, "S1")
    _sprint(client, "S2")
    _task(client, "a", "S1")
    r = client.post(f"{API}/sprints/S1/cancel",
                    json={"carry_over_to": "backlog", "confirm_cross_milestone": True})
    assert r.status_code == 422, r.get_json()
    # and a cancel into the backlog never asks.
    r = client.post(f"{API}/sprints/S1/cancel", json={"carry_over_to": "backlog"})
    assert r.status_code == 200, r.get_json()


def test_resume_into_a_retargeted_sprint_needs_confirmation_again(app, client, plan):
    _milestone(client, "M2")
    first = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=0)
    assert first.sprint.state == "closing" and first.carried == 0
    v = _version(client, "S1")
    # The planned target is re-planned into another milestone between re-sends.
    r = client.patch(f"{API}/sprints/S2", json={"milestone": "M2"},
                     headers={"If-Match": f'"v{_version(client, "S2")}"'})
    assert r.status_code == 200, r.get_json()
    _refused(_close(client, "S1"), "S2", "M2")
    got = _get(client, "/sprints/S1")
    assert (got["state"], got["carry_over_to"], got["version"]) == ("closing", "S2", v)
    _untouched(client, plan, state="closing", version=v)
    r = _close(client, "S1", confirm=True)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["carry_over_to"] == "S2" and r.get_json()["carried"] == 3
    assert _titles(client, "sprint=S2") == ["blocked", "open1", "open2"]


def test_resume_to_a_replacement_backlog_target_needs_confirmation(app, client, plan):
    first = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=0)
    assert first.sprint.state == "closing"
    client.post(f"{API}/sprints/S2/cancel")   # the recorded target is gone
    _refused(_close(client, "S1", "backlog"), "backlog", None)
    got = _get(client, "/sprints/S1")
    assert (got["state"], got["carry_over_to"]) == ("closing", "S2")
    _untouched(client, plan, state="closing")


def test_close_in_progress_wins_over_the_cross_milestone_409(app, client, plan):
    first = _call(app, "close_sprint", SLUG, "S1", "S2", max_chunks=0)
    assert first.sprint.state == "closing"
    r = _close(client, "S1", "backlog")
    assert r.status_code == 409, r.get_json()
    assert r.get_json()["code"] == "close_in_progress"
    assert r.get_json()["carry_over_to"] == "S2"
    _untouched(client, plan, state="closing")


def test_openapi_documents_the_confirmation_on_close_only(client):
    spec = client.get("/openapi.json").get_json()

    def body_schema(op):
        content = spec["paths"][f"/api/v1/projects/{{slug}}/sprints/{{key}}/{op}"]["post"][
            "requestBody"]["content"]["application/json"]["schema"]
        if "$ref" in content:
            content = spec["components"]["schemas"][content["$ref"].rsplit("/", 1)[1]]
        return content

    assert body_schema("close")["properties"]["confirm_cross_milestone"]["type"] == "boolean"
    assert "confirm_cross_milestone" not in body_schema("cancel")["properties"]
    close = spec["paths"]["/api/v1/projects/{slug}/sprints/{key}/close"]["post"]
    assert "carry_over_cross_milestone" in close["responses"]["409"]["description"]


def _s(kind="iteration", milestone_key="M1"):
    return SimpleNamespace(kind=kind, milestone_key=milestone_key)


@pytest.mark.parametrize("cur, target, expected", [
    (_s(), _s(), False),
    (_s(), _s(milestone_key="M2"), True),
    (_s(milestone_key=None), _s(milestone_key=None), True),
    (_s(), _s(milestone_key=None), True),
    (_s(milestone_key=None), _s(), True),
    (_s(), _s(kind="backlog"), True),
])
def test_cross_milestone_unit(cur, target, expected):
    assert SC_.cross_milestone(cur, target) is expected


def test_default_target_unit_gives_a_milestone_less_sprint_nothing():
    def sp(pid, milestone_key):
        return SimpleNamespace(public_id=pid, kind="iteration", state="planned",
                               milestone_key=milestone_key)

    cur = sp("a", None)
    assert SC_.default_target(cur, [cur, sp("b", None)]) is None
    cur = sp("a", "M1")
    other = sp("b", "M1")
    assert SC_.default_target(cur, [cur, other]) is other
