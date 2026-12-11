"""SPRINT-12: the per-project ``sprint_policy`` and the ``sprint_missing``
advisory (``SPRINTS_DEEPDIVE.md`` §7.1, §7.3, §7.4; H-S6, H-S7 = A), on both
backends.

Checked: task/epic create, and PATCH of an open task/epic, that leave it
without a sprint (a closed sprint counts as none). Exempt: claim, renew,
release, complete, /status, terminal tasks, imports. The advisory is body
authoritative, mirrored by ``X-Spec-Advisory``, and logged once as
``{"sprint_advisory": "sprint_missing", ...}``.
"""
from __future__ import annotations

import json
import logging
import uuid

import pytest

from tests.test_membership_roles import (  # noqa: F401 (fixtures)
    G_ADMIN,
    G_WRITE,
    GRANTOR,
    _build,
    _patch_jwks,
    _tok,
    jwks,
    rsa_key,
)

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
TASKS = f"{API}/tasks"
EPICS = f"{API}/epics"
HEADER = "X-Spec-Advisory"


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _plan(app, *keys):
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    for k in keys:
        _call(app, "create_sprint", SLUG, {
            "key": k, "name": f"Sprint {k}", "start_date": "2027-01-04",
            "end_date": "2027-01-15", "milestone": "M1"})


def _codes(r):
    return [a["code"] for a in (r.get_json() or {}).get("advisories", [])]


def _missing(r):
    assert 200 <= r.status_code < 300, (r.status_code, r.get_json())
    return _codes(r) == ["sprint_missing"] and r.headers.get(HEADER) == "sprint_missing"


def _clean(r):
    assert 200 <= r.status_code < 300, (r.status_code, r.get_json())
    return "advisories" not in (r.get_json() or {}) and HEADER not in r.headers


@pytest.fixture
def advisory(client, project):
    r = client.patch(API, json={"sprint_policy": "advisory"})
    assert r.status_code == 200, r.get_json()


# --------------------------------------------------------------------------- #
# the project fields
# --------------------------------------------------------------------------- #
def test_policy_defaults_and_round_trip(client, project):
    p = client.get(API).get_json()
    assert p["sprint_policy"] is None and p["effective_sprint_policy"] == "off"
    assert p["sprint_enforce_after"] is None
    r = client.patch(API, json={"sprint_policy": "advisory",
                                "sprint_enforce_after": "2027-01-15"})
    assert r.status_code == 200, r.get_json()
    p = client.get(API).get_json()
    assert (p["sprint_policy"], p["effective_sprint_policy"], p["sprint_enforce_after"]) == (
        "advisory", "advisory", "2027-01-15")
    r = client.patch(API, json={"sprint_policy": None, "sprint_enforce_after": None})
    p = r.get_json()
    assert (p["sprint_policy"], p["effective_sprint_policy"], p["sprint_enforce_after"]) == (
        None, "off", None)


@pytest.mark.parametrize("bad", ["ADVISORY", "on", 1, True, "Enforced"])
def test_policy_values_refused(client, project, bad):
    r = client.patch(API, json={"sprint_policy": bad})
    assert r.status_code == 422, r.get_json()
    assert client.get(API).get_json()["sprint_policy"] is None


def test_enforce_after_must_be_a_date(client, project):
    assert client.patch(API, json={"sprint_enforce_after": "soon"}).status_code == 422


def test_policy_in_change_feed_snapshot(client, project):
    client.patch(API, json={"sprint_policy": "advisory", "sprint_enforce_after": "2027-01-15"})
    rows = client.get(f"{API}/changes").get_json()["changes"]
    snap = [c["snapshot"] for c in rows if c["entity_type"] == "project"][-1]
    assert snap["sprint_policy"] == "advisory"
    assert snap["effective_sprint_policy"] == "advisory"
    assert snap["sprint_enforce_after"] == "2027-01-15"
    assert set(snap) == set(client.get(API).get_json())


def test_server_default_applies_until_the_project_sets_one(app, client, project, monkeypatch):
    monkeypatch.setitem(app.config, "SPRINT_POLICY_DEFAULT", "advisory")
    assert client.get(API).get_json()["effective_sprint_policy"] == "advisory"
    assert _missing(client.post(TASKS, json={"title": "t"}))
    client.patch(API, json={"sprint_policy": "off"})
    assert client.get(API).get_json()["effective_sprint_policy"] == "off"
    assert _clean(client.post(TASKS, json={"title": "t2"}))


def test_boot_refuses_an_enforced_default():
    from app import create_app
    from app.config import TestConfig
    cfg = type("_C", (TestConfig,), {"SPRINT_POLICY_DEFAULT": "enforced"})
    with pytest.raises(RuntimeError, match="SPRINT_POLICY_DEFAULT"):
        create_app(cfg)


# --------------------------------------------------------------------------- #
# tasks
# --------------------------------------------------------------------------- #
def test_off_never_warns(client, project):
    assert _clean(client.post(TASKS, json={"title": "t", "key": "T-1"}))
    assert _clean(client.patch(f"{TASKS}/T-1", json={"title": "x"}))
    assert _clean(client.post(EPICS, json={"key": "E1", "title": "E"}))


def test_task_create(app, client, advisory):
    _plan(app, "S1")
    client.patch(API, json={"sprint_enforce_after": "2027-01-15"})
    r = client.post(TASKS, json={"title": "t", "key": "T-1"})
    assert _missing(r)
    (adv,) = r.get_json()["advisories"]
    assert adv["field"] == "sprint" and adv["phase"] == "advisory"
    assert adv["enforce_after"] == "2027-01-15" and "sprint" in adv["message"]
    assert _clean(client.post(TASKS, json={"title": "t", "sprint": "S1"}))
    assert _clean(client.post(TASKS, json={"title": "t", "sprint": "backlog"}))
    assert _clean(client.post(TASKS, json={"title": "t", "status": "done"}))     # terminal
    # Reads never carry it.
    assert "advisories" not in client.get(f"{TASKS}/T-1").get_json()
    assert all("advisories" not in t for t in client.get(TASKS).get_json())


def test_task_patch(app, client, advisory):
    _plan(app, "S1")
    client.post(TASKS, json={"title": "t", "key": "T-1", "sprint": "S1"})
    assert _clean(client.patch(f"{TASKS}/T-1", json={"title": "x"}))
    assert _missing(client.patch(f"{TASKS}/T-1", json={"sprint": None}))
    assert _missing(client.patch(f"{TASKS}/T-1", json={"title": "y"}))
    assert _clean(client.patch(f"{TASKS}/T-1", json={"sprint": "backlog"}))
    client.post(TASKS, json={"title": "t", "key": "T-2"})
    assert _clean(client.patch(f"{TASKS}/T-2", json={"status": "done"}))       # ends terminal


def test_lifecycle_endpoints_are_exempt(client, advisory):
    client.post(TASKS, json={"title": "t", "key": "T-1"})
    r = client.post(f"{TASKS}/claim-next", json={"agent": "a1"})
    assert r.status_code == 200 and _clean(r)
    assert _clean(client.post(f"{TASKS}/T-1/renew", json={"agent": "a1"}))
    assert _clean(client.post(f"{TASKS}/T-1/release", json={"agent": "a1"}))
    assert _clean(client.post(f"{TASKS}/T-1/status", json={"status": "blocked"}))
    assert _clean(client.post(f"{TASKS}/T-1/complete", json={}))


def test_a_closed_sprint_counts_as_none(app, client, advisory):
    _plan(app, "S1")
    client.post(TASKS, json={"title": "t", "key": "T-1", "sprint": "S1", "status": "done"})
    _call(app, "start_sprint", SLUG, "S1")
    _call(app, "close_sprint", SLUG, "S1", carry_over_to="backlog",
          confirm_cross_milestone=True)
    # Reopened in a closed sprint (the /status route itself is exempt) ...
    r = client.post(f"{TASKS}/T-1/status", json={"status": "todo", "reopen": True})
    assert r.status_code == 200 and "sprint_missing" not in _codes(r)
    assert client.get(f"{TASKS}/T-1").get_json()["sprint"] == "S1"
    # ... so its next PATCH is told to move it.
    assert _missing(client.patch(f"{TASKS}/T-1", json={"title": "x"}))
    assert _clean(client.patch(f"{TASKS}/T-1", json={"sprint": "backlog"}))


def test_import_is_exempt(client, advisory):
    doc = client.get(f"{API}/export?format=json").get_json()
    doc["tasks"] = [{"title": "imported", "status": "todo"}]
    r = client.post(f"{API}/import", json=doc)
    assert r.status_code in (200, 201), r.get_json()
    assert "sprint_missing" not in _codes(r)


def test_one_sprint_advisory_log_line(client, advisory, caplog):
    with caplog.at_level(logging.INFO):
        r = client.post(TASKS, json={"title": "t"})
    assert _missing(r)
    lines = [json.loads(rec.getMessage()) for rec in caplog.records
             if rec.getMessage().startswith("{") and "sprint_advisory" in rec.getMessage()]
    assert len(lines) == 1
    line = lines[0]
    assert line["sprint_advisory"] == "sprint_missing" and line["entity"] == "task"
    assert line["project"] == SLUG and line["entity_id"] == r.get_json()["public_id"]
    assert line["phase"] == "advisory" and "actor" in line
    # Not also counted by the generic advisory line.
    assert not [rec for rec in caplog.records if rec.name == "app.advisories"
                and '"advisory": "sprint_missing"' in rec.getMessage()]
    assert not [rec for rec in caplog.records if rec.levelno >= logging.ERROR
                and rec.name in ("app.advisories", "app.sprint_policy")]


# --------------------------------------------------------------------------- #
# epics
# --------------------------------------------------------------------------- #
def test_epic_create(app, client, advisory):
    _plan(app, "S1")
    assert _missing(client.post(EPICS, json={"key": "E1", "title": "E"}))
    assert _clean(client.post(EPICS, json={"key": "E2", "title": "E", "sprints": ["S1"]}))
    assert _clean(client.post(EPICS, json={"key": "E3", "title": "E", "sprints": ["backlog"]}))


def test_epic_patch_openness(app, client, advisory):
    _plan(app, "S1")
    client.post(EPICS, json={"key": "E1", "title": "E"})
    assert _missing(client.patch(f"{EPICS}/E1", json={"title": "no tasks: open"}))
    client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1", "status": "done"})
    assert _clean(client.patch(f"{EPICS}/E1", json={"title": "all done: not open"}))
    client.post(TASKS, json={"title": "t", "key": "T-2", "epic_key": "E1",
                             "status": "blocked"})
    assert _missing(client.patch(f"{EPICS}/E1", json={"title": "a blocked task: open"}))
    assert client.post(f"{EPICS}/E1/sprints", json={"sprint": "S1"}).status_code == 200
    assert _clean(client.patch(f"{EPICS}/E1", json={"title": "in S1"}))


def test_epic_in_only_closed_sprints_counts_as_none(app, client, advisory):
    _plan(app, "S1")
    client.post(EPICS, json={"key": "E1", "title": "E", "sprints": ["S1"]})
    _call(app, "start_sprint", SLUG, "S1")
    _call(app, "close_sprint", SLUG, "S1", carry_over_to="backlog",
          confirm_cross_milestone=True)
    assert client.get(f"{EPICS}/E1").get_json()["sprints"] == ["S1"]
    assert _missing(client.patch(f"{EPICS}/E1", json={"title": "x"}))


def test_epic_open_state_parity(app, client, project):
    """The storage fact behind the epic rule, identical on both backends."""
    client.post(EPICS, json={"key": "E1", "title": "E"})
    assert _call(app, "epic_open_state", SLUG, "E1") == "empty"
    client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1", "status": "done"})
    client.post(TASKS, json={"title": "t", "key": "T-X"})                   # another epic's
    assert _call(app, "epic_open_state", SLUG, "E1") == "closed"
    client.post(TASKS, json={"title": "t", "key": "T-2", "epic_key": "E1", "status": "deferred"})
    assert _call(app, "epic_open_state", SLUG, "E1") == "open"
    from app.storage.errors import NotFound
    with pytest.raises(NotFound):
        _call(app, "epic_open_state", SLUG, "NOPE")


def test_missing_sprint_rule_is_pure():
    from app.sprint_policy import missing_sprint
    assert missing_sprint(terminal=False, has_open_sprint=False)
    assert not missing_sprint(terminal=True, has_open_sprint=False)
    assert not missing_sprint(terminal=False, has_open_sprint=True)
    assert missing_sprint(terminal=False, has_open_sprint=False, epic_state="open")
    assert missing_sprint(terminal=False, has_open_sprint=False, epic_state="empty")
    assert not missing_sprint(terminal=False, has_open_sprint=False, epic_state="closed")


def test_emitting_from_an_unregistered_route_is_logged(app, caplog):
    from app import advisories as A
    with caplog.at_level(logging.ERROR, logger="app.advisories"):
        with app.test_request_context(f"{API}/tasks/T-1", method="DELETE"):
            from flask import request
            request.url_rule = app.url_map.bind("").match(
                f"{API}/tasks/T-1", method="DELETE", return_rule=True)[0]
            A.add("sprint_missing", field="sprint", message="m", log=False)
            assert [e["code"] for e in A.current()] == ["sprint_missing"]   # kept
    assert any("unregistered route" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------- #
# who may set the policy (admin or manager; the rest of a PATCH stays admin)
# --------------------------------------------------------------------------- #
@pytest.fixture(params=[("postgres", True), ("dynamodb", True), ("postgres", False),
                        ("dynamodb", False)], ids=lambda p: f"{p[0]}-iso{int(p[1])}")
def cog(request, rsa_key):
    import os
    backend, enforced = request.param
    if backend not in [b.strip() for b in
                       os.environ.get("TEST_BACKENDS", "postgres").split(",")]:
        pytest.skip(f"{backend} not in TEST_BACKENDS")
    app = _build(backend, enforced=enforced)
    c = app.test_client()
    h = {"grantor": _tok(rsa_key, GRANTOR, [G_ADMIN]),
         "manager": _tok(rsa_key, "manager-sub", [G_WRITE]),
         "proj_admin": _tok(rsa_key, "proj-admin-sub", [G_WRITE]),
         "staff": _tok(rsa_key, "staff-sub", [G_WRITE]),
         "outsider_mgr": _tok(rsa_key, "outsider-mgr-sub", [G_WRITE])}
    slug, other = f"sp-{uuid.uuid4().hex[:8]}", f"sp2-{uuid.uuid4().hex[:8]}"
    for s in (slug, other):
        assert c.post("/api/v1/projects", json={"slug": s, "name": "P"},
                      headers=h["grantor"]).status_code == 201
    for s, sub, role in [(slug, "manager-sub", "manager"), (slug, "proj-admin-sub", "admin"),
                         (slug, "staff-sub", "staff"), (other, "outsider-mgr-sub", "manager"),
                         (slug, "outsider-mgr-sub", "writer")]:
        r = c.post(f"/api/v1/projects/{s}/members",
                   json={"principal_sub": sub, "role": role}, headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    yield c, h, f"/api/v1/projects/{slug}"
    app._teardown()


@pytest.mark.parametrize("who", ["grantor", "manager", "proj_admin"])
def test_admin_or_manager_sets_the_policy(cog, who):
    c, h, api = cog
    r = c.patch(api, json={"sprint_policy": "advisory"}, headers=h[who])
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["effective_sprint_policy"] == "advisory"


@pytest.mark.parametrize("who", ["staff", "outsider_mgr"])
def test_others_cannot_set_the_policy(cog, who):
    c, h, api = cog
    r = c.patch(api, json={"sprint_policy": "advisory"}, headers=h[who])
    assert r.status_code == 403, r.get_json()
    assert c.get(api, headers=h["grantor"]).get_json()["sprint_policy"] is None


def test_a_manager_cannot_patch_other_project_fields(cog):
    c, h, api = cog
    for body in ({"name": "x"}, {"name": "x", "sprint_policy": "advisory"}):
        assert c.patch(api, json=body, headers=h["manager"]).status_code == 403
    assert c.get(api, headers=h["grantor"]).get_json()["sprint_policy"] is None


def test_a_manager_empty_patch_needs_admin(cog):
    c, h, api = cog
    assert c.patch(api, json={}, headers=h["manager"]).status_code == 403


@pytest.mark.parametrize("backend", ["postgres", "dynamodb"])
def test_api_keys_mode_needs_the_admin_key(backend):
    import os
    if backend not in [b.strip() for b in os.environ.get("TEST_BACKENDS", "postgres").split(",")]:
        pytest.skip(f"{backend} not in TEST_BACKENDS")
    app = _build(backend, enforced=False, cognito=False, api_keys=["k1"])
    try:
        c = app.test_client()
        h = {"Authorization": "Bearer k1"}
        assert c.post("/api/v1/projects", json={"slug": "ak", "name": "P"},
                      headers=h).status_code == 201
        assert c.patch("/api/v1/projects/ak", json={"sprint_policy": "advisory"}).status_code in (401, 403)
        r = c.patch("/api/v1/projects/ak", json={"sprint_policy": "advisory"}, headers=h)
        assert r.status_code == 200 and r.get_json()["sprint_policy"] == "advisory"
    finally:
        app._teardown()
