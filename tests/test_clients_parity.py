"""CLIENT-2: client storage methods, identical on BOTH adapters.

No HTTP routes exist yet (CLIENT-3), so these call ``app.storage.<method>``
directly inside ``app.app_context()``. Override writes (CLIENT-4) do not exist
either: the tests seed ``client_id`` straight into the store, and the detach-vs-
override race simulates the future write the way it will be done (a Postgres
UPDATE under the composite FK; a DynamoDB TransactWriteItems that includes
``_attachment_condition_check``).
"""
from __future__ import annotations

import threading
import time
import uuid
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.storage import clients as CL
from app.storage import keys as K
from app.storage.errors import Conflict, NotFound

JOIN_TIMEOUT = 20


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _dyn(app):
    return app._backend == "dynamodb"


def _new_client(app, name="Acme", currency="GBP", **extra):
    with app.app_context():
        return app.storage.create_client({"name": name, "currency": currency, **extra})


@pytest.fixture
def world(app, client, project):
    """Project ``demo`` with an epic, a task and one client attached."""
    assert client.post(f"/api/v1/projects/{project}/epics",
                       json={"key": "E", "title": "Epic"}).status_code == 201
    r = client.post(f"/api/v1/projects/{project}/tasks",
                    json={"title": "T", "epic_key": "E"})
    assert r.status_code == 201, r.get_json()
    dto = _new_client(app)
    with app.app_context():
        app.storage.attach_client(project, dto.public_id)
    return SimpleNamespace(slug=project, cid=dto.public_id, task=r.get_json()["public_id"])


def _project_public_id(app, slug):
    if _dyn(app):
        return app._dynamo_table.get_item(
            Key={"PK": K.pk(slug), "SK": K.project_sk()})["Item"]["public_id"]
    from app.extensions import db
    with app.app_context():
        return str(db.session.execute(sa.text(
            "SELECT public_id FROM projects WHERE slug = :s"), {"s": slug}).scalar_one())


def _pg_ids(app, slug, cid):
    """(project int id, client int id) on Postgres."""
    from app.extensions import db
    with app.app_context():
        pid = db.session.execute(sa.text("SELECT id FROM projects WHERE slug = :s"),
                                 {"s": slug}).scalar_one()
        kid = db.session.execute(sa.text("SELECT id FROM clients WHERE public_id = :p"),
                                 {"p": cid}).scalar_one()
        return pid, kid


def _set_override(app, w, level, cid):
    """Write (or clear with None) a raw client_id on the project / epic / task."""
    if _dyn(app):
        key = {"project": (K.pk(w.slug), K.project_sk()),
               "epic": (K.pk(w.slug), K.epic_sk("E")),
               "task": (K.pk(w.slug), K.task_sk(w.task))}[level]
        t = app._dynamo_table
        if cid is None:
            t.update_item(Key={"PK": key[0], "SK": key[1]}, UpdateExpression="REMOVE client_id")
        else:
            t.update_item(Key={"PK": key[0], "SK": key[1]},
                          UpdateExpression="SET client_id = :c",
                          ExpressionAttributeValues={":c": cid})
        return
    from app.extensions import db
    with app.app_context():
        kid = None
        if cid is not None:
            kid = db.session.execute(sa.text("SELECT id FROM clients WHERE public_id = :p"),
                                     {"p": cid}).scalar_one()
        table, col = {"project": ("projects", "id"), "epic": ("epics", "project_id"),
                      "task": ("tasks", "project_id")}[level]
        db.session.execute(sa.text(
            f"UPDATE {table} SET client_id = :c WHERE {col} = "
            "(SELECT id FROM projects WHERE slug = :s)"), {"c": kid, "s": w.slug})
        db.session.commit()


def _att_count(app, cid):
    """Number of attachments of ``cid`` across all projects."""
    if _dyn(app):
        from boto3.dynamodb.conditions import Key
        return len(app._dynamo_table.query(
            IndexName=K.GSI5, ConsistentRead=False,
            KeyConditionExpression=Key("GSI5PK").eq(K.gsi5_client_projects_pk(cid)))["Items"])
    from app.extensions import db
    with app.app_context():
        return db.session.execute(sa.text(
            "SELECT count(*) FROM project_clients pc JOIN clients c ON c.id = pc.client_id "
            "WHERE c.public_id = :p"), {"p": cid}).scalar_one()


def _raw_att(app, slug, cid):
    return app._dynamo_table.get_item(
        Key={"PK": K.pk(slug), "SK": K.project_client_sk(cid)},
        ConsistentRead=True).get("Item")


def _names(dtos):
    return [d.name for d in dtos]


# --------------------------------------------------------------------------- #
# 1. CRUD
# --------------------------------------------------------------------------- #
def test_create_get_roundtrip(app):
    c = _new_client(app, name="  Acme Ltd  ", currency="EUR",
                    portal_settings={"show_hours": True})
    assert c.name == "Acme Ltd" and c.currency == "EUR"
    assert c.portal_settings == {"show_hours": True}
    assert c.archived_at is None and c.created_at and c.updated_at
    uuid.UUID(c.public_id)
    with app.app_context():
        got = app.storage.get_client(c.public_id)
    assert got.public_id == c.public_id and got.name == "Acme Ltd"
    assert got.portal_settings == {"show_hours": True}
    plain = _new_client(app, name="Plain")
    assert plain.portal_settings is None


def test_update_rename_currency_and_portal_settings(app):
    c = _new_client(app)
    with app.app_context():
        s = app.storage
        u = s.update_client(c.public_id, {"name": "Renamed"})
        assert u.name == "Renamed" and u.currency == "GBP"
        assert u.updated_at >= c.updated_at and u.created_at == c.created_at
        u = s.update_client(c.public_id, {"currency": "USD"})
        assert u.currency == "USD" and u.name == "Renamed"
        u = s.update_client(c.public_id, {"portal_settings": {"show_hours": True,
                                                              "show_amounts": True}})
        assert u.portal_settings == {"show_hours": True, "show_amounts": True}
        u = s.update_client(c.public_id, {"portal_settings": {"show_hours": False}})
        assert u.portal_settings == {"show_hours": False}
        u = s.update_client(c.public_id, {"portal_settings": None})
        assert u.portal_settings is None
        assert s.get_client(c.public_id).portal_settings is None
        assert s.get_client(c.public_id).name == "Renamed"
        # An empty patch is valid and changes no field.
        assert s.update_client(c.public_id, {}).name == "Renamed"


def test_list_ordering_and_archived_filter(app):
    made = {n: _new_client(app, name=n) for n in ("banana", "Cherry", "apple", "Apple")}
    with app.app_context():
        s = app.storage
        assert _names(s.list_clients()) == ["Apple", "apple", "banana", "Cherry"]
        s.archive_client(made["banana"].public_id)
        assert _names(s.list_clients()) == ["Apple", "apple", "Cherry"]
        assert _names(s.list_clients(include_archived=False)) == ["Apple", "apple", "Cherry"]
        assert _names(s.list_clients(include_archived=True)) == [
            "Apple", "apple", "banana", "Cherry"]


def test_archive_is_idempotent_and_never_deletes(app):
    c = _new_client(app)
    with app.app_context():
        s = app.storage
        first = s.archive_client(c.public_id)
        assert first.archived_at is not None
        time.sleep(0.02)
        second = s.archive_client(c.public_id)
        assert second == first                      # identical DTO, no updated_at bump
        assert s.get_client(c.public_id) == first   # still gettable
        assert not hasattr(s, "delete_client")
        # An archived client may still be renamed; it stays archived.
        u = s.update_client(c.public_id, {"name": "Old"})
        assert u.name == "Old" and u.archived_at == first.archived_at


# --------------------------------------------------------------------------- #
# 2. Validation -- identical, and before any write
# --------------------------------------------------------------------------- #
_BAD_CREATE = [
    {"name": "A", "currency": "gbp"}, {"name": "A", "currency": "GB"},
    {"name": "A", "currency": "GBPX"}, {"name": "A", "currency": ""},
    {"name": "A", "currency": "G1P"}, {"name": "A", "currency": None},
    {"name": "A", "currency": "GBP", "portal_settings": {"nope": True}},
    {"name": "A", "currency": "GBP", "portal_settings": {"show_hours": 1}},
    {"name": "A", "currency": "GBP", "portal_settings": {"show_hours": 0}},
    {"name": "A", "currency": "GBP", "portal_settings": {"show_hours": "true"}},
    {"name": "A", "currency": "GBP", "portal_settings": {"show_hours": None}},
    {"name": "A", "currency": "GBP", "portal_settings": {"show_hours": True,
                                                         "show_amounts": 1}},
    {"name": "A", "currency": "GBP", "portal_settings": {"show_amounts": True}},
    {"name": "A", "currency": "GBP", "portal_settings": {"show_hours": False,
                                                         "show_amounts": True}},
    {"name": "A", "currency": "GBP", "portal_settings": []},
    {"name": "A", "currency": "GBP", "portal_settings": "x"},
    {"name": "A", "currency": "GBP", "extra": 1},
    {"name": "A", "currency": "GBP", "archived_at": "2026-01-01"},
    {"currency": "GBP"}, {"name": "A"}, {},
    {"name": "", "currency": "GBP"}, {"name": "   ", "currency": "GBP"},
    {"name": 5, "currency": "GBP"}, {"name": "x" * 256, "currency": "GBP"},
]


@pytest.mark.parametrize("bad", _BAD_CREATE, ids=range(len(_BAD_CREATE)))
def test_create_validation_rejects_before_any_write(app, bad):
    with app.app_context():
        with pytest.raises(ValueError):
            app.storage.create_client(bad)
        assert app.storage.list_clients(include_archived=True) == []


_BAD_PATCH = [
    {"currency": "usd"}, {"currency": None}, {"name": ""}, {"name": None},
    {"unknown": 1}, {"id": "x"}, {"public_id": "x"},
    {"portal_settings": {"show_hours": 1}},
    {"portal_settings": {"show_hours": 0}},
    {"portal_settings": {"show_amounts": True}},
    {"portal_settings": {"zzz": True}},
    # One bad field alongside a good one: the good one must not be applied.
    {"name": "Changed", "currency": "gbp"},
    {"name": "Changed", "portal_settings": {"show_hours": 1}},
    {"name": "Changed", "unknown": 1},
]


@pytest.mark.parametrize("bad", _BAD_PATCH, ids=range(len(_BAD_PATCH)))
def test_update_validation_rejects_before_any_write(app, bad):
    c = _new_client(app, portal_settings={"show_hours": True})
    with app.app_context():
        with pytest.raises(ValueError):
            app.storage.update_client(c.public_id, bad)
        assert app.storage.get_client(c.public_id) == c


# --------------------------------------------------------------------------- #
# 3. Existence oracle
# --------------------------------------------------------------------------- #
def _bad_ids(real=None):
    ids = [str(uuid.uuid4()), "x", "a#b", None, "", 5]
    if real:
        ids.append(real.upper())
    return ids


def test_existence_oracle_identical_not_found(app, world):
    assert CL.CLIENT_NOT_FOUND == "Client not found."
    other = _new_client(app, name="Unattached")
    ghost = world.cid.upper()
    ops = {
        "get": lambda s, i: s.get_client(i),
        "update": lambda s, i: s.update_client(i, {"name": "n"}),
        "archive": lambda s, i: s.archive_client(i),
        "attach": lambda s, i: s.attach_client(world.slug, i),
        "detach": lambda s, i: s.detach_client(world.slug, i),
    }
    with app.app_context():
        s = app.storage
        for opname, op in ops.items():
            for bad in _bad_ids(world.cid):
                with pytest.raises(NotFound) as exc:
                    op(s, bad)
                assert str(exc.value) == CL.CLIENT_NOT_FOUND, (opname, bad)
        # Nothing was changed by any of the refused calls.
        assert s.get_client(world.cid).name == "Acme"
        # Detach of an existing client that is not attached here.
        with pytest.raises(NotFound) as exc:
            s.detach_client(world.slug, other.public_id)
        assert str(exc.value) == CL.CLIENT_NOT_FOUND
        assert other.public_id not in str(exc.value) and ghost not in str(exc.value)
        # Attach of an archived client is the same NotFound.
        s.archive_client(other.public_id)
        with pytest.raises(NotFound) as exc:
            s.attach_client(world.slug, other.public_id)
        assert str(exc.value) == CL.CLIENT_NOT_FOUND
        # Unknown project is the PROJECT NotFound, not the client one.
        for op in (lambda: s.attach_client("nope", world.cid),
                   lambda: s.detach_client("nope", world.cid),
                   lambda: s.list_project_clients("nope")):
            with pytest.raises(NotFound) as exc:
                op()
            assert str(exc.value) == "Project 'nope' not found."
            assert str(exc.value) != CL.CLIENT_NOT_FOUND


# --------------------------------------------------------------------------- #
# 4. Attach idempotency, project listing
# --------------------------------------------------------------------------- #
def test_attach_idempotent_and_project_listing(app, client, world):
    with app.app_context():
        s = app.storage
        s.attach_client(world.slug, world.cid)
        s.attach_client(world.slug, world.cid)
        assert [c.public_id for c in s.list_project_clients(world.slug)] == [world.cid]
        z = s.create_client({"name": "zeta", "currency": "GBP"})
        a = s.create_client({"name": "Alpha", "currency": "GBP"})
        s.create_client({"name": "Elsewhere", "currency": "GBP"})
        s.attach_client(world.slug, z.public_id)
        s.attach_client(world.slug, a.public_id)
        assert _names(s.list_project_clients(world.slug)) == ["Acme", "Alpha", "zeta"]
        # Archived-but-attached clients are still listed.
        s.archive_client(z.public_id)
        assert _names(s.list_project_clients(world.slug)) == ["Acme", "Alpha", "zeta"]
        assert "zeta" not in _names(s.list_clients())
        # Only this project's clients.
        assert client.post("/api/v1/projects",
                           json={"slug": "other", "name": "Other"}).status_code == 201
        assert s.list_project_clients("other") == []
        s.attach_client("other", a.public_id)
        assert _names(s.list_project_clients("other")) == ["Alpha"]
        assert _names(s.list_project_clients(world.slug)) == ["Acme", "Alpha", "zeta"]
        assert _att_count(app, a.public_id) == 2


# --------------------------------------------------------------------------- #
# 5. Detach refused while referenced
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("level", ["project", "epic", "task"])
def test_detach_refused_while_referenced_then_ok(app, world, level):
    _set_override(app, world, level, world.cid)
    with app.app_context():
        for _ in range(2):          # refusal is repeatable and leaves no residue
            with pytest.raises(Conflict) as exc:
                app.storage.detach_client(world.slug, world.cid)
            assert str(exc.value) == CL.CLIENT_REFERENCED
            assert world.cid not in str(exc.value)
            assert [c.public_id for c in
                    app.storage.list_project_clients(world.slug)] == [world.cid]
            if _dyn(app):
                assert "detaching" not in _raw_att(app, world.slug, world.cid)
    _set_override(app, world, level, None)
    with app.app_context():
        app.storage.detach_client(world.slug, world.cid)
        assert app.storage.list_project_clients(world.slug) == []
        with pytest.raises(NotFound):
            app.storage.detach_client(world.slug, world.cid)
    assert _att_count(app, world.cid) == 0


def test_detach_unreferenced_removes_attachment_keeps_client(app, world):
    with app.app_context():
        app.storage.detach_client(world.slug, world.cid)
        assert app.storage.get_client(world.cid).name == "Acme"
        app.storage.attach_client(world.slug, world.cid)     # re-attachable
        assert len(app.storage.list_project_clients(world.slug)) == 1


# --------------------------------------------------------------------------- #
# 6. RACE: detach vs an override write
# --------------------------------------------------------------------------- #
@pytest.mark.postgres_only
def test_postgres_race_detach_blocks_on_uncommitted_override_then_conflicts(app, world):
    pid, kid = _pg_ids(app, world.slug, world.cid)
    eng = sa.create_engine(app.config["SQLALCHEMY_DATABASE_URI"])
    holding, release, outcome = threading.Event(), threading.Event(), {}

    def override():
        try:
            with eng.connect() as conn:
                conn.execute(sa.text("UPDATE tasks SET client_id = :k WHERE project_id = :p"),
                             {"k": kid, "p": pid})
                holding.set()
                release.wait(JOIN_TIMEOUT)
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            outcome["override_err"] = exc
            holding.set()

    def detach():
        with app.app_context():
            try:
                app.storage.detach_client(world.slug, world.cid)
                outcome["detach"] = "ok"
            except Exception as exc:  # noqa: BLE001
                outcome["detach"] = exc

    t1 = threading.Thread(target=override, daemon=True)
    t1.start()
    try:
        assert holding.wait(JOIN_TIMEOUT) and "override_err" not in outcome
        t2 = threading.Thread(target=detach, daemon=True)
        t2.start()
        t2.join(1.5)
        assert t2.is_alive(), "detach must block behind the uncommitted override"
        assert "detach" not in outcome
        release.set()
        t1.join(JOIN_TIMEOUT)
        t2.join(JOIN_TIMEOUT)
        assert not t1.is_alive() and not t2.is_alive()
        assert isinstance(outcome["detach"], Conflict), outcome
        assert str(outcome["detach"]) == CL.CLIENT_REFERENCED
        assert _att_count(app, world.cid) == 1
    finally:
        release.set()
        eng.dispose()


@pytest.mark.postgres_only
def test_postgres_race_rolled_back_override_lets_detach_succeed(app, world):
    pid, kid = _pg_ids(app, world.slug, world.cid)
    eng = sa.create_engine(app.config["SQLALCHEMY_DATABASE_URI"])
    holding, release, outcome = threading.Event(), threading.Event(), {}

    def override():
        with eng.connect() as conn:
            conn.execute(sa.text("UPDATE epics SET client_id = :k WHERE project_id = :p"),
                         {"k": kid, "p": pid})
            holding.set()
            release.wait(JOIN_TIMEOUT)
            conn.rollback()

    def detach():
        with app.app_context():
            try:
                app.storage.detach_client(world.slug, world.cid)
                outcome["detach"] = "ok"
            except Exception as exc:  # noqa: BLE001
                outcome["detach"] = exc

    t1 = threading.Thread(target=override, daemon=True)
    t1.start()
    try:
        assert holding.wait(JOIN_TIMEOUT)
        t2 = threading.Thread(target=detach, daemon=True)
        t2.start()
        t2.join(1.0)
        assert t2.is_alive()
        release.set()
        t1.join(JOIN_TIMEOUT)
        t2.join(JOIN_TIMEOUT)
        assert outcome["detach"] == "ok", outcome
        assert _att_count(app, world.cid) == 0
    finally:
        release.set()
        eng.dispose()


@pytest.mark.postgres_only
def test_postgres_override_after_committed_detach_fails_on_fk(app, world):
    pid, kid = _pg_ids(app, world.slug, world.cid)
    with app.app_context():
        app.storage.detach_client(world.slug, world.cid)
    eng = sa.create_engine(app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        with eng.connect() as conn:
            with pytest.raises(sa.exc.IntegrityError) as exc:
                conn.execute(sa.text("UPDATE tasks SET client_id = :k WHERE project_id = :p"),
                             {"k": kid, "p": pid})
            assert "fk_tasks_client_attached" in str(exc.value)
            conn.rollback()
    finally:
        eng.dispose()


def _override_txn(app, w, cid, level="task"):
    """The future CLIENT-4 override write on DynamoDB: set client_id AND
    condition-check that the client is attached and not being detached."""
    from app.storage.dynamo import _ser
    b = app.storage
    pubid = _project_public_id(app, w.slug)
    sk = {"project": K.project_sk(), "epic": K.epic_sk("E"), "task": K.task_sk(w.task)}[level]
    b._client.transact_write_items(TransactItems=[
        {"Update": {"TableName": b.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(w.slug)), "SK": _ser.serialize(sk)},
                    "UpdateExpression": "SET client_id = :c",
                    "ExpressionAttributeValues": {":c": _ser.serialize(cid)}}},
        b._attachment_condition_check(w.slug, cid, pubid),
    ])


def _assert_cancelled(app, w, cid, level="task"):
    from botocore.exceptions import ClientError
    with pytest.raises(ClientError) as exc:
        _override_txn(app, w, cid, level)
    assert exc.value.response["Error"]["Code"] == "TransactionCanceledException"
    item = app._dynamo_table.get_item(Key={
        "PK": K.pk(w.slug),
        "SK": {"project": K.project_sk(), "epic": K.epic_sk("E"),
               "task": K.task_sk(w.task)}[level]}, ConsistentRead=True)["Item"]
    assert "client_id" not in item


def test_dynamo_override_inside_detach_window_is_cancelled(app, world, monkeypatch):
    if not _dyn(app):
        pytest.skip("DynamoDB protocol")
    b = app.storage
    real = b._client_referenced
    seen = {}

    def wrapped(slug, cid, deadline=None):
        # The mark is committed by now: the override must be refused.
        assert "detaching" in _raw_att(app, slug, cid)
        _assert_cancelled(app, world, cid)
        seen["ran"] = True
        return real(slug, cid, deadline)

    monkeypatch.setattr(b, "_client_referenced", wrapped)
    with app.app_context():
        b.detach_client(world.slug, world.cid)      # nothing references X -> succeeds
    assert seen["ran"]
    assert _raw_att(app, world.slug, world.cid) is None
    assert _att_count(app, world.cid) == 0
    _assert_cancelled(app, world, world.cid)        # (c) still refused after detach


def test_dynamo_override_committed_before_detach_conflicts(app, world):
    if not _dyn(app):
        pytest.skip("DynamoDB protocol")
    _override_txn(app, world, world.cid)            # (b) allowed while attached
    with app.app_context():
        with pytest.raises(Conflict) as exc:
            app.storage.detach_client(world.slug, world.cid)
    assert str(exc.value) == CL.CLIENT_REFERENCED
    assert "detaching" not in _raw_att(app, world.slug, world.cid)


@pytest.mark.parametrize("level", ["project", "epic", "task"])
def test_dynamo_override_txn_allowed_when_attached(app, world, level):
    if not _dyn(app):
        pytest.skip("DynamoDB protocol")
    _override_txn(app, world, world.cid, level)
    with app.app_context(), pytest.raises(Conflict):
        app.storage.detach_client(world.slug, world.cid)


# --------------------------------------------------------------------------- #
# 7. Crash recovery (DynamoDB internal)
# --------------------------------------------------------------------------- #
def _crash_detach(app, w, monkeypatch):
    b = app.storage

    def boom(slug, cid, deadline=None):
        raise RuntimeError("simulated crash")

    with monkeypatch.context() as m:
        m.setattr(b, "_client_referenced", boom)
        # A REAL crash (process death) cannot run the best-effort release, so the
        # release is stubbed to a no-op: the mark is left behind.
        m.setattr(b, "_detach_release_mark", lambda *a, **k: None)
        with app.app_context(), pytest.raises(RuntimeError):
            b.detach_client(w.slug, w.cid)


def test_dynamo_crashed_detach_leaves_mark_and_new_detach_takes_over(app, world, monkeypatch):
    if not _dyn(app):
        pytest.skip("DynamoDB protocol")
    _crash_detach(app, world, monkeypatch)
    mark = _raw_att(app, world.slug, world.cid)["detaching"]
    assert mark and _raw_att(app, world.slug, world.cid)["detaching_at"]
    _assert_cancelled(app, world, world.cid)
    with app.app_context():     # still attached while marked
        assert [c.public_id for c in app.storage.list_project_clients(world.slug)] == [world.cid]
        app.storage.detach_client(world.slug, world.cid)    # takeover
        assert app.storage.list_project_clients(world.slug) == []
    assert _raw_att(app, world.slug, world.cid) is None


def test_dynamo_crashed_detach_takeover_still_refuses_if_referenced(app, world, monkeypatch):
    if not _dyn(app):
        pytest.skip("DynamoDB protocol")
    _crash_detach(app, world, monkeypatch)
    _set_override(app, world, "epic", world.cid)    # sneaked in some other way
    with app.app_context(), pytest.raises(Conflict) as exc:
        app.storage.detach_client(world.slug, world.cid)
    assert str(exc.value) == CL.CLIENT_REFERENCED
    assert "detaching" not in _raw_att(app, world.slug, world.cid)


def test_dynamo_crashed_mark_is_cleared_by_attach(app, world, monkeypatch):
    if not _dyn(app):
        pytest.skip("DynamoDB protocol")
    _crash_detach(app, world, monkeypatch)
    _assert_cancelled(app, world, world.cid)
    with app.app_context():
        app.storage.attach_client(world.slug, world.cid)
    assert "detaching" not in _raw_att(app, world.slug, world.cid)
    _override_txn(app, world, world.cid)            # now allowed again
    with app.app_context(), pytest.raises(Conflict) as exc:
        app.storage.detach_client(world.slug, world.cid)
    assert str(exc.value) == CL.CLIENT_REFERENCED


# --------------------------------------------------------------------------- #
# 8. Stranded attachment (DynamoDB internal)
# --------------------------------------------------------------------------- #
def test_dynamo_stranded_attachment(app, world):
    if not _dyn(app):
        pytest.skip("DynamoDB protocol")
    t = app._dynamo_table
    cid = _new_client(app, name="Stranded").public_id
    stale = str(uuid.uuid4())
    t.put_item(Item={"PK": K.pk(world.slug), "SK": K.project_client_sk(cid),
                     "type": "project_client", "client_id": cid,
                     "project_public_id": stale, "created_at": "2026-11-15T00:00:00+00:00",
                     "GSI5PK": K.gsi5_client_projects_pk(cid),
                     "GSI5SK": K.gsi5_sk(world.slug)})
    with app.app_context():
        s = app.storage
        assert cid not in [c.public_id for c in s.list_project_clients(world.slug)]
        with pytest.raises(NotFound) as exc:
            s.detach_client(world.slug, cid)
        assert str(exc.value) == CL.CLIENT_NOT_FOUND
    # The stranded item is left untouched by the refused detach.
    assert _raw_att(app, world.slug, cid)["project_public_id"] == stale
    # It cannot back an override write either.
    _assert_cancelled(app, world, cid)
    # attach heals it.
    with app.app_context():
        s.attach_client(world.slug, cid)
        assert cid in [c.public_id for c in s.list_project_clients(world.slug)]
    assert _raw_att(app, world.slug, cid)["project_public_id"] == _project_public_id(
        app, world.slug)
    _override_txn(app, world, cid)
    with app.app_context(), pytest.raises(Conflict):
        s.detach_client(world.slug, cid)


# --------------------------------------------------------------------------- #
# 9. delete_project
# --------------------------------------------------------------------------- #
def test_delete_project_removes_attachments_client_survives(app, world):
    other = _new_client(app, name="Second")
    with app.app_context():
        app.storage.attach_client(world.slug, other.public_id)
        app.storage.delete_project(world.slug)
        assert app.storage.get_client(world.cid).name == "Acme"
        assert {c.public_id for c in app.storage.list_clients()} == {
            world.cid, other.public_id}
        with pytest.raises(NotFound):
            app.storage.list_project_clients(world.slug)
    assert _att_count(app, world.cid) == 0 and _att_count(app, other.public_id) == 0
    if _dyn(app):
        assert _raw_att(app, world.slug, world.cid) is None


# --------------------------------------------------------------------------- #
# 10. Postgres _attached_client_pk
# --------------------------------------------------------------------------- #
@pytest.mark.postgres_only
def test_postgres_attached_client_pk(app, world):
    pid, kid = _pg_ids(app, world.slug, world.cid)
    other = _new_client(app, name="Loose")
    with app.app_context():
        b = app.storage
        assert b._attached_client_pk(pid, world.cid) == kid
        for bad in (str(uuid.uuid4()), other.public_id, "x", world.cid.upper(),
                    "a#b", None):
            with pytest.raises(NotFound) as exc:
                b._attached_client_pk(pid, bad)
            assert str(exc.value) == CL.CLIENT_NOT_FOUND
        # Archived but attached still resolves.
        b.archive_client(world.cid)
        assert b._attached_client_pk(pid, world.cid) == kid
        # Not attached to a DIFFERENT project.
        with pytest.raises(NotFound):
            b._attached_client_pk(pid + 1000, world.cid)


# =========================================================================== #
# ROUND 2
# =========================================================================== #
from botocore.exceptions import ClientError  # noqa: E402

from app.storage.errors import BackendUnavailable  # noqa: E402


def _need_dyn(app):
    if not _dyn(app):
        pytest.skip("DynamoDB protocol")


def _cerr(code):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "Op")


# --- a. oracle parity: validate/lookup order --------------------------------- #
@pytest.mark.parametrize("bad_id", ["x", None, "", 5, "a#b"])
@pytest.mark.parametrize("op", ["attach", "detach"])
def test_unknown_project_wins_over_malformed_client_id(app, op, bad_id):
    with app.app_context():
        fn = getattr(app.storage, f"{op}_client")
        with pytest.raises(NotFound) as exc:
            fn("nope", bad_id)
        assert str(exc.value) == "Project 'nope' not found."


@pytest.mark.parametrize("patch", [{"name": ""}, {"currency": "usd"}, {"zzz": 1},
                                   {"portal_settings": {"show_hours": 1}}])
@pytest.mark.parametrize("bad_id", ["x", None, str(uuid.uuid4())])
def test_update_validates_patch_before_client_id(app, bad_id, patch):
    with app.app_context():
        with pytest.raises(ValueError):
            app.storage.update_client(bad_id, patch)


def test_update_valid_patch_malformed_id_is_not_found(app):
    with app.app_context():
        with pytest.raises(NotFound) as exc:
            app.storage.update_client("x", {"name": "ok"})
        assert str(exc.value) == CL.CLIENT_NOT_FOUND


# --- b. live takeover, item absent ------------------------------------------ #
def test_dynamo_live_takeover_by_second_detach_outer_raises_not_found(app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage
    real = b._client_referenced
    st = {"calls": 0, "inner_done": False}

    def wrapped(slug, cid, deadline=None):
        st["calls"] += 1
        if st["calls"] == 1:
            outer_mark = _raw_att(app, slug, cid)["detaching"]
            b.detach_client(slug, cid)          # full, un-stubbed second detach
            st["inner_done"] = True
            assert _raw_att(app, slug, cid) is None
            assert outer_mark
        return real(slug, cid, deadline)

    monkeypatch.setattr(b, "_client_referenced", wrapped)
    with app.app_context(), pytest.raises(NotFound) as exc:
        b.detach_client(world.slug, world.cid)      # outer lost: item already gone
    assert str(exc.value) == CL.CLIENT_NOT_FOUND
    assert st["inner_done"] and st["calls"] == 2    # inner succeeded; outer did NOT re-run
    assert _raw_att(app, world.slug, world.cid) is None
    assert _att_count(app, world.cid) == 0
    with app.app_context():
        assert b.list_project_clients(world.slug) == []


# --- c. foreign mark keeps winning ------------------------------------------ #
def test_dynamo_foreign_mark_wins_every_pass_busy_after_exhaustion(app, world, monkeypatch):
    _need_dyn(app)
    import app.storage.dynamo as D
    b = app.storage
    real = b._client_referenced
    st = {"calls": 0, "last": None}

    def wrapped(slug, cid, deadline=None):
        st["calls"] += 1
        st["last"] = f"foreign-{uuid.uuid4()}"
        app._dynamo_table.update_item(
            Key={"PK": K.pk(slug), "SK": K.project_client_sk(cid)},
            UpdateExpression="SET detaching = :t",
            ExpressionAttributeValues={":t": st["last"]})
        return real(slug, cid, deadline)

    monkeypatch.setattr(b, "_client_referenced", wrapped)
    with app.app_context(), pytest.raises(Conflict) as exc:
        b.detach_client(world.slug, world.cid)
    assert str(exc.value) == CL.CLIENT_DETACH_BUSY
    assert st["calls"] == D._CLIENT_ATTACH_ATTEMPTS
    att = _raw_att(app, world.slug, world.cid)
    assert att is not None and att["detaching"] == st["last"]   # foreign mark intact


# --- d. attach clears the mark mid-detach, first pass only ------------------ #
def test_dynamo_attach_clears_mark_mid_detach_detach_reruns_and_succeeds(
        app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage
    real = b._client_referenced
    st = {"calls": 0}

    def wrapped(slug, cid, deadline=None):
        st["calls"] += 1
        if st["calls"] == 1:
            b.attach_client(slug, cid)
            assert "detaching" not in _raw_att(app, slug, cid)
        return real(slug, cid, deadline)

    monkeypatch.setattr(b, "_client_referenced", wrapped)
    with app.app_context():
        b.detach_client(world.slug, world.cid)
    assert st["calls"] == 2                         # re-ran once
    assert _raw_att(app, world.slug, world.cid) is None
    assert _att_count(app, world.cid) == 0


# --- e. TransactionConflictException once on each single-item write --------- #
def _once_conflict(b, monkeypatch, method, match):
    real = getattr(b.table, method)
    st = {"raised": 0, "seen": []}

    def fn(**kw):
        expr = kw.get("UpdateExpression", "")
        st["seen"].append(expr)
        if st["raised"] == 0 and match(expr):
            st["raised"] += 1
            raise _cerr("TransactionConflictException")
        return real(**kw)

    monkeypatch.setattr(b.table, method, fn)
    return st


def test_dynamo_txn_conflict_once_on_set_mark(app, world, monkeypatch):
    _need_dyn(app)
    st = _once_conflict(app.storage, monkeypatch, "update_item",
                        lambda e: e.startswith("SET #det"))
    with app.app_context():
        app.storage.detach_client(world.slug, world.cid)
    assert st["raised"] == 1
    assert sum(1 for e in st["seen"] if e.startswith("SET #det")) == 2   # retried
    assert _raw_att(app, world.slug, world.cid) is None


def test_dynamo_txn_conflict_once_on_remove_mark_referenced(app, world, monkeypatch):
    _need_dyn(app)
    _set_override(app, world, "task", world.cid)
    st = _once_conflict(app.storage, monkeypatch, "update_item",
                        lambda e: e.startswith("REMOVE"))
    with app.app_context(), pytest.raises(Conflict) as exc:
        app.storage.detach_client(world.slug, world.cid)
    assert str(exc.value) == CL.CLIENT_REFERENCED
    assert st["raised"] == 1
    att = _raw_att(app, world.slug, world.cid)
    assert att is not None and "detaching" not in att and "detaching_at" not in att


def test_dynamo_txn_conflict_once_on_delete(app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage
    real = b.table.delete_item
    st = {"n": 0, "raised": 0}

    def fn(**kw):
        st["n"] += 1
        if st["raised"] == 0:
            st["raised"] += 1
            raise _cerr("TransactionConflictException")
        return real(**kw)

    monkeypatch.setattr(b.table, "delete_item", fn)
    with app.app_context():
        b.detach_client(world.slug, world.cid)
    assert st["raised"] == 1 and st["n"] == 2
    assert _raw_att(app, world.slug, world.cid) is None


# --- f. lost response on the SET -------------------------------------------- #
def test_dynamo_lost_response_on_set_mark_detach_continues(app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage
    real_upd = b.table.update_item
    real_ref = b._client_referenced
    st = {"set": 0, "ref": 0}

    def upd(**kw):
        if kw.get("UpdateExpression", "").startswith("SET #det") and st["set"] == 0:
            st["set"] += 1
            real_upd(**kw)                       # the write lands...
            raise _cerr("ConditionalCheckFailedException")   # ...the response is "lost"
        return real_upd(**kw)

    def ref(slug, cid, deadline=None):
        st["ref"] += 1
        assert "detaching" in _raw_att(app, slug, cid)
        return real_ref(slug, cid, deadline)

    monkeypatch.setattr(b.table, "update_item", upd)
    monkeypatch.setattr(b, "_client_referenced", ref)
    with app.app_context():
        b.detach_client(world.slug, world.cid)
    assert st["set"] == 1 and st["ref"] == 1        # continued the protocol, no re-run
    assert _raw_att(app, world.slug, world.cid) is None


# --- g. META deleted + re-created between read and transaction -------------- #
@pytest.mark.parametrize("pre_attached", [False, True])
def test_dynamo_attach_meta_recreated_never_uses_old_pid(app, world, monkeypatch, pre_attached):
    _need_dyn(app)
    b = app.storage
    if pre_attached:
        cid = world.cid
        # Make the existing attachment a clearing-a-mark case (forces a txn).
        app._dynamo_table.update_item(
            Key={"PK": K.pk(world.slug), "SK": K.project_client_sk(cid)},
            UpdateExpression="SET detaching = :t",
            ExpressionAttributeValues={":t": "tok"})
    else:
        cid = _new_client(app, name="Fresh").public_id
    old_pid = _project_public_id(app, world.slug)
    real = b._transact_raw
    st = {"n": 0, "new": None}

    def wrapped(actions):
        st["n"] += 1
        if st["n"] == 1:
            t = app._dynamo_table
            key = {"PK": K.pk(world.slug), "SK": K.project_sk()}
            meta = t.get_item(Key=key, ConsistentRead=True)["Item"]
            t.delete_item(Key=key)
            st["new"] = str(uuid.uuid4())
            meta["public_id"] = st["new"]
            t.put_item(Item=meta)
        return real(actions)

    monkeypatch.setattr(b, "_transact_raw", wrapped)
    with app.app_context():
        try:
            b.attach_client(world.slug, cid)
            outcome = "ok"
        except NotFound as exc:
            outcome = str(exc)
    assert st["new"] and st["new"] != old_pid
    att = _raw_att(app, world.slug, cid)
    if outcome == "ok":
        assert att is not None and att["project_public_id"] == st["new"]
        assert "detaching" not in att
    else:
        assert outcome == f"Project '{world.slug}' not found."
        assert not (att and att["project_public_id"] == old_pid and "detaching" not in att)


# --- h. attach vs archive ---------------------------------------------------- #
def test_dynamo_attach_vs_archive_between_read_and_txn(app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage
    cid = _new_client(app, name="Arch").public_id
    real = b._transact_raw
    st = {"n": 0}

    def wrapped(actions):
        st["n"] += 1
        if st["n"] == 1:
            b.archive_client(cid)
        return real(actions)

    monkeypatch.setattr(b, "_transact_raw", wrapped)
    with app.app_context(), pytest.raises(NotFound) as exc:
        b.attach_client(world.slug, cid)
    assert str(exc.value) == CL.CLIENT_NOT_FOUND
    assert st["n"] == 1                       # refused at once, not retried
    assert _raw_att(app, world.slug, cid) is None
    assert _att_count(app, cid) == 0


@pytest.mark.postgres_only
def test_postgres_attach_blocks_on_uncommitted_archive_then_not_found(app, world):
    cid = _new_client(app, name="Arch").public_id
    eng = sa.create_engine(app.config["SQLALCHEMY_DATABASE_URI"])
    holding, release, outcome = threading.Event(), threading.Event(), {}

    def archiver():
        try:
            with eng.connect() as conn:
                conn.execute(sa.text("SELECT id FROM clients WHERE public_id = :p FOR UPDATE"),
                             {"p": cid})
                conn.execute(sa.text("UPDATE clients SET archived_at = now() "
                                     "WHERE public_id = :p"), {"p": cid})
                holding.set()
                release.wait(JOIN_TIMEOUT)
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            outcome["arch_err"] = exc
            holding.set()

    def attach():
        with app.app_context():
            try:
                app.storage.attach_client(world.slug, cid)
                outcome["attach"] = "ok"
            except Exception as exc:  # noqa: BLE001
                outcome["attach"] = exc

    t1 = threading.Thread(target=archiver, daemon=True)
    t1.start()
    try:
        assert holding.wait(JOIN_TIMEOUT) and "arch_err" not in outcome
        t2 = threading.Thread(target=attach, daemon=True)
        t2.start()
        t2.join(1.5)
        assert t2.is_alive(), "attach must block behind the uncommitted archive"
        assert "attach" not in outcome
        release.set()
        t1.join(JOIN_TIMEOUT)
        t2.join(JOIN_TIMEOUT)
        assert not t1.is_alive() and not t2.is_alive()
        assert isinstance(outcome["attach"], NotFound), outcome
        assert str(outcome["attach"]) == CL.CLIENT_NOT_FOUND
        assert _att_count(app, cid) == 0
    finally:
        release.set()
        eng.dispose()


# --- h2. archive vs an in-flight attach (b41e3855) -------------------------- #
# attach_client writes the client item inside its transaction (8f18886d), so
# archive_client's single-item write can collide with it. Postgres blocks on
# the row lock and succeeds; DynamoDB must retry TransactionConflict, not 503.
def test_dynamo_archive_retries_txn_conflict_once(app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage
    st = _once_conflict(b, monkeypatch, "update_item",
                        lambda e: e.startswith("SET #arc"))
    with app.app_context():
        dto = b.archive_client(world.cid)
    assert dto.archived_at is not None
    assert st["raised"] == 1
    assert sum(1 for e in st["seen"] if e.startswith("SET #arc")) == 2   # retried
    with app.app_context():
        assert b.get_client(world.cid).archived_at == dto.archived_at


def test_dynamo_archive_sustained_txn_conflict_is_unavailable(app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage
    st = {"n": 0}

    def fn(**kw):
        st["n"] += 1
        raise _cerr("TransactionConflictException")

    monkeypatch.setattr(b.table, "update_item", fn)
    with app.app_context(), pytest.raises(BackendUnavailable):
        b.archive_client(world.cid)
    assert st["n"] > 1                        # bounded retries, then 503


def test_dynamo_archive_txn_conflict_with_an_attach_then_archived(app, world, monkeypatch):
    """The conflicting attach commits first; the retried archive then lands and
    the attachment survives (archive never detaches), as on Postgres."""
    _need_dyn(app)
    b = app.storage
    cid = _new_client(app, name="Racer").public_id
    real = b.table.update_item
    st = {"raised": 0}

    def fn(**kw):
        if st["raised"] == 0 and kw.get("UpdateExpression", "").startswith("SET #arc"):
            st["raised"] += 1
            b.attach_client(world.slug, cid)          # the in-flight attach commits
            raise _cerr("TransactionConflictException")
        return real(**kw)

    monkeypatch.setattr(b.table, "update_item", fn)
    with app.app_context():
        dto = b.archive_client(cid)
    assert st["raised"] == 1 and dto.archived_at is not None
    att = _raw_att(app, world.slug, cid)
    assert att is not None and "detaching" not in att


@pytest.mark.postgres_only
def test_postgres_archive_blocks_on_in_flight_attach_then_archived(app, world):
    """Parity reference: archive's FOR UPDATE waits behind attach's FOR SHARE,
    then succeeds; the attachment the attach made survives."""
    cid = _new_client(app, name="Racer").public_id
    pid, kid = _pg_ids(app, world.slug, cid)
    eng = sa.create_engine(app.config["SQLALCHEMY_DATABASE_URI"])
    holding, release, outcome = threading.Event(), threading.Event(), {}

    def attacher():
        try:
            with eng.connect() as conn:
                conn.execute(sa.text("SELECT id FROM clients WHERE id = :k FOR SHARE"),
                             {"k": kid})
                conn.execute(sa.text(
                    "INSERT INTO project_clients (project_id, client_id, created_at) "
                    "VALUES (:p, :k, now())"), {"p": pid, "k": kid})
                holding.set()
                release.wait(JOIN_TIMEOUT)
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            outcome["att_err"] = exc
            holding.set()

    def archive():
        with app.app_context():
            try:
                outcome["archive"] = app.storage.archive_client(cid)
            except Exception as exc:  # noqa: BLE001
                outcome["archive"] = exc

    t1 = threading.Thread(target=attacher, daemon=True)
    t1.start()
    try:
        assert holding.wait(JOIN_TIMEOUT) and "att_err" not in outcome
        t2 = threading.Thread(target=archive, daemon=True)
        t2.start()
        t2.join(1.5)
        assert t2.is_alive(), "archive must block behind the in-flight attach"
        release.set()
        t1.join(JOIN_TIMEOUT)
        t2.join(JOIN_TIMEOUT)
        assert not t1.is_alive() and not t2.is_alive()
        assert "att_err" not in outcome, outcome
        assert getattr(outcome["archive"], "archived_at", None) is not None, outcome
        assert _att_count(app, cid) == 1
    finally:
        release.set()
        eng.dispose()


# --- i. Postgres detach error mapping --------------------------------------- #
@pytest.mark.postgres_only
def test_postgres_detach_delete_zero_rows_is_not_found(app, world, monkeypatch):
    b = app.storage
    real = b._attached_client_pk
    eng = sa.create_engine(app.config["SQLALCHEMY_DATABASE_URI"])

    def racing(project_id, cid):
        pk = real(project_id, cid)
        with eng.begin() as conn:               # a concurrent detach commits here
            conn.execute(sa.text("DELETE FROM project_clients WHERE client_id = :k"),
                         {"k": pk})
        return pk

    monkeypatch.setattr(b, "_attached_client_pk", racing)
    try:
        with app.app_context(), pytest.raises(NotFound) as exc:
            b.detach_client(world.slug, world.cid)
    finally:
        eng.dispose()
    assert str(exc.value) == CL.CLIENT_NOT_FOUND
    assert _att_count(app, world.cid) == 0
    with app.app_context():                     # session still usable (rolled back)
        assert b.get_client(world.cid).name == "Acme"


@pytest.mark.postgres_only
@pytest.mark.parametrize("code", ["40P01", "40001"])
def test_postgres_detach_deadlock_maps_to_busy(app, world, monkeypatch, code):
    from app.extensions import db
    real = db.session.execute

    class Orig(Exception):
        sqlstate = code

    def fake(stmt, *a, **k):
        if str(stmt).lstrip().upper().startswith("DELETE"):
            raise sa.exc.OperationalError("DELETE ...", {}, Orig("boom"))
        return real(stmt, *a, **k)

    with app.app_context():
        monkeypatch.setattr(db.session, "execute", fake)
        with pytest.raises(Conflict) as exc:
            app.storage.detach_client(world.slug, world.cid)
        monkeypatch.undo()
    assert str(exc.value) == CL.CLIENT_DETACH_BUSY
    assert _att_count(app, world.cid) == 1


# --- j. portal_settings {} vs None ------------------------------------------ #
def test_portal_settings_empty_dict_and_none_roundtrip(app):
    e = _new_client(app, name="Empty", portal_settings={})
    n = _new_client(app, name="NoneC", portal_settings=None)
    assert e.portal_settings == {} and n.portal_settings is None
    with app.app_context():
        s = app.storage
        assert s.get_client(e.public_id).portal_settings == {}
        assert s.get_client(n.public_id).portal_settings is None
        assert s.update_client(n.public_id, {"portal_settings": {}}).portal_settings == {}
        assert s.get_client(n.public_id).portal_settings == {}
        assert s.update_client(n.public_id, {"portal_settings": None}).portal_settings is None
        assert s.get_client(n.public_id).portal_settings is None
        assert s.update_client(e.public_id, {"portal_settings": None}).portal_settings is None
        assert s.update_client(e.public_id, {"portal_settings": {}}).portal_settings == {}
        by = {c.public_id: c for c in s.list_clients()}
        assert by[e.public_id].portal_settings == {}


# --- k. detaching_at / created_at ------------------------------------------- #
def test_dynamo_mark_set_carries_detaching_at_and_refusal_removes_both(
        app, world, monkeypatch):
    _need_dyn(app)
    from datetime import datetime
    b = app.storage
    real = b._client_referenced
    seen = {}

    def wrapped(slug, cid, deadline=None):
        att = _raw_att(app, slug, cid)
        seen["att"] = att
        return real(slug, cid, deadline)

    monkeypatch.setattr(b, "_client_referenced", wrapped)
    _set_override(app, world, "epic", world.cid)
    with app.app_context(), pytest.raises(Conflict) as exc:
        b.detach_client(world.slug, world.cid)
    assert str(exc.value) == CL.CLIENT_REFERENCED
    assert seen["att"]["detaching"] and datetime.fromisoformat(seen["att"]["detaching_at"])
    att = _raw_att(app, world.slug, world.cid)
    assert att is not None and "detaching" not in att and "detaching_at" not in att


def test_dynamo_attach_clearing_mark_keeps_created_at(app, world, monkeypatch):
    _need_dyn(app)
    before = _raw_att(app, world.slug, world.cid)["created_at"]
    _crash_detach(app, world, monkeypatch)
    marked = _raw_att(app, world.slug, world.cid)
    assert marked["detaching"] and marked["detaching_at"] and marked["created_at"] == before
    time.sleep(0.02)
    with app.app_context():
        app.storage.attach_client(world.slug, world.cid)
    after = _raw_att(app, world.slug, world.cid)
    assert "detaching" not in after and "detaching_at" not in after
    assert after["created_at"] == before
    assert after["project_public_id"] == _project_public_id(app, world.slug)


# --- l. control characters in names ----------------------------------------- #
@pytest.mark.parametrize("name", ["a\x00b", "a\nb", "​", "a​b", "a\ud800b"])
def test_name_with_control_character_rejected_nothing_stored(app, name):
    with app.app_context():
        s = app.storage
        with pytest.raises(ValueError):
            s.create_client({"name": name, "currency": "GBP"})
        assert s.list_clients(include_archived=True) == []
        c = s.create_client({"name": "Fine", "currency": "GBP"})
        with pytest.raises(ValueError):
            s.update_client(c.public_id, {"name": name})
        assert s.get_client(c.public_id) == c


# --- m. per-call detach budget ---------------------------------------------- #
@pytest.mark.parametrize("budget", [0, -5.0])
def test_dynamo_detach_budget_exhausted_releases_mark(app, world, monkeypatch, budget):
    """Expired before the first pass: fails BEFORE any mark is set."""
    _need_dyn(app)
    import app.storage.dynamo as D
    b = app.storage
    monkeypatch.setattr(D, "_CLIENT_DETACH_BUDGET_S", budget)
    real_upd = b.table.update_item
    sets = []

    def upd(**kw):
        sets.append(kw.get("UpdateExpression", ""))
        return real_upd(**kw)

    monkeypatch.setattr(b.table, "update_item", upd)
    with app.app_context(), pytest.raises(BackendUnavailable) as exc:
        b.detach_client(world.slug, world.cid)
    assert "time" in str(exc.value)
    assert not any(e.startswith("SET #det") for e in sets)     # no mark ever set
    att = _raw_att(app, world.slug, world.cid)
    assert att is not None and "detaching" not in att and "detaching_at" not in att
    with app.app_context():
        assert [c.public_id for c in
                app.storage.list_project_clients(world.slug)] == [world.cid]
    monkeypatch.undo()
    with app.app_context():                     # and a later detach just works
        app.storage.detach_client(world.slug, world.cid)
    assert _att_count(app, world.cid) == 0


class _FakeTime:
    """Stands in for ``time`` inside app.storage.dynamo: controllable monotonic."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        import time as _t
        return getattr(_t, name)


def test_dynamo_detach_budget_expires_mid_reference_check_releases_mark(
        app, world, monkeypatch):
    _need_dyn(app)
    import app.storage.dynamo as D
    b = app.storage
    clock = _FakeTime()
    monkeypatch.setattr(D, "time", clock)
    real_q = b.table.query
    st = {"n": 0}

    def q(**kw):
        st["n"] += 1
        resp = real_q(**kw)
        clock.now += 100.0                      # deadline passes during the check
        return resp

    monkeypatch.setattr(b.table, "query", q)
    with app.app_context(), pytest.raises(BackendUnavailable) as exc:
        b.detach_client(world.slug, world.cid)
    assert "time" in str(exc.value)
    assert st["n"] == 1                         # the second page check saw the deadline
    att = _raw_att(app, world.slug, world.cid)
    assert att is not None and "detaching" not in att and "detaching_at" not in att
    monkeypatch.undo()
    with app.app_context():
        b.detach_client(world.slug, world.cid)
    assert _att_count(app, world.cid) == 0


# --- T5. ONE deadline spans several lost-race passes ------------------------ #
def test_dynamo_detach_deadline_spans_lost_race_passes(app, world, monkeypatch):
    _need_dyn(app)
    import app.storage.dynamo as D
    b = app.storage
    clock = _FakeTime()
    monkeypatch.setattr(D, "time", clock)
    real = b._client_referenced
    st = {"calls": 0, "last": None}

    def wrapped(slug, cid, deadline=None):
        st["calls"] += 1
        st["last"] = f"foreign-{uuid.uuid4()}"
        app._dynamo_table.update_item(
            Key={"PK": K.pk(slug), "SK": K.project_client_sk(cid)},
            UpdateExpression="SET detaching = :t",
            ExpressionAttributeValues={":t": st["last"]})
        r = real(slug, cid, deadline)
        clock.now += D._CLIENT_DETACH_BUDGET_S / 2.4    # each lost pass burns budget
        return r

    monkeypatch.setattr(b, "_client_referenced", wrapped)
    with app.app_context(), pytest.raises(BackendUnavailable) as exc:
        b.detach_client(world.slug, world.cid)
    assert "time" in str(exc.value)             # deadline, not CLIENT_DETACH_BUSY
    assert 2 <= st["calls"] < D._CLIENT_ATTACH_ATTEMPTS
    att = _raw_att(app, world.slug, world.cid)
    assert att is not None and att["detaching"] == st["last"]   # foreign mark untouched


# --- T1. attach exhaustion -------------------------------------------------- #
def test_dynamo_attach_exhaustion_is_busy_state_unchanged(app, world, monkeypatch):
    _need_dyn(app)
    import app.storage.dynamo as D
    b = app.storage
    other = _new_client(app, name="Other").public_id
    before_other = _raw_att(app, world.slug, other)
    st = {"n": 0}

    def always(actions):
        st["n"] += 1
        c = Conflict("transaction condition failed")
        c.cancellation_reasons = [{"Code": "TransactionConflict"}, {}, {}]
        raise c

    monkeypatch.setattr(b, "_transact_raw", always)
    with app.app_context(), pytest.raises(Conflict) as exc:
        b.attach_client(world.slug, other)
    assert str(exc.value) == CL.CLIENT_DETACH_BUSY
    assert st["n"] == D._CLIENT_ATTACH_ATTEMPTS
    assert before_other is None and _raw_att(app, world.slug, other) is None
    assert _raw_att(app, world.slug, world.cid) is not None    # existing one untouched


# --- T2. REMOVE fails every attempt on the referenced path ------------------ #
def _hash(cid):
    import hashlib
    return hashlib.sha256(cid.encode()).hexdigest()[:12]


def test_dynamo_remove_mark_always_fails_still_conflict_referenced_logged(
        app, world, monkeypatch, caplog):
    _need_dyn(app)
    import logging
    b = app.storage
    _set_override(app, world, "task", world.cid)
    real = b.table.update_item

    def upd(**kw):
        if kw.get("UpdateExpression", "").startswith("REMOVE"):
            raise _cerr("TransactionConflictException")
        return real(**kw)

    monkeypatch.setattr(b.table, "update_item", upd)
    caplog.set_level(logging.WARNING, logger="app.storage.dynamo")
    with app.app_context(), pytest.raises(Conflict) as exc:
        b.detach_client(world.slug, world.cid)
    assert str(exc.value) == CL.CLIENT_REFERENCED
    assert _hash(world.cid) in caplog.text
    assert world.cid not in caplog.text


# --- T3. reference-check query raises --------------------------------------- #
def test_dynamo_reference_query_error_releases_mark(app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage
    real = b.table.query
    st = {"n": 0}

    def q(**kw):
        st["n"] += 1
        if st["n"] == 1:
            raise _cerr("InternalServerError")
        return real(**kw)

    monkeypatch.setattr(b.table, "query", q)
    with app.app_context(), pytest.raises(BackendUnavailable):
        b.detach_client(world.slug, world.cid)
    att = _raw_att(app, world.slug, world.cid)
    assert att is not None and "detaching" not in att and "detaching_at" not in att


# --- T7. SET CCF then the re-read raises BackendUnavailable ----------------- #
def test_dynamo_set_ccf_then_reread_unavailable_warns_hash_only(
        app, world, monkeypatch, caplog):
    _need_dyn(app)
    import logging
    b = app.storage
    real_upd = b.table.update_item
    real_att = b._attachment
    st = {"att": 0}

    def upd(**kw):
        if kw.get("UpdateExpression", "").startswith("SET #det"):
            raise _cerr("ConditionalCheckFailedException")
        return real_upd(**kw)

    def att(*a, **k):
        st["att"] += 1
        if st["att"] >= 2:
            raise BackendUnavailable("boom")
        return real_att(*a, **k)

    monkeypatch.setattr(b.table, "update_item", upd)
    monkeypatch.setattr(b, "_attachment", att)
    caplog.set_level(logging.WARNING, logger="app.storage.dynamo")
    with app.app_context(), pytest.raises(BackendUnavailable):
        b.detach_client(world.slug, world.cid)
    assert _hash(world.cid) in caplog.text
    assert world.cid not in caplog.text


# --- R3. non-conditional SET / DELETE failure releases our mark ------------- #
def test_dynamo_set_lands_then_nonconditional_error_releases_mark(app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage
    real_upd = b.table.update_item
    st = {"n": 0}

    def upd(**kw):
        if kw.get("UpdateExpression", "").startswith("SET #det") and st["n"] == 0:
            st["n"] += 1
            real_upd(**kw)                          # the write lands, response lost
            raise _cerr("InternalServerError")
        return real_upd(**kw)

    monkeypatch.setattr(b.table, "update_item", upd)
    with app.app_context(), pytest.raises(BackendUnavailable):
        b.detach_client(world.slug, world.cid)
    att = _raw_att(app, world.slug, world.cid)
    assert att is not None and "detaching" not in att and "detaching_at" not in att


def test_dynamo_delete_nonconditional_error_releases_mark(app, world, monkeypatch):
    _need_dyn(app)
    b = app.storage

    def dele(**kw):
        raise _cerr("InternalServerError")

    monkeypatch.setattr(b.table, "delete_item", dele)
    with app.app_context(), pytest.raises(BackendUnavailable):
        b.detach_client(world.slug, world.cid)
    att = _raw_att(app, world.slug, world.cid)
    assert att is not None and "detaching" not in att and "detaching_at" not in att


# --- T6. Postgres: unexpected integrity error on the DELETE ----------------- #
@pytest.mark.postgres_only
def test_postgres_detach_unique_violation_maps_to_unavailable(app, world, monkeypatch):
    from app.extensions import db
    real = db.session.execute

    class Orig(Exception):
        sqlstate = "23505"

    def fake(stmt, *a, **k):
        if str(stmt).lstrip().upper().startswith("DELETE"):
            raise sa.exc.IntegrityError("DELETE ...", {}, Orig("dup"))
        return real(stmt, *a, **k)

    with app.app_context():
        monkeypatch.setattr(db.session, "execute", fake)
        with pytest.raises(BackendUnavailable):
            app.storage.detach_client(world.slug, world.cid)
        monkeypatch.undo()
        assert app.storage.get_client(world.cid).name == "Acme"   # session usable
    assert _att_count(app, world.cid) == 1
