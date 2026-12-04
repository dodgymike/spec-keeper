"""1eb7386d: a committed task create always answers 201, on BOTH backends,
from the create's own result.

``TasksCollection.post`` used to re-read the task after the commit with an
eventually consistent ``get_task``. On DynamoDB that read can miss the write
(404) or fail (503) although the task exists; Postgres never could — a parity
gap. The route now answers from the DTO ``create_task`` returned (plus any Jira
fields the sync recorded).
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.storage import keys as K
from app.storage.errors import BackendUnavailable, NotFound

SLUG = "demo"
PROJ = f"/api/v1/projects/{SLUG}"
BASE = f"{PROJ}/tasks"


def _ok(r, code=200):
    assert r.status_code == code, (r.status_code, r.get_json())
    return r.get_json()


def _new_client(c, name):
    return _ok(c.post("/api/v1/clients", json={"name": name, "currency": "GBP"}),
               201)["public_id"]


def _attach(c, cid):
    r = c.put(f"{PROJ}/clients/{cid}")
    assert r.status_code == 204, r.get_json()


@pytest.fixture
def shapes(client, project):
    """The create bodies whose 201 must equal a later GET, field for field."""
    a, b = _new_client(client, "A"), _new_client(client, "B")
    _attach(client, a)
    _attach(client, b)
    _ok(client.patch(PROJ, json={"client_id": a}))
    _ok(client.post(f"{PROJ}/epics", json={"key": "E", "title": "Epic"}), 201)
    _ok(client.post(f"{PROJ}/epics", json={"key": "EB", "title": "Epic B",
                                          "client_id": b}), 201)
    return [
        {"title": "plain"},
        {"title": "full", "key": "CR-1", "description": "d", "status": "in_progress",
         "priority": "P1", "component": "server", "proof_cmd": "pytest -k x",
         "section": "to_do", "position": 5.5, "tags": ["zeta", "alpha", "zeta"]},
        {"title": "under epic", "epic_key": "E"},
        {"title": "under client epic", "epic_key": "EB"},
        {"title": "own override", "client_id": b},
        {"title": "in backlog sprint", "sprint": "backlog"},
    ]


def _miss_eventual_task_reads(app, monkeypatch):
    """Make every read of a TASK item that a stale replica could serve miss.

    DynamoDB: an eventually consistent GetItem (``ConsistentRead=False``) of a
    ``TASK#`` item returns nothing, and the GSI3 key lookup (GSIs are always
    eventually consistent) finds nothing — what a read landing on a replica the
    write has not reached returns. Strong reads still see the item, as on AWS.
    Postgres has no stale read; its ``get_task`` is made to miss so the test
    proves the route does not depend on it on either backend."""
    st = app.storage
    if app._backend == "dynamodb":
        orig_get, orig_query = st._get, st._query

        def stale_get(pk, sk, **kw):
            if sk.startswith(K.task_sk("")) and not kw.get("consistent"):
                return None
            return orig_get(pk, sk, **kw)

        def stale_query(**kw):
            if kw.get("IndexName") == K.GSI3:
                return []
            return orig_query(**kw)
        monkeypatch.setitem(vars(st), "_get", stale_get)
        monkeypatch.setitem(vars(st), "_query", stale_query)
    else:
        def gone(*a, **kw):
            raise NotFound("simulated stale read")
        monkeypatch.setitem(vars(st), "get_task", gone)


def _fail_task_reads(app, monkeypatch):
    """Every read of a TASK item fails as a throttled read does (503)."""
    st = app.storage
    if app._backend == "dynamodb":
        orig_get = st._get

        def throttled(pk, sk, **kw):
            if sk.startswith(K.task_sk("")):
                raise BackendUnavailable("ProvisionedThroughputExceeded (simulated)")
            return orig_get(pk, sk, **kw)
        monkeypatch.setitem(vars(st), "_get", throttled)
    else:
        def down(*a, **kw):
            raise BackendUnavailable("simulated")
        monkeypatch.setitem(vars(st), "get_task", down)


def test_task_create_committed_read_response_equals_get(app, client, shapes):
    """The 201 body is exactly what a later GET returns, for every
    create shape (tags, epic, client overrides, sprint), on both backends."""
    for body in shapes:
        created = _ok(client.post(BASE, json=body), 201)
        assert _ok(client.get(f"{BASE}/{created['public_id']}")) == created, body


@pytest.mark.parametrize("fault", ["miss", "throttle"])
def test_task_create_committed_read_fault_still_201(app, client, shapes, monkeypatch,
                                                   fault):
    """A read after the commit that misses (eventual consistency) or fails
    (throttle) never turns the committed create into a 404/503."""
    expected = []
    with monkeypatch.context() as m:
        (_miss_eventual_task_reads if fault == "miss" else _fail_task_reads)(app, m)
        for body in shapes:
            expected.append(_ok(client.post(BASE, json=body), 201))
    for created in expected:
        assert _ok(client.get(f"{BASE}/{created['public_id']}")) == created


def test_task_create_committed_read_with_jira_sync(app, client, project, monkeypatch):
    """With Jira auto-sync on, the 201 carries what the sync recorded (key on
    success, the bounded error on failure) without a stale re-read."""
    from cryptography.fernet import Fernet

    from app.jira_client import JiraClientError

    monkeypatch.setenv("JIRA_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with patch("app.blueprints.jira_config.warm_transition_cache"):
        _ok(client.post(f"{PROJ}/jira-config", json={
            "base_url": "https://test.atlassian.net", "email": "agent@example.com",
            "api_token": "test-token-not-real", "jira_project_key": "PAR",
            "enabled": True}), 201)
    with monkeypatch.context() as m:
        _miss_eventual_task_reads(app, m)
        with patch("app.jira_sync.JiraClient.create_issue", return_value="PAR-7"):
            ok = _ok(client.post(BASE, json={"title": "synced"}), 201)
        with patch("app.jira_sync.JiraClient.create_issue",
                   side_effect=JiraClientError(503, "down", "POST", "http://x")):
            bad = _ok(client.post(BASE, json={"title": "unsynced"}), 201)
    assert (ok["jira_issue_key"], ok["jira_sync_error"]) == ("PAR-7", None)
    assert bad["jira_issue_key"] is None
    assert bad["jira_sync_error"] == "sync failed (HTTP 503)"
    # The WHOLE body, ``updated_at`` included (1e573f68: a sync does not touch
    # it on either backend).
    for created in (ok, bad):
        assert _ok(client.get(f"{BASE}/{created['public_id']}")) == created


def test_task_create_committed_read_no_read_after_commit(app, client, shapes,
                                                        monkeypatch):
    """DynamoDB: once the create's transaction has committed, ``create_task``
    reads nothing (a read there could only fail or lag a committed write). The
    effective client comes from what the create read strongly before the write,
    as Postgres resolves it inside its transaction."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres reads nothing after its commit")
    st = app.storage
    a = _ok(client.get(PROJ))["client_id"]
    b = _ok(client.get(f"{PROJ}/epics/EB"))["client_id"]
    want = {"plain": a, "under epic": a, "under client epic": b, "own override": b}
    for body in shapes:
        state = {"committed": False}
        with monkeypatch.context() as m:
            real_transact, real_get, real_query = st._transact, st._get, st._query

            def transact(puts, raw=()):
                real_transact(puts, raw)
                if puts[0][0].get("type") == "task":
                    state["committed"] = True

            def guarded(real):
                def read(*a, **kw):
                    if state["committed"]:
                        raise BackendUnavailable("read after the commit (simulated)")
                    return real(*a, **kw)
                return read
            m.setitem(vars(st), "_transact", transact)
            m.setitem(vars(st), "_get", guarded(real_get))
            m.setitem(vars(st), "_query", guarded(real_query))
            m.setattr("app.blueprints.tasks.sync_task_created", lambda slug, t: t)
            m.setattr("app.blueprints.tasks.sprint_policy.check_task",
                      lambda *a, **kw: None)
            created = _ok(client.post(BASE, json=body), 201)
        assert state["committed"], body
        if body["title"] in want:
            assert created["effective_client_id"] == want[body["title"]], body
        assert _ok(client.get(f"{BASE}/{created['public_id']}")) == created, body


@pytest.mark.parametrize("window", ["before_record", "inside_record"])
def test_task_create_committed_read_jira_record_keeps_newer_updated_at(
        app, client, project, monkeypatch, window):
    """1e573f68: a PATCH that commits after the create and before the Jira
    write-back lands keeps its newer ``updated_at`` on BOTH backends; the
    write-back changes only the two Jira fields.

    ``before_record``: the PATCH commits while Jira is being called.
    ``inside_record``: it commits inside ``record_jira_sync``, between the
    task read and the write (data-reviewer P1 on 1390e19: writing back the
    value read moved ``updated_at`` backwards on Postgres)."""
    import threading

    from cryptography.fernet import Fernet

    monkeypatch.setenv("JIRA_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with patch("app.blueprints.jira_config.warm_transition_cache"):
        _ok(client.post(f"{PROJ}/jira-config", json={
            "base_url": "https://test.atlassian.net", "email": "agent@example.com",
            "api_token": "test-token-not-real", "jira_project_key": "PAR",
            "enabled": True}), 201)
    st = app.storage
    seen = {}

    def patch_elsewhere():
        """Commit a PATCH from another thread (its own app context, so its
        own session/transaction on Postgres) and record what it stored."""
        errors = []

        def run():
            try:
                with app.app_context():
                    st.update_task(SLUG, "RACE-1", {"title": "patched"}, None)
                    seen["stored"] = st.get_task(SLUG, "RACE-1", consistent=True)
            except BaseException as exc:  # surfaced below
                errors.append(exc)
        t = threading.Thread(target=run)
        t.start()
        t.join(timeout=30)
        assert not t.is_alive() and not errors, errors

    armed = {"on": False}

    def create_issue(*a, **kw):
        if window == "before_record":
            patch_elsewhere()
        else:
            armed["on"] = True
        return "PAR-9"

    if window == "inside_record":
        # The task read each adapter's record_jira_sync makes first.
        name = "_task" if app._backend == "postgres" else "_get_task_base"
        real = getattr(st, name)

        def read_then_race(*a, **kw):
            out = real(*a, **kw)
            if armed["on"]:
                armed["on"] = False
                patch_elsewhere()
            return out
        monkeypatch.setitem(vars(st), name, read_then_race)

    with patch("app.jira_sync.JiraClient.create_issue", side_effect=create_issue):
        created = _ok(client.post(BASE, json={"title": "racy", "key": "RACE-1"}), 201)
    monkeypatch.undo()

    assert "stored" in seen, "the PATCH never ran"
    with app.app_context():
        final = st.get_task(SLUG, "RACE-1", consistent=True)
    assert final.title == "patched"
    assert final.jira_issue_key == "PAR-9"
    assert final.updated_at == seen["stored"].updated_at  # not moved back, not bumped
    assert seen["stored"].updated_at > final.created_at
    assert created["jira_issue_key"] == "PAR-9"
