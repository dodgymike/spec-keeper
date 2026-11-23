"""PORTAL-2 round 2: client approvals, client comments, note clipping at the
hand-over, timestamp clamps, the unknown-history log line, the ``q`` LIKE
escape. Storage is called directly, on every backend in ``TEST_BACKENDS``.
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from datetime import datetime, timezone

import pytest
from flask import g

from app.storage import clients as CL
from app.storage.dto import NoteDTO
from app.storage.errors import InvalidInput, NotFound, NotPermitted
from tests.test_client_history_clip import _drop_marker
from tests.test_membership_roles import _BACKENDS, _build  # noqa: F401

PAUSE = 0.05
SUB = "11111111-2222-4333-8444-555555555555"


@pytest.fixture(scope="module", params=_BACKENDS)
def japp(request):
    a = _build(request.param, enforced=False)
    yield a
    a._teardown()


def _now():
    return datetime.now(timezone.utc)


def _aw(dt):
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _world(japp, n=2):
    """A project with clients attached; returns (slug, [client ids])."""
    s = japp.storage
    slug = f"cps-{uuid.uuid4().hex[:8]}"
    with japp.app_context():
        s.create_project({"slug": slug, "name": "P"})
        ids = []
        for i in range(n):
            c = s.create_client({"name": f"C{i}-{slug}", "currency": "EUR"}).public_id
            s.attach_client(slug, c)
            ids.append(c)
    return (slug, *ids)


def _task(s, slug, key, client, **kw):
    return s.create_task(slug, {"key": key, "title": key, "client_id": client, **kw}).public_id


def _hand(s, slug, pubid, client):
    time.sleep(PAUSE)
    s.update_task(slug, pubid, {"client_id": client}, None)
    time.sleep(PAUSE)


def _events(s, slug, etype):
    return [e for e in s.list_events(slug, {"limit": 200, "offset": 0})
            if e.event_type == etype]


# --------------------------------------------------------------------------- #
# approvals
# --------------------------------------------------------------------------- #
def test_approvals_record_and_list_newest_first(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.test_request_context():
        g.cognito_claims = {"sub": SUB, "username": SUB}
        pubid = _task(s, slug, "T-1", a)
        made = []
        for dec, com in (("approve", "ok"), ("request_changes", None),
                         ("approve", "again")):
            made.append(s.record_client_approval(
                slug, "T-1", {"decision": dec, "comment": com}, client_scope=a))
            time.sleep(0.01)
        assert [m.decision for m in made] == ["approve", "request_changes", "approve"]
        m0 = made[0]
        assert (m0.task_pubid, m0.client_id, m0.comment, m0.agent_sub) == (
            pubid, a, "ok", SUB)  # verified sub, never a parameter
        assert uuid.UUID(m0.public_id) and m0.created_at.tzinfo is not None
        got = s.list_client_approvals(slug, "T-1", client_scope=a, limit=50, offset=0)
        assert [x.public_id for x in got] == [m.public_id for m in reversed(made)]
        assert got[0] == made[2]
        # by public id too
        assert s.list_client_approvals(slug, pubid, client_scope=a, limit=50,
                                       offset=0) == got
        # the staff event feed still shows each one, in the same write
        evs = _events(s, slug, "client_approval")
        assert len(evs) == 3 and all(e.agent is None and e.task_pubid == pubid
                                     for e in evs)
        assert {e.message for e in evs} == {"client approve", "client request_changes"}
        assert all(e.agent_sub == SUB for e in evs)
        ev = [e for e in evs if e.payload.get("comment") == "ok"][0]
        assert ev.payload == {"decision": "approve", "comment": "ok", "client_id": a}


def test_approval_filter_by_client_limit_offset_after_filter_and_handover(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        pubid = _task(s, slug, "T-1", b)
        for i in range(2):
            s.record_client_approval(slug, "T-1", {"decision": "approve",
                                                   "comment": f"b{i}"}, client_scope=b)
            time.sleep(0.01)
        _hand(s, slug, pubid, a)
        # B's approvals are invisible to A after the hand-over
        assert s.list_client_approvals(slug, "T-1", client_scope=a, limit=50,
                                       offset=0) == []
        for i in range(4):
            s.record_client_approval(slug, "T-1", {"decision": "approve",
                                                   "comment": f"a{i}"}, client_scope=a)
            time.sleep(0.01)
        full = s.list_client_approvals(slug, "T-1", client_scope=a, limit=50, offset=0)
        assert [x.comment for x in full] == ["a3", "a2", "a1", "a0"]
        # limit/offset count only A's rows, never B's
        page = s.list_client_approvals(slug, "T-1", client_scope=a, limit=2, offset=1)
        assert [x.comment for x in page] == ["a2", "a1"]
        assert s.list_client_approvals(slug, "T-1", client_scope=a, limit=5,
                                       offset=3) == full[3:]
        assert s.list_client_approvals(slug, "T-1", client_scope=a, limit=5,
                                       offset=9) == []
        # handed back: B sees exactly its own two, not A's
        _hand(s, slug, pubid, b)
        back = s.list_client_approvals(slug, "T-1", client_scope=b, limit=50, offset=0)
        assert [x.comment for x in back] == ["b1", "b0"]
        assert all(x.client_id == b for x in back)


def test_out_of_scope_ghost_and_key_idents_are_one_notfound(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        mine = _task(s, slug, "T-1", a)
        _task(s, slug, "T-2", b)
        other_pub = s.get_task(slug, "T-2").public_id
        ghosts = ["T-2", other_pub, "T-404", str(uuid.uuid4()), "nope", "../x", mine + "x"]
        for ident in ghosts:
            msg = f"Task '{ident}' not found."
            for call in (
                lambda i: s.record_client_approval(
                    slug, i, {"decision": "approve", "comment": None}, client_scope=a),
                lambda i: s.list_client_approvals(slug, i, client_scope=a, limit=5,
                                                  offset=0),
                lambda i: s.append_client_note(slug, i, "hi", client_scope=a),
            ):
                with pytest.raises(NotFound) as ei:
                    call(ident)
                assert str(ei.value) == msg
        # nothing was written for the other client's task
        assert _events(s, slug, "client_approval") == []
        assert s.list_task_notes(slug, "T-2") == []


def test_scope_required_and_decision_validated(japp):
    s = japp.storage
    slug, a, _ = _world(japp)
    with japp.app_context():
        _task(s, slug, "T-1", a)
        ok = {"decision": "approve", "comment": None}
        for scope in (None, ""):
            with pytest.raises(NotPermitted):
                s.record_client_approval(slug, "T-1", ok, client_scope=scope)
            with pytest.raises(NotPermitted):
                s.list_client_approvals(slug, "T-1", client_scope=scope, limit=5,
                                        offset=0)
            with pytest.raises(NotPermitted):
                s.append_client_note(slug, "T-1", "x", client_scope=scope)
        for bad in ({"decision": "reject"}, {"decision": None}, {}, {"decision": "Approve"},
                    {"decision": "approve", "comment": 5}):
            with pytest.raises(InvalidInput):
                s.record_client_approval(slug, "T-1", bad, client_scope=a)
        assert _events(s, slug, "client_approval") == []


def test_stale_scope_write_is_refused_and_writes_nothing(japp):
    """The in-write re-check: the caller's scope was right when it read, then
    the task was handed over; the write must find that and write NOTHING."""
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        pubid = _task(s, slug, "T-1", b)
        _hand(s, slug, pubid, a)  # now A's: a write AS B is stale
        with pytest.raises(NotFound) as ei:
            s.record_client_approval(slug, "T-1", {"decision": "approve",
                                                   "comment": None}, client_scope=b)
        assert str(ei.value) == "Task 'T-1' not found."
        with pytest.raises(NotFound):
            s.append_client_note(slug, "T-1", "late", client_scope=b)
        assert s.list_client_approvals(slug, "T-1", client_scope=a, limit=9, offset=0) == []
        assert _events(s, slug, "client_approval") == []
        assert _events(s, slug, "note") == []
        assert s.list_task_notes(slug, "T-1") == []


@pytest.mark.parametrize("level", ["task", "epic", "project"])
def test_dynamo_condition_checks_catch_a_handover_between_read_and_write(japp, level):
    """DynamoDB only: the transaction's ConditionChecks (task version, the epic
    and META client) are what close the window. A backend that is fed the
    PRE-hand-over snapshot must fail the checks, re-read, and refuse."""
    if japp._backend != "dynamodb":
        pytest.skip("DynamoDB ConditionChecks")
    s = japp.storage
    slug, a, b = _world(japp)
    cls = type(s)
    with japp.app_context():
        if level == "project":
            s.update_project(slug, {"client_id": b})
            pubid = s.create_task(slug, {"key": "T-1", "title": "t"}).public_id
        elif level == "epic":
            s.create_epic(slug, {"key": "EX", "title": "x", "client_id": b})
            pubid = s.create_task(slug, {"key": "T-1", "title": "t",
                                         "epic_key": "EX"}).public_id
        else:
            pubid = _task(s, slug, "T-1", b)
        base = s._get_task_base(slug, pubid, consistent=True)
        stale = s._client_view(slug, base)

        class Stale(cls):
            first = True

            def _get_task_base(self, slug_, ident, *, consistent=False):
                if Stale.first:
                    return base
                return super()._get_task_base(slug_, ident, consistent=consistent)

            def _client_view(self, slug_, item):
                if Stale.first:
                    Stale.first = False
                    return stale
                return super()._client_view(slug_, item)

        stale_backend = Stale(table=s.table_name,
                              endpoint_url=os.environ["DYNAMODB_ENDPOINT_URL"])
        time.sleep(PAUSE)
        if level == "project":
            s.update_project(slug, {"client_id": a})
        elif level == "epic":
            s.update_epic(slug, "EX", {"client_id": a})
        else:
            s.update_task(slug, pubid, {"client_id": a}, None)
        with pytest.raises(NotFound):
            stale_backend.record_client_approval(
                slug, pubid, {"decision": "approve", "comment": None}, client_scope=b)
        assert Stale.first is False  # the stale snapshot WAS consumed
        assert s.list_client_approvals(slug, pubid, client_scope=a, limit=9, offset=0) == []
        assert _events(s, slug, "client_approval") == []


def test_approval_survives_task_delete_and_goes_with_the_project(japp):
    s = japp.storage
    slug, a, _ = _world(japp)
    with japp.app_context():
        pubid = _task(s, slug, "T-1", a)
        s.record_client_approval(slug, "T-1", {"decision": "approve", "comment": None},
                                 client_scope=a)
        s.delete_task(slug, "T-1")
        # kept (no FK to the task, on both backends): a re-created task with the
        # same public id is impossible, so reads are gone with the task, but the
        # row/item itself stays: proved via the project delete sweeping it.
        s.delete_project(slug)
        s.create_project({"slug": slug, "name": "P2"})
        s.attach_client(slug, a)
        t2 = _task(s, slug, "T-1", a)
        assert t2 != pubid
        assert s.list_client_approvals(slug, "T-1", client_scope=a, limit=9, offset=0) == []


# --------------------------------------------------------------------------- #
# client notes
# --------------------------------------------------------------------------- #
def test_append_client_note_stamps_client_author_visibility(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.test_request_context():
        g.cognito_claims = {"sub": SUB, "username": "carol"}
        pubid = _task(s, slug, "T-1", a)
        n = s.append_client_note(slug, "T-1", "looks good", client_scope=a)
        assert isinstance(n, NoteDTO)
        assert (n.body, n.visibility, n.author, n.author_label, n.client_id) == (
            "looks good", "client", "carol", None, a)
        staff = s.list_task_notes(slug, "T-1")
        assert [(x.body, x.client_id, x.visibility) for x in staff] == [
            ("looks good", a, "client")]
        # a staff note leaves the stamp NULL
        sn = s.append_task_note(slug, "T-1", {"body": "staff", "visibility": "client"})
        assert sn.client_id is None
        # the same side effects as a staff note: a note event, in the same write
        evs = _events(s, slug, "note")
        assert any(e.task_pubid == pubid and e.agent is None
                   and e.payload == {"visibility": "client"}
                   and e.message == "note on T-1: looks good" and e.agent_sub == SUB
                   for e in evs)
        # and the client reads it back
        seen = s.list_task_notes(slug, "T-1", client_scope=a)
        assert [x.body for x in seen] == ["looks good", "staff"]
        assert [x.body for x in s.get_task(slug, "T-1", client_scope=a).notes] == [
            "looks good", "staff"]
        with pytest.raises(InvalidInput):
            s.append_client_note(slug, "T-1", "", client_scope=a)


def test_note_schema_does_not_dump_client_id():
    from app.schemas import NoteOut
    assert "client_id" not in NoteOut().fields


def test_notes_are_clipped_at_the_handover(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        pubid = _task(s, slug, "T-1", b)
        s.append_task_note(slug, "T-1", {"body": "staff-client-before",
                                         "visibility": "client"})
        s.append_client_note(slug, "T-1", "b-comment", client_scope=b)
        s.append_task_note(slug, "T-1", {"body": "internal-before"})
        assert [n.body for n in s.list_task_notes(slug, "T-1", client_scope=b)] == [
            "staff-client-before", "b-comment"]
        _hand(s, slug, pubid, a)
        assert s.list_task_notes(slug, "T-1", client_scope=a) == []
        assert s.get_task(slug, "T-1", client_scope=a).notes == []
        s.append_task_note(slug, "T-1", {"body": "staff-after", "visibility": "client"})
        s.append_task_note(slug, "T-1", {"body": "internal-after"})
        s.append_client_note(slug, "T-1", "a-comment", client_scope=a)
        want = ["staff-after", "a-comment"]
        assert [n.body for n in s.list_task_notes(slug, "T-1", client_scope=a)] == want
        assert [n.body for n in s.get_task(slug, "T-1", client_scope=a).notes] == want
        # staff see everything, unchanged
        assert len(s.list_task_notes(slug, "T-1")) == 6
        assert len(s.get_task(slug, "T-1").notes) == 6
        # unknown marker: none
        _drop_marker(japp, slug, "task", pubid=pubid)
        assert s.list_task_notes(slug, "T-1", client_scope=a) == []
        assert s.get_task(slug, "T-1", client_scope=a).notes == []


def test_epic_notes_are_clipped_at_the_epic_handover(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": b})
        s.append_epic_note(slug, "EX", {"body": "before", "visibility": "client"})
        time.sleep(PAUSE)
        s.update_epic(slug, "EX", {"client_id": a})
        time.sleep(PAUSE)
        assert s.list_epic_notes(slug, "EX", client_scope=a) == []
        s.append_epic_note(slug, "EX", {"body": "after", "visibility": "client"})
        s.append_epic_note(slug, "EX", {"body": "internal"})
        assert [n.body for n in s.list_epic_notes(slug, "EX", client_scope=a)] == ["after"]
        assert len(s.list_epic_notes(slug, "EX")) == 3
        _drop_marker(japp, slug, "epic", epic_key="EX")
        assert s.list_epic_notes(slug, "EX", client_scope=a) == []


def test_clip_notes_hides_a_note_stamped_with_another_client():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 2, tzinfo=timezone.utc)

    def note(body, *, vis="client", cid=None, at=t1):
        return NoteDTO(author="x", body=body, created_at=at, visibility=vis,
                       client_id=cid)
    notes = [note("mine", cid="A"), note("staff"), note("theirs", cid="B"),
             note("internal", vis="internal"), note("early", at=t0)]
    assert [n.body for n in CL.clip_notes(notes, t0, "A")] == ["mine", "staff"]
    assert [n.body for n in CL.clip_notes(notes, None, "A")] == []
    assert len(CL.clip_notes(notes, None, None)) == 5


# --------------------------------------------------------------------------- #
# clamps
# --------------------------------------------------------------------------- #
def _lo_hi(fn):
    time.sleep(PAUSE)
    lo = _now()
    fn()
    hi = _now()
    time.sleep(PAUSE)
    return lo, hi


def test_task_timestamps_are_clamped_on_detail_and_lists(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        pubid = _task(s, slug, "T-1", b)
        time.sleep(PAUSE)
        s.set_status(slug, "T-1", "done", None, False, None)
        before = s.get_task(slug, "T-1")
        assert before.completed_at is not None
        lo, hi = _lo_hi(lambda: s.update_task(slug, pubid, {"client_id": a}, None))
        staff = s.get_task(slug, "T-1")
        assert _aw(staff.status_entered_at) < lo and _aw(staff.completed_at) < lo
        views = [
            s.get_task(slug, "T-1", client_scope=a),
            s.list_tasks(slug, {"limit": 50, "offset": 0}, client_scope=a)[0],
            s.list_tasks_page(slug, {"limit": 50, "offset": 0}, client_scope=a).items[0],
        ]
        for v in views:
            assert v.public_id == pubid
            for f in (v.status_entered_at, v.completed_at, v.updated_at):
                assert _aw(f) >= lo, v
        # staff list rows keep the real times
        row = s.list_tasks(slug, {"limit": 50, "offset": 0})[0]
        assert _aw(row.status_entered_at) < lo and _aw(row.completed_at) < lo
        # unknown since: the clock and completion are hidden
        _drop_marker(japp, slug, "task", pubid=pubid)
        for v in (s.get_task(slug, "T-1", client_scope=a),
                  s.list_tasks(slug, {"limit": 50, "offset": 0}, client_scope=a)[0],
                  s.list_tasks_page(slug, {"limit": 50, "offset": 0},
                                    client_scope=a).items[0]):
            assert v.status_entered_at is None and v.completed_at is None


def test_list_clamps_each_row_by_its_own_level(japp):
    """Rows whose client comes from the task, the epic and the project each get
    their own ``since`` (DynamoDB: from the one EPIC# Query + META)."""
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": b})
        s.create_epic(slug, {"key": "EP", "title": "p"})
        s.update_project(slug, {"client_id": b})
        p_own = _task(s, slug, "T-OWN", b)
        p_epic = s.create_task(slug, {"key": "T-EPIC", "title": "t",
                                      "epic_key": "EX"}).public_id
        p_proj = s.create_task(slug, {"key": "T-PROJ", "title": "t",
                                      "epic_key": "EP"}).public_id
        time.sleep(PAUSE)
        for p in (p_own, p_epic, p_proj):
            s.update_task(slug, p, {"status": "in_progress"}, None)
        marks = {}
        marks["T-OWN"] = _lo_hi(lambda: s.update_task(slug, p_own, {"client_id": a}, None))[0]
        marks["T-EPIC"] = _lo_hi(lambda: s.update_epic(slug, "EX", {"client_id": a}))[0]
        marks["T-PROJ"] = _lo_hi(lambda: s.update_project(slug, {"client_id": a}))[0]
        rows = s.list_tasks(slug, {"limit": 50, "offset": 0}, client_scope=a)
        assert {r.key for r in rows} == set(marks)
        for r in rows:
            assert _aw(r.status_entered_at) >= marks[r.key], r.key
        # the project move moved T-OWN? no: it has its own override
        own = [r for r in rows if r.key == "T-OWN"][0]
        assert _aw(own.status_entered_at) < marks["T-PROJ"]


def test_relation_created_at_is_clamped(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        t1 = _task(s, slug, "T-1", b)
        t2 = _task(s, slug, "T-2", b)
        s.add_relation(slug, "T-1", "T-2", "blocks")
        staff = s.list_relations(slug, "T-1")
        assert len(staff) == 1
        lo, _ = _lo_hi(lambda: [s.update_task(slug, t, {"client_id": a}, None)
                                for t in (t1, t2)])
        seen = s.list_relations(slug, "T-1", client_scope=a)
        assert [e["task_id"] for e in seen] == [t2]
        assert _aw(seen[0]["created_at"]) >= lo
        assert _aw(seen[0]["created_at"]) > _aw(staff[0]["created_at"])
        # unknown since: the edge stays, with no time
        _drop_marker(japp, slug, "task", pubid=t1)
        seen = s.list_relations(slug, "T-1", client_scope=a)
        assert len(seen) == 1 and seen[0]["created_at"] is None


# --------------------------------------------------------------------------- #
# the log line
# --------------------------------------------------------------------------- #
def _lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "app.storage.clients" and r.levelno == logging.WARNING]


def test_unknown_history_logs_one_exact_line_per_call(japp, caplog):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        p1 = _task(s, slug, "T-1", a)
        p2 = _task(s, slug, "T-2", a)
        s.add_relation(slug, "T-1", "T-2", "blocks")
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": a})
        s.append_client_note(slug, "T-1", "hi", client_scope=a)
        flt = {"limit": 50, "offset": 0}
        known = [
            lambda: s.list_task_status_intervals(slug, p1, client_scope=a),
            lambda: s.get_task(slug, "T-1", client_scope=a),
            lambda: s.list_tasks(slug, flt, client_scope=a),
            lambda: s.list_tasks_page(slug, flt, client_scope=a),
            lambda: s.list_task_notes(slug, "T-1", client_scope=a),
            lambda: s.list_relations(slug, "T-1", client_scope=a),
            lambda: s.list_epic_notes(slug, "EX", client_scope=a),
        ]
        caplog.set_level(logging.WARNING, logger="app.storage.clients")
        for call in known:
            caplog.clear()
            call()
            assert _lines(caplog) == []  # known since: silent
        _drop_marker(japp, slug, "task", pubid=p1)
        _drop_marker(japp, slug, "task", pubid=p2)
        _drop_marker(japp, slug, "epic", epic_key="EX")
        names = ["list_task_status_intervals", "get_task", "list_tasks",
                 "list_tasks_page", "list_task_notes", "list_relations",
                 "list_epic_notes"]
        for name, call in zip(names, known):
            caplog.clear()
            call()  # two unknown rows in the lists: still ONE line
            assert _lines(caplog) == [
                '{"client_event":"client_history_unknown","read":"%s"}' % name], name
        # staff reads never log
        caplog.clear()
        s.get_task(slug, "T-1")
        s.list_tasks(slug, flt)
        assert _lines(caplog) == []


# --------------------------------------------------------------------------- #
# q is literal on both backends
# --------------------------------------------------------------------------- #
def test_q_filter_treats_like_wildcards_literally(japp):
    s = japp.storage
    slug, a, _ = _world(japp)
    with japp.app_context():
        for key, title, desc in (("T-1", "a_b", None), ("T-2", "axb", None),
                                 ("T-3", "100%", None), ("T-4", "1000", None),
                                 ("T-5", "plain", "back\\slash"), ("T-6", "none", None)):
            s.create_task(slug, {"key": key, "title": title, "description": desc})

        def keys(q):
            return sorted(t.key for t in s.list_tasks(slug, {"q": q, "limit": 50,
                                                              "offset": 0}))
        assert keys("_") == ["T-1"]
        assert keys("%") == ["T-3"]
        assert keys("a_b") == ["T-1"]
        assert keys("\\") == ["T-5"]
        assert keys("0%") == ["T-3"]
        assert keys("AXB") == ["T-2"]
        page = s.list_tasks_page(slug, {"q": "_", "limit": 50, "offset": 0})
        assert page.total == 1


# --------------------------------------------------------------------------- #
# markers through import / epics (data-reviewer's gaps)
# --------------------------------------------------------------------------- #
def _visible(s, slug, pubid, a):
    return s.list_task_status_intervals(slug, pubid, client_scope=a)


def test_import_spec_creates_with_markers_and_an_epic_move_moves_them(japp):
    from app.specmd import ParsedEpic, ParsedSpec, ParsedTask
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EB", "title": "b", "client_id": b})
        s.create_epic(slug, {"key": "EA", "title": "a", "client_id": a})
        spec = ParsedSpec(
            epics={"EB": ParsedEpic(key="EB", title="b"),
                   "EA": ParsedEpic(key="EA", title="a"),
                   "EN": ParsedEpic(key="EN", title="new")},
            tasks=[ParsedTask(key="I-1", title="one", epic_key="EB")])
        s.import_spec(slug, spec)
        s.update_epic(slug, "EN", {"client_id": a})
        s.import_spec(slug, ParsedSpec(
            epics=spec.epics, tasks=[ParsedTask(key="I-1", title="one", epic_key="EB"),
                                     ParsedTask(key="I-2", title="two", epic_key="EN")]))
        p1 = s.get_task(slug, "I-1").public_id
        p2 = s.get_task(slug, "I-2").public_id
        # created by import: a marker exists (history known), so a client sees it
        s.update_task(slug, p2, {"status": "in_progress"}, None)
        s.update_task(slug, p2, {"status": "todo"}, None)
        assert len(_visible(s, slug, p2, a)) == 2
        # an epic move through import moves the task's marker
        s.update_task(slug, p1, {"status": "in_progress"}, None)
        lo, _ = _lo_hi(lambda: s.import_spec(slug, ParsedSpec(
            epics=spec.epics, tasks=[ParsedTask(key="I-1", title="one",
                                                epic_key="EA")])))
        # (an import resets the status clock to todo without an interval)
        s.update_task(slug, p1, {"status": "in_progress"}, None)
        seen = _visible(s, slug, p1, a)
        assert seen and all(iv.left_at > lo for iv in seen)
        assert seen[0].entered_at >= lo


def test_import_doc_creates_with_markers_and_an_epic_move_moves_them(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    src, _, _ = _world(japp)
    with japp.app_context():
        s.create_epic(src, {"key": "EB", "title": "b"})
        s.create_epic(src, {"key": "EA", "title": "a"})
        s.create_task(src, {"key": "D-1", "title": "d", "epic_key": "EB"})
        doc = s.export_doc(src)
        # CLIENT-6: an export's ``project`` header (src's name, client_id null)
        # would apply to ``slug`` and clear its client; import tasks/epics only.
        doc.pop("project")
        for t in doc["tasks"]:  # public ids are global on Postgres
            t["public_id"] = str(uuid.uuid4())
        s.update_project(slug, {"client_id": a})
        s.import_doc(slug, doc)
        pub = s.get_task(slug, "D-1").public_id
        s.update_task(slug, pub, {"status": "in_progress"}, None)
        s.update_task(slug, pub, {"status": "todo"}, None)
        assert len(_visible(s, slug, pub, a)) == 2  # marker on create, not unknown
        # move it to another epic by re-importing a doc that says so
        for t in doc["tasks"]:
            if t.get("key") == "D-1":
                t["epic_key"] = "EA"
        lo, _ = _lo_hi(lambda: s.import_doc(slug, doc))
        s.update_task(slug, pub, {"status": "in_progress"}, None)
        assert s.get_task(slug, "D-1").epic_key == "EA"
        seen = _visible(s, slug, pub, a)
        assert seen and all(iv.left_at > lo for iv in seen)


def test_task_created_under_an_epic_with_its_own_override(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": a})
        time.sleep(PAUSE)
        pub = s.create_task(slug, {"key": "T-1", "title": "t",
                                   "epic_key": "EX"}).public_id
        time.sleep(PAUSE)
        s.update_task(slug, pub, {"status": "in_progress"}, None)
        s.update_task(slug, pub, {"status": "todo"}, None)
        full = s.list_task_status_intervals(slug, pub)
        assert _visible(s, slug, pub, a) == full and len(full) == 2


def test_same_value_epic_key_patch_does_not_move_the_marker(japp):
    s = japp.storage
    slug, a, _ = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": a})
        pub = s.create_task(slug, {"key": "T-1", "title": "t",
                                   "epic_key": "EX"}).public_id
        time.sleep(PAUSE)
        s.update_task(slug, pub, {"status": "in_progress"}, None)
        time.sleep(PAUSE)
        s.update_task(slug, pub, {"epic_key": "EX"}, None)  # same value
        s.update_task(slug, pub, {"epic_key": "EX", "title": "t2"}, None)
        time.sleep(PAUSE)
        s.update_task(slug, pub, {"status": "todo"}, None)
        full = s.list_task_status_intervals(slug, pub)
        assert len(full) == 2 and _visible(s, slug, pub, a) == full


# --------------------------------------------------------------------------- #
# round 3: lost-response idempotency and exhaustion logging (DynamoDB)
# --------------------------------------------------------------------------- #
def _sub_backend(s):
    """A SEPARATE backend instance of the same class, never the shared fixture."""
    from app.storage.errors import Conflict

    calls = []
    cls = type(s)

    class Lossy(cls):
        mode = "lose"

        def _transact_raw(self, actions, *, client_request_token=None):
            calls.append((client_request_token, actions))
            if Lossy.mode == "always_conflict":
                raise Conflict("transaction condition failed")
            if Lossy.mode == "lose" and len(calls) == 1:
                super()._transact_raw(actions, client_request_token=client_request_token)
                # the response was lost; the resend's own-item guard fails
                conflict = Conflict("transaction condition failed")
                conflict.cancellation_reasons = [{"Code": "ConditionalCheckFailed"}] + [
                    {"Code": "None"}] * (len(actions) - 1)
                raise conflict
            return super()._transact_raw(actions, client_request_token=client_request_token)

    backend = Lossy(table=s.table_name, endpoint_url=os.environ["DYNAMODB_ENDPOINT_URL"])
    return Lossy, backend, calls


def test_lost_transaction_response_commits_one_approval(japp):
    if japp._backend != "dynamodb":
        pytest.skip("DynamoDB TransactWriteItems")
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        pubid = _task(s, slug, "T-1", a)
        _cls, lossy, calls = _sub_backend(s)
        dto = lossy.record_client_approval(
            slug, "T-1", {"decision": "approve", "comment": "ok"}, client_scope=a)
        assert len(calls) == 1  # the resend was answered, not retried with a new id
        assert calls[0][0] == dto.public_id  # token stable, derived from the approval id
        rows = s.list_client_approvals(slug, pubid, client_scope=a, limit=9, offset=0)
        assert [r.public_id for r in rows] == [dto.public_id]
        assert len(_events(s, slug, "client_approval")) == 1


def test_client_write_exhaustion_logs_one_json_line(japp, caplog, monkeypatch):
    if japp._backend != "dynamodb":
        pytest.skip("DynamoDB retries")
    from app.storage import dynamo
    from app.storage.errors import BackendUnavailable
    monkeypatch.setattr(dynamo, "_txn_backoff", lambda attempt: None)
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        _task(s, slug, "T-1", a)
        Lossy, lossy, _calls = _sub_backend(s)
        Lossy.mode = "always_conflict"
        caplog.set_level(logging.WARNING)
        for name, call in (
            ("record_client_approval", lambda: lossy.record_client_approval(
                slug, "T-1", {"decision": "approve", "comment": None}, client_scope=a)),
            ("append_client_note", lambda: lossy.append_client_note(
                slug, "T-1", "hi", client_scope=a)),
        ):
            caplog.clear()
            with pytest.raises(BackendUnavailable):
                call()
            lines = [r.getMessage() for r in caplog.records
                     if "client_write_exhausted" in r.getMessage()]
            assert lines == [
                '{"client_event":"client_write_exhausted","write":"%s"}' % name]
