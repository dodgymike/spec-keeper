"""TIME-3 (+ guard 7827c32d): time entries and running timers at the storage
layer, on BOTH backends (the parametrised ``app`` fixture).

The contract is the "time entries and running timers" block in
``app/storage/base.py``; the shared rules are ``app/storage/timers.py``. These
tests call ``app.storage`` directly: the HTTP surface is TIME-4.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.extensions import db
from app.models import Project, TimeEntry
from app.storage import keys as K
from app.storage import timers as T
from app.storage.base import TIMER_MAX_RUNNERS_PER_TASK
from app.storage.errors import (
    Conflict,
    InvalidInput,
    NotFound,
    NotPermitted,
    TimerRunning,
    VersionConflict,
)

SLUG = "demo"
HUMAN = T.ACTOR_HUMAN


def _sub() -> str:
    return str(uuid.uuid4())


def _task(client, slug=SLUG, **extra) -> str:
    r = client.post(f"/api/v1/projects/{slug}/tasks",
                    json={"title": "t", **extra})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


def _start(app, task, sub, slug=SLUG, **kw):
    kw.setdefault("actor_kind", HUMAN)
    with app.app_context():
        return app.storage.start_timer(slug, task, principal_sub=sub, **kw).result


def _running(app, sub):
    with app.app_context():
        return app.storage.get_running_timer(sub)


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _backdate(app, slug, entry_id, started_at):
    """Move a stored entry's start back (a forgotten timer)."""
    if app._backend == "postgres":
        with app.app_context():
            db.session.execute(sa.update(TimeEntry).where(
                TimeEntry.public_id == entry_id).values(started_at=started_at))
            db.session.commit()
        return
    sk = K.time_entry_gsi_sk(started_at, entry_id)
    app._dynamo_table.update_item(
        Key={"PK": K.pk(slug), "SK": K.time_entry_sk(entry_id)},
        UpdateExpression="SET started_at = :s, GSI1SK = :g, GSI2SK = :g, GSI4SK = :g",
        ExpressionAttributeValues={":s": K.interval_ts(started_at), ":g": sk})


def _raw_items(app, pk, prefix=""):
    from boto3.dynamodb.conditions import Key
    cond = Key("PK").eq(pk)
    if prefix:
        cond = cond & Key("SK").begins_with(prefix)
    resp = app._dynamo_table.query(KeyConditionExpression=cond, ConsistentRead=True)
    return resp["Items"]


# --------------------------------------------------------------------------- #
# start / same task / another task / switch
# --------------------------------------------------------------------------- #
def test_start_then_same_task_returns_existing(app, client, project):
    task, sub = _task(client), _sub()
    first = _start(app, task, sub, principal_label="Ann")
    assert first.is_new and first.ended_at is None
    assert first.source == "manual" and first.principal_label == "Ann"
    again = _start(app, task, sub)
    assert not again.is_new and again.public_id == first.public_id
    assert _running(app, sub).public_id == first.public_id


def test_start_on_another_task_is_timer_running_unless_switch(app, client, project):
    a, b, sub = _task(client), _task(client), _sub()
    first = _start(app, a, sub)
    with pytest.raises(TimerRunning) as ei:
        _start(app, b, sub)
    assert ei.value.code == "timer_running"
    assert ei.value.entry.public_id == first.public_id
    assert ei.value.entry.project == SLUG
    second = _start(app, b, sub, switch=True)
    assert second.is_new and second.task_pubid == b
    old = _call(app, "get_time_entry", SLUG, first.public_id)
    assert old.ended_at is not None and old.ended_at >= old.started_at
    assert old.version == 2
    assert _running(app, sub).public_id == second.public_id


def test_running_timer_is_per_person_across_projects(app, client, project):
    client.post("/api/v1/projects", json={"slug": "other", "name": "O"})
    a, b, sub = _task(client), _task(client, slug="other"), _sub()
    _start(app, a, sub)
    with pytest.raises(TimerRunning) as ei:
        _start(app, b, sub, slug="other")
    assert ei.value.entry.project == SLUG
    switched = _start(app, b, sub, slug="other", switch=True)
    assert _running(app, sub).project == "other"
    assert _running(app, sub).public_id == switched.public_id


def test_two_people_can_time_one_task(app, client, project):
    task = _task(client)
    e1, e2 = _start(app, task, _sub()), _start(app, task, _sub())
    assert e1.public_id != e2.public_id
    assert len(_call(app, "list_task_time_entries", SLUG, task)) == 2


def test_agents_never_start_timers(app, client, project):
    task = _task(client)
    for kind in (T.ACTOR_AGENT, "robot", None, ""):
        with pytest.raises(NotPermitted):
            _start(app, task, _sub(), actor_kind=kind)


def test_principal_must_be_a_uuid(app, client, project):
    task = _task(client)
    for bad in ("alice", "", "a#b", str(uuid.uuid4()).upper(), None):
        with pytest.raises(InvalidInput):
            _start(app, task, bad)


def test_start_on_missing_or_finished_task(app, client, project):
    with pytest.raises(NotFound):
        _start(app, str(uuid.uuid4()), _sub())
    with pytest.raises(NotFound):
        _start(app, "not-a-uuid", _sub())
    task = _task(client)
    r = client.post(f"/api/v1/projects/{SLUG}/tasks/{task}/status",
                    json={"status": "cancelled"})
    assert r.status_code == 200, r.get_json()
    with pytest.raises(Conflict):
        _start(app, task, _sub())


def test_start_idempotency_key_scoped_by_principal(app, client, project):
    task, sub = _task(client), _sub()
    ser = lambda dto: {"id": dto.public_id}  # noqa: E731
    with app.app_context():
        first = app.storage.start_timer(SLUG, task, principal_sub=sub,
                                        actor_kind=HUMAN, idempotency_key="k1",
                                        serialize=ser)
    with app.app_context():
        again = app.storage.start_timer(SLUG, task, principal_sub=sub,
                                        actor_kind=HUMAN, idempotency_key="k1",
                                        serialize=ser)
    assert again.replay_status == 201
    assert again.replay_body == {"id": first.result.public_id}
    other = _sub()
    with app.app_context():
        theirs = app.storage.start_timer(SLUG, task, principal_sub=other,
                                         actor_kind=HUMAN, idempotency_key="k1",
                                         serialize=ser)
    assert theirs.result is not None and theirs.result.principal_sub == other


# --------------------------------------------------------------------------- #
# stop
# --------------------------------------------------------------------------- #
def test_stop_is_idempotent_and_never_stops_the_next_timer(app, client, project):
    a, b, sub = _task(client), _task(client), _sub()
    first = _start(app, a, sub)
    stopped = _call(app, "stop_timer", SLUG, first.public_id, principal_sub=sub)
    assert stopped.ended_at is not None and stopped.version == 2
    assert _running(app, sub) is None
    second = _start(app, b, sub)
    again = _call(app, "stop_timer", SLUG, first.public_id, principal_sub=sub)
    assert again == stopped
    assert _running(app, sub).public_id == second.public_id


def test_stop_by_someone_else_is_not_found(app, client, project):
    task, sub = _task(client), _sub()
    e = _start(app, task, sub)
    with pytest.raises(NotFound):
        _call(app, "stop_timer", SLUG, e.public_id, principal_sub=_sub())
    with pytest.raises(NotFound):
        _call(app, "stop_timer", SLUG, str(uuid.uuid4()), principal_sub=sub)
    assert _running(app, sub).public_id == e.public_id


# --------------------------------------------------------------------------- #
# the 12h cap
# --------------------------------------------------------------------------- #
def test_forgotten_timer_is_capped_on_read_stop_and_next_start(app, client, project):
    a, b, sub = _task(client), _task(client), _sub()
    e = _start(app, a, sub)
    long_ago = datetime.now(timezone.utc) - timedelta(hours=20)
    _backdate(app, SLUG, e.public_id, long_ago)
    view = _running(app, sub)
    assert view.source == "cap" and view.ended_at == long_ago + T.timer_max()
    # The next start closes it at the cap, even on another task, without switch.
    fresh = _start(app, b, sub)
    assert fresh.is_new
    old = _call(app, "get_time_entry", SLUG, e.public_id)
    assert old.source == "cap" and old.ended_at == long_ago + T.timer_max()

    e2 = _call(app, "get_time_entry", SLUG, fresh.public_id)
    _backdate(app, SLUG, e2.public_id, long_ago)
    stopped = _call(app, "stop_timer", SLUG, e2.public_id, principal_sub=sub)
    assert stopped.source == "cap" and stopped.ended_at == long_ago + T.timer_max()


def test_capped_timer_on_the_same_task_restarts(app, client, project):
    task, sub = _task(client), _sub()
    e = _start(app, task, sub)
    _backdate(app, SLUG, e.public_id, datetime.now(timezone.utc) - timedelta(hours=13))
    again = _start(app, task, sub)
    assert again.is_new and again.public_id != e.public_id
    assert _call(app, "get_time_entry", SLUG, e.public_id).source == "cap"


# --------------------------------------------------------------------------- #
# manual entries and edits
# --------------------------------------------------------------------------- #
def _span(hours_ago=3, length=1):
    s = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=hours_ago)
    return s, s + timedelta(hours=length)


def test_create_manual_entry_and_validation(app, client, project):
    task, sub = _task(client), _sub()
    s, e = _span()
    dto = _call(app, "create_time_entry", SLUG, task,
                {"started_at": s, "ended_at": e, "note": "n"}, principal_sub=sub)
    assert dto.source == "edit" and dto.started_at == s and dto.ended_at == e
    assert dto.note == "n" and dto.version == 1
    assert _running(app, sub) is None
    for data in ({"started_at": s},                                  # running
                 {"started_at": e, "ended_at": s},                    # reversed
                 {"started_at": s, "ended_at": datetime.now(timezone.utc) + timedelta(hours=1)},
                 {"started_at": s.replace(tzinfo=None), "ended_at": e.replace(tzinfo=None)},
                 {"started_at": s, "ended_at": e, "source": "manual"}):
        with pytest.raises(InvalidInput):
            _call(app, "create_time_entry", SLUG, task, data, principal_sub=sub)
    with pytest.raises(NotFound):
        _call(app, "create_time_entry", SLUG, str(uuid.uuid4()),
              {"started_at": s, "ended_at": e}, principal_sub=sub)


def test_update_rules(app, client, project):
    task, other_task, sub = _task(client), _task(client), _sub()
    s, e = _span()
    dto = _call(app, "create_time_entry", SLUG, task,
                {"started_at": s, "ended_at": e}, principal_sub=sub)
    up = _call(app, "update_time_entry", SLUG, dto.public_id,
               {"note": "fixed", "started_at": s - timedelta(minutes=5)},
               expected_version=1)
    assert up.version == 2 and up.note == "fixed"
    assert up.started_at == s - timedelta(minutes=5)
    # The new start time moves the entry in the date-range read too.
    rng = _call(app, "list_time_entries", SLUG, start=s - timedelta(minutes=6),
                end=s - timedelta(minutes=4))
    assert [x.public_id for x in rng] == [dto.public_id]
    with pytest.raises(VersionConflict):
        _call(app, "update_time_entry", SLUG, dto.public_id, {"note": "x"},
              expected_version=1)
    for patch in ({"ended_at": None}, {"task_pubid": other_task},
                  {"principal_sub": _sub()}):
        with pytest.raises(Conflict):
            _call(app, "update_time_entry", SLUG, dto.public_id, patch,
                  expected_version=2)
    with pytest.raises(InvalidInput):
        _call(app, "update_time_entry", SLUG, dto.public_id,
              {"ended_at": s - timedelta(hours=1)}, expected_version=2)
    up = _call(app, "update_time_entry", SLUG, dto.public_id, {"note": None},
               expected_version=2)
    assert up.note is None and up.version == 3


def test_finished_span_is_capped_at_the_report_lookback(app, client, project):
    """Task 0a1b557d: a finished span longer than MAX_ENTRY_SPAN (the report
    lookback floor) is refused on create and on an edit of either time; exactly
    the cap passes, and an edit leaving an older long row's times alone passes."""
    from app.storage import report as RP
    assert RP.MIN_ENTRY_LOOKBACK == T.MAX_ENTRY_SPAN
    task, sub = _task(client), _sub()
    e = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    cap = T.MAX_ENTRY_SPAN
    with pytest.raises(InvalidInput, match="at most 7 days"):
        _call(app, "create_time_entry", SLUG, task,
              {"started_at": e - cap - timedelta(seconds=1), "ended_at": e},
              principal_sub=sub)
    dto = _call(app, "create_time_entry", SLUG, task,
                {"started_at": e - cap, "ended_at": e}, principal_sub=sub)
    assert dto.ended_at - dto.started_at == cap
    for patch in ({"started_at": e - cap - timedelta(microseconds=1)},
                  {"ended_at": e + timedelta(seconds=1)}):
        with pytest.raises(InvalidInput, match="at most 7 days"):
            _call(app, "update_time_entry", SLUG, dto.public_id, patch,
                  expected_version=1)
    # A row already longer than the cap (written before it): a note edit
    # passes, any edit of its times that leaves it too long does not, and one
    # that brings it within the cap does.
    _backdate(app, SLUG, dto.public_id, e - cap - timedelta(days=1))
    up = _call(app, "update_time_entry", SLUG, dto.public_id, {"note": "old"},
               expected_version=1)
    assert up.note == "old" and up.version == 2
    # A full-form PATCH re-sending the unchanged times is a note edit too.
    up = _call(app, "update_time_entry", SLUG, dto.public_id,
               {"note": "form", "started_at": up.started_at, "ended_at": up.ended_at},
               expected_version=2)
    assert up.note == "form" and up.version == 3
    with pytest.raises(InvalidInput):
        _call(app, "update_time_entry", SLUG, dto.public_id,
              {"ended_at": e - timedelta(seconds=1)}, expected_version=3)
    up = _call(app, "update_time_entry", SLUG, dto.public_id,
               {"started_at": e - timedelta(days=1)}, expected_version=3)
    assert up.version == 4 and up.ended_at - up.started_at == timedelta(days=1)
    # A running entry's start may move back: the timer cap bounds it instead.
    run = _start(app, task, sub)
    up = _call(app, "update_time_entry", SLUG, run.public_id,
               {"started_at": run.started_at - cap - timedelta(days=1)},
               expected_version=1)
    assert up.ended_at is None


def test_timer_cap_never_exceeds_the_finished_span_cap(monkeypatch):
    """Task 0a1b557d: TIMER_MAX_HOURS above 168 is clamped, so a stop or the
    cap can never store a span the report lookback would miss."""
    from app.storage import report as RP
    monkeypatch.setenv("TIMER_MAX_HOURS", "200")
    assert T.timer_max() == T.MAX_ENTRY_SPAN
    assert RP.entry_lookback() == T.MAX_ENTRY_SPAN
    s = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert T.close_at(s, s + timedelta(days=30)) == (s + T.MAX_ENTRY_SPAN, True)
    monkeypatch.setenv("TIMER_MAX_HOURS", "100")
    assert T.timer_max() == timedelta(hours=100)


def test_running_entry_cannot_be_closed_by_edit(app, client, project):
    task, sub = _task(client), _sub()
    e = _start(app, task, sub)
    with pytest.raises(Conflict):
        _call(app, "update_time_entry", SLUG, e.public_id,
              {"ended_at": datetime.now(timezone.utc)}, expected_version=1)
    up = _call(app, "update_time_entry", SLUG, e.public_id, {"note": "wip"},
               expected_version=1)
    assert up.ended_at is None and _running(app, sub).note == "wip"


def _invoice(app, slug, entry_id, at):
    """Set ``invoiced_at`` raw: no storage method sets it (only the invoicing
    work, not built, will)."""
    if app._backend == "postgres":
        with app.app_context():
            db.session.execute(sa.update(TimeEntry).where(
                TimeEntry.public_id == entry_id).values(invoiced_at=at))
            db.session.commit()
        return
    app._dynamo_table.update_item(
        Key={"PK": K.pk(slug), "SK": K.time_entry_sk(entry_id)},
        UpdateExpression="SET invoiced_at = :i",
        ExpressionAttributeValues={":i": K.interval_ts(at)})


def test_invoiced_entry_is_locked(app, client, project):
    task, sub = _task(client), _sub()
    s, e = _span()
    dto = _call(app, "create_time_entry", SLUG, task,
                {"started_at": s, "ended_at": e}, principal_sub=sub)
    with pytest.raises(InvalidInput):  # not settable through an edit
        _call(app, "update_time_entry", SLUG, dto.public_id,
              {"invoiced_at": e}, expected_version=1)
    _invoice(app, SLUG, dto.public_id, e)
    assert _call(app, "get_time_entry", SLUG, dto.public_id).invoiced_at == e
    with pytest.raises(Conflict):
        _call(app, "update_time_entry", SLUG, dto.public_id, {"note": "x"},
              expected_version=1)
    with pytest.raises(Conflict):
        _call(app, "delete_time_entry", SLUG, dto.public_id, expected_version=1)


def test_delete_entries(app, client, project):
    a, b, sub = _task(client), _task(client), _sub()
    s, e = _span()
    dto = _call(app, "create_time_entry", SLUG, a,
                {"started_at": s, "ended_at": e}, principal_sub=sub)
    with pytest.raises(VersionConflict):
        _call(app, "delete_time_entry", SLUG, dto.public_id, expected_version=7)
    _call(app, "delete_time_entry", SLUG, dto.public_id, expected_version=1)
    with pytest.raises(NotFound):
        _call(app, "get_time_entry", SLUG, dto.public_id)
    # Deleting a RUNNING entry frees the person's slot (sentinel, TRUN runner).
    run = _start(app, a, sub)
    _call(app, "delete_time_entry", SLUG, run.public_id, expected_version=1)
    assert _running(app, sub) is None
    assert _start(app, b, sub).is_new
    if app._backend == "dynamodb":
        trun = _raw_items(app, K.pk(SLUG), K.task_running_sk(a))
        assert not trun or not trun[0].get("runners")


# --------------------------------------------------------------------------- #
# reads
# --------------------------------------------------------------------------- #
def test_list_ranges_order_and_person_filter(app, client, project):
    task, ann, bob = _task(client), _sub(), _sub()
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=2)
    made = []
    for i, who in enumerate((ann, bob, ann)):
        s = base + timedelta(hours=i)
        made.append(_call(app, "create_time_entry", SLUG, task,
                          {"started_at": s, "ended_at": s + timedelta(minutes=30)},
                          principal_sub=who).public_id)
    every = _call(app, "list_time_entries", SLUG, start=base, end=base + timedelta(hours=2))
    assert [x.public_id for x in every] == made
    anns = _call(app, "list_time_entries", SLUG, start=base,
                 end=base + timedelta(hours=2), principal_sub=ann)
    assert [x.public_id for x in anns] == [made[0], made[2]]
    edge = _call(app, "list_time_entries", SLUG, start=base + timedelta(hours=1),
                 end=base + timedelta(hours=1))
    assert [x.public_id for x in edge] == [made[1]]
    assert [x.public_id for x in _call(app, "list_task_time_entries", SLUG, task)] == made
    assert _call(app, "list_task_time_entries", SLUG, "nope") == []


# --------------------------------------------------------------------------- #
# guard 7827c32d: non-conforming slugs, partition collisions
# --------------------------------------------------------------------------- #
def _legacy_project(app, slug):
    """A project whose slug predates the create-time rule (the HTTP create
    refuses it now); the storage layer does not re-validate slugs."""
    with app.app_context():
        app.storage.create_project({"slug": slug, "name": "legacy"})


def test_non_conforming_slug_is_refused_for_every_time_method(app, client, project):
    bad = "a#OWN#q"
    _legacy_project(app, bad)
    sub, tid, now = _sub(), str(uuid.uuid4()), datetime.now(timezone.utc)
    calls = [
        ("start_timer", (bad, tid), {"principal_sub": sub, "actor_kind": HUMAN}),
        ("stop_timer", (bad, tid), {"principal_sub": sub}),
        ("get_time_entry", (bad, tid), {}),
        ("list_time_entries", (bad,), {"start": now, "end": now}),
        ("list_time_entries", (bad,), {"start": now, "end": now, "principal_sub": sub}),
        ("list_task_time_entries", (bad, tid), {}),
        ("create_time_entry", (bad, tid, {"started_at": now, "ended_at": now}),
         {"principal_sub": sub}),
        ("update_time_entry", (bad, tid, {}), {"expected_version": 1}),
        ("delete_time_entry", (bad, tid), {"expected_version": 1}),
    ]
    for name, args, kw in calls:
        with pytest.raises(InvalidInput):
            _call(app, name, *args, **kw)


def test_legacy_hash_slug_cannot_read_a_conforming_projects_tasks(app, client, project):
    """The reproduced collision: legacy slug ``a#OWN#q`` and conforming slug
    ``a`` whose task owner is ``q#TUSER#<sub>``. On DynamoDB the task's
    ``GSI2PK`` (``P#a#OWN#q#TUSER#<sub>``) equals the time-entry partition of
    ``(a#OWN#q, <sub>)``. The legacy slug is refused outright, and the
    conforming project's time reads keep only its own time entries."""
    sub = _sub()
    _legacy_project(app, "a#OWN#q")
    client.post("/api/v1/projects", json={"slug": "a", "name": "A"})
    tid = _task(client, slug="a")
    r = client.patch(f"/api/v1/projects/a/tasks/{tid}", json={"owner": f"q#TUSER#{sub}"})
    assert r.status_code == 200, r.get_json()
    if app._backend == "dynamodb":
        assert K.gsi2_owner_pk("a", f"q#TUSER#{sub}") == K.gsi2_time_user_pk("a#OWN#q", sub)
    far = datetime(2000, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(InvalidInput):
        _call(app, "list_time_entries", "a#OWN#q", start=far,
              end=datetime(2100, 1, 1, tzinfo=timezone.utc), principal_sub=sub)
    # The conforming project reads exactly its own entries for the person.
    s, e = _span()
    mine = _call(app, "create_time_entry", "a", tid,
                 {"started_at": s, "ended_at": e}, principal_sub=sub)
    got = _call(app, "list_time_entries", "a", start=far,
                end=datetime(2100, 1, 1, tzinfo=timezone.utc), principal_sub=sub)
    assert [x.public_id for x in got] == [mine.public_id]


# --------------------------------------------------------------------------- #
# deletes stop timers
# --------------------------------------------------------------------------- #
def test_delete_task_stops_every_running_timer(app, client, project):
    task, other = _task(client), _task(client)
    subs = [_sub() for _ in range(TIMER_MAX_RUNNERS_PER_TASK)]
    entries = [_start(app, task, s) for s in subs]  # the worst case: 10 runners
    r = client.delete(f"/api/v1/projects/{SLUG}/tasks/{task}")
    assert r.status_code == 204, r.get_json()
    for s, e in zip(subs, entries):
        assert _running(app, s) is None
        got = _call(app, "get_time_entry", SLUG, e.public_id)
        assert got.ended_at is not None and got.task_pubid == task
        assert _start(app, other, s).is_new  # the slot is free again
    if app._backend == "dynamodb":
        assert _raw_items(app, K.pk(SLUG), K.task_running_sk(task)) == []


def test_delete_project_frees_the_slot(app, client, project):
    task, sub = _task(client), _sub()
    _start(app, task, sub)
    assert client.delete(f"/api/v1/projects/{SLUG}").status_code == 204
    assert _running(app, sub) is None
    if app._backend == "dynamodb":
        assert _raw_items(app, K.timer_pk(sub)) == []
    client.post("/api/v1/projects", json={"slug": "next", "name": "N"})
    assert _start(app, _task(client, slug="next"), sub, slug="next").is_new


def test_stranded_sentinel_and_entry_block_neither_start_nor_stop(app, client, project):
    """An interrupted delete_project, then the slug reused: on DynamoDB the old
    sentinel, TE# and TRUN# items survive under the old project_public_id; on
    Postgres the cascade removed them. Same observable behaviour."""
    task, sub = _task(client), _sub()
    old = _start(app, task, sub)
    if app._backend == "dynamodb":
        # Part-done delete: the META (and the task) went, the time items stayed.
        app._dynamo_table.delete_item(Key={"PK": K.pk(SLUG), "SK": K.project_sk()})
        app._dynamo_table.delete_item(Key={"PK": K.pk(SLUG), "SK": K.task_sk(task)})
        assert _raw_items(app, K.timer_pk(sub))  # the sentinel is stranded
    else:
        assert client.delete(f"/api/v1/projects/{SLUG}").status_code == 204
    assert _running(app, sub) is None
    client.post("/api/v1/projects", json={"slug": SLUG, "name": "again"})
    new_task = _task(client)
    fresh = _start(app, new_task, sub)
    assert fresh.is_new and _running(app, sub).public_id == fresh.public_id
    far = datetime(2000, 1, 1, tzinfo=timezone.utc)
    seen = _call(app, "list_time_entries", SLUG, start=far,
                 end=datetime(2100, 1, 1, tzinfo=timezone.utc))
    assert [x.public_id for x in seen] == [fresh.public_id]
    with pytest.raises(NotFound):
        _call(app, "get_time_entry", SLUG, old.public_id)
    # The stranded entry sits in the reused slug's GSI1 (old task) and GSI2
    # (this person) partitions on DynamoDB: both readers drop it.
    mine = _call(app, "list_time_entries", SLUG, start=far,
                 end=datetime(2100, 1, 1, tzinfo=timezone.utc), principal_sub=sub)
    assert [x.public_id for x in mine] == [fresh.public_id]
    assert _call(app, "list_task_time_entries", SLUG, task) == []
    stopped = _call(app, "stop_timer", SLUG, fresh.public_id, principal_sub=sub)
    assert stopped.ended_at is not None


def test_stale_trun_is_overwritten_not_skipped(app, client, project):
    if app._backend != "dynamodb":
        pytest.skip("TRUN# is a DynamoDB item; Postgres has no twin to corrupt")
    task = _task(client)
    stale = [f"{_sub()}#{uuid.uuid4()}" for _ in range(TIMER_MAX_RUNNERS_PER_TASK)]
    app._dynamo_table.put_item(Item={
        "PK": K.pk(SLUG), "SK": K.task_running_sk(task), "type": "task_running",
        "project_public_id": str(uuid.uuid4()), "runners": set(stale), "rv": 7})
    sub = _sub()
    e = _start(app, task, sub)
    item = _raw_items(app, K.pk(SLUG), K.task_running_sk(task))[0]
    assert item["runners"] == {f"{sub}#{e.public_id}"}
    assert int(item["rv"]) == 8


def test_phantom_runners_do_not_count_against_the_cap(app, client, project):
    if app._backend != "dynamodb":
        pytest.skip("phantom runners are a TRUN# state; Postgres counts rows")
    task = _task(client)
    with app.app_context():
        pid = app.storage.get_project(SLUG).public_id
    phantoms = [f"{_sub()}#{uuid.uuid4()}" for _ in range(TIMER_MAX_RUNNERS_PER_TASK)]
    app._dynamo_table.put_item(Item={
        "PK": K.pk(SLUG), "SK": K.task_running_sk(task), "type": "task_running",
        "project_public_id": pid, "runners": set(phantoms), "rv": 3})
    assert _start(app, task, _sub()).is_new


# --------------------------------------------------------------------------- #
# races
# --------------------------------------------------------------------------- #
def _race(n, fn):
    barrier = threading.Barrier(n)
    out, guard = [], threading.Lock()

    def worker(i):
        barrier.wait(timeout=10)
        try:
            res = fn(i)
        except Exception as exc:  # noqa: BLE001 - recorded and asserted on
            res = exc
        with guard:
            out.append(res)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(out) == n
    return out


def test_concurrent_starts_for_one_person_leave_one_running(app, client, project):
    tasks = [_task(client) for _ in range(4)]
    sub = _sub()
    out = _race(4, lambda i: _start(app, tasks[i], sub))
    wins = [o for o in out if not isinstance(o, Exception)]
    losses = [o for o in out if isinstance(o, Exception)]
    assert len(wins) == 1, out
    assert all(isinstance(x, TimerRunning) for x in losses), losses
    assert _running(app, sub).public_id == wins[0].public_id
    if app._backend == "postgres":
        with app.app_context():
            n = db.session.execute(sa.select(sa.func.count()).select_from(TimeEntry)
                                   .where(TimeEntry.ended_at.is_(None))).scalar_one()
    else:
        n = sum(1 for it in _raw_items(app, K.pk(SLUG), K.time_entry_prefix())
                if not it.get("ended_at"))
    assert n == 1


def test_concurrent_switches_for_one_person_leave_one_running(app, client, project):
    n = 6  # past the old Postgres budget of 3 (reviewer P2, parity)
    tasks = [_task(client) for _ in range(n + 1)]
    sub = _sub()
    _start(app, tasks[0], sub)
    out = _race(n, lambda i: _start(app, tasks[i + 1], sub, switch=True))
    assert not [o for o in out if isinstance(o, Exception)], out
    running = [e for t in tasks for e in _call(app, "list_task_time_entries", SLUG, t)
               if e.ended_at is None]
    assert len(running) == 1
    assert _running(app, sub).public_id == running[0].public_id


def test_runner_cap_is_exact_under_a_race(app, client, project):
    task = _task(client)
    n = TIMER_MAX_RUNNERS_PER_TASK + 1
    out = _race(n, lambda i: _start(app, task, _sub()))
    wins = [o for o in out if not isinstance(o, Exception)]
    losses = [o for o in out if isinstance(o, Exception)]
    assert len(wins) == TIMER_MAX_RUNNERS_PER_TASK, out
    assert len(losses) == 1 and type(losses[0]) is Conflict, losses


def test_start_racing_delete_task_leaves_nothing_running(app, client, project):
    for _ in range(3):
        task, sub = _task(client), _sub()

        def go(i, task=task, sub=sub):
            if i == 0:
                return client.delete(f"/api/v1/projects/{SLUG}/tasks/{task}").status_code
            return _start(app, task, sub)

        out = _race(2, go)
        assert 204 in out, out
        other = [o for o in out if o != 204][0]
        assert isinstance(other, NotFound) or other.is_new, out
        assert _running(app, sub) is None


def test_timer_running_message_names_no_entry(app, client, project):
    """Money adjacency (ACCESS-11): the 409 text must not reveal the running
    entry, which may live in a project the caller has no billing on."""
    a, b, sub = _task(client), _task(client), _sub()
    run = _start(app, a, sub)
    with pytest.raises(TimerRunning) as ei:
        _start(app, b, sub)
    text = str(ei.value)
    for leak in (run.public_id, run.task_pubid, run.project, sub):
        assert leak not in text


def test_create_entry_retries_a_transaction_conflict(app, client, project, monkeypatch):
    """A TransactionConflict on the task (it is merely being updated) is not a
    404 on DynamoDB: Postgres's KEY SHARE would simply succeed (parity)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB cancellation classification")
    from app.storage.errors import Conflict as _C
    task, sub = _task(client), _sub()
    real = app.storage._transact_raw
    calls = {"n": 0}

    def flaky(actions):
        calls["n"] += 1
        if calls["n"] == 1:
            exc = _C("transaction condition failed")
            exc.cancellation_reasons = [{"Code": "None"}, {"Code": "TransactionConflict"}]
            raise exc
        return real(actions)

    monkeypatch.setattr(app.storage, "_transact_raw", flaky)
    s, e = _span()
    dto = _call(app, "create_time_entry", SLUG, task,
                {"started_at": s, "ended_at": e}, principal_sub=sub)
    assert dto.task_pubid == task and calls["n"] == 2


def test_partial_delete_project_keeps_h9_and_stays_stoppable(app, client, project,
                                                              monkeypatch):
    """Reliability P1-1: a budget-limited delete_project that stops part-way
    must not free the person's slot while their entry still runs."""
    if app._backend != "dynamodb":
        pytest.skip("Postgres deletes a project in one transaction")
    import app.storage.dynamo as dyn
    client.post("/api/v1/projects", json={"slug": "other", "name": "O"})
    task, elsewhere, sub = _task(client), _task(client, slug="other"), _sub()
    run = _start(app, task, sub)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_BUDGET_S", -1.0)
    assert client.delete(f"/api/v1/projects/{SLUG}").status_code == 503
    # The TASK# chunk went; the entry and its sentinel did not.
    assert _running(app, sub).public_id == run.public_id
    with pytest.raises(TimerRunning):
        _start(app, elsewhere, sub, slug="other")
    assert _call(app, "stop_timer", SLUG, run.public_id,
                 principal_sub=sub).ended_at is not None
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_BUDGET_S", 10.0)
    assert client.delete(f"/api/v1/projects/{SLUG}").status_code == 204
    assert _start(app, elsewhere, sub, slug="other").is_new


def test_sentinel_naming_another_entry_never_blocks_stop_or_delete(app, client, project):
    """A sentinel that moved on (an interrupted delete, an import) must never
    make a stop, an entry delete or a task delete impossible."""
    if app._backend != "dynamodb":
        pytest.skip("the sentinel is a DynamoDB item")
    a, sub = _task(client), _sub()

    def orphan():
        e = _start(app, a, sub)
        app._dynamo_table.update_item(
            Key={"PK": K.timer_pk(sub), "SK": K.timer_sk()},
            UpdateExpression="SET entry_id = :o",
            ExpressionAttributeValues={":o": str(uuid.uuid4())})
        return e

    e = orphan()
    assert _call(app, "stop_timer", SLUG, e.public_id,
                 principal_sub=sub).ended_at is not None
    app._dynamo_table.delete_item(Key={"PK": K.timer_pk(sub), "SK": K.timer_sk()})
    e = orphan()
    _call(app, "delete_time_entry", SLUG, e.public_id, expected_version=1)
    app._dynamo_table.delete_item(Key={"PK": K.timer_pk(sub), "SK": K.timer_sk()})
    e = orphan()
    assert client.delete(f"/api/v1/projects/{SLUG}/tasks/{a}").status_code == 204
    assert _call(app, "get_time_entry", SLUG, e.public_id).ended_at is not None
    # The moved-on sentinel was left alone.
    assert _raw_items(app, K.timer_pk(sub))


def test_malformed_sentinel_does_not_lock_the_person_out(app, client, project):
    if app._backend != "dynamodb":
        pytest.skip("the sentinel is a DynamoDB item")
    task, sub = _task(client), _sub()
    app._dynamo_table.put_item(Item={"PK": K.timer_pk(sub), "SK": K.timer_sk(),
                                     "type": "timer"})
    assert _running(app, sub) is None
    assert _start(app, task, sub).is_new


def test_start_racing_a_terminal_status_change(app, client, project):
    """The refused half of the TIME-2 gate note: a start that loses to a move
    into a terminal status is refused (the winning half is TIME-5's stopper)."""
    for _ in range(3):
        task, sub = _task(client), _sub()

        def go(i, task=task, sub=sub):
            if i == 0:
                return client.post(f"/api/v1/projects/{SLUG}/tasks/{task}/status",
                                   json={"status": "cancelled"}).status_code
            return _start(app, task, sub)

        out = _race(2, go)
        assert 200 in out, out
        other = [o for o in out if o != 200][0]
        assert type(other) is Conflict or other.is_new, out


def test_timer_start_racing_delete_is_refused_and_holds_no_sentinel(app, client, project,
                                                                    monkeypatch):
    """Reliability re-verify, then f59957e9: a start racing delete_project's
    sweep used to land after the snapshot, so the sweep had to keep its
    sentinel. Now the delete marks META first, so that start is refused (404)
    and holds no sentinel; the delete finishes in one call and leaves none."""
    if app._backend != "dynamodb":
        pytest.skip("Postgres deletes a project in one transaction")
    import app.storage.dynamo as dyn
    task, sub = _task(client), _sub()
    first = _start(app, task, sub)          # gives the sweep a TE# to read
    _call(app, "stop_timer", SLUG, first.public_id, principal_sub=sub)
    late = {}
    real = app.storage._has_children

    def racing(pk):
        if not late:
            with pytest.raises(NotFound):
                _start(app, task, sub)       # the delete has marked META
            late["refused"] = True
        return real(pk)

    monkeypatch.setitem(vars(app.storage), "_has_children", racing)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_MAX_SWEEPS", 2)
    assert client.delete(f"/api/v1/projects/{SLUG}").status_code == 204
    assert late == {"refused": True}
    assert _raw_items(app, K.timer_pk(sub)) == []


def test_entry_started_after_the_sweep_snapshot_keeps_its_sentinel(app, client, project,
                                                                  monkeypatch):
    """Reliability re-verify (H9), kept as defence in depth (reviewer P2-2): a
    running entry and its sentinel that reach the partition after the page of
    entries being deleted was read (written here straight to DynamoDB, past the
    META guard) are not in that page, so its sentinel must not be dropped."""
    if app._backend != "dynamodb":
        pytest.skip("Postgres deletes a project in one transaction")
    import app.storage.dynamo as dyn
    task, sub = _task(client), _sub()
    first = _start(app, task, sub)          # gives the sweep a TE# to read
    _call(app, "stop_timer", SLUG, first.public_id, principal_sub=sub)
    st = app.storage
    late = {}
    real_children = st._has_children
    real = st._batch_delete
    real_send = st._client.transact_write_items

    def build(pk):
        if not late:
            # Build a real start's transaction while its task still exists.
            def capture(**kw2):
                late["items"] = kw2["TransactItems"]
                raise _Captured
            monkeypatch.setitem(vars(st._client), "transact_write_items", capture)
            try:
                with pytest.raises(_Captured):
                    _start(app, task, sub)
            finally:
                monkeypatch.delitem(vars(st._client), "transact_write_items")
        return real_children(pk)

    def racing(slug, pid, pk, sks, *a, **kw):
        if "items" in late and any(sk.startswith("TE#") for sk in sks):
            # Send it with no guard after this TE# page was read, before it is
            # deleted: the new entry is not in the page.
            # Only the entry and its sentinel, unconditionally: the task the
            # start checked is already gone by now.
            items = []
            for x in late.pop("items"):
                (op, body), = x.items()
                key = body.get("Item") or body.get("Key")
                if op == "Put" and (key["SK"]["S"].startswith("TE#")
                                    or key["PK"]["S"].startswith("PRINCIPAL#")):
                    items.append({"Put": {"TableName": body["TableName"],
                                          "Item": body["Item"]}})
            assert len(items) == 2, late
            real_send(TransactItems=items)
            late["sent"] = True
        return real(slug, pid, pk, sks, *a, **kw)

    monkeypatch.setitem(vars(st), "_has_children", build)
    monkeypatch.setitem(vars(st), "_batch_delete", racing)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_MAX_SWEEPS", 2)
    assert client.delete(f"/api/v1/projects/{SLUG}").status_code == 503
    monkeypatch.delitem(vars(st), "_batch_delete")
    monkeypatch.delitem(vars(st), "_has_children")
    assert late.get("sent")
    sent = _raw_items(app, K.timer_pk(sub))
    assert sent, "the sentinel of an entry outside the snapshot was dropped"
    entry = _raw_items(app, K.pk(SLUG), K.time_entry_sk(sent[0]["entry_id"]))
    assert entry and not entry[0].get("ended_at")
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_MAX_SWEEPS", 5)
    assert client.delete(f"/api/v1/projects/{SLUG}").status_code == 204
    assert _raw_items(app, K.timer_pk(sub)) == []


class _Captured(Exception):
    pass
