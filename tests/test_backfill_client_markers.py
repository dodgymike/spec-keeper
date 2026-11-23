"""PORTAL-2: scripts/backfill_client_markers.py on every backend in TEST_BACKENDS.

Legacy rows are made by dropping the marker (Postgres: UPDATE ... SET NULL;
DynamoDB: REMOVE the attribute). The script is driven through its ``backfill``
function with a store built on the test app's own connection/table, plus one CLI
test on ``main`` (env-selected backend) for the dry-run output and exit code.
"""
from __future__ import annotations

import importlib.util
import pathlib
import time
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.extensions import db
from app.storage import keys as K

_SPEC = importlib.util.spec_from_file_location(
    "backfill_client_markers",
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "backfill_client_markers.py",
)
bcm = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bcm)

_NOLOG = lambda *a, **k: None  # noqa: E731
_PG = {"projects": ("projects", "slug"), "epics": ("epics", "key"), "tasks": ("tasks", "key")}


class H:
    """Backend-neutral helpers over one app: seed, strip/read/set markers, store."""

    def __init__(self, app, client):
        self.app, self.client, self.pg = app, client, app._backend == "postgres"
        self.ids = {}  # (slug, level, key) -> pubid (DynamoDB task SK)

    def store(self):
        return bcm.PostgresStore(db.engine) if self.pg else bcm.DynamoStore(self.app._dynamo_table)

    def world(self, slug, epics=("E1",), tasks=("T-1", "T-2")):
        self.client.post("/api/v1/projects", json={"slug": slug, "name": slug})
        for e in epics:
            r = self.client.post(f"/api/v1/projects/{slug}/epics", json={"key": e, "title": e})
            assert r.status_code == 201, r.get_json()
        for t in tasks:
            r = self.client.post(f"/api/v1/projects/{slug}/tasks", json={"key": t, "title": t})
            assert r.status_code == 201, r.get_json()
            self.ids[(slug, "tasks", t)] = r.get_json()["public_id"]

    def _key(self, slug, level, key):
        if level == "projects":
            return {"PK": K.pk(slug), "SK": K.project_sk()}
        sk = K.epic_sk(key) if level == "epics" else K.task_sk(self.ids[(slug, level, key)])
        return {"PK": K.pk(slug), "SK": sk}

    def set(self, slug, level, key, value):
        """value None = legacy (no marker); else a datetime."""
        if self.pg:
            table, col = _PG[level]
            sql = (f"UPDATE {table} SET client_changed_at = :v WHERE "
                   + ("slug = :k" if level == "projects" else
                      f"{col} = :k AND project_id = (SELECT id FROM projects WHERE slug = :s)"))
            with db.engine.begin() as c:
                c.execute(sa.text(sql), {"v": value, "k": slug if level == "projects" else key,
                                         "s": slug})
        elif value is None:
            self.app._dynamo_table.update_item(
                Key=self._key(slug, level, key), UpdateExpression="REMOVE client_changed_at")
        else:
            self.app._dynamo_table.update_item(
                Key=self._key(slug, level, key), UpdateExpression="SET client_changed_at = :v",
                ExpressionAttributeValues={":v": value.isoformat()})

    def get(self, slug, level, key):
        if self.pg:
            table, col = _PG[level]
            sql = (f"SELECT client_changed_at FROM {table} WHERE "
                   + ("slug = :k" if level == "projects" else
                      f"{col} = :k AND project_id = (SELECT id FROM projects WHERE slug = :s)"))
            with db.engine.connect() as c:
                return c.execute(sa.text(sql), {"k": slug if level == "projects" else key,
                                                "s": slug}).scalar_one()
        raw = self.app._dynamo_table.get_item(
            Key=self._key(slug, level, key), ConsistentRead=True)["Item"].get("client_changed_at")
        return datetime.fromisoformat(raw) if raw else None

    def legacy(self, slug, epics=("E1",), tasks=("T-1", "T-2")):
        self.set(slug, "projects", slug, None)
        for e in epics:
            self.set(slug, "epics", e, None)
        for t in tasks:
            self.set(slug, "tasks", t, None)

    def all(self, slug):
        return [self.get(slug, "projects", slug), self.get(slug, "epics", "E1"),
                self.get(slug, "tasks", "T-1"), self.get(slug, "tasks", "T-2")]


@pytest.fixture
def h(app, client):
    with app.app_context():  # the Postgres helpers use db.engine
        yield H(app, client)


def _run(h, **kw):
    with h.app.app_context():
        return bcm.backfill(h.store(), log=_NOLOG, **kw)


def _aware(d):
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def test_apply_stamps_every_legacy_row_with_one_timestamp(h):
    h.world("bf1")
    h.legacy("bf1")
    assert all(m is None for m in h.all("bf1"))
    ts = datetime.now(timezone.utc)
    res = _run(h, apply=True, run_ts=ts)
    assert res == {"bf1": {"projects": 1, "epics": 1, "tasks": 2}}
    assert {_aware(m) for m in h.all("bf1")} == {ts}


def test_dry_run_writes_nothing_and_counts_right(h):
    h.world("bf2", epics=("E1", "E2"))
    h.legacy("bf2", epics=("E1", "E2"))
    assert _run(h, apply=False) == {"bf2": {"projects": 1, "epics": 2, "tasks": 2}}
    assert h.all("bf2") == [None] * 4
    assert h.get("bf2", "epics", "E2") is None


def test_second_run_is_a_noop(h):
    h.world("bf3")
    h.legacy("bf3")
    ts = datetime.now(timezone.utc)
    _run(h, apply=True, run_ts=ts)
    later = ts + timedelta(seconds=5)
    assert _run(h, apply=True, run_ts=later) == {"bf3": {"projects": 0, "epics": 0, "tasks": 0}}
    assert {_aware(m) for m in h.all("bf3")} == {ts}


def test_default_mode_leaves_a_set_marker_untouched(h):
    h.world("bf4")
    h.legacy("bf4")
    keep = datetime.now(timezone.utc) - timedelta(days=3)
    h.set("bf4", "tasks", "T-1", keep)
    ts = datetime.now(timezone.utc)
    res = _run(h, apply=True, run_ts=ts)
    assert res["bf4"] == {"projects": 1, "epics": 1, "tasks": 1}
    assert _aware(h.get("bf4", "tasks", "T-1")) == keep
    assert _aware(h.get("bf4", "tasks", "T-2")) == ts


def test_all_raises_old_markers_and_never_lowers_a_newer_one(h):
    h.world("bf5")
    ts = datetime.now(timezone.utc)
    old, newer = ts - timedelta(days=2), ts + timedelta(days=2)
    h.set("bf5", "projects", "bf5", old)
    h.set("bf5", "epics", "E1", old)
    h.set("bf5", "tasks", "T-1", newer)
    h.set("bf5", "tasks", "T-2", None)
    assert _run(h, apply=False, restamp_all=True, run_ts=ts)["bf5"] == {
        "projects": 1, "epics": 1, "tasks": 1}
    res = _run(h, apply=True, restamp_all=True, run_ts=ts)
    assert res["bf5"] == {"projects": 1, "epics": 1, "tasks": 1}
    assert _aware(h.get("bf5", "projects", "bf5")) == ts
    assert _aware(h.get("bf5", "epics", "E1")) == ts
    assert _aware(h.get("bf5", "tasks", "T-1")) == newer      # never moved backwards
    assert _aware(h.get("bf5", "tasks", "T-2")) == ts


def test_project_flag_limits_scope(h):
    h.world("bf6a")
    h.world("bf6b")
    h.legacy("bf6a")
    h.legacy("bf6b")
    ts = datetime.now(timezone.utc)
    assert _run(h, apply=True, only="bf6a", run_ts=ts) == {
        "bf6a": {"projects": 1, "epics": 1, "tasks": 2}}
    assert all(m is None for m in h.all("bf6b"))
    assert {_aware(m) for m in h.all("bf6a")} == {ts}
    with pytest.raises(bcm.ConfigError):
        _run(h, apply=False, only="no-such-project")


def test_client_scope_sees_history_that_closes_after_the_backfill(h):
    slug = "bf7"
    h.world(slug, epics=())
    s = h.app.storage
    pubid = h.ids[(slug, "tasks", "T-1")]
    with h.app.app_context():
        cid = s.create_client({"name": "Acme-bf7", "currency": "EUR"}).public_id
        s.attach_client(slug, cid)
        s.update_task(slug, pubid, {"client_id": cid}, None)
        time.sleep(0.05)
        s.update_task(slug, pubid, {"status": "in_progress"}, None)  # closes a pre-backfill one
    h.legacy(slug, epics=(), tasks=("T-1", "T-2"))
    with h.app.app_context():
        # Legacy: unknown marker, the client sees nothing at all.
        assert s.list_task_status_intervals(slug, pubid, client_scope=cid) == []
    time.sleep(0.05)
    ts = datetime.now(timezone.utc)
    _run(h, apply=True, run_ts=ts)
    time.sleep(0.05)
    with h.app.app_context():
        s.update_task(slug, pubid, {"status": "todo"}, None)  # closes an interval after ts
        seen = s.list_task_status_intervals(slug, pubid, client_scope=cid)
        full = s.list_task_status_intervals(slug, pubid)
    assert len(seen) == 1 and len(full) == 2
    assert _aware(seen[0].entered_at) == ts          # clipped to the hand-over
    assert _aware(seen[0].left_at) > ts


def test_cli_dry_run_output_and_exit_code(h, monkeypatch, capsys):
    h.world("bf8")
    h.legacy("bf8")
    if h.pg:
        monkeypatch.setenv("STORAGE_BACKEND", "postgres")
        with h.app.app_context():
            url = db.engine.url.render_as_string(hide_password=False)
        monkeypatch.setenv("DATABASE_URL", url)
    else:
        monkeypatch.setenv("STORAGE_BACKEND", "dynamodb")
        monkeypatch.setenv("DYNAMODB_TABLE", h.app._dynamo_table.name)
    assert bcm.main(["--project", "bf8"]) == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and "bf8: projects=1  epics=1  tasks=2" in out
    assert "nothing written" in out and "password" not in out.lower()
    assert h.all("bf8") == [None] * 4
    assert bcm.main(["--project", "nope"]) == 2


@pytest.mark.parametrize("restamp_all", [False, True])
def test_a_live_task_write_racing_the_backfill_keeps_the_stamp(h, monkeypatch, restamp_all):
    """Reliability round 3 R3-1: on DynamoDB a full-item task Put built from a
    read taken BEFORE the backfill stamped the item must not put the old marker
    back (absent, or under ``--all`` an OLDER value). The backfill runs exactly
    once, between the PATCH's read and its write."""
    if h.pg:
        pytest.skip("Postgres ORM updates write only changed columns")
    from app.storage.dynamo import DynamoBackend
    slug = f"bfr{int(restamp_all)}"
    h.world(slug)
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    h.set(slug, "tasks", "T-1", old if restamp_all else None)
    ts = datetime.now(timezone.utc)
    real = DynamoBackend._get_task_base
    fired = []

    def racing(self, *a, **kw):
        item = real(self, *a, **kw)
        if not fired:
            fired.append(1)
            _run(h, apply=True, run_ts=ts, restamp_all=restamp_all)
        return item

    monkeypatch.setattr(DynamoBackend, "_get_task_base", racing)  # class-level
    r = h.client.patch(f"/api/v1/projects/{slug}/tasks/T-1", json={"title": "renamed"})
    assert r.status_code == 200, r.get_json()
    assert fired
    got = h.get(slug, "tasks", "T-1")
    assert got is not None and _aware(got) >= ts

