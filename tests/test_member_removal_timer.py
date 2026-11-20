"""cfd836f3 (human decision 2026-11-19): removing a person's membership of a
project STOPS their running timer on that project in the SAME transaction as
the removal, on BOTH backends (the parametrised ``app`` fixture).

The contract is ``remove_member`` / ``start_timer(require_member=True)`` in
``app/storage/base.py``; the HTTP side (``/me/timer`` hiding, the
``spec-readers`` stop) is in ``tests/test_timers_api.py``.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.storage import timers as T
from app.storage.errors import MemberChanged, NotFound
from tests.test_timers_storage import (
    SLUG,
    _backdate,
    _call,
    _race,
    _running,
    _start,
    _sub,
    _task,
)


def _hold_until_a_lock_waiter(timeout: float = 10.0) -> bool:
    """Postgres only: return once another session of this database is waiting
    on a lock (the transaction we hold is blocking it), or after ``timeout``.
    Replaces a fixed sleep, so a slow runner cannot commit before the other
    side has reached its lock (gates: that would turn into a spurious 404)."""
    import time

    import sqlalchemy as sa

    from app.extensions import db
    deadline = time.monotonic() + timeout
    # AUTOCOMMIT: pg_stat_activity is a snapshot cached for the life of a
    # transaction, so polling inside one would keep re-reading the first view.
    with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        while time.monotonic() < deadline:
            waiting = conn.execute(sa.text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                "current_database() AND wait_event_type = 'Lock'")).scalar()
            if waiting:
                return True
            time.sleep(0.02)
    return False


def _member(app, sub, slug=SLUG, role="staff"):
    return _call(app, "add_member", slug, sub, None, role)


def _entry(app, eid, slug=SLUG):
    return _call(app, "get_time_entry", slug, eid)


@pytest.mark.parametrize("how", ["unconditional", "expected"])
def test_removal_stops_their_timer_here_and_only_here(app, client, project, how):
    client.post("/api/v1/projects", json={"slug": "other", "name": "O"})
    gone, stays, elsewhere = _sub(), _sub(), _sub()
    for s in (gone, stays, elsewhere):
        _member(app, s)
    task, other_task = _task(client), _task(client, slug="other")
    mine = _start(app, task, gone)
    theirs = _start(app, task, stays)
    away = _start(app, other_task, elsewhere, slug="other")
    kw = {"expected": _call(app, "get_membership", SLUG, gone)} if how == "expected" else {}
    _call(app, "remove_member", SLUG, gone, **kw)
    assert _call(app, "get_membership", SLUG, gone) is None
    assert _running(app, gone) is None
    closed = _entry(app, mine.public_id)
    assert closed.ended_at is not None and closed.ended_at >= closed.started_at
    assert closed.source == "manual" and closed.version == mine.version + 1
    # Another person's timer on the same task is untouched.
    assert _running(app, stays).public_id == theirs.public_id
    # A member whose timer runs in ANOTHER project keeps it on removal here.
    _call(app, "remove_member", SLUG, elsewhere)
    assert _running(app, elsewhere).public_id == away.public_id
    # The task's runner index no longer counts the removed person: they can be
    # re-added and start again, and the task still allows its other runner.
    _member(app, gone)
    again = _start(app, task, gone, require_member=True)
    assert again.is_new and again.public_id != mine.public_id


def test_member_changed_stops_nothing(app, client, project):
    sub = _sub()
    stale = _member(app, sub)
    task = _task(client)
    e = _start(app, task, sub)
    _member(app, sub, role="manager")   # changed after the "read"
    with pytest.raises(MemberChanged):
        _call(app, "remove_member", SLUG, sub, expected=stale)
    assert _call(app, "get_membership", SLUG, sub).role == "manager"
    assert _running(app, sub).public_id == e.public_id


def test_expected_none_writes_nothing(app, client, project):
    """``expected=None`` means "I read it as absent": nothing is written, the
    timer included (base.py contract)."""
    sub, task = _sub(), _task(client)
    e = _start(app, task, sub)   # a non-member's timer (storage allows it)
    _call(app, "remove_member", SLUG, sub, expected=None)
    assert _running(app, sub).public_id == e.public_id


@pytest.mark.parametrize("how", ["unconditional", "expected_absent"])
def test_removing_an_absent_member_still_stops_their_timer_here(app, client,
                                                               project, how):
    """Already absent (e.g. removed before this change, or a concurrent remover
    won): the removal is still the idempotent no-op on the membership, and it
    still leaves no timer of theirs running here."""
    sub, task = _sub(), _task(client)
    stale = _member(app, sub)
    _call(app, "remove_member", SLUG, sub)
    e = _start(app, task, sub)   # a non-member's timer (storage allows it)
    kw = {"expected": stale} if how == "expected_absent" else {}
    _call(app, "remove_member", SLUG, sub, **kw)
    assert _running(app, sub) is None
    assert _entry(app, e.public_id).ended_at is not None


def test_removal_closes_a_forgotten_timer_at_the_cap(app, client, project):
    sub, task = _sub(), _task(client)
    _member(app, sub)
    e = _start(app, task, sub)
    _backdate(app, SLUG, e.public_id,
              T.now() - T.timer_max() - timedelta(hours=3))
    _call(app, "remove_member", SLUG, sub)
    closed = _entry(app, e.public_id)
    assert closed.source == "cap"
    assert closed.ended_at - closed.started_at == T.timer_max()


def test_member_checked_start_refuses_a_non_member(app, client, project):
    sub, task = _sub(), _task(client)
    with pytest.raises(NotFound):
        _start(app, task, sub, require_member=True)
    assert _running(app, sub) is None
    _member(app, sub)
    assert _start(app, task, sub, require_member=True).is_new


def test_non_uuid_member_removal_is_unchanged(app, client, project):
    """A non-Cognito principal (an enrolment slug) can never hold a timer: its
    removal stays the plain delete on both backends."""
    _member(app, "agent-slug", role="writer")
    _call(app, "remove_member", SLUG, "agent-slug")
    assert _call(app, "get_membership", SLUG, "agent-slug") is None
    _call(app, "remove_member", SLUG, "agent-slug")   # idempotent


@pytest.mark.parametrize("round_", range(4))
def test_removal_racing_a_member_checked_start_never_leaves_a_timer(app, client,
                                                                   project, round_):
    """Whichever commits first, no timer of the removed person runs here
    afterwards: a start that commits first is closed by the removal; a removal
    that commits first makes the start refuse (404)."""
    sub, task = _sub(), _task(client)
    _member(app, sub)

    def go(i):
        if i == 0:
            return _start(app, task, sub, require_member=True)
        return _call(app, "remove_member", SLUG, sub)

    out = _race(2, go)
    unexpected = [o for o in out if isinstance(o, Exception)
                  and not isinstance(o, NotFound)]
    assert not unexpected, out
    assert _call(app, "get_membership", SLUG, sub) is None
    assert _running(app, sub) is None, out


# --------------------------------------------------------------------------- #
# Deterministic interleavings (the race test above may not hit them)
# --------------------------------------------------------------------------- #
def test_a_start_landing_inside_the_removal_is_closed_by_it(app, client, project,
                                                           monkeypatch):
    """The start commits AFTER the removal began and BEFORE it commits.

    DynamoDB: the start commits between the removal's sentinel read and its
    transaction; the removal's sentinel ConditionCheck cancels it and the
    retry closes the new entry. Postgres: a start holding the membership row
    (FOR KEY SHARE, as ``start_timer(require_member=True)`` takes it) makes
    the removal's DELETE wait; the stopper then sees the committed entry."""
    import threading
    import time

    sub, task = _sub(), _task(client)
    _member(app, sub)
    if app._backend == "dynamodb":
        storage = app.storage
        real = storage._sentinel_state
        state = {"done": False}

        def read_then_start(s):
            out = real(s)
            if not state["done"]:
                state["done"] = True
                state["entry"] = storage.start_timer(
                    SLUG, task, principal_sub=sub, actor_kind=T.ACTOR_HUMAN,
                    require_member=True).result
            return out

        monkeypatch.setattr(storage, "_sentinel_state", read_then_start)
        _call(app, "remove_member", SLUG, sub)
        monkeypatch.undo()
        eid = state["entry"].public_id
    else:
        import sqlalchemy as sa

        from app.extensions import db
        from app.models import Project, ProjectMember, Task, TimeEntry
        locked, box, waited = threading.Event(), {}, []

        def start_holding_the_member_lock():
            with app.app_context():
                pid = db.session.execute(
                    sa.select(Project.id).where(Project.slug == SLUG)).scalar_one()
                db.session.execute(
                    sa.select(ProjectMember.id).where(
                        ProjectMember.project_id == pid,
                        ProjectMember.principal_sub == sub)
                    .with_for_update(read=True, key_share=True)).one()
                tid = db.session.execute(
                    sa.select(Task.id).where(Task.public_id == task)).scalar_one()
                at = T.now()
                row = TimeEntry(project_id=pid, task_id=tid, task_public_id=task,
                                principal_sub=sub, started_at=at, ended_at=None,
                                source="manual", version=1, created_at=at,
                                updated_at=at)
                db.session.add(row)
                db.session.flush()
                box["eid"] = str(row.public_id)
                locked.set()
                waited.append(_hold_until_a_lock_waiter())   # the other side waits on us
                db.session.commit()

        t = threading.Thread(target=start_holding_the_member_lock)
        t.start()
        assert locked.wait(10)
        _call(app, "remove_member", SLUG, sub)
        t.join(10)
        assert waited == [True]   # the removal really waited on the lock
        eid = box["eid"]
    assert _call(app, "get_membership", SLUG, sub) is None
    assert _running(app, sub) is None
    assert _entry(app, eid).ended_at is not None


def test_a_removal_landing_inside_the_start_makes_it_refuse(app, client, project,
                                                           monkeypatch):
    """The removal commits after the start's membership read and before its
    write. DynamoDB: the start's membership ConditionCheck cancels it and the
    retry's read answers 404. Postgres: the removal holds the membership row,
    so the start's FOR KEY SHARE waits and then finds it gone (404)."""
    import threading
    import time

    sub, task = _sub(), _task(client)
    _member(app, sub)
    if app._backend == "dynamodb":
        storage = app.storage
        real = storage._start_plan
        state = {"done": False}

        def plan_then_remove(*a, **kw):
            out = real(*a, **kw)
            if not state["done"]:
                state["done"] = True
                storage.remove_member(SLUG, sub)
            return out

        monkeypatch.setattr(storage, "_start_plan", plan_then_remove)
        with pytest.raises(NotFound):
            _start(app, task, sub, require_member=True)
        monkeypatch.undo()
        assert state["done"]
    else:
        import sqlalchemy as sa

        from app.extensions import db
        from app.models import Project, ProjectMember
        deleted, waited = threading.Event(), []

        def remove_slowly():
            with app.app_context():
                pid = db.session.execute(
                    sa.select(Project.id).where(Project.slug == SLUG)).scalar_one()
                db.session.execute(sa.delete(ProjectMember).where(
                    ProjectMember.project_id == pid,
                    ProjectMember.principal_sub == sub))
                deleted.set()
                waited.append(_hold_until_a_lock_waiter())   # the other side waits on us
                db.session.commit()

        t = threading.Thread(target=remove_slowly)
        t.start()
        assert deleted.wait(10)
        with pytest.raises(NotFound):
            _start(app, task, sub, require_member=True)
        t.join(10)
        assert waited == [True]   # the start really waited on the lock
    assert _running(app, sub) is None
    assert _call(app, "list_task_time_entries", SLUG, task) == []


# --------------------------------------------------------------------------- #
# The automatic start (TIME-5) is member-checked too (reliability/reviewer gates)
# --------------------------------------------------------------------------- #
@pytest.fixture
def member_mover(monkeypatch):
    """The request's mover is the verified human ``who["sub"]``. Since
    aa9c96e0 every starter is member-checked, however they read the project."""
    who = {"sub": _sub()}
    monkeypatch.setattr(T, "auto_starter", lambda: (who["sub"], "Ann"))
    return who


def _move(client, task, status="in_progress"):
    r = client.post(f"/api/v1/projects/{SLUG}/tasks/{task}/status",
                    json={"status": status})
    assert r.status_code == 200, r.get_json()


def test_auto_start_needs_the_membership_when_that_is_how_the_mover_sees(
        app, client, project, member_mover):
    task = _task(client)
    _move(client, task)                       # not a member: the move commits,
    assert _running(app, member_mover["sub"]) is None   # no timer
    _move(client, task, "todo")
    _member(app, member_mover["sub"])
    _move(client, task)
    run = _running(app, member_mover["sub"])
    assert run is not None and run.task_pubid == task and run.source == "auto"


def test_auto_start_for_a_mover_who_sees_every_project_needs_a_membership_too(
        app, client, project, member_mover):
    """aa9c96e0 (human decision 2026-11-19): a person who reads every project
    (a global admin, or anyone with isolation off -- the test app runs with
    isolation off) moves the task, but without a membership no timer starts."""
    from flask import current_app
    with app.app_context():
        assert not current_app.config.get("PROJECT_ISOLATION_ENFORCED")
    task = _task(client)
    _move(client, task)
    assert _running(app, member_mover["sub"]) is None
    assert _call(app, "list_task_time_entries", SLUG, task) == []


def test_a_removal_landing_inside_an_auto_start_leaves_no_timer(
        app, client, project, member_mover, monkeypatch):
    """The removal commits after the status change read the membership and
    before it commits. DynamoDB: the status transaction's membership
    ConditionCheck cancels it; the retry skips the start. Postgres: the removal
    holds the membership row, the auto-start's FOR KEY SHARE waits and then
    finds no row. Either way the MOVE commits and no timer runs."""
    import threading
    import time

    sub, task = member_mover["sub"], _task(client)
    _member(app, sub)
    if app._backend == "dynamodb":
        storage = app.storage
        real = storage._timer_status_actions
        state = {"done": False}

        def actions_then_remove(*a, **kw):
            out = real(*a, **kw)
            if not state["done"] and out:
                state["done"] = True
                storage.remove_member(SLUG, sub)
            return out

        monkeypatch.setattr(storage, "_timer_status_actions", actions_then_remove)
        _move(client, task)
        monkeypatch.undo()
        assert state["done"]
    else:
        import sqlalchemy as sa

        from app.extensions import db
        from app.models import Project, ProjectMember
        deleted, waited = threading.Event(), []

        def remove_slowly():
            with app.app_context():
                pid = db.session.execute(
                    sa.select(Project.id).where(Project.slug == SLUG)).scalar_one()
                db.session.execute(sa.delete(ProjectMember).where(
                    ProjectMember.project_id == pid,
                    ProjectMember.principal_sub == sub))
                deleted.set()
                waited.append(_hold_until_a_lock_waiter())   # the other side waits on us
                db.session.commit()

        t = threading.Thread(target=remove_slowly)
        t.start()
        assert deleted.wait(10)
        _move(client, task)
        t.join(10)
        assert waited == [True]   # the auto-start really waited on the lock
    assert _call(app, "get_task", SLUG, task).status.value == "in_progress"
    assert _running(app, sub) is None
    assert _call(app, "list_task_time_entries", SLUG, task) == []


def test_the_start_membership_lock_is_for_key_share():
    """The lock mode the race argument rests on (reliability P2): FOR KEY
    SHARE conflicts with a DELETE but not with a role UPDATE."""
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    from app.models import ProjectMember
    sql = str(sa.select(ProjectMember.id).with_for_update(read=True, key_share=True)
              .compile(dialect=postgresql.dialect()))
    assert sql.rstrip().endswith("FOR KEY SHARE"), sql
