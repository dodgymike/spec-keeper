"""SPRINT-13: the sprint backfill and the precondition for ``enforced``
(``SPRINTS_DEEPDIVE.md`` §7.4, H-S6 = A), on both backends.

The backfill moves every open task with no sprint (or a closed/cancelled one)
into ``backlog`` and adds every open epic in no open sprint to ``backlog``;
idempotent and budgeted (``has_more``). A switch to ``enforced`` is refused with
409 ``sprint_backfill_required`` (``unscheduled_open_count``) while any remain,
and on DynamoDB with 409 ``epic_markers_not_ready`` until the markers are ready.
"""
from __future__ import annotations

import pytest

from app.storage import epic_markers as EM
from app.storage import keys as K
from app.storage import sprint_backfill as SB
from app.storage import sprint_close as SC_
from tests.test_sprint_policy import (  # noqa: F401 (fixtures)
    _call,
    _patch_jwks,
    _plan,
    cog,
    jwks,
    rsa_key,
)

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
TASKS = f"{API}/tasks"
EPICS = f"{API}/epics"
BACKFILL = f"{API}/sprint-backfill"


def _task(client, key, **kw):
    r = client.post(TASKS, json={"title": key, "key": key, **kw})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _get(client, key):
    return client.get(f"{TASKS}/{key}").get_json()


def _epic(client, key, **kw):
    r = client.post(EPICS, json={"key": key, "title": key, **kw})
    assert r.status_code == 201, r.get_json()


def _scenario(app, client):
    """Every case of the rule. Returns the keys that must move."""
    _plan(app, "S1", "S2", "S3")
    _task(client, "T-NONE")                                  # moves
    _task(client, "T-BLOCKED", status="blocked")             # moves (blocked is open)
    _task(client, "T-DONE", status="done")                   # terminal: stays
    _task(client, "T-PLANNED", sprint="S2")                  # open sprint: stays
    _task(client, "T-BACKLOG", sprint="backlog")             # already in backlog
    _task(client, "T-REOPEN", sprint="S1", status="done")
    _epic(client, "E-EMPTY")                                 # no tasks = open: moves
    _epic(client, "E-CLOSED")                                # all tasks done: stays
    _task(client, "T-EC", epic_key="E-CLOSED", status="done", sprint="S2")
    _epic(client, "E-OLD", sprints=["S1"])                   # only a closed sprint
    _task(client, "T-EO", epic_key="E-OLD", sprint="S2")     # open work: moves
    _epic(client, "E-PLAN", sprints=["S2"])                  # open sprint: stays
    _call(app, "start_sprint", SLUG, "S1")
    _call(app, "close_sprint", SLUG, "S1", carry_over_to="S2")
    # Reopened inside the closed S1 (the /status route is exempt).
    r = client.post(f"{TASKS}/T-REOPEN/status", json={"status": "todo", "reopen": True})
    assert r.status_code == 200, r.get_json()
    _call(app, "cancel_sprint", SLUG, "S3")
    assert _get(client, "T-REOPEN")["sprint"] == "S1"
    return {"T-NONE", "T-BLOCKED", "T-REOPEN"}, {"E-EMPTY", "E-OLD"}


def _unscheduled(app):
    with app.app_context():
        u = app.storage.unscheduled_open(SLUG)
        keys = {app.storage.get_task(SLUG, p).key for p, _ in u.tasks}
    return keys, set(u.epics)


def test_unscheduled_open_parity(app, client, project):
    tasks, epics = _scenario(app, client)
    assert _unscheduled(app) == (tasks, epics)


def test_backfill_moves_exactly_the_unscheduled(app, client, project):
    tasks, epics = _scenario(app, client)
    before = {k: _get(client, k) for k in tasks | {"T-DONE", "T-PLANNED", "T-BACKLOG"}}
    r = client.post(BACKFILL)
    assert r.status_code == 200, r.get_json()
    assert r.get_json() == {"tasks_moved": 3, "epics_moved": 2, "has_more": False}
    for k in tasks:
        after = _get(client, k)
        assert after["sprint"] == "backlog"
        assert after["version"] == before[k]["version"] + 1
    for k in ("T-DONE", "T-PLANNED", "T-BACKLOG"):
        assert _get(client, k) == before[k]
    assert client.get(f"{EPICS}/E-EMPTY").get_json()["sprints"] == ["backlog"]
    assert sorted(client.get(f"{EPICS}/E-OLD").get_json()["sprints"]) == ["S1", "backlog"]
    assert client.get(f"{EPICS}/E-CLOSED").get_json()["sprints"] == []
    assert client.get(f"{EPICS}/E-PLAN").get_json()["sprints"] == ["S2"]
    assert _unscheduled(app) == (set(), set())
    # Idempotent.
    r = client.post(BACKFILL)
    assert r.get_json() == {"tasks_moved": 0, "epics_moved": 0, "has_more": False}


def test_backfill_history_reason(app, client, project):
    _scenario(app, client)
    client.post(BACKFILL)
    pub = _get(client, "T-REOPEN")["public_id"]
    with app.app_context():
        rows = app.storage.list_sprint_memberships(SLUG, "task", pub)
    last = rows[-1]
    assert (last.sprint_key, last.left_reason, last.to_sprint_key) == ("S1", "backfill",
                                                                        "backlog")
    # A task that had no sprint leaves nothing, so it writes no history row.
    pub = _get(client, "T-NONE")["public_id"]
    with app.app_context():
        assert app.storage.list_sprint_memberships(SLUG, "task", pub) == []


def test_backfill_writes_change_entries(client, project):
    _task(client, "T-1")
    _epic(client, "E-1")
    head = client.get(f"{API}/changes").get_json()["changes"][-1]["seq"]
    client.post(BACKFILL)
    rows = client.get(f"{API}/changes?since={head}").get_json()["changes"]
    snaps = {(c["entity_type"], c["snapshot"].get("key")): c["snapshot"] for c in rows
             if c.get("snapshot")}
    assert snaps[("task", "T-1")]["sprint"] == "backlog"
    assert snaps[("epic", "E-1")]["sprints"] == ["backlog"]


def test_backfill_is_budgeted_and_resumes(app, client, project):
    for i in range(3):
        _task(client, f"T-{i}")
    _epic(client, "E-1")
    with app.app_context():
        r1 = SB.run(app.storage, SLUG, budget=SC_.Budget(max_chunks=2))
        assert (r1.tasks_moved, r1.epics_moved, r1.has_more) == (2, 0, True)
        r2 = SB.run(app.storage, SLUG, budget=SC_.Budget(max_chunks=2))
        assert (r2.tasks_moved, r2.epics_moved, r2.has_more) == (1, 1, False)
        r3 = SB.run(app.storage, SLUG)
        assert (r3.tasks_moved, r3.epics_moved, r3.has_more) == (0, 0, False)


def test_a_task_that_changed_is_decided_again(app, client, project):
    _plan(app, "S1")
    t = _task(client, "T-1")
    _task(client, "T-2")
    with app.app_context():
        backlog = app.storage.ensure_backlog_sprint(SLUG)
        # Stale version, still unscheduled: re-read and moved.
        client.patch(f"{TASKS}/T-1", json={"title": "edited"})
        assert SB._move_task(app.storage, SLUG, t["public_id"], t["version"],
                             backlog.public_id, set()) is True
        # Scheduled meanwhile: left alone.
        t2 = _get(client, "T-2")
        client.patch(f"{TASKS}/T-2", json={"sprint": "S1"})
        assert SB._move_task(app.storage, SLUG, t2["public_id"], t2["version"],
                             backlog.public_id, set()) is False
    assert _get(client, "T-1")["sprint"] == "backlog"
    assert _get(client, "T-2")["sprint"] == "S1"


def test_enforced_needs_the_backfill(app, client, project):
    _scenario(app, client)
    r = client.patch(API, json={"sprint_policy": "enforced"})
    assert r.status_code == 409, r.get_json()
    body = r.get_json()
    assert body["code"] == "sprint_backfill_required"
    assert body["unscheduled_open_count"] == 5
    assert client.get(API).get_json()["sprint_policy"] is None
    assert client.post(BACKFILL).get_json()["has_more"] is False
    r = client.patch(API, json={"sprint_policy": "enforced"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["effective_sprint_policy"] == "enforced"
    # Re-sending it is not a switch; an unscheduled item does not refuse it.
    with app.app_context():
        app.storage.create_epic(SLUG, {"key": "E-NEW", "title": "x"})
    assert client.patch(API, json={"sprint_policy": "enforced"}).status_code == 200
    # Leaving and re-entering is a switch again.
    assert client.patch(API, json={"sprint_policy": "advisory"}).status_code == 200
    r = client.patch(API, json={"sprint_policy": "enforced"})
    assert r.status_code == 409 and r.get_json()["unscheduled_open_count"] == 1


def test_enforced_on_an_empty_project(client, project):
    r = client.patch(API, json={"sprint_policy": "enforced",
                                "sprint_enforce_after": "2027-01-15"})
    assert r.status_code == 200, r.get_json()


def test_import_cannot_switch_past_the_precondition(client, project):
    _task(client, "T-1")
    doc = client.get(f"{API}/export?format=json").get_json()
    doc["project"]["sprint_policy"] = "enforced"
    doc["tasks"] = [{"title": "imported", "status": "todo", "key": "T-IMP"}]
    r = client.post(f"{API}/import", json=doc)
    assert r.status_code == 409, r.get_json()
    assert r.get_json()["code"] == "sprint_backfill_required"
    assert client.get(API).get_json()["sprint_policy"] is None
    assert client.get(f"{TASKS}/T-IMP").status_code == 404


def _not_ready(app):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB marker readiness")
    app._dynamo_table.update_item(
        Key={"PK": K.pk(SLUG), "SK": K.project_sk()},
        UpdateExpression="REMOVE #r", ExpressionAttributeNames={"#r": EM.READY_ATTR})


def test_markers_not_ready_refuses_enforced_and_backfill(app, client, project):
    _not_ready(app)
    _task(client, "T-1")
    for r in (client.patch(API, json={"sprint_policy": "enforced"}), client.post(BACKFILL)):
        assert r.status_code == 409, r.get_json()
        assert r.get_json()["code"] == "epic_markers_not_ready"
    assert client.get(API).get_json()["sprint_policy"] is None
    assert _get(client, "T-1")["sprint"] is None
    # Other policy values do not need the markers.
    assert client.patch(API, json={"sprint_policy": "advisory"}).status_code == 200


def test_ready_flag_parity(app, client, project):
    with app.app_context():
        assert app.storage.epic_markers_ready(SLUG) is True
        from app.storage.errors import NotFound
        with pytest.raises(NotFound):
            app.storage.epic_markers_ready("no-such-project")


def test_unknown_project_404(client, project):
    assert client.post("/api/v1/projects/no-such-project/sprint-backfill").status_code == 404


# --------------------------------------------------------------------------- #
# who may run it (admin or manager, like the policy)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("who", ["grantor", "manager", "proj_admin"])
def test_admin_or_manager_runs_the_backfill(cog, who):
    c, h, api = cog
    r = c.post(f"{api}/sprint-backfill", headers=h[who])
    assert r.status_code == 200, r.get_json()


@pytest.mark.parametrize("who", ["staff", "outsider_mgr"])
def test_others_cannot_run_the_backfill(cog, who):
    c, h, api = cog
    assert c.post(f"{api}/sprint-backfill", headers=h[who]).status_code == 403
