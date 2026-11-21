"""faffc225: the deleted-task record that keeps a deleted task's time
attributed to the right client.

* ``delete_task`` writes one record, in its transaction, on BOTH backends; a
  second delete of a re-created task overwrites it; it goes with the project.
* The DynamoDB key family is disjoint from every other SK family, and in
  particular from ``TASK#<pubid>`` (the delete's own child sweep).
* The alembic revision upgrades, downgrades and re-upgrades, and the migrated
  table matches the model.
The report attribution itself is in ``tests/test_report_aggregation.py``.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from app.extensions import db
from app.models import DeletedTask, Project
from app.storage import keys as K

SLUG = "demo"
T0 = datetime(2026, 11, 20, tzinfo=timezone.utc)


def _records(app, slug=SLUG):
    """``{pubid: (epic_key, client public_id)}`` as stored."""
    if app._backend == "postgres":
        from app.models import Client
        with app.app_context():
            rows = db.session.execute(
                sa.select(DeletedTask.task_public_id, DeletedTask.epic_key,
                          Client.public_id)
                .outerjoin(Client, Client.id == DeletedTask.client_id)
                .join(Project, Project.id == DeletedTask.project_id)
                .where(Project.slug == slug)).all()
        return {str(r[0]): (r[1], str(r[2]) if r[2] else None) for r in rows}
    from boto3.dynamodb.conditions import Key
    items = app._dynamo_table.query(
        KeyConditionExpression=Key("PK").eq(K.pk(slug)) & Key("SK").begins_with("TGONE#"),
        ConsistentRead=True)["Items"]
    return {i["task_pubid"]: (i.get("epic_key"), i.get("gone_client_id")) for i in items}


def test_task_gone_key_is_its_own_family():
    tid, eid = str(uuid.uuid4()), str(uuid.uuid4())
    mine = K.task_gone_sk(tid)
    others = [K.project_sk(), K.agent_sk("a"), K.epic_sk("E"), K.member_sk("s"),
              K.task_sk(tid), K.jira_config_sk(), K.counter_sk("n"),
              K.reservation_sk("n", 1), K.lock_sk("r"),
              K.status_interval_sk(T0, tid, 1), K.project_client_sk(eid),
              K.event_sk("t", "u"), K.decision_sk("t", "u"), K.chain_run_sk(tid),
              K.idempotency_sk("e", "k"), K.change_sk(1), K.time_entry_sk(eid),
              K.task_running_sk(tid)]
    fam = mine.split("#")[0]
    for other in {sk.split("#")[0] for sk in others}:
        assert fam != other
        assert not mine.startswith(other) and not other.startswith(fam)
    assert not mine.startswith(K.task_prefix(tid))
    assert mine.startswith(K.task_gone_prefix())
    with pytest.raises(ValueError):
        K.task_gone_sk("not-a-uuid")
    # An interrupted delete_project removes records WITH the time entries.
    from app.storage.dynamo import _TIME_RANK, _delete_project_rank
    assert _delete_project_rank(mine) == _TIME_RANK == _delete_project_rank(
        K.time_entry_sk(eid))


def test_delete_task_writes_the_record_and_project_delete_removes_it(app, client, project):
    r = client.post(f"/api/v1/projects/{SLUG}/epics", json={"key": "E1", "title": "e"})
    assert r.status_code == 201, r.get_json()
    a = client.post(f"/api/v1/projects/{SLUG}/tasks",
                    json={"title": "a", "epic_key": "E1"}).get_json()["public_id"]
    b = client.post(f"/api/v1/projects/{SLUG}/tasks",
                    json={"title": "b"}).get_json()["public_id"]
    with app.app_context():
        c = app.storage.create_client({"name": "C", "currency": "EUR"})
        app.storage.attach_client(SLUG, c.public_id)
        app.storage.update_task(SLUG, b, {"client_id": c.public_id}, None)
    assert _records(app) == {}
    for t in (a, b):
        assert client.delete(f"/api/v1/projects/{SLUG}/tasks/{t}").status_code == 204
    assert _records(app) == {a: ("E1", None), b: (None, c.public_id)}
    # The record does not keep the client attached: detach is allowed.
    with app.app_context():
        app.storage.detach_client(SLUG, c.public_id)
    assert client.delete(f"/api/v1/projects/{SLUG}").status_code in (200, 204)
    assert _records(app) == {}


def test_migration_upgrade_downgrade_and_matches_model(app, monkeypatch):
    if app._backend != "postgres":
        pytest.skip("alembic is Postgres-only")
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.script import ScriptDirectory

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
        cfg = Config()
        cfg.set_main_option("script_location", os.path.join(root, "migrations"))
        below = ScriptDirectory.from_config(cfg).get_revision("n9deletedtasks").down_revision
        command.upgrade(cfg, "head")
        eng = sa.create_engine(url)
        assert "deleted_tasks" in sa.inspect(eng).get_table_names()
        with eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), db.metadata)
        assert [d for d in diffs if "deleted_tasks" in repr(d)] == []
        q = sa.text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'deleted_tasks'::regclass")
        with eng.connect() as conn:
            migrated = dict(conn.execute(q).all())
        with app.app_context():
            fixture = dict(db.session.execute(q).all())
        assert sorted(migrated.values()) == sorted(fixture.values())
        assert any("ON DELETE CASCADE" in d and "projects" in d for d in migrated.values())
        assert any("ON DELETE RESTRICT" in d and "clients" in d for d in migrated.values())
        command.downgrade(cfg, below)
        assert "deleted_tasks" not in sa.inspect(eng).get_table_names()
        command.upgrade(cfg, "head")
        assert "deleted_tasks" in sa.inspect(eng).get_table_names()
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_dynamodb_legacy_noncanonical_task_deletes_without_a_record(app, client, project):
    """A task stored before STATUSLOG-5 under a non-canonical id can carry no
    time entry or interval, so its delete writes no record -- and must not
    500 on the uuid-only key."""
    if app._backend != "dynamodb":
        pytest.skip("Postgres stores public_id in a UUID column, always canonical")
    canon = client.post(f"/api/v1/projects/{SLUG}/tasks",
                        json={"title": "legacy"}).get_json()["public_id"]
    legacy = canon.upper()
    with app.app_context():
        st = app.storage
        item = st._get(K.pk(SLUG), K.task_sk(canon), consistent=True)
        st.table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
        item["SK"] = K.task_sk(legacy)
        item["public_id"] = legacy
        item.pop("key", None)
        st.table.put_item(Item=item)
        st.delete_task(SLUG, legacy)
    assert _records(app) == {}


def test_dynamodb_stranded_record_is_ignored(app, client, project):
    """A TGONE# record left by an earlier incarnation of the slug (another
    project public id) never attributes this project's time."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB stranded items")
    from app.storage import report as RP
    t = client.post(f"/api/v1/projects/{SLUG}/tasks", json={"title": "t"}).get_json()["public_id"]
    sub = str(uuid.uuid4())
    with app.app_context():
        c = app.storage.create_client({"name": "C", "currency": "EUR"})
        app.storage.create_time_entry(
            SLUG, t, {"started_at": T0.replace(hour=1), "ended_at": T0.replace(hour=2)},
            principal_sub=sub)
    assert client.delete(f"/api/v1/projects/{SLUG}/tasks/{t}").status_code == 204
    app._dynamo_table.update_item(
        Key={"PK": K.pk(SLUG), "SK": K.task_gone_sk(t)},
        UpdateExpression="SET project_public_id = :p, gone_client_id = :c",
        ExpressionAttributeValues={":p": str(uuid.uuid4()), ":c": c.public_id})
    with app.app_context():
        (r,) = app.storage.report_tuples(SLUG, start=T0, end=T0.replace(hour=3),
                                         include={"tracked"}, now=T0.replace(hour=4))
    assert (r.task_exists, r.task_client_id) == (False, None)
    assert RP.KIND_TRACKED == r.kind
