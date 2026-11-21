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
from app.models import (Client, Epic, Project, StatusInterval, Task, TaskStatus,
                        TimeEntry)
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
HISTORY = 50  # fixture tasks' version: every hand-written interval is older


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


def _set_version(app, task, version):
    """Give a task a history: closed intervals carry the version BEFORE their
    transition, so a real task's version is above every interval's."""
    with app.app_context():
        if app._backend == "postgres":
            db.session.execute(sa.update(Task).where(Task.public_id == task)
                               .values(version=version))
            db.session.commit()
        else:
            app._dynamo_table.update_item(
                Key={"PK": K.pk(SLUG), "SK": K.task_sk(task)},
                UpdateExpression="SET #v = :v", ExpressionAttributeNames={"#v": "version"},
                ExpressionAttributeValues={":v": version})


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
            r.task_client_id, r.epic_client_id, r.project_client_id, r.task_exists)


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
    _set_version(app, a, HISTORY)
    _set_version(app, b, HISTORY)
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
    rows = [_row(r) for r in _report(app, include={"tracked"}, now=d(9))]
    assert rows == [
        ("tracked", a, "E1", S2, None, START, d(1, 1), 3600, False, None, c2, c1, True),
        ("tracked", a, "E1", S2, None, START, d(1, 2), 7200, False, None, c2, c1, True),
        ("tracked", a, "E1", S1, None, d(2, 9), d(2, 10), 3600, False, None, c2, c1, True),
        ("tracked", b, None, S1, None, d(7, 23, 30), END, 1800, False, c3, None, c1, True),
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
        ("status", a, "E1", None, "todo", START, d(2, 0), 86400, False, None, c2, c1, True),
        ("status", DELETED, "E1", None, "in_progress", d(3, 0), d(3, 1), 3600,
         False, None, c2, c1, False),
        ("status", a, "E1", None, "in_progress", d(5, 0), NOW, 255600, True,
         None, c2, c1, True),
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
                     None, world["c2"], world["c1"], True)]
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
    (datetime(1999, 12, 31, tzinfo=UTC), datetime(2000, 1, 2, tzinfo=UTC)),
    (datetime(2999, 12, 31, tzinfo=UTC), datetime(3000, 1, 1, tzinfo=UTC)),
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
    # The read set: 1 epic + 2 tasks + 3 entries (no intervals in range).
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 6)
    assert len(_report(app)) == 3
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 5)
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


def test_deleted_task_keeps_its_epic_and_client(app, world, client):
    """faffc225: a deleted task's time keeps task ?? epic ?? project from its
    deleted-task record, for tracked AND status time, and the record neither
    blocks a detach of the task's client nor changes once it is detached."""
    a, b = world["a"], world["b"]
    _entry(app, a, S1, d(2, 9), d(2, 10))
    _entry(app, b, S2, d(2, 11), d(2, 12))
    _interval(app, b, "todo", d(3, 0), d(3, 2), version=1)
    for t in (a, b):
        assert client.delete(f"/api/v1/projects/{SLUG}/tasks/{t}").status_code in (200, 204)
    rows = {(r.kind, r.task_pubid): r for r in _report(app)}
    ra, rb = rows[("tracked", a)], rows[("tracked", b)]
    assert (ra.task_exists, ra.epic_key, ra.task_client_id, ra.epic_client_id,
            ra.effective_client_id, ra.seconds) == (False, "E1", None, world["c2"],
                                                    world["c2"], 3600)
    assert (rb.task_exists, rb.epic_key, rb.task_client_id,
            rb.effective_client_id, rb.seconds) == (False, None, world["c3"],
                                                    world["c3"], 3600)
    sb = rows[("status", b)]
    assert (sb.task_exists, sb.task_client_id, sb.effective_client_id,
            sb.seconds) == (False, world["c3"], world["c3"], 7200)
    # History, not an override: c3 can be detached, and the raw id stays.
    _call(app, "detach_client", SLUG, world["c3"])
    rb2 = next(r for r in _report(app, include={"tracked"}) if r.task_pubid == b)
    assert rb2.task_client_id == world["c3"]


def test_deleted_task_record_follows_the_last_delete(app, world, client):
    """A re-import under the old id is live again (the live task wins); a
    second delete overwrites the record with the task's state at THAT delete."""
    b = world["b"]
    _entry(app, b, S1, d(2, 9), d(2, 10))
    assert client.delete(f"/api/v1/projects/{SLUG}/tasks/{b}").status_code in (200, 204)
    (r,) = _report(app, include={"tracked"})
    assert (r.task_exists, r.task_client_id) == (False, world["c3"])
    doc = {"format": "spec-server-full/v1",
           "project": {"slug": SLUG, "name": SLUG}, "epics": [],
           "tasks": [{"public_id": b, "key": None, "title": "back", "status": "todo",
                      "section": "backlog", "position": 1.0, "tags": [],
                      "epic_key": "E1"}]}
    r = client.post(f"/api/v1/projects/{SLUG}/import", json=doc)
    assert r.status_code in (200, 201, 207) and r.get_json()["created"] == 1, r.get_json()
    (r,) = _report(app, include={"tracked"})
    assert (r.task_exists, r.task_client_id, r.epic_key) == (True, None, "E1")
    assert client.delete(f"/api/v1/projects/{SLUG}/tasks/{b}").status_code in (200, 204)
    (r,) = _report(app, include={"tracked"})
    assert (r.task_exists, r.task_client_id, r.epic_key, r.effective_client_id) == (
        False, None, "E1", world["c2"])


def test_task_deleted_without_a_record_falls_back(app, world):
    """A task deleted before deleted-task records existed (here: an entry
    naming a task id that never had one) falls back to the project client."""
    with app.app_context():
        if app._backend == "postgres":
            pid = db.session.execute(sa.select(Project.id).where(
                Project.slug == SLUG)).scalar_one()
            db.session.add(TimeEntry(
                project_id=pid, task_id=None, task_public_id=DELETED,
                principal_sub=S1, started_at=d(2, 9), ended_at=d(2, 10),
                source="edit", version=1, created_at=d(2, 10), updated_at=d(2, 10)))
            db.session.commit()
        else:
            meta = app._dynamo_table.get_item(
                Key={"PK": K.pk(SLUG), "SK": "META"})["Item"]
            item = app.storage._te_new_item(
                SLUG, meta["public_id"], DELETED, S1, label=None, started_at=d(2, 9),
                ended_at=d(2, 10), source="edit", note=None, at=d(2, 10))
            app._dynamo_table.put_item(Item={k: v for k, v in item.items()
                                             if v is not None})
    (r,) = _report(app, include={"tracked"})
    assert (r.task_exists, r.epic_key, r.task_client_id, r.effective_client_id) == (
        False, None, None, world["c1"])


def test_seconds_floor_once_per_slice_and_zero_slices_dropped(app, world):
    a = world["a"]
    _entry(app, a, S1, d(2, 9), d(2, 9) + timedelta(milliseconds=1500))
    _entry(app, a, S2, d(2, 10), d(2, 10) + timedelta(milliseconds=500))
    rows = _report(app, include={"tracked"})
    assert [(r.principal_sub, r.seconds, r.end - r.start) for r in rows] == [
        (S1, 1, timedelta(milliseconds=1500))]


def _restart(app, entry_id, started_at):
    """Move a stored entry's start back raw, past the write-side span cap (a
    row written before task 0a1b557d, or outside the storage API)."""
    if app._backend == "postgres":
        with app.app_context():
            db.session.execute(sa.update(TimeEntry).where(
                TimeEntry.public_id == entry_id).values(started_at=started_at))
            db.session.commit()
        return
    sk = K.time_entry_gsi_sk(started_at, entry_id)
    app._dynamo_table.update_item(
        Key={"PK": K.pk(SLUG), "SK": K.time_entry_sk(entry_id)},
        UpdateExpression="SET started_at = :s, GSI1SK = :g, GSI2SK = :g, GSI4SK = :g",
        ExpressionAttributeValues={":s": K.interval_ts(started_at), ":g": sk})


def test_entry_lookback_edge(app, world):
    a = world["a"]
    edge = START - RP.entry_lookback()
    e1 = _entry(app, a, S1, START - timedelta(hours=1), START + timedelta(hours=1))
    e2 = _entry(app, a, S2, START - timedelta(hours=1), START + timedelta(hours=2))
    _restart(app, e1.public_id, edge)
    _restart(app, e2.public_id, edge - timedelta(microseconds=1))
    rows = _report(app, include={"tracked"})
    # Both rows are longer than the write-side cap (task 0a1b557d), so neither
    # can be written through the API any more. The second started one
    # microsecond before the lookback: not read (the documented limit).
    assert [(r.principal_sub, r.seconds) for r in rows] == [(S1, 3600)]


def test_longest_writable_entry_is_always_inside_the_lookback(app, world):
    """Task 0a1b557d: the longest finished span a write may store, ending in
    the range, started inside the lookback, so it is counted in full."""
    from app.storage import timers as T
    a = world["a"]
    _entry(app, a, S1, START + timedelta(hours=1) - T.MAX_ENTRY_SPAN,
           START + timedelta(hours=1))
    with pytest.raises(InvalidInput):
        _entry(app, a, S2, START + timedelta(hours=1) - T.MAX_ENTRY_SPAN
               - timedelta(microseconds=1), START + timedelta(hours=1))
    rows = _report(app, include={"tracked"})
    assert [(r.principal_sub, r.seconds) for r in rows] == [(S1, 3600)]


def test_interval_closed_after_the_task_read_is_not_counted_twice(app, world):
    a = world["a"]
    # Task a (version HISTORY) is open in todo since its clock; pretend the clock
    # started in range, and an interval from a LATER transition (written at
    # task_version HISTORY, i.e. the version this read sees) already exists.
    _set_clock(app, a, d(2, 0))
    _interval(app, a, "todo", d(2, 0), d(3, 0), epic="E1", version=HISTORY)
    rows = _report(app, include={"status"})
    assert [(r.task_pubid, r.status, r.start, r.end, r.open) for r in rows] == [
        (a, "todo", d(2, 0), NOW, True)]


def test_build_drops_stale_intervals_and_keeps_newest_task_row():
    t0, t1 = d(2, 0), d(3, 0)
    old = RP.TaskSrc("t", None, None, "todo", t0, 1)
    new = RP.TaskSrc("t", None, None, "in_progress", t1, 2)
    iv = RP.IntervalSrc("t", None, "todo", t0, t1, 1)
    kw = dict(project_client_id=None, epic_clients={}, epic_keys=set(),
              entries=[], start=START, end=END, now=NOW, include=RP.KINDS)
    # Snapshot before the move: the open todo slice covers it, the interval goes.
    rows = RP.build("p", tasks=[old], intervals=[iv], **kw)
    assert [(r.status, r.start, r.end) for r in rows] == [("todo", t0, NOW)]
    # A GSI read that returned both rows: the newer one wins, nothing doubles.
    rows = RP.build("p", tasks=[old, new], intervals=[iv], **kw)
    assert [(r.status, r.start, r.end) for r in rows] == [
        ("todo", t0, t1), ("in_progress", t1, NOW)]
    # An entry returned twice by a page walk counts once.
    e = RP.EntrySrc("e", "t", S1, t0, t0 + timedelta(hours=1))
    kw.update(entries=[e, e])
    rows = RP.build("p", tasks=[new], intervals=[], **kw)
    assert sum(r.seconds for r in rows if r.kind == "tracked") == 3600


def test_dangling_epic_key_reads_as_no_epic(app, world):
    gone = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    _interval(app, gone, "todo", d(2, 0), d(3, 0), epic="NOPE")
    (r,) = _report(app, include={"status"})
    assert (r.epic_key, r.epic_client_id, r.effective_client_id) == (
        None, None, world["c1"])


def test_old_narrow_range_counts_only_overlapping_intervals(app, world, monkeypatch):
    a = world["a"]
    for i in range(5):
        _interval(app, a, "todo", d(10 + i), d(10 + i, 1), version=10 + i)
    # 1 epic + 2 tasks; the five intervals entered after END do not count.
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 3)
    assert _report(app, include={"status"}) == []


def test_shared_budget_bounds_the_whole_request(app, world):
    budget = RP.Budget(cap=5)
    _report(app, budget=budget)          # 1 epic + 2 tasks
    assert budget.used == 3
    with pytest.raises(ReportTooLarge):
        _report(app, budget=budget)      # 6 > 5


def test_dynamo_task_missing_from_gsi1_is_reread_by_key(app, world):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB GSI1 lag")
    b = world["b"]
    _entry(app, b, S1, d(2, 9), d(2, 10))
    # Simulate GSI1 lag: the task is in no status partition.
    app._dynamo_table.update_item(Key={"PK": K.pk(SLUG), "SK": K.task_sk(b)},
                                  UpdateExpression="REMOVE GSI1PK, GSI1SK")
    # A status report, so step 2 really runs and misses it (061273c8).
    (r,) = [x for x in _report(app, include=RP.KINDS) if x.kind == "tracked"]
    assert (r.task_exists, r.task_client_id) == (True, world["c3"])


def test_recreated_task_keeps_its_history(app, world):
    """Delete, then re-import under the same public id: the task restarts at
    version 1, below its surviving intervals' task_version. Its history (entered
    before the new clock) must still count; only an interval that entered at the
    new clock (a transition after the read) is inside the open slice."""
    a = world["a"]
    _set_version(app, a, 1)
    _set_clock(app, a, d(5, 0))
    _interval(app, a, "todo", d(2, 0), d(3, 0), version=1)
    _interval(app, a, "blocked", d(3, 0), d(4, 0), version=2)
    _interval(app, a, "todo", d(5, 0), d(5, 1), version=3)   # after the read
    rows = _report(app, include={"status"})
    assert [(r.status, r.start, r.end, r.open) for r in rows] == [
        ("todo", d(2, 0), d(3, 0), False),
        ("blocked", d(3, 0), d(4, 0), False),
        ("todo", d(5, 0), NOW, True),
    ]


def test_build_keeps_intervals_when_the_task_has_no_open_slice():
    # No clock on the task as read: nothing covers a later interval, keep it.
    t = RP.TaskSrc("t", None, None, "todo", None, 1)
    iv = RP.IntervalSrc("t", None, "todo", d(2, 0), d(3, 0), 1)
    rows = RP.build("p", project_client_id=None, epic_clients={}, epic_keys=set(),
                    tasks=[t], entries=[], intervals=[iv], start=START, end=END,
                    now=NOW, include=RP.KINDS)
    assert [(r.start, r.end) for r in rows] == [(d(2, 0), d(3, 0))]


# --------------------------------------------------------------------------- #
# 061273c8: only the tasks a report needs are read
# --------------------------------------------------------------------------- #
def _finish(client, task):
    r = client.post(f"/api/v1/projects/{SLUG}/tasks/{task}/status",
                    json={"status": "done"})
    assert r.status_code == 200, r.get_json()


def test_finished_tasks_are_read_only_when_named(app, world, client):
    """A finished task with nothing in range costs no read; one that an
    in-range entry names is read by key and attributed as before."""
    a, b = world["a"], world["b"]
    extra = [_task(client) for _ in range(3)]
    for t in extra:
        _finish(client, t)
    _entry(app, b, S1, d(2, 9), d(2, 10))
    _finish(client, b)
    budget = RP.Budget()
    rows = _report(app, budget=budget)
    # 1 epic + 1 open task (a) + 1 entry + b read by key; never the 3 extras.
    assert budget.used == 4
    (r,) = [x for x in rows if x.kind == "tracked"]
    assert (r.task_pubid, r.task_exists, r.task_client_id) == (b, True, world["c3"])


def test_tracked_only_report_reads_no_open_task_partition(app, world):
    a = world["a"]
    _entry(app, a, S1, d(2, 9), d(2, 10))
    budget = RP.Budget()
    (r,) = _report(app, include={"tracked"}, budget=budget)
    assert budget.used == 3          # 1 epic + 1 entry + a by key
    assert (r.task_exists, r.epic_key, r.epic_client_id) == (True, "E1", world["c2"])


def test_time_in_a_terminal_status_is_not_reported(app, world, client):
    """Neither a finished task's open slice nor a closed terminal interval
    (one closed by a later reopen) is reported; its earlier work is."""
    a = world["a"]
    _interval(app, a, "in_progress", d(2, 0), d(2, 4), version=1)
    _interval(app, a, "done", d(2, 4), d(3, 0), version=2)
    _finish(client, a)
    _set_clock(app, a, d(4, 0))
    rows = [(r.status, r.start, r.end, r.open) for r in _report(app, include={"status"})
            if r.task_pubid == a]
    assert rows == [("in_progress", d(2, 0), d(2, 4), False)]
    assert RP.TERMINAL_STATUSES == {"done", "superseded", "cancelled"}


def test_by_key_reads_rereads_a_task_that_moved_since_step_2():
    """The shared step-5 key set: named tasks step 2 missed, plus a step-2
    task the torn-read rule would fire on. With the current row the closed
    interval is kept; with only the stale row it was lost (data-reviewer P1)."""
    t0, t1 = d(2, 0), d(2, 4)
    stale = RP.TaskSrc("t", None, None, "in_progress", t0, 50)
    fresh = RP.TaskSrc("t", None, None, "done", t1, 51)
    iv = RP.IntervalSrc("t", None, "in_progress", t0, t1, 50)
    done_iv = RP.IntervalSrc("u", None, "done", t0, t1, 1)
    e = RP.EntrySrc("e", "v", S1, t0, t1)
    assert RP.by_key_reads([stale], [e], [iv, done_iv]) == ["t", "v"]
    assert RP.by_key_reads([fresh], [], [iv]) == []
    kw = dict(project_client_id=None, epic_clients={}, epic_keys=set(), entries=[],
              intervals=[iv], start=START, end=END, now=NOW, include={"status"})
    rows = RP.build("p", tasks=[stale, fresh], **kw)
    assert [(r.status, r.start, r.end, r.open) for r in rows] == [
        ("in_progress", t0, t1, False)]
    rows = RP.build("p", tasks=[stale], **kw)   # without the re-read
    assert [(r.status, r.start, r.end, r.open) for r in rows] == [
        ("in_progress", t0, NOW, True)]


def test_dynamo_stale_gsi1_copy_after_a_move_to_done_keeps_the_closed_slice(
        app, world, client, monkeypatch):
    """GSI1 still shows a task that just moved into ``done`` in its old
    partition. The interval its move closed is reported, not an open slice
    to now: the same answer Postgres gives (data-reviewer P1, 061273c8)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB GSI1 lag")
    a = world["a"]
    _finish(client, a)
    _set_clock(app, a, d(2, 4))
    _set_version(app, a, HISTORY + 1)
    _interval(app, a, "in_progress", d(2, 0), d(2, 4), version=HISTORY)
    stale = {"type": "task", "public_id": a, "status": "in_progress",
             "epic_key": "E1", "status_entered_at": K.interval_ts(d(2, 0)),
             "status_entered_status": "in_progress", "version": HISTORY}
    # Patch the CLASS, never the session-scoped instance: undoing an instance
    # patch leaves the bound method behind as an instance attribute, which
    # then shadows every later class-level patch (test_reservation_seed).
    cls = type(app.storage)
    real = cls._query
    ip = K.gsi1_status_pk(SLUG, "in_progress")

    def lagging(self, **kw):
        rows = real(self, **kw)
        cond = kw.get("KeyConditionExpression")
        if kw.get("IndexName") == K.GSI1 and ip in repr(getattr(cond, "_values", "")):
            rows = [*rows, dict(stale)]
        return rows

    monkeypatch.setattr(cls, "_query", lagging)
    rows = [(r.status, r.start, r.end, r.open, r.epic_key)
            for r in _report(app, include={"status"}) if r.task_pubid == a]
    assert rows == [("in_progress", d(2, 0), d(2, 4), False, "E1")]
