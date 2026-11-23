"""76f47ac6 + 28988752 + 77281f44: ``scripts/copy_backend.py`` copies the audit
log, rates (with their audit entries) and project memberships (role, billing,
name), in both directions, on both backends.

Same shape as ``test_copy_backend_clients``: the session backend and a fresh
DynamoDB table, each as source and as destination. Pins: rates and audit
entries keep their ``public_id``/``at``/``created_at``; project, epic and task
rates are re-pointed at the dest's ids (copy mints new ones), so the dest's
resolution prices the same work; client-scope rates and entries land under the
client; a time entry's audit entry is copied too; a re-run copies nothing new;
a failed rate counts in the exit code without echoing its amount.
"""
from __future__ import annotations

import uuid

import pytest

from app.storage import audit as AU
from app.storage import keys as K
from tests.test_copy_backend_clients import _copy, _ctx, copy_backend, fresh_ddb  # noqa: F401

SLUG = "demo"
ACTOR = str(uuid.uuid4())
TE_ID = str(uuid.uuid4())


def _te_entry(st):
    """A time entry's audit entry, written as the adapters write one."""
    entry = AU.new_entry(actor_sub=ACTOR, entity_type="time_entry", entity_id=TE_ID,
                         action="create", after={"seconds": 60}, at=AU.now())
    if type(st).__name__ == "PostgresBackend":
        from app.extensions import db
        st._audit_add(entry, project_id=st._project(SLUG).id)
        db.session.commit()
    else:
        from app.storage.dynamo import _ser
        pid = st.get_project(SLUG).public_id
        st._transact_raw([{"ConditionCheck": {
            "TableName": st.table_name,
            "Key": {"PK": _ser.serialize(K.pk(SLUG)), "SK": _ser.serialize(K.project_sk())},
            "ConditionExpression": "attribute_exists(PK)"}},
            st._audit_put(entry, slug=SLUG, project_public_id=pid)])
    return entry.public_id


def _seed(st) -> dict:
    st.create_project({"slug": SLUG, "name": "Demo"})
    a = st.create_client({"name": "A", "currency": "GBP"}).public_id
    st.attach_client(SLUG, a)
    st.update_project(SLUG, {"client_id": a})
    e = st.create_epic(SLUG, {"key": "E", "title": "E"})
    t1 = st.create_task(SLUG, {"key": "T-1", "title": "T1", "epic_key": "E"})
    kl = st.create_task(SLUG, {"title": "keyless"})
    pid = st.get_project(SLUG).public_id
    for scope_type, scope_id, amount in (("project", pid, 9500), ("epic", e.public_id, 10000),
                                         ("task", t1.public_id, 12000),
                                         ("task", kl.public_id, 11000)):
        st.create_rate({"scope_type": scope_type, "scope_id": scope_id,
                        "rate_kind": "tracked", "amount_minor_per_hour": amount,
                        "currency": "GBP"}, actor_sub=ACTOR, slug=SLUG)
    st.create_rate({"scope_type": "client", "scope_id": a, "rate_kind": "tracked",
                    "amount_minor_per_hour": 8000, "currency": "GBP"}, actor_sub=ACTOR)
    st.add_member(SLUG, "sub-manager", "Ana", "manager", False)
    st.add_member(SLUG, "sub-staff", "Sam", "staff", True)
    st.add_member(SLUG, "sub-reader", None, "reader", False)
    return {"a": a, "te": _te_entry(st)}


def _label(st, r):
    """A rate's scope as a backend-independent label."""
    if r.scope_type in ("project", "client"):
        return r.scope_type
    if r.scope_type == "epic":
        return next(e.key for e in st.list_epics(SLUG) if e.public_id == r.scope_id)
    return st.get_task(SLUG, r.scope_id).title


def _snap(st, a) -> dict:
    rates = st.list_rates(project=SLUG) + st.list_rates(client_id=a)

    def audit(r):
        scope = {"client_id": a} if r.scope_type == "client" else {"project": SLUG}
        return [(x.public_id, x.action, x.actor_sub, x.after, x.at.isoformat())
                for x in st.list_audit_entries(entity_type="rate", entity_id=r.public_id,
                                               **scope)]

    return {
        "rates": sorted((r.public_id, _label(st, r), r.rate_kind, r.amount_minor_per_hour,
                         r.currency, r.effective_from.isoformat(), r.created_by_sub,
                         r.created_at.isoformat(), len(audit(r))) for r in rates),
        "audit": sorted(x for r in rates for x in audit(r)),
        "te": [(x.public_id, x.after) for x in st.list_audit_entries(
            project=SLUG, entity_type="time_entry", entity_id=TE_ID)],
        "members": sorted((m.principal_sub, m.principal_name, m.role, bool(m.billing))
                          for m in st.list_members(SLUG)),
    }


def _strip_ids(snap):
    """Audit snapshots keep the SOURCE's scope ids (history as recorded)."""
    return {**snap, "audit": [x[:3] + (x[4],) for x in snap["audit"]]}


@pytest.mark.parametrize("direction", ["from_app", "into_app"])
def test_rates_audit_and_memberships_round_trip(app, fresh_ddb, direction):
    app_impl = app.storage
    src, dest = (app_impl, fresh_ddb) if direction == "from_app" else (fresh_ddb, app_impl)
    kind = {id(app_impl): app._backend, id(fresh_ddb): "dynamodb"}
    with _ctx(app, src):
        ids = _seed(src)
        want = _snap(src, ids["a"])
    with _ctx(app, app_impl):
        report = _copy(src, dest, kind[id(src)], kind[id(dest)])
    assert {e: s.failed for e, s in report.stats.items() if s.failed} == {}, report.render()
    assert (report.stats["rates"].copied, report.stats["audit_entries"].copied,
            report.stats["memberships"].copied) == (5, 6, 3), report.render()
    with _ctx(app, dest):
        got = _snap(dest, ids["a"])
        assert _strip_ids(got) == _strip_ids(want)
        assert got["audit"] == want["audit"]  # snapshots copied as recorded
        # Re-pointed: the dest prices T-1 with T-1's own rate, the keyless
        # task with its own, E's other task falls back to E, then the project.
        t1 = dest.get_task(SLUG, "T-1").public_id
        e = next(x.public_id for x in dest.list_epics(SLUG) if x.key == "E")
        r = dest.resolve_rate(SLUG, rate_kind="tracked", at=AU.now(), task_id=t1,
                              epic_id=e, client_id=ids["a"])
        assert r.amount_minor_per_hour == 12000
        r = dest.resolve_rate(SLUG, rate_kind="tracked", at=AU.now(),
                              task_id=str(uuid.uuid4()), epic_id=e)
        assert r.amount_minor_per_hour == 10000
    with _ctx(app, app_impl):
        again = _copy(src, dest, kind[id(src)], kind[id(dest)])
    assert {e: s.failed for e, s in again.stats.items() if s.failed} == {}, again.render()
    for entity in ("rates", "audit_entries", "memberships"):
        assert again.stats[entity].copied == 0, (entity, again.render())
    with _ctx(app, dest):
        assert _snap(dest, ids["a"])["rates"] == got["rates"]


def test_a_failed_rate_fails_the_run_without_echoing_money(app, fresh_ddb, monkeypatch):
    with _ctx(app, app.storage):
        _seed(app.storage)

    def boom(*a, **kw):
        raise ValueError("amount_minor_per_hour 12000 GBP refused")

    monkeypatch.setattr(copy_backend, "_write_rate", boom)
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["rates"].failed == 5
    assert report.stats["audit_entries"].failed == 5  # each rate's own entry
    text = report.render()
    for amount in ("12000", "9500", "8000", "GBP refused"):
        assert amount not in text


def test_dry_run_counts_rates_and_entries_and_writes_nothing(app, fresh_ddb):
    with _ctx(app, app.storage):
        _seed(app.storage)
        report = copy_backend.Report(dry_run=True)
        copier = copy_backend.Copier(
            copy_backend.Backend(role="source", kind=app._backend, impl=app.storage),
            copy_backend.Backend(role="dest", kind="dynamodb", impl=fresh_ddb), report)
        copier.copy_project_all(SLUG)
    assert (report.stats["rates"].would, report.stats["audit_entries"].would,
            report.stats["memberships"].would) == (5, 6, 3)
    assert fresh_ddb.list_projects() == []


# --------------------------------------------------------------------------- #
# Gate round 1 (reviewer P1, security P2/P3)
# --------------------------------------------------------------------------- #
def test_a_rate_whose_task_failed_to_copy_fails_and_a_rerun_repairs(app, fresh_ddb,
                                                                    monkeypatch):
    """reviewer P1: a rate whose task (still on the source) did not reach the
    dest is failed, never written under the source's id; the re-run, once the
    task lands, copies it and the dest prices T-1 with T-1's own rate."""
    with _ctx(app, app.storage):
        _seed(app.storage)
    real = type(fresh_ddb).create_task

    def flaky(slug, data, **kw):
        if data.get("key") == "T-1":
            raise RuntimeError("simulated")
        return real(fresh_ddb, slug, data, **kw)

    monkeypatch.setitem(vars(fresh_ddb), "create_task", flaky)
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["rates"].failed == 1, report.render()
    monkeypatch.undo()
    with _ctx(app, app.storage):
        again = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert {e: s.failed for e, s in again.stats.items() if s.failed} == {}, again.render()
    t1 = fresh_ddb.get_task(SLUG, "T-1").public_id
    r = fresh_ddb.resolve_rate(SLUG, rate_kind="tracked", at=AU.now(), task_id=t1)
    assert r.amount_minor_per_hour == 12000


def test_an_existing_dest_rate_on_a_dead_scope_fails(app, fresh_ddb):
    """A dest rate already there but naming the source's task id (no such task
    on the dest) is failed on the re-run, never silently skipped."""
    with _ctx(app, app.storage):
        _seed(app.storage)
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
        src_t1 = app.storage.get_task(SLUG, "T-1").public_id
        rate = next(r for r in app.storage.list_rates(project=SLUG)
                    if r.scope_id == src_t1)
    # Simulate the pre-fix state: the dest copy of that rate names src_t1.
    fresh_ddb._raw.delete_item(Key={"PK": K.pk(SLUG), "SK": next(
        it["SK"] for it in fresh_ddb._raw.scan()["Items"]
        if it.get("type") == "rate" and it["public_id"] == rate.public_id)})
    copy_backend._write_rate(copy_backend.Backend("dest", "dynamodb", fresh_ddb),
                             rate, src_t1, [], slug=SLUG)
    with _ctx(app, app.storage):
        again = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert again.stats["rates"].failed == 1, again.render()
    assert report.stats["rates"].failed == 0


def test_a_member_that_differs_on_the_dest_is_never_overwritten(app, fresh_ddb):
    """security P2: billing / role grants already on the dest are neither raised
    nor lowered; the row fails, naming fields only."""
    with _ctx(app, app.storage):
        _seed(app.storage)
    fresh_ddb.create_project({"slug": SLUG, "name": "Demo"})
    fresh_ddb.add_member(SLUG, "sub-manager", "Ana", "reader", False)   # lower on dest
    fresh_ddb.add_member(SLUG, "sub-staff", "Sam", "staff", False)      # no billing on dest
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["memberships"].failed == 2, report.render()
    assert report.stats["memberships"].copied == 1
    text = report.render()
    assert "role" in text and "billing" in text and "manager" not in text
    m = {x.principal_sub: x for x in fresh_ddb.list_members(SLUG)}
    assert (m["sub-manager"].role, bool(m["sub-staff"].billing)) == ("reader", False)


def test_an_invalid_source_audit_row_fails_alone(app, fresh_ddb):
    """security P3: one bad source entry is a failed row, not a project abort."""
    if app._backend != "dynamodb":
        pytest.skip("a bad row can only be planted on DynamoDB (Postgres CHECKs)")
    with _ctx(app, app.storage):
        _seed(app.storage)
    pid = app.storage.get_project(SLUG).public_id
    app._dynamo_table.put_item(Item={
        "PK": K.pk(SLUG), "SK": "AUDIT#time_entry#" + str(uuid.uuid4()) + "#x",
        "type": "audit", "scope": "project", "project_public_id": pid,
        "public_id": str(uuid.uuid4()), "entity_type": "time_entry",
        "entity_id": str(uuid.uuid4()), "action": "create", "actor_sub": "not-a-uuid",
        "after": '{"seconds":1}', "at": "2026-11-21T00:00:00+00:00"})
    report = _copy(app.storage, fresh_ddb, "dynamodb", "dynamodb")
    assert report.stats["audit_entries"].failed == 1, report.render()
    assert report.stats["rates"].copied == 5


def test_malformed_or_undated_source_audit_rows_fail_alone(app, fresh_ddb):
    """security P3 on a2699d7: a malformed timestamp or JSON, or no ``at``, is a
    failed row (never re-stamped, never an abort), and a forged id is never
    printed."""
    if app._backend != "dynamodb":
        pytest.skip("bad rows can only be planted on DynamoDB")
    with _ctx(app, app.storage):
        _seed(app.storage)
    pid = app.storage.get_project(SLUG).public_id
    base = {"PK": K.pk(SLUG), "type": "audit", "scope": "project",
            "project_public_id": pid, "entity_type": "time_entry",
            "entity_id": str(uuid.uuid4()), "action": "create", "actor_sub": ACTOR,
            "after": '{"seconds":1}'}
    for i, extra in enumerate(({"at": "garbage"}, {"after": "{not json",
                                "at": "2026-11-21T00:00:00+00:00"}, {})):
        app._dynamo_table.put_item(Item={**base, "SK": f"AUDIT#time_entry#x#{i}",
                                         "public_id": "LEAK\x1b[31m" if i == 2 else
                                         str(uuid.uuid4()), **extra})
    report = _copy(app.storage, fresh_ddb, "dynamodb", "dynamodb")
    assert report.stats["audit_entries"].failed == 3, report.render()
    assert report.stats["rates"].copied == 5 and report.aborted == 0
    text = report.render()
    assert "garbage" not in text and "LEAK" not in text and "\x1b" not in text
