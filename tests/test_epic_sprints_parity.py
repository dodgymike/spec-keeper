"""SPRINT-6: an epic's SET of sprints on both backends (``SPRINTS_DEEPDIVE.md``
§3 L1, §4.4, §5.2).

Epics carry no version, so membership changes only through the idempotent
add/remove calls (and the optional ``sprints`` list on create), never through
PATCH. Runs on Postgres and DynamoDB Local via the parametrised ``app`` fixture:
idempotency, the open-sprint rule, history on remove, the change snapshot,
concurrent adds of different sprints (no lost update), HTTP, and the migration.
"""
from __future__ import annotations

import threading

import pytest
from boto3.dynamodb.conditions import Key

from app.storage import keys as K
from app.storage import sprints as SP
from app.storage.errors import InvalidInput, NotFound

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


def _epic(app, key="E1", **kw):
    return _call(app, "create_epic", SLUG, {"key": key, "title": key, **kw})


def _hist(app, pubid):
    return _call(app, "list_sprint_memberships", SLUG, "epic", pubid)


def _pointers(app, epic_pubid):
    rows = app._dynamo_table.query(
        KeyConditionExpression=Key("PK").eq(K.pk(SLUG)) & Key("SK").begins_with("SPITEM#"),
        ConsistentRead=True)["Items"]
    return sorted(r["sprint_key"] for r in rows if r["SK"].endswith("#E#" + epic_pubid))


def _assert_pointers(app, epic):
    if app._backend == "dynamodb":
        assert _pointers(app, epic.public_id) == list(epic.sprints)


def _code(ei):
    return getattr(ei.value, "code", None)


def test_new_epic_has_no_sprints(app, project):
    e = _epic(app)
    assert e.sprints == [] and _call(app, "get_epic", SLUG, "E1").sprints == []


def test_add_is_idempotent_and_sorted(app, project):
    _plan(app, "S2", "S1")
    _epic(app)
    a = _call(app, "add_epic_sprint", SLUG, "E1", "S2")
    b = _call(app, "add_epic_sprint", SLUG, "E1", "S1")
    again = _call(app, "add_epic_sprint", SLUG, "E1", "S1")
    assert a.sprints == ["S2"] and b.sprints == again.sprints == ["S1", "S2"]
    assert _call(app, "get_epic", SLUG, "E1").sprints == ["S1", "S2"]
    assert [e.sprints for e in _call(app, "list_epics", SLUG)] == [["S1", "S2"]]
    _assert_pointers(app, again)
    assert _hist(app, again.public_id) == []


def test_add_by_public_id_and_backlog(app, project):
    _plan(app, "S1")
    _epic(app)
    sid = _call(app, "get_sprint", SLUG, "S1").public_id
    assert _call(app, "add_epic_sprint", SLUG, "E1", sid).sprints == ["S1"]
    assert _call(app, "add_epic_sprint", SLUG, "E1", "backlog").sprints == ["S1", "backlog"]


def test_add_refuses_a_closed_sprint_unless_already_a_member(app, project):
    _plan(app, "S1", "S2")
    _epic(app)
    _call(app, "add_epic_sprint", SLUG, "E1", "S1")
    _call(app, "cancel_sprint", SLUG, "S1")
    _call(app, "cancel_sprint", SLUG, "S2")
    assert _call(app, "add_epic_sprint", SLUG, "E1", "S1").sprints == ["S1"]
    with pytest.raises(SP.SprintConflict) as ei:
        _call(app, "add_epic_sprint", SLUG, "E1", "S2")
    assert _code(ei) == "sprint_not_open"
    e = _call(app, "get_epic", SLUG, "E1")
    assert e.sprints == ["S1"]
    _assert_pointers(app, e)


def test_errors_order(app, project):
    _plan(app, "S1")
    _epic(app)
    with pytest.raises(NotFound) as ei:
        _call(app, "add_epic_sprint", SLUG, "nope", "nope")
    assert "Epic" in str(ei.value)
    with pytest.raises(InvalidInput):
        _call(app, "add_epic_sprint", SLUG, "E1", "a#b")
    with pytest.raises(NotFound) as ei:
        _call(app, "add_epic_sprint", SLUG, "E1", "nope")
    assert str(ei.value) == "Sprint not found."
    with pytest.raises(NotFound):
        _call(app, "remove_epic_sprint", SLUG, "E1", "nope")
    with pytest.raises(NotFound):  # the backlog was never created
        _call(app, "remove_epic_sprint", SLUG, "E1", "backlog")


def test_remove_writes_history_and_is_idempotent(app, project):
    _plan(app, "S1", "S2")
    e = _epic(app, sprints=["S1", "S2"])
    assert e.sprints == ["S1", "S2"]
    out = _call(app, "remove_epic_sprint", SLUG, "E1", "S1")
    assert out.sprints == ["S2"]
    again = _call(app, "remove_epic_sprint", SLUG, "E1", "S1")
    assert again.sprints == ["S2"]
    [iv] = _hist(app, e.public_id)
    assert (iv.entity_type, iv.entity_key, iv.sprint_key, iv.left_reason,
            iv.to_sprint_key, iv.entity_version) == ("epic", "E1", "S1", "removed", None, None)
    assert iv.sprint_pubid == _call(app, "get_sprint", SLUG, "S1").public_id
    assert iv.left_at >= iv.joined_at
    _assert_pointers(app, again)
    # Leaving a sprint that is no longer open is allowed; the last one empties the set.
    _call(app, "cancel_sprint", SLUG, "S2")
    assert _call(app, "remove_epic_sprint", SLUG, "E1", "S2").sprints == []
    assert len(_hist(app, e.public_id)) == 2
    _assert_pointers(app, _call(app, "get_epic", SLUG, "E1"))


def test_create_with_sprints_rules(app, project):
    _plan(app, "S1", "S2")
    _call(app, "cancel_sprint", SLUG, "S2")
    with pytest.raises(SP.SprintConflict):
        _epic(app, sprints=["S1", "S2"])
    with pytest.raises(NotFound):
        _epic(app, sprints=["nope"])
    with pytest.raises(InvalidInput):
        _epic(app, sprints=[None])
    assert _call(app, "list_epics", SLUG) == []
    sid = _call(app, "get_sprint", SLUG, "S1").public_id
    e = _epic(app, sprints=["S1", sid, "S1"])
    assert e.sprints == ["S1"]
    _assert_pointers(app, e)


def test_patch_keeps_sprints_and_does_not_accept_them(app, client, project):
    _plan(app, "S1")
    _epic(app, sprints=["S1"])
    assert _call(app, "update_epic", SLUG, "E1", {"title": "x"}).sprints == ["S1"]
    r = client.patch(f"{API}/epics/E1", json={"sprints": []})
    assert r.status_code == 422
    assert _call(app, "get_epic", SLUG, "E1").sprints == ["S1"]


def test_change_snapshot_carries_sprints(app, project):
    _plan(app, "S1")
    e = _epic(app)
    _call(app, "add_epic_sprint", SLUG, "E1", "S1")
    snaps = [c.snapshot for c in _call(app, "list_changes", SLUG, 0, 100)
             if c.entity_pubid == e.public_id]
    assert snaps[0]["sprints"] == [] and snaps[-1]["sprints"] == ["S1"]
    n = len(snaps)
    _call(app, "add_epic_sprint", SLUG, "E1", "S1")  # no-op writes no change
    assert len([c for c in _call(app, "list_changes", SLUG, 0, 100)
                if c.entity_pubid == e.public_id]) == n


N = 5


def test_concurrent_adds_of_different_sprints_lose_nothing(app, project):
    keys = [f"S{i}" for i in range(N)]
    _plan(app, *keys)
    _epic(app)
    barrier = threading.Barrier(N)
    errors = []

    def worker(i):
        try:
            with app.app_context():
                barrier.wait(timeout=30)
                app.storage.add_epic_sprint(SLUG, "E1", keys[i])
                if i % 2:
                    app.storage.update_epic(SLUG, "E1", {"title": f"t{i}"})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)
    assert not errors, errors
    e = _call(app, "get_epic", SLUG, "E1")
    assert e.sprints == sorted(keys)
    _assert_pointers(app, e)
    last = [c.snapshot for c in _call(app, "list_changes", SLUG, 0, 1000)
            if c.entity_pubid == e.public_id][-1]
    assert last["sprints"] == sorted(keys)


def test_concurrent_add_and_remove_of_one_sprint_stay_consistent(app, project):
    _plan(app, "S1")
    _epic(app)
    barrier = threading.Barrier(N)
    errors = []

    def worker(i):
        try:
            with app.app_context():
                barrier.wait(timeout=30)
                if i % 2:
                    app.storage.remove_epic_sprint(SLUG, "E1", "S1")
                else:
                    app.storage.add_epic_sprint(SLUG, "E1", "S1")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)
    assert not errors, errors
    e = _call(app, "get_epic", SLUG, "E1")
    _assert_pointers(app, e)
    rows = _hist(app, e.public_id)
    for a, b in zip(rows, rows[1:]):
        assert a.left_at <= b.joined_at
    snaps = [c.snapshot for c in _call(app, "list_changes", SLUG, 0, 1000)
             if c.entity_pubid == e.public_id]
    assert snaps[-1]["sprints"] == e.sprints


def _private_dynamo_backend(app):
    return type(app.storage)(table=app.storage.table_name)


@pytest.mark.parametrize("path", ["create", "add"])
def test_dynamo_transient_conflict_on_the_sprint_item_is_retried(app, project, path):
    """Concurrent joins ConditionCheck ONE sprint item; a TransactionConflict
    there is transient: retried, never a 409 / duplicate-key (SPRINT-5
    data-reviewer P1, the epic twin)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation classification")
    from app.storage.errors import Conflict
    _plan(app, "S1")
    if path == "add":
        _epic(app)
    mover = _private_dynamo_backend(app)
    real = mover._transact_raw
    seen = []

    def wrapped(actions):
        idx = [i for i, a in enumerate(actions)
               if a.get("ConditionCheck", {}).get("Key", {}).get("SK", {}).get("S", "")
               .startswith("SPRINT#")]
        if idx and not seen:
            seen.append(idx[0])
            exc = Conflict("transaction condition failed")
            exc.cancellation_reasons = [{"Code": "TransactionConflict" if i == idx[0]
                                         else "None"} for i in range(len(actions))]
            raise exc
        return real(actions)
    mover._transact_raw = wrapped
    with app.app_context():
        out = (mover.create_epic(SLUG, {"key": "E1", "title": "e", "sprints": ["S1"]})
               if path == "create" else mover.add_epic_sprint(SLUG, "E1", "S1"))
    assert seen and out.sprints == ["S1"]
    _assert_pointers(app, out)


@pytest.mark.postgres_only
def test_postgres_create_keeps_every_sprint_locked_with_backlog_in_the_list(app, project):
    """reviewer P1: ``sprints: ["S1", "backlog"]`` must not let the backlog's
    own commit release S1's FOR SHARE before the epic insert commits."""
    import sqlalchemy as sa

    from app.extensions import db
    _plan(app, "S1")
    mover = type(app.storage)()
    real = mover._join_sprint_row
    probes = []

    def probe(project, slug, ref, **kw):
        row = real(project, slug, ref, **kw)
        if ref == "backlog":
            eng = sa.create_engine(db.engine.url)
            try:
                with eng.connect() as other:
                    other.execute(sa.text("SET lock_timeout = '300ms'"))
                    try:
                        other.execute(sa.text(
                            "SELECT 1 FROM sprints WHERE key = 'S1' FOR UPDATE"))
                        probes.append("free")
                    except sa.exc.OperationalError:
                        probes.append("held")
            finally:
                eng.dispose()
        return row
    mover._join_sprint_row = probe
    with app.app_context():
        e = mover.create_epic(SLUG, {"key": "E1", "title": "e", "sprints": ["S1", "backlog"]})
    assert e.sprints == ["S1", "backlog"] and probes == ["held"]


def test_another_projects_sprint_is_404(app, client, project):
    """security P3: by key or public_id, on add, remove and create."""
    _plan(app, "S1")
    _epic(app)
    assert client.post("/api/v1/projects", json={"slug": "other", "name": "o"}).status_code == 201
    _call(app, "create_milestone", "other", {"key": "MB", "title": "MB"})
    b = _call(app, "create_sprint", "other", {
        "key": "SB", "name": "SB", "start_date": "2027-01-04", "end_date": "2027-01-15",
        "milestone": "MB"})
    for ref in ("SB", b.public_id):
        with pytest.raises(NotFound):
            _call(app, "add_epic_sprint", SLUG, "E1", ref)
        with pytest.raises(NotFound):
            _call(app, "remove_epic_sprint", SLUG, "E1", ref)
        with pytest.raises(NotFound):
            _epic(app, "E2", sprints=[ref])
    assert _call(app, "get_epic", SLUG, "E1").sprints == []


@pytest.mark.parametrize("bad", ["S1%23X", "a%23b", "x" * 65, "%20"])
def test_malformed_sprint_in_the_path_is_4xx(app, client, project, bad):
    _plan(app, "S1")
    _epic(app, sprints=["S1"])
    r = client.delete(f"{API}/epics/E1/sprints/{bad}")
    assert 400 <= r.status_code < 500
    assert _call(app, "get_epic", SLUG, "E1").sprints == ["S1"]


def test_http_add_remove(app, client, project):
    _plan(app, "S1")
    assert client.post(f"{API}/epics", json={"key": "E1", "title": "e",
                                              "sprints": ["S1"]}).status_code == 201
    r = client.post(f"{API}/epics/E1/sprints", json={"sprint": "backlog"})
    assert r.status_code == 200 and r.get_json()["sprints"] == ["S1", "backlog"]
    r = client.delete(f"{API}/epics/E1/sprints/S1")
    assert r.status_code == 200 and r.get_json()["sprints"] == ["backlog"]
    assert client.delete(f"{API}/epics/E1/sprints/S1").status_code == 200
    assert client.get(f"{API}/epics").get_json()[0]["sprints"] == ["backlog"]
    _call(app, "cancel_sprint", SLUG, "S1")
    r = client.post(f"{API}/epics/E1/sprints", json={"sprint": "S1"})
    assert r.status_code == 409 and r.get_json()["code"] == "sprint_not_open"
    assert client.post(f"{API}/epics/E1/sprints", json={"sprint": None}).status_code == 422
    assert client.post(f"{API}/epics/E1/sprints", json={}).status_code == 422
    assert client.post(f"{API}/epics/nope/sprints", json={"sprint": "S1"}).status_code == 404
    assert client.delete(f"{API}/epics/E1/sprints/nope").status_code == 404
    many = [f"S{i}" for i in range(21)]
    assert client.post(f"{API}/epics", json={"key": "E2", "title": "e",
                                              "sprints": many}).status_code == 422


def test_project_delete_takes_epic_memberships(app, client, project):
    _plan(app, "S1")
    e = _epic(app, sprints=["S1"])
    _call(app, "remove_epic_sprint", SLUG, "E1", "S1")
    _epic(app, "E2", sprints=["S1"])  # a LIVE membership at delete time
    assert client.delete(API).status_code == 204
    assert client.post("/api/v1/projects", json={"slug": SLUG, "name": "x"}).status_code == 201
    assert _hist(app, e.public_id) == []
    _plan(app, "S1")
    assert _epic(app, "E2").sprints == []
    if app._backend == "dynamodb":
        raw = app._dynamo_table.query(
            KeyConditionExpression=Key("PK").eq(K.pk(SLUG)) & Key("SK").begins_with("SPITEM#"),
            ConsistentRead=True)["Items"]
        assert raw == []


@pytest.mark.postgres_only
def test_migration_round_trip(app, monkeypatch):
    import os
    import uuid

    import sqlalchemy as sa
    from alembic import command
    from alembic.config import Config

    base = sa.engine.make_url(os.environ.get("TEST_DATABASE_URL")
                              or app.config["SQLALCHEMY_DATABASE_URI"])
    name = f"{base.database}_r20_{uuid.uuid4().hex[:8]}"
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
        command.upgrade(cfg, "r20epicsprints")
        eng = sa.create_engine(url)
        assert "epic_sprints" in sa.inspect(eng).get_table_names()
        command.stamp(cfg, "q19tasksprints")  # the documented rollback
        command.upgrade(cfg, "r20epicsprints")
        command.downgrade(cfg, "q19tasksprints")
        assert "epic_sprints" not in sa.inspect(eng).get_table_names()
        command.upgrade(cfg, "r20epicsprints")
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
