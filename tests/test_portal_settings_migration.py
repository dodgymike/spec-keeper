"""Task 18b3aaaf: the data steps of migration ``v24portalpp`` (per (client,
project) portal settings), run against the schema the suite builds with
``create_all``: ``COPY_SQL`` (first run) and ``NARROW_SQL`` (roll-forward).
Postgres only; the legacy client-level value is set with a raw UPDATE.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import uuid

import pytest
import sqlalchemy as sa

from tests.test_clients_schema import _attach, _client, _project

pytestmark = pytest.mark.postgres_only

_PATH = (pathlib.Path(__file__).resolve().parent.parent / "migrations" / "versions"
         / "v24portalpp_project_portal_settings.py")


@pytest.fixture(scope="module")
def mig():
    spec = importlib.util.spec_from_file_location("v24portalpp_under_test", _PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _set(db, table, where, col_id, value):
    db.session.execute(sa.text(
        f"UPDATE {table} SET portal_settings = CAST(:v AS JSONB) WHERE {where} = :i"),
        {"v": None if value is None else json.dumps(value), "i": col_id})


def _att(db, pid, kid):
    return db.session.execute(sa.text(
        "SELECT portal_settings FROM project_clients WHERE project_id = :p "
        "AND client_id = :c"), {"p": pid, "c": kid}).scalar_one()


def _pair(db, client_value, att_value=None, n=2):
    """A client with ``client_value`` attached to ``n`` fresh projects, each
    attachment holding ``att_value``. Returns (client id, [project ids])."""
    kid = _client(db)
    _set(db, "clients", "id", kid, client_value)
    pids = []
    for _ in range(n):
        pid = _project(db, f"mig-{uuid.uuid4().hex[:8]}")
        _attach(db, pid, kid)
        pids.append(pid)
    if att_value is not None:
        db.session.execute(sa.text(
            "UPDATE project_clients SET portal_settings = CAST(:v AS JSONB) "
            "WHERE client_id = :c"), {"v": json.dumps(att_value), "c": kid})
    db.session.commit()
    return kid, pids


def test_copy_inherits_the_client_value_onto_every_attachment(app, mig):
    from app.extensions import db
    with app.app_context():
        on, on_pids = _pair(db, {"show_hours": True, "show_amounts": True})
        off, off_pids = _pair(db, None)
        empty, empty_pids = _pair(db, {})
        # NOT committed (reviewer P3): the statement spans the whole shared
        # table, so it is rolled back when the app context ends and never
        # rewrites another test's rows.
        db.session.execute(sa.text(mig.COPY_SQL))
        for pid in on_pids:
            assert _att(db, pid, on) == {"show_hours": True, "show_amounts": True}
        for pid in off_pids:
            assert _att(db, pid, off) is None   # NULL stays NULL = hidden
        for pid in empty_pids:
            assert _att(db, pid, empty) == {}
        # The legacy client column is left in place, unchanged.
        assert db.session.execute(sa.text(
            "SELECT portal_settings FROM clients WHERE id = :c"), {"c": on}
        ).scalar_one() == {"show_hours": True, "show_amounts": True}


@pytest.mark.parametrize("client_v, att_v, want", [
    # on in both -> stays on
    ({"show_hours": True, "show_amounts": True}, {"show_hours": True, "show_amounts": True},
     {"show_hours": True, "show_amounts": True}),
    # client-level turned off while rolled back -> off
    ({"show_hours": False, "show_amounts": False},
     {"show_hours": True, "show_amounts": True},
     {"show_hours": False, "show_amounts": False}),
    (None, {"show_hours": True, "show_amounts": True},
     {"show_hours": False, "show_amounts": False}),
    # only amounts off at client level -> hours stay
    ({"show_hours": True, "show_amounts": False},
     {"show_hours": True, "show_amounts": True},
     {"show_hours": True, "show_amounts": False}),
    # never turns anything on: client on, attachment off / hidden
    ({"show_hours": True, "show_amounts": True},
     {"show_hours": False, "show_amounts": False},
     {"show_hours": False, "show_amounts": False}),
    ({"show_hours": True, "show_amounts": True}, {},
     {"show_hours": False, "show_amounts": False}),
    # amounts only with hours
    ({"show_hours": True, "show_amounts": True},
     {"show_hours": False, "show_amounts": True},
     {"show_hours": False, "show_amounts": False}),
    # exactly-true only: a truthy non-boolean never survives
    ({"show_hours": 1, "show_amounts": 1}, {"show_hours": 1, "show_amounts": 1},
     {"show_hours": False, "show_amounts": False}),
])
def test_narrow_never_turns_anything_on(app, mig, client_v, att_v, want):
    from app.extensions import db
    with app.app_context():
        kid, pids = _pair(db, client_v, att_v)
        # NOT committed (reviewer P3): the statement spans the whole shared
        # table, so it is rolled back when the app context ends and never
        # rewrites another test's rows.
        db.session.execute(sa.text(mig.NARROW_SQL))
        for pid in pids:
            assert _att(db, pid, kid) == want


def test_narrow_leaves_hidden_null_attachments_alone(app, mig):
    from app.extensions import db
    with app.app_context():
        kid, pids = _pair(db, {"show_hours": True, "show_amounts": True}, None)
        # NOT committed (reviewer P3): the statement spans the whole shared
        # table, so it is rolled back when the app context ends and never
        # rewrites another test's rows.
        db.session.execute(sa.text(mig.NARROW_SQL))
        for pid in pids:
            assert _att(db, pid, kid) is None  # a NULL attachment is never turned on


def test_migration_is_chained_and_names_its_constraint(mig):
    assert mig.revision == "v24portalpp" and mig.down_revision == "u23sprintpolicy"
    assert mig._CHECK == "ck_project_clients_portal_settings_object"
