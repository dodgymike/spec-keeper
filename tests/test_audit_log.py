"""ACCESS-2: the append-only audit log, written inside the audited change's own
transaction, on BOTH backends (``BOARDS_DEEPDIVE.md`` §8.1, §10; decision H6).

Nothing audited exists yet (BILLING-2 adds rates), so the tests stand in for
the future write the way it will be done: on Postgres, an ORM change plus
``_audit_add`` in ONE session transaction; on DynamoDB, the change's action plus
``_audit_put`` in ONE ``TransactWriteItems``. They prove:

* the shared validator (``app/storage/audit.py``): verified-sub actor, entity
  vocabulary, snapshot shape, no floats, no credential/email keys, size caps;
* the DynamoDB keys: one entity's history is one ``begins_with`` read, in
  chronological order, disjoint from every other SK family;
* all-or-nothing: a rolled-back / cancelled change leaves no entry, a committed
  one leaves exactly one;
* the read by entity is identical on both backends (order, fields, scopes,
  errors), and deleting the project removes its entries;
* Postgres: the append-only trigger, the CHECKs, and the migration.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from boto3.dynamodb.conditions import Key

from app.models import AUDIT_ACTIONS, AUDIT_ENTITY_TYPES
from app.storage import audit as AU
from app.storage import keys as K
from app.storage.base import StorageBackend
from app.storage.dto import AuditEntryDTO
from app.storage.errors import Conflict, InvalidInput, NotFound

UTC = timezone.utc
T0 = datetime(2026, 11, 19, 9, 0, tzinfo=UTC)
ACTOR = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
RATE = {"amount_minor_per_hour": 12_500, "currency": "EUR", "rate_kind": "tracked",
        "effective_from": "2026-12-01T00:00:00Z"}


def _uid():
    return str(uuid.uuid4())


def _entry(action="create", *, entity_id=None, at=None, before=None, after=None,
           entity_type="rate"):
    if action == "create" and after is None:
        after = RATE
    if action == "update":
        before = RATE if before is None else before
        after = {**RATE, "amount_minor_per_hour": 13_000} if after is None else after
    if action == "delete" and before is None:
        before = RATE
    return AU.new_entry(actor_sub=ACTOR, entity_type=entity_type,
                        entity_id=entity_id or _uid(), action=action,
                        before=before, after=after, at=at)


# --------------------------------------------------------------------------- #
# Shared validator (pure)
# --------------------------------------------------------------------------- #
def test_vocabularies():
    assert AUDIT_ENTITY_TYPES == ("rate", "time_entry", "client", "model_price")
    assert AUDIT_ACTIONS == ("create", "update", "delete")


def test_new_entry_normalises():
    eid = _uid()
    e = AU.new_entry(actor_sub=ACTOR, entity_type="rate", entity_id=eid,
                     action="update", before={"b": 1, "a": [True, None, "x"]},
                     after={"a": 2}, at=T0.astimezone(timezone(timedelta(hours=5))))
    assert e.at == T0 and e.at.tzinfo == UTC
    assert e.before_json == '{"a":[true,null,"x"],"b":1}'   # canonical: sorted, compact
    assert e.after_json == '{"a":2}'
    assert str(uuid.UUID(e.public_id)) == e.public_id
    assert AU.new_entry(actor_sub=ACTOR, entity_type="time_entry", entity_id=eid,
                        action="delete", before={"n": "é"}).after_json is None
    fresh = _entry()
    assert fresh.at.tzinfo is not None and fresh.before_json is None


@pytest.mark.parametrize("kwargs", [
    {"actor_sub": "local"}, {"actor_sub": ACTOR.upper()}, {"actor_sub": None},
    {"actor_sub": "a#b"}, {"entity_type": "project"}, {"entity_type": None},
    {"entity_id": "not-a-uuid"}, {"entity_id": "x#AUDIT#y"}, {"action": "erase"},
    {"action": "create", "before": {"a": 1}},          # create carries no before
    {"action": "update", "before": None},               # update needs both
    {"action": "delete", "after": {"a": 1}},           # delete carries no after
    {"after": []}, {"after": "x"},                      # snapshots are objects
    {"after": {"amount": 1.5}},                         # never a float (H6)
    {"after": {"n": 2 ** 63}}, {"after": {"n": -(2 ** 63) - 1}},
    {"after": {"s": "a\x00b"}}, {"after": {"s": "\ud800"}}, {"after": {1: "x"}},
    {"after": {"when": T0}},                            # not plain JSON
    {"after": {"email": "x"}}, {"after": {"userEmail": "x"}},
    {"after": {"nested": {"api_token": "x"}}}, {"after": {"Password": "x"}},
    {"after": {"x": [{"client-secret": 1}]}},
    # Plurals, trailing digits, compounds and separators (security F2).
    *({"after": {k: "x"}} for k in (
        "emails", "tokens", "passwords", "secrets", "password2", "useremail",
        "emailaddress", "e_mail", "apiKey", "api_key", "jwt", "bearer",
        "Authorization", "sessionId", "pwd", "totp", "invite_code", "phone",
        "refreshToken", "IDToken", "ownerPepper")),
    {"after": {"s": "x" * (AU.SNAPSHOT_MAX_BYTES + 1)}},
    {"after": {"a": {"a": {"a": {"a": {"a": {"a": {"a": {"a": 1}}}}}}}}},
    {"at": datetime(2026, 1, 1)},                       # naive
])
def test_new_entry_refuses(kwargs):
    base = dict(actor_sub=ACTOR, entity_type="rate", entity_id=_uid(),
                action="create", before=None, after={"a": 1})
    base.update(kwargs)
    with pytest.raises(InvalidInput):
        AU.new_entry(**base)


def test_snapshot_limits_are_inclusive():
    pad = AU.SNAPSHOT_MAX_BYTES - len('{"s":""}')
    assert AU.canonical_json({"s": "x" * pad}, "after") is not None
    assert AU.canonical_json({"n": 2 ** 63 - 1, "m": -(2 ** 63)}, "after")
    seven = {"a": {"a": {"a": {"a": {"a": {"a": {"a": 1}}}}}}}
    assert AU.canonical_json(seven, "after")
    # Words, not substrings: these are ordinary rate/time fields.
    assert AU.canonical_json({"currency": "EUR", "tokenized": 1, "version": 3,
                              "amount_minor_per_hour": 1, "rate_kind": "tracked",
                              "effective_from": "x", "scope_id": "y",
                              "started_at": "z", "ended_at": "w"}, "after")


def test_parse_scope():
    assert AU.parse_scope("s", None) == ("project", "s")
    assert AU.parse_scope(None, "c") == ("client", "c")
    for both in (("s", "c"), (None, None)):
        with pytest.raises(InvalidInput):
            AU.parse_scope(*both)


# --------------------------------------------------------------------------- #
# DynamoDB keys (pure)
# --------------------------------------------------------------------------- #
def test_audit_keys_shape_order_and_guards():
    ent, e1 = _uid(), _uid()
    sk = K.audit_sk("rate", ent, T0, e1)
    assert sk == f"AUDIT#rate#{ent}#2026-11-19T09:00:00.000000Z#{e1}"
    assert sk.startswith(K.audit_entity_prefix("rate", ent))
    assert sk.startswith(K.audit_prefix())
    # Chronological, then by entry id -- the Postgres ORDER BY (at, public_id).
    times = [T0 + timedelta(microseconds=m) for m in (0, 1, 999_999, 1_000_000)]
    sks = [K.audit_sk("rate", ent, t, e1) for t in times]
    assert sks == sorted(sks)
    a, b = sorted([_uid(), _uid()])
    assert K.audit_sk("rate", ent, T0, a) < K.audit_sk("rate", ent, T0, b)
    # One entity's prefix never matches another entity's or type's items.
    other = _uid()
    assert not K.audit_sk("rate", other, T0, e1).startswith(
        K.audit_entity_prefix("rate", ent))
    assert not K.audit_sk("time_entry", ent, T0, e1).startswith(
        K.audit_entity_prefix("rate", ent))
    for bad in ("x#y", ent.upper(), "", "nope"):
        with pytest.raises(ValueError):
            K.audit_entity_prefix("rate", bad)
        with pytest.raises(ValueError):
            K.audit_sk("rate", ent, T0, bad)
    with pytest.raises(ValueError):
        K.audit_entity_prefix("rate#x", ent)
    with pytest.raises(ValueError):
        K.audit_sk("rate", ent, datetime(2026, 1, 1), e1)


def test_audit_keys_disjoint_from_existing_key_families():
    tid, eid = _uid(), _uid()
    others = [K.project_sk(), K.agent_sk("a"), K.epic_sk("E"), K.member_sk("s"),
              K.task_sk(tid), K.jira_config_sk(), K.counter_sk("n"),
              K.reservation_sk("n", 1), K.lock_sk("r"),
              K.status_interval_sk(T0, tid, 1), K.project_client_sk(eid),
              K.time_entry_sk(eid), K.task_running_sk(tid),
              K.event_sk("t", "u"), K.decision_sk("t", "u"), K.chain_run_sk(tid),
              K.idempotency_sk("e", "k"), K.change_sk(1), K.client_sk(),
              K.timer_sk(), K.project_folders_sk()]
    families = {sk.split("#")[0] for sk in others}
    mine = K.audit_sk("rate", eid, T0, tid)
    assert "AUDIT" not in families
    for fam in families:
        assert not mine.startswith(fam + "#") and not fam.startswith("AUDIT")
        assert not mine.startswith(fam) or fam == ""


def test_dto_and_protocol_declared():
    assert set(AuditEntryDTO.__dataclass_fields__) == {
        "public_id", "project", "client_id", "entity_type", "entity_id", "action",
        "actor_sub", "before", "after", "at"}
    assert hasattr(StorageBackend, "list_audit_entries")
    # No public append, update or delete: the only writes are the in-transaction
    # adapter helpers.
    public = {n for n in dir(StorageBackend) if "audit" in n and not n.startswith("_")}
    assert public == {"list_audit_entries"}


# --------------------------------------------------------------------------- #
# Cross-backend: the audited write, as BILLING-2 will do it
# --------------------------------------------------------------------------- #
def _dyn(app):
    return app._backend == "dynamodb"


def _audited_project_change(app, slug, entries, *, fail=False):
    """Change the project's description AND write ``entries``, in ONE transaction.
    ``fail=True`` makes the transaction fail AFTER the entries were added, the
    way a lost guard on the audited change would. Returns the description set."""
    desc = f"d-{uuid.uuid4().hex[:6]}"
    with app.app_context():
        if _dyn(app):
            from boto3.dynamodb.types import TypeSerializer
            ser = TypeSerializer().serialize
            st = app.storage
            pid = st._get(K.pk(slug), K.project_sk(), consistent=True)["public_id"]
            change = {"Update": {
                "TableName": st.table_name,
                "Key": {"PK": ser(K.pk(slug)), "SK": ser(K.project_sk())},
                "UpdateExpression": "SET description = :d",
                "ConditionExpression": "public_id = :p",
                "ExpressionAttributeValues": {":d": ser(desc),
                                              ":p": ser("no-such-id" if fail else pid)}}}
            st._transact_raw([change] + [st._audit_put(e, slug=slug, project_public_id=pid)
                                         for e in entries])
            return desc
        from app.extensions import db
        from app.models import Project
        st = app.storage
        p = db.session.execute(sa.select(Project).where(Project.slug == slug)).scalar_one()
        p.description = desc
        for e in entries:
            st._audit_add(e, project_id=p.id)
        db.session.flush()
        if fail:
            db.session.rollback()
            raise Conflict("simulated lost guard")
        db.session.commit()
        return desc


def _audited_client_change(app, client_pubid, entries):
    with app.app_context():
        st = app.storage
        if _dyn(app):
            st._transact_raw([st._audit_put(e, client_id=client_pubid) for e in entries])
            return
        from app.extensions import db
        cid = st._client_row(client_pubid).id
        for e in entries:
            st._audit_add(e, client_id=cid)
        db.session.commit()


def _expected(e, *, project=None, client_id=None):
    import json
    return AuditEntryDTO(
        public_id=e.public_id, project=project, client_id=client_id,
        entity_type=e.entity_type, entity_id=e.entity_id, action=e.action,
        actor_sub=e.actor_sub,
        before=json.loads(e.before_json) if e.before_json else None,
        after=json.loads(e.after_json) if e.after_json else None, at=e.at)


def _list(app, **kw):
    with app.app_context():
        return app.storage.list_audit_entries(**kw)


def test_entry_commits_with_the_change_and_reads_back_identically(app, project):
    ent = _uid()
    e1 = _entry("create", entity_id=ent, at=T0)
    e2 = _entry("update", entity_id=ent, at=T0 + timedelta(minutes=5),
                before={"amount_minor_per_hour": 0, "nested": {"k": [1, "two", None]}},
                after={"amount_minor_per_hour": 9_007_199_254_740_993, "s": "ünï"})
    e3 = _entry("delete", entity_id=ent, at=T0 + timedelta(minutes=5))  # same instant
    noise = _entry("create", at=T0)                  # another entity, same project
    _audited_project_change(app, project, [e2, noise, e1])
    _audited_project_change(app, project, [e3])
    got = _list(app, project=project, entity_type="rate", entity_id=ent)
    tail = sorted([e2, e3], key=lambda e: e.public_id)
    assert got == [_expected(e, project=project) for e in [e1, *tail]]
    upd = next(g for g in got if g.public_id == e2.public_id)
    # Integers past 2**53 and non-ASCII text survive exactly (no float, no Decimal).
    assert upd.after == {"amount_minor_per_hour": 9_007_199_254_740_993, "s": "ünï"}
    assert type(upd.after["amount_minor_per_hour"]) is int
    assert upd.before == {"amount_minor_per_hour": 0, "nested": {"k": [1, "two", None]}}
    # The same entity id under another TYPE is a different history.
    assert _list(app, project=project, entity_type="time_entry", entity_id=ent) == []


def test_failed_change_leaves_no_entry(app, project):
    ent = _uid()
    with app.app_context():
        before = app.storage.get_project(project).description
    with pytest.raises(Conflict):
        _audited_project_change(app, project, [_entry(entity_id=ent)], fail=True)
    assert _list(app, project=project, entity_type="rate", entity_id=ent) == []
    with app.app_context():
        assert app.storage.get_project(project).description == before
    # ...and the same change, not failing, commits both.
    desc = _audited_project_change(app, project, [_entry(entity_id=ent)])
    assert len(_list(app, project=project, entity_type="rate", entity_id=ent)) == 1
    with app.app_context():
        assert app.storage.get_project(project).description == desc


def test_an_entry_is_never_overwritten(app, project):
    """The same entry id written twice: the second write fails as a whole, and
    the first entry is unchanged (DynamoDB: ``attribute_not_exists``; Postgres:
    the UNIQUE public_id)."""
    ent = _uid()
    e = _entry(entity_id=ent, at=T0)
    _audited_project_change(app, project, [e])
    with app.app_context():
        desc = app.storage.get_project(project).description
    clash = AU.AuditEntry(**{**e.__dict__, "after_json": '{"tampered":1}'})
    with pytest.raises((Conflict, sa.exc.IntegrityError)):
        _audited_project_change(app, project, [clash])
    if not _dyn(app):
        from app.extensions import db
        with app.app_context():
            db.session.rollback()
    # ...and the change bundled with the failed entry did not commit either.
    with app.app_context():
        assert app.storage.get_project(project).description == desc
    assert _list(app, project=project, entity_type="rate", entity_id=ent) == [
        _expected(e, project=project)]


def test_client_scope_is_separate_from_project_scope(app, project):
    with app.app_context():
        c = app.storage.create_client({"name": "Acme", "currency": "EUR"})
    ent = _uid()
    pe, ce = _entry(entity_id=ent, at=T0), _entry(entity_id=ent, at=T0)
    _audited_project_change(app, project, [pe])
    _audited_client_change(app, c.public_id, [ce])
    assert _list(app, client_id=c.public_id, entity_type="rate", entity_id=ent) == [
        _expected(ce, client_id=c.public_id)]
    assert _list(app, project=project, entity_type="rate", entity_id=ent) == [
        _expected(pe, project=project)]


def test_read_errors_are_identical(app, project):
    ent = _uid()
    with pytest.raises(NotFound):
        _list(app, project="no-such-project", entity_type="rate", entity_id=ent)
    for cid in (_uid(), "not-a-uuid"):
        with pytest.raises(NotFound):
            _list(app, client_id=cid, entity_type="rate", entity_id=ent)
    with pytest.raises(InvalidInput):
        _list(app, project=project, client_id=_uid(), entity_type="rate", entity_id=ent)
    with pytest.raises(InvalidInput):
        _list(app, entity_type="rate", entity_id=ent)
    with pytest.raises(InvalidInput):
        _list(app, project=project, entity_type="task", entity_id=ent)
    for bad in ("x", ent.upper(), "x#AUDIT#y", None):
        assert _list(app, project=project, entity_type="rate", entity_id=bad) == []


def test_helper_refuses_ambiguous_scope(app, project):
    e = _entry()
    with app.app_context():
        st = app.storage
        with pytest.raises(InvalidInput):
            if _dyn(app):
                st._audit_put(e)
            else:
                st._audit_add(e)
        with pytest.raises(InvalidInput):
            if _dyn(app):
                st._audit_put(e, slug=project, project_public_id="p", client_id=_uid())
            else:
                st._audit_add(e, project_id=1, client_id=1)
        if _dyn(app):
            with pytest.raises(InvalidInput):
                st._audit_put(e, slug=project)          # no META public_id


def test_project_delete_removes_entries_and_a_new_project_inherits_none(app, client,
                                                                         project):
    ent = _uid()
    _audited_project_change(app, project, [_entry(entity_id=ent)])
    with app.app_context():
        app.storage.delete_project(project, allow_audit_erasure=True)
    assert client.post("/api/v1/projects",
                       json={"slug": project, "name": "Again"}).status_code == 201
    assert _list(app, project=project, entity_type="rate", entity_id=ent) == []


def test_project_delete_with_entries_is_refused_unless_allowed(app, client, project):
    """c3cd9384: without ``allow_audit_erasure`` a project that has audit
    entries is NOT deleted, on both backends: NotPermitted, and the project,
    its tasks and its entries are all still there."""
    from app.storage.errors import NotPermitted
    ent = _uid()
    assert client.post(f"/api/v1/projects/{project}/tasks",
                       json={"title": "T"}).status_code == 201
    _audited_project_change(app, project, [_entry(entity_id=ent)])
    with app.app_context():
        with pytest.raises(NotPermitted) as exc:
            app.storage.delete_project(project)
        assert str(exc.value) == AU.AUDITED_PROJECT_DELETE_MSG
        assert app.storage.get_project(project).slug == project
    assert len(client.get(f"/api/v1/projects/{project}/tasks").get_json()) == 1
    assert len(_list(app, project=project, entity_type="rate", entity_id=ent)) == 1


def test_project_delete_without_entries_needs_no_permission(app, project):
    with app.app_context():
        app.storage.delete_project(project)
        from app.storage.errors import NotFound
        with pytest.raises(NotFound):
            app.storage.get_project(project)


def test_dynamo_audited_write_mid_delete_is_refused_and_the_delete_finishes(
        app, client, project, monkeypatch):
    """f59957e9: once the delete has marked META, an audited change cannot
    land: its transaction fails the META guard and is a 404, as on Postgres
    once the delete has committed. The delete then finishes, with no audit
    entry left behind. (Before the marker, c3cd9384 had to stop such a delete
    part-way with 403 because the entry did land.)"""
    if not _dyn(app):
        pytest.skip("DynamoDB-only: Postgres checks under the project row lock.")
    from app.storage.errors import NotFound
    assert client.post(f"/api/v1/projects/{project}/tasks",
                       json={"title": "T"}).status_code == 201
    st = app.storage
    real = st._has_children
    state = {"n": 0, "refused": 0}

    def query_then_audit(pk):
        out = real(pk)
        state["n"] += 1
        if state["n"] == 1:   # the first sweep, after the marker
            with pytest.raises(NotFound):
                _audited_project_change(app, project, [_entry()])
            state["refused"] += 1
        return out

    monkeypatch.setitem(vars(st), "_has_children", query_then_audit)
    with app.app_context():
        st.delete_project(project)
    monkeypatch.delitem(vars(st), "_has_children")
    assert state["refused"] == 1
    assert client.get(f"/api/v1/projects/{project}").status_code == 404
    resp = st.table.query(KeyConditionExpression=Key("PK").eq(K.pk(project)),
                          ConsistentRead=True)
    assert resp["Items"] == []


def test_dynamo_unguarded_entry_landing_mid_delete_stops_it_and_is_kept(
        app, client, project, monkeypatch):
    """c3cd9384, kept as defence in depth: an audit entry that reaches the
    partition anyway (written here straight to DynamoDB, past the META guard)
    after the delete's audit checks is never deleted: the audit group refuses
    (b55d1498 reads it page by page), still before the membership rank. The project (META), the
    members and the entry survive; the project stays marked, so it takes no
    writes until a caller allowed to erase audit entries finishes the delete."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only: Postgres checks under the project row lock.")
    from app.storage.errors import NotPermitted
    assert client.post(f"/api/v1/projects/{project}/tasks",
                       json={"title": "T"}).status_code == 201
    ent = _uid()
    st = app.storage
    real = st._has_children
    state = {"n": 0}

    def query_then_audit(pk):
        out = real(pk)
        state["n"] += 1
        if state["n"] == 1:   # the first sweep, after its audit check
            pid = st._get(K.pk(project), K.project_sk(), consistent=True)["public_id"]
            st._client.transact_write_items(TransactItems=[st._audit_put(
                _entry(entity_id=ent), slug=project, project_public_id=pid)])
        return out

    member = _uid()
    with app.app_context():
        st.add_member(project, member, None, "staff", billing=True)
    monkeypatch.setitem(vars(st), "_has_children", query_then_audit)
    with app.app_context(), pytest.raises(NotPermitted):
        st.delete_project(project)
    monkeypatch.delitem(vars(st), "_has_children")
    with app.app_context():
        assert st.get_project(project).slug == project
        # reliability P2-2: the audit group refuses before the membership
        # rank (b55d1498), with the members intact, so a billing member can
        # still finish it. The rank-4 re-check stays as defence in depth.
        assert st.get_membership(project, member) is not None
    assert len(_list(app, project=project, entity_type="rate", entity_id=ent)) == 1
    assert client.post(f"/api/v1/projects/{project}/tasks",
                       json={"title": "after"}).status_code == 404
    with app.app_context():
        st.delete_project(project, allow_audit_erasure=True)
    assert client.get(f"/api/v1/projects/{project}").status_code == 404


def test_dynamo_members_are_deleted_in_their_own_last_rank(app):
    """reliability P2-3: no delete chunk mixes audit entries and memberships."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    from app.storage.dynamo import _delete_project_rank
    audit = K.audit_sk("rate", _uid(), T0, _uid())
    others = [K.task_sk(_uid()), K.time_entry_sk(_uid()), audit, K.epic_sk("E")]
    assert all(_delete_project_rank(K.member_sk("s")) > _delete_project_rank(o)
               for o in others)


def test_postgres_delete_lock_errors_are_a_retry_safe_503(app, client, project, monkeypatch):
    """reliability P2-1: a deadlock or lock timeout in the delete rolls back
    and answers 503 (the documented repeat-the-DELETE code), never a 500."""
    if _dyn(app):
        pytest.skip("Postgres-only.")
    import sqlalchemy as sa
    from sqlalchemy.exc import OperationalError

    from app.extensions import db
    from app.storage.errors import BackendUnavailable

    class _Orig(Exception):
        sqlstate = "40P01"

    assert client.post(f"/api/v1/projects/{project}/epics",
                       json={"key": "E", "title": "E"}).status_code in (200, 201)
    assert client.post(f"/api/v1/projects/{project}/tasks",
                       json={"title": "T", "epic_key": "E"}).status_code == 201
    real = db.session.execute

    def boom(stmt, *a, **kw):
        if "FOR UPDATE" in str(stmt):
            raise OperationalError("x", {}, _Orig())
        return real(stmt, *a, **kw)

    with app.app_context():
        monkeypatch.setattr(db.session, "execute", boom)
        with pytest.raises(BackendUnavailable):
            app.storage.delete_project(project)
        monkeypatch.undo()
        assert app.storage.get_project(project).slug == project
    # the flushed child deletes were rolled back too (data-reviewer P2-B)
    assert len(client.get(f"/api/v1/projects/{project}/tasks").get_json()) == 1
    assert client.get(f"/api/v1/projects/{project}/epics/E").status_code == 200


def test_postgres_audit_insert_racing_the_delete_is_never_lost(app, client, project):
    """c3cd9384: the delete holds the project row FOR UPDATE before it checks
    for entries; an audited write that commits first is seen and refuses the
    delete; one that starts after waits on the lock and then fails its FK."""
    if _dyn(app):
        pytest.skip("Postgres-only: DynamoDB is covered by the mid-delete test.")
    import threading

    import sqlalchemy as sa

    from app.extensions import db
    from app.models import Project
    from app.storage.errors import NotPermitted
    ent = _uid()
    started, result = threading.Event(), {}

    def audited_write_holding_the_fk_lock():
        with app.app_context():
            pid = db.session.execute(
                sa.select(Project.id).where(Project.slug == project)).scalar_one()
            app.storage._audit_add(_entry(entity_id=ent), project_id=pid)
            db.session.flush()           # FK check: KEY SHARE on the project row
            started.set()
            from tests.test_member_removal_timer import _hold_until_a_lock_waiter
            result["waited"] = _hold_until_a_lock_waiter()
            db.session.commit()

    t = threading.Thread(target=audited_write_holding_the_fk_lock)
    t.start()
    assert started.wait(10)
    with app.app_context():
        with pytest.raises(NotPermitted):
            app.storage.delete_project(project)
    t.join(10)
    assert result.get("waited") is True
    assert len(_list(app, project=project, entity_type="rate", entity_id=ent)) == 1


def test_dynamo_reader_drops_an_entry_stranded_by_a_partial_delete(app, project):
    if not _dyn(app):
        pytest.skip("DynamoDB-only: Postgres deletes by CASCADE, atomically.")
    ent = _uid()
    e = _entry(entity_id=ent)
    with app.app_context():
        st = app.storage
        st._transact_raw([st._audit_put(e, slug=project,
                                        project_public_id=_uid())])  # an older META
    assert _list(app, project=project, entity_type="rate", entity_id=ent) == []


def test_dynamo_delete_removes_audit_after_the_data_it_describes(app, client, project):
    """data-reviewer P2-2: a delete that stops part-way never leaves audited
    data (tasks, time entries, rates) without its history."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only: Postgres deletes in one transaction.")
    from app.storage.dynamo import _delete_project_rank
    tid, eid = _uid(), _uid()
    audit = K.audit_sk("rate", eid, T0, tid)
    for data in (K.task_sk(tid), K.time_entry_sk(eid), K.task_running_sk(tid),
                 K.status_interval_sk(T0, tid, 1), K.epic_sk("E")):
        assert _delete_project_rank(data) < _delete_project_rank(audit), data
    assert client.post(f"/api/v1/projects/{project}/tasks",
                       json={"title": "T"}).status_code == 201
    _audited_project_change(app, project, [_entry()])
    dclient = app.storage.table.meta.client
    sent = []
    orig = dclient.batch_write_item

    def batch(**kw):
        sent.extend(r["DeleteRequest"]["Key"]["SK"]
                    for reqs in kw["RequestItems"].values() for r in reqs)
        return orig(**kw)

    import unittest.mock as um
    with um.patch.object(dclient, "batch_write_item", batch), app.app_context():
        app.storage.delete_project(project, allow_audit_erasure=True)
    first_audit = min(i for i, sk in enumerate(sent) if sk.startswith("AUDIT#"))
    assert all(i < first_audit for i, sk in enumerate(sent) if sk.startswith("TASK#"))


# --------------------------------------------------------------------------- #
# Postgres only: append-only trigger, CHECKs, migration
# --------------------------------------------------------------------------- #
def _pg_ids(app, slug):
    from app.extensions import db
    return db.session.execute(sa.text("SELECT id FROM projects WHERE slug = :s"),
                              {"s": slug}).scalar_one()


@pytest.mark.postgres_only
def test_postgres_rows_cannot_be_updated_or_deleted(app, project):
    from app.extensions import db
    ent = _uid()
    _audited_project_change(app, project, [_entry(entity_id=ent)])
    with app.app_context():
        for stmt in ("UPDATE audit_log SET actor_sub = 'x' WHERE entity_id = :e",
                     "UPDATE audit_log SET after = CAST(:j AS jsonb) WHERE entity_id = :e",
                     "DELETE FROM audit_log WHERE entity_id = :e"):
            with pytest.raises(sa.exc.DBAPIError, match="append-only"):
                db.session.execute(sa.text(stmt), {"e": ent, "j": '{"a":1}'})
            db.session.rollback()
        # The ORM path hits the same trigger.
        from app.models import AuditLog
        row = db.session.execute(sa.select(AuditLog)).scalar_one()
        row.actor_sub = "y"
        with pytest.raises(sa.exc.DBAPIError, match="append-only"):
            db.session.commit()
        db.session.rollback()
        assert db.session.execute(sa.text(
            "SELECT count(*) FROM audit_log")).scalar_one() == 1
        # A DELETE from inside some OTHER trigger (depth 2) is still refused
        # while the project exists: the exemption is the project cascade only.
        db.session.execute(sa.text("CREATE TEMP TABLE tmp_audit_poke (x int)"))
        db.session.execute(sa.text(
            "CREATE FUNCTION pg_temp.tmp_audit_del() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN DELETE FROM audit_log; RETURN NEW; END; $$"))
        db.session.execute(sa.text(
            "CREATE TRIGGER tmp_audit_del AFTER INSERT ON tmp_audit_poke FOR EACH ROW "
            "EXECUTE FUNCTION pg_temp.tmp_audit_del()"))
        with pytest.raises(sa.exc.DBAPIError, match="append-only"):
            db.session.execute(sa.text("INSERT INTO tmp_audit_poke VALUES (1)"))
        db.session.rollback()
        # ...even with an empty TEMP ``projects`` shadowing the real one (the
        # function pins search_path and schema-qualifies the table).
        db.session.execute(sa.text("CREATE TEMP TABLE projects (id int)"))
        db.session.execute(sa.text("CREATE TEMP TABLE tmp_audit_poke (x int)"))
        db.session.execute(sa.text(
            "CREATE FUNCTION pg_temp.tmp_audit_del() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN DELETE FROM public.audit_log; RETURN NEW; END; $$"))
        db.session.execute(sa.text(
            "CREATE TRIGGER tmp_audit_del AFTER INSERT ON tmp_audit_poke FOR EACH ROW "
            "EXECUTE FUNCTION pg_temp.tmp_audit_del()"))
        with pytest.raises(sa.exc.DBAPIError, match="append-only"):
            db.session.execute(sa.text("INSERT INTO tmp_audit_poke VALUES (1)"))
        db.session.rollback()
        # Deleting the PROJECT cascades through the trigger.
        db.session.execute(sa.text("DELETE FROM projects WHERE slug = :s"), {"s": project})
        db.session.commit()
        assert db.session.execute(sa.text(
            "SELECT count(*) FROM audit_log")).scalar_one() == 0


@pytest.mark.postgres_only
def test_postgres_checks(app, project):
    from app.extensions import db
    with app.app_context():
        pid = _pg_ids(app, project)
        cid = db.session.execute(sa.text(
            "INSERT INTO clients (public_id, name, currency, created_at, updated_at) "
            "VALUES (:u, 'C', 'EUR', now(), now()) RETURNING id"), {"u": _uid()}).scalar_one()
        db.session.commit()
        ok = dict(p=pid, c=None, t="rate", a="create", s=ACTOR, b=None, f='{"a":1}')
        bad = [dict(ok, c=cid), dict(ok, p=None), dict(ok, t="task"), dict(ok, a="erase"),
               dict(ok, b='{"a":1}'), dict(ok, a="update"), dict(ok, a="delete"),
               dict(ok, f='[1]'), dict(ok, s=""), dict(ok, s="a#b")]
        sql = sa.text("INSERT INTO audit_log (public_id, project_id, client_id, entity_type, "
                      "entity_id, action, actor_sub, before, after, at) VALUES "
                      "(:u, :p, :c, :t, :e, :a, :s, CAST(:b AS jsonb), CAST(:f AS jsonb), now())")
        for row in bad:
            with pytest.raises(sa.exc.IntegrityError):
                db.session.execute(sql, dict(row, u=_uid(), e=_uid()))
            db.session.rollback()
        for bad_entity in ("x", _uid().upper(), "x#AUDIT#y", ""):
            with pytest.raises(sa.exc.IntegrityError):
                db.session.execute(sql, dict(ok, u=_uid(), e=bad_entity))
            db.session.rollback()
        db.session.execute(sql, dict(ok, u=_uid(), e=_uid()))
        db.session.execute(sql, dict(ok, p=None, c=cid, u=_uid(), e=_uid()))
        db.session.commit()
        # A client with audit history cannot be hard-deleted (clients never are).
        with pytest.raises(sa.exc.IntegrityError):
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
        cfg = Config()   # no ini: fileConfig would disable the app loggers
        cfg.set_main_option("script_location", os.path.join(root, "migrations"))
        script = ScriptDirectory.from_config(cfg)
        assert len(script.get_heads()) == 1
        below = script.get_revision("l6auditlog").down_revision
        assert below == "k5timeentries"

        command.upgrade(cfg, "head")
        eng = sa.create_engine(url)
        assert "audit_log" in sa.inspect(eng).get_table_names()
        with eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), db.metadata)
        assert [d for d in diffs if "audit_log" in repr(d)] == []

        # compare_metadata ignores CHECKs, FK actions and triggers: compare directly.
        q = sa.text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'audit_log'::regclass")
        iq = sa.text("SELECT indexname, indexdef FROM pg_indexes "
                     "WHERE tablename = 'audit_log'")
        tq = sa.text("SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger "
                     "WHERE tgrelid = 'audit_log'::regclass AND NOT tgisinternal")
        # The whole definition, so the SET search_path clause (proconfig) and the
        # LANGUAGE are compared too, not only the body (data-reviewer P3).
        fq = sa.text("SELECT pg_get_functiondef(oid) FROM pg_proc "
                     "WHERE proname = 'audit_log_append_only'")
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
        assert m_trg == f_trg and set(m_trg) == {"trg_audit_log_append_only"}
        assert m_fn == f_fn
        assert "SET search_path TO 'pg_catalog', 'public', 'pg_temp'" in m_fn
        assert any("ON DELETE CASCADE" in d and "projects" in d for d in migrated.values())
        assert any("ON DELETE RESTRICT" in d and "clients" in d for d in migrated.values())

        command.downgrade(cfg, below)
        assert "audit_log" not in sa.inspect(eng).get_table_names()
        with eng.connect() as conn:
            assert conn.execute(fq).first() is None
        command.upgrade(cfg, "head")
        assert "audit_log" in sa.inspect(eng).get_table_names()
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _race_audit_past_precheck(app, monkeypatch):
    """The audit pre-check answers "none" once, as if the entry committed just
    after it and before the marker."""
    st = app.storage
    real = st._has_audit_entries
    state = {"n": 0}

    def once(pk):
        state["n"] += 1
        return False if state["n"] == 1 else real(pk)
    monkeypatch.setitem(vars(st), "_has_audit_entries", once)


def test_refused_delete_leaves_the_project_writable(app, client, project, monkeypatch):
    """f59957e9 (reliability R1), parity: a refused delete changes nothing on
    Postgres, so on DynamoDB a delete refused before deleting anything takes
    its marker back and the project takes writes again."""
    from app.storage.errors import NotPermitted
    _audited_project_change(app, project, [_entry()])
    if _dyn(app):
        _race_audit_past_precheck(app, monkeypatch)
    with app.app_context(), pytest.raises(NotPermitted):
        app.storage.delete_project(project)
    monkeypatch.undo()
    assert client.post(f"/api/v1/projects/{project}/tasks",
                       json={"title": "after"}).status_code == 201
    if _dyn(app):
        from app.storage.dynamo import _DELETING_ATTR
        meta = app.storage._get(K.pk(project), K.project_sk(), consistent=True)
        assert _DELETING_ATTR not in meta


def test_dynamo_failed_take_back_is_a_503_and_the_next_refusal_repairs_it(
        app, client, project, monkeypatch):
    """reliability R1: if taking the marker back fails, the answer is a 503
    (repeat), never a 403 that leaves the project write-frozen; the repeated,
    still refused DELETE then takes it back."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    import app.storage.dynamo as dyn
    from botocore.exceptions import ClientError
    from app.storage.errors import BackendUnavailable, NotPermitted
    _audited_project_change(app, project, [_entry()])
    _race_audit_past_precheck(app, monkeypatch)
    real = dyn._retry_txn_conflict

    def fail_remove(call, **kw):
        if kw.get("UpdateExpression", "").startswith("REMOVE"):
            raise ClientError({"Error": {"Code": "InternalServerError",
                                         "Message": "injected"}}, "UpdateItem")
        return real(call, **kw)
    monkeypatch.setattr(dyn, "_retry_txn_conflict", fail_remove)
    with app.app_context(), pytest.raises(BackendUnavailable):
        app.storage.delete_project(project)
    monkeypatch.undo()
    assert client.post(f"/api/v1/projects/{project}/tasks",
                       json={"title": "x"}).status_code == 404  # still marked
    with app.app_context(), pytest.raises(NotPermitted):
        app.storage.delete_project(project)
    assert client.post(f"/api/v1/projects/{project}/tasks",
                       json={"title": "x"}).status_code == 201


def test_dynamo_refusal_never_takes_back_a_marker_a_delete_has_begun_under(
        app, client, project):
    """reliability R3: once any delete has begun deleting under the marker, a
    refused delete leaves it, so a part-deleted project never becomes writable."""
    if not _dyn(app):
        pytest.skip("DynamoDB-only.")
    import app.storage.dynamo as dyn
    st = app.storage
    with app.app_context():
        pid = st._get(K.pk(project), K.project_sk(), consistent=True)["public_id"]
        st._mark_project_deleting(project, pid, "tok", "p")
        assert st._begin_deleting(project, pid, "p") == "marked"
        st._unmark_project_deleting(project, "p")
        meta = st._get(K.pk(project), K.project_sk(), consistent=True)
    assert meta[dyn._DELETING_ATTR] == "tok"
