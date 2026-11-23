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
    return keys, {k for k, _ in u.epics}


def test_unscheduled_open_parity(app, client, project):
    tasks, epics = _scenario(app, client)
    assert _unscheduled(app) == (tasks, epics)


def test_backfill_moves_exactly_the_unscheduled(app, client, project):
    tasks, epics = _scenario(app, client)
    before = {k: _get(client, k) for k in tasks | {"T-DONE", "T-PLANNED", "T-BACKLOG"}}
    r = client.post(BACKFILL)
    assert r.status_code == 200, r.get_json()
    assert r.get_json() == {"tasks_moved": 3, "epics_moved": 2, "has_more": False,
                            "untrackable": 0, "failed": []}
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
    assert r.get_json() == {"tasks_moved": 0, "epics_moved": 0, "has_more": False,
                            "untrackable": 0, "failed": []}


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
        app.storage.ensure_backlog_sprint(SLUG)
        # Stale version, still unscheduled: re-read and moved.
        client.patch(f"{TASKS}/T-1", json={"title": "edited"})
        assert SB._move_task(app.storage, SLUG, t["public_id"], t["version"], set()) is True
        # Scheduled meanwhile: left alone.
        t2 = _get(client, "T-2")
        client.patch(f"{TASKS}/T-2", json={"sprint": "S1"})
        assert SB._move_task(app.storage, SLUG, t2["public_id"], t2["version"], set()) is False
        # Deleted meanwhile: left alone.
        t3 = _task(client, "T-3")
        client.delete(f"{TASKS}/T-3")
        assert SB._move_task(app.storage, SLUG, t3["public_id"], t3["version"], set()) is False
    assert _get(client, "T-1")["sprint"] == "backlog"
    assert _get(client, "T-2")["sprint"] == "S1"


def test_task_sprint_state_parity(app, client, project):
    _plan(app, "S1")
    t = _task(client, "T-1", sprint="S1", status="blocked")
    with app.app_context():
        assert app.storage.task_sprint_state(SLUG, t["public_id"]) == ("blocked", "S1",
                                                                        t["version"])
        assert app.storage.task_sprint_state(SLUG, "0" * 8 + "-0000-4000-8000-" + "0" * 12) is None
        from app.storage.errors import NotFound
        with pytest.raises(NotFound):
            app.storage.task_sprint_state("no-such-project", t["public_id"])


class _Refusing:
    """A wrapper (never a patch of the shared backend): ``update_task`` of one
    task and ``add_epic_sprint`` of one epic refuse, as a write might."""

    def __init__(self, be, task_pubid, epic_key):
        self.be, self.task_pubid, self.epic_key = be, task_pubid, epic_key

    def update_task(self, slug, ident, *a, **kw):
        if ident == self.task_pubid:
            from app.storage.errors import InvalidInput
            raise InvalidInput("refused")
        return self.be.update_task(slug, ident, *a, **kw)

    def add_epic_sprint(self, slug, key, *a, **kw):
        if key == self.epic_key:
            from app.storage.errors import Conflict
            raise Conflict("refused")
        return self.be.add_epic_sprint(slug, key, *a, **kw)

    def __getattr__(self, name):
        return getattr(self.be, name)


def test_one_refused_item_does_not_block_the_rest(app, client, project):
    bad = _task(client, "T-BAD")
    _task(client, "T-OK")
    _epic(client, "E-BAD")
    _epic(client, "E-OK")
    with app.app_context():
        r = SB.run(_Refusing(app.storage, bad["public_id"], "E-BAD"), SLUG)
    assert (r.tasks_moved, r.epics_moved, r.has_more) == (1, 1, False)
    assert sorted(f["item"] for f in r.failed) == ["epic E-BAD", f"task {bad['public_id']}"]
    assert _get(client, "T-OK")["sprint"] == "backlog"
    assert _get(client, "T-BAD")["sprint"] is None
    # Still unscheduled, so the switch is refused.
    r = client.patch(API, json={"sprint_policy": "enforced"})
    assert r.status_code == 409 and r.get_json()["unscheduled_open_count"] == 2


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


def test_an_import_switches_only_after_its_writes(client, project):
    """The switch an import carries is applied LAST (reviewer/data/reliability
    P1): refused when the import leaves something unscheduled, reported in
    ``plan_failed`` (207); the rest of the import is kept."""
    doc = client.get(f"{API}/export?format=json").get_json()
    doc["project"]["sprint_policy"] = "enforced"
    doc["epics"] = [{"key": "E-IMP", "title": "imported epic"}]
    doc["tasks"] = [{"title": "imported", "status": "todo", "key": "T-IMP",
                     "epic_key": "E-IMP"}]
    r = client.post(f"{API}/import", json=doc)
    assert r.status_code == 207, r.get_json()
    body = r.get_json()
    assert [f["item"] for f in body["plan_failed"]] == ["project sprint_policy"]
    assert body["plan_failed"][0]["error"].startswith("sprint_backfill_required")
    assert "sprint_policy" not in body["project_settings_updated"]
    assert client.get(API).get_json()["sprint_policy"] is None
    # The task was placed (the held-back switch counts as a policy that is on).
    assert _get(client, "T-IMP")["sprint"] == "backlog"
    # Once the epic is scheduled, the same switch goes through.
    assert client.post(BACKFILL).get_json()["epics_moved"] == 1
    r = client.post(f"{API}/import", json={**doc, "epics": [], "tasks": []})
    assert r.status_code in (200, 201), r.get_json()
    assert client.get(API).get_json()["sprint_policy"] == "enforced"


def test_an_import_with_everything_scheduled_switches(client, project):
    doc = client.get(f"{API}/export?format=json").get_json()
    doc["project"]["sprint_policy"] = "enforced"
    doc["epics"] = [{"key": "E-IMP", "title": "e", "sprints": ["backlog"]}]
    doc["tasks"] = [{"title": "imported", "status": "todo", "key": "T-IMP"}]
    r = client.post(f"{API}/import", json=doc)
    assert r.status_code in (200, 201), r.get_json()
    assert client.get(API).get_json()["sprint_policy"] == "enforced"
    assert _get(client, "T-IMP")["sprint"] == "backlog"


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


def test_enforce_state_parity(app, client, project):
    with app.app_context():
        assert app.storage.sprint_enforce_state(SLUG) == (None, True)
    client.patch(API, json={"sprint_policy": "advisory"})
    with app.app_context():
        assert app.storage.sprint_enforce_state(SLUG) == ("advisory", True)
        from app.storage.errors import NotFound
        with pytest.raises(NotFound):
            app.storage.sprint_enforce_state("no-such-project")


def test_legacy_ids_are_reported_not_moved(app, client, project):
    """data P1-1: a task with a legacy non-uuid id (DynamoDB only) can carry no
    sprint: never moved, never counted against ``enforced``, reported."""
    if app._backend != "dynamodb":
        pytest.skip("only DynamoDB can hold a legacy non-uuid id")
    t = _task(client, "T-L")
    tbl = app._dynamo_table
    key = {"PK": K.pk(SLUG), "SK": K.task_sk(t["public_id"])}
    it = tbl.get_item(Key=key)["Item"]
    tbl.delete_item(Key=key)
    it.update(SK=K.task_sk("LEGACY-1"), public_id="LEGACY-1")
    for k in [k for k in it if k.startswith(("GSI2", "GSI3"))]:
        it.pop(k)
    tbl.put_item(Item=it)
    _task(client, "T-OK")
    r = client.post(BACKFILL).get_json()
    assert (r["tasks_moved"], r["untrackable"], r["failed"], r["has_more"]) == (1, 1, [], False)
    assert _get(client, "T-OK")["sprint"] == "backlog"
    assert client.patch(API, json={"sprint_policy": "enforced"}).status_code == 200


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


# --------------------------------------------------------------------------- #
# round 3 (reliability r2 P2-A, data r2 P2-B)
# --------------------------------------------------------------------------- #
class _StaleIndex:
    """A wrapper whose candidate read also returns a task the index has not
    caught up with (it is scheduled now): a DynamoDB GSI lag, made visible."""

    def __init__(self, be, stale_pubid, version):
        self.be, self.stale = be, (stale_pubid, version)

    def unscheduled_open(self, slug):
        u = self.be.unscheduled_open(slug)
        return SB.Unscheduled(tasks=[*u.tasks, self.stale], epics=u.epics)

    def __getattr__(self, name):
        return getattr(self.be, name)


def test_the_switch_confirms_index_candidates_strongly(app, client, project):
    _plan(app, "S1")
    t = _task(client, "T-1", sprint="S1")
    with app.app_context():
        be = _StaleIndex(app.storage, t["public_id"], t["version"])
        SB.check_enforce_switch(be, SLUG, {"sprint_policy": "enforced"})   # no 409
        _task(client, "T-2")
        with pytest.raises(SB.SP.SprintConflict) as exc:
            SB.check_enforce_switch(be, SLUG, {"sprint_policy": "enforced"})
    assert exc.value.details["unscheduled_open_count"] == 1


class _Failing:
    def __init__(self, exc):
        self.exc = exc

    def update_project(self, *a, **kw):
        raise self.exc


@pytest.mark.parametrize("make", ["unavailable", "gone", "driver"])
def test_a_storage_error_after_the_import_commits_is_reported(make):
    """The import's writes are committed when the held-back switch runs, so a
    503/404/500 there would invite a retry of the whole import: it is a
    ``plan_failed`` row instead (207). Only an app-authored message is echoed;
    backend text (which can name ARNs or hosts) is never (security r3 P1)."""
    from app.storage import sprint_port as SPP
    from app.storage.errors import BackendUnavailable, NotFound
    secret = "arn:aws:dynamodb:eu-west-1:000000000000:table/x host=db.internal"
    exc = {"unavailable": BackendUnavailable(secret), "gone": NotFound("Project gone."),
           "driver": RuntimeError(secret)}[make]
    prepared = SPP.Prepared(SPP.Plan(), {"project_settings_updated": []}, [], "enforced")
    out = SPP.finish({}, prepared, _Failing(exc), SLUG)
    assert [f["item"] for f in out["plan_failed"]] == ["project sprint_policy"]
    err = out["plan_failed"][0]["error"]
    assert "not the import" in err and f"/api/v1/projects/{SLUG}" in err
    assert "arn:aws" not in err and "db.internal" not in err
    if make == "gone":
        assert "Project gone." in err
    assert out["project_settings_updated"] == []


def test_task_sprint_states_parity(app, client, project):
    _plan(app, "S1")
    a = _task(client, "T-A", sprint="S1")
    b = _task(client, "T-B", status="done")
    missing = "0" * 8 + "-0000-4000-8000-" + "0" * 12
    with app.app_context():
        got = app.storage.task_sprint_states(
            SLUG, [a["public_id"], b["public_id"], missing, "NOT-A-UUID", a["public_id"]])
        assert got == {a["public_id"]: ("todo", "S1", a["version"]),
                       b["public_id"]: ("done", None, b["version"])}
        assert app.storage.task_sprint_states(SLUG, []) == {}
        from app.storage.errors import NotFound
        with pytest.raises(NotFound):
            app.storage.task_sprint_states("no-such-project", [a["public_id"]])


def test_the_switch_confirms_in_batches(app, client, project):
    """More candidates than one DynamoDB batch (100): one refused switch, an
    exact count."""
    with app.app_context():
        for i in range(105):
            app.storage.create_task(SLUG, {"key": f"T-{i}", "title": "t"})
    r = client.patch(API, json={"sprint_policy": "enforced"})
    assert r.status_code == 409 and r.get_json()["unscheduled_open_count"] == 105
