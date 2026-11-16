"""TIME-2: the time-entry schema (time_entries, the running-timer sentinel and
the per-task running index).

Schema only -- no adapter reads or writes time entries yet (TIME-3). This proves:
* the DynamoDB key encoders refuse non-uuid ids and unsafe principals, sort by
  start time, and stay disjoint from every existing key family;
* the Postgres table: one running timer per principal ACROSS projects (H9), the
  CHECKs, and the delete behaviour (project CASCADE, task SET NULL);
* on BOTH backends, time data written ahead of the code that uses it is
  invisible to today's reads, survives a task delete and goes with its project;
* the alembic revision upgrades, downgrades and re-upgrades on a fresh database,
  and the migrated schema matches the models.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.models import TIME_ENTRY_SOURCES
from app.storage import keys as K
from app.storage.base import StorageBackend
from app.storage.dto import TimeEntryDTO

UTC = timezone.utc
T0 = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
_MIG_INDEXES = ("uq_one_running_timer", "ix_time_entries_task_started",
                "ix_time_entries_task_pubid_started",
                "ix_time_entries_principal_started", "ix_time_entries_project_started")


# --------------------------------------------------------------------------- #
# DynamoDB key encoders (pure)
# --------------------------------------------------------------------------- #
def test_time_keys_shape_and_guards():
    eid, tid, sub = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    assert K.time_entry_sk(eid) == f"TE#{eid}"
    assert K.time_entry_sk(eid).startswith(K.time_entry_prefix())
    assert K.timer_pk(sub) == f"PRINCIPAL#{sub}" == K.principal_pk(sub)
    assert K.timer_sk() == "TIMER"
    assert K.task_running_sk(tid) == f"TRUN#{tid}"
    assert K.task_running_sk(tid).startswith(K.task_running_prefix())
    assert K.gsi1_time_task_pk("s", tid) == f"P#s#TTASK#{tid}"
    assert K.gsi2_time_user_pk("s", sub) == f"P#s#TUSER#{sub}"
    assert K.gsi4_feed_pk("s", K.FEED_TIME_ENTRY) == "P#s#FEED#TE"
    assert K.time_entry_gsi_sk(T0, eid) == f"2026-11-16T09:00:00.000000Z#{eid}"
    # Ids are interpolated into keys: anything but a canonical uuid is refused.
    for bad in ("x#TIMER", eid.upper(), "", "not-a-uuid", f"{eid}#y"):
        for enc in (K.time_entry_sk, K.task_running_sk,
                    lambda v: K.gsi1_time_task_pk("s", v),
                    lambda v: K.time_entry_gsi_sk(T0, v)):
            with pytest.raises(ValueError):
                enc(bad)
    # A principal is the last key segment: non-empty, no '#'.
    for bad in ("", "a#b", "#", None, 7, "a\x00b", "x" * 257, "a\ud800"):
        for enc in (K.require_principal_sub, K.timer_pk,
                    lambda v: K.gsi2_time_user_pk("s", v)):
            with pytest.raises(ValueError):
                enc(bad)
    assert K.require_principal_sub("local-dev") == "local-dev"
    assert K.require_principal_sub("x" * 256) == "x" * 256
    with pytest.raises(ValueError):
        K.time_entry_gsi_sk(datetime(2026, 1, 1), eid)   # naive datetime


def test_time_entry_gsi_sort_key_is_chronological_and_range_inclusive():
    eid = str(uuid.uuid4())
    times = [T0 + timedelta(microseconds=m) for m in (0, 1, 999_999, 1_000_000)]
    times.append(T0.astimezone(timezone(timedelta(hours=5))) + timedelta(hours=1))
    sks = [K.time_entry_gsi_sk(t, eid) for t in times]
    assert sks == sorted(sks)
    lo, hi = K.time_entry_gsi_range(T0, T0 + timedelta(hours=1))
    assert lo <= K.time_entry_gsi_sk(T0, eid) <= hi                    # at start
    assert lo <= K.time_entry_gsi_sk(T0 + timedelta(hours=1), eid) <= hi  # at end
    assert not K.time_entry_gsi_sk(T0 - timedelta(microseconds=1), eid) >= lo
    assert not K.time_entry_gsi_sk(T0 + timedelta(hours=1, microseconds=1), eid) <= hi


def test_time_keys_disjoint_from_existing_key_families():
    eid, tid, sub = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    # TE# and TRUN# share no prefix with any other SK family under P#<slug>, in
    # either direction, so no existing begins_with read can return them.
    others = [K.project_sk(), K.agent_sk("a"), K.epic_sk("E"), K.member_sk("s"),
              K.task_sk(tid), K.jira_config_sk(), K.counter_sk("n"),
              K.reservation_sk("n", 1), K.lock_sk("r"),
              K.status_interval_sk(T0, tid, 1), K.project_client_sk(eid),
              K.event_sk("t", "u"), K.decision_sk("t", "u"), K.chain_run_sk(tid),
              K.idempotency_sk("e", "k"), K.change_sk(1)]
    families = {sk.split("#")[0] for sk in others}
    for mine in (K.time_entry_sk(eid), K.task_running_sk(tid)):
        fam = mine.split("#")[0]
        assert fam not in families
        for other in families:
            assert not mine.startswith(other + "#") and not mine.startswith(other)
            assert not other.startswith(fam)
    assert not K.task_sk(tid).startswith(K.time_entry_prefix())
    assert not K.task_sk(tid).startswith(K.task_running_prefix())
    # The sentinel is never in a project partition, and in the principal's
    # partition it is a different item from the project-folder layout.
    assert not K.timer_pk(sub).startswith("P#")
    assert K.timer_sk() != K.project_folders_sk()
    # GSI partitions: the new ones never equal an existing one on the same index.
    assert K.gsi1_time_task_pk("s", tid) not in {
        K.gsi1_status_pk("s", "todo"), K.gsi1_status_task_pk("s", tid)}
    assert K.gsi2_time_user_pk("s", sub) != K.gsi2_owner_pk("s", sub)
    assert len({K.gsi4_feed_pk("s", k) for k in (
        K.FEED_EVENT, K.FEED_TASK_NOTE, K.FEED_EPIC_NOTE, K.FEED_TIME_ENTRY)}) == 4


def test_dto_and_protocol_declared():
    assert set(TimeEntryDTO.__dataclass_fields__) == {
        "public_id", "project", "task_pubid", "principal_sub", "principal_label",
        "started_at", "ended_at", "source", "note", "invoiced_at", "version",
        "created_at", "updated_at", "is_new"}
    assert TIME_ENTRY_SOURCES == ("manual", "auto", "edit", "cap")
    from app.storage.base import TIMER_MAX_RUNNERS_PER_TASK
    assert TIMER_MAX_RUNNERS_PER_TASK == 10
    for m in ("start_timer", "stop_timer", "get_running_timer", "get_time_entry",
              "list_time_entries", "list_task_time_entries", "create_time_entry",
              "update_time_entry", "delete_time_entry"):
        assert hasattr(StorageBackend, m), m


# --------------------------------------------------------------------------- #
# Cross-backend: dormant time data is invisible to today's reads, survives a
# task delete, and goes with its project (the state after a rollback to a
# pre-TIME-3 image).
# --------------------------------------------------------------------------- #
def _seed_dormant_time(app, slug, task_pubid, sub):
    """Write one finished and one running entry the way TIME-3 will, plus (on
    DynamoDB) the running-timer sentinel and the per-task running index.
    Returns the two entry ids."""
    done_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
    if app._backend == "dynamodb":
        t = app._dynamo_table
        project_pubid = t.get_item(Key={"PK": K.pk(slug), "SK": K.project_sk()}
                                   )["Item"]["public_id"]
        now = K.interval_ts(T0)
        for eid, start, end in ((done_id, T0, T0 + timedelta(hours=1)),
                                (run_id, T0 + timedelta(hours=2), None)):
            item = {"PK": K.pk(slug), "SK": K.time_entry_sk(eid), "type": "time_entry",
                    "public_id": eid, "task_public_id": task_pubid,
                    "project_public_id": project_pubid,
                    "principal_sub": sub, "started_at": K.interval_ts(start),
                    "source": "manual", "version": 1,
                    "created_at": now, "updated_at": now,
                    "GSI1PK": K.gsi1_time_task_pk(slug, task_pubid),
                    "GSI1SK": K.time_entry_gsi_sk(start, eid),
                    "GSI2PK": K.gsi2_time_user_pk(slug, sub),
                    "GSI2SK": K.time_entry_gsi_sk(start, eid),
                    "GSI4PK": K.gsi4_feed_pk(slug, K.FEED_TIME_ENTRY),
                    "GSI4SK": K.time_entry_gsi_sk(start, eid)}
            if end is not None:
                item["ended_at"] = K.interval_ts(end)
            t.put_item(Item=item)
        t.put_item(Item={"PK": K.timer_pk(sub), "SK": K.timer_sk(), "type": "timer",
                         "entry_id": run_id, "slug": slug,
                         "project_public_id": project_pubid,
                         "task_public_id": task_pubid})
        t.put_item(Item={"PK": K.pk(slug), "SK": K.task_running_sk(task_pubid),
                         "type": "task_running", "runners": {f"{sub}#{run_id}"},
                         "project_public_id": project_pubid,
                         "rv": 1})
        return done_id, run_id
    from app.extensions import db
    with app.app_context():
        pid, tid = db.session.execute(sa.text(
            "SELECT p.id, t.id FROM projects p JOIN tasks t ON t.project_id = p.id "
            "WHERE p.slug = :s AND t.public_id = :t"),
            {"s": slug, "t": task_pubid}).one()
        for eid, start, end in ((done_id, T0, T0 + timedelta(hours=1)),
                                (run_id, T0 + timedelta(hours=2), None)):
            db.session.execute(sa.text(
                "INSERT INTO time_entries (public_id, project_id, task_id, "
                "task_public_id, principal_sub, started_at, ended_at, source, version, "
                "created_at, updated_at) VALUES (:e, :p, :t, :tp, :s, :a, :b, 'manual', "
                "1, now(), now())"),
                {"e": eid, "p": pid, "t": tid, "tp": task_pubid, "s": sub,
                 "a": start, "b": end})
        db.session.commit()
    return done_id, run_id


def _stored_time(app, slug, sub):
    """(entries in the project, running-index items, sentinels for ``sub``)."""
    if app._backend == "dynamodb":
        from boto3.dynamodb.conditions import Key
        t = app._dynamo_table
        rows = t.query(KeyConditionExpression=Key("PK").eq(K.pk(slug)),
                       ConsistentRead=True)["Items"]
        n_te = sum(1 for r in rows if r["SK"].startswith(K.time_entry_prefix()))
        n_run = sum(1 for r in rows if r["SK"].startswith(K.task_running_prefix()))
        n_timer = len(t.query(KeyConditionExpression=Key("PK").eq(K.timer_pk(sub)),
                              ConsistentRead=True)["Items"])
        return n_te, n_run, n_timer
    from app.extensions import db
    with app.app_context():
        n_te = db.session.execute(sa.text(
            "SELECT count(*) FROM time_entries te JOIN projects p "
            "ON p.id = te.project_id WHERE p.slug = :s"), {"s": slug}).scalar_one()
        n_running = db.session.execute(sa.text(
            "SELECT count(*) FROM time_entries WHERE principal_sub = :u "
            "AND ended_at IS NULL"), {"u": sub}).scalar_one()
        return n_te, None, n_running


def test_dormant_time_data_is_invisible_survives_task_delete_and_cascades(
        app, client, project):
    keep = client.post(f"/api/v1/projects/{project}/tasks", json={"title": "Keep"})
    gone = client.post(f"/api/v1/projects/{project}/tasks", json={"title": "Gone"})
    assert keep.status_code == gone.status_code == 201
    sub = str(uuid.uuid4())

    def _reads():
        return {
            "projects": client.get("/api/v1/projects").get_json(),
            "project": client.get(f"/api/v1/projects/{project}").get_json(),
            "tasks": client.get(f"/api/v1/projects/{project}/tasks").get_json(),
            "task": client.get(f"/api/v1/projects/{project}/tasks/"
                               f"{gone.get_json()['public_id']}").get_json(),
            "events": client.get(f"/api/v1/projects/{project}/events").get_json(),
            "notes": client.get(f"/api/v1/projects/{project}/notes").get_json(),
            "by_owner": client.get(f"/api/v1/projects/{project}/tasks",
                                   query_string={"owner": sub}).get_json(),
            "by_status": client.get(f"/api/v1/projects/{project}/tasks",
                                    query_string={"status": "todo"}).get_json(),
            "changes": client.get(f"/api/v1/projects/{project}/changes",
                                  query_string={"since": 0}).get_json(),
            "head": client.get(f"/api/v1/projects/{project}/changes/head").get_json(),
            "folders": (lambda r: (r.status_code, r.get_json()))(
                client.get("/api/v1/me/project-folders")),
        }

    before = _reads()
    gone_id = gone.get_json()["public_id"]
    done_id, run_id = _seed_dormant_time(app, project, gone_id, sub)
    assert _stored_time(app, project, sub) == (
        (2, 1, 1) if app._backend == "dynamodb" else (2, None, 1))

    # No existing read returns or is changed by the time data.
    assert _reads() == before
    export = client.get(f"/api/v1/projects/{project}/export?format=json")
    assert export.status_code == 200
    text = export.get_data(as_text=True)
    for needle in (done_id, run_id, sub, "time_entr", "TRUN#", '"runners"'):
        assert needle not in text, needle
    md = client.get(f"/api/v1/projects/{project}/export")
    assert md.status_code == 200 and run_id not in md.get_data(as_text=True)

    # Deleting the task keeps its entries (reports outlive the task) and leaves
    # the rest of the project's reads intact.
    t = client.get(f"/api/v1/projects/{project}/tasks/{gone_id}")
    assert client.delete(f"/api/v1/projects/{project}/tasks/{gone_id}",
                         headers={"If-Match": t.headers["ETag"]}).status_code in (200, 204)
    assert _stored_time(app, project, sub)[0] == 2
    if app._backend == "postgres":
        from app.extensions import db
        with app.app_context():
            assert db.session.execute(sa.text(
                "SELECT count(*) FROM time_entries WHERE task_public_id = :t "
                "AND task_id IS NULL"), {"t": gone_id}).scalar_one() == 2
    listed = client.get(f"/api/v1/projects/{project}/tasks").get_json()
    assert [r["public_id"] for r in listed] == [keep.get_json()["public_id"]]

    # Deleting the project removes every entry and running index in it.
    assert client.delete(f"/api/v1/projects/{project}").status_code in (200, 204)
    n_te, n_run, _ = _stored_time(app, project, sub)
    assert n_te == 0 and n_run in (0, None)
    # On Postgres the running row WAS the lock, so the slot is free again. On
    # DynamoDB the sentinel lives outside the project partition: stopping it is
    # delete_project's job from TIME-3 on, and the stale-sentinel rule in
    # ``StorageBackend`` is the backstop. Not asserted here either way.
    if app._backend == "postgres":
        assert _stored_time(app, project, sub)[2] == 0


# --------------------------------------------------------------------------- #
# Postgres table + constraints (the shared app fixture's create_all schema)
# --------------------------------------------------------------------------- #
def _pg_project(db, slug):
    return db.session.execute(sa.text(
        "INSERT INTO projects (public_id, slug, name, default_branch, created_at, "
        "updated_at) VALUES (:p, :s, :s, 'main', now(), now()) RETURNING id"),
        {"p": str(uuid.uuid4()), "s": slug}).scalar_one()


def _pg_task(db, pid):
    pub = str(uuid.uuid4())
    tid = db.session.execute(sa.text(
        "INSERT INTO tasks (public_id, project_id, title, status, section, "
        "position, version, created_at, updated_at) VALUES (:pub, :p, 't', 'todo', "
        "'backlog', 1000, 1, now(), now()) RETURNING id"),
        {"pub": pub, "p": pid}).scalar_one()
    return tid, pub


def _pg_entry(db, pid, task, sub, start=T0, end=None, source="manual",
              invoiced=None, version=1):
    tid, pub = task
    return db.session.execute(sa.text(
        "INSERT INTO time_entries (public_id, project_id, task_id, task_public_id, "
        "principal_sub, started_at, ended_at, source, invoiced_at, version, "
        "created_at, updated_at) VALUES (:e, :p, :t, :tp, :s, :a, :b, :src, :inv, "
        ":v, now(), now()) RETURNING id"),
        {"e": str(uuid.uuid4()), "p": pid, "t": tid, "tp": pub, "s": sub,
         "a": start, "b": end, "src": source, "inv": invoiced,
         "v": version}).scalar_one()


@pytest.mark.postgres_only
def test_postgres_one_running_timer_per_principal_across_projects(app):
    from app.extensions import db
    with app.app_context():
        p1, p2 = _pg_project(db, "t1"), _pg_project(db, "t2")
        a, b = _pg_task(db, p1), _pg_task(db, p2)
        _pg_entry(db, p1, a, "alice")
        db.session.commit()
        # H9: a second running timer for the same person is refused, on the same
        # task, another task, or another PROJECT.
        for pid, task in ((p1, a), (p2, b)):
            with pytest.raises(sa.exc.IntegrityError) as exc:
                _pg_entry(db, pid, task, "alice", start=T0 + timedelta(hours=1))
            assert "uq_one_running_timer" in str(exc.value)
            db.session.rollback()
        # Finished entries never count, and another person is independent.
        _pg_entry(db, p2, b, "alice", end=T0 + timedelta(minutes=5))
        _pg_entry(db, p2, b, "bob")
        db.session.commit()
        # Stopping frees the slot.
        db.session.execute(sa.text(
            "UPDATE time_entries SET ended_at = started_at + interval '1 hour' "
            "WHERE principal_sub = 'alice' AND ended_at IS NULL"))
        _pg_entry(db, p2, b, "alice", start=T0 + timedelta(hours=3))
        db.session.commit()


@pytest.mark.postgres_only
def test_postgres_time_entry_checks(app):
    from app.extensions import db
    with app.app_context():
        pid = _pg_project(db, "t3")
        task = _pg_task(db, pid)
        db.session.commit()
        cases = [
            ("ck_time_entries_order", dict(end=T0 - timedelta(seconds=1))),
            ("ck_time_entries_source", dict(source="agent")),
            ("ck_time_entries_invoiced_closed", dict(invoiced=T0)),
            ("ck_time_entries_principal", dict(sub="")),
            ("ck_time_entries_principal", dict(sub="a#b")),
            ("ck_time_entries_principal", dict(sub="x" * 257)),
            ("ck_time_entries_version", dict(version=0)),
        ]
        for name, kw in cases:
            sub = kw.pop("sub", "carol")
            with pytest.raises(sa.exc.IntegrityError) as exc:
                _pg_entry(db, pid, task, sub, **kw)
            assert name in str(exc.value), name
            db.session.rollback()
        # Boundary cases that are allowed: zero length, every source, and a
        # finished invoiced entry.
        _pg_entry(db, pid, task, "x" * 256, end=T0)
        for i, src in enumerate(TIME_ENTRY_SOURCES):
            start = T0 + timedelta(hours=i)
            _pg_entry(db, pid, task, "carol", start=start, end=start, source=src,
                      invoiced=start)
        db.session.commit()


@pytest.mark.postgres_only
def test_postgres_delete_behaviour(app):
    """Task delete keeps the entry (SET NULL, the pubid survives); project
    delete removes it, including a running one, through SQL and the adapter."""
    from app.extensions import db
    with app.app_context():
        pid = _pg_project(db, "t4")
        task = _pg_task(db, pid)
        eid = _pg_entry(db, pid, task, "dave")
        db.session.commit()
        db.session.execute(sa.text("DELETE FROM tasks WHERE id = :t"), {"t": task[0]})
        db.session.commit()
        row = db.session.execute(sa.text(
            "SELECT task_id, task_public_id::text FROM time_entries WHERE id = :e"),
            {"e": eid}).one()
        assert row == (None, task[1])
        for slug, via_adapter in (("t4", False), ("t5", True)):
            if via_adapter:
                pid = _pg_project(db, slug)
                _pg_entry(db, pid, _pg_task(db, pid), "dave")
                db.session.commit()
                app.storage.delete_project(slug)
            else:
                db.session.execute(sa.text("DELETE FROM projects WHERE id = :p"),
                                   {"p": pid})
                db.session.commit()
            assert db.session.execute(sa.text(
                "SELECT count(*) FROM time_entries WHERE project_id = :p"),
                {"p": pid}).scalar_one() == 0
        # The running slot is free again.
        p6 = _pg_project(db, "t6")
        _pg_entry(db, p6, _pg_task(db, p6), "dave")
        db.session.commit()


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
        below = script.get_revision("k5timeentries").down_revision
        assert below == "j4clients"

        command.upgrade(cfg, "head")
        eng = sa.create_engine(url)
        assert "time_entries" in sa.inspect(eng).get_table_names()

        # The migrated schema must match the models for everything this task adds.
        with eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), db.metadata)
        assert [d for d in diffs if "time_entr" in repr(d)
                or "running_timer" in repr(d)] == []

        # compare_metadata ignores CHECKs, FK actions and partial-index WHERE
        # clauses, so compare those definitions directly, migrated vs model.
        q = sa.text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'time_entries'::regclass")
        iq = sa.text("SELECT indexname, indexdef FROM pg_indexes "
                     "WHERE tablename = 'time_entries'")
        with eng.connect() as conn:
            migrated, m_idx = dict(conn.execute(q).all()), dict(conn.execute(iq).all())
        with app.app_context():
            fixture = dict(db.session.execute(q).all())
            f_idx = dict(db.session.execute(iq).all())
        assert sorted(migrated.values()) == sorted(fixture.values())
        assert {"ck_time_entries_order", "ck_time_entries_source",
                "ck_time_entries_invoiced_closed", "ck_time_entries_principal",
                "ck_time_entries_version"} <= set(migrated)
        assert any("ON DELETE CASCADE" in d and "projects" in d for d in migrated.values())
        assert any("ON DELETE SET NULL" in d and "tasks" in d for d in migrated.values())
        assert set(_MIG_INDEXES) <= set(m_idx)
        for ix in _MIG_INDEXES:
            assert m_idx[ix] == f_idx[ix], ix
        assert "UNIQUE" in m_idx["uq_one_running_timer"]
        assert "WHERE (ended_at IS NULL)" in m_idx["uq_one_running_timer"]

        command.downgrade(cfg, below)
        assert "time_entries" not in sa.inspect(eng).get_table_names()
        command.upgrade(cfg, "head")
        assert "time_entries" in sa.inspect(eng).get_table_names()
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
