"""BILLING-4: report aggregation tuples at the storage layer, on BOTH backends
(the parametrised ``app`` fixture). Every expectation below is the SAME literal
on Postgres and DynamoDB, which is the parity check.

The contract is the "report tuples" block in ``app/storage/base.py``; the shared
rules are ``app/storage/report.py``. Money is BILLING-5's: these are seconds.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.extensions import db
from app.models import Client, Epic, Project, StatusInterval, Task, TaskStatus
from app.storage import keys as K
from app.storage import report as RP
from app.storage.dto import StatusIntervalDTO
from app.storage.errors import InvalidInput, NotFound, ReportTooLarge

SLUG = "demo"
UTC = timezone.utc
S1 = "11111111-1111-4111-8111-111111111111"
S2 = "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 6, 1, tzinfo=UTC)
END = datetime(2026, 6, 8, tzinfo=UTC)
NOW = datetime(2026, 6, 7, 23, 0, tzinfo=UTC)
DELETED = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def d(day, hour=0, minute=0, month=6):
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _report(app, **kw):
    kw.setdefault("start", START)
    kw.setdefault("end", END)
    kw.setdefault("now", NOW)
    return _call(app, "report_tuples", SLUG, **kw)


def _task(client, **extra) -> str:
    r = client.post(f"/api/v1/projects/{SLUG}/tasks", json={"title": "t", **extra})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


def _entry(app, task, sub, s, e):
    return _call(app, "create_time_entry", SLUG, task,
                 {"started_at": s, "ended_at": e}, principal_sub=sub)


def _interval(app, task, status, entered, left, *, epic=None, version=1):
    """A closed interval written raw, as the status transaction writes it."""
    iv = StatusIntervalDTO(task_pubid=task, epic_key=epic, status=TaskStatus(status),
                           entered_at=entered, left_at=left, to_status=None,
                           actor_sub=None, actor_label=None, source="patch",
                           task_version=version)
    with app.app_context():
        if app._backend == "postgres":
            pid = db.session.execute(sa.select(Project.id).where(
                Project.slug == SLUG)).scalar_one()
            db.session.add(StatusInterval(
                project_id=pid, task_public_id=task, epic_key=epic, status=iv.status,
                entered_at=entered, left_at=left, source="patch",
                task_version=version))
            db.session.commit()
        else:
            meta = app._dynamo_table.get_item(
                Key={"PK": K.pk(SLUG), "SK": "META"})["Item"]
            item = app.storage._interval_item(SLUG, meta["public_id"], iv)
            app._dynamo_table.put_item(Item={k: v for k, v in item.items()
                                             if v is not None})


def _set_clock(app, task, entered_at):
    """Move the task's open-interval start (its status is unchanged)."""
    with app.app_context():
        if app._backend == "postgres":
            db.session.execute(sa.update(Task).where(Task.public_id == task)
                               .values(status_entered_at=entered_at))
            db.session.commit()
        else:
            app._dynamo_table.update_item(
                Key={"PK": K.pk(SLUG), "SK": K.task_sk(task)},
                UpdateExpression="SET status_entered_at = :a",
                ExpressionAttributeValues={":a": K.interval_ts(entered_at)})


def _set_client(app, level, ident, client_id):
    """Set a raw client override (CLIENT-4 owns the write path)."""
    with app.app_context():
        if app._backend == "postgres":
            cid = db.session.execute(sa.select(Client.id).where(
                Client.public_id == client_id)).scalar_one()
            model, col = {"project": (Project, Project.slug),
                          "epic": (Epic, Epic.key),
                          "task": (Task, Task.public_id)}[level]
            db.session.execute(sa.update(model).where(col == ident)
                               .values(client_id=cid))
            db.session.commit()
        else:
            sk = {"project": "META", "epic": K.epic_sk(ident),
                  "task": K.task_sk(ident)}[level]
            app._dynamo_table.update_item(
                Key={"PK": K.pk(SLUG), "SK": sk},
                UpdateExpression="SET client_id = :c",
                ExpressionAttributeValues={":c": client_id})


def _client(app, name):
    c = _call(app, "create_client", {"name": name, "currency": "EUR"})
    _call(app, "attach_client", SLUG, c.public_id)
    return c.public_id


def _row(r):
    return (r.kind, r.task_pubid, r.epic_key, r.principal_sub, r.status,
            r.start, r.end, r.seconds, r.open,
            r.task_client_id, r.epic_client_id, r.project_client_id)


@pytest.fixture
def world(app, client, project):
    """Epic E1 (client c2), task A in E1, task B (client c3); project client c1."""
    r = client.post(f"/api/v1/projects/{SLUG}/epics", json={"key": "E1", "title": "e"})
    assert r.status_code == 201, r.get_json()
    a = _task(client, epic_key="E1")
    b = _task(client)
    c1, c2, c3 = _client(app, "One"), _client(app, "Two"), _client(app, "Three")
    _set_client(app, "project", SLUG, c1)
    _set_client(app, "epic", "E1", c2)
    _set_client(app, "task", b, c3)
    return {"a": a, "b": b, "c1": c1, "c2": c2, "c3": c3}


def test_tracked_tuples_are_clipped_and_attributed(app, world):
    a, b = world["a"], world["b"]
    c1, c2, c3 = world["c1"], world["c2"], world["c3"]
    _entry(app, a, S1, d(2, 9), d(2, 10))                     # inside
    _entry(app, a, S2, d(31, 23, month=5), d(1, 1))           # straddles start
    _entry(app, b, S1, d(7, 23, 30), d(8, 0, 30))             # straddles end
    _entry(app, b, S1, d(8, 0), d(8, 1))                      # starts AT end
    _entry(app, a, S1, d(20, 9, month=5), d(20, 10, month=5)) # before lookback
    _entry(app, a, S1, d(25, 9, month=5), d(1, 0))            # ends AT start
    _entry(app, a, S2, d(26, 0, month=5), d(1, 2))            # long, in lookback
    rows = [_row(r) for r in _report(app, include={"tracked"})]
    assert rows == [
        ("tracked", a, "E1", S2, None, START, d(1, 1), 3600, False, None, c2, c1),
        ("tracked", a, "E1", S2, None, START, d(1, 2), 7200, False, None, c2, c1),
        ("tracked", a, "E1", S1, None, d(2, 9), d(2, 10), 3600, False, None, c2, c1),
        ("tracked", b, None, S1, None, d(7, 23, 30), END, 1800, False, c3, None, c1),
    ]


def test_status_tuples_closed_open_and_deleted_task(app, world, client):
    a, c1, c2 = world["a"], world["c1"], world["c2"]
    _interval(app, a, "todo", d(30, 0, month=5), d(2, 0), epic="E1")  # straddles start
    _interval(app, a, "todo", d(29, 0, month=5), d(1, 0), version=2)   # ends AT start
    _interval(app, a, "blocked", d(8, 0), d(9, 0), version=3)          # after end
    _interval(app, DELETED, "in_progress", d(3, 0), d(3, 1), epic="E1")
    r = client.post(f"/api/v1/projects/{SLUG}/tasks/{a}/status",
                    json={"status": "in_progress"})
    assert r.status_code == 200, r.get_json()
    _set_clock(app, a, d(5, 0))
    rows = [_row(r) for r in _report(app, include={"status"})]
    assert rows == [
        ("status", a, "E1", None, "todo", START, d(2, 0), 86400, False, None, c2, c1),
        ("status", DELETED, "E1", None, "in_progress", d(3, 0), d(3, 1), 3600,
         False, None, c2, c1),
        ("status", a, "E1", None, "in_progress", d(5, 0), NOW, 255600, True,
         None, c2, c1),
    ]
    # The real todo -> in_progress interval (written by the status call above)
    # closed today, outside the range, and lasted under a second: no tuple.


def test_running_timer_open_then_capped(app, world):
    a = world["a"]
    e = _call(app, "start_timer", SLUG, a, principal_sub=S1, actor_kind="human").result
    from tests.test_timers_storage import _backdate
    _backdate(app, SLUG, e.public_id, d(7, 22))
    rows = [_row(r) for r in _report(app, include={"tracked"})]
    assert rows == [("tracked", a, "E1", S1, None, d(7, 22), NOW, 3600, True,
                     None, world["c2"], world["c1"])]
    # Read later: the 12 h cap ends it at 06-08 10:00, clipped to END.
    rows = _report(app, include={"tracked"}, now=d(8, 12))
    assert [(r.end, r.seconds, r.open) for r in rows] == [(END, 7200, False)]


def test_principal_filter_and_include(app, world):
    a = world["a"]
    _entry(app, a, S1, d(2, 9), d(2, 10))
    _entry(app, a, S2, d(2, 11), d(2, 12))
    _interval(app, a, "todo", d(2, 0), d(3, 0))
    mine = _report(app, principal_sub=S1)
    assert [(r.kind, r.principal_sub) for r in mine] == [
        ("status", None), ("tracked", S1)]
    assert {r.kind for r in _report(app, include={"status"})} == {"status"}
    with pytest.raises(InvalidInput):
        _report(app, include={"agent"})
    with pytest.raises(InvalidInput):
        _report(app, include=set())
    with pytest.raises(InvalidInput):
        _report(app, principal_sub="not-a-sub")


def test_totals_group_by_effective_client_principal_and_status(app, world):
    a, b = world["a"], world["b"]
    _entry(app, a, S1, d(2, 9), d(2, 10))
    _entry(app, b, S1, d(3, 9), d(3, 9, 30))
    _entry(app, a, S2, d(4, 9), d(4, 9, 15))
    _interval(app, a, "todo", d(2, 0), d(3, 0))
    rows = _report(app)
    assert RP.totals(rows, ["client"]) == {
        (world["c2"],): 3600 + 900 + 86400, (world["c3"],): 1800}
    assert RP.totals([r for r in rows if r.kind == "tracked"], ["principal"]) == {
        (S1,): 5400, (S2,): 900}
    assert RP.totals(rows, ["kind", "status"]) == {
        ("tracked", None): 6300, ("status", "todo"): 86400}
    with pytest.raises(InvalidInput):
        RP.totals(rows, ["rate"])


def test_effective_client_falls_back_to_project(app, client, project):
    t = _task(client)
    _entry(app, t, S1, d(2, 9), d(2, 10))
    (r,) = _report(app, include={"tracked"})
    assert (r.task_client_id, r.epic_client_id, r.project_client_id,
            r.effective_client_id) == (None, None, None, None)
    c = _client(app, "Solo")
    _set_client(app, "project", SLUG, c)
    (r,) = _report(app, include={"tracked"})
    assert r.effective_client_id == c


@pytest.mark.parametrize("start,end", [
    (START.replace(tzinfo=None), END),
    (START, END.replace(tzinfo=None)),
    (END, START),
    (START, START),
    (START, START + timedelta(days=366, seconds=1)),
    (None, END),
])
def test_range_is_required_and_bounded(app, project, start, end):
    with pytest.raises(InvalidInput):
        _report(app, start=start, end=end)


def test_366_day_range_is_allowed(app, project):
    assert _report(app, start=START, end=START + timedelta(days=366)) == []


def test_unknown_or_malformed_project(app, project):
    with pytest.raises(NotFound):
        _call(app, "report_tuples", "nope", start=START, end=END)
    with pytest.raises(InvalidInput):
        _call(app, "report_tuples", "a#b", start=START, end=END)


def test_read_bound_raises_never_truncates(app, world, monkeypatch):
    a = world["a"]
    for h in range(3):
        _entry(app, a, S1, d(2, h), d(2, h, 30))
    # The read set: 2 tasks + 3 entries (no intervals in range).
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 5)
    assert len(_report(app)) == 3
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 4)
    with pytest.raises(ReportTooLarge) as exc:
        _report(app)
    assert isinstance(exc.value, InvalidInput)  # -> 422


def test_dynamo_never_scans_and_drops_stranded_items(app, world, monkeypatch):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-specific read shape")
    a = world["a"]
    _entry(app, a, S1, d(2, 9), d(2, 10))
    _interval(app, a, "todo", d(2, 0), d(3, 0))
    # Strand copies from a former incarnation of the slug.
    from boto3.dynamodb.conditions import Key
    items = app._dynamo_table.query(KeyConditionExpression=Key("PK").eq(K.pk(SLUG)))["Items"]
    for it in items:
        if it.get("type") in ("time_entry", "status_interval"):
            ghost = dict(it, project_public_id=str(uuid.uuid4()))
            ghost["SK"] = (it["SK"][:-10] + "9999999999"
                           if it["type"] == "status_interval"
                           else K.time_entry_sk(str(uuid.uuid4())))
            app._dynamo_table.put_item(Item=ghost)
    def no_scan(*a, **k):
        raise AssertionError("report_tuples must never Scan")
    monkeypatch.setattr(app.storage.table, "scan", no_scan, raising=False)
    rows = _report(app)
    assert sorted((r.kind, r.seconds) for r in rows) == [("status", 86400),
                                                       ("tracked", 3600)]
