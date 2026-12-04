"""1eb7386d / 26b8439e: a committed task create always answers 201, on BOTH
backends, from the create's own result.

``TasksCollection.post`` used to re-read the task after the commit with an
eventually consistent ``get_task``. On DynamoDB that read can miss the write
(404) or fail (503) although the task exists; Postgres never could — a parity
gap. The route now answers from the DTO ``create_task`` returned (plus any Jira
fields the sync recorded), and DynamoDB's create sends a ``ClientRequestToken``
so botocore's own resend of a committed transaction is not refused by the
create's ``attribute_not_exists(PK)`` guard.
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
    for created in (ok, bad):
        got = _ok(client.get(f"{BASE}/{created['public_id']}"))
        assert (got["jira_issue_key"], got["jira_sync_error"]) == \
            (created["jira_issue_key"], created["jira_sync_error"])


def test_task_create_committed_read_effective_client_fallback(app, client, shapes,
                                                              monkeypatch):
    """DynamoDB: the effective client is read strongly after the commit; if that
    read fails, the create answers from the levels it already read rather than
    a 503 on a committed write."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres resolves the client in-transaction")
    st = app.storage

    def down(*a, **kw):
        raise BackendUnavailable("simulated")
    for body in shapes:
        with monkeypatch.context() as m:
            m.setitem(vars(st), "_effective_for", down)
            created = _ok(client.post(BASE, json=body), 201)
        assert _ok(client.get(f"{BASE}/{created['public_id']}")) == created, body


def test_task_create_committed_read_sdk_resend_is_idempotent(app, client, project,
                                                            monkeypatch):
    """26b8439e: botocore re-sends a TransactWriteItems whose response was lost
    with the SAME parameters. The create's token makes that resend succeed
    instead of tripping ``attribute_not_exists(PK)`` on its own write (409)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: ClientRequestToken")
    st = app.storage
    real = st._client.transact_write_items
    tokens = []

    def resend(**kw):
        if not any(a.get("Put", {}).get("Item", {}).get("SK", {}).get("S", "")
                   .startswith(K.task_sk("")) for a in kw["TransactItems"]):
            return real(**kw)
        tokens.append(kw.get("ClientRequestToken"))
        real(**kw)           # committed, but its response is "lost" ...
        return real(**kw)    # ... so the SDK sends the identical request again
    monkeypatch.setattr(st._client, "transact_write_items", resend)
    created = _ok(client.post(BASE, json={"title": "resent", "key": "RS-1"}), 201)
    monkeypatch.undo()
    assert len(tokens) == 1 and tokens[0], tokens
    rows = _ok(client.get(BASE))
    assert [t["public_id"] for t in rows] == [created["public_id"]]
    assert _ok(client.get(f"{BASE}/RS-1")) == created
