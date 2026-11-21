"""SPRINT-2: milestone storage on both backends (``SPRINTS_DEEPDIVE.md`` §4.1).

Every test runs on Postgres and DynamoDB Local via the parametrised ``app``
fixture and asserts the SAME observable behaviour: create/get/list/update, the
key rules, ``If-Match`` (412) and version bumps, uniqueness under a race,
project isolation and project delete. Storage only: there is no route yet
(SPRINT-4).
"""
from __future__ import annotations

import threading
from datetime import date, datetime, timezone

import pytest

from app.storage import keys as K
from app.storage import milestones as MS
from app.storage.errors import Conflict, InvalidInput, NotFound, VersionConflict

SLUG = "demo"


def _s(app):
    return app.storage


def _mk(app, key="M1", slug=SLUG, **extra):
    with app.app_context():
        return _s(app).create_milestone(slug, {"key": key, "title": f"T {key}", **extra},
                                        actor_sub="sub-1", actor_label="alice")


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(_s(app), name)(*a, **kw)


# --------------------------------------------------------------------------- #
# create / get / list
# --------------------------------------------------------------------------- #
def test_create_returns_the_stored_milestone(app, project):
    m = _mk(app, "Brand-v1", description="d", due_date="2027-01-15")
    assert MS.public_id_ok(m.public_id)
    assert (m.key, m.title, m.description, m.due_date, m.state, m.version) == (
        "Brand-v1", "T Brand-v1", "d", date(2027, 1, 15), "open", 1)
    assert m.created_at == m.updated_at and m.created_at.tzinfo is not None
    assert (m.created_by_sub, m.created_by_label) == ("sub-1", "alice")
    assert _call(app, "get_milestone", SLUG, "Brand-v1") == m
    assert _call(app, "get_milestone", SLUG, m.public_id) == m


def test_defaults_and_optional_fields(app, project):
    with app.app_context():
        m = _s(app).create_milestone(SLUG, {"key": "M", "title": "t",
                                            "due_date": date(2027, 2, 1),
                                            "state": "closed"})
    assert (m.description, m.due_date, m.state) == (None, date(2027, 2, 1), "closed")
    assert (m.created_by_sub, m.created_by_label) == (None, None)
    assert _call(app, "get_milestone", SLUG, "M") == m


def test_actor_is_capped(app, project):
    with app.app_context():
        m = _s(app).create_milestone(SLUG, {"key": "M", "title": "t"},
                                     actor_sub="s" * 999, actor_label="")
    assert m.created_by_sub == "s" * MS.ACTOR_MAX and m.created_by_label is None


def test_duplicate_key_is_conflict_and_writes_nothing(app, project):
    first = _mk(app, "M1")
    with pytest.raises(Conflict):
        _mk(app, "M1")
    assert _call(app, "list_milestones", SLUG) == [first]


def test_keys_are_case_sensitive(app, project):
    _mk(app, "m1")
    _mk(app, "M1")
    assert [m.key for m in _call(app, "list_milestones", SLUG)] == ["M1", "m1"]


@pytest.mark.parametrize("key", ["", "a#b", ".lead", "-lead", "x" * 65, "sp ace",
                                 "slash/x", None, 7, "ünï", "M1\n", "M1\r", "M1 "])
def test_bad_key_is_invalid_input(app, project, key):
    with pytest.raises(InvalidInput):
        with app.app_context():
            _s(app).create_milestone(SLUG, {"key": key, "title": "t"})
    assert _call(app, "list_milestones", SLUG) == []


@pytest.mark.parametrize("data", [
    {"title": ""}, {"title": "   "}, {"title": None}, {"title": "x" * 501},
    {"title": "t", "state": "done"}, {"title": "t", "due_date": "2027-13-01"},
    {"title": "t", "due_date": "2027-1-1"}, {"title": "t", "due_date": 20270101},
    {"title": "t", "due_date": datetime(2027, 1, 1, tzinfo=timezone.utc)},
    {"title": "t", "description": 5}, {"title": "t", "version": 3},
    {"title": "t", "public_id": "x"},
])
def test_bad_fields_are_invalid_input(app, project, data):
    with pytest.raises(InvalidInput):
        with app.app_context():
            _s(app).create_milestone(SLUG, {"key": "M", **data})
    assert _call(app, "list_milestones", SLUG) == []


def test_unknown_project_and_unknown_milestone(app, project):
    with pytest.raises(NotFound):
        _mk(app, "M1", slug="nope")
    with pytest.raises(NotFound):
        _call(app, "list_milestones", "nope")
    with pytest.raises(NotFound):
        _call(app, "get_milestone", "nope", "M1")
    for ident in ["M1", "00000000-0000-4000-8000-000000000000", "a#b", "", "M" * 300,
                  "M1\n", "00000000-0000-4000-8000-000000000000\n",
                  "00000000-0000-4000-8000-00000000000A", None]:
        with pytest.raises(NotFound) as ei:
            _call(app, "get_milestone", SLUG, ident)
        assert str(ei.value) == "Milestone not found."


def test_a_trailing_newline_never_resolves(app, project):
    m = _mk(app, "M1")
    for ident in ["M1\n", m.public_id + "\n", m.public_id.upper()]:
        with pytest.raises(NotFound):
            _call(app, "get_milestone", SLUG, ident)
        with pytest.raises(NotFound):
            _call(app, "update_milestone", SLUG, ident, {"title": "x"})
    assert _call(app, "get_milestone", SLUG, "M1") == m


def test_unknown_field_echo_is_bounded(app, project):
    with pytest.raises(InvalidInput) as ei:
        with app.app_context():
            _s(app).create_milestone(SLUG, {"key": "M", "title": "t",
                                            **{f"x{i}" + "y" * 500: 1 for i in range(9)}})
    assert len(str(ei.value)) < 450 and str(ei.value).endswith(", ....")


@pytest.mark.parametrize("slug", ["bad slug", "a#b", "-x", "X" * 200])
def test_a_malformed_slug_is_invalid_input_on_both_backends(app, project, slug):
    for name, args in [("create_milestone", (slug, {"key": "M", "title": "t"})),
                       ("get_milestone", (slug, "M1")),
                       ("list_milestones", (slug,)),
                       ("update_milestone", (slug, "M1", {"title": "x"}))]:
        with pytest.raises(InvalidInput):
            _call(app, name, *args)


def test_a_key_that_looks_like_a_uuid_resolves_as_a_key_first(app, project):
    a = _mk(app, "A")
    b = _mk(app, a.public_id)          # a legal key equal to A's public_id
    assert _call(app, "get_milestone", SLUG, a.public_id) == b
    assert _call(app, "get_milestone", SLUG, "A") == a


def test_list_is_sorted_by_key_and_filters_by_state(app, project):
    for k in ["c", "a", "b"]:
        _mk(app, k)
    _call(app, "update_milestone", SLUG, "b", {"state": "closed"})
    assert [m.key for m in _call(app, "list_milestones", SLUG)] == ["a", "b", "c"]
    assert [m.key for m in _call(app, "list_milestones", SLUG, state="open")] == ["a", "c"]
    assert [m.key for m in _call(app, "list_milestones", SLUG, state="closed")] == ["b"]
    with pytest.raises(InvalidInput):
        _call(app, "list_milestones", SLUG, state="planned")


def test_milestones_are_per_project(app, client, project):
    assert client.post("/api/v1/projects", json={"slug": "other", "name": "O"}).status_code == 201
    m = _mk(app, "M1")
    o = _mk(app, "M1", slug="other")      # the same key in another project
    assert o.public_id != m.public_id
    with pytest.raises(NotFound):
        _call(app, "get_milestone", "other", m.public_id)
    assert _call(app, "list_milestones", "other") == [o]
    with pytest.raises(NotFound):
        _call(app, "update_milestone", "other", m.public_id, {"title": "x"})
    assert _call(app, "get_milestone", SLUG, "M1") == m


# --------------------------------------------------------------------------- #
# update / If-Match
# --------------------------------------------------------------------------- #
def test_update_bumps_version_and_updated_at(app, project):
    m = _mk(app, "M1", description="d", due_date="2027-01-01")
    u = _call(app, "update_milestone", SLUG, "M1",
              {"title": "new", "description": None, "due_date": None, "state": "closed"},
              expected_version="1")
    assert (u.title, u.description, u.due_date, u.state, u.version) == (
        "new", None, None, "closed", 2)
    assert u.updated_at >= m.updated_at and u.created_at == m.created_at
    assert (u.key, u.public_id, u.created_by_sub) == (m.key, m.public_id, m.created_by_sub)
    assert _call(app, "get_milestone", SLUG, "M1") == u
    # By public_id, unconditional, and an empty patch still bumps the version.
    v = _call(app, "update_milestone", SLUG, m.public_id, {})
    assert v.version == 3 and v.title == "new"
    w = _call(app, "update_milestone", SLUG, "M1", {"state": "open",
                                                    "due_date": date(2027, 3, 3)})
    assert (w.state, w.due_date, w.version) == ("open", date(2027, 3, 3), 4)
    assert _call(app, "get_milestone", SLUG, "M1") == w


def test_stale_if_match_is_412_and_writes_nothing(app, project):
    _mk(app, "M1")
    _call(app, "update_milestone", SLUG, "M1", {"title": "v2"})
    with pytest.raises(VersionConflict):
        _call(app, "update_milestone", SLUG, "M1", {"title": "lost"}, expected_version="1")
    got = _call(app, "get_milestone", SLUG, "M1")
    assert (got.title, got.version) == ("v2", 2)


@pytest.mark.parametrize("patch", [
    {"key": "M2"}, {"title": None}, {"title": ""}, {"state": None}, {"state": "x"},
    {"version": 9}, {"due_date": "tomorrow"}, {"created_by_sub": "evil"},
])
def test_bad_patch_is_invalid_input_and_writes_nothing(app, project, patch):
    m = _mk(app, "M1")
    with pytest.raises(InvalidInput):
        _call(app, "update_milestone", SLUG, "M1", patch)
    assert _call(app, "get_milestone", SLUG, "M1") == m


def test_update_of_unknown_milestone_or_project_is_404(app, project):
    with pytest.raises(NotFound):
        _call(app, "update_milestone", SLUG, "M1", {"title": "x"})
    with pytest.raises(NotFound):
        _call(app, "update_milestone", "nope", "M1", {"title": "x"})


# --------------------------------------------------------------------------- #
# races (threads released by one barrier)
# --------------------------------------------------------------------------- #
N = 5   # within _MILESTONE_ATTEMPTS, so an unconditional race cannot 503


def _race(app, fire):
    barrier = threading.Barrier(N)
    out, errors, lock = [], [], threading.Lock()

    def worker(i):
        try:
            with app.app_context():
                barrier.wait(timeout=30)
                try:
                    res = ("ok", fire(i))
                except (Conflict, VersionConflict, NotFound) as exc:
                    res = (type(exc).__name__, None)
            with lock:
                out.append(res)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads)
    assert not errors, errors
    return out


def test_concurrent_creates_of_one_key_have_exactly_one_winner(app, project):
    out = _race(app, lambda i: _s(app).create_milestone(
        SLUG, {"key": "RACE", "title": f"r{i}"}))
    wins = [m for k, m in out if k == "ok"]
    assert len(wins) == 1, out
    assert sorted(k for k, _ in out if k != "ok") == ["Conflict"] * (N - 1)
    assert _call(app, "list_milestones", SLUG) == wins


def test_concurrent_updates_with_one_if_match_have_exactly_one_winner(app, project):
    _mk(app, "M1")
    out = _race(app, lambda i: _s(app).update_milestone(
        SLUG, "M1", {"title": f"r{i}"}, expected_version="1"))
    wins = [m for k, m in out if k == "ok"]
    assert len(wins) == 1, out
    assert sorted(k for k, _ in out if k != "ok") == ["VersionConflict"] * (N - 1)
    got = _call(app, "get_milestone", SLUG, "M1")
    assert got == wins[0] and got.version == 2


def test_concurrent_unconditional_updates_all_land(app, project):
    _mk(app, "M1")
    out = _race(app, lambda i: _s(app).update_milestone(SLUG, "M1", {"title": f"r{i}"}))
    assert [k for k, _ in out] == ["ok"] * N, out
    assert sorted(m.version for _, m in out) == list(range(2, N + 2))
    assert _call(app, "get_milestone", SLUG, "M1").version == N + 1


@pytest.mark.postgres_only
def test_a_stale_identity_map_copy_cannot_pass_a_stale_if_match(app, project):
    """reliability F1: a Milestone already loaded in the session must not
    satisfy If-Match "1" after another session committed v2."""
    import sqlalchemy as sa
    from app.extensions import db
    from app.models import Milestone
    _mk(app, "M1")
    with app.app_context():
        held = db.session.execute(sa.select(Milestone).where(Milestone.key == "M1")).scalar_one()
        assert held.version == 1
        t = threading.Thread(target=lambda: _call(app, "update_milestone", SLUG, "M1",
                                                  {"title": "other"}))
        t.start()
        t.join(timeout=30)
        # No commit here: a commit would expire `held`. READ COMMITTED lets the
        # locked re-read see v2; only populate_existing makes the ORM use it.
        with pytest.raises(VersionConflict):
            _s(app).update_milestone(SLUG, "M1", {"title": "lost"}, expected_version="1")
        assert held is not None
    got = _call(app, "get_milestone", SLUG, "M1")
    assert (got.title, got.version) == ("other", 2)


# --------------------------------------------------------------------------- #
# project delete
# --------------------------------------------------------------------------- #
def test_project_delete_takes_its_milestones(app, client, project):
    _mk(app, "M1")
    assert client.delete(f"/api/v1/projects/{SLUG}").status_code == 204
    assert client.post("/api/v1/projects", json={"slug": SLUG, "name": "again"}).status_code == 201
    assert _call(app, "list_milestones", SLUG) == []
    with pytest.raises(NotFound):
        _call(app, "get_milestone", SLUG, "M1")
    assert _mk(app, "M1").version == 1
    if app._backend == "dynamodb":
        from boto3.dynamodb.conditions import Key
        items = app._dynamo_table.query(
            KeyConditionExpression=Key("PK").eq(K.pk(SLUG))
            & Key("SK").begins_with(K.milestone_prefix()))["Items"]
        assert len(items) == 1


def test_dynamo_leftover_of_a_deleted_project_is_ignored(app, project):
    """An item stranded by an interrupted delete_project (another
    ``project_public_id``) is invisible and does not make its key taken."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB item shape")
    app._dynamo_table.put_item(Item={
        "PK": K.pk(SLUG), "SK": K.milestone_sk("OLD"), "type": "milestone",
        "public_id": "11111111-1111-4111-8111-111111111111", "key": "OLD",
        "title": "stale", "state": "open", "version": 7,
        "created_at": "2026-01-01T00:00:00+00:00", "updated_at": "2026-01-01T00:00:00+00:00",
        "project_public_id": "22222222-2222-4222-8222-222222222222"})
    assert _call(app, "list_milestones", SLUG) == []
    for ident in ["OLD", "11111111-1111-4111-8111-111111111111"]:
        with pytest.raises(NotFound):
            _call(app, "get_milestone", SLUG, ident)
    with pytest.raises(NotFound):
        _call(app, "update_milestone", SLUG, "OLD", {"title": "x"})
    m = _mk(app, "OLD")
    assert (m.version, m.title) == (1, "T OLD")
    assert _call(app, "list_milestones", SLUG) == [m]


# --------------------------------------------------------------------------- #
# keys
# --------------------------------------------------------------------------- #
def test_milestone_sk_shares_no_prefix_with_other_families():
    pub = "33333333-3333-4333-8333-333333333333"
    others = [K.project_sk(), K.agent_sk("a"), K.epic_sk("E"), K.member_sk("s"),
              K.task_sk(pub), K.task_gone_sk(pub), K.jira_config_sk(),
              K.counter_sk("n"), K.reservation_sk("n", 1), K.lock_sk("r"),
              K.status_interval_sk(datetime(2026, 1, 1, tzinfo=timezone.utc), pub, 1),
              K.project_client_sk(pub), K.time_entry_sk(pub), K.task_running_sk(pub),
              K.audit_prefix(), K.rate_scope_prefix(),
              K.event_sk("t", "u"), K.decision_sk("t", "u"), K.chain_run_sk(pub),
              K.idempotency_sk("e", "k"), K.change_sk(1)]
    ms = K.milestone_sk("M1")
    # Also every SK family literal in keys.py, so a family added later is
    # checked without editing this list (data-reviewer P2-5).
    import inspect
    import re as _re
    literal = set(_re.findall(r'"([A-Z][A-Z_]*)#', inspect.getsource(K)))
    assert "MILESTONE" in literal and "MEMBER" in literal
    for fam in ({sk.split("#")[0] for sk in others} | literal) - {"MILESTONE"}:
        assert not ms.startswith(fam + "#") and not fam.startswith("MILESTONE"), fam
    with pytest.raises(InvalidInput):
        K.milestone_sk("a#b")


# --------------------------------------------------------------------------- #
# Alembic: upgrade -> downgrade -> upgrade on a FRESH database
# --------------------------------------------------------------------------- #
@pytest.mark.postgres_only
def test_migration_upgrade_downgrade_and_matches_models(app, monkeypatch):
    import os
    import uuid

    import sqlalchemy as sa
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from app.extensions import db

    base = sa.engine.make_url(os.environ.get("TEST_DATABASE_URL")
                              or app.config["SQLALCHEMY_DATABASE_URI"])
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
        script = ScriptDirectory.from_config(cfg)
        below = script.get_revision("o11milestones").down_revision

        command.upgrade(cfg, "head")
        eng = sa.create_engine(url)
        assert "milestones" in sa.inspect(eng).get_table_names()
        with eng.connect() as conn:
            diffs = compare_metadata(
                MigrationContext.configure(conn, opts={"compare_server_default": True}),
                db.metadata)
        assert [d for d in diffs if "milestone" in repr(d)] == []
        q = sa.text("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'milestones'::regclass")
        with eng.connect() as conn:
            migrated = sorted(r[0] for r in conn.execute(q).all())
        with app.app_context():
            fixture = sorted(r[0] for r in db.session.execute(q).all())
        assert migrated == fixture and len(migrated) >= 6

        command.downgrade(cfg, below)
        assert "milestones" not in sa.inspect(eng).get_table_names()
        command.upgrade(cfg, "head")
        assert "milestones" in sa.inspect(eng).get_table_names()
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
