"""A write racing a project delete cannot survive it (f59957e9, with 9b93739f,
6c656fed and 6454bb46).

Postgres deletes a project in one transaction, so a write either commits before
the delete (and is deleted with the project) or runs after it and gets 404. The
DynamoDB delete is many batches. It used to leave windows where a write landed
after the final sweep, or an unconditional counter ADD recreated the counter
after it, so the item was stranded under a slug that then read as free, and a
project re-created on the slug inherited it.

DynamoDB now sets a ``deleting`` marker on META before it deletes anything, and
every child write carries a META ConditionCheck that fails once the marker is
set. These tests check the observable result on BOTH backends: every write
racing the delete is a 404, nothing is left behind, and a re-created project
looks exactly like a brand-new one.

DynamoDB Local is strongly consistent and runs each transaction on its own, so
these tests cannot reproduce real AWS's eventually consistent reads or its
``TransactionConflict`` between two transactions that both check META; the
retry of the latter (``_GUARD_CONFLICT_ATTEMPTS``) is tested by injection.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from app.storage import keys as K
from app.storage.errors import BackendUnavailable, NotFound

SLUG = "demo"
PROJ = f"/api/v1/projects/{SLUG}"
FRESH = "fresh"


def _dyn(app):
    return app._backend == "dynamodb"


def _raw(app, slug=SLUG) -> dict:
    t = app.storage.table
    kw = {"KeyConditionExpression": Key("PK").eq(K.pk(slug)), "ConsistentRead": True}
    resp = t.query(**kw)
    items = resp["Items"]
    while resp.get("LastEvaluatedKey"):
        resp = t.query(**kw, ExclusiveStartKey=resp["LastEvaluatedKey"])
        items += resp["Items"]
    return {it["SK"]: it for it in items}


def _seed(app, client) -> dict:
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    assert client.post(f"{PROJ}/epics", json={"key": "E", "title": "e"}).status_code == 201
    r = client.post(f"{PROJ}/tasks", json={"title": "old", "epic_key": "E"})
    assert r.status_code == 201, r.get_json()
    task = r.get_json()["public_id"]
    assert client.post(f"{PROJ}/reservations",
                       json={"namespace": "migration"}).status_code == 201
    # A held lock, so the lock-fence counter exists and only the guard on the
    # acquire itself can refuse a late one (reviewer P1-1, data-reviewer F1).
    assert client.post(f"{PROJ}/locks", json={"resource": "held", "holder": "a",
                                              "ttl_seconds": 600}).status_code == 201
    with app.app_context():
        cid = app.storage.create_client({"name": "Acme", "currency": "EUR"}).public_id
        app.storage.attach_client(SLUG, cid)
    # 45429d8a: an open run and a closed one (the open one carries the DynamoDB
    # GSI2 open-run marker), so every kind of run write can race the delete.
    runs = {}
    for name, extra in (("open", {"status": "running"}),
                        ("closed", {"status": "completed", "ended_at": _iso(0)})):
        body = _run_body(task=task, **extra)
        r = client.post(f"{PROJ}/agent-runs", json=body)
        assert r.status_code == 201, r.get_json()
        runs[name] = body
    return {"task": task, "client": cid, "runs": runs}


def _iso(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _run_body(task=None, **kw) -> dict:
    body = {"contract": "agent-run/1", "run_id": str(uuid.uuid4()), "seq": 10,
            "status": "running", "started_at": _iso(30), "task_id": task,
            "usage": {"claude-opus-5-5|normal|standard|base": {"input": 1, "output": 1}}}
    body.update(kw)
    return body


def _late_writes(client, seeded) -> dict:
    """One of each kind of write a project takes, all expected to be 404."""
    task, cid = seeded["task"], seeded["client"]
    writes = [
        ("project PATCH", "patch", PROJ, {"description": "late"}),
        ("project PATCH naming a client", "patch", PROJ, {"client_id": cid}),
        ("task create", "post", f"{PROJ}/tasks", {"title": "late"}),
        ("task PATCH", "patch", f"{PROJ}/tasks/{task}", {"title": "late"}),
        ("task PATCH naming a client", "patch", f"{PROJ}/tasks/{task}", {"client_id": cid}),
        ("task note", "post", f"{PROJ}/tasks/{task}/notes", {"body": "late"}),
        ("epic create", "post", f"{PROJ}/epics", {"key": "LATE", "title": "late"}),
        ("event", "post", f"{PROJ}/events", {"message": "late"}),
        ("decision", "post", f"{PROJ}/decisions",
         {"key": "DEC-LATE", "title": "late", "decision": "late"}),
        ("reservation", "post", f"{PROJ}/reservations", {"namespace": "late-ns"}),
        ("lock", "post", f"{PROJ}/locks",
         {"resource": "late", "holder": "a", "ttl_seconds": 60}),
        ("lock reacquire", "post", f"{PROJ}/locks",
         {"resource": "held", "holder": "a", "ttl_seconds": 600}),
        ("JSON import", "post", f"{PROJ}/import",
         {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": SLUG},
          "epics": [], "tasks": [{"public_id": "7d1c3a52-9a0e-4d61-8f43-5d0b2a7c9e11",
                                  "key": None, "title": "imported", "status": "todo",
                                  "section": "backlog", "position": 1.0, "tags": []}]}),
        ("agent", "post", f"{PROJ}/agents", {"slug": "late-agent"}),
        # 45429d8a: every kind of agent-run write. The open post is the plain
        # (unguarded) UpdateItem on DynamoDB; the rest are guarded transactions.
        ("agent run create", "post", f"{PROJ}/agent-runs", _run_body(task=task)),
        ("agent run open post", "post", f"{PROJ}/agent-runs",
         dict(seeded["runs"]["open"], seq=11)),
        ("agent run terminal post", "post", f"{PROJ}/agent-runs",
         dict(seeded["runs"]["open"], seq=12, status="completed", ended_at=_iso(0))),
        ("agent run post on a closed run", "post", f"{PROJ}/agent-runs",
         dict(seeded["runs"]["closed"], seq=11)),
    ]
    out = {}
    for label, method, path, body in writes:
        r = getattr(client, method)(path, json=body)
        out[label] = (r.status_code, (r.get_json(silent=True) or {}).get("message"))
    # 45429d8a: a batch is refused whole (its project check runs before any
    # run), never a 200 envelope of per-run results.
    r = client.post(f"{PROJ}/agent-runs/batch", json={"runs": [
        _run_body(task=task), dict(seeded["runs"]["open"], seq=13)]})
    out["agent run batch"] = (r.status_code, (r.get_json(silent=True) or {}).get("message"))
    return out


def _feed(client, slug):
    r = client.get(f"/api/v1/projects/{slug}/changes", query_string={"since": 0})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _assert_recreated_is_new(app, client):
    """The slug re-created after the delete looks exactly like a project
    created on a slug that was never used."""
    for slug in (SLUG, FRESH):
        assert client.post("/api/v1/projects",
                           json={"slug": slug, "name": "New"}).status_code == 201
    old, new = _feed(client, SLUG), _feed(client, FRESH)
    assert old["cursor"] == new["cursor"], (old, new)
    assert [(c["entity_type"], c["op"]) for c in old["changes"]] == \
        [(c["entity_type"], c["op"]) for c in new["changes"]], (old, new)
    for path in ("tasks", "epics", "agents", "locks", "reservations", "counters",
                 "decisions"):
        a = client.get(f"/api/v1/projects/{SLUG}/{path}").get_json()
        b = client.get(f"/api/v1/projects/{FRESH}/{path}").get_json()
        assert a == b, (path, a, b)
    a = client.get(f"/api/v1/projects/{SLUG}/events").get_json()
    b = client.get(f"/api/v1/projects/{FRESH}/events").get_json()
    assert [e["event_type"] for e in a] == [e["event_type"] for e in b], (a, b)
    if _dyn(app):
        with app.app_context():
            assert sorted(_raw(app, SLUG)) == sorted(_raw(app, FRESH)), \
                (sorted(_raw(app, SLUG)), sorted(_raw(app, FRESH)))
    # Every counter starts again at 1 (a recreated counter would carry on).
    for ns in ("late-ns", "migration"):
        r = client.post(f"/api/v1/projects/{SLUG}/reservations", json={"namespace": ns})
        assert r.get_json()["value"] == 1, r.get_json()


@pytest.mark.parametrize("when", ["first_sweep", "after_final_sweep"])
def test_writes_racing_a_delete_are_404_and_leave_nothing(app, client, monkeypatch, when):
    """Every write that races the delete is a 404, and nothing it tried to
    write survives. On DynamoDB the writes run INSIDE the delete: right after
    the first sweep's marker (nothing deleted yet) or right before
    the META delete (everything else already gone: the window 9b93739f and
    6c656fed describe). On Postgres the delete is one transaction, so a racing
    write runs after it."""
    if not _dyn(app) and when != "first_sweep":
        pytest.skip("Postgres deletes in one transaction: one point covers it.")
    seeded = _seed(app, client)
    statuses: dict = {}
    if _dyn(app):
        st = app.storage
        state = {"fired": False}
        if when == "first_sweep":
            real = st._has_children

            def hook(pk):
                out = real(pk)
                if not state["fired"]:
                    state["fired"] = True
                    statuses.update(_late_writes(client, seeded))
                return out
            monkeypatch.setitem(vars(st), "_has_children", hook)
        else:
            real = st._delete_marked_meta

            def hook(slug, pid, partial):
                state["fired"] = True
                assert set(_raw(app)) == {K.project_sk()}, sorted(_raw(app))
                statuses.update(_late_writes(client, seeded))
                # 6c656fed / 9b93739f: no counter can be recreated now.
                for ns in ("changelog", "lock-fence", "migration"):
                    with pytest.raises(NotFound):
                        st._counter_bump(SLUG, ns)
                assert set(_raw(app)) == {K.project_sk()}, sorted(_raw(app))
                return real(slug, pid, partial)
            monkeypatch.setitem(vars(st), "_delete_marked_meta", hook)
        with app.app_context():
            st.delete_project(SLUG)
        monkeypatch.undo()
        assert state["fired"]
    else:
        assert client.delete(PROJ).status_code == 204
        statuses = _late_writes(client, seeded)
    assert statuses and all(code == 404 for code, _ in statuses.values()), statuses
    # 9b93739f: a write naming a client is the project's 404, never CLIENT-4's
    # 422. (After the final sweep, DynamoDB reads a task before the project,
    # so a task PATCH there says "Task ... not found."; the code is the same.)
    for label in ("project PATCH naming a client", "task PATCH naming a client"):
        assert statuses[label][1] != "Client not found.", statuses
    if when == "first_sweep":
        assert {msg for _, msg in statuses.values()} == \
            {f"Project '{SLUG}' not found."}, statuses
    assert client.get(PROJ).status_code == 404
    if _dyn(app):
        assert _raw(app) == {}
    _assert_recreated_is_new(app, client)


def test_dynamo_part_deleted_project_reads_but_takes_no_writes(app, client, monkeypatch):
    """A delete that stopped part-way (here at its time budget) leaves the
    project marked: it still reads and its slug is still taken, but every
    write is a 404, so nothing can be added to a half-deleted project (6454bb46:
    the stranded state is detectable and does not grow). Repeating the DELETE
    finishes it."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only: Postgres never leaves a part-deleted project.")
    seeded = _seed(app, client)
    import app.storage.dynamo as dyn
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_CHUNK", 2)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_BUDGET_S", -1.0)  # stop after a chunk
    assert client.delete(PROJ).status_code == 503
    assert client.get(PROJ).status_code == 200
    with app.app_context():
        assert dyn._DELETING_ATTR in _raw(app)[K.project_sk()]
    statuses = _late_writes(client, seeded)
    assert all(code == 404 for code, _ in statuses.values()), statuses
    # 45429d8a: the agent-run reaper writes nothing in a marked project either.
    with app.app_context():
        with pytest.raises(NotFound):
            app.storage.reap_agent_runs(SLUG, cutoff=datetime.now(timezone.utc))
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Thief"}).status_code == 409
    for _ in range(100):
        r = client.delete(PROJ)
        if r.status_code == 204:
            break
        assert r.status_code == 503, r.get_json()
    else:
        pytest.fail("the delete never finished")
    monkeypatch.undo()
    assert _raw(app) == {}
    _assert_recreated_is_new(app, client)


def test_dynamo_delete_never_sweeps_a_project_recreated_meanwhile(app, client, monkeypatch):
    """If another delete finishes and the slug is re-created while this delete
    is still working from its snapshot, this delete stops before its next chunk
    (META now has another public_id) and the new project keeps everything,
    including the counter whose key the old snapshot also had."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only: Postgres deletes in one transaction.")
    _seed(app, client)
    st = app.storage
    real = st._has_children
    state = {"fired": False}

    def hook(pk):
        if not state["fired"]:
            state["fired"] = True
            # Stand-in for a concurrent delete that finished first.
            for sk in _raw(app):
                st.table.delete_item(Key={"PK": K.pk(SLUG), "SK": sk})
            assert client.post("/api/v1/projects",
                               json={"slug": SLUG, "name": "New"}).status_code == 201
            assert client.post(f"{PROJ}/tasks", json={"title": "new"}).status_code == 201
            assert client.post(f"{PROJ}/reservations",
                               json={"namespace": "migration"}).status_code == 201
        return real(pk)
    monkeypatch.setitem(vars(st), "_has_children", hook)
    with app.app_context():
        st.delete_project(SLUG)  # returns: the project it was asked for is gone
    monkeypatch.undo()
    assert state["fired"]
    r = client.get(PROJ)
    assert r.status_code == 200 and r.get_json()["name"] == "New"
    assert [t["title"] for t in client.get(f"{PROJ}/tasks").get_json()] == ["new"]
    r = client.post(f"{PROJ}/reservations", json={"namespace": "migration"})
    assert r.get_json()["value"] == 2, r.get_json()
    assert client.post(f"{PROJ}/tasks", json={"title": "two"}).status_code == 201
    seqs = [c["seq"] for c in _feed(client, SLUG)["changes"]]
    assert seqs == sorted(set(seqs)), seqs


def test_dynamo_guard_conflict_on_meta_is_resent(app, client, monkeypatch):
    """Real DynamoDB cancels a transaction with TransactionConflict when another
    transaction holding the same META is in flight. Nothing was applied, so the
    guarded transaction is resent (bounded) instead of failing the write.
    DynamoDB Local does not produce this, so it is injected."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    st = app.storage
    real = st._client.transact_write_items
    calls = {"n": 0}

    def flaky(**kw):
        calls["n"] += 1
        if calls["n"] <= 2:
            items = kw["TransactItems"]
            reasons = [{"Code": "None"}] * (len(items) - 1) + [
                {"Code": "TransactionConflict"}]
            raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                         "Message": "conflict"},
                               "CancellationReasons": reasons},
                              "TransactWriteItems")
        return real(**kw)
    monkeypatch.setitem(vars(st._client), "transact_write_items", flaky)
    r = client.post(f"{PROJ}/tasks", json={"title": "t"})
    monkeypatch.undo()
    assert r.status_code == 201, r.get_json()
    assert calls["n"] >= 3  # two conflicts, then the create (and its event)


def test_dynamo_guard_conflict_is_bounded(app, client, monkeypatch):
    """A META conflict that never clears is not resent forever: after
    ``_GUARD_CONFLICT_ATTEMPTS`` sends the caller gets the cancellation."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    import app.storage.dynamo as dyn
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    st = app.storage
    calls = {"n": 0}

    def always(**kw):
        calls["n"] += 1
        items = kw["TransactItems"]
        reasons = [{"Code": "None"}] * (len(items) - 1) + [{"Code": "TransactionConflict"}]
        raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                     "Message": "conflict"},
                           "CancellationReasons": reasons}, "TransactWriteItems")
    monkeypatch.setitem(vars(st._client), "transact_write_items", always)
    with app.app_context(), pytest.raises(Exception) as exc:
        st._transact_raw([{"Put": {"TableName": st.table_name,
                                   "Item": {"PK": {"S": K.pk(SLUG)},
                                            "SK": {"S": "X#1"}}}}])
    monkeypatch.undo()
    assert calls["n"] == dyn._GUARD_CONFLICT_ATTEMPTS
    assert not isinstance(exc.value, NotFound)


def test_dynamo_guard_leaves_other_partitions_alone(app, client):
    """Only writes into a project partition are guarded: a transaction on
    other items (a client, a principal) gets no META check, and a META create
    is not checked against itself."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    st = app.storage
    put = {"Put": {"TableName": st.table_name,
                   "Item": {"PK": {"S": "CLIENT#x"}, "SK": {"S": "META"}}}}
    out, guards = st._guard_actions([put])
    assert out == [put] and guards == []
    create = {"Put": {"TableName": st.table_name,
                      "Item": {"PK": {"S": K.pk(SLUG)}, "SK": {"S": "META"}},
                      "ConditionExpression": "attribute_not_exists(PK)"}}
    member = {"Put": {"TableName": st.table_name,
                      "Item": {"PK": {"S": K.pk(SLUG)}, "SK": {"S": "MEMBER#s"}}}}
    out, guards = st._guard_actions([create, member])
    assert out == [create, member] and guards == []
    delete = {"Delete": {"TableName": st.table_name,
                         "Key": {"PK": {"S": K.pk(SLUG)}, "SK": {"S": "TASK#x"}}}}
    assert st._guard_actions([delete]) == ([delete], [])


def test_dynamo_meta_rewrite_alone_is_guarded(app, client):
    """A Put or Update of META with no child write in the same transaction is
    still guarded, so a whole-item META Put built from an earlier read cannot
    drop the marker; it fails like any other write (404)."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    import app.storage.dynamo as dyn
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    st = app.storage
    upd = {"Update": {"TableName": st.table_name,
                      "Key": {"PK": {"S": K.pk(SLUG)}, "SK": {"S": "META"}},
                      "UpdateExpression": "SET description = :d",
                      "ExpressionAttributeValues": {":d": {"S": "x"}}}}
    out, guards = st._guard_actions([upd])
    assert guards == [(0, K.pk(SLUG), "augmented")]
    assert out[0]["Update"]["ConditionExpression"] == \
        f"attribute_not_exists({dyn._DELETING_NAME})"
    with app.app_context():
        meta = st._get(K.pk(SLUG), "META", consistent=True)
        st._mark_project_deleting(SLUG, meta["public_id"], "tok", "partial")
        with pytest.raises(NotFound):
            st._transact_raw([upd])
        assert st._get(K.pk(SLUG), "META", consistent=True)[dyn._DELETING_ATTR] == "tok"


def test_jira_write_back_racing_a_delete_leaves_nothing(app, client, monkeypatch):
    """data-reviewer F2 / reviewer P1-2: the Jira write-back used an
    unconditional UpdateItem, which upserted a typeless TASK# stub when the
    task was swept between its read and the write. It must leave nothing."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only: Postgres updates the row it locked.")
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    r = client.post(f"{PROJ}/tasks", json={"title": "t"})
    task = r.get_json()["public_id"]
    st = app.storage
    real = st._get_task_base

    def read_then_sweep(slug, ident, **kw):
        base = real(slug, ident, **kw)
        st.table.delete_item(Key={"PK": K.pk(SLUG), "SK": K.task_sk(task)})
        return base
    monkeypatch.setitem(vars(st), "_get_task_base", read_then_sweep)
    with app.app_context():
        st.record_jira_sync(SLUG, task, issue_key="J-1")
    monkeypatch.undo()
    assert K.task_sk(task) not in _raw(app)


def test_dynamo_note_commits_even_if_its_event_is_refused(app, client, monkeypatch):
    """reliability R2: a note's event is written after the note committed; if
    the event is refused (META contended past its resends), the request still
    answers 201 with exactly one note, so a retry cannot post it twice."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    task = client.post(f"{PROJ}/tasks", json={"title": "t"}).get_json()["public_id"]
    st = app.storage
    real = st._put

    def refuse_events(item, condition=None):
        if item.get("SK", "").startswith("EVT#"):
            raise BackendUnavailable("Storage backend unavailable.")
        return real(item, condition)
    monkeypatch.setitem(vars(st), "_put", refuse_events)
    r = client.post(f"{PROJ}/tasks/{task}/notes", json={"body": "once"})
    monkeypatch.undo()
    assert r.status_code in (200, 201), r.get_json()
    notes = client.get(f"{PROJ}/tasks/{task}").get_json()["notes"]
    assert [n["body"] for n in notes] == ["once"]


def test_dynamo_timer_close_in_a_part_deleted_project_is_not_guarded(app):
    """reliability R4: the close of a running entry (and its TRUN# rewrite)
    cannot create an item, so it carries no META guard: a switch or an
    automatic start in another project is not a 404 naming the deleting one."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    import app.storage.dynamo as dyn
    st = app.storage
    close = {"Update": {"TableName": st.table_name,
                        "Key": {"PK": {"S": K.pk("a")}, "SK": {"S": "TE#x"}},
                        "UpdateExpression": "SET ended_at = :e",
                        "ConditionExpression": dyn._TE_CLOSE_COND}}
    trun = {"Update": {"TableName": st.table_name,
                       "Key": {"PK": {"S": K.pk("a")}, "SK": {"S": "TRUN#x"}},
                       "UpdateExpression": "ADD rv :one",
                       "ConditionExpression": "rv = :rv"}}
    create_b = {"Put": {"TableName": st.table_name,
                        "Item": {"PK": {"S": K.pk("b")}, "SK": {"S": "TE#y"}}}}
    out, guards = st._guard_actions([close, trun, create_b])
    assert [pk for _, pk, _ in guards] == [K.pk("b")]
    # The audited time-entry PATCH starts with the same clause: still guarded.
    edit = {"Update": dict(close["Update"], ConditionExpression=(
        "attribute_exists(PK) AND #v = :ev AND attribute_not_exists(invoiced_at)"))}
    _, guards = st._guard_actions([edit])
    assert [pk for _, pk, _ in guards] == [K.pk("a")]
    fresh = dict(trun["Update"], ConditionExpression="attribute_not_exists(rv)")
    _, guards = st._guard_actions([{"Update": fresh}])
    assert [pk for _, pk, _ in guards] == [K.pk("a")]


def test_dynamo_throttled_import_chunk_is_a_503_and_a_repeat_finishes(app, client,
                                                                     monkeypatch):
    """reliability re-verify: an import chunk cancelled by throttling is resent
    and, if it stays throttled, the import answers 503 (never 409) with the
    chunks already written kept; repeating the import finishes it."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    import uuid as _u
    import app.storage.dynamo as dyn
    monkeypatch.setattr(dyn, "_txn_backoff", lambda attempt: None)
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": SLUG},
           "epics": [], "tasks": [{"public_id": str(_u.uuid4()), "key": None,
                                   "title": f"t{i}", "status": "todo",
                                   "section": "backlog", "position": float(i),
                                   "tags": []} for i in range(150)]}
    st = app.storage
    real = st._client.transact_write_items
    calls = {"n": 0}

    def throttle_second_chunk(**kw):
        if len(kw["TransactItems"]) > 40:
            calls["n"] += 1
            if calls["n"] >= 2:
                raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                             "Message": "throttled"},
                                   "CancellationReasons": [{"Code": "ThrottlingError"}]
                                   * len(kw["TransactItems"])}, "TransactWriteItems")
        return real(**kw)
    monkeypatch.setitem(vars(st._client), "transact_write_items", throttle_second_chunk)
    r = client.post(f"{PROJ}/import", json=doc)
    monkeypatch.delitem(vars(st._client), "transact_write_items")
    assert r.status_code == 503, r.get_json()
    assert calls["n"] == 1 + dyn._IMPORT_CHUNK_ATTEMPTS
    r = client.post(f"{PROJ}/import", json=doc)
    assert r.status_code in (200, 201), r.get_json()
    assert len(client.get(f"{PROJ}/tasks", query_string={"limit": 1000}).get_json()) == 150


def test_dynamo_time_entry_edit_on_a_part_deleted_project_is_404(app, client):
    """reviewer and security re-verify: a time-entry edit is an audited money
    write and must not land once the delete has marked the project."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    import uuid as _u
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    task = client.post(f"{PROJ}/tasks", json={"title": "t"}).get_json()["public_id"]
    st = app.storage
    sub = str(_u.uuid4())
    with app.app_context():
        e = st.start_timer(SLUG, task, principal_sub=sub, actor_kind="human").result
        e = st.stop_timer(SLUG, e.public_id, principal_sub=sub)
        pid = st._get(K.pk(SLUG), K.project_sk(), consistent=True)["public_id"]
        st._mark_project_deleting(SLUG, pid, "tok", "p")
        with pytest.raises(NotFound):
            st.update_time_entry(SLUG, e.public_id, {"note": "edited"},
                                 expected_version=e.version)


def test_json_import_repeating_a_new_epic_key_is_last_write_wins(app, client):
    """data-reviewer (parity): a JSON import that lists the same new epic key
    twice creates one epic with the last title and reports the same counts on
    both backends (Postgres used to raise an IntegrityError)."""
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": SLUG},
           "epics": [{"key": "E1", "title": "first"}, {"key": "E1", "title": "second"}],
           "tasks": [{"public_id": "3b1f8c0e-6d2a-4f57-9a10-0c7e5d4b2a61", "key": None,
                      "title": "t", "status": "todo", "section": "backlog",
                      "position": 1.0, "tags": [], "epic_key": "E1"}]}
    r = client.post(f"{PROJ}/import", json=doc)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert (body["epics_created"], body["epics_updated"]) == (1, 1), body
    epics = client.get(f"{PROJ}/epics").get_json()
    assert [(e["key"], e["title"]) for e in epics] == [("E1", "second")]
