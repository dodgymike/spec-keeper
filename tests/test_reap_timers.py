"""TIME-6: ``flask reap-timers`` closes running timers past the cap
(``TIMER_MAX_HOURS``) with ``source=cap``, idempotently, on BOTH backends (the
parametrised ``app`` fixture), through ``stop_timer(..., cap_only=True)``.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from app.extensions import db
from app.storage import timers as T

from .test_timers_storage import SLUG, _backdate, _call, _running, _start, _sub, _task

pytestmark = pytest.mark.usefixtures("project")


def _reap(app, *args):
    return app.test_cli_runner().invoke(args=["reap-timers", *args])


def _entry(app, eid, slug=SLUG):
    return _call(app, "get_time_entry", slug, eid)


def _member(app, sub, slug=SLUG):
    return _call(app, "add_member", slug, sub, None, "writer")


def _forgotten(app, client, *, hours_ago, member=True):
    """A running timer that started ``hours_ago`` hours ago."""
    sub = _sub()
    if member:
        _member(app, sub)
    task = _task(client)
    entry = _start(app, task, sub)
    started = T.now() - timedelta(hours=hours_ago)
    _backdate(app, SLUG, entry.public_id, started)
    return sub, entry.public_id, started


def test_closes_a_timer_past_the_cap_at_the_cap(app, client):
    sub, eid, started = _forgotten(app, client, hours_ago=20)
    r = _reap(app)
    assert r.exit_code == 0, r.output
    assert "demo: 1 timer(s) closed at the cap" in r.output
    assert "total: 1 timer(s)" in r.output
    e = _entry(app, eid)
    assert e.source == "cap"
    assert e.version == 2  # stored, not only capped on read
    assert abs((e.ended_at - (started + T.timer_max())).total_seconds()) < 1
    assert _running(app, sub) is None


def test_is_idempotent(app, client):
    _sub_, eid, _ = _forgotten(app, client, hours_ago=20)
    assert "total: 1 timer(s)" in _reap(app).output
    again = _reap(app)
    assert again.exit_code == 0, again.output
    assert "total: 0 timer(s)" in again.output
    assert _entry(app, eid).version == 2


def test_leaves_a_timer_under_the_cap_running(app, client):
    sub, eid, _ = _forgotten(app, client, hours_ago=1)
    r = _reap(app)
    assert r.exit_code == 0, r.output
    assert "total: 0 timer(s)" in r.output
    assert _entry(app, eid).ended_at is None
    assert _running(app, sub).public_id == eid


def test_member_timer_older_than_the_lookback_is_still_closed(app, client):
    _s, eid, _ = _forgotten(app, client, hours_ago=24 * 60)
    r = _reap(app, "--lookback-hours", "1")
    assert r.exit_code == 0, r.output
    assert "total: 1 timer(s)" in r.output
    assert _entry(app, eid).version == 2


def test_non_member_timer_found_through_the_lookback_window(app, client):
    _s, eid, _ = _forgotten(app, client, hours_ago=20, member=False)
    r = _reap(app)
    assert "total: 1 timer(s)" in r.output, r.output
    assert _entry(app, eid).version == 2


def test_non_member_timer_older_than_the_lookback_is_left(app, client):
    """The documented limit: only members are checked at any age."""
    _s, eid, _ = _forgotten(app, client, hours_ago=24 * 30, member=False)
    assert "total: 0 timer(s)" in _reap(app, "--lookback-hours", "24").output
    assert _entry(app, eid).version == 1
    assert "total: 1 timer(s)" in _reap(app, "--lookback-hours", "1000").output


def test_limit_bounds_one_run_and_a_rerun_finishes(app, client):
    eids = [_forgotten(app, client, hours_ago=20 + i)[1] for i in range(3)]
    r = _reap(app, "--limit", "2")
    assert r.exit_code == 0, r.output
    assert "total: 2 timer(s)" in r.output
    assert "limit of 2 reached" in r.output
    assert sum(_entry(app, e).version == 2 for e in eids) == 2
    r = _reap(app, "--limit", "2")
    assert "total: 1 timer(s)" in r.output
    assert "limit of" not in r.output
    assert all(_entry(app, e).version == 2 for e in eids)


def test_slug_argument_scopes_the_run(app, client):
    _s, eid, _ = _forgotten(app, client, hours_ago=20)
    client.post("/api/v1/projects", json={"slug": "other", "name": "Other"})
    r = _reap(app, "other")
    assert r.exit_code == 0, r.output
    assert "total: 0 timer(s)" in r.output
    assert _entry(app, eid).version == 1
    assert "total: 1 timer(s)" in _reap(app, SLUG).output


def test_unknown_slug_is_an_error(app):
    r = _reap(app, "no-such-project")
    assert r.exit_code != 0
    assert "No such project: no-such-project" in r.output


@pytest.mark.parametrize("bad", ["0", "-1", "9000"])
def test_lookback_is_bounded(app, bad):
    assert _reap(app, "--lookback-hours", bad).exit_code == 2


def test_cap_only_stop_leaves_a_live_timer_running(app, client):
    """The race the reaper guards against: it listed the entry past the cap,
    then a PATCH moved ``started_at`` forward. The re-check is on the entry as
    locked / strongly read, so the live timer keeps running."""
    sub, eid, _ = _forgotten(app, client, hours_ago=20)
    _backdate(app, SLUG, eid, T.now() - timedelta(hours=1))
    out = _call(app, "stop_timer", SLUG, eid, principal_sub=sub, cap_only=True)
    assert out.ended_at is None
    assert _entry(app, eid).ended_at is None
    assert _running(app, sub).public_id == eid
    # A plain stop still stops it.
    done = _call(app, "stop_timer", SLUG, eid, principal_sub=sub)
    assert done.ended_at is not None and done.source == "manual"


def test_cap_only_stop_closes_past_the_cap(app, client):
    sub, eid, started = _forgotten(app, client, hours_ago=20)
    out = _call(app, "stop_timer", SLUG, eid, principal_sub=sub, cap_only=True)
    assert out.source == "cap"
    assert abs((out.ended_at - (started + T.timer_max())).total_seconds()) < 1
    # Idempotent: the same closed entry again.
    again = _call(app, "stop_timer", SLUG, eid, principal_sub=sub, cap_only=True)
    assert again.version == out.version and again.ended_at == out.ended_at


def test_reaping_frees_the_task_for_a_new_start(app, client):
    sub, eid, _ = _forgotten(app, client, hours_ago=20)
    task = _entry(app, eid).task_pubid
    _reap(app)
    fresh = _start(app, task, sub)
    assert fresh.is_new and fresh.public_id != eid
    assert _entry(app, eid).source == "cap"


def test_limit_skips_entries_already_closed_at_the_cap(app, client):
    """An entry already closed at the cap, listed first, does not use the limit.
    Both are non-members, so the window list (``started_at`` order) is the only
    source and the closed 40 h entry comes before the running 20 h one."""
    _s1, old, _ = _forgotten(app, client, hours_ago=40, member=False)
    assert "total: 1 timer(s)" in _reap(app).output
    _s2, new, _ = _forgotten(app, client, hours_ago=20, member=False)
    r = _reap(app, "--limit", "1")
    assert "total: 1 timer(s)" in r.output, r.output
    assert "limit of" not in r.output
    assert _entry(app, new).version == 2 and _entry(app, old).version == 2


def test_limit_equal_to_the_work_does_not_claim_more(app, client):
    for h in (20, 21):
        _forgotten(app, client, hours_ago=h)
    r = _reap(app, "--limit", "2")
    assert "total: 2 timer(s)" in r.output
    assert "limit of" not in r.output


def _fail_once(app, monkeypatch, name, when):
    """Make ``app.storage.<name>`` fail once (``when(args)``): on Postgres
    with a real database error, which aborts the session's transaction."""
    real = getattr(app.storage, name)
    state = {"done": False}

    def flaky(*args, **kw):
        if not state["done"] and when(args):
            state["done"] = True
            if app._backend == "postgres":
                db.session.execute(sa.text("SELECT 1/0"))
            raise RuntimeError("injected")
        return real(*args, **kw)
    monkeypatch.setattr(app.storage, name, flaky)


def test_a_failed_close_does_not_stop_the_next(app, client, monkeypatch):
    a = _forgotten(app, client, hours_ago=20)[1]
    b = _forgotten(app, client, hours_ago=21)[1]
    _fail_once(app, monkeypatch, "stop_timer", lambda args: True)
    r = _reap(app)
    assert r.exit_code != 0
    assert "could not be reaped: demo" in r.output
    assert sum(_entry(app, e).version == 2 for e in (a, b)) == 1
    monkeypatch.undo()
    assert "total: 1 timer(s)" in _reap(app).output


def test_a_failed_project_does_not_stop_the_next(app, client, monkeypatch):
    client.post("/api/v1/projects", json={"slug": "aaa-first", "name": "A"})
    eid = _forgotten(app, client, hours_ago=20)[1]
    _fail_once(app, monkeypatch, "list_members", lambda args: args[0] == "aaa-first")
    r = _reap(app)
    assert r.exit_code != 0
    assert "aaa-first: FAILED to list members (" in r.output
    assert "injected" not in r.output and "1/0" not in r.output
    assert _entry(app, eid).version == 2


def test_a_failed_member_read_does_not_stop_the_next(app, client, monkeypatch):
    client.post("/api/v1/projects", json={"slug": "aaa-first", "name": "A"})
    bad = _sub()
    _member(app, bad, slug="aaa-first")
    eid = _forgotten(app, client, hours_ago=20)[1]
    _fail_once(app, monkeypatch, "get_running_timer", lambda args: args[0] == bad)
    r = _reap(app)
    assert r.exit_code != 0
    assert "aaa-first: FAILED to read a member's timer (" in r.output
    assert _entry(app, eid).version == 2
