"""TELEM-2: agent-run v1 ingestion (``POST /projects/{slug}/agent-runs[/batch]``).

Contract: DECISIONS.md, TELEM-1. Runs on every backend in ``TEST_BACKENDS``;
the same HTTP assertions hold on Postgres and DynamoDB (backend parity).

The shared ``app``/``client`` fixtures run in auth-open local mode (owner
``local``); the writer gate and ownership tests at the bottom build a Cognito
app per backend (``tests/test_membership_roles._build``).
"""
from __future__ import annotations

import gzip
import base64
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app import helpers
from app.storage import agent_runs as AR
from app.storage import keys as K

RUNS = "/api/v1/projects/demo/agent-runs"
BATCH = RUNS + "/batch"
CLASS = "claude-opus-5-5|normal|standard|base"


def _now():
    return datetime.now(timezone.utc)


def _run(**kw):
    body = {"contract": "agent-run/1", "run_id": str(uuid.uuid4()), "seq": 10,
            "status": "running", "started_at": (_now() - timedelta(minutes=30)).isoformat(),
            "usage": {CLASS: {"input": 100, "output": 50}}}
    body.update(kw)
    return body


def _ok(resp, code):
    assert resp.status_code == code, (resp.status_code, resp.get_json())
    return resp.get_json()


def _stored(app, run_id, slug="demo"):
    with app.app_context():
        return app.storage.get_agent_run(slug, run_id)


# --------------------------------------------------------------------------- #
# Cumulative SET with a monotonic seq
# --------------------------------------------------------------------------- #
def test_create_retry_replace_and_stale(app, client, project):
    body = _run()
    assert _ok(client.post(RUNS, json=body), 201) == {
        "run_id": body["run_id"], "seq": 10, "status": "running",
        "applied": True, "prompt_stored": False}
    # Same seq again: a retry changes nothing.
    assert _ok(client.post(RUNS, json=body), 200)["applied"] is False
    # Higher seq replaces (SET, not ADD).
    body.update(seq=20, usage={CLASS: {"input": 300, "output": 70}})
    assert _ok(client.post(RUNS, json=body), 200)["applied"] is True
    # A reordered older post answers with the STORED seq and changes nothing.
    stale = dict(body, seq=15, usage={CLASS: {"input": 1}})
    out = _ok(client.post(RUNS, json=stale), 200)
    assert (out["applied"], out["seq"]) == (False, 20)
    got = _stored(app, body["run_id"])
    assert got["usage"] == {CLASS: {"input": 300, "output": 70}}
    assert got["seq"] == 20 and got["agent_sub"] == AR.LOCAL_OWNER
    assert got["source"] == "producer"


def test_terminal_post_freezes_hard(app, client, project):
    body = _run()
    _ok(client.post(RUNS, json=body), 201)
    end = _now().isoformat()
    body.update(seq=21, status="completed", ended_at=end)
    assert _ok(client.post(RUNS, json=body), 200)["status"] == "completed"
    # The retried final post whose response was lost still succeeds.
    assert _ok(client.post(RUNS, json=body), 200)["applied"] is False
    # A genuinely newer post is refused: permanent for a spool.
    later = dict(body, seq=40, status="running", ended_at=None)
    out = _ok(client.post(RUNS, json=later), 409)
    assert out["code"] == "run_frozen"
    assert _stored(app, body["run_id"])["seq"] == 21


def test_first_post_may_be_terminal(app, client, project):
    body = _run(status="aborted", ended_at=_now().isoformat())
    assert _ok(client.post(RUNS, json=body), 201)["status"] == "aborted"


def test_fixed_fields_never_change(app, client, project):
    tid = _ok(client.post("/api/v1/projects/demo/tasks", json={"title": "T"}), 201)["public_id"]
    started = _now() - timedelta(hours=1)
    body = _run(started_at=started.isoformat(), prompt={"sha256": "a" * 64, "length": 5})
    _ok(client.post(RUNS, json=body), 201)
    later = dict(body, seq=20, task_id=tid, parent_run_id=str(uuid.uuid4()),
                 chain_step="reviewer", session_ref="b" * 64,
                 started_at=(started - timedelta(hours=2)).isoformat(),
                 prompt={"sha256": "c" * 64, "length": 9})
    assert _ok(client.post(RUNS, json=later), 200)["applied"] is True
    got = _stored(app, body["run_id"])
    assert got["task_id"] is None and got["parent_run_id"] is None
    assert got["chain_step"] is None and got["session_ref"] is None
    assert got["task_missing"] is False and got["parent_missing"] is False
    assert got["prompt"] == {"sha256": "a" * 64, "length": 5}
    assert abs((got["started_at"] - started).total_seconds()) < 1
    assert got["seq"] == 20


def test_task_and_parent_resolved_in_this_project_only(app, client, project):
    tid = _ok(client.post("/api/v1/projects/demo/tasks", json={"title": "T"}), 201)["public_id"]
    _ok(client.post("/api/v1/projects", json={"slug": "other", "name": "O"}), 201)
    other_tid = _ok(client.post("/api/v1/projects/other/tasks", json={"title": "X"}),
                    201)["public_id"]
    parent = _run()
    _ok(client.post(RUNS, json=parent), 201)
    other_parent = _run()
    _ok(client.post("/api/v1/projects/other/agent-runs", json=other_parent), 201)

    cases = [
        (dict(task_id=tid), False, False),
        (dict(task_id=str(uuid.uuid4())), True, False),
        (dict(task_id=other_tid), True, False),
        (dict(parent_run_id=parent["run_id"]), False, False),
        (dict(parent_run_id=other_parent["run_id"]), False, True),
        (dict(parent_run_id=str(uuid.uuid4())), False, True),
    ]
    for kw, task_missing, parent_missing in cases:
        body = _run(**kw)
        out = _ok(client.post(RUNS, json=body), 201)
        assert set(out) == {"run_id", "seq", "status", "applied", "prompt_stored"}
        got = _stored(app, body["run_id"])
        assert (got["task_missing"], got["parent_missing"]) == (task_missing, parent_missing), kw


def test_same_run_id_in_two_projects_is_two_runs(app, client, project):
    _ok(client.post("/api/v1/projects", json={"slug": "other", "name": "O"}), 201)
    body = _run()
    _ok(client.post(RUNS, json=body), 201)
    _ok(client.post("/api/v1/projects/other/agent-runs", json=dict(body, seq=99)), 201)
    assert _stored(app, body["run_id"])["seq"] == 10
    assert _stored(app, body["run_id"], "other")["seq"] == 99


def test_unknown_project_is_404(client):
    assert client.post("/api/v1/projects/nope/agent-runs", json=_run()).status_code == 404


# --------------------------------------------------------------------------- #
# Clamps (shared code, so both backends store the same record)
# --------------------------------------------------------------------------- #
def test_clamps(app, client, project):
    now = _now()
    body = _run(started_at=(now - timedelta(hours=1)).isoformat(),
                wall_seconds=99_999, active_seconds=99_999, human_wait_seconds=10,
                last_activity_at=(now + timedelta(days=2)).isoformat())
    _ok(client.post(RUNS, json=body), 201)
    got = _stored(app, body["run_id"])
    assert 3590 <= got["wall_seconds"] <= 3700
    assert got["active_seconds"] == got["wall_seconds"]
    assert got["human_wait_seconds"] == 10
    assert got["last_activity_at"] <= now + timedelta(seconds=125)

    future = _run(started_at=(now + timedelta(hours=3)).isoformat(), wall_seconds=50)
    _ok(client.post(RUNS, json=future), 201)
    got = _stored(app, future["run_id"])
    assert got["started_at"] <= now + timedelta(seconds=125)
    assert got["wall_seconds"] == 0  # the bound is floored at 0

    ancient = _run(started_at="2020-01-01T00:00:00+00:00")
    _ok(client.post(RUNS, json=ancient), 201)
    got = _stored(app, ancient["run_id"])
    assert got["started_at"] >= now - timedelta(hours=AR.RUN_MAX_HOURS, seconds=5)

    early_end = _run(status="completed", started_at=(now - timedelta(minutes=5)).isoformat(),
                     ended_at=(now - timedelta(hours=5)).isoformat())
    _ok(client.post(RUNS, json=early_end), 201)
    got = _stored(app, early_end["run_id"])
    assert got["ended_at"] == got["started_at"]


# --------------------------------------------------------------------------- #
# Validation: every refusal is a 422 with nothing stored
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("kw", [
    {"run_id": str(uuid.uuid4()).upper()},
    {"task_id": "98603ad7"},
    {"contract": "agent-run/2"},
    {"seq": -1},
    {"seq": 1.5},
    {"seq": True},
    {"surprise": 1},
    {"status": "finished"},
    {"status": "completed"},                                   # no ended_at
    {"events": [{"event": "completed", "at": "2026-11-21T00:00:00+00:00", "event_id": "e1"}]},
    {"status": "released", "ended_at": "2026-11-21T00:00:00+00:00",
     "events": [{"event": "completed", "at": "2026-11-21T00:00:00+00:00", "event_id": "e1"}]},
    {"usage": {"claude-opus-5-5": {"input": 1}}},              # not a price class
    {"usage": {CLASS: {"input": -5}}},
    {"usage": {CLASS: {"input": 10 ** 13}}},
    {"usage": {CLASS: {"surprise": 1}}},
    {"usage": {f"m{i}|normal|standard|base": {"input": 1} for i in range(33)}},
    {"agent_label": "rm -rf /"},
    {"errors": {"tool_errors": {"Bash; ls": 1}}},
    {"human": {"prompt_ids": ["a"], "correction_prompt_ids": ["b"]}},
    {"prompt": {"body_gz_b64": "not base64 !"}},
    {"prompt": {"body_gz_b64": "A" * 24_577}},
    {"started_at": "2026-11-21T00:00:00"},                     # naive
])
def test_invalid_posts_are_422(app, client, project, kw):
    body = _run(**kw)
    resp = client.post(RUNS, json=body)
    assert resp.status_code == 422, (kw, resp.get_json())
    if isinstance(body.get("run_id"), str):
        try:
            assert _stored(app, body["run_id"].lower()) is None
        except ValueError:
            pass


def test_prompt_body_is_accepted_and_discarded(app, client, project):
    blob = base64.urlsafe_b64encode(gzip.compress(b"hello prompt")).decode()
    body = _run(prompt={"sha256": "d" * 64, "length": 12, "redactions": 0, "body_gz_b64": blob})
    assert _ok(client.post(RUNS, json=body), 201)["prompt_stored"] is False
    assert _stored(app, body["run_id"])["prompt"] == {"sha256": "d" * 64, "length": 12,
                                                     "redactions": 0}


def test_body_over_64k_is_413(client, project):
    body = _run(events=[{"event": "started", "at": _now().isoformat(),
                         "event_id": "x" * 64}] * 64)
    body["agent_label"] = "a"
    body["pad"] = "x" * 70_000
    assert client.post(RUNS, json=body).status_code == 413


def test_idempotency_key_is_ignored_and_no_event_emitted(app, client, project):
    before = client.get("/api/v1/projects/demo/events").get_json()
    body = _run()
    h = {"Idempotency-Key": "k1"}
    _ok(client.post(RUNS, json=body, headers=h), 201)
    # Same key, different body: NOT a replay, a real (newer) write.
    assert _ok(client.post(RUNS, json=dict(body, seq=11), headers=h), 200)["applied"] is True
    after = client.get("/api/v1/projects/demo/events").get_json()
    assert len(after) == len(before)


# --------------------------------------------------------------------------- #
# Batch
# --------------------------------------------------------------------------- #
def test_batch_per_run_outcomes_in_order(app, client, project):
    a, b = _run(), _run()
    big = _run(agent_label="a")
    big["events"] = [{"event": "started", "at": _now().isoformat(), "event_id": "x" * 64}] * 64
    big["human"] = {"prompt_ids": ["p" * 64] * 200}
    big["errors"] = {"tool_errors": {f"t{i}" + "x" * 60: 1 for i in range(64)}}
    big["usage"] = {f"{'m' * 90}{i}|normal|standard|base": {"input": 10 ** 12} for i in range(32)}
    frozen = _run(status="completed", ended_at=_now().isoformat())
    _ok(client.post(RUNS, json=frozen), 201)
    runs = [a, dict(a), dict(b, seq=-1), big, b, dict(frozen, seq=99, status="running",
                                                          ended_at=None)]
    out = _ok(client.post(BATCH, json={"runs": runs}), 200)["results"]
    codes = [(r["index"], r["status_code"]) for r in out]
    assert codes[0] == (0, 201) and codes[1] == (1, 200) and codes[2] == (2, 422)
    assert out[1]["applied"] is False
    assert out[2]["code"] == "invalid" and "errors" in out[2]
    assert out[3]["status_code"] in (201, 413)
    assert codes[4] == (4, 201)
    assert out[5]["status_code"] == 409 and out[5]["code"] == "run_frozen"
    assert "usage" not in str(out)


def test_batch_envelope_limits(client, project):
    assert client.post(BATCH, json={"runs": []}).status_code == 422
    assert client.post(BATCH, json={"runs": [_run() for _ in range(26)]}).status_code == 422
    assert client.post(BATCH, json={"runs": [_run()], "x": 1}).status_code == 422


def test_batch_stops_at_first_fault(app, client, project, monkeypatch):
    from app.storage.errors import BackendUnavailable
    real = app.storage.upsert_agent_run
    calls = {"n": 0}

    def flaky(scope, record, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise BackendUnavailable("boom")
        return real(scope, record, **kw)

    # Patch the bound method on THIS app's storage only (per-app object).
    monkeypatch.setattr(app.storage, "upsert_agent_run", flaky)
    out = _ok(client.post(BATCH, json={"runs": [_run(), _run(), _run()]}), 200)["results"]
    assert [r["status_code"] for r in out] == [201, 503, 503]
    assert [r.get("code") for r in out[1:]] == ["backend_unavailable", "not_attempted"]

    calls["n"] = 1  # the next call (the first run) faults
    resp = client.post(BATCH, json={"runs": [_run()]})
    assert resp.status_code == 503


# --------------------------------------------------------------------------- #
# Soft reap: a reaped run is reopened by a higher-seq owner post
# --------------------------------------------------------------------------- #
def _force_reaped(app, run_id, slug="demo"):
    """Stand-in for the TELEM-3 reaper's close (aborted, source=reaped)."""
    if app._backend == "postgres":
        from app.extensions import db
        with app.app_context():
            db.session.execute(sa.text(
                "UPDATE agent_runs SET status='aborted', source='reaped' WHERE run_id=:r"),
                {"r": run_id})
            db.session.commit()
        return
    t = app._dynamo_table
    t.update_item(Key={"PK": K.pk(slug), "SK": K.run_sk(run_id)},
                  UpdateExpression="SET #s = :a, #src = :r",
                  ExpressionAttributeNames={"#s": "status", "#src": "source"},
                  ExpressionAttributeValues={":a": "aborted", ":r": "reaped"})
    t.update_item(Key={"PK": K.pk(slug), "SK": K.run_index_sk(run_id)},
                  UpdateExpression="REMOVE GSI2PK, GSI2SK")


def _open_marker(app, run_id, slug="demo"):
    if app._backend != "dynamodb":
        return None
    it = app._dynamo_table.get_item(
        Key={"PK": K.pk(slug), "SK": K.run_index_sk(run_id)}, ConsistentRead=True)["Item"]
    return "GSI2PK" in it


def test_reaped_run_is_reopened_by_a_higher_seq(app, client, project):
    body = _run()
    _ok(client.post(RUNS, json=body), 201)
    assert _open_marker(app, body["run_id"]) in (None, True)
    _force_reaped(app, body["run_id"])
    assert _open_marker(app, body["run_id"]) in (None, False)
    # An equal seq is still a retry.
    assert _ok(client.post(RUNS, json=body), 200)["applied"] is False
    out = _ok(client.post(RUNS, json=dict(body, seq=11)), 200)
    assert (out["applied"], out["status"]) == (True, "running")
    got = _stored(app, body["run_id"])
    assert got["source"] == "producer" and got["status"] == "running"
    assert _open_marker(app, body["run_id"]) in (None, True)
    # Closed by its producer now: hard frozen.
    _ok(client.post(RUNS, json=dict(body, seq=12, status="completed",
                                    ended_at=_now().isoformat())), 200)
    assert _open_marker(app, body["run_id"]) in (None, False)
    assert client.post(RUNS, json=dict(body, seq=13)).status_code == 409


def test_terminal_post_on_a_reaped_run_applies(app, client, project):
    body = _run()
    _ok(client.post(RUNS, json=body), 201)
    _force_reaped(app, body["run_id"])
    out = _ok(client.post(RUNS, json=dict(body, seq=30, status="released",
                                          ended_at=_now().isoformat())), 200)
    assert (out["applied"], out["status"]) == (True, "released")
    assert _stored(app, body["run_id"])["source"] == "producer"


def test_pointer_item_carries_the_index_keys_dynamodb(app, client, project):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB key layout")
    tid = _ok(client.post("/api/v1/projects/demo/tasks", json={"title": "T"}), 201)["public_id"]
    body = _run(task_id=tid)
    _ok(client.post(RUNS, json=body), 201)
    t = app._dynamo_table
    run = t.get_item(Key={"PK": K.pk("demo"), "SK": K.run_sk(body["run_id"])})["Item"]
    assert not any(k.startswith("GSI") for k in run)
    ptr = t.get_item(Key={"PK": K.pk("demo"), "SK": K.run_index_sk(body["run_id"])})["Item"]
    assert ptr["GSI1PK"] == f"P#demo#RUNTASK#{tid}"
    assert ptr["GSI4PK"] == "P#demo#FEED#RUN"
    assert ptr["GSI1SK"] == ptr["GSI4SK"] and ptr["GSI1SK"].endswith(body["run_id"])
    assert ptr["GSI2PK"] == "P#demo#RUNOPEN"
    unattributed = _run(status="completed", ended_at=_now().isoformat())
    _ok(client.post(RUNS, json=unattributed), 201)
    ptr = t.get_item(Key={"PK": K.pk("demo"), "SK": K.run_index_sk(unattributed["run_id"])})["Item"]
    assert ptr["GSI1PK"] == "P#demo#RUNTASK#none" and "GSI2PK" not in ptr


def _run_items(app, slug="demo"):
    """DynamoDB: the RUN#/RUNIDX# items of ``slug`` and its RUNOPEN partition."""
    from boto3.dynamodb.conditions import Key
    t = app._dynamo_table
    base = t.query(KeyConditionExpression=Key("PK").eq(K.pk(slug)),
                   ConsistentRead=True)["Items"]
    runs = sorted(it["SK"] for it in base
                  if it["SK"].startswith(("RUN#", "RUNIDX#")))
    open_ = t.query(IndexName=K.GSI2, KeyConditionExpression=Key("GSI2PK").eq(
        K.gsi2_open_runs_pk(slug)))["Items"]
    return runs, open_


def test_project_delete_erases_runs(app, client, project):
    """45429d8a (human decision 2026-11-21): a project's runs are deleted with
    it on both backends -- open and closed, task-bound and unattributed, and on
    DynamoDB the RUN#/RUNIDX# items and the GSI2 open-run marker -- and a
    re-created slug starts with none of them."""
    tid = _ok(client.post("/api/v1/projects/demo/tasks", json={"title": "T"}), 201)["public_id"]
    open_run = _run(task_id=tid)
    closed = _run(status="completed", ended_at=_now().isoformat())
    for body in (open_run, closed):
        _ok(client.post(RUNS, json=body), 201)
    if app._backend == "dynamodb":
        runs, marked = _run_items(app)
        assert len(runs) == 4 and len(marked) == 1
    assert client.delete("/api/v1/projects/demo").status_code in (200, 204)
    _ok(client.post("/api/v1/projects", json={"slug": "demo", "name": "Again"}), 201)
    for body in (open_run, closed):
        assert _stored(app, body["run_id"]) is None
    if app._backend == "dynamodb":
        assert _run_items(app) == ([], [])
    else:
        from app.extensions import db
        with app.app_context():
            assert db.session.execute(sa.text("SELECT count(*) FROM agent_runs")).scalar() == 0
            db.session.rollback()
    with app.app_context():  # nothing left for the reaper to find
        assert app.storage.reap_agent_runs("demo", cutoff=_now() + timedelta(days=1)) == 0
    # The same run id starts again from scratch, a closed one included.
    assert _ok(client.post(RUNS, json=dict(open_run, seq=1, task_id=None)), 201)["seq"] == 1
    assert _ok(client.post(RUNS, json=dict(closed, seq=1)), 201)["status"] == "completed"


def test_runs_never_gate_a_project_delete(app, client, project):
    """45429d8a: runs are not money (cost is computed at read time), so unlike
    audit entries (c3cd9384) they never refuse a delete: the storage call with
    ``allow_audit_erasure=False`` (what a caller without billing gets) deletes
    a project that has runs."""
    _ok(client.post(RUNS, json=_run()), 201)
    with app.app_context():
        app.storage.delete_project("demo", allow_audit_erasure=False)
        from app.storage.errors import NotFound
        with pytest.raises(NotFound):
            app.storage.get_project("demo")


@pytest.mark.parametrize("recreated", [False, True])
def test_run_write_with_a_stale_project_scope_is_404(app, client, project, recreated):
    """45429d8a: a run write whose project was deleted after its scope was read
    is the project's 404 on both backends, never a 500 and never a run written
    anywhere -- also when the slug was RE-CREATED meanwhile (reviewer P1: a
    batch reuses one scope for up to 10 s). On Postgres the insert's FK check
    fails (sqlstate 23503: the new project has a new id); on DynamoDB the
    create's META check pinned to the scope's ``public_id`` fails. Covers a
    create, an open post and a terminal post on a run that existed before the
    delete."""
    from app.schemas import AgentRunIn
    from app.storage.errors import NotFound
    existing = _run()
    _ok(client.post(RUNS, json=existing), 201)
    with app.app_context():
        scope = app.storage.agent_run_scope("demo")
    assert client.delete("/api/v1/projects/demo").status_code in (200, 204)
    if recreated:
        _ok(client.post("/api/v1/projects", json={"slug": "demo", "name": "Again"}), 201)
    posts = (_run(), _run(status="completed", ended_at=_now().isoformat()),
             dict(existing, seq=11),
             dict(existing, seq=12, status="completed", ended_at=_now().isoformat()))
    for body in posts:
        data = AgentRunIn().load(body)
        record = AR.normalise(data, now=_now())
        record["run_id"] = data["run_id"]
        with app.app_context():
            with pytest.raises(NotFound, match="Project 'demo' not found."):
                app.storage.upsert_agent_run(scope, record, agent_sub=AR.LOCAL_OWNER,
                                             now=_now())
    if not recreated:
        _ok(client.post("/api/v1/projects", json={"slug": "demo", "name": "Again"}), 201)
    for body in posts:
        assert _stored(app, body["run_id"]) is None
    if recreated:
        # data-reviewer: the stale scope must not clobber a run the NEW project
        # owns under the same id either.
        _ok(client.post(RUNS, json=dict(existing, seq=5)), 201)
        data = AgentRunIn().load(dict(existing, seq=50))
        record = AR.normalise(data, now=_now())
        record["run_id"] = data["run_id"]
        with app.app_context():
            with pytest.raises(NotFound, match="Project 'demo' not found."):
                app.storage.upsert_agent_run(scope, record, agent_sub=AR.LOCAL_OWNER,
                                             now=_now())
        assert _stored(app, existing["run_id"])["seq"] == 5
        return
    if app._backend == "dynamodb":
        assert _run_items(app) == ([], [])
    else:
        from app.extensions import db
        with app.app_context():
            assert db.session.execute(sa.text("SELECT count(*) FROM agent_runs")).scalar() == 0
            db.session.rollback()


def test_cli_reaper_skips_a_project_being_deleted_dynamodb(app, client, project, monkeypatch):
    """45429d8a: a DELETE that stopped part-way leaves the project marked; the
    reaper writes nothing there and the CLI reports it skipped, not failed."""
    if app._backend != "dynamodb":
        pytest.skip("Postgres never leaves a part-deleted project")
    import app.storage.dynamo as dyn
    for _ in range(3):
        _ok(client.post(RUNS, json=_run()), 201)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_CHUNK", 1)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_BUDGET_S", -1.0)  # stop after a chunk
    assert client.delete("/api/v1/projects/demo").status_code == 503
    monkeypatch.undo()
    assert client.get("/api/v1/projects/demo").status_code == 200
    res = app.test_cli_runner().invoke(args=["reap-agent-runs", "--ttl-hours", "0.0001"])
    assert res.exit_code == 0, res.output
    assert "demo: skipped (project deleted or being deleted)" in res.output


# --------------------------------------------------------------------------- #
# Concurrency: racing posts of one run never double-count or double-create
# --------------------------------------------------------------------------- #
def test_racing_posts_of_one_run(app, client, project):
    n = 8
    base = _run()
    start = threading.Barrier(n)
    results, guard = [], threading.Lock()

    def worker(i):
        c = app.test_client()
        start.wait(timeout=10)
        r = c.post(RUNS, json=dict(base, seq=100 + i,
                                   usage={CLASS: {"input": 100 + i}}))
        with guard:
            results.append((r.status_code, r.get_json()))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(results) == n, results
    codes = sorted(c for c, _ in results)
    assert codes.count(201) == 1 and all(c in (200, 201) for c in codes), results
    got = _stored(app, base["run_id"])
    assert got["seq"] == 100 + n - 1
    assert got["usage"] == {CLASS: {"input": 100 + n - 1}}


# --------------------------------------------------------------------------- #
# The writer gate (Cognito) and ownership
# --------------------------------------------------------------------------- #
from tests.test_membership_roles import (  # noqa: E402
    G_ADMIN, G_HUMAN, G_READ, G_WRITE, GRANTOR, KID, _BACKENDS, _build, _tok)

AGENT_A, AGENT_B, HUMAN, READER = (str(uuid.uuid4()) for _ in range(4))


@pytest.fixture(scope="module")
def rsa_key():
    from cryptography.hazmat.primitives.asymmetric import rsa
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def jwks_patch(monkeypatch, rsa_key):
    import jwt
    algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    k = algo.to_jwk(rsa_key.public_key(), as_dict=True)
    k.update({"kid": KID, "use": "sig", "alg": "RS256"})
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: {"keys": [k]})
    helpers._reset_jwks_cache()
    yield
    helpers._reset_jwks_cache()


@pytest.fixture(params=_BACKENDS)
def capp(request, jwks_patch):
    a = _build(request.param, enforced=True)
    yield a
    a._teardown()


def _cworld(c, rsa_key):
    h = {"grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
         "a": _tok(rsa_key, AGENT_A, [G_WRITE]), "b": _tok(rsa_key, AGENT_B, [G_WRITE]),
         "human": _tok(rsa_key, HUMAN, [G_WRITE, G_HUMAN]),
         "reader": _tok(rsa_key, READER, [G_READ]),
         "client": _tok(rsa_key, str(uuid.uuid4()), [G_READ, "spec-clients"])}
    slug = f"ar-{uuid.uuid4().hex[:8]}"
    _ok(c.post("/api/v1/projects", json={"slug": slug, "name": "P"}, headers=h["grantor"]), 201)
    for sub, role in ((AGENT_A, "writer"), (AGENT_B, "writer"), (HUMAN, "staff"),
                      (READER, "reader")):
        _ok(c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": role}, headers=h["grantor"]), 201)
    return slug, h


def test_writer_gate_and_ownership(capp, rsa_key):
    c = capp.test_client()
    slug, h = _cworld(c, rsa_key)
    url = f"/api/v1/projects/{slug}/agent-runs"
    body = _run()
    assert c.post(url, json=body).status_code == 401
    assert c.post(url, json=body, headers=h["human"]).status_code == 403
    assert c.post(url, json=body, headers=h["reader"]).status_code == 403
    assert c.post(url, json=body, headers=h["client"]).status_code == 404
    assert c.post(url + "/batch", json={"runs": [body]}, headers=h["client"]).status_code == 404
    # A gate denial comes before the body is parsed: no 422 oracle.
    assert c.post(url, json={"junk": 1}, headers=h["human"]).status_code == 403
    _ok(c.post(url, json=body, headers=h["a"]), 201)
    with capp.app_context():
        assert capp.storage.get_agent_run(slug, body["run_id"])["agent_sub"] == AGENT_A
    # Another agent can neither overwrite nor probe it: 404 whatever the seq.
    for seq in (1, 10, 999):
        r = c.post(url, json=dict(body, seq=seq), headers=h["b"])
        assert r.status_code == 404, r.get_json()
        assert "seq" not in r.get_json()
    out = _ok(c.post(url + "/batch", json={"runs": [dict(body, seq=50)]}, headers=h["b"]), 200)
    assert out["results"][0]["status_code"] == 404
    # The owner still can, and a parent of another agent counts as missing.
    _ok(c.post(url, json=dict(body, seq=11), headers=h["a"]), 200)
    child = _run(parent_run_id=body["run_id"])
    _ok(c.post(url, json=child, headers=h["b"]), 201)
    with capp.app_context():
        assert capp.storage.get_agent_run(slug, child["run_id"])["parent_missing"] is True


def test_api_keys_mode_is_refused(jwks_patch):
    for backend in _BACKENDS:
        a = _build(backend, enforced=False, cognito=False, api_keys=["k-1"])
        try:
            c = a.test_client()
            hdr = {"Authorization": "Bearer k-1"}
            _ok(c.post("/api/v1/projects", json={"slug": "ak", "name": "P"}, headers=hdr), 201)
            assert c.post("/api/v1/projects/ak/agent-runs", json=_run()).status_code == 401
            assert c.post("/api/v1/projects/ak/agent-runs", json=_run(),
                          headers=hdr).status_code == 403
        finally:
            a._teardown()


def test_no_agent_run_route_is_client_allowed(app):
    eps = {r.endpoint for r in app.url_map.iter_rules() if "/agent-runs" in r.rule}
    assert eps, "routes registered"
    assert not {e for e, _m in helpers.CLIENT_ALLOWED_ENDPOINTS} & eps


def test_openapi_documents_the_routes(client):
    spec = client.get("/openapi.json").get_json()
    paths = spec["paths"]
    assert "/api/v1/projects/{slug}/agent-runs" in paths
    assert "/api/v1/projects/{slug}/agent-runs/batch" in paths
    out = spec["components"]["schemas"]["AgentRunWriteOut"]["properties"]
    assert set(out) == {"run_id", "seq", "status", "applied", "prompt_stored"}


def test_batch_deadline_is_checked_before_storage_calls(app, client, project, monkeypatch):
    from app.blueprints import telemetry as TB
    # A deadline already passed: the first run's first storage call is refused,
    # so the whole batch is a retryable 503 and nothing is written.
    monkeypatch.setattr(TB, "BATCH_DEADLINE_S", -1.0)
    a = _run()
    assert client.post(BATCH, json={"runs": [a, _run()]}).status_code == 503
    assert _stored(app, a["run_id"]) is None
    # The single-run route has no deadline.
    _ok(client.post(RUNS, json=a), 201)


def test_batch_deadline_crossed_inside_a_run(app, client, project, monkeypatch):
    """The deadline passes WHILE the second run is being written: the adapter's
    next storage call refuses (503 ``deadline``), later runs are not attempted,
    and the first run's outcome is kept."""
    from flask import g
    real = app.storage.upsert_agent_run
    calls = {"n": 0}

    def expire_then_write(scope, record, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            g.agent_run_deadline = 0.0  # already passed for every later check
        return real(scope, record, **kw)

    monkeypatch.setattr(app.storage, "upsert_agent_run", expire_then_write)
    a, b, c = _run(), _run(), _run()
    out = _ok(client.post(BATCH, json={"runs": [a, b, c]}), 200)["results"]
    assert [(r["status_code"], r.get("code")) for r in out] == [
        (201, None), (503, "deadline"), (503, "deadline")]
    assert _stored(app, b["run_id"]) is None and _stored(app, c["run_id"]) is None


def test_batch_never_echoes_a_non_uuid_run_id(client, project):
    out = _ok(client.post(BATCH, json={"runs": [{"run_id": "<b>x</b>" * 10}]}), 200)["results"]
    assert out[0]["run_id"] is None and out[0]["status_code"] == 422


def test_cors_preflight_is_not_gated(client, project):
    assert client.options(RUNS).status_code in (200, 204)


@pytest.mark.parametrize("field", ["started_at", "ended_at", "last_activity_at"])
def test_out_of_range_timestamps_are_422_not_500(client, project, field):
    body = _run(status="completed", ended_at=_now().isoformat())
    body[field] = "9999-12-31T23:59:00-05:00"
    assert client.post(RUNS, json=body).status_code == 422
    body[field] = "0001-01-01T00:00:00+05:00"
    assert client.post(RUNS, json=body).status_code == 422
    out = _ok(client.post(BATCH, json={"runs": [body, _run()]}), 200)["results"]
    assert [r["status_code"] for r in out] == [422, 201]


def test_batch_unexpected_error_is_contained(app, client, project, monkeypatch):
    real = app.storage.upsert_agent_run
    calls = {"n": 0}

    def boom_once(scope, record, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("unexpected")
        return real(scope, record, **kw)

    monkeypatch.setattr(app.storage, "upsert_agent_run", boom_once)
    out = _ok(client.post(BATCH, json={"runs": [_run(), _run()]}), 200)["results"]
    assert [(r["status_code"], r.get("code")) for r in out] == [(500, "internal"), (201, None)]


def test_open_and_terminal_posts_race(app, client, project):
    base = _run()
    _ok(client.post(RUNS, json=base), 201)
    n = 8
    start = threading.Barrier(n)
    results, guard = [], threading.Lock()
    end = _now().isoformat()

    def worker(i):
        c = app.test_client()
        body = (dict(base, seq=100 + i) if i % 2 else
                dict(base, seq=100 + i, status="completed", ended_at=end))
        start.wait(timeout=10)
        r = c.post(RUNS, json=body)
        with guard:
            results.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(results) == n and set(results) <= {200, 409, 503}, results
    got = _stored(app, base["run_id"])
    # Whatever won, the stored state is consistent: an open run is marked open
    # (DynamoDB pointer), a closed one is not.
    marker = _open_marker(app, base["run_id"])
    if marker is not None:
        assert marker == (got["status"] in AR.OPEN_STATUSES)
