"""SPRINT-5: a task's sprint assignment on both backends (``SPRINTS_DEEPDIVE.md``
§4.4, §4.6, §5.2, L6, L8).

Runs on Postgres and DynamoDB Local via the parametrised ``app`` fixture: the
``sprint`` field on create and PATCH, the append-only membership history, the
open-sprint rule (also when the sprint closes between the read and the write),
the error order (404 before 412 before ``sprint_not_open``), delete (the
DynamoDB pointer lives outside the task collection), concurrent moves, the change
snapshot, lifecycle writes leaving the sprint alone, and the migration.
"""
from __future__ import annotations

import threading

import pytest
from boto3.dynamodb.conditions import Key

from app.storage import keys as K
from app.storage import sprint_membership as SM
from app.storage import sprints as SP
from app.storage.errors import InvalidInput, NotFound, VersionConflict

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _plan(app, *keys, milestone="M1"):
    _call(app, "create_milestone", SLUG, {"key": milestone, "title": milestone})
    for k in keys:
        _call(app, "create_sprint", SLUG, {
            "key": k, "name": f"Sprint {k}", "start_date": "2027-01-04",
            "end_date": "2027-01-15", "milestone": milestone})


def _task(app, **kw):
    return _call(app, "create_task", SLUG, {"title": "t", **kw})


def _patch(app, ident, patch, if_match=None):
    return _call(app, "update_task", SLUG, ident, patch, if_match)


def _hist(app, pubid):
    return _call(app, "list_sprint_memberships", SLUG, "task", pubid)


def _pointers(app, sprint_key=None):
    """DynamoDB only: the SPITEM# pointer SKs (of one sprint, or all)."""
    prefix = K.sprint_item_prefix(sprint_key) if sprint_key else "SPITEM#"
    rows = app._dynamo_table.query(
        KeyConditionExpression=Key("PK").eq(K.pk(SLUG)) & Key("SK").begins_with(prefix),
        ConsistentRead=True)["Items"]
    return sorted(r["SK"] for r in rows)


def _assert_pointer_matches(app, task):
    if app._backend != "dynamodb":
        return
    mine = [sk for sk in _pointers(app) if sk.endswith(task.public_id)]
    want = ([K.sprint_item_sk(task.sprint_key, "task", task.public_id)]
            if task.sprint_key else [])
    assert mine == want


def _code(ei):
    return getattr(ei.value, "code", None)


# --------------------------------------------------------------------------- #
# create
# --------------------------------------------------------------------------- #
def test_create_in_a_sprint(app, project):
    _plan(app, "S1")
    t = _task(app, sprint="S1")
    assert t.sprint_key == "S1" and t.sprint_entered_at is not None
    assert t.sprint_entered_at.tzinfo is not None
    got = _call(app, "get_task", SLUG, t.public_id)
    assert (got.sprint_key, got.sprint_entered_at) == ("S1", t.sprint_entered_at)
    row = _call(app, "list_tasks", SLUG, {"limit": 10, "offset": 0})[0]
    assert (row.sprint_key, row.sprint_entered_at) == ("S1", t.sprint_entered_at)
    assert _hist(app, t.public_id) == []
    _assert_pointer_matches(app, got)


def test_create_without_a_sprint_and_by_public_id(app, project):
    _plan(app, "S1")
    assert _task(app).sprint_key is None
    assert _task(app, sprint=None).sprint_key is None
    sid = _call(app, "get_sprint", SLUG, "S1").public_id
    assert _task(app, sprint=sid).sprint_key == "S1"


def test_create_in_backlog_creates_it_once(app, project):
    a = _task(app, sprint="backlog")
    b = _task(app, sprint="backlog")
    assert a.sprint_key == b.sprint_key == "backlog"
    assert [s.key for s in _call(app, "list_sprints", SLUG)] == ["backlog"]


@pytest.mark.parametrize("ref", ["nope", "BACKLOG", "11111111-1111-4111-8111-111111111111"])
def test_create_in_an_unknown_sprint_is_404_and_writes_nothing(app, project, ref):
    _plan(app, "S1")
    with pytest.raises(NotFound) as ei:
        _task(app, sprint=ref)
    assert str(ei.value) == "Sprint not found."
    assert _call(app, "list_tasks", SLUG, {"limit": 10, "offset": 0}) == []


@pytest.mark.parametrize("ref", ["a#b", "", 5, "S\n"])
def test_malformed_sprint_ref_is_invalid_input(app, project, ref):
    with pytest.raises(InvalidInput):
        _task(app, sprint=ref)


def test_create_in_a_cancelled_sprint_is_sprint_not_open(app, project):
    _plan(app, "S1")
    _call(app, "cancel_sprint", SLUG, "S1")
    with pytest.raises(SP.SprintConflict) as ei:
        _task(app, sprint="S1")
    assert _code(ei) == "sprint_not_open" and ei.value.details == {"sprint": "S1"}
    assert _call(app, "list_tasks", SLUG, {"limit": 10, "offset": 0}) == []
    if app._backend == "dynamodb":
        assert _pointers(app) == []


def test_active_sprint_can_be_joined(app, project):
    _plan(app, "S1")
    _call(app, "start_sprint", SLUG, "S1")
    assert _task(app, sprint="S1").sprint_key == "S1"


# --------------------------------------------------------------------------- #
# moves and history
# --------------------------------------------------------------------------- #
def test_move_writes_one_closed_interval(app, project):
    _plan(app, "S1", "S2")
    t = _task(app, key="T-1", sprint="S1")
    moved = _patch(app, t.public_id, {"sprint": "S2"}, str(t.version))
    assert moved.sprint_key == "S2" and moved.version == t.version + 1
    assert moved.sprint_entered_at > t.sprint_entered_at
    [iv] = _hist(app, t.public_id)
    assert (iv.entity_type, iv.entity_pubid, iv.entity_key, iv.sprint_key,
            iv.left_reason, iv.to_sprint_key, iv.entity_version) == (
        "task", t.public_id, "T-1", "S1", "moved", "S2", t.version)
    assert iv.sprint_pubid == _call(app, "get_sprint", SLUG, "S1").public_id
    assert iv.joined_at == t.sprint_entered_at
    assert iv.left_at == moved.sprint_entered_at
    assert (iv.actor_sub, iv.actor_label) == (None, None)
    _assert_pointer_matches(app, moved)
    if app._backend == "dynamodb":
        assert _pointers(app, "S1") == []


def test_remove_and_rejoin(app, project):
    _plan(app, "S1")
    t = _task(app, sprint="S1")
    out = _patch(app, t.public_id, {"sprint": None})
    assert (out.sprint_key, out.sprint_entered_at) == (None, None)
    _assert_pointer_matches(app, out)
    back = _patch(app, t.public_id, {"sprint": "S1"})
    assert back.sprint_key == "S1"
    _assert_pointer_matches(app, back)
    rows = _hist(app, t.public_id)
    assert [(r.sprint_key, r.left_reason, r.to_sprint_key) for r in rows] == [
        ("S1", "removed", None)]
    # A null on a task in no sprint changes nothing.
    other = _task(app)
    assert _patch(app, other.public_id, {"sprint": None}).sprint_key is None
    assert _hist(app, other.public_id) == []


def test_same_sprint_is_a_no_op_even_when_it_is_no_longer_open(app, project):
    _plan(app, "S1")
    # Done, so the cancel's sweep (SPRINT-9) leaves it in the cancelled sprint.
    t = _task(app, sprint="S1", status="done")
    _call(app, "cancel_sprint", SLUG, "S1")
    out = _patch(app, t.public_id, {"sprint": "S1", "title": "renamed"})
    assert (out.sprint_key, out.sprint_entered_at, out.title) == (
        "S1", t.sprint_entered_at, "renamed")
    assert _hist(app, t.public_id) == []
    # Leaving a sprint that is no longer open is allowed.
    assert _patch(app, t.public_id, {"sprint": None}).sprint_key is None


def test_move_into_a_closed_sprint_is_refused_and_writes_nothing(app, project):
    _plan(app, "S1", "S2")
    t = _task(app, sprint="S1")
    _call(app, "cancel_sprint", SLUG, "S2")
    with pytest.raises(SP.SprintConflict) as ei:
        _patch(app, t.public_id, {"sprint": "S2", "title": "x"})
    assert _code(ei) == "sprint_not_open"
    now = _call(app, "get_task", SLUG, t.public_id)
    assert (now.sprint_key, now.version, now.title) == ("S1", t.version, "t")
    assert _hist(app, t.public_id) == []
    _assert_pointer_matches(app, now)


def test_error_order_404_then_412_then_not_open(app, project):
    _plan(app, "S1", "S2")
    t = _task(app)
    _patch(app, t.public_id, {"title": "bump"})
    with pytest.raises(NotFound):
        _patch(app, t.public_id, {"sprint": "nope"}, str(t.version))
    _call(app, "cancel_sprint", SLUG, "S2")
    with pytest.raises(VersionConflict):
        _patch(app, t.public_id, {"sprint": "S2"}, str(t.version))
    with pytest.raises(SP.SprintConflict):
        _patch(app, t.public_id, {"sprint": "S2"}, str(t.version + 1))


def test_owner_guard_applies_to_a_move(app, project):
    """lease_not_held comes BEFORE sprint_not_open (S1 is cancelled)."""
    from app.storage.errors import LeaseNotHeld
    _plan(app, "S1")
    t = _task(app)
    _patch(app, t.public_id, {"owner": "alice"})
    _call(app, "cancel_sprint", SLUG, "S1")
    with pytest.raises(LeaseNotHeld):
        _call(app, "update_task", SLUG, t.public_id, {"sprint": "S1"}, None,
              agent="bob", require_owner=True)
    assert _call(app, "get_task", SLUG, t.public_id).sprint_key is None


def test_lifecycle_writes_keep_the_sprint(app, project):
    _plan(app, "S1")
    t = _task(app, sprint="S1")
    with app.app_context():
        claimed = app.storage.claim_next(SLUG, "agent-a").result
    assert claimed.public_id == t.public_id and claimed.sprint_key == "S1"
    done = _call(app, "complete_task", SLUG, t.public_id, {}, None, agent="agent-a")
    assert done.sprint_key == "S1" and done.sprint_entered_at == t.sprint_entered_at
    u = _task(app, sprint="S1")
    with app.app_context():
        app.storage.claim_next(SLUG, "agent-b")
    rel = _call(app, "release_task", SLUG, u.public_id, "todo", agent="agent-b")
    st = _call(app, "set_status", SLUG, u.public_id, "blocked", None, False, None)
    assert rel.sprint_key == st.sprint_key == "S1"
    assert st.sprint_entered_at == u.sprint_entered_at
    assert _hist(app, t.public_id) == [] and _hist(app, u.public_id) == []
    _assert_pointer_matches(app, st)


def test_change_snapshot_carries_the_sprint(app, project):
    _plan(app, "S1")
    t = _task(app, sprint="S1")
    changes = _call(app, "list_changes", SLUG, 0, 100)
    snap = [c.snapshot for c in changes if c.entity_pubid == t.public_id][-1]
    assert snap["sprint"] == "S1" and snap["sprint_entered_at"]
    _patch(app, t.public_id, {"sprint": None})
    changes = _call(app, "list_changes", SLUG, 0, 100)
    snap = [c.snapshot for c in changes if c.entity_pubid == t.public_id][-1]
    assert (snap["sprint"], snap["sprint_entered_at"]) == (None, None)


# --------------------------------------------------------------------------- #
# delete (L6)
# --------------------------------------------------------------------------- #
def test_delete_closes_the_interval_and_removes_the_pointer(app, project):
    _plan(app, "S1")
    t = _task(app, sprint="S1")
    keep = _task(app, sprint="S1")
    _call(app, "delete_task", SLUG, t.public_id)
    [iv] = _hist(app, t.public_id)
    assert (iv.sprint_key, iv.left_reason, iv.to_sprint_key, iv.entity_version) == (
        "S1", "deleted", None, t.version)
    if app._backend == "dynamodb":
        assert _pointers(app, "S1") == [K.sprint_item_sk("S1", "task", keep.public_id)]
    # A task in no sprint deletes without history.
    plain = _task(app)
    _call(app, "delete_task", SLUG, plain.public_id)
    assert _hist(app, plain.public_id) == []


def test_project_delete_takes_history(app, client, project):
    _plan(app, "S1", "S2")
    t = _task(app, sprint="S1")
    _patch(app, t.public_id, {"sprint": "S2"})
    assert client.delete(API).status_code == 204
    assert client.post("/api/v1/projects", json={"slug": SLUG, "name": "x"}).status_code == 201
    assert _hist(app, t.public_id) == []
    if app._backend == "dynamodb":
        assert _pointers(app) == []
        raw = app._dynamo_table.query(
            KeyConditionExpression=Key("PK").eq(K.pk(SLUG)) & Key("SK").begins_with("SPHIST#"),
            ConsistentRead=True)["Items"]
        assert raw == []


def test_another_projects_sprint_cannot_be_joined(app, client, project):
    """security P3: a sprint of project B (by key or public_id) is a 404 for a
    task of project A, and nothing is written."""
    _plan(app, "S1")
    assert client.post("/api/v1/projects", json={"slug": "other", "name": "o"}).status_code == 201
    _call(app, "create_milestone", "other", {"key": "MB", "title": "MB"})
    b = _call(app, "create_sprint", "other", {
        "key": "SB", "name": "SB", "start_date": "2027-01-04", "end_date": "2027-01-15",
        "milestone": "MB"})
    t = _task(app, sprint="S1")
    for ref in ("SB", b.public_id):
        with pytest.raises(NotFound):
            _task(app, sprint=ref)
        with pytest.raises(NotFound):
            _patch(app, t.public_id, {"sprint": ref})
    assert _call(app, "get_task", SLUG, t.public_id).sprint_key == "S1"
    assert len(_call(app, "list_tasks", SLUG, {"limit": 10, "offset": 0})) == 1
    assert _hist(app, t.public_id) == []
    _assert_pointer_matches(app, _call(app, "get_task", SLUG, t.public_id))


# --------------------------------------------------------------------------- #
# concurrency
# --------------------------------------------------------------------------- #
N = 5


def test_concurrent_moves_leave_a_contiguous_history(app, project):
    keys = [f"S{i}" for i in range(N)]
    _plan(app, *keys)
    t = _task(app)
    barrier = threading.Barrier(N)
    errors = []

    def worker(i):
        try:
            with app.app_context():
                barrier.wait(timeout=30)
                app.storage.update_task(SLUG, t.public_id, {"sprint": keys[i]}, None)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)
    assert not errors, errors
    final = _call(app, "get_task", SLUG, t.public_id)
    assert final.version == t.version + N
    rows = _hist(app, t.public_id)
    assert len(rows) == N - 1
    chain = [r.sprint_key for r in rows] + [final.sprint_key]
    assert sorted(chain) == sorted(keys)  # each sprint was joined exactly once
    for a, b in zip(rows, rows[1:]):
        assert a.to_sprint_key == b.sprint_key and a.left_at <= b.joined_at
    assert rows[-1].to_sprint_key == final.sprint_key
    _assert_pointer_matches(app, final)
    if app._backend == "dynamodb":
        assert len([sk for sk in _pointers(app) if sk.endswith(t.public_id)]) == 1


def _private_dynamo_backend(app):
    return type(app.storage)(table=app.storage.table_name)


@pytest.mark.parametrize("path", ["create", "patch"])
def test_dynamo_sprint_cancelled_after_the_read_refuses_the_join(app, project, path):
    """Deterministic: the sprint is cancelled between the adapter's read of it
    and its transaction, so only the ConditionCheck can refuse the join."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB condition path (Postgres holds the sprint FOR SHARE)")
    _plan(app, "S1")
    t = _task(app)
    mover = _private_dynamo_backend(app)
    real = mover._join_sprint_item

    def interleave(slug, pid, ref):
        it = real(slug, pid, ref)
        with app.app_context():
            app.storage.cancel_sprint(SLUG, "S1")
        return it
    mover._join_sprint_item = interleave
    with app.app_context():
        with pytest.raises(SP.SprintConflict) as ei:
            if path == "create":
                mover.create_task(SLUG, {"title": "late", "sprint": "S1"})
            else:
                mover.update_task(SLUG, t.public_id, {"sprint": "S1"}, None)
    assert _code(ei) == "sprint_not_open"
    assert _pointers(app) == []
    assert _call(app, "get_task", SLUG, t.public_id).version == t.version


def test_dynamo_lost_version_guard_outranks_the_sprint_check(app, project):
    """reliability P1: the task's version moves AND the sprint is cancelled
    between the attempt's read and its transaction. With If-Match the lost
    guard wins: 412 (as Postgres, which checks the version first), not 409."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation classification")
    _plan(app, "S1")
    t = _task(app)
    mover = _private_dynamo_backend(app)
    real = mover._sprint_move_plan
    fired = []

    def interleave(*a, **kw):
        out = real(*a, **kw)
        if not fired:
            fired.append(1)
            with app.app_context():
                app.storage.update_task(SLUG, t.public_id, {"title": "racer"}, None)
                app.storage.cancel_sprint(SLUG, "S1")
        return out
    mover._sprint_move_plan = interleave
    with app.app_context():
        with pytest.raises(VersionConflict):
            mover.update_task(SLUG, t.public_id, {"sprint": "S1"}, str(t.version))
    assert fired and _pointers(app) == []


def _fail_once_at_sprint_check(mover, code):
    """Wrap ``_transact_raw`` of a PRIVATE adapter: the first transaction that
    carries a join ConditionCheck is cancelled with ``code`` at exactly that
    action's index (and None elsewhere), as DynamoDB reports it."""
    from app.storage.errors import Conflict
    real = mover._transact_raw
    state = {"seen": None}

    def wrapped(actions, **kw):  # kw: client_request_token (26b8439e)
        idx = [i for i, a in enumerate(actions)
               if a.get("ConditionCheck", {}).get("Key", {}).get("SK", {}).get("S", "")
               .startswith("SPRINT#")]
        if idx and state["seen"] is None:
            state["seen"] = (idx[0], len(actions))
            exc = Conflict("transaction condition failed")
            exc.cancellation_reasons = [{"Code": code if i == idx[0] else "None"}
                                        for i in range(len(actions))]
            raise exc
        return real(actions, **kw)
    mover._transact_raw = wrapped
    return state


@pytest.mark.parametrize("path", ["create", "patch"])
def test_dynamo_transient_conflict_on_the_sprint_item_is_retried(app, project, path):
    """data-reviewer P1: concurrent joins ConditionCheck ONE sprint item, so
    real DynamoDB cancels some with TransactionConflict. That is transient:
    retried, never a 409 (Postgres FOR SHARE locks do not conflict)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation classification")
    _plan(app, "S1")
    t = _task(app)
    mover = _private_dynamo_backend(app)
    state = _fail_once_at_sprint_check(mover, "TransactionConflict")
    with app.app_context():
        out = (mover.create_task(SLUG, {"title": "x", "sprint": "S1"}) if path == "create"
               else mover.update_task(SLUG, t.public_id, {"sprint": "S1"}, None))
    assert state["seen"] and out.sprint_key == "S1"
    _assert_pointer_matches(app, out)


def test_dynamo_sprint_check_is_classified_past_status_actions(app, project):
    """reliability T2: a PATCH that also changes status carries the interval
    Put before the sprint actions; the ConditionCheck's failure must still be
    recognised at its real index (kills an index that ignores them)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation classification")
    _plan(app, "S1")
    t = _task(app)
    mover = _private_dynamo_backend(app)
    state = _fail_once_at_sprint_check(mover, "ConditionalCheckFailed")
    with app.app_context():
        with pytest.raises(SP.SprintConflict) as ei:
            mover.update_task(SLUG, t.public_id,
                              {"sprint": "S1", "status": "in_progress"}, None)
    assert _code(ei) == "sprint_not_open" and state["seen"][0] > 2  # item, change, interval


@pytest.mark.postgres_only
def test_postgres_update_holds_the_sprint_until_commit(app, project):
    """reliability T3, end to end: inside update_task (after the join, before
    the commit) a second connection cannot take the sprint FOR UPDATE."""
    import sqlalchemy as sa

    from app.extensions import db
    _plan(app, "S1")
    t = _task(app)
    mover = type(app.storage)()
    real = mover._move_task_sprint
    blocked = []

    def probe(*a, **kw):
        eng = sa.create_engine(db.engine.url)
        try:
            with eng.connect() as other:
                other.execute(sa.text("SET lock_timeout = '300ms'"))
                try:
                    other.execute(sa.text(
                        "SELECT 1 FROM sprints WHERE key = 'S1' FOR UPDATE"))
                except sa.exc.OperationalError:
                    blocked.append(1)
        finally:
            eng.dispose()
        return real(*a, **kw)
    mover._move_task_sprint = probe
    with app.app_context():
        out = mover.update_task(SLUG, t.public_id, {"sprint": "S1"}, None)
    assert blocked == [1] and out.sprint_key == "S1"


def test_clock_step_back_keeps_history_monotonic(app, project, monkeypatch):
    """reliability P3: a move stamped earlier than the interval it closes uses
    the old joined_at for both ends, so history never inverts."""
    from datetime import timedelta

    from app.storage import sprint_membership
    _plan(app, "S1", "S2")
    t = _task(app, sprint="S1")
    real = sprint_membership.move_time
    monkeypatch.setattr(sprint_membership, "move_time",
                        lambda now, old: real(now - timedelta(hours=1), old))
    moved = _patch(app, t.public_id, {"sprint": "S2"})
    [iv] = _hist(app, t.public_id)
    assert iv.left_at == iv.joined_at == moved.sprint_entered_at == t.sprint_entered_at


@pytest.mark.postgres_only
def test_postgres_join_holds_the_sprint_against_a_cancel(app, project):
    """The join's FOR SHARE makes a concurrent cancel wait for the commit."""
    import sqlalchemy as sa

    from app.extensions import db
    _plan(app, "S1")
    t = _task(app)
    with app.app_context():
        project_row = app.storage._project(SLUG)
        app.storage._join_sprint_row(project_row, SLUG, "S1")  # FOR SHARE, uncommitted
        eng = sa.create_engine(db.engine.url)
        with eng.connect() as other:
            other.execute(sa.text("SET lock_timeout = '300ms'"))
            with pytest.raises(sa.exc.OperationalError):
                other.execute(sa.text(
                    "SELECT 1 FROM sprints WHERE key = 'S1' FOR UPDATE"))
        eng.dispose()
        db.session.rollback()
    assert _patch(app, t.public_id, {"sprint": "S1"}).sprint_key == "S1"


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def test_http_create_patch_and_list(app, client, project):
    _plan(app, "S1", "S2")
    r = client.post(f"{API}/tasks", json={"title": "a", "sprint": "S1"})
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    assert body["sprint"] == "S1" and body["sprint_entered_at"].endswith("+00:00")
    pid = body["public_id"]
    r = client.patch(f"{API}/tasks/{pid}", json={"sprint": "S2"},
                     headers={"If-Match": f'"v{body["version"]}"'})
    assert r.status_code == 200 and r.get_json()["sprint"] == "S2"
    rows = client.get(f"{API}/tasks").get_json()
    assert [row["sprint"] for row in rows] == ["S2"]
    r = client.patch(f"{API}/tasks/{pid}", json={"sprint": None})
    assert r.status_code == 200 and r.get_json()["sprint"] is None
    assert client.get(f"{API}/tasks/{pid}").get_json()["sprint_entered_at"] is None


def test_http_errors(app, client, project):
    _plan(app, "S1")
    _call(app, "cancel_sprint", SLUG, "S1")
    r = client.post(f"{API}/tasks", json={"title": "a", "sprint": "S1"})
    assert r.status_code == 409
    assert (r.get_json()["code"], r.get_json()["sprint"]) == ("sprint_not_open", "S1")
    assert client.post(f"{API}/tasks", json={"title": "a", "sprint": "nope"}).status_code == 404
    assert client.post(f"{API}/tasks", json={"title": "a", "sprint": "a#b"}).status_code == 422
    assert client.post(f"{API}/tasks", json={"title": "a", "sprint": 5}).status_code == 422


def test_openapi_documents_the_field(client):
    spec = client.get("/openapi.json").get_json()["components"]["schemas"]
    for name in ("TaskIn", "TaskPatch"):
        assert "sprint_not_open" in spec[name]["properties"]["sprint"]["description"]
    assert spec["TaskOut"]["properties"]["sprint"]["readOnly"] is True
    assert "sprint_entered_at" in spec["TaskOut"]["properties"]


# --------------------------------------------------------------------------- #
# keys and migration
# --------------------------------------------------------------------------- #
def test_membership_keys_keep_their_trailing_hash():
    pub = "11111111-1111-4111-8111-111111111111"
    assert K.sprint_item_prefix("S1") == "SPITEM#S1#"
    assert K.sprint_item_prefix("S1", "task") == "SPITEM#S1#T#"
    assert not K.sprint_item_sk("S10", "task", pub).startswith(K.sprint_item_prefix("S1"))
    assert K.sprint_hist_prefix("task", pub).endswith("#")
    for bad in ("a#b", ""):
        with pytest.raises(InvalidInput):
            K.sprint_item_prefix(bad)
    with pytest.raises(ValueError):
        K.sprint_item_sk("S1", "task", "not-a-uuid")
    for sk in (K.sprint_item_prefix("S1"), K.sprint_hist_prefix("task", pub)):
        assert not sk.startswith(K.sprint_prefix()) and not sk.startswith("SPACTIVE")
    assert set(SM.LEFT_REASONS) == {"moved", "carried_over", "sprint_cancelled",
                                    "removed", "deleted", "backfill"}


@pytest.mark.postgres_only
def test_migration_round_trip(app, monkeypatch):
    import os
    import uuid

    import sqlalchemy as sa
    from alembic import command
    from alembic.config import Config

    base = sa.engine.make_url(os.environ.get("TEST_DATABASE_URL")
                              or app.config["SQLALCHEMY_DATABASE_URI"])
    name = f"{base.database}_q19_{uuid.uuid4().hex[:8]}"
    admin = sa.create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            c.execute(sa.text(f'CREATE DATABASE "{name}"'))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"cannot create a scratch database: {exc}")
    url = base.set(database=name)
    try:
        from app.config import Config as AppConfig
        monkeypatch.setattr(AppConfig, "SQLALCHEMY_DATABASE_URI",
                            url.render_as_string(hide_password=False))
        monkeypatch.setenv("STORAGE_BACKEND", "postgres")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = Config()
        cfg.set_main_option("script_location", os.path.join(root, "migrations"))
        command.upgrade(cfg, "q19tasksprints")
        eng = sa.create_engine(url)
        insp = sa.inspect(eng)
        assert "sprint_memberships" in insp.get_table_names()
        assert {"sprint_id", "sprint_entered_at"} <= {c["name"] for c in insp.get_columns("tasks")}
        from app.extensions import db
        q = sa.text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'sprint_memberships'::regclass "
                    "OR (conrelid = 'tasks'::regclass AND conname LIKE '%sprint%')")
        with eng.connect() as conn:
            migrated = sorted(conn.execute(q).all())
        with app.app_context():
            fixture = sorted(db.session.execute(q).all())
        assert [r[1] for r in migrated] == [r[1] for r in fixture] and len(migrated) >= 7
        # The documented rollback (stamp, leave the schema) then roll forward.
        command.stamp(cfg, "s18clientaudit")
        command.upgrade(cfg, "q19tasksprints")
        command.downgrade(cfg, "s18clientaudit")
        insp = sa.inspect(eng)
        assert "sprint_memberships" not in insp.get_table_names()
        assert "sprint_id" not in {c["name"] for c in insp.get_columns("tasks")}
        command.upgrade(cfg, "q19tasksprints")
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
