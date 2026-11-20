"""TIME-5 (decision H10): timers start and stop automatically, server-side,
in the SAME transaction as the status change, on BOTH backends.

* A verified HUMAN moving a task INTO ``in_progress`` (PATCH, ``/status``,
  claim-next, release with ``reset_to=in_progress``) starts that person's timer
  (``source=auto``), switching from any timer they run elsewhere.
* Leaving ``in_progress`` -- or finishing the task from any status -- by ANY
  path and ANY caller (PATCH, ``/status``, complete, release, supersede,
  delete) stops every running timer on the task.
* Agents never start timers. 12 h cap on everything that closes an entry.

The shared rules are ``app/storage/timers.py`` (``status_effect``,
``auto_starter``). Most tests stand in for the human marker by patching
``timers.auto_starter``; ``test_auto_starter_*`` and the JWT tests prove the
real marker end to end.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from flask import g

from app.storage import keys as K
from app.storage import timers as T
from app.storage.base import TIMER_MAX_RUNNERS_PER_TASK
from tests.test_timers_storage import (
    _backdate,
    _call,
    _legacy_project,
    _race,
    _running,
    _start,
    _sub,
    _task,
)

SLUG = "demo"
BASE = f"/api/v1/projects/{SLUG}/tasks"


@pytest.fixture
def human(app, project, monkeypatch):
    """Make every request's mover the verified human ``who["sub"]`` (or an
    agent, ``who["sub"] = None``), a MEMBER of the project: only a member
    gets an automatic timer (aa9c96e0)."""
    who = {"sub": _sub(), "label": "Ann"}
    _call(app, "add_member", SLUG, who["sub"], None, "staff")

    def starter():
        return None if who["sub"] is None else (who["sub"], who["label"])

    monkeypatch.setattr(T, "auto_starter", starter)
    return who


def _status(client, task, status, **headers):
    return client.post(f"{BASE}/{task}/status", json={"status": status},
                       headers=headers)


def _entries(app, task):
    return _call(app, "list_task_time_entries", SLUG, task)


def _live(app, task):
    return [e for e in _entries(app, task) if e.ended_at is None]


# --------------------------------------------------------------------------- #
# the shared decision
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("frm,to,want", [
    ("todo", "in_progress", (False, True)),
    ("blocked", "in_progress", (False, True)),
    ("in_progress", "in_progress", (False, False)),     # reclaim / no-op
    ("in_progress", "todo", (True, False)),
    ("in_progress", "blocked", (True, False)),
    ("in_progress", "done", (True, False)),
    ("todo", "done", (True, False)),                    # finishing stops
    ("todo", "superseded", (True, False)),
    ("todo", "blocked", (False, False)),                # open -> open
    ("done", "done", (False, False)),
    ("todo", None, (False, False)),                     # delete runs its own
])
def test_status_effect(frm, to, want):
    assert T.status_effect(frm, to) == want


# --------------------------------------------------------------------------- #
# start: every path into in_progress
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("path", ["patch", "status", "claim", "release"])
def test_human_move_into_in_progress_starts_their_timer(app, client, project,
                                                        human, path):
    task = _task(client)
    if path == "patch":
        r = client.patch(f"{BASE}/{task}", json={"status": "in_progress"})
    elif path == "status":
        r = _status(client, task, "in_progress")
    elif path == "claim":
        r = client.post(f"{BASE}/claim-next", json={"agent": "board"})
    else:  # BOARDUI-6 take-over: one release with reset_to=in_progress
        r = client.post(f"{BASE}/{task}/release", json={"reset_to": "in_progress"})
    assert r.status_code == 200, r.get_json()
    run = _running(app, human["sub"])
    assert run is not None and run.task_pubid == task
    assert run.source == "auto" and run.principal_label == "Ann"
    assert run.project == SLUG
    # The response shape is the task, exactly as before: no timer field.
    assert not any("timer" in k or "entry" in k for k in r.get_json())


def test_agents_never_start_timers(app, client, project, human):
    human["sub"] = None
    task = _task(client)
    assert client.post(f"{BASE}/claim-next", json={"agent": "a1"}).status_code == 200
    second = _task(client)
    assert _status(client, second, "in_progress").status_code == 200
    third = _task(client)
    assert client.post(f"{BASE}/{third}/release",
                       json={"reset_to": "in_progress"}).status_code == 200
    for t in (task, second, third):
        assert _entries(app, t) == []


def test_reclaim_and_noop_start_nothing(app, client, project, human):
    task = _task(client)
    assert _status(client, task, "in_progress").status_code == 200
    first = _running(app, human["sub"])
    # a no-op move and a PATCH of another field start nothing new
    assert _status(client, task, "in_progress").status_code == 200
    assert client.patch(f"{BASE}/{task}", json={"title": "x"}).status_code == 200
    assert [e.public_id for e in _entries(app, task)] == [first.public_id]


def test_already_timing_this_task_keeps_the_entry(app, client, project, human):
    task = _task(client)
    manual = _start(app, task, human["sub"])          # timed while still todo
    assert _status(client, task, "in_progress").status_code == 200
    assert [e.public_id for e in _entries(app, task)] == [manual.public_id]
    assert _running(app, human["sub"]).source == "manual"


def test_move_switches_from_a_timer_elsewhere(app, client, project, human):
    client.post("/api/v1/projects", json={"slug": "other", "name": "O"})
    elsewhere = _task(client, slug="other")
    old = _start(app, elsewhere, human["sub"], slug="other")
    task = _task(client)
    assert _status(client, task, "in_progress").status_code == 200
    run = _running(app, human["sub"])
    assert run.task_pubid == task
    closed = _call(app, "get_time_entry", "other", old.public_id)
    assert closed.ended_at is not None and closed.source == "manual"


def test_switch_closes_a_forgotten_timer_at_the_cap(app, client, project, human):
    a, b = _task(client), _task(client)
    old = _start(app, a, human["sub"])
    started = old.started_at - timedelta(hours=13)
    _backdate(app, SLUG, old.public_id, started)
    assert _status(client, b, "in_progress").status_code == 200
    closed = _call(app, "get_time_entry", SLUG, old.public_id)
    assert closed.source == "cap"
    assert closed.ended_at == started + timedelta(hours=T.DEFAULT_TIMER_MAX_HOURS)
    assert _running(app, human["sub"]).task_pubid == b


def test_capped_timer_on_the_same_task_is_restarted(app, client, project, human):
    task = _task(client)
    old = _start(app, task, human["sub"])
    started = old.started_at - timedelta(hours=13)
    _backdate(app, SLUG, old.public_id, started)
    assert _status(client, task, "in_progress").status_code == 200
    assert _call(app, "get_time_entry", SLUG, old.public_id).source == "cap"
    run = _running(app, human["sub"])
    assert run.public_id != old.public_id and run.source == "auto"


def test_runner_cap_skips_the_start_but_the_move_commits(app, client, project, human):
    task = _task(client)
    for _ in range(TIMER_MAX_RUNNERS_PER_TASK):
        _start(app, task, _sub())
    r = _status(client, task, "in_progress")
    assert r.status_code == 200 and r.get_json()["status"] == "in_progress"
    assert _running(app, human["sub"]) is None
    assert len(_live(app, task)) == TIMER_MAX_RUNNERS_PER_TASK


# --------------------------------------------------------------------------- #
# stop: every path out of in_progress (and every finish)
# --------------------------------------------------------------------------- #
def _two_runners(app, client, human):
    """An in_progress task timed by the human (auto) and a colleague (manual)."""
    task = _task(client)
    other = _sub()
    _start(app, task, other)
    assert _status(client, task, "in_progress").status_code == 200
    assert len(_live(app, task)) == 2
    return task, other


@pytest.mark.parametrize("path", ["patch", "status", "complete", "release",
                                  "supersede", "delete"])
@pytest.mark.parametrize("mover_is_agent", [False, True])
def test_leaving_in_progress_stops_every_timer(app, client, project, human,
                                               path, mover_is_agent):
    task, other = _two_runners(app, client, human)
    me = human["sub"]
    if mover_is_agent:
        human["sub"] = None          # an agent's move still stops everyone's
    if path == "patch":
        r = client.patch(f"{BASE}/{task}", json={"status": "blocked"})
    elif path == "status":
        r = _status(client, task, "todo")
    elif path == "complete":
        r = client.post(f"{BASE}/{task}/complete", json={})
    elif path == "release":
        r = client.post(f"{BASE}/{task}/release", json={"reset_to": "todo"})
    elif path == "supersede":
        src = _task(client)
        r = client.post(f"{BASE}/{src}/relations",
                        json={"target": task, "kind": "supersedes"})
    else:
        r = client.delete(f"{BASE}/{task}")
    assert r.status_code in (200, 201, 204), r.get_data(as_text=True)[:300]
    assert _live(app, task) == []
    assert _running(app, me) is None and _running(app, other) is None
    for e in _entries(app, task):
        assert e.ended_at >= e.started_at


def test_finishing_a_todo_task_stops_a_manual_timer(app, client, project, human):
    task, sub = _task(client), _sub()
    _start(app, task, sub)
    assert client.post(f"{BASE}/{task}/complete", json={}).status_code == 200
    assert _running(app, sub) is None


def test_open_to_open_move_leaves_a_manual_timer_running(app, client, project, human):
    task, sub = _task(client), _sub()
    run = _start(app, task, sub)
    assert _status(client, task, "blocked").status_code == 200
    assert _running(app, sub).public_id == run.public_id


def test_stop_caps_a_forgotten_timer(app, client, project, human):
    task = _task(client)
    assert _status(client, task, "in_progress").status_code == 200
    run = _running(app, human["sub"])
    started = run.started_at - timedelta(hours=20)
    _backdate(app, SLUG, run.public_id, started)
    assert _status(client, task, "blocked").status_code == 200
    closed = _call(app, "get_time_entry", SLUG, run.public_id)
    assert closed.source == "cap"
    assert closed.ended_at == started + timedelta(hours=T.DEFAULT_TIMER_MAX_HOURS)


def test_worst_case_transaction_stays_under_the_item_limit(app, client, project,
                                                           human, monkeypatch):
    """Ten runners stopped by one complete (with a commit): every one closed,
    and on DynamoDB the transaction is measured, not estimated."""
    task = _task(client)
    subs = [_sub() for _ in range(TIMER_MAX_RUNNERS_PER_TASK - 1)]
    for s in subs:
        _start(app, task, s)
    assert _status(client, task, "in_progress").status_code == 200   # the 10th
    assert len(_live(app, task)) == TIMER_MAX_RUNNERS_PER_TASK
    sizes = []
    if app._backend == "dynamodb":
        real = app.storage._transact_raw

        def measured(actions):
            sizes.append(len(actions))
            return real(actions)
        monkeypatch.setattr(app.storage, "_transact_raw", measured)
    r = client.post(f"{BASE}/{task}/complete",
                    json={"commit_sha": "a" * 40, "test_summary": "ok"})
    assert r.status_code == 200, r.get_json()
    assert _live(app, task) == []
    if app._backend == "dynamodb":
        # task + commit + event + change + interval + 10 closes + 10 sentinel
        # deletes + TRUN# = 26, far under 100.
        assert max(sizes) == 26, sizes


def test_worst_case_keyed_claim_with_switch(app, client, project, human, monkeypatch):
    """The largest START: a keyed claim (idempotency parts) whose mover is
    switching from a timer in another project."""
    client.post("/api/v1/projects", json={"slug": "other", "name": "O"})
    _start(app, _task(client, slug="other"), human["sub"], slug="other")
    task = _task(client)
    sizes = []
    if app._backend == "dynamodb":
        real = app.storage._transact_raw

        def measured(actions):
            sizes.append(len(actions))
            return real(actions)
        monkeypatch.setattr(app.storage, "_transact_raw", measured)
    r = client.post(f"{BASE}/claim-next", json={"agent": "board"},
                    headers={"Idempotency-Key": "k-" + uuid.uuid4().hex})
    assert r.status_code == 200 and r.get_json()["public_id"] == task
    assert _running(app, human["sub"]).task_pubid == task
    if app._backend == "dynamodb":
        assert max(sizes) < 100, sizes


# --------------------------------------------------------------------------- #
# atomicity, retries and races
# --------------------------------------------------------------------------- #
def test_failed_status_transaction_leaves_timers_untouched(app, client, project,
                                                           human, monkeypatch):
    """All or nothing: when the status change does not commit, neither does
    the stop (or the start)."""
    task, other = _two_runners(app, client, human)
    before = client.get(f"{BASE}/{task}").get_json()
    if app._backend == "postgres":
        import app.storage.postgres as pg

        def boom(*a, **kw):
            raise RuntimeError("crash after the timer writes")
        monkeypatch.setattr(pg, "record_change", boom)
    else:
        from app.storage.errors import Conflict

        def reject(actions):
            exc = Conflict("transaction condition failed")
            exc.cancellation_reasons = [{"Code": "ValidationError"}] + [
                {"Code": "None"}] * (len(actions) - 1)
            raise exc
        monkeypatch.setattr(app.storage, "_transact_raw", reject)
    with pytest.raises(RuntimeError) if app._backend == "postgres" else _noop():
        r = _status(client, task, "blocked")
        assert r.status_code == 503
    monkeypatch.undo()
    after = client.get(f"{BASE}/{task}").get_json()
    assert after["status"] == "in_progress" and after["version"] == before["version"]
    assert len(_live(app, task)) == 2


class _noop:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _lose_timer_index_once(app, monkeypatch, *, min_actions):
    """Cancel the next transaction of at least ``min_actions`` actions with a
    ConditionalCheckFailed at its LAST index only (a timer action: they always
    go last), as a concurrent start moving TRUN# would."""
    import app.storage.dynamo as dyn
    real = app.storage._transact_raw
    fired = []

    def lose_once(actions):
        if not fired and len(actions) >= min_actions:
            fired.append(len(actions))
            exc = dyn.Conflict("transaction condition failed")
            exc.cancellation_reasons = [{"Code": "None"}] * (len(actions) - 1) + [
                {"Code": "ConditionalCheckFailed"}]
            raise exc
        return real(actions)

    monkeypatch.setattr(app.storage, "_transact_raw", lose_once)
    monkeypatch.setattr(dyn, "_txn_backoff", lambda attempt: None)
    return fired


@pytest.mark.parametrize("path", ["status", "patch", "release", "complete",
                                  "supersede"])
@pytest.mark.parametrize("if_match", [False, True])
def test_dynamodb_lost_timer_condition_is_retried_never_412(app, client, project,
                                                           human, monkeypatch,
                                                           if_match, path):
    """A cancellation AT A TIMER INDEX (a start moved TRUN#) is not the
    caller's conflict: re-read and retry, with or without If-Match, on every
    path that stops timers; never 412, lease_not_held or already_complete."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation classification")
    task, other = _two_runners(app, client, human)
    human["sub"] = None                       # an agent moves it
    cur = client.get(f"{BASE}/{task}").get_json()
    src = _task(client) if path == "supersede" else None
    fired = _lose_timer_index_once(app, monkeypatch, min_actions=5)
    headers = {"If-Match": f'"v{cur["version"]}"'} if if_match else {}
    if path == "status":
        r = _status(client, task, "blocked", **headers)
    elif path == "patch":
        r = client.patch(f"{BASE}/{task}", json={"status": "blocked"}, headers=headers)
    elif path == "release":
        r = client.post(f"{BASE}/{task}/release", json={"reset_to": "todo"},
                        headers=headers)
    elif path == "complete":
        r = client.post(f"{BASE}/{task}/complete", json={}, headers=headers)
    else:
        r = client.post(f"{BASE}/{src}/relations",
                        json={"target": task, "kind": "supersedes"})
    assert r.status_code in (200, 201), r.get_json()
    assert fired
    after = client.get(f"{BASE}/{task}").get_json()
    assert after["version"] == cur["version"] + 1          # one bump, not two
    assert _live(app, task) == []


def test_dynamodb_human_claim_keeps_its_candidate_after_timer_losses(
        app, client, project, human, monkeypatch):
    """Reliability P2-2: timer-only cancellations on a human's claim retry the
    SAME candidate on their own budget; they never hand over the next task
    and never 503 while the candidate is winnable."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation classification")
    import app.storage.dynamo as dyn
    best = _task(client, priority="P0")
    _task(client, priority="P3")
    real = app.storage._transact_raw
    fired = []

    def lose(actions):
        # the claim transaction carries the timer start (sentinel, entry,
        # TRUN#) after update/change/event/interval
        if len(fired) < dyn._CLAIM_CANDIDATE_ATTEMPTS + 2 and len(actions) >= 6:
            fired.append(1)
            exc = dyn.Conflict("transaction condition failed")
            exc.cancellation_reasons = [{"Code": "None"}] * (len(actions) - 1) + [
                {"Code": "ConditionalCheckFailed"}]
            raise exc
        return real(actions)

    monkeypatch.setattr(app.storage, "_transact_raw", lose)
    monkeypatch.setattr(dyn, "_txn_backoff", lambda attempt: None)
    r = client.post(f"{BASE}/claim-next", json={"agent": "board"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["public_id"] == best
    assert len(fired) == dyn._CLAIM_CANDIDATE_ATTEMPTS + 2
    assert _running(app, human["sub"]).task_pubid == best


def test_dynamodb_stopper_never_closes_from_a_stale_start(app, client, project,
                                                         human, monkeypatch):
    """Reliability P2-1: an edit of a running entry's started_at landing
    between the stopper's read and its commit cancels the close (version
    guard), and the retry closes from the NEW start: capped, never an
    uncapped or negative span. Postgres gets this from the entry row lock."""
    if app._backend != "dynamodb":
        pytest.skip("the race window exists only on DynamoDB")
    import app.storage.dynamo as dyn
    task = _task(client)
    assert _status(client, task, "in_progress").status_code == 200
    run = _running(app, human["sub"])
    new_start = run.started_at - timedelta(hours=20)
    real = app.storage._transact_raw
    fired = []

    def edit_then_commit(actions):
        if not fired and len(actions) >= 5:
            fired.append(1)
            _call(app, "update_time_entry", SLUG, run.public_id,
                  {"started_at": new_start}, expected_version=run.version)
        return real(actions)

    monkeypatch.setattr(app.storage, "_transact_raw", edit_then_commit)
    monkeypatch.setattr(dyn, "_txn_backoff", lambda attempt: None)
    assert _status(client, task, "blocked").status_code == 200
    closed = _call(app, "get_time_entry", SLUG, run.public_id)
    assert fired and closed.started_at == new_start
    assert closed.source == "cap"
    assert closed.ended_at == new_start + timedelta(hours=T.DEFAULT_TIMER_MAX_HOURS)


def test_start_racing_complete_leaves_no_timer_running(app, client, project, human):
    """The TIME-3 gate's acceptance: a manual start racing complete never
    leaves a timer running on the finished task, on both backends."""
    for _ in range(4):
        task, sub = _task(client), _sub()
        assert _status(client, task, "in_progress").status_code == 200

        def go(i, task=task, sub=sub):
            if i == 0:
                return client.post(f"{BASE}/{task}/complete", json={}).status_code
            return _start(app, task, sub)

        out = _race(2, go)
        assert 200 in out, out
        assert _live(app, task) == [], out
        assert _running(app, sub) is None


def test_start_racing_supersede_leaves_no_timer_running(app, client, project, human):
    for _ in range(4):
        task, src, sub = _task(client), _task(client), _sub()
        assert _status(client, task, "in_progress").status_code == 200

        def go(i, task=task, src=src, sub=sub):
            if i == 0:
                return client.post(f"{BASE}/{src}/relations",
                                   json={"target": task, "kind": "supersedes"}
                                   ).status_code
            return _start(app, task, sub)

        out = _race(2, go)
        assert 201 in out or 200 in out, out
        assert _live(app, task) == [], out


def test_auto_start_racing_own_manual_start_leaves_one_running(app, client,
                                                               project, human):
    """H9 holds across the two start paths: a person's move into in_progress
    racing their own manual start elsewhere leaves exactly one timer."""
    for _ in range(4):
        a, b = _task(client), _task(client)

        def go(i, a=a, b=b):
            if i == 0:
                return _status(client, a, "in_progress").status_code
            return _start(app, b, human["sub"], switch=True)

        out = _race(2, go)
        assert 200 in out, out
        live = _live(app, a) + _live(app, b)
        assert len(live) == 1, (out, live)
        assert _running(app, human["sub"]).public_id == live[0].public_id


def test_non_conforming_slug_moves_without_timers(app, client, project, human):
    bad = "a#OWN#q"
    _legacy_project(app, bad)
    with app.app_context():
        t = app.storage.create_task(bad, {"title": "t"})
        app.storage.set_status(bad, t.public_id, "in_progress", None, False, None)
        app.storage.set_status(bad, t.public_id, "blocked", None, False, None)
    assert _running(app, human["sub"]) is None


# --------------------------------------------------------------------------- #
# who is human: the real marker (no patch of auto_starter)
# --------------------------------------------------------------------------- #
def _starter(app, claims=None, **cfg):
    for k, v in cfg.items():
        app.config[k] = v
    with app.test_request_context("/"):
        if claims is not None:
            g.cognito_claims = claims
        return T.auto_starter()


def test_auto_starter_needs_the_verified_human_marker_and_a_uuid_sub(app):
    old = {k: app.config.get(k) for k in ("COGNITO_ISSUER", "API_KEYS")}
    sub = str(uuid.uuid4())
    try:
        iss = {"COGNITO_ISSUER": "https://issuer.test", "API_KEYS": None}
        human_claims = {"sub": sub, "username": "ann",
                        "cognito:groups": ["spec-writers", "spec-humans"]}
        assert _starter(app, human_claims, **iss) == (sub, "ann")
        assert _starter(app, {"sub": sub, "cognito:groups": ["spec-writers"]},
                        **iss) is None                       # an agent
        assert _starter(app, None, **iss) is None             # no verified claims
        assert _starter(app, {**human_claims, "sub": "not-a-uuid"}, **iss) is None
        assert _starter(app, {**human_claims, "sub": sub.upper()}, **iss) is None
        # Static API keys carry no identity; open mode has no verified sub.
        assert _starter(app, None, COGNITO_ISSUER=None, API_KEYS=["k"]) is None
        assert _starter(app, None, COGNITO_ISSUER=None, API_KEYS=None) is None
    finally:
        app.config.update(old)
    with app.app_context():                                   # no request
        assert T.auto_starter() is None


def test_jwt_human_marker_end_to_end(monkeypatch):
    """Through the real JWT validator (Postgres app): only the spec-humans
    group starts a timer; nothing in the request body or headers can."""
    from tests import test_admin_users as tau
    from cryptography.hazmat.primitives.asymmetric import rsa
    import jwt as pyjwt
    from app import helpers

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    algo = pyjwt.algorithms.RSAAlgorithm(pyjwt.algorithms.RSAAlgorithm.SHA256)
    jwk = algo.to_jwk(key.public_key(), as_dict=True)
    jwk.update({"kid": tau.KID, "use": "sig", "alg": "RS256"})
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: {"keys": [jwk]})
    helpers._reset_jwks_cache()
    app = tau._app(COGNITO_ISSUER=tau.ISSUER, COGNITO_JWKS_URI=tau.JWKS_URI,
                   COGNITO_AUDIENCE=[tau.AUDIENCE])
    client = app.test_client()
    slug = "t5jwt" + uuid.uuid4().hex[:8]
    human_sub, agent_sub = str(uuid.uuid4()), str(uuid.uuid4())
    h = tau._auth(tau._mint(key, ["spec-admins", "spec-humans"], sub=human_sub))
    a = tau._auth(tau._mint(key, ["spec-admins"], sub=agent_sub))
    try:
        assert client.post("/api/v1/projects", json={"slug": slug, "name": "J"},
                           headers=h).status_code == 201
        base = f"/api/v1/projects/{slug}/tasks"

        def mk():
            r = client.post(base, json={"title": "t"}, headers=h)
            assert r.status_code == 201
            return r.get_json()["public_id"]

        # an agent token, dressed up as human in every way a request can be
        spoof = {**a, "X-Human": "true", "X-Principal-Sub": human_sub,
                 "X-Cognito-Groups": "spec-humans"}
        t1 = mk()
        r = client.post(f"{base}/{t1}/status",
                        json={"status": "in_progress", "human": True,
                              "principal_sub": human_sub}, headers=spoof)
        assert r.status_code in (200, 422), r.get_json()
        if r.status_code == 422:   # unknown body field refused: retry plainly
            assert client.post(f"{base}/{t1}/status", json={"status": "in_progress"},
                               headers=spoof).status_code == 200
        with app.app_context():
            assert app.storage.get_running_timer(agent_sub) is None
            assert app.storage.get_running_timer(human_sub) is None
        t2 = mk()
        assert client.post(f"{base}/{t2}/status", json={"status": "in_progress"},
                           headers=h).status_code == 200
        with app.app_context():
            run = app.storage.get_running_timer(human_sub)
            assert run is not None and run.task_pubid == t2 and run.source == "auto"
        # and the agent leaving in_progress stops the human's timer
        assert client.post(f"{base}/{t2}/status", json={"status": "blocked"},
                           headers=a).status_code == 200
        with app.app_context():
            assert app.storage.get_running_timer(human_sub) is None
    finally:
        client.delete(f"/api/v1/projects/{slug}", headers=h)
        helpers._reset_jwks_cache()


# --------------------------------------------------------------------------- #
# 03b83b3d: more running entries than the per-task cap (only an import can
# write that state; start caps at TIMER_MAX_RUNNERS_PER_TASK). Both backends
# commit the move and close every entry; DynamoDB used to answer 503.
# --------------------------------------------------------------------------- #
_OVER = TIMER_MAX_RUNNERS_PER_TASK + 3


def _overfull(app, client, human, n=_OVER, status="in_progress"):
    """A task in ``status`` with ``n`` running entries, by ``n`` people. The
    start-side cap is lifted while they start, then restored."""
    import app.services as svc
    import app.storage.dynamo as dyn
    import app.storage.postgres as pg
    me = human["sub"]
    human["sub"] = None                       # an agent moves it: no auto-timer
    task = _task(client)
    if status != "todo":
        assert _status(client, task, status).status_code == 200
    human["sub"] = me
    mods = (svc, dyn, pg)
    old = [m.TIMER_MAX_RUNNERS_PER_TASK for m in mods]
    for m in mods:
        m.TIMER_MAX_RUNNERS_PER_TASK = n + 5
    try:
        subs = [_sub() for _ in range(n)]
        for s in subs:
            _start(app, task, s)
    finally:
        for m, v in zip(mods, old):
            m.TIMER_MAX_RUNNERS_PER_TASK = v
    assert len(_live(app, task)) == n
    return task, subs


@pytest.mark.parametrize("path", ["status", "patch", "complete", "release",
                                  "supersede", "delete"])
def test_more_running_entries_than_the_cap_are_all_closed(app, client, project,
                                                          human, path):
    task, subs = _overfull(app, client, human)
    human["sub"] = None
    if path == "status":
        r = _status(client, task, "todo")
    elif path == "patch":
        r = client.patch(f"{BASE}/{task}", json={"status": "blocked"})
    elif path == "complete":
        r = client.post(f"{BASE}/{task}/complete", json={})
    elif path == "release":
        r = client.post(f"{BASE}/{task}/release", json={"reset_to": "todo"})
    elif path == "supersede":
        src = _task(client)
        r = client.post(f"{BASE}/{src}/relations",
                        json={"target": task, "kind": "supersedes"})
    else:
        r = client.delete(f"{BASE}/{task}")
    assert r.status_code in (200, 201, 204), r.get_data(as_text=True)[:300]
    assert _live(app, task) == []
    for s in subs:
        assert _running(app, s) is None       # every sentinel released too
    for e in _entries(app, task):
        assert e.ended_at is not None and e.ended_at >= e.started_at
    if app._backend == "dynamodb" and path != "delete":
        with app.app_context():
            trun = app.storage._trun_read(SLUG, task)
            runners = app.storage._trun_runners(trun, app.storage._project_item(SLUG)
                                                ["public_id"]) if trun else set()
        assert not runners


def test_overfull_complete_that_will_not_commit_closes_nothing(app, client,
                                                               project, human):
    """A completion refused by its guard (owned by someone else) is a 409 on
    both backends and leaves every entry running: DynamoDB's overflow pre-pass
    never runs for a completion that cannot commit."""
    human["sub"] = None
    task = _task(client)
    assert client.post(f"{BASE}/claim-next", json={"agent": "owner-a"}).get_json()[
        "public_id"] == task
    import app.services as svc
    import app.storage.dynamo as dyn
    import app.storage.postgres as pg
    mods = (svc, dyn, pg)
    old = [m.TIMER_MAX_RUNNERS_PER_TASK for m in mods]
    for m in mods:
        m.TIMER_MAX_RUNNERS_PER_TASK = _OVER + 5
    try:
        for _ in range(_OVER):
            _start(app, task, _sub())
    finally:
        for m, v in zip(mods, old):
            m.TIMER_MAX_RUNNERS_PER_TASK = v
    r = client.post(f"{BASE}/{task}/complete", json={"agent": "someone-else"})
    assert r.status_code == 409, r.get_json()
    assert len(_live(app, task)) == _OVER


@pytest.mark.parametrize("corrupt", ["unparseable", "missing"])
def test_dynamodb_corrupt_started_at_closes_at_now(app, client, project, human, corrupt):
    """03b83b3d: an unparseable ``started_at`` (only an import or a hand edit
    writes one) closes the entry at the stop time, never a 500."""
    if app._backend != "dynamodb":
        pytest.skip("Postgres stores started_at as a typed timestamp.")
    human["sub"] = None
    task = _task(client)
    assert _status(client, task, "in_progress").status_code == 200
    sub = _sub()
    run = _start(app, task, sub)
    with app.app_context():
        st = app.storage
        key = {"PK": K.pk(SLUG), "SK": K.time_entry_sk(run.public_id)}
        if corrupt == "missing":
            st.table.update_item(Key=key, UpdateExpression="REMOVE started_at")
        else:
            st.table.update_item(Key=key, UpdateExpression="SET started_at = :s",
                                 ExpressionAttributeValues={":s": "not-a-timestamp"})
    r = _status(client, task, "todo")
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert _running(app, sub) is None
    with app.app_context():
        it = st._get(K.pk(SLUG), K.time_entry_sk(run.public_id), consistent=True)
    assert it.get("ended_at")


def test_dynamodb_cancelled_overflow_close_is_decided_again(app, client, project,
                                                           human, monkeypatch):
    """reliability P2-3: a pre-pass close cancelled by a race is ignored and
    the re-read decides again; the move still closes every entry."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only pre-pass.")
    from app.storage.errors import Conflict
    task, subs = _overfull(app, client, human)
    human["sub"] = None
    st = app.storage
    real = st._transact_raw
    state = {"cancelled": 0}

    def first_close_cancelled(actions):
        if state["cancelled"] == 0 and len(actions) <= 2:
            state["cancelled"] += 1
            exc = Conflict("transaction condition failed")
            exc.cancellation_reasons = [{"Code": "ConditionalCheckFailed"}]
            raise exc
        return real(actions)

    monkeypatch.setattr(st, "_transact_raw", first_close_cancelled)
    assert _status(client, task, "todo").status_code == 200
    monkeypatch.undo()
    assert state["cancelled"] == 1
    assert _live(app, task) == []
    for s in subs:
        assert _running(app, s) is None
