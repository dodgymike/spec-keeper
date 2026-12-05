"""6183a460: ``POST /projects/{slug}/tasks`` honours ``Idempotency-Key`` on both
backends (``TEST_BACKENDS=postgres,dynamodb``).

A create whose answer was lost is re-sent with the same key and replays the
original 201: one task, the record committed WITH it, scoped per caller.
"""
from __future__ import annotations

import pytest

from tests.test_idempotency_atomic import (  # noqa: F401  (fixture + helpers)
    _post_into_fault, _race, fault_after_commit)

BASE = "/api/v1/projects/demo"
TASKS = f"{BASE}/tasks"


def _titles(client):
    return sorted(t["title"] for t in client.get(f"{TASKS}?limit=200").get_json())


def _hdr(key):
    return {"Idempotency-Key": key}


def test_resend_replays_the_original_201_and_creates_one_task(client, project):
    first = client.post(TASKS, json={"title": "once"}, headers=_hdr("create-key-1"))
    assert first.status_code == 201
    again = client.post(TASKS, json={"title": "once"}, headers=_hdr("create-key-1"))
    assert again.status_code == 201
    assert again.get_json() == first.get_json()
    assert _titles(client) == ["once"]


def test_keyless_creates_are_unchanged(client, project):
    a = client.post(TASKS, json={"title": "same"})
    b = client.post(TASKS, json={"title": "same"})
    assert a.status_code == b.status_code == 201
    assert a.get_json()["public_id"] != b.get_json()["public_id"]
    assert _titles(client) == ["same", "same"]


def test_same_key_different_body_replays_the_first(client, project):
    first = client.post(TASKS, json={"title": "first"}, headers=_hdr("create-key-2"))
    second = client.post(TASKS, json={"title": "second"}, headers=_hdr("create-key-2"))
    assert second.status_code == 201
    assert second.get_json()["public_id"] == first.get_json()["public_id"]
    assert second.get_json()["title"] == "first"
    assert _titles(client) == ["first"]


def test_resend_of_a_create_with_a_task_key_replays_not_409(client, project):
    body = {"title": "keyed", "key": "K-1"}
    first = client.post(TASKS, json=body, headers=_hdr("create-key-3"))
    assert first.status_code == 201
    again = client.post(TASKS, json=body, headers=_hdr("create-key-3"))
    assert again.status_code == 201
    assert again.get_json()["public_id"] == first.get_json()["public_id"]
    # A different key for the same task key is still the ordinary 409.
    assert client.post(TASKS, json=body, headers=_hdr("create-key-4")).status_code == 409
    assert _titles(client) == ["keyed"]


def test_a_different_caller_does_not_replay(app, client, project):
    """The record is scoped by the verified caller (storage-level: the route
    passes ``current_identity()['sub']`` as ``idempotency_principal``)."""
    def make(principal):
        with app.app_context():
            return app.storage.create_task_idempotent(
                "demo", {"title": f"by-{principal}"}, idempotency_key="shared-key",
                idempotency_principal=principal,
                serialize=lambda t: {"public_id": t.public_id})
    a1, a2 = make("alice"), make("alice")
    b = make("bob")
    assert a1.result is not None and a1.replay_body is None
    assert a2.result is None and a2.replay_body == {"public_id": a1.result.public_id}
    assert b.result is not None and b.replay_body is None
    assert b.result.public_id != a1.result.public_id
    assert _titles(client) == ["by-alice", "by-bob"]


def test_post_commit_fault_then_retry_replays_the_same_task(
        client, project, fault_after_commit):
    hdr = _hdr("create-fault-1")
    fault_after_commit["arm"]()
    _post_into_fault(client, TASKS, json={"title": "lost"}, headers=hdr)
    assert fault_after_commit["fired"] == 1
    retry = client.post(TASKS, json={"title": "lost"}, headers=hdr)
    assert retry.status_code == 201
    listed = client.get(TASKS).get_json()
    assert [t["public_id"] for t in listed] == [retry.get_json()["public_id"]]


def test_concurrent_same_key_creates_make_exactly_one_task(app, client, project):
    n = 6

    def create(c, i):
        r = c.post(TASKS, json={"title": f"racer-{i}"}, headers=_hdr("create-race-1"))
        return r.status_code, (r.get_json() or {}).get("public_id")

    results = _race(app, n, create)
    assert [s for s, _ in results] == [201] * n, results
    assert len({pid for _, pid in results}) == 1
    assert len(client.get(TASKS).get_json()) == 1


def test_concurrent_same_key_creates_with_a_task_key_replay(app, client, project):
    n = 6

    def create(c, i):
        r = c.post(TASKS, json={"title": "t", "key": "RACE-1"},
                   headers=_hdr("create-race-2"))
        return r.status_code, (r.get_json() or {}).get("public_id")

    results = _race(app, n, create)
    assert [s for s, _ in results] == [201] * n, results
    assert len({pid for _, pid in results}) == 1
    assert len(client.get(TASKS).get_json()) == 1


def test_over_long_key_is_422_and_nothing_is_created(client, project):
    r = client.post(TASKS, json={"title": "x"}, headers=_hdr("k" * 256))
    assert r.status_code == 422
    assert client.get(TASKS).get_json() == []
    ok = client.post(TASKS, json={"title": "x"}, headers=_hdr("k" * 255))
    assert ok.status_code == 201


def test_a_replay_carries_no_advisories_and_the_stored_body_has_no_money(
        client, project, monkeypatch):
    """Non-vacuous: TaskOut has no money field yet, so swap in a gated one (as
    tests/test_idempotency_money.py does) and require the REPLAY to omit it."""
    from app.blueprints import tasks as tasks_bp
    from tests.test_idempotency_money import MONEY_KEY, _gated
    from app import schemas
    monkeypatch.setattr(tasks_bp, "TaskOut", _gated(schemas.TaskOut))
    first = client.post(TASKS, json={"title": "adv"}, headers=_hdr("create-key-5"))
    again = client.post(TASKS, json={"title": "adv"}, headers=_hdr("create-key-5"))
    assert first.status_code == again.status_code == 201
    assert "advisories" not in again.get_json()
    assert "X-Spec-Advisory" not in again.headers
    assert MONEY_KEY not in again.get_json()
    money = [n for n, f in schemas.TaskOut().fields.items() if schemas.is_money_field(f)]
    assert not [k for k in money if k in again.get_json()]


# --------------------------------------------------------------------------- #
# fix round 1 (data-reviewer / reliability / security / test-engineer)
# --------------------------------------------------------------------------- #
def _mod(app):
    import sys
    return sys.modules[type(app.storage).__module__]


def _miss_early_lookup_once(app, monkeypatch):
    """Make the FIRST idempotency lookup of the next create miss (the original
    'not yet committed' view), later lookups real. Returns the call counter."""
    calls = {"n": 0}
    if app._backend == "dynamodb":
        orig = app.storage._lookup_idem

        def lookup(*a, **kw):
            calls["n"] += 1
            return None if calls["n"] == 1 else orig(*a, **kw)

        monkeypatch.setattr(app.storage, "_lookup_idem", lookup)
    else:
        mod = _mod(app)
        orig = mod.lookup_idempotent

        def lookup(*a, **kw):
            calls["n"] += 1
            return None if calls["n"] == 1 else orig(*a, **kw)

        monkeypatch.setattr(mod, "lookup_idempotent", lookup)
    return calls


def test_early_lookup_miss_after_commit_with_a_task_key_replays_not_409(
        app, client, project, monkeypatch):
    """Fix A: the original committed after the retry's early lookup missed; the
    task-key duplicate check must re-run the lookup and replay."""
    body = {"title": "keyed", "key": "RL-1"}
    first = client.post(TASKS, json=body, headers=_hdr("rl-key"))
    assert first.status_code == 201
    calls = _miss_early_lookup_once(app, monkeypatch)
    again = client.post(TASKS, json=body, headers=_hdr("rl-key"))
    assert calls["n"] >= 2, calls
    assert again.status_code == 201, again.get_json()
    assert again.get_json()["public_id"] == first.get_json()["public_id"]
    assert _titles(client) == ["keyed"]


@pytest.mark.parametrize("variant", ["plain", "sprint", "epic"])
def test_dynamo_idem_index_cancel_replays(app, client, project, monkeypatch, variant):
    """The early lookup misses, the transaction runs and is cancelled at the
    idempotency record's index (computed from checks + sprint actions + marks):
    a 201 replay, one task."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB transaction index arithmetic")
    body = {"title": "idx"}
    if variant == "sprint":
        assert client.post(f"{BASE}/milestones", json={"key": "M1", "title": "M1"}
                           ).status_code == 201
        assert client.post(f"{BASE}/sprints", json={
            "key": "S1", "name": "S1", "milestone": "M1",
            "start_date": "2027-01-04", "end_date": "2027-01-15"}).status_code == 201
        body["sprint"] = "S1"
    if variant == "epic":
        assert client.post(f"{BASE}/epics", json={"key": "E1", "title": "E"}
                           ).status_code == 201
        body["epic_key"] = "E1"
    first = client.post(TASKS, json=body, headers=_hdr("idx-key"))
    assert first.status_code == 201, first.get_json()
    calls = _miss_early_lookup_once(app, monkeypatch)
    again = client.post(TASKS, json=body, headers=_hdr("idx-key"))
    assert calls["n"] >= 2, calls
    assert again.status_code == 201, again.get_json()
    assert again.get_json() == first.get_json()
    assert _titles(client) == ["idx"]


def test_dynamo_always_cancelled_keyed_create_is_503_and_writes_nothing(
        app, client, project, monkeypatch):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation-reason handling")
    from tests.test_idempotency_atomic import _always_cancel
    _always_cancel(app, monkeypatch, ["TransactionConflict", "None"])
    r = client.post(TASKS, json={"title": "never"}, headers=_hdr("cancel-fresh"))
    assert r.status_code == 503, r.get_json()
    monkeypatch.undo()
    assert _titles(client) == []


def _cancel_task_put_ccf(app, monkeypatch):
    mod = _mod(app)

    def cancelled(actions):
        exc = mod.Conflict("transaction condition failed")
        exc.cancellation_reasons = [{"Code": "ConditionalCheckFailed"}]
        raise exc

    monkeypatch.setattr(app.storage, "_transact_raw", cancelled)


def test_dynamo_task_put_ccf_with_a_stored_record_replays(
        app, client, project, monkeypatch):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation-reason handling")
    first = client.post(TASKS, json={"title": "own"}, headers=_hdr("ccf-key"))
    assert first.status_code == 201
    _miss_early_lookup_once(app, monkeypatch)
    _cancel_task_put_ccf(app, monkeypatch)
    again = client.post(TASKS, json={"title": "own"}, headers=_hdr("ccf-key"))
    assert again.status_code == 201, again.get_json()
    assert again.get_json() == first.get_json()
    monkeypatch.undo()
    assert _titles(client) == ["own"]


def test_dynamo_task_put_ccf_without_a_record_is_not_a_replay(
        app, client, project, monkeypatch):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation-reason handling")
    _cancel_task_put_ccf(app, monkeypatch)
    r = client.post(TASKS, json={"title": "none"}, headers=_hdr("ccf-none"))
    assert r.status_code == 409, (r.status_code, r.get_json())
    monkeypatch.undo()
    assert _titles(client) == []


def test_postgres_integrity_error_on_flush_replays_the_winner(
        app, client, project, monkeypatch):
    """A same-key create commits between the retry's task-key duplicate check
    and its flush (a thread runs it from inside ``Session.add``): the flush hits
    uq_task_project_key and the loser replays the winner's record."""
    if app._backend != "postgres":
        pytest.skip("Postgres unique-index race")
    import threading
    from sqlalchemy.orm import Session
    from app.models import Task
    state = {"armed": True, "fired": 0}
    orig = Session.add

    def add(self, instance, *a, **kw):
        if state["armed"] and isinstance(instance, Task):
            state["armed"] = False
            state["fired"] += 1

            def winner():
                with app.app_context():
                    app.storage.create_task_idempotent(
                        "demo", {"title": "winner", "key": "IE-1"},
                        idempotency_key="ie-key", idempotency_principal=None,
                        serialize=lambda t: {"public_id": t.public_id})

            t = threading.Thread(target=winner)
            t.start()
            t.join()
        return orig(self, instance, *a, **kw)

    monkeypatch.setattr(Session, "add", add)
    r = client.post(TASKS, json={"title": "loser", "key": "IE-1"},
                    headers=_hdr("ie-key"))
    assert state["fired"] == 1
    assert r.status_code == 201, r.get_json()
    monkeypatch.undo()
    listed = client.get(TASKS).get_json()
    assert [t["title"] for t in listed] == ["winner"]
    assert r.get_json()["public_id"] == listed[0]["public_id"]
    # A different idempotency key with the same task key stays the plain 409.
    other = client.post(TASKS, json={"title": "x", "key": "IE-1"},
                        headers=_hdr("ie-other"))
    assert other.status_code == 409


def test_replay_writes_no_second_change_and_does_not_sync_jira(
        app, client, project, monkeypatch):
    from app.blueprints import tasks as tasks_bp
    synced = {"n": 0}
    real = tasks_bp.sync_task_created

    def counting(slug, task):
        synced["n"] += 1
        return real(slug, task)

    monkeypatch.setattr(tasks_bp, "sync_task_created", counting)
    with app.app_context():
        before = app.storage.changes_head("demo")
    first = client.post(TASKS, json={"title": "feed"}, headers=_hdr("feed-key"))
    with app.app_context():
        mid = app.storage.changes_head("demo")
    again = client.post(TASKS, json={"title": "feed"}, headers=_hdr("feed-key"))
    with app.app_context():
        after = app.storage.changes_head("demo")
    assert first.status_code == again.status_code == 201
    assert mid == before + 1 and after == mid
    assert synced["n"] == 1


def test_enforced_policy_after_the_create_still_replays_a_sprintless_resend(
        client, project):
    """Fix B: the replay is checked before the sprint-policy 422. (A task with no
    sprint would refuse the switch to ``enforced``, so the original is placed in
    ``backlog``; the re-send omits the sprint.)"""
    first = client.post(TASKS, json={"title": "pol", "sprint": "backlog"},
                        headers=_hdr("pol-key"))
    assert first.status_code == 201, first.get_json()
    assert client.patch(BASE, json={"sprint_policy": "enforced"}).status_code == 200
    again = client.post(TASKS, json={"title": "pol"}, headers=_hdr("pol-key"))
    assert again.status_code == 201, again.get_json()
    assert again.get_json()["public_id"] == first.get_json()["public_id"]
    fresh = client.post(TASKS, json={"title": "pol"}, headers=_hdr("pol-other"))
    assert fresh.status_code == 422
    assert fresh.get_json()["code"] == "sprint_required"
    assert [t["title"] for t in client.get(TASKS).get_json()] == ["pol"]


def test_empty_idempotency_key_is_keyless(client, project):
    a = client.post(TASKS, json={"title": "e"}, headers=_hdr(""))
    b = client.post(TASKS, json={"title": "e"}, headers=_hdr(""))
    assert a.status_code == b.status_code == 201
    assert a.get_json()["public_id"] != b.get_json()["public_id"]
    assert _titles(client) == ["e", "e"]


# --------------------------------------------------------------------------- #
# route-level per-caller scope with verified identities (JWT harness)
# --------------------------------------------------------------------------- #
import time as _time
import uuid as _uuid

import jwt as _jwt

from tests.test_rates_api import _patch_jwks, rsa_key  # noqa: F401  (fixtures)
from tests.test_membership_roles import (
    AUDIENCE, G_ADMIN, G_WRITE, GRANTOR, ISSUER, KID, _BACKENDS, _build, _tok)


@pytest.fixture(params=_BACKENDS)
def japp(request):
    a = _build(request.param, enforced=False)
    yield a
    a._teardown()


def _subless(rsa_key, groups):
    now = int(_time.time())
    claims = {"iss": ISSUER, "client_id": AUDIENCE, "aud": AUDIENCE,
              "token_use": "access", "iat": now, "nbf": now - 1, "exp": now + 3600,
              "cognito:groups": list(groups)}
    t = _jwt.encode(claims, rsa_key, algorithm="RS256", headers={"kid": KID})
    return {"Authorization": f"Bearer {t}"}


def _jslug(c, rsa_key):
    slug = f"ik-{_uuid.uuid4().hex[:8]}"
    r = c.post("/api/v1/projects", json={"slug": slug, "name": "P"},
               headers=_tok(rsa_key, GRANTOR, [G_ADMIN]))
    assert r.status_code == 201, r.get_json()
    return slug


def test_two_verified_callers_with_the_same_key_get_separate_tasks(japp, rsa_key):
    c = japp.test_client()
    slug = _jslug(c, rsa_key)
    url = f"/api/v1/projects/{slug}/tasks"
    a = _tok(rsa_key, str(_uuid.uuid4()), [G_WRITE])
    b = _tok(rsa_key, str(_uuid.uuid4()), [G_WRITE])
    k = _hdr("shared-k")
    a1 = c.post(url, json={"title": "a"}, headers={**a, **k})
    b1 = c.post(url, json={"title": "b"}, headers={**b, **k})
    a2 = c.post(url, json={"title": "a"}, headers={**a, **k})
    assert (a1.status_code, b1.status_code, a2.status_code) == (201, 201, 201), (
        a1.get_json(), b1.get_json(), a2.get_json())
    assert a2.get_json()["public_id"] == a1.get_json()["public_id"]
    assert b1.get_json()["public_id"] != a1.get_json()["public_id"]
    listed = c.get(url, headers=_tok(rsa_key, GRANTOR, [G_ADMIN])).get_json()
    assert len(listed) == 2


def test_keyed_create_from_a_verified_identity_without_sub_is_401(japp, rsa_key):
    c = japp.test_client()
    slug = _jslug(c, rsa_key)
    url = f"/api/v1/projects/{slug}/tasks"
    nosub = _subless(rsa_key, [G_WRITE])
    r = c.post(url, json={"title": "x"}, headers={**nosub, **_hdr("nosub-k")})
    assert r.status_code == 401, (r.status_code, r.get_json())
    assert "no subject" in r.get_json()["message"], r.get_json()
    listed = c.get(url, headers=_tok(rsa_key, GRANTOR, [G_ADMIN])).get_json()
    assert listed == []
