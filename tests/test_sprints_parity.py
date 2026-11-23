"""SPRINT-3: sprint storage on both backends (``SPRINTS_DEEPDIVE.md`` §4.2/§4.3/§4.6).

Runs on Postgres and DynamoDB Local via the parametrised ``app`` fixture: the
state machine, the one-active and one-backlog guarantees (also under a race),
the open-milestone rule both ways (a sprint cannot target a closed milestone; a
milestone cannot close under an open sprint), If-Match, and project delete.
"""
from __future__ import annotations

import threading
from datetime import date

import pytest

from app.storage import keys as K
from app.storage import sprints as SP
from app.storage.errors import Conflict, InvalidInput, NotFound, VersionConflict

SLUG = "demo"


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _ms(app, key="M1", **kw):
    return _call(app, "create_milestone", SLUG, {"key": key, "title": key, **kw})


def _sp(app, key="S1", milestone="M1", **kw):
    data = {"key": key, "name": f"Sprint {key}", "start_date": "2027-01-04",
            "end_date": "2027-01-15", "milestone": milestone, **kw}
    return _call(app, "create_sprint", SLUG, data, actor_sub="sub-1", actor_label="alice")


def _code(ei):
    return getattr(ei.value, "code", None)


# --------------------------------------------------------------------------- #
# create / get / list
# --------------------------------------------------------------------------- #
def test_create_and_read_back(app, project):
    _ms(app)
    s = _sp(app, goal="ship it")
    assert (s.key, s.name, s.goal, s.start_date, s.end_date, s.state, s.kind,
            s.milestone_key, s.carry_over_to, s.closed_at, s.version) == (
        "S1", "Sprint S1", "ship it", date(2027, 1, 4), date(2027, 1, 15), "planned",
        "iteration", "M1", None, None, 1)
    assert (s.created_by_sub, s.created_by_label) == ("sub-1", "alice")
    assert s.created_at == s.updated_at
    assert _call(app, "get_sprint", SLUG, "S1") == s
    assert _call(app, "get_sprint", SLUG, s.public_id) == s


@pytest.mark.parametrize("data", [
    {"key": "backlog"}, {"key": "Backlog"}, {"key": "a#b"}, {"key": "S\n"},
    {"name": ""}, {"name": None}, {"milestone": None}, {"milestone": "a#b"},
    {"start_date": "2027-02-01"}, {"end_date": "2026-12-31"}, {"start_date": "x"},
    {"kind": "backlog"}, {"state": "active"}, {"goal": 5},
])
def test_bad_create_is_invalid_input(app, project, data):
    _ms(app)
    with pytest.raises(InvalidInput):
        _sp(app, **data)
    assert _call(app, "list_sprints", SLUG) == []


def test_milestone_must_exist_and_be_open(app, project):
    with pytest.raises(NotFound) as ei:
        _sp(app, milestone="nope")
    assert str(ei.value) == "Milestone not found."
    _ms(app, "M2", state="closed")
    with pytest.raises(SP.SprintConflict) as ei:
        _sp(app, milestone="M2")
    assert _code(ei) == "milestone_closed"
    assert _call(app, "list_sprints", SLUG) == []


def test_duplicate_key_is_conflict(app, project):
    _ms(app)
    first = _sp(app)
    with pytest.raises(Conflict) as ei:
        _sp(app)
    assert not isinstance(ei.value, SP.SprintConflict)
    assert _call(app, "list_sprints", SLUG) == [first]


def test_list_order_and_filters(app, project):
    _ms(app)
    _ms(app, "M2")
    _sp(app, "B", start_date="2027-02-01", end_date="2027-02-10")
    _sp(app, "A", start_date="2027-03-01", end_date="2027-03-10", milestone="M2")
    _sp(app, "C", start_date="2027-02-01", end_date="2027-02-10")
    _call(app, "ensure_backlog_sprint", SLUG)
    assert [s.key for s in _call(app, "list_sprints", SLUG)] == ["backlog", "B", "C", "A"]
    assert [s.key for s in _call(app, "list_sprints", SLUG, milestone="M2")] == ["A"]
    _call(app, "start_sprint", SLUG, "B")
    assert [s.key for s in _call(app, "list_sprints", SLUG, state="active")] == ["backlog", "B"]
    with pytest.raises(InvalidInput):
        _call(app, "list_sprints", SLUG, state="done")


def test_unknown_and_malformed(app, project):
    for ident in ["S1", "00000000-0000-4000-8000-000000000000", "S1\n", "a#b", None]:
        with pytest.raises(NotFound):
            _call(app, "get_sprint", SLUG, ident)
    for name, args in [("get_sprint", ("bad slug", "S1")), ("list_sprints", ("a#b",)),
                       ("start_sprint", ("-x", "S1"))]:
        with pytest.raises(InvalidInput):
            _call(app, name, *args)
    with pytest.raises(NotFound):
        _call(app, "list_sprints", "nope")


# --------------------------------------------------------------------------- #
# backlog
# --------------------------------------------------------------------------- #
def test_backlog_is_created_once_and_is_immutable(app, project):
    b = _call(app, "ensure_backlog_sprint", SLUG, actor_sub="s")
    assert (b.key, b.kind, b.state, b.milestone_key, b.start_date, b.version) == (
        "backlog", "backlog", "active", None, None, 1)
    assert _call(app, "ensure_backlog_sprint", SLUG) == b
    assert _call(app, "get_sprint", SLUG, "backlog") == b
    for action in ("start_sprint", "cancel_sprint"):
        with pytest.raises(SP.SprintConflict) as ei:
            _call(app, action, SLUG, "backlog")
        assert _code(ei) == "sprint_is_backlog"
    _ms(app)
    for patch in [{"milestone": "M1"}, {"start_date": "2027-01-01"}]:
        with pytest.raises(SP.SprintConflict) as ei:
            _call(app, "update_sprint", SLUG, "backlog", patch)
        assert _code(ei) == "sprint_is_backlog"
    u = _call(app, "update_sprint", SLUG, "backlog", {"name": "Unscheduled", "goal": "g"})
    assert (u.name, u.goal, u.version, u.kind) == ("Unscheduled", "g", 2, "backlog")


def test_concurrent_first_backlog_calls_agree(app, project):
    out = _race(app, lambda i: app.storage.ensure_backlog_sprint(SLUG))
    ids = {s.public_id for k, s in out if k == "ok"}
    assert len(ids) == 1 and all(k == "ok" for k, _ in out), out
    assert [s.key for s in _call(app, "list_sprints", SLUG)] == ["backlog"]


# --------------------------------------------------------------------------- #
# state machine
# --------------------------------------------------------------------------- #
def test_start_and_one_active_per_project(app, project):
    _ms(app)
    _sp(app, "S1")
    _sp(app, "S2")
    a = _call(app, "start_sprint", SLUG, "S1", expected_version="1")
    assert (a.state, a.version) == ("active", 2)
    with pytest.raises(SP.SprintConflict) as ei:
        _call(app, "start_sprint", SLUG, "S2")
    assert _code(ei) == "sprint_active_exists" and ei.value.details == {"active_sprint": "S1"}
    assert _call(app, "get_sprint", SLUG, "S2").state == "planned"
    with pytest.raises(SP.SprintConflict) as ei:
        _call(app, "start_sprint", SLUG, "S1")
    assert _code(ei) == "sprint_not_planned"


def test_concurrent_starts_have_exactly_one_winner(app, project):
    _ms(app)
    for i in range(N):
        _sp(app, f"R{i}")
    out = _race(app, lambda i: app.storage.start_sprint(SLUG, f"R{i}"))
    wins = [s for k, s in out if k == "ok"]
    assert len(wins) == 1, out
    assert sorted(k for k, _ in out if k != "ok") == ["sprint_active_exists"] * (N - 1)
    assert [s.key for s in _call(app, "list_sprints", SLUG, state="active")] == [wins[0].key]


@pytest.mark.parametrize("if_match,loser", [(None, "sprint_not_planned"),
                                             ("1", "VersionConflict")])
def test_concurrent_starts_of_one_sprint_agree_across_backends(app, project, if_match, loser):
    """data-reviewer P1-1: racers starting the SAME sprint. The loser must see
    its sprint moved (412 / sprint_not_planned), never sprint_active_exists
    naming its own sprint."""
    _ms(app)
    _sp(app)
    out = _race(app, lambda i: app.storage.start_sprint(SLUG, "S1",
                                                        expected_version=if_match))
    assert [k for k, _ in out].count("ok") == 1, out
    assert sorted(k for k, _ in out if k != "ok") == [loser] * (N - 1), out


def test_cancel(app, project):
    _ms(app)
    _sp(app)
    c = _call(app, "cancel_sprint", SLUG, "S1").sprint
    assert (c.state, c.version) == ("cancelled", 2)
    for action in ("cancel_sprint", "start_sprint"):
        with pytest.raises(SP.SprintConflict) as ei:
            _call(app, action, SLUG, "S1")
        assert _code(ei) == "sprint_not_planned"
    _sp(app, "S2")
    _call(app, "start_sprint", SLUG, "S2")
    with pytest.raises(SP.SprintConflict):
        _call(app, "cancel_sprint", SLUG, "S2")


def test_stale_if_match_is_412_everywhere(app, project):
    _ms(app)
    _sp(app)
    _call(app, "update_sprint", SLUG, "S1", {"name": "v2"})
    for name, args in [("update_sprint", ("S1", {"name": "x"})), ("start_sprint", ("S1",)),
                       ("cancel_sprint", ("S1",))]:
        with pytest.raises(VersionConflict):
            _call(app, name, SLUG, *args, expected_version="1")
    got = _call(app, "get_sprint", SLUG, "S1")
    assert (got.name, got.state, got.version) == ("v2", "planned", 2)


# --------------------------------------------------------------------------- #
# update rules
# --------------------------------------------------------------------------- #
def test_update_rules(app, project):
    _ms(app)
    _ms(app, "M2")
    _sp(app)
    u = _call(app, "update_sprint", SLUG, "S1",
              {"milestone": "M2", "end_date": "2027-01-20", "goal": None})
    assert (u.milestone_key, u.end_date, u.goal, u.version) == ("M2", date(2027, 1, 20), None, 2)
    assert _call(app, "get_sprint", SLUG, "S1") == u
    with pytest.raises(InvalidInput):
        _call(app, "update_sprint", SLUG, "S1", {"end_date": "2027-01-01"})
    for patch in [{"key": "X"}, {"state": "active"}, {"kind": "backlog"}, {"bogus": 1}]:
        with pytest.raises(InvalidInput):
            _call(app, "update_sprint", SLUG, "S1", patch)
    _call(app, "start_sprint", SLUG, "S1")
    assert _call(app, "update_sprint", SLUG, "S1", {"end_date": "2027-01-22"}).version == 4
    with pytest.raises(SP.SprintConflict) as ei:
        _call(app, "update_sprint", SLUG, "S1", {"milestone": "M1"})
    assert _code(ei) == "sprint_not_planned"


def test_retarget_needs_an_open_milestone(app, project):
    _ms(app)
    _ms(app, "M2", state="closed")
    _sp(app)
    with pytest.raises(SP.SprintConflict) as ei:
        _call(app, "update_sprint", SLUG, "S1", {"milestone": "M2"})
    assert _code(ei) == "milestone_closed"
    with pytest.raises(NotFound):
        _call(app, "update_sprint", SLUG, "S1", {"milestone": "M9"})
    assert _call(app, "get_sprint", SLUG, "S1").milestone_key == "M1"


# --------------------------------------------------------------------------- #
# milestone close guard
# --------------------------------------------------------------------------- #
def test_milestone_cannot_close_under_an_open_sprint(app, project):
    _ms(app)
    _sp(app)
    with pytest.raises(SP.SprintConflict) as ei:
        _call(app, "update_milestone", SLUG, "M1", {"state": "closed"})
    assert _code(ei) == "milestone_has_open_sprints"
    assert _call(app, "get_milestone", SLUG, "M1").state == "open"
    _call(app, "start_sprint", SLUG, "S1")
    with pytest.raises(SP.SprintConflict):
        _call(app, "update_milestone", SLUG, "M1", {"state": "closed"})
    # Other fields still change, and a cancelled sprint no longer blocks.
    assert _call(app, "update_milestone", SLUG, "M1", {"title": "t2"}).title == "t2"
    _ms(app, "M2")
    _sp(app, "S2", milestone="M2")
    _call(app, "cancel_sprint", SLUG, "S2")
    assert _call(app, "update_milestone", SLUG, "M2", {"state": "closed"}).state == "closed"


def test_close_racing_sprint_creates_never_strands_an_open_sprint(app, project):
    """Racers create sprints against M1 while one closes it: either the close
    loses (an open sprint exists) or every create after it fails closed."""
    _ms(app)

    def fire(i):
        if i == 0:
            return app.storage.update_milestone(SLUG, "M1", {"state": "closed"})
        return app.storage.create_sprint(SLUG, {
            "key": f"X{i}", "name": "x", "start_date": "2027-01-01",
            "end_date": "2027-01-02", "milestone": "M1"})
    _race(app, fire)
    m = _call(app, "get_milestone", SLUG, "M1")
    open_sprints = [s for s in _call(app, "list_sprints", SLUG, milestone="M1")
                    if s.state in SP.MILESTONE_BLOCKING_STATES]
    assert not (m.state == "closed" and open_sprints), (m, open_sprints)


def _private_dynamo_backend(app):
    """A NEW adapter on the same table, so a test can wrap one of its methods
    without touching the shared ``app.storage`` object."""
    return type(app.storage)(table=app.storage.table_name)


@pytest.mark.parametrize("racer", ["create", "retarget"])
def test_dynamo_close_loses_to_a_sprint_that_lands_after_its_read(app, project, racer):
    """reviewer P2-1, deterministic: a sprint created (or retargeted onto M1)
    between the close's sprint query and its write must make the close fail
    its sprint_epoch condition and re-read into milestone_has_open_sprints."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB condition path (Postgres serialises on row locks)")
    _ms(app)
    _ms(app, "M2")
    if racer == "retarget":
        _sp(app, "S0", milestone="M2")
    closer = _private_dynamo_backend(app)
    real = closer._milestone_has_open_sprints
    fired = []

    def interleave(slug, pid, mkey):
        result = real(slug, pid, mkey)
        if not fired:
            fired.append(1)
            with app.app_context():
                if racer == "create":
                    _sp(app, "LATE")
                else:
                    app.storage.update_sprint(SLUG, "S0", {"milestone": "M1"})
        return result
    closer._milestone_has_open_sprints = interleave
    with app.app_context():
        with pytest.raises(SP.SprintConflict) as ei:
            closer.update_milestone(SLUG, "M1", {"state": "closed"})
    assert _code(ei) == "milestone_has_open_sprints" and fired
    assert _call(app, "get_milestone", SLUG, "M1").state == "open"


def test_dynamo_create_milestone_failure_outranks_a_duplicate_key(app, project):
    """data-reviewer P2-1 (regression for P1-2): the milestone closes after the
    create read it, AND the key is a duplicate. Postgres checks the milestone
    first, so the answer must be milestone_closed on DynamoDB too."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB condition path (Postgres serialises on row locks)")
    _ms(app)
    _ms(app, "M2")
    _sp(app, "S1", milestone="M2")
    b = _private_dynamo_backend(app)
    real = b._open_milestone_action
    fired = []

    def close_after_read(slug, pid, mkey):
        action = real(slug, pid, mkey)
        if not fired:
            fired.append(1)
            with app.app_context():
                app.storage.update_milestone(SLUG, "M1", {"state": "closed"})
        return action
    b._open_milestone_action = close_after_read
    with app.app_context():
        with pytest.raises(SP.SprintConflict) as ei:
            b.create_sprint(SLUG, {"key": "S1", "name": "dup", "start_date": "2027-01-01",
                                   "end_date": "2027-01-02", "milestone": "M1"})
    assert _code(ei) == "milestone_closed" and fired


@pytest.mark.parametrize("if_match,want", [("1", "VersionConflict"),
                                            (None, "sprint_not_planned")])
def test_dynamo_start_that_read_before_a_racer_committed(app, project, if_match, want):
    """reliability P1, deterministic: B reads S1 at v1, A starts S1, then B's
    transaction fails on BOTH items. B must re-read into 412 /
    sprint_not_planned, as Postgres answers after its row lock."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB condition path (Postgres serialises on row locks)")
    _ms(app)
    _sp(app)
    b = _private_dynamo_backend(app)
    real = b._sprint_item
    fired = []

    def stale_then_real(slug, pid, ident):
        it = real(slug, pid, ident)
        if not fired:
            fired.append(1)
            with app.app_context():
                app.storage.start_sprint(SLUG, "S1")
        return it
    b._sprint_item = stale_then_real
    with app.app_context():
        with pytest.raises((SP.SprintConflict, VersionConflict)) as ei:
            b.start_sprint(SLUG, "S1", expected_version=if_match)
    assert (getattr(ei.value, "code", None) or type(ei.value).__name__) == want


# --------------------------------------------------------------------------- #
# isolation / delete / keys
# --------------------------------------------------------------------------- #
def test_project_delete_takes_sprints_and_the_guard(app, client, project):
    _ms(app)
    _sp(app)
    _call(app, "start_sprint", SLUG, "S1")
    _call(app, "ensure_backlog_sprint", SLUG)
    assert client.delete(f"/api/v1/projects/{SLUG}").status_code == 204
    assert client.post("/api/v1/projects", json={"slug": SLUG, "name": "again"}).status_code == 201
    assert _call(app, "list_sprints", SLUG) == []
    _ms(app)
    _sp(app)
    assert _call(app, "start_sprint", SLUG, "S1").state == "active"


def test_dynamo_leftover_active_guard_of_a_deleted_project_is_ignored(app, project):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB item shape")
    app._dynamo_table.put_item(Item={
        "PK": K.pk(SLUG), "SK": K.sprint_active_sk(), "type": "sprint_active",
        "sprint_key": "OLD", "project_public_id": "22222222-2222-4222-8222-222222222222"})
    _ms(app)
    _sp(app)
    assert _call(app, "start_sprint", SLUG, "S1").state == "active"


def test_sprint_sks_share_no_prefix_with_other_families():
    import inspect
    import re
    literal = set(re.findall(r'"([A-Z][A-Z_]*)#', inspect.getsource(K))) | {"SPACTIVE"}
    assert {"SPRINT", "MILESTONE", "STINT"} <= literal
    for mine in (K.sprint_sk("S1"), K.sprint_active_sk()):
        own = mine.split("#")[0]
        for fam in literal - {own}:
            assert not mine.startswith(fam + "#") and not mine.startswith(fam + "\0")
            assert not fam.startswith(own) or fam == own, (fam, own)
    assert not K.sprint_active_sk().startswith(K.sprint_prefix())


# --------------------------------------------------------------------------- #
# race helper
# --------------------------------------------------------------------------- #
N = 5


def _race(app, fire):
    barrier = threading.Barrier(N)
    out, errors, lock = [], [], threading.Lock()

    def worker(i):
        try:
            with app.app_context():
                barrier.wait(timeout=30)
                try:
                    res = ("ok", fire(i))
                except SP.SprintConflict as exc:
                    res = (exc.code, None)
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
        below = script.get_revision("p12sprints").down_revision

        command.upgrade(cfg, "head")
        eng = sa.create_engine(url)
        assert "sprints" in sa.inspect(eng).get_table_names()
        with eng.connect() as conn:
            diffs = compare_metadata(
                MigrationContext.configure(conn, opts={"compare_server_default": True}),
                db.metadata)
        assert [d for d in diffs if "sprint" in repr(d)] == []
        q = sa.text("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'sprints'::regclass")
        with eng.connect() as conn:
            migrated = sorted(r[0] for r in conn.execute(q).all())
        with app.app_context():
            fixture = sorted(r[0] for r in db.session.execute(q).all())
        assert migrated == fixture and len(migrated) >= 10
        iq = sa.text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'sprints'")
        with eng.connect() as conn:
            m_idx = dict(conn.execute(iq).all())
        with app.app_context():
            f_idx = dict(db.session.execute(iq).all())
        assert m_idx == f_idx and "uq_sprints_one_active" in m_idx

        command.downgrade(cfg, below)
        assert "sprints" not in sa.inspect(eng).get_table_names()
        assert "milestones" in sa.inspect(eng).get_table_names()
        command.upgrade(cfg, "head")
        assert "sprints" in sa.inspect(eng).get_table_names()
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


# --------------------------------------------------------------------------- #
# SPRINT-4 reliability F4: the one-active guard itself, deterministically. The
# racing tests above can pass against a check-then-write mutant (a race may not
# interleave); these fail outright if the backstop is removed.
# --------------------------------------------------------------------------- #
def test_postgres_unique_index_refuses_a_second_active_iteration(app, project):
    if app._backend != "postgres":
        pytest.skip("Postgres partial unique index")
    from sqlalchemy.exc import IntegrityError

    from app.extensions import db
    from app.models import Sprint
    _ms(app)
    _sp(app)
    _sp(app, "S2")
    _call(app, "start_sprint", SLUG, "S1")
    with app.app_context():
        row = db.session.query(Sprint).filter_by(key="S2").one()
        row.state = SP.ACTIVE  # bypass the adapter: only the index may refuse this
        with pytest.raises(IntegrityError) as ei:
            db.session.commit()
        db.session.rollback()
    assert "uq_sprints_one_active" in str(ei.value)


def test_dynamo_active_guard_item_holds_the_slot(app, project):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB item shape")
    _ms(app)
    _sp(app)
    _sp(app, "S2")
    _call(app, "start_sprint", SLUG, "S1")
    item = app._dynamo_table.get_item(
        Key={"PK": K.pk(SLUG), "SK": K.sprint_active_sk()}, ConsistentRead=True).get("Item")
    assert item is not None and item["sprint_key"] == "S1"
    # The guard item is what refuses (no racer at all): re-point it and the
    # refusal names the guard's sprint, not whatever a scan would find (S1).
    app._dynamo_table.put_item(Item={**item, "sprint_key": "GHOST"})
    with pytest.raises(Conflict) as ei:
        _call(app, "start_sprint", SLUG, "S2")
    assert _code(ei) == "sprint_active_exists"
    assert ei.value.details["active_sprint"] == "GHOST"
