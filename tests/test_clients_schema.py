"""CLIENT-1: the client schema (clients, project_clients, client_id overrides).

Schema only -- no adapter reads or writes clients yet (CLIENT-2/4). This proves:
* the DynamoDB key encoders refuse non-uuid ids and stay disjoint from every
  existing key family (the project list, the task range, the claim partitions);
* the Postgres tables, the composite "must be attached" FKs on projects, epics
  and tasks, and their delete behaviour;
* on BOTH backends, client data written ahead of the code that uses it is
  invisible to today's reads and is removed with its project (rollback safety);
* the alembic revision upgrades, downgrades and re-upgrades on a fresh database,
  and the migrated schema matches the models.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from app.storage import keys as K
from app.storage.base import StorageBackend
from app.storage.dto import ClientDTO, EpicDTO, ProjectDTO, TaskDTO

UTC = timezone.utc
_OVERRIDE_FKS = {"projects": "fk_projects_client_attached",
                 "epics": "fk_epics_client_attached",
                 "tasks": "fk_tasks_client_attached"}


# --------------------------------------------------------------------------- #
# DynamoDB key encoders (pure)
# --------------------------------------------------------------------------- #
def test_client_keys_shape_and_uuid_guard():
    cid = str(uuid.uuid4())
    assert K.client_pk(cid) == f"CLIENT#{cid}"
    assert K.client_sk() == "META"
    assert K.project_client_sk(cid) == f"PCLIENT#{cid}"
    assert K.project_client_sk(cid).startswith(K.project_client_prefix())
    assert K.gsi5_clients_pk() == "CLIENTS"
    assert K.gsi5_client_sk(cid) == cid
    assert K.gsi5_client_projects_pk(cid) == f"CLIENT#{cid}#PROJECTS"
    # A '#' (or any non-canonical id) could forge another key -- refused everywhere.
    for bad in ("x#PROJECTS", cid.upper(), "", "not-a-uuid", f"{cid}#y"):
        for enc in (K.client_pk, K.project_client_sk, K.gsi5_client_sk,
                    K.gsi5_client_projects_pk):
            with pytest.raises(ValueError):
                enc(bad)


def test_client_keys_disjoint_from_existing_key_families():
    cid = str(uuid.uuid4())
    # The client partition is never a project partition.
    assert not K.client_pk(cid).startswith("P#")
    assert not K.client_pk(cid).startswith("PRINCIPAL#")
    # GSI5: the client list and the reverse attachment list never share a
    # partition with the project list.
    gsi5 = {K.gsi5_pk(), K.gsi5_clients_pk(), K.gsi5_client_projects_pk(cid)}
    assert len(gsi5) == 3
    # PCLIENT# shares no prefix with any other SK family under P#<slug>, in
    # either direction, so no existing begins_with read can return it.
    pub = str(uuid.uuid4())
    others = [K.project_sk(), K.agent_sk("a"), K.epic_sk("E"), K.member_sk("s"),
              K.task_sk(pub), K.jira_config_sk(), K.counter_sk("n"),
              K.reservation_sk("n", 1), K.lock_sk("r"),
              K.status_interval_sk(datetime(2026, 1, 1, tzinfo=UTC), pub, 1),
              K.event_sk("t", "u"), K.decision_sk("t", "u"), K.chain_run_sk(pub),
              K.idempotency_sk("e", "k"), K.change_sk(1)]
    pc = K.project_client_sk(cid)
    families = {sk.split("#")[0] for sk in others}
    assert "PCLIENT" not in families
    for fam in families:
        assert not pc.startswith(fam)
        assert not fam.startswith("PCLIENT")


def test_dto_fields_default_none_and_protocol_declared():
    now = datetime(2026, 11, 15, tzinfo=UTC)
    assert ProjectDTO("p", "s", "n", None, "main", now, now).client_id is None
    assert EpicDTO("p", "E", "t", None, "backlog", 1.0).client_id is None
    from app.models import TaskStatus
    t = TaskDTO("p", "p", None, None, "t", None, TaskStatus.todo, None, None, None,
                None, "backlog", None, None, 1.0, 1)
    assert t.client_id is None
    assert set(ClientDTO.__dataclass_fields__) == {
        "public_id", "name", "currency", "portal_settings", "archived_at",
        "created_at", "updated_at"}
    for m in ("list_clients", "get_client", "create_client", "update_client",
              "archive_client", "list_project_clients", "attach_client",
              "detach_client"):
        assert hasattr(StorageBackend, m), m


# --------------------------------------------------------------------------- #
# Cross-backend: dormant client data is invisible to today's reads, and goes
# with its project (the state after a rollback to a pre-CLIENT-2 image).
# --------------------------------------------------------------------------- #
def _seed_dormant_client(app, slug):
    """Write a client + an attachment + overrides straight to the store, the
    way CLIENT-2/4 will. Returns the client's public_id."""
    cid = str(uuid.uuid4())
    if app._backend == "dynamodb":
        t = app._dynamo_table
        now = "2026-11-15T00:00:00+00:00"
        t.put_item(Item={"PK": K.client_pk(cid), "SK": K.client_sk(),
                         "type": "client", "public_id": cid, "name": "Acme",
                         "currency": "GBP", "created_at": now, "updated_at": now,
                         "GSI5PK": K.gsi5_clients_pk(),
                         "GSI5SK": K.gsi5_client_sk(cid)})
        t.put_item(Item={"PK": K.pk(slug), "SK": K.project_client_sk(cid),
                         "type": "project_client", "client_id": cid,
                         "project_public_id": t.get_item(Key={
                             "PK": K.pk(slug), "SK": K.project_sk()})["Item"]["public_id"],
                         "created_at": now,
                         "GSI5PK": K.gsi5_client_projects_pk(cid),
                         "GSI5SK": K.gsi5_sk(slug)})
        from boto3.dynamodb.conditions import Key
        rows = t.query(KeyConditionExpression=Key("PK").eq(K.pk(slug)))["Items"]
        for it in rows:
            if it.get("type") in ("project", "epic", "task"):
                t.update_item(Key={"PK": it["PK"], "SK": it["SK"]},
                              UpdateExpression="SET client_id = :c",
                              ExpressionAttributeValues={":c": cid})
        return cid
    from app.extensions import db
    with app.app_context():
        pid = db.session.execute(sa.text("SELECT id FROM projects WHERE slug = :s"),
                                 {"s": slug}).scalar_one()
        kid = db.session.execute(sa.text(
            "INSERT INTO clients (public_id, name, currency, created_at, updated_at) "
            "VALUES (:p, 'Acme', 'GBP', now(), now()) RETURNING id"),
            {"p": cid}).scalar_one()
        db.session.execute(sa.text(
            "INSERT INTO project_clients (project_id, client_id, created_at) "
            "VALUES (:p, :c, now())"), {"p": pid, "c": kid})
        for table, col in (("projects", "id"), ("epics", "project_id"),
                           ("tasks", "project_id")):
            db.session.execute(sa.text(
                f"UPDATE {table} SET client_id = :c WHERE {col} = :p"),
                {"c": kid, "p": pid})
        db.session.commit()
    return cid


def _client_rows(app, cid):
    """(client rows, attachment rows) still stored for ``cid``. On DynamoDB the
    attachment count reads GSI5, which is immediately consistent on DynamoDB
    Local only; against real DynamoDB this would need a retry."""
    if app._backend == "dynamodb":
        from boto3.dynamodb.conditions import Key
        t = app._dynamo_table
        clients = t.query(KeyConditionExpression=Key("PK").eq(K.client_pk(cid)))["Items"]
        att = t.query(IndexName=K.GSI5, KeyConditionExpression=Key("GSI5PK").eq(
            K.gsi5_client_projects_pk(cid)))["Items"]
        return len(clients), len(att)
    from app.extensions import db
    with app.app_context():
        n_c = db.session.execute(sa.text(
            "SELECT count(*) FROM clients WHERE public_id = :p"), {"p": cid}).scalar_one()
        n_a = db.session.execute(sa.text(
            "SELECT count(*) FROM project_clients pc JOIN clients c ON c.id = pc.client_id "
            "WHERE c.public_id = :p"), {"p": cid}).scalar_one()
        return n_c, n_a


def _stored_overrides(app, slug):
    """The raw stored ``client_id`` on the project, its epic and its task, as
    client public_ids."""
    if app._backend == "dynamodb":
        from boto3.dynamodb.conditions import Key
        rows = app._dynamo_table.query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug)))["Items"]
        return {it["type"]: it.get("client_id") for it in rows
                if it.get("type") in ("project", "epic", "task")}
    from app.extensions import db
    with app.app_context():
        q = ("SELECT c.public_id FROM {t} x JOIN clients c ON c.id = x.client_id "
             "JOIN projects p ON p.id = x.{col} WHERE p.slug = :s")
        return {name: str(db.session.execute(sa.text(q.format(t=t, col=col)),
                                             {"s": slug}).scalar_one())
                for name, t, col in (("project", "projects", "id"),
                                     ("epic", "epics", "project_id"),
                                     ("task", "tasks", "project_id"))}


def test_dormant_client_data_is_invisible_and_cascades_with_project(app, client, project):
    assert client.post(f"/api/v1/projects/{project}/epics",
                       json={"key": "E", "title": "Epic"}).status_code == 201
    r = client.post(f"/api/v1/projects/{project}/tasks",
                    json={"title": "T", "epic_key": "E"})
    assert r.status_code == 201, r.get_json()
    before = {
        "projects": client.get("/api/v1/projects").get_json(),
        "project": client.get(f"/api/v1/projects/{project}").get_json(),
        "epics": client.get(f"/api/v1/projects/{project}/epics").get_json(),
        "tasks": client.get(f"/api/v1/projects/{project}/tasks").get_json(),
    }
    export_before = client.get(f"/api/v1/projects/{project}/export?format=json")
    assert export_before.status_code == 200

    cid = _seed_dormant_client(app, project)
    assert _client_rows(app, cid) == (1, 1)

    # Since CLIENT-4 the reads SHOW the overrides (client_id, and on epics/tasks
    # effective_client_id) and are otherwise unchanged; since CLIENT-6 the JSON
    # export carries the overrides too (checked below).
    def _strip(rows):
        rows = rows if isinstance(rows, list) else [rows]
        return [{k: v for k, v in r.items() if k not in ("client_id", "effective_client_id")}
                for r in rows]

    for key, url in (("projects", "/api/v1/projects"), ("project", f"/api/v1/projects/{project}"),
                     ("epics", f"/api/v1/projects/{project}/epics"),
                     ("tasks", f"/api/v1/projects/{project}/tasks")):
        after = client.get(url).get_json()
        assert _strip(after) == _strip(before[key]), key
        for row in (after if isinstance(after, list) else [after]):
            assert row["client_id"] == cid, key
            if key in ("epics", "tasks"):
                assert row["effective_client_id"] == cid, key
    export_after = client.get(f"/api/v1/projects/{project}/export?format=json")
    assert export_after.status_code == 200
    doc = export_after.get_json()
    assert doc["project"]["client_id"] == cid
    assert all(row["client_id"] == cid for row in doc["epics"] + doc["tasks"])

    # Today's writes on every level succeed and leave the stored override alone
    # (the read-modify-put paths on DynamoDB must carry the attribute through).
    tid = r.get_json()["public_id"]
    assert client.patch(f"/api/v1/projects/{project}",
                        json={"name": "Renamed"}).status_code == 200
    assert client.patch(f"/api/v1/projects/{project}/epics/E",
                        json={"title": "Epic 2"}).status_code == 200
    t = client.get(f"/api/v1/projects/{project}/tasks/{tid}")
    assert client.patch(f"/api/v1/projects/{project}/tasks/{tid}", json={"title": "T2"},
                        headers={"If-Match": t.headers["ETag"]}).status_code == 200
    claimed = client.post(f"/api/v1/projects/{project}/tasks/claim-next",
                          json={"agent": "a1"})
    assert claimed.status_code == 200 and claimed.get_json()["public_id"] == tid
    assert client.post(f"/api/v1/projects/{project}/tasks/{tid}/complete",
                       json={"agent": "a1"},
                       headers={"If-Match": claimed.headers["ETag"]}).status_code == 200
    assert _stored_overrides(app, project) == {"project": cid, "epic": cid, "task": cid}

    # Deleting the project removes its attachment; the client itself survives.
    assert client.delete(f"/api/v1/projects/{project}").status_code in (200, 204)
    assert _client_rows(app, cid) == (1, 0)


# --------------------------------------------------------------------------- #
# Postgres tables + constraints (the shared app fixture's create_all schema)
# --------------------------------------------------------------------------- #
def _project(db, slug):
    return db.session.execute(sa.text(
        "INSERT INTO projects (public_id, slug, name, default_branch, created_at, "
        "updated_at) VALUES (:p, :s, :s, 'main', now(), now()) RETURNING id"),
        {"p": str(uuid.uuid4()), "s": slug}).scalar_one()


def _client(db, currency="GBP"):
    return db.session.execute(sa.text(
        "INSERT INTO clients (public_id, name, currency, created_at, updated_at) "
        "VALUES (:p, 'Acme', :c, now(), now()) RETURNING id"),
        {"p": str(uuid.uuid4()), "c": currency}).scalar_one()


def _attach(db, pid, kid):
    db.session.execute(sa.text(
        "INSERT INTO project_clients (project_id, client_id, created_at) "
        "VALUES (:p, :c, now())"), {"p": pid, "c": kid})


def _epic(db, pid, key="E", kid=None):
    return db.session.execute(sa.text(
        "INSERT INTO epics (public_id, project_id, key, title, section, position, "
        "client_id, created_at, updated_at) VALUES (:pub, :p, :k, 't', 'backlog', 1, "
        ":c, now(), now()) RETURNING id"),
        {"pub": str(uuid.uuid4()), "p": pid, "k": key, "c": kid}).scalar_one()


def _task(db, pid, kid=None, epic_id=None):
    return db.session.execute(sa.text(
        "INSERT INTO tasks (public_id, project_id, epic_id, title, status, section, "
        "position, version, client_id, created_at, updated_at) VALUES (:pub, :p, :e, "
        "'t', 'todo', 'backlog', 1000, 1, :c, now(), now()) RETURNING id"),
        {"pub": str(uuid.uuid4()), "p": pid, "e": epic_id, "c": kid}).scalar_one()


def _set(db, table, row_id, kid):
    db.session.execute(sa.text(f"UPDATE {table} SET client_id = :c WHERE id = :i"),
                       {"c": kid, "i": row_id})


def _detach(db, pid, kid):
    db.session.execute(sa.text(
        "DELETE FROM project_clients WHERE project_id = :p AND client_id = :c"),
        {"p": pid, "c": kid})


@pytest.mark.postgres_only
def test_postgres_currency_check_and_attachment_keys(app):
    from app.extensions import db
    with app.app_context():
        for bad in ("gbp", "GB", "GBPX", "", "G1P"):
            with pytest.raises(sa.exc.IntegrityError):
                _client(db, bad)
            db.session.rollback()
        # portal_settings is NULL or a JSON object, never a scalar or an array.
        cid = _client(db)
        for ok in ("{}", '{"hours": true}'):
            db.session.execute(sa.text(
                "UPDATE clients SET portal_settings = CAST(:v AS JSONB) WHERE id = :c"),
                {"v": ok, "c": cid})
        db.session.commit()
        for bad in ("[]", '"x"', "true", "null"):
            with pytest.raises(sa.exc.IntegrityError):
                db.session.execute(sa.text(
                    "UPDATE clients SET portal_settings = CAST(:v AS JSONB) "
                    "WHERE id = :c"), {"v": bad, "c": cid})
            db.session.rollback()
        pid, kid = _project(db, "c1"), _client(db)
        _attach(db, pid, kid)
        db.session.commit()
        # Task 18b3aaaf: the per-pair settings obey the same object-or-NULL CHECK.
        for ok in ("{}", '{"show_hours": true}'):
            db.session.execute(sa.text(
                "UPDATE project_clients SET portal_settings = CAST(:v AS JSONB) "
                "WHERE project_id = :p AND client_id = :c"), {"v": ok, "p": pid, "c": kid})
        db.session.commit()
        for bad in ("[]", '"x"', "true", "null"):
            with pytest.raises(sa.exc.IntegrityError):
                db.session.execute(sa.text(
                    "UPDATE project_clients SET portal_settings = CAST(:v AS JSONB) "
                    "WHERE project_id = :p AND client_id = :c"),
                    {"v": bad, "p": pid, "c": kid})
            db.session.rollback()
        with pytest.raises(sa.exc.IntegrityError):      # PK(project_id, client_id)
            _attach(db, pid, kid)
        db.session.rollback()
        with pytest.raises(sa.exc.IntegrityError):      # unknown client
            _attach(db, pid, 999_999)
        db.session.rollback()
        # A client is never hard-deleted while attached (ON DELETE RESTRICT).
        with pytest.raises(sa.exc.IntegrityError):
            db.session.execute(sa.text("DELETE FROM clients WHERE id = :c"), {"c": kid})
        db.session.rollback()


@pytest.mark.postgres_only
@pytest.mark.parametrize("table", ["projects", "epics", "tasks"])
def test_postgres_override_must_be_attached_and_blocks_detach(app, table):
    from app.extensions import db
    with app.app_context():
        pid, other = _project(db, "c2"), _project(db, "c2b")
        kid, unattached = _client(db), _client(db)
        _attach(db, pid, kid)
        _attach(db, other, unattached)      # attached, but to ANOTHER project
        eid = _epic(db, pid)
        tid = _task(db, pid, epic_id=eid)
        db.session.commit()
        row = {"projects": pid, "epics": eid, "tasks": tid}[table]

        # NULL (inherit) is always allowed; an unattached or unknown client is not,
        # including one attached only to a different project.
        for bad in (unattached, 999_999):
            with pytest.raises(sa.exc.IntegrityError) as exc:
                _set(db, table, row, bad)
            assert _OVERRIDE_FKS[table] in str(exc.value)
            db.session.rollback()
        _set(db, table, row, kid)
        db.session.commit()

        # Detach is refused while the override still names the client ...
        with pytest.raises(sa.exc.IntegrityError) as exc:
            _detach(db, pid, kid)
        assert _OVERRIDE_FKS[table] in str(exc.value)
        db.session.rollback()
        # ... and allowed once it no longer does.
        _set(db, table, row, None)
        _detach(db, pid, kid)
        db.session.commit()


@pytest.mark.postgres_only
def test_postgres_project_delete_cascades_through_referenced_attachment(app):
    """Project delete cascades through a referenced attachment: a project whose
    own row, epics and tasks all name an attached client can still be deleted,
    both in one SQL statement and through the adapter's ORM delete, even though
    the override FKs are ON DELETE RESTRICT."""
    from app.extensions import db
    with app.app_context():
        for slug, via_adapter in (("c3", False), ("c4", True)):
            pid, kid = _project(db, slug), _client(db)
            _attach(db, pid, kid)
            eid = _epic(db, pid, kid=kid)
            _task(db, pid, kid=kid, epic_id=eid)
            _set(db, "projects", pid, kid)
            db.session.commit()
            if via_adapter:
                app.storage.delete_project(slug)
            else:
                db.session.execute(sa.text("DELETE FROM projects WHERE id = :p"),
                                   {"p": pid})
                db.session.commit()
            left = db.session.execute(sa.text(
                "SELECT (SELECT count(*) FROM project_clients WHERE project_id = :p), "
                "(SELECT count(*) FROM tasks WHERE project_id = :p), "
                "(SELECT count(*) FROM clients WHERE id = :c)"),
                {"p": pid, "c": kid}).one()
            assert tuple(left) == (0, 0, 1)     # the client survives


# --------------------------------------------------------------------------- #
# Alembic: upgrade -> downgrade -> upgrade on a FRESH database
# --------------------------------------------------------------------------- #
@pytest.mark.postgres_only
def test_migration_upgrade_downgrade_and_matches_models(app, monkeypatch):
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from app.extensions import db

    base = sa.engine.make_url(os.environ["TEST_DATABASE_URL"]
                              if "TEST_DATABASE_URL" in os.environ
                              else app.config["SQLALCHEMY_DATABASE_URI"])
    name = f"{base.database}_mig_{uuid.uuid4().hex[:8]}"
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
        cfg = Config()   # no ini: fileConfig would disable the app loggers
        cfg.set_main_option("script_location", os.path.join(root, "migrations"))
        script = ScriptDirectory.from_config(cfg)
        assert len(script.get_heads()) == 1
        below = script.get_revision("j4clients").down_revision

        command.upgrade(cfg, "head")
        eng = sa.create_engine(url)
        insp = sa.inspect(eng)
        assert {"clients", "project_clients"} <= set(insp.get_table_names())
        for table in _OVERRIDE_FKS:
            assert "client_id" in {c["name"] for c in insp.get_columns(table)}

        # The migrated schema must match the models for everything this task adds.
        with eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), db.metadata)
        mine = [d for d in diffs if "client" in repr(d)]
        assert mine == []

        # compare_metadata ignores CHECK constraints and FK actions, so compare
        # the definitions of every constraint this task adds, migrated vs model.
        q = sa.text(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid IN ('clients'::regclass, 'project_clients'::regclass) "
            "OR conname IN ('fk_projects_client_attached', 'fk_epics_client_attached', "
            "'fk_tasks_client_attached')")
        with eng.connect() as conn:
            migrated = dict(conn.execute(q).all())
        with app.app_context():
            fixture = dict(db.session.execute(q).all())
        assert set(_OVERRIDE_FKS.values()) <= set(migrated)
        assert "ck_clients_currency" in migrated
        # Constraint NAMES may differ for unnamed PK/FK/UNIQUE; definitions may not.
        assert sorted(migrated.values()) == sorted(fixture.values())
        for fk in _OVERRIDE_FKS.values():
            assert "ON DELETE RESTRICT" in migrated[fk]
            assert "DEFERRABLE" not in migrated[fk]
        # compare_metadata does not compare a partial index's WHERE clause.
        iq = sa.text("SELECT indexname, indexdef FROM pg_indexes WHERE indexname IN "
                     "('ix_epics_client', 'ix_tasks_client', 'ix_project_clients_client')")
        with eng.connect() as conn:
            m_idx = dict(conn.execute(iq).all())
        with app.app_context():
            f_idx = dict(db.session.execute(iq).all())
        assert len(m_idx) == 3 and m_idx == f_idx
        assert "WHERE (client_id IS NOT NULL)" in m_idx["ix_tasks_client"]

        command.downgrade(cfg, below)
        insp = sa.inspect(eng)
        assert not ({"clients", "project_clients"} & set(insp.get_table_names()))
        for table in _OVERRIDE_FKS:
            assert "client_id" not in {c["name"] for c in insp.get_columns(table)}

        command.upgrade(cfg, "head")
        assert "clients" in sa.inspect(eng).get_table_names()
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
