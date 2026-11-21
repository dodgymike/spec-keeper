"""BILLING-2: insert-only, effective-dated rates on BOTH backends
(``BOARDS_DEEPDIVE.md`` §8.1; decisions H6, H7, H8). Proves:

* the shared rules (``app/storage/rates.py``): field validation, the audit
  snapshot allow-list, the scope chain and the "newest in force" tie rule;
* the DynamoDB keys: one (scope, kind) series is one range, ``rate_series_upto``
  bounds "in force at T" exactly, no segment can forge a neighbour;
* every create writes its rate AND exactly one audit entry, all-or-nothing;
  a refused create (currency, no client, missing owner, failed audit) writes
  neither;
* currency comes from the scope's effective client (CLIENT-4);
* resolution: most specific scope wins, effective-dated, a same-instant
  correction wins, a future rate is not yet in force, kinds are separate;
* identical results on both backends, project delete takes the rates with it,
  a re-created slug inherits none; Postgres trigger, CHECKs and migration.
"""
from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app import schemas
from app.models import RATE_KINDS, RATE_SCOPE_TYPES
from app.storage import audit as AU
from app.storage import clients as CL
from app.storage import keys as K
from app.storage import rates as RT
from app.storage.base import StorageBackend
from app.storage.dto import RateDTO
from app.storage.errors import BackendUnavailable, InvalidInput, NotFound, NotPermitted

UTC = timezone.utc
P = "/api/v1/projects/demo"
ACTOR = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
T0 = datetime(2026, 12, 1, tzinfo=UTC)


def _uid():
    return str(uuid.uuid4())


def _dyn(app):
    return app._backend == "dynamodb"


def _ok(r, code=200):
    assert r.status_code == code, (r.status_code, r.get_json())
    return r.get_json()


# --------------------------------------------------------------------------- #
# Shared rules (no backend)
# --------------------------------------------------------------------------- #
def _new(**kw):
    base = {"scope_type": "project", "scope_id": _uid(), "rate_kind": "tracked",
            "amount_minor_per_hour": 12_500, "currency": "EUR"}
    base.update(kw)
    return base


def test_vocabularies():
    assert RATE_SCOPE_TYPES == ("client", "project", "epic", "task")
    assert {"tracked", "agent", "status:in_progress", "status:done"} <= set(RATE_KINDS)
    assert RT.SPECIFICITY == ("task", "epic", "project", "client")


def test_validate_new_normalises():
    eff = datetime(2026, 12, 1, 1, 0, tzinfo=timezone(timedelta(hours=1)))
    clean = RT.validate_new(_new(effective_from=eff, amount_minor_per_hour=0))
    assert clean["effective_from"] == T0 and clean["effective_from"].tzinfo == UTC
    assert clean["amount_minor_per_hour"] == 0
    assert RT.validate_new(_new())["effective_from"] is None  # default: the write's time
    assert RT.validate_new(_new(amount_minor_per_hour=RT.MAX_AMOUNT_MINOR_PER_HOUR))


@pytest.mark.parametrize("kw", [
    {"amount_minor_per_hour": 1.5}, {"amount_minor_per_hour": 100.0},
    {"amount_minor_per_hour": True}, {"amount_minor_per_hour": -1},
    {"amount_minor_per_hour": RT.MAX_AMOUNT_MINOR_PER_HOUR + 1},
    {"amount_minor_per_hour": "100"}, {"currency": "eur"}, {"currency": "EURO"},
    {"rate_kind": "status:nope"}, {"rate_kind": "Tracked"}, {"rate_kind": "status:"},
    {"scope_type": "person"}, {"effective_from": datetime(2026, 12, 1)},
    {"effective_from": "2026-12-01T00:00:00Z"},
    {"effective_from": datetime(1999, 12, 31, tzinfo=UTC)},
    {"effective_from": datetime(3000, 1, 1, tzinfo=UTC)},
    {"note": "free text"}, {"created_by_sub": ACTOR},
])
def test_validate_new_refuses(kw):
    with pytest.raises(InvalidInput):
        RT.validate_new(_new(**kw))


def test_unknown_field_message_is_fixed():
    """Security P3-1: never echo caller-chosen keys."""
    with pytest.raises(InvalidInput) as ei:
        RT.validate_new(_new(**{"<script>" * 50: 1}))
    assert str(ei.value) == RT.RATE_UNKNOWN_FIELD


@pytest.mark.parametrize("missing", ["scope_type", "scope_id", "rate_kind",
                                     "amount_minor_per_hour", "currency"])
def test_validate_new_requires(missing):
    d = _new()
    del d[missing]
    with pytest.raises(InvalidInput):
        RT.validate_new(d)


@pytest.mark.parametrize("scope_type,msg", [
    ("client", CL.CLIENT_NOT_FOUND), ("epic", RT.EPIC_NOT_FOUND),
    ("task", RT.TASK_NOT_FOUND), ("project", "Project not found.")])
def test_malformed_scope_id_is_the_scopes_fixed_404(scope_type, msg):
    for bad in ("x", _uid().upper(), "a#RATE#b", ""):
        with pytest.raises(NotFound) as ei:
            RT.validate_new(_new(scope_type=scope_type, scope_id=bad))
        assert str(ei.value) == msg


def test_snapshot_is_an_allow_list_and_passes_the_audit_validator():
    r = RateDTO(public_id=_uid(), scope_type="task", scope_id=_uid(), rate_kind="agent",
                amount_minor_per_hour=0, currency="GBP", effective_from=T0,
                created_by_sub=ACTOR, created_at=T0 + timedelta(seconds=1))
    snap = RT.snapshot(r)
    assert set(snap) == {"public_id", "scope_type", "scope_id", "rate_kind",
                         "amount_minor_per_hour", "currency", "effective_from",
                         "created_at"}
    assert snap["effective_from"] == "2026-12-01T00:00:00.000000Z"
    AU.new_entry(actor_sub=ACTOR, entity_type="rate", entity_id=r.public_id,
                 action="create", after=snap)


def test_chain_and_newest():
    t, e, p, c = _uid(), _uid(), _uid(), _uid()
    assert RT.chain(task_id=t, epic_id=e, project_id=p, client_id=c) == [
        ("task", t), ("epic", e), ("project", p), ("client", c)]
    assert RT.chain(project_id=p) == [("project", p)]

    def r(eff, created, pub):
        return RateDTO(public_id=pub, scope_type="project", scope_id=p, rate_kind="tracked",
                       amount_minor_per_hour=1, currency="EUR", effective_from=eff,
                       created_by_sub=ACTOR, created_at=created)
    a = r(T0, T0, "00000000-0000-4000-8000-000000000001")
    b = r(T0, T0 + timedelta(days=1), "00000000-0000-4000-8000-000000000002")
    c2 = r(T0, T0 + timedelta(days=1), "00000000-0000-4000-8000-000000000003")
    later = r(T0 + timedelta(days=10), T0, "00000000-0000-4000-8000-000000000004")
    assert RT.newest([a, b, c2, later], T0 - timedelta(microseconds=1)) is None
    assert RT.newest([a, b, c2, later], T0) is c2  # same eff: newest (created, id)
    assert RT.newest([a, b, c2, later], T0 + timedelta(days=10)) is later


# --------------------------------------------------------------------------- #
# DynamoDB keys
# --------------------------------------------------------------------------- #
def test_rate_keys_shape_order_and_guards():
    s, rid = _uid(), _uid()
    sk = K.rate_sk("task", s, "status:in_progress", T0, T0 + timedelta(hours=1), rid)
    assert sk == (f"RATE#task#{s}#status:in_progress#2026-12-01T00:00:00.000000Z"
                  f"#2026-12-01T01:00:00.000000Z#{rid}")
    assert sk.startswith(K.rate_series_prefix("task", s, "status:in_progress"))
    assert sk.startswith(K.rate_scope_prefix("task", s))
    assert sk.startswith(K.rate_scope_prefix("task")) and sk.startswith(K.rate_scope_prefix())
    # "in force at T": eff == T is inside the bound, eff > T outside.
    up = K.rate_series_upto("task", s, "status:in_progress", T0)
    assert K.rate_series_prefix("task", s, "status:in_progress") <= sk <= up
    later = K.rate_sk("task", s, "status:in_progress", T0 + timedelta(microseconds=1),
                      T0, rid)
    assert later > up
    # One kind's series never contains another kind's items.
    assert not K.rate_sk("task", s, "tracked", T0, T0, rid).startswith(
        K.rate_series_prefix("task", s, "status:in_progress"))
    for bad in [("person", s, "tracked"), ("task", s.upper(), "tracked"),
                ("task", "a#b", "tracked"), ("task", s, "status:nope")]:
        with pytest.raises(ValueError):
            K.rate_series_prefix(*bad)
    with pytest.raises(ValueError):
        K.rate_sk("task", s, "tracked", T0, T0, "x#y")


def test_rate_keys_disjoint_from_existing_key_families():
    s = _uid()
    others = [K.reservation_sk("migration", 1), K.project_sk(), K.task_sk(s),
              K.epic_sk("E"), K.audit_sk("rate", s, T0, s), K.counter_sk("x"),
              K.lock_sk("r"), K.time_entry_sk(s), K.task_running_sk(s),
              K.project_client_sk(s), K.client_sk(), K.client_member_sk(s),
              K.change_sk(1), K.status_interval_sk(T0, s, 1)]
    for o in others:
        assert not o.startswith(K.rate_scope_prefix()), o
        assert not K.rate_sk("project", s, "tracked", T0, T0, s).startswith(o), o


def test_protocol_declares_insert_and_reads_only():
    for n in ("create_rate", "list_rates", "resolve_rate"):
        assert hasattr(StorageBackend, n)
    public = {n for n in dir(StorageBackend) if "rate" in n and not n.startswith("_")}
    assert public == {"create_rate", "list_rates", "resolve_rate"}


def test_rate_out_money_fields_are_marked_and_stripped():
    from flask import Flask

    from app import helpers
    out = schemas.RateOut()
    marked = {n for n, f in out.fields.items() if schemas.is_money_field(f)}
    assert marked == {"rate_kind", "amount_minor_per_hour", "currency"}
    dto = RateDTO(public_id=_uid(), scope_type="project", scope_id=_uid(),
                  rate_kind="tracked", amount_minor_per_hour=1, currency="EUR",
                  effective_from=T0, created_by_sub=ACTOR, created_at=T0)
    with Flask(__name__).test_request_context("/"):
        with helpers.money_withheld():
            dumped = out.dump(dto)
    assert not (marked & set(dumped)) and dumped["public_id"] == dto.public_id


# --------------------------------------------------------------------------- #
# Cross-backend
# --------------------------------------------------------------------------- #
def _new_client(c, name, currency="GBP"):
    return _ok(c.post("/api/v1/clients", json={"name": name, "currency": currency}),
               201)["public_id"]


@pytest.fixture
def w(app, client, project):
    """``demo``: clients A (GBP, on the project) and B (EUR, on epic E2 and on
    task T3); epic E (inherits A) with task T1; epic E2 (B) with task T2; task
    T3 (own override B) under E; ``bare`` has no client at all."""
    a, b = _new_client(client, "A", "GBP"), _new_client(client, "B", "EUR")
    for cid in (a, b):
        assert client.put(f"{P}/clients/{cid}").status_code == 204
    _ok(client.patch(P, json={"client_id": a}))
    e = _ok(client.post(f"{P}/epics", json={"key": "E", "title": "E"}), 201)
    e2 = _ok(client.post(f"{P}/epics", json={"key": "E2", "title": "E2", "client_id": b}), 201)
    t1 = _ok(client.post(f"{P}/tasks", json={"title": "T1", "epic_key": "E"}), 201)
    t2 = _ok(client.post(f"{P}/tasks", json={"title": "T2", "epic_key": "E2"}), 201)
    t3 = _ok(client.post(f"{P}/tasks", json={"title": "T3", "epic_key": "E",
                                             "client_id": b}), 201)
    _ok(client.post("/api/v1/projects", json={"slug": "bare", "name": "Bare"}), 201)
    bt = _ok(client.post("/api/v1/projects/bare/tasks", json={"title": "B1"}), 201)
    with app.app_context():
        pid = app.storage.get_project("demo").public_id
        bpid = app.storage.get_project("bare").public_id
    return type("W", (), dict(a=a, b=b, e=e["public_id"], e2=e2["public_id"],
                              t1=t1["public_id"], t2=t2["public_id"],
                              t3=t3["public_id"], pid=pid, bpid=bpid,
                              bt=bt["public_id"]))


def _create(app, scope_type, scope_id, *, slug="demo", kind="tracked", amount=10_000,
            currency="GBP", eff=None, actor=ACTOR):
    data = {"scope_type": scope_type, "scope_id": scope_id, "rate_kind": kind,
            "amount_minor_per_hour": amount, "currency": currency}
    if eff is not None:
        data["effective_from"] = eff
    with app.app_context():
        return app.storage.create_rate(data, actor_sub=actor,
                                       slug=None if scope_type == "client" else slug).result


def _audit(app, rate, *, client_id=None):
    with app.app_context():
        kw = {"client_id": client_id} if client_id else {"project": "demo"}
        return app.storage.list_audit_entries(entity_type="rate",
                                              entity_id=rate.public_id, **kw)


def _count_rates_and_audit(app):
    """(rate count, audit count) over the WHOLE store."""
    with app.app_context():
        if _dyn(app):
            items = app._dynamo_table.scan()["Items"]
            return (sum(1 for i in items if i.get("type") == "rate"),
                    sum(1 for i in items if i.get("type") == "audit"))
        from app.extensions import db
        return (db.session.execute(sa.text("SELECT count(*) FROM rates")).scalar_one(),
                db.session.execute(sa.text("SELECT count(*) FROM audit_log")).scalar_one())


def _patch_backend(mp, app, name, fn):
    """Replace backend method ``name`` for one test, leaving NO residue.

    The backend is session-scoped and shared by every test file. Plain
    ``monkeypatch.setattr(app.storage, ...)`` undoes by re-setting the original
    as an INSTANCE attribute, which then shadows later class-level patches (a
    spy in test_reservation_seed failed that way); patching the CLASS instead
    loses to such leftovers from other files. An entry in the instance
    ``__dict__`` wins over both, and ``setitem`` undoes it by deleting the key.
    ``fn`` is called unbound (no ``self``). Returns the current bound method."""
    real = getattr(app.storage, name)
    mp.setitem(vars(app.storage), name, fn)
    return real


def test_create_writes_the_rate_and_exactly_one_audit_entry(app, w):
    r = _create(app, "task", w.t1, amount=12_345, eff=T0)
    assert (r.scope_type, r.scope_id, r.rate_kind, r.amount_minor_per_hour,
            r.currency, r.effective_from, r.created_by_sub) == (
        "task", w.t1, "tracked", 12_345, "GBP", T0, ACTOR)
    assert r.created_at.tzinfo is not None and RT.scope_id_ok(r.public_id)
    (entry,) = _audit(app, r)
    assert (entry.project, entry.client_id, entry.action, entry.actor_sub,
            entry.before, entry.after, entry.at) == (
        "demo", None, "create", ACTOR, None, RT.snapshot(r), r.created_at)
    with app.app_context():
        assert app.storage.list_rates(project="demo") == [r]
    assert _count_rates_and_audit(app) == (1, 1)


def test_default_effective_from_is_the_write_time(app, w):
    r = _create(app, "project", w.pid)
    assert r.effective_from == r.created_at


def test_client_rate_lives_under_the_client(app, w):
    r = _create(app, "client", w.b, currency="EUR")
    (entry,) = _audit(app, r, client_id=w.b)
    assert entry.client_id == w.b and entry.project is None
    with app.app_context():
        assert app.storage.list_rates(client_id=w.b) == [r]
        assert app.storage.list_rates(project="demo") == []
        assert app.storage.list_rates(client_id=w.a) == []
        assert app.storage.list_audit_entries(project="demo", entity_type="rate",
                                              entity_id=r.public_id) == []


@pytest.mark.parametrize("scope,currency", [
    ("project", "GBP"), ("e", "GBP"), ("e2", "EUR"), ("t1", "GBP"), ("t2", "EUR"),
    ("t3", "EUR"), ("client_a", "GBP"), ("client_b", "EUR")])
def test_currency_must_be_the_effective_clients(app, w, scope, currency):
    st, sid = {"project": ("project", w.pid), "e": ("epic", w.e), "e2": ("epic", w.e2),
               "t1": ("task", w.t1), "t2": ("task", w.t2), "t3": ("task", w.t3),
               "client_a": ("client", w.a), "client_b": ("client", w.b)}[scope]
    wrong = "EUR" if currency == "GBP" else "GBP"
    with pytest.raises(InvalidInput) as ei:
        _create(app, st, sid, currency=wrong)
    assert str(ei.value) == RT.RATE_CURRENCY_MISMATCH
    assert _count_rates_and_audit(app) == (0, 0)
    assert _create(app, st, sid, currency=currency).currency == currency
    assert _count_rates_and_audit(app) == (1, 1)


def test_scope_without_a_client_is_refused(app, w):
    for st, sid in (("project", w.bpid), ("task", w.bt)):
        with pytest.raises(InvalidInput) as ei:
            _create(app, st, sid, slug="bare")
        assert str(ei.value) == RT.RATE_NO_CLIENT
    assert _count_rates_and_audit(app) == (0, 0)


def test_missing_client_is_not_found_and_leaves_nothing(app, w):
    """ACCESS-2 obligation 4: a client-scope rate against a missing client is
    NotFound on both backends and leaves no item under the client partition."""
    ghost = _uid()
    with pytest.raises(NotFound) as ei:
        _create(app, "client", ghost)
    assert str(ei.value) == CL.CLIENT_NOT_FOUND
    assert _count_rates_and_audit(app) == (0, 0)
    if _dyn(app):
        with app.app_context():
            from boto3.dynamodb.conditions import Key
            got = app._dynamo_table.query(
                KeyConditionExpression=Key("PK").eq(K.client_pk(ghost)))["Items"]
        assert got == []
    with app.app_context():
        with pytest.raises(NotFound):
            app.storage.list_rates(client_id=ghost)


def test_dynamo_client_gone_at_write_is_not_found_and_leaves_nothing(
        app, w, dyn_only, monkeypatch):
    """The client ConditionCheck itself (reviewer P3): the pre-read is made to
    see a ghost client, so the transaction's index-0 check is what refuses it."""
    from boto3.dynamodb.conditions import Key
    ghost, real = _uid(), app.storage._get

    def sees_ghost(pk, sk, **kw):
        if (pk, sk) == (K.client_pk(ghost), K.client_sk()):
            return {"PK": pk, "SK": sk, "currency": "GBP"}
        return real(pk, sk, **kw)
    with monkeypatch.context() as m:
        _patch_backend(m, app, "_get", sees_ghost)
        with pytest.raises(NotFound) as ei:
            _create(app, "client", ghost)
    assert str(ei.value) == CL.CLIENT_NOT_FOUND
    assert _count_rates_and_audit(app) == (0, 0)
    with app.app_context():
        got = app._dynamo_table.query(
            KeyConditionExpression=Key("PK").eq(K.client_pk(ghost)))["Items"]
    assert got == []


def test_missing_owners_and_wrong_ids_are_not_found(app, w):
    cases = [("project", _uid(), "demo", "Project 'demo' not found."),
             ("project", w.bpid, "demo", "Project 'demo' not found."),
             ("project", w.pid, "nope", "Project 'nope' not found."),
             ("epic", _uid(), "demo", RT.EPIC_NOT_FOUND),
             ("epic", w.e, "bare", RT.EPIC_NOT_FOUND),
             ("task", _uid(), "demo", RT.TASK_NOT_FOUND),
             ("task", w.bt, "demo", RT.TASK_NOT_FOUND)]
    for st, sid, slug, msg in cases:
        with pytest.raises(NotFound) as ei:
            _create(app, st, sid, slug=slug)
        assert str(ei.value) == msg, (st, slug)
    assert _count_rates_and_audit(app) == (0, 0)


def test_slug_and_actor_rules(app, w):
    with app.app_context():
        st = app.storage
        base = {"rate_kind": "tracked", "amount_minor_per_hour": 1, "currency": "GBP"}
        with pytest.raises(InvalidInput):
            st.create_rate({**base, "scope_type": "client", "scope_id": w.a},
                           actor_sub=ACTOR, slug="demo")
        with pytest.raises(InvalidInput):
            st.create_rate({**base, "scope_type": "project", "scope_id": w.pid},
                           actor_sub=ACTOR)
        for bad in ("local", "agent-x", ACTOR.upper(), None, ""):
            with pytest.raises(InvalidInput):
                st.create_rate({**base, "scope_type": "project", "scope_id": w.pid},
                               actor_sub=bad, slug="demo")
        with pytest.raises(InvalidInput):
            st.create_rate({**base, "scope_type": "project", "scope_id": w.pid},
                           actor_sub=ACTOR, slug="Bad#Slug")
    assert _count_rates_and_audit(app) == (0, 0)


def test_failed_audit_entry_leaves_no_rate(app, w, monkeypatch):
    """A refused audit entry (before any write reaches the database) leaves no
    rate: this proves the ORDER of the steps on both backends. The database-level
    all-or-nothing is proven by the Postgres flush test below and, on DynamoDB,
    by ``test_dynamo_audit_put_refused_is_a_logged_503``."""
    def boom(**kw):
        raise InvalidInput("simulated audit refusal")
    monkeypatch.setattr(AU, "new_entry", boom)
    with pytest.raises(InvalidInput):
        _create(app, "project", w.pid)
    assert _count_rates_and_audit(app) == (0, 0)


@pytest.mark.postgres_only
def test_postgres_audit_row_failing_at_commit_rolls_back_the_flushed_rate(
        app, w, monkeypatch):
    """Database-level all-or-nothing (reviewer P2): the rate row is FLUSHED, then
    the audit row breaks a CHECK (``actor_sub`` may not contain ``#``) when the
    commit flushes it. The transaction rolls back: no rate, no audit row."""
    import dataclasses

    from sqlalchemy.exc import IntegrityError

    from app.extensions import db
    real = app.storage._audit_add  # a staticmethod: the plain function
    flushed = {}

    def bad_audit(entry, **kw):
        db.session.flush()  # the rate row is now in the database transaction
        flushed["rates"] = db.session.execute(
            sa.text("SELECT count(*) FROM rates")).scalar_one()
        real(dataclasses.replace(entry, actor_sub="bad#sub"), **kw)
    _patch_backend(monkeypatch, app, "_audit_add", bad_audit)
    with pytest.raises(IntegrityError):
        _create(app, "project", w.pid)
    assert flushed == {"rates": 1}
    assert _count_rates_and_audit(app) == (0, 0)
    with app.app_context():
        assert app.storage.list_rates(project="demo") == []  # session usable


def _resolve(app, kind="tracked", at=None, **ids):
    with app.app_context():
        return app.storage.resolve_rate("demo", rate_kind=kind,
                                        at=at or T0 + timedelta(days=100), **ids)


def test_most_specific_scope_wins(app, w):
    c = _create(app, "client", w.a, amount=100, eff=T0)
    p = _create(app, "project", w.pid, amount=200, eff=T0)
    e = _create(app, "epic", w.e, amount=300, eff=T0)
    t = _create(app, "task", w.t1, amount=0, eff=T0)  # 0 still wins: it is set
    full = dict(task_id=w.t1, epic_id=w.e, client_id=w.a)
    assert _resolve(app, **full) == t
    assert _resolve(app, epic_id=w.e, client_id=w.a) == e
    assert _resolve(app, client_id=w.a) == p
    assert _resolve(app, task_id=_uid(), epic_id=_uid(), client_id=w.a) == p
    assert _resolve(app, task_id=w.t1) == t
    # The client is reached only when nothing more specific has a rate: a kind
    # set only on the client.
    ck = _create(app, "client", w.a, kind="agent", amount=7, eff=T0)
    assert _resolve(app, "agent", **full) == ck
    assert _resolve(app, "agent", task_id=w.t1) is None  # client not in the chain
    assert _resolve(app, "status:in_progress", **full) is None  # off by default
    assert c.amount_minor_per_hour == 100


def test_effective_dating_and_corrections(app, w):
    old = _create(app, "project", w.pid, amount=100, eff=T0)
    new = _create(app, "project", w.pid, amount=150, eff=T0 + timedelta(days=30))
    future = _create(app, "project", w.pid, amount=999, eff=T0 + timedelta(days=365))
    assert _resolve(app, at=T0 - timedelta(microseconds=1)) is None
    assert _resolve(app, at=T0) == old
    assert _resolve(app, at=T0 + timedelta(days=30) - timedelta(microseconds=1)) == old
    assert _resolve(app, at=T0 + timedelta(days=30)) == new
    assert _resolve(app, at=T0 + timedelta(days=364)) == new
    assert _resolve(app, at=T0 + timedelta(days=365)) == future
    # A back-dated correction at the SAME effective_from wins from then on, and
    # the wrong row stays in the history (insert-only, audited).
    fix = _create(app, "project", w.pid, amount=110, eff=T0)
    assert _resolve(app, at=T0 + timedelta(days=1)) == fix
    assert _resolve(app, at=T0 + timedelta(days=30)) == new
    with app.app_context():
        hist = app.storage.list_rates(project="demo", scope_type="project",
                                      scope_id=w.pid, rate_kind="tracked")
    assert hist == [old, fix, new, future]
    # Each adapter's indexed read agrees with the reference rule ``RT.newest``
    # over the full history, at every boundary (reviewer P3).
    for at in (T0 - timedelta(microseconds=1), T0, T0 + timedelta(days=1),
               T0 + timedelta(days=30) - timedelta(microseconds=1),
               T0 + timedelta(days=30), T0 + timedelta(days=365)):
        assert _resolve(app, at=at) == RT.newest(hist, at), at
    assert _count_rates_and_audit(app) == (4, 4)


def test_list_filters_and_order_are_identical(app, w):
    made = [_create(app, "task", w.t1, kind="agent", eff=T0),
            _create(app, "task", w.t1, kind="tracked", eff=T0),
            _create(app, "epic", w.e, eff=T0 + timedelta(days=1)),
            _create(app, "project", w.pid, kind="status:in_progress", eff=T0),
            _create(app, "project", w.pid, kind="status:done", eff=T0),
            _create(app, "task", w.t2, kind="tracked", currency="EUR", eff=T0)]
    with app.app_context():
        st = app.storage
        assert st.list_rates(project="demo") == RT.sort_rows(made)
        assert st.list_rates(project="demo", scope_type="task") == RT.sort_rows(
            [m for m in made if m.scope_type == "task"])
        assert st.list_rates(project="demo", scope_type="task", scope_id=w.t1) == \
            RT.sort_rows(made[:2])
        assert st.list_rates(project="demo", rate_kind="tracked") == RT.sort_rows(
            [made[1], made[2], made[5]])
        assert st.list_rates(project="demo", scope_type="task", scope_id="nope") == []
        with pytest.raises(InvalidInput):
            st.list_rates(project="demo", scope_id=w.t1)
        with pytest.raises(InvalidInput):
            st.list_rates(project="demo", rate_kind="bogus")
        with pytest.raises(InvalidInput):
            st.list_rates(project="demo", client_id=w.a)
        with pytest.raises(InvalidInput):
            st.list_rates()
        with pytest.raises(NotFound):
            st.list_rates(project="nope")


def test_resolve_errors(app, w):
    with app.app_context():
        st = app.storage
        with pytest.raises(NotFound):
            st.resolve_rate("nope", rate_kind="tracked", at=T0)
        for kw in ({"rate_kind": "bogus", "at": T0},
                   {"rate_kind": "tracked", "at": datetime(2026, 1, 1)},
                   {"rate_kind": "tracked", "at": T0, "task_id": "T-1"},
                   {"rate_kind": "tracked", "at": T0, "client_id": w.a.upper()}):
            with pytest.raises(InvalidInput):
                st.resolve_rate("demo", **kw)
        # Security P2-1: a client that is not attached to the project (unknown,
        # or attached only elsewhere) is refused, the same text on both backends.
        other = _new_client(app.test_client(), "Elsewhere", "EUR")
        _create(app, "client", other, currency="EUR", eff=T0)
        for cid in (_uid(), other):
            with pytest.raises(InvalidInput) as ei:
                st.resolve_rate("demo", rate_kind="tracked", at=T0, client_id=cid)
            assert str(ei.value) == RT.RATE_CLIENT_NOT_ATTACHED
        assert st.resolve_rate("demo", rate_kind="tracked", at=T0, client_id=w.a) is None


def test_rate_survives_a_task_delete(app, client, w):
    t = _create(app, "task", w.t1, eff=T0)
    assert client.delete(f"{P}/tasks/{w.t1}").status_code == 204
    assert _resolve(app, task_id=w.t1) == t


def test_project_delete_takes_rates_and_a_new_project_inherits_none(app, client, w):
    _create(app, "project", w.pid, eff=T0)
    _create(app, "task", w.t1, eff=T0)
    cr = _create(app, "client", w.a, eff=T0)
    with app.app_context():
        with pytest.raises(NotPermitted):  # c3cd9384: rates are audited
            app.storage.delete_project("demo")
        app.storage.delete_project("demo", allow_audit_erasure=True)
    _ok(client.post("/api/v1/projects", json={"slug": "demo", "name": "Again"}), 201)
    with app.app_context():
        assert app.storage.list_rates(project="demo") == []
        with pytest.raises(InvalidInput):  # A is not attached to the new project
            app.storage.resolve_rate("demo", rate_kind="tracked", at=T0, client_id=w.a)
    assert client.put(f"{P}/clients/{w.a}").status_code == 204
    with app.app_context():
        assert app.storage.resolve_rate("demo", rate_kind="tracked", at=T0,
                                        task_id=w.t1, client_id=w.a) == cr
        assert app.storage.list_rates(client_id=w.a) == [cr]  # clients keep theirs
    assert _count_rates_and_audit(app) == (1, 1)


# --------------------------------------------------------------------------- #
# DynamoDB-only failure paths
# --------------------------------------------------------------------------- #
@pytest.fixture
def dyn_only(app):
    if not _dyn(app):
        pytest.skip("DynamoDB transaction classification")


def test_dynamo_audit_put_refused_is_a_logged_503(app, w, dyn_only, monkeypatch, caplog):
    real = app.storage._audit_put

    def refused(entry, **kw):
        put = real(entry, **kw)
        put["Put"]["ConditionExpression"] = "attribute_exists(PK)"  # always fails
        return put
    _patch_backend(monkeypatch, app, "_audit_put", refused)
    with caplog.at_level(logging.ERROR, logger="app.storage.dynamo"):
        with pytest.raises(BackendUnavailable):
            _create(app, "project", w.pid)
    assert any("audit Put refused" in r.getMessage() for r in caplog.records)
    assert _count_rates_and_audit(app) == (0, 0)


def test_dynamo_owner_gone_between_read_and_write_is_not_found(app, w, dyn_only,
                                                              monkeypatch):
    real = app.storage._rate_scope_client

    def stale(slug, scope_type, scope_id):
        meta, cid = real(slug, scope_type, scope_id)
        return {**meta, "public_id": _uid()}, cid  # as if re-created meanwhile
    _patch_backend(monkeypatch, app, "_rate_scope_client", stale)
    for scope_type, sid in (("task", w.t1), ("epic", w.e), ("project", w.pid)):
        with pytest.raises(NotFound) as ei:
            _create(app, scope_type, sid)
        # Reliability P1: the PROJECT message, as Postgres gives on the same race.
        assert str(ei.value) == "Project 'demo' not found.", scope_type
    assert _count_rates_and_audit(app) == (0, 0)


@pytest.mark.postgres_only
def test_postgres_project_deleted_between_read_and_write_is_not_found(app, w,
                                                                    monkeypatch):
    """The Postgres twin of the race above (data-reviewer P3-3): the project is
    deleted, by another connection, after the scope was read; the rate insert's
    FK fails and it is the same NotFound text, nothing written, session usable."""
    from app.extensions import db
    real = app.storage._rate_scope_client

    def deleted_meanwhile(slug, scope_type, scope_id):
        out = real(slug, scope_type, scope_id)
        with db.engine.connect() as other:
            other.execute(sa.text("DELETE FROM projects WHERE slug = :s"), {"s": slug})
            other.commit()
        return out
    _patch_backend(monkeypatch, app, "_rate_scope_client", deleted_meanwhile)
    with pytest.raises(NotFound) as ei:
        _create(app, "task", w.t1)
    assert str(ei.value) == "Project 'demo' not found."
    assert _count_rates_and_audit(app) == (0, 0)
    with app.app_context():
        assert app.storage.list_rates(client_id=w.a) == []  # session still usable


def test_dynamo_transaction_conflict_is_retried_then_503(app, w, dyn_only, monkeypatch):
    from app.storage.errors import Conflict
    calls = []

    def conflict(actions):
        calls.append(len(actions))
        exc = Conflict("x")
        exc.cancellation_reasons = [{"Code": "TransactionConflict"}, {"Code": "None"},
                                    {"Code": "None"}]
        raise exc
    _patch_backend(monkeypatch, app, "_transact_raw", conflict)
    monkeypatch.setattr("app.storage.dynamo._txn_backoff", lambda attempt: None)
    with pytest.raises(BackendUnavailable):
        _create(app, "project", w.pid)
    assert calls == [3] * app.storage._RATE_TXN_ATTEMPTS


def test_dynamo_reader_drops_a_stranded_rate(app, w, dyn_only):
    """A rate item whose ``project_public_id`` no longer matches META (left by
    an interrupted delete) is never listed or resolved."""
    r = _create(app, "project", w.pid, eff=T0)
    with app.app_context():
        st = app.storage
        it = st._get(K.pk("demo"), K.rate_sk("project", w.pid, "tracked", T0,
                                             r.created_at, r.public_id), consistent=True)
        older = dict(it, SK=K.rate_sk("project", w.pid, "tracked", T0 + timedelta(days=1),
                                      r.created_at, _uid()),
                     project_public_id=_uid())
        st.table.put_item(Item=older)
        assert st.list_rates(project="demo") == [r]
        assert st.resolve_rate("demo", rate_kind="tracked",
                               at=T0 + timedelta(days=2)) == r


# --------------------------------------------------------------------------- #
# Postgres-only: trigger, CHECKs, migration
# --------------------------------------------------------------------------- #
@pytest.mark.postgres_only
def test_postgres_rates_cannot_be_updated_or_deleted(app, w):
    from app.extensions import db
    r = _create(app, "project", w.pid, eff=T0)
    with app.app_context():
        for stmt in ("UPDATE rates SET amount_minor_per_hour = 1 WHERE public_id = :i",
                     "DELETE FROM rates WHERE public_id = :i"):
            with pytest.raises(sa.exc.DBAPIError, match="append-only"):
                db.session.execute(sa.text(stmt), {"i": r.public_id})
            db.session.rollback()
        db.session.execute(sa.text("DELETE FROM projects WHERE slug = 'demo'"))
        db.session.commit()
        assert db.session.execute(sa.text("SELECT count(*) FROM rates")).scalar_one() == 0


@pytest.mark.postgres_only
def test_postgres_checks(app, w):
    from app.extensions import db
    with app.app_context():
        pid = db.session.execute(sa.text("SELECT id FROM projects WHERE slug='demo'")
                                 ).scalar_one()
        cid = db.session.execute(sa.text("SELECT id FROM clients WHERE public_id=:u"),
                                 {"u": w.a}).scalar_one()
        ok = dict(p=pid, c=None, st="project", s=_uid(), k="tracked", a=1, cur="GBP",
                  by=ACTOR)
        bad = [dict(ok, c=cid), dict(ok, p=None), dict(ok, p=None, c=cid),
               dict(ok, st="client"), dict(ok, st="person"), dict(ok, s="x"),
               dict(ok, k="status:nope"), dict(ok, a=-1), dict(ok, cur="eur"),
               dict(ok, by="local")]
        sql = sa.text("INSERT INTO rates (public_id, project_id, client_id, scope_type, "
                      "scope_id, rate_kind, amount_minor_per_hour, currency, "
                      "effective_from, created_by_sub, created_at) VALUES "
                      "(:u, :p, :c, :st, :s, :k, :a, :cur, now(), :by, now())")
        for row in bad:
            with pytest.raises(sa.exc.IntegrityError):
                db.session.execute(sql, dict(row, u=_uid()))
            db.session.rollback()
        db.session.execute(sql, dict(ok, u=_uid()))
        db.session.execute(sql, dict(ok, p=None, c=cid, st="client", s=w.a, u=_uid()))
        db.session.commit()
        with pytest.raises(sa.exc.IntegrityError):  # clients are never hard-deleted
            db.session.execute(sa.text("DELETE FROM clients WHERE id = :c"), {"c": cid})
        db.session.rollback()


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
        cfg = Config()
        cfg.set_main_option("script_location", os.path.join(root, "migrations"))
        script = ScriptDirectory.from_config(cfg)
        below = script.get_revision("n8rates").down_revision
        assert below == "m7clientmembers"

        command.upgrade(cfg, "head")
        eng = sa.create_engine(url)
        assert "rates" in sa.inspect(eng).get_table_names()
        with eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), db.metadata)
        assert [d for d in diffs if "rates" in repr(d)] == []

        q = sa.text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'rates'::regclass")
        iq = sa.text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'rates'")
        tq = sa.text("SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger "
                     "WHERE tgrelid = 'rates'::regclass AND NOT tgisinternal")
        fq = sa.text("SELECT pg_get_functiondef(oid) FROM pg_proc "
                     "WHERE proname = 'rates_append_only'")
        with eng.connect() as conn:
            migrated = dict(conn.execute(q).all())
            m_idx, m_trg = dict(conn.execute(iq).all()), dict(conn.execute(tq).all())
            m_fn = conn.execute(fq).scalar_one()
        with app.app_context():
            fixture = dict(db.session.execute(q).all())
            f_idx = dict(db.session.execute(iq).all())
            f_trg = dict(db.session.execute(tq).all())
            f_fn = db.session.execute(fq).scalar_one()
        assert migrated == fixture
        assert m_idx == f_idx
        assert m_trg == f_trg and set(m_trg) == {"trg_rates_append_only"}
        assert m_fn == f_fn

        command.downgrade(cfg, below)
        assert "rates" not in sa.inspect(eng).get_table_names()
        with eng.connect() as conn:
            assert conn.execute(fq).first() is None
        command.upgrade(cfg, "head")
        assert "rates" in sa.inspect(eng).get_table_names()
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


# --------------------------------------------------------------------------- #
# BILLING-3: the keyed create (Idempotency-Key in the rate's own transaction)
# --------------------------------------------------------------------------- #
def _keyed(app, scope_type, scope_id, *, key="k1", slug="demo", idem_slug="demo",
           actor=ACTOR):
    data = {"scope_type": scope_type, "scope_id": scope_id, "rate_kind": "tracked",
            "amount_minor_per_hour": 10_000, "currency": "GBP"}
    with app.app_context():
        return app.storage.create_rate(
            data, actor_sub=actor, slug=None if scope_type == "client" else slug,
            idempotency_key=key, idempotency_slug=idem_slug,
            serialize=lambda dto: {"public_id": dto.public_id})


def test_keyed_create_slug_rules_are_invalid_input_before_anything(app, w):
    cases = [("client", w.a, "demo", "demo"),      # a client rate names no project
             ("client", w.a, None, None),           # keyed client rate: no record project
             ("project", w.pid, "demo", "bare")]    # record project must be the rate's
    for st, sid, slug, idem in cases:
        data = {"scope_type": st, "scope_id": sid, "rate_kind": "tracked",
                "amount_minor_per_hour": 1, "currency": "GBP"}
        with app.app_context(), pytest.raises(InvalidInput):
            app.storage.create_rate(data, actor_sub=ACTOR, slug=slug,
                                    idempotency_key="k", idempotency_slug=idem,
                                    serialize=lambda d: {})
    with app.app_context(), pytest.raises(NotFound) as ei:
        app.storage.create_rate({"scope_type": "client", "scope_id": w.a,
                                 "rate_kind": "tracked", "amount_minor_per_hour": 1,
                                 "currency": "GBP"}, actor_sub=ACTOR,
                                idempotency_key="k", idempotency_slug="ghost",
                                serialize=lambda d: {})
    assert str(ei.value) == "Project 'ghost' not found."
    assert _count_rates_and_audit(app) == (0, 0)


@pytest.mark.parametrize("scope", ["project", "client"])
def test_keyed_create_replays_and_writes_once(app, w, scope):
    sid = w.pid if scope == "project" else w.a
    first = _keyed(app, scope, sid)
    assert first.result is not None and first.replay_body is None
    again = _keyed(app, scope, sid)
    assert again.result is None and again.replay_status == 201
    assert again.replay_body == {"public_id": first.result.public_id}
    assert RT.create_idem_endpoint(ACTOR, scope, sid).startswith("rate-create:")
    assert len(RT.create_idem_endpoint(ACTOR, scope, sid)) == 76
    assert _count_rates_and_audit(app) == (1, 1)


def test_dynamo_keyed_client_rate_url_project_gone_at_write_is_not_found(
        app, w, dyn_only, monkeypatch):
    """The ConditionCheck pinning the URL project's META (data-reviewer P2-1):
    the pre-read sees a stale public_id, so that check is what refuses it, and
    it is classified by its captured index (P2-2), not a literal."""
    real = app.storage._get
    calls = {"n": 0}

    def stale_meta(pk, sk, **kw):
        it = real(pk, sk, **kw)
        if (pk, sk) == (K.pk("demo"), K.project_sk()) and it is not None:
            calls["n"] += 1
            if calls["n"] > 1:  # the in-loop read: as if re-created meanwhile
                return {**it, "public_id": _uid()}
        return it
    _patch_backend(monkeypatch, app, "_get", stale_meta)
    with pytest.raises(NotFound) as ei:
        _keyed(app, "client", w.a)
    assert str(ei.value) == "Project 'demo' not found."
    assert _count_rates_and_audit(app) == (0, 0)


@pytest.mark.postgres_only
def test_postgres_keyed_client_rate_url_project_deleted_mid_write_is_not_found(
        app, w, monkeypatch):
    """Postgres twin: the URL project is deleted after its id was read; the
    idempotency record's FK fails and it is the same NotFound text."""
    from app.extensions import db
    import app.storage.postgres as pg_mod
    real = pg_mod.store_idempotent

    def deleted_first(pid, *a, **kw):
        with db.engine.connect() as other:
            other.execute(sa.text("DELETE FROM projects WHERE id = :i"), {"i": pid})
            other.commit()
        return real(pid, *a, **kw)
    monkeypatch.setattr(pg_mod, "store_idempotent", deleted_first)
    with pytest.raises(NotFound) as ei:
        _keyed(app, "client", w.a)
    assert str(ei.value) == "Project 'demo' not found."
    assert _count_rates_and_audit(app) == (0, 0)


@pytest.mark.parametrize("winner_commits", [False, True])
def test_dynamo_keyed_transaction_conflict_at_the_record(app, w, dyn_only, monkeypatch,
                                                         winner_commits):
    """Reliability P3 follow-up: a TransactionConflict at the record's index
    with no winner retries and inserts once; with a winner committed meanwhile
    it replays the winner. Never a 503."""
    from app.storage.errors import Conflict
    real = app.storage._transact_raw
    state = {"n": 0}

    def conflict_once(actions):
        state["n"] += 1
        if state["n"] == 1:
            if winner_commits:
                # Another same-key create commits while ours is in flight.
                monkeypatch.delitem(vars(app.storage), "_transact_raw")
                state["winner"] = _keyed(app, "project", w.pid).result
                monkeypatch.setitem(vars(app.storage), "_transact_raw", conflict_once)
            exc = Conflict("x")
            exc.cancellation_reasons = [{"Code": "None"}] * len(actions)
            exc.cancellation_reasons[2] = {"Code": "TransactionConflict"}
            raise exc
        return real(actions)
    _patch_backend(monkeypatch, app, "_transact_raw", conflict_once)
    monkeypatch.setattr("app.storage.dynamo._txn_backoff", lambda attempt: None)
    out = _keyed(app, "project", w.pid)
    if winner_commits:
        assert out.replay_body == {"public_id": state["winner"].public_id}
    else:
        assert out.result is not None and state["n"] == 2
    assert _count_rates_and_audit(app) == (1, 1)
