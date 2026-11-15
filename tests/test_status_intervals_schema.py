"""STATUSLOG-1: the status-interval schema (both backends' key/table shapes).

Schema only -- no adapter writes or reads exist yet (STATUSLOG-2/3). This proves:
* the DynamoDB key encoders sort chronologically and stay outside ``TASK#``;
* the Postgres ``status_intervals`` table and the ``tasks`` clock columns exist
  with their constraints and FK actions;
* the alembic revision upgrades, downgrades and re-upgrades on a fresh database,
  and the migrated schema matches the models.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.models import STATUS_INTERVAL_SOURCES, StatusInterval, Task
from app.storage import keys as K
from app.storage.base import StorageBackend
from app.storage.dto import StatusIntervalDTO

UTC = timezone.utc


# --------------------------------------------------------------------------- #
# DynamoDB key encoders (pure)
# --------------------------------------------------------------------------- #
def test_interval_ts_is_fixed_width_utc_and_rejects_naive():
    whole = datetime(2026, 11, 15, 12, 0, 0, tzinfo=UTC)          # microsecond == 0
    frac = datetime(2026, 11, 15, 12, 0, 0, 5, tzinfo=UTC)
    plus1 = datetime(2026, 11, 15, 13, 0, 0, tzinfo=timezone(timedelta(hours=1)))
    assert K.interval_ts(whole) == "2026-11-15T12:00:00.000000Z"
    assert len(K.interval_ts(whole)) == len(K.interval_ts(frac))
    assert K.interval_ts(plus1) == K.interval_ts(whole)        # normalised to UTC
    assert K.interval_ts(whole) < K.interval_ts(frac)
    with pytest.raises(ValueError):
        K.interval_ts(datetime(2026, 11, 15))


def test_status_interval_sk_sorts_chronologically_outside_task_range():
    pub = str(uuid.uuid4())
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    sks = [K.status_interval_sk(t0 + timedelta(microseconds=m), pub, 1)
           for m in (0, 1, 999_999, 1_000_000)]
    assert sks == sorted(sks)
    assert all(sk.startswith(K.status_interval_prefix()) for sk in sks)
    # The task list reads begins_with(SK, "TASK#"); intervals must never land there.
    assert not any(sk.startswith("TASK#") for sk in sks)


def test_status_interval_range_includes_both_endpoints():
    pub, start = str(uuid.uuid4()), datetime(2026, 3, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    lo, hi = K.status_interval_range(start, end)
    for left in (start, end, start + timedelta(hours=1)):
        assert lo <= K.status_interval_sk(left, pub, 99) <= hi
    assert K.status_interval_sk(end + timedelta(microseconds=1), pub, 1) > hi
    assert K.status_interval_sk(start - timedelta(microseconds=1), pub, 1) < lo


def test_gsi1_task_history_key_cannot_collide_with_claim_keys():
    pub = str(uuid.uuid4())
    hist = K.gsi1_status_task_pk("demo", pub)
    assert hist == f"P#demo#STTASK#{pub}"
    claim = {K.gsi1_status_pk("demo", s) for s in
             ("todo", "in_progress", "blocked", "deferred", "done",
              "superseded", "cancelled")}
    assert hist not in claim
    assert "#ST#" not in hist
    # A free-text pubid could forge another project's claim key -- refused.
    for bad in ("Y#ST#todo", pub.upper(), "not-a-uuid"):
        with pytest.raises(ValueError):
            K.gsi1_status_task_pk("a", bad)
        with pytest.raises(ValueError):
            K.status_interval_sk(datetime(2026, 1, 1, tzinfo=UTC), bad, 1)
    a = K.gsi1_status_task_sk(datetime(2026, 1, 1, tzinfo=UTC), 2)
    b = K.gsi1_status_task_sk(datetime(2026, 1, 2, tzinfo=UTC), 1)
    assert a < b
    # The version part is zero-padded (numeric order) and must be >= 1.
    t = datetime(2026, 1, 1, tzinfo=UTC)
    assert K.gsi1_status_task_sk(t, 9) < K.gsi1_status_task_sk(t, 10)
    with pytest.raises(ValueError):
        K.status_interval_sk(t, pub, 0)


def test_dto_and_protocol_declared():
    fields = set(StatusIntervalDTO.__dataclass_fields__)
    assert fields == {"task_pubid", "epic_key", "status", "entered_at", "left_at",
                      "to_status", "actor_sub", "actor_label", "source",
                      "task_version"}
    assert hasattr(StorageBackend, "list_status_intervals")
    assert hasattr(StorageBackend, "list_task_status_intervals")


# --------------------------------------------------------------------------- #
# Postgres table + constraints (via the shared app fixture's create_all schema)
# --------------------------------------------------------------------------- #
def _seed(db):
    pid = db.session.execute(sa.text(
        "INSERT INTO projects (public_id, slug, name, default_branch, created_at, updated_at) "
        "VALUES (:p, 'sl1', 'SL1', 'main', now(), now()) RETURNING id"),
        {"p": str(uuid.uuid4())}).scalar_one()
    pub = str(uuid.uuid4())
    tid = db.session.execute(sa.text(
        "INSERT INTO tasks (public_id, project_id, title, status, section, position, "
        "version, created_at, updated_at, status_entered_at, status_entered_status, "
        "status_seconds) VALUES (:pub, :pid, 't', 'todo', 'backlog', 1000, 1, now(), "
        "now(), now(), 'todo', CAST(:secs AS JSONB)) RETURNING id"),
        {"pub": pub, "pid": pid, "secs": '{"todo": 12}'}).scalar_one()
    return pid, tid, pub


def _interval(db, pid, tid, pub, **over):
    row = dict(pid=pid, tid=tid, pub=pub, status="todo", to_status="in_progress",
               entered=datetime(2026, 1, 1, tzinfo=UTC),
               left=datetime(2026, 1, 2, tzinfo=UTC), source="claim", ver=2)
    row.update(over)
    db.session.execute(sa.text(
        "INSERT INTO status_intervals (project_id, task_public_id, task_id, epic_key, "
        "status, entered_at, left_at, to_status, actor_sub, actor_label, source, "
        "task_version) VALUES (:pid, :pub, :tid, NULL, CAST(:status AS task_status), "
        ":entered, :left, CAST(:to_status AS task_status), NULL, NULL, :source, :ver)"),
        row)


@pytest.mark.postgres_only
def test_postgres_schema_constraints_and_fk_actions(app):
    from app.extensions import db
    with app.app_context():
        pid, tid, pub = _seed(db)
        _interval(db, pid, tid, pub)
        db.session.commit()
        assert db.session.execute(sa.text(
            "SELECT status_seconds FROM tasks WHERE id = :t"), {"t": tid}
        ).scalar_one() == {"todo": 12}

        for bad in (dict(source="bogus", ver=3),
                    dict(left=datetime(2025, 12, 31, tzinfo=UTC), ver=3),
                    dict(ver=0),
                    dict(ver=2)):          # duplicate (task_id, task_version)
            with pytest.raises(sa.exc.IntegrityError):
                _interval(db, pid, tid, pub, **bad)
            db.session.rollback()
        for i, src in enumerate(STATUS_INTERVAL_SOURCES):
            _interval(db, pid, tid, pub, source=src, ver=10 + i)
        _interval(db, pid, tid, pub, to_status=None, source="delete", ver=99)
        db.session.commit()

        # Deleting the task keeps its history, pointer-by-public_id.
        db.session.execute(sa.text("DELETE FROM tasks WHERE id = :t"), {"t": tid})
        db.session.commit()
        rows = db.session.execute(sa.text(
            "SELECT task_id, task_public_id FROM status_intervals")).all()
        assert rows and all(r[0] is None and str(r[1]) == pub for r in rows)
        # ...and a re-created task with the same public_id restarting at
        # version 2 does not collide with that kept history (NULL-distinct).
        _interval(db, pid, None, pub, ver=2)
        db.session.commit()

        # Deleting the project cascades.
        db.session.execute(sa.text("DELETE FROM projects WHERE id = :p"), {"p": pid})
        db.session.commit()
        assert db.session.execute(sa.text(
            "SELECT count(*) FROM status_intervals")).scalar_one() == 0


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
        # migrations/env.py builds ``create_app()`` (default ``Config``), whose URI is
        # a class attribute read at import time -- patch it, not the env var.
        from app.config import Config as AppConfig
        monkeypatch.setattr(AppConfig, "SQLALCHEMY_DATABASE_URI",
                            url.render_as_string(hide_password=False))
        monkeypatch.setenv("STORAGE_BACKEND", "postgres")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # No ini file: env.py would otherwise ``fileConfig`` it and disable the
        # app loggers for the rest of the pytest session.
        cfg = Config()
        cfg.set_main_option("script_location", os.path.join(root, "migrations"))
        assert len(ScriptDirectory.from_config(cfg).get_heads()) == 1

        command.upgrade(cfg, "head")
        eng = sa.create_engine(url)
        insp = sa.inspect(eng)
        assert "status_intervals" in insp.get_table_names()
        cols = {c["name"] for c in insp.get_columns("tasks")}
        assert {"status_entered_at", "status_entered_status", "status_seconds"} <= cols

        # The migrated schema must match the models for everything this task adds.
        with eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), db.metadata)
        mine = [d for d in diffs if "status_interval" in repr(d)
                or "status_entered_" in repr(d) or "status_seconds" in repr(d)]
        assert mine == []

        # compare_metadata ignores CHECK constraints, so prove the MIGRATED
        # source CHECK accepts exactly the model's tuple (and nothing else).
        with eng.begin() as conn:
            pid = conn.execute(sa.text(
                "INSERT INTO projects (public_id, slug, name, default_branch, "
                "created_at, updated_at) VALUES (:p, 'm', 'M', 'main', now(), now()) "
                "RETURNING id"), {"p": str(uuid.uuid4())}).scalar_one()
        ins = sa.text(
            "INSERT INTO status_intervals (project_id, task_public_id, status, "
            "entered_at, left_at, source, task_version) VALUES (:pid, :pub, "
            "'todo', now(), now(), :src, 1)")
        with eng.begin() as conn:
            for src in STATUS_INTERVAL_SOURCES:
                conn.execute(ins, {"pid": pid, "pub": str(uuid.uuid4()), "src": src})
        with pytest.raises(sa.exc.IntegrityError), eng.begin() as conn:
            conn.execute(ins, {"pid": pid, "pub": str(uuid.uuid4()), "src": "bogus"})
        # The other CHECKs exist in the MIGRATED schema with the model's text.
        q = sa.text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'status_intervals'::regclass AND contype = 'c'")
        with eng.connect() as conn:
            migrated = dict(conn.execute(q).all())
        with app.app_context():
            fixture = dict(db.session.execute(q).all())
        assert set(migrated) == {"ck_status_intervals_order",
                                 "ck_status_intervals_source",
                                 "ck_status_intervals_task_version"}
        assert migrated == fixture

        # Downgrade to i2stint's parent BY NAME, not "-1": later migrations
        # (j3memberbilling, j4clients, ...) sit above i2stint, and "-1" from head
        # would undo only the newest one. This also runs every later downgrade.
        # The parent is read from the script, so it survives a re-point.
        command.downgrade(cfg, ScriptDirectory.from_config(cfg)
                          .get_revision("i2stint").down_revision)
        insp = sa.inspect(eng)
        assert "status_intervals" not in insp.get_table_names()
        cols = {c["name"] for c in insp.get_columns("tasks")}
        assert not ({"status_entered_at", "status_entered_status",
                     "status_seconds"} & cols)

        command.upgrade(cfg, "head")
        assert "status_intervals" in sa.inspect(eng).get_table_names()
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
