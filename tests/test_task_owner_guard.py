"""1db68968 + 5d0a60ff: release, ``/status`` and PATCH refuse to change a task
held by ANOTHER owner (409 ``lease_not_held``), identically on both backends.

Authorised 2026-11-17: "release, /status and PATCH that change a task held by
another owner are refused (409 or 403) unless the caller is a project
admin/manager or uses the explicit Boards take-over (release with If-Match)."

"Held" (``app.storage.base.task_held_by_other``): ``owner`` is set, is not the
asserted ``agent``, and the task is not finished. Lease liveness plays no part
(as ``complete``). The asserted ``agent`` is an unauthenticated slug — an
integrity aid, not an identity boundary.

The open-mode tests use the ordinary ``client`` (auth off: nobody is an
admin). The override tests build Cognito apps with the ACCESS-4 fixtures.
"""
from __future__ import annotations

import time
import uuid

import pytest

from tests.test_unversioned_clobber import interleave  # noqa: F401 (fixture)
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

BASE = "/api/v1/projects/demo/tasks"


def _claimed(client, key="OG-1", agent="alice", **kw):
    assert client.post(BASE, json={"title": "t", "key": key}).status_code == 201
    r = client.post(f"{BASE}/claim-next", json={"agent": agent, **kw})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _ifm(task):
    return {"If-Match": f'"v{task["version"]}"'}


def _assert_refused(r, *, owner="alice"):
    assert r.status_code == 409, r.get_json()
    body = r.get_json()
    assert body["code"] == "lease_not_held"
    assert f"held by {owner!r}" in body["message"]


def _unchanged(client, before, key="OG-1"):
    now = client.get(f"{BASE}/{key}").get_json()
    assert now["version"] == before["version"]
    assert now["owner"] == before["owner"]
    assert now["status"] == before["status"]
    assert now.get("description") == before.get("description")
    return now


# --------------------------------------------------------------------------- #
# The refusal, per route (auth off: nobody is an admin or manager).
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("agent", [None, "mallory"])
def test_release_of_another_owners_task_is_409(client, project, agent):
    t = _claimed(client)
    body = {"reset_to": "todo", **({"agent": agent} if agent else {})}
    r = client.post(f"{BASE}/OG-1/release", json=body)
    _assert_refused(r)
    if agent is None:
        assert "named no agent" in r.get_json()["message"]
    _unchanged(client, t)


@pytest.mark.parametrize("status", ["done", "cancelled", "superseded", "blocked", "todo"])
def test_status_on_another_owners_task_is_409(client, project, status):
    """5d0a60ff: in particular a stranger can no longer FINISH a held task."""
    t = _claimed(client)
    r = client.post(f"{BASE}/OG-1/status", json={"status": status, "agent": "mallory"})
    _assert_refused(r)
    _unchanged(client, t)


@pytest.mark.parametrize("patch", [{"description": "x"}, {"status": "done"},
                                   {"owner": "mallory"}, {"owner": None}, {}])
def test_patch_of_another_owners_task_is_409(client, project, patch):
    t = _claimed(client)
    r = client.patch(f"{BASE}/OG-1", json={**patch, "agent": "mallory"})
    _assert_refused(r)
    _unchanged(client, t)


def test_if_match_does_not_exempt_status_or_patch(client, project):
    """Only a RELEASE with If-Match is the take-over (decision H5)."""
    t = _claimed(client)
    _assert_refused(client.post(f"{BASE}/OG-1/status", json={"status": "blocked"},
                                headers=_ifm(t)))
    _assert_refused(client.patch(f"{BASE}/OG-1", json={"description": "x"},
                                 headers=_ifm(t)))
    _unchanged(client, t)


@pytest.mark.parametrize("op", ["patch", "status", "release"])
def test_a_refusal_writes_nothing_at_all(client, project, op):
    """No change entry and no event either (data-reviewer, 55c6f11)."""
    _claimed(client)
    head = client.get("/api/v1/projects/demo/changes/head").get_json()["cursor"]
    events = len(client.get("/api/v1/projects/demo/events?limit=500").get_json())
    if op == "patch":
        r = client.patch(f"{BASE}/OG-1", json={"title": "x", "agent": "bob"})
    elif op == "status":
        r = client.post(f"{BASE}/OG-1/status", json={"status": "done", "agent": "bob"})
    else:
        r = client.post(f"{BASE}/OG-1/release", json={"agent": "bob"})
    _assert_refused(r)
    changes = client.get(f"/api/v1/projects/demo/changes?since={head}").get_json()
    assert changes["changes"] == []
    assert len(client.get("/api/v1/projects/demo/events?limit=500").get_json()) == events


def test_a_claim_landing_mid_write_is_refused_not_overwritten(app, client, project,
                                                             interleave):
    """Reliability F4: alice (the owner, asserting herself) sets a status while
    her task is released and re-claimed by bob between her read and her write.

    DynamoDB: the side write commits inside the window, her conditioned Put
    loses, the retry re-reads bob as owner -> 409, bob's claim intact.
    Postgres: the side write waits on alice's row lock, so hers commits first
    (200); the release then resets it to ``todo`` and bob claims it. Either way
    bob ends up holding it and alice never wrote over his claim."""
    _claimed(client)

    def side():
        c = app.test_client()
        assert c.post(f"{BASE}/OG-1/release",
                      json={"agent": "alice"}).status_code == 200
        return c.post(f"{BASE}/claim-next", json={"agent": "bob"}).status_code
    finish = interleave(side)
    r = client.post(f"{BASE}/OG-1/status", json={"status": "blocked", "agent": "alice"})
    assert finish() == 200
    final = client.get(f"{BASE}/OG-1").get_json()
    assert final["owner"] == "bob" and final["status"] == "in_progress"
    if app._backend == "dynamodb":
        _assert_refused(r, owner="bob")
    else:
        assert r.status_code == 200, r.get_json()


def test_a_null_typed_owner_is_unowned(app, client, project):
    """DynamoDB stores an imported ``owner`` as NULL-typed: not held, and the
    owner pin's absent-or-NULL branch lets the write through first time."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: NULL-typed attribute representation")
    from app.storage import keys as K
    body = client.post(BASE, json={"title": "t", "key": "OG-1"}).get_json()
    app._dynamo_table.update_item(
        Key={"PK": K.pk("demo"), "SK": K.task_sk(body["public_id"])},
        UpdateExpression="SET #o = :n", ExpressionAttributeNames={"#o": "owner"},
        ExpressionAttributeValues={":n": None})
    assert client.patch(f"{BASE}/OG-1", json={"title": "x"}).status_code == 200
    assert client.post(f"{BASE}/OG-1/status", json={"status": "blocked"}).status_code == 200
    r = client.post(f"{BASE}/OG-1/release", json={})
    assert r.status_code == 200 and r.get_json()["version"] == body["version"] + 3


# --------------------------------------------------------------------------- #
# The owner, an unowned task, a finished task.
# --------------------------------------------------------------------------- #
def test_the_owner_asserting_itself_may_change_and_release(client, project):
    t = _claimed(client)
    r = client.patch(f"{BASE}/OG-1", json={"description": "mine", "agent": "alice"})
    assert r.status_code == 200, r.get_json()
    assert "agent" not in r.get_json()            # not a task field
    r = client.post(f"{BASE}/OG-1/status", json={"status": "blocked", "agent": "alice"})
    assert r.status_code == 200, r.get_json()
    r = client.patch(f"{BASE}/OG-1", json={"owner": "bob", "agent": "alice"})
    assert r.status_code == 200 and r.get_json()["owner"] == "bob"   # hand-over
    _assert_refused(client.post(f"{BASE}/OG-1/release",
                                json={"reset_to": "todo", "agent": "alice"}), owner="bob")
    r = client.post(f"{BASE}/OG-1/release", json={"reset_to": "todo", "agent": "bob"})
    assert r.status_code == 200, r.get_json()
    final = r.get_json()
    assert final["owner"] is None and final["status"] == "todo"
    assert final["version"] == t["version"] + 4


def test_an_unowned_task_needs_no_assertion(client, project):
    assert client.post(BASE, json={"title": "t", "key": "OG-1"}).status_code == 201
    assert client.patch(f"{BASE}/OG-1", json={"description": "x"}).status_code == 200
    assert client.post(f"{BASE}/OG-1/status", json={"status": "blocked"}).status_code == 200
    assert client.post(f"{BASE}/OG-1/release", json={"reset_to": "todo"}).status_code == 200
    # PATCH-claiming an unowned task is still allowed (no lease, as before).
    r = client.patch(f"{BASE}/OG-1", json={"owner": "carol"})
    assert r.status_code == 200 and r.get_json()["owner"] == "carol"
    # ...and from then on it is held, lease or not.
    _assert_refused(client.post(f"{BASE}/OG-1/status", json={"status": "todo"}),
                    owner="carol")


def test_an_expired_lease_is_still_held(client, project):
    """Lease liveness plays no part, as for complete."""
    t = _claimed(client, lease_ttl=1)
    time.sleep(1.2)
    assert client.get(f"{BASE}/OG-1").get_json()["owner"] == "alice"
    _assert_refused(client.post(f"{BASE}/OG-1/release",
                                json={"reset_to": "todo", "agent": "bob"}))
    _assert_refused(client.post(f"{BASE}/OG-1/status",
                                json={"status": "done", "agent": "bob"}))
    _assert_refused(client.patch(f"{BASE}/OG-1", json={"title": "x", "agent": "bob"}))
    _unchanged(client, t)
    # The owner still may, and claim-next still reclaims an expired lease.
    r = client.post(f"{BASE}/claim-next", json={"agent": "bob"})
    assert r.status_code == 200 and r.get_json()["owner"] == "bob"


def test_a_finished_task_with_a_leftover_owner_can_be_reopened(client, project):
    """``/status done`` leaves ``owner`` behind (5d0a60ff). That leftover must
    not lock the board's reopen (``/status`` without a release, BOARDUI-6)."""
    _claimed(client)
    r = client.post(f"{BASE}/OG-1/status", json={"status": "done", "agent": "alice"})
    assert r.status_code == 200 and r.get_json()["owner"] == "alice"
    r = client.post(f"{BASE}/OG-1/status", json={"status": "todo", "agent": "mallory"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["status"] == "todo"
    # Re-opened with the owner still set: it is held again.
    _assert_refused(client.post(f"{BASE}/OG-1/status", json={"status": "blocked"}))


# --------------------------------------------------------------------------- #
# The Boards take-over: release WITH If-Match (decision H5).
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("reset_to", ["todo", "in_progress", "blocked"])
def test_release_with_if_match_takes_over_any_holder(client, project, reset_to):
    t = _claimed(client)
    r = client.post(f"{BASE}/OG-1/release", json={"reset_to": reset_to},
                    headers=_ifm(t))
    assert r.status_code == 200, r.get_json()
    out = r.get_json()
    assert out["owner"] is None and out["lease_expires_at"] is None
    assert out["status"] == reset_to and out["version"] == t["version"] + 1
    # Then the move that follows a take-over to Done (BOARDUI-6): complete.
    r = client.post(f"{BASE}/OG-1/complete", json={}, headers=_ifm(out))
    assert r.status_code == 200, r.get_json()


def test_take_over_with_a_stale_if_match_is_412_not_409(client, project):
    t = _claimed(client)
    assert client.patch(f"{BASE}/OG-1", json={"title": "x", "agent": "alice"}).status_code == 200
    r = client.post(f"{BASE}/OG-1/release", json={"reset_to": "todo"}, headers=_ifm(t))
    assert r.status_code == 412, r.get_json()
    assert client.get(f"{BASE}/OG-1").get_json()["owner"] == "alice"


def test_version_is_checked_before_ownership(client, project):
    """412 first (stale If-Match), then 409 — the order complete uses."""
    t = _claimed(client)
    stale = {"If-Match": f'"v{t["version"] - 1}"'}
    assert client.post(f"{BASE}/OG-1/status", json={"status": "blocked"},
                       headers=stale).status_code == 412
    assert client.patch(f"{BASE}/OG-1", json={"title": "y"},
                        headers=stale).status_code == 412


def test_finished_check_precedes_ownership_on_release(client, project):
    _claimed(client)
    assert client.post(f"{BASE}/OG-1/status",
                       json={"status": "done", "agent": "alice"}).status_code == 200
    r = client.post(f"{BASE}/OG-1/release", json={"reset_to": "todo", "agent": "bob"})
    assert r.status_code == 409 and r.get_json()["code"] == "already_complete"


def test_on_behalf_of_is_not_accepted_by_these_routes(client, project):
    """Only /complete has ``on_behalf_of``; here it is an unknown field (422)."""
    _claimed(client)
    body = {"on_behalf_of": "alice"}
    assert client.post(f"{BASE}/OG-1/release", json=body).status_code == 422
    assert client.post(f"{BASE}/OG-1/status",
                       json={"status": "blocked", **body}).status_code == 422
    assert client.patch(f"{BASE}/OG-1", json={"title": "x", **body}).status_code == 422


def test_refusal_bodies_are_identical_across_backends(client, project):
    """The message is built by one factory from the read; pin its exact text."""
    _claimed(client)
    r = client.post(f"{BASE}/OG-1/status", json={"status": "done", "agent": "bob"})
    assert r.get_json()["message"] == (
        "Task 'OG-1' is held by 'alice', not 'bob', so it cannot be changed. If "
        "it is your task, send 'agent' with your agent slug. If it is not, take "
        "it over first with a release that sends If-Match, or ask a project "
        "admin or manager.")
    r = client.post(f"{BASE}/OG-1/release", json={})
    assert r.get_json()["message"] == (
        "Task 'OG-1' is held by 'alice', the request named no agent, so it "
        "cannot be released. If it is your task, send 'agent' with your agent "
        "slug. If it is not, take it over deliberately: send the release with "
        "the If-Match of a read you have checked, or ask a project admin or "
        "manager.")


def test_openapi_documents_agent_and_the_409(client):
    spec = client.get("/openapi.json").get_json()
    schemas = spec["components"]["schemas"]
    for name in ("ReleaseIn", "StatusIn", "TaskPatch"):
        assert "agent" in schemas[name]["properties"], name
    paths = spec["paths"]
    item = "/api/v1/projects/{slug}/tasks/{ident}"
    assert "409" in paths[item]["patch"]["responses"]
    assert "409" in paths[item + "/status"]["post"]["responses"]
    assert "lease_not_held" in paths[item + "/release"]["post"]["responses"]["409"]["description"]


# --------------------------------------------------------------------------- #
# Who may override: Cognito mode (ACCESS-4 roles + global admin).
# --------------------------------------------------------------------------- #
@pytest.fixture(params=["postgres", "dynamodb"])
def cog(request, rsa_key):
    import os
    if request.param not in [b.strip() for b in
                             os.environ.get("TEST_BACKENDS", "postgres").split(",")]:
        pytest.skip(f"{request.param} not in TEST_BACKENDS")
    app = _build(request.param, enforced=True)
    c = app.test_client()
    h = {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN]),
        "global_admin": _tok(rsa_key, "admin-agent-sub", [G_ADMIN]),
        "manager": _tok(rsa_key, "manager-sub", [G_WRITE]),
        "proj_admin": _tok(rsa_key, "proj-admin-sub", [G_WRITE]),
        "staff": _tok(rsa_key, "staff-sub", [G_WRITE]),
        "writer": _tok(rsa_key, "writer-sub", [G_WRITE]),
        "outsider_mgr": _tok(rsa_key, "outsider-mgr-sub", [G_WRITE]),
    }
    slug = f"og-{uuid.uuid4().hex[:8]}"
    other = f"og2-{uuid.uuid4().hex[:8]}"
    for s in (slug, other):
        assert c.post("/api/v1/projects", json={"slug": s, "name": "P"},
                      headers=h["grantor"]).status_code == 201
    for s, sub, role in [(slug, "manager-sub", "manager"), (slug, "proj-admin-sub", "admin"),
                         (slug, "staff-sub", "staff"), (slug, "writer-sub", "writer"),
                         (other, "outsider-mgr-sub", "manager"),
                         (slug, "outsider-mgr-sub", "writer")]:
        r = c.post(f"/api/v1/projects/{s}/members",
                   json={"principal_sub": sub, "role": role}, headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    yield app, c, h, f"/api/v1/projects/{slug}/tasks"
    app._teardown()


def _cog_claimed(c, h, base):
    assert c.post(base, json={"title": "t", "key": "OG-1"},
                  headers=h["writer"]).status_code == 201
    r = c.post(f"{base}/claim-next", json={"agent": "alice"}, headers=h["writer"])
    assert r.status_code == 200, r.get_json()
    return r.get_json()


@pytest.mark.parametrize("who", ["global_admin", "manager", "proj_admin"])
def test_admin_or_manager_may_change_another_owners_task(cog, who):
    app, c, h, base = cog
    _cog_claimed(c, h, base)
    r = c.patch(f"{base}/OG-1", json={"priority": "P1"}, headers=h[who])
    assert r.status_code == 200, r.get_json()
    r = c.post(f"{base}/OG-1/status", json={"status": "blocked"}, headers=h[who])
    assert r.status_code == 200, r.get_json()
    r = c.post(f"{base}/OG-1/release", json={"reset_to": "todo"}, headers=h[who])
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["owner"] is None


@pytest.mark.parametrize("who", ["staff", "writer", "outsider_mgr"])
def test_writer_staff_and_another_projects_manager_are_refused(cog, who):
    """A manager of ANOTHER project is only a writer here."""
    app, c, h, base = cog
    t = _cog_claimed(c, h, base)
    _assert_refused(c.post(f"{base}/OG-1/release", json={"reset_to": "todo"},
                           headers=h[who]))
    _assert_refused(c.post(f"{base}/OG-1/status", json={"status": "done"},
                           headers=h[who]))
    _assert_refused(c.patch(f"{base}/OG-1", json={"owner": "x"}, headers=h[who]))
    assert c.get(f"{base}/OG-1", headers=h[who]).get_json()["version"] == t["version"]
    # The take-over still works for them.
    r = c.post(f"{base}/OG-1/release", json={"reset_to": "todo"},
               headers={**h[who], **_ifm(t)})
    assert r.status_code == 200, r.get_json()


def test_a_failed_membership_read_is_503_never_a_grant(cog, monkeypatch):
    """Security P2-2: the override's membership read failing must not become
    an override (nor a 409 the caller would act on): 503, nothing written."""
    from app.storage.errors import BackendUnavailable
    app, c, h, base = cog
    t = _cog_claimed(c, h, base)

    orig, calls = app.storage.get_membership, {"n": 0}

    def boom(*a, **kw):
        # The 1st read is require_project_perm's isolation check (enforced
        # here); the 2nd is the ownership override's — fail only that one.
        calls["n"] += 1
        if calls["n"] >= 2:
            raise BackendUnavailable("membership read failed")
        return orig(*a, **kw)
    monkeypatch.setattr(app.storage, "get_membership", boom)
    r = c.patch(f"{base}/OG-1", json={"title": "x"}, headers=h["manager"])
    monkeypatch.undo()
    assert r.status_code == 503, r.get_data(as_text=True)[:300]
    assert calls["n"] == 2
    assert c.get(f"{base}/OG-1", headers=h["writer"]).get_json()["version"] == t["version"]


def test_api_keys_mode_has_no_override(rsa_key):
    """A shared API key names nobody, so nobody overrides; asserting the
    owner's slug and the If-Match take-over still work."""
    import os
    backend = [b.strip() for b in os.environ.get("TEST_BACKENDS", "postgres").split(",")][0]
    app = _build(backend, enforced=False, cognito=False, api_keys=["k1"])
    try:
        c = app.test_client()
        hk = {"Authorization": "Bearer k1"}
        assert c.post("/api/v1/projects", json={"slug": "demo", "name": "D"},
                      headers=hk).status_code == 201
        assert c.post(BASE, json={"title": "t", "key": "OG-1"}, headers=hk).status_code == 201
        t = c.post(f"{BASE}/claim-next", json={"agent": "alice"}, headers=hk).get_json()
        _assert_refused(c.post(f"{BASE}/OG-1/status", json={"status": "done"}, headers=hk))
        r = c.post(f"{BASE}/OG-1/status", json={"status": "blocked", "agent": "alice"},
                   headers=hk)
        assert r.status_code == 200, r.get_json()
        r = c.post(f"{BASE}/OG-1/release", json={}, headers={**hk, **_ifm(r.get_json())})
        assert r.status_code == 200 and t["owner"] == "alice"
    finally:
        app._teardown()
