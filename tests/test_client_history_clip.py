"""PORTAL-2 (decision 2a1e9051): a client sees a task's status history only from
the moment the task became theirs, on every backend in ``TEST_BACKENDS``.

Storage is called directly (``client_scope=<client public id>``). Each level
(project/epic/task) carries a ``client_changed_at`` marker moved by every write
that changes its stored client (a task's also by an epic move); the clip is
``clients.client_since`` + ``clip_intervals``. A missing marker fails closed.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

import pytest

from app.storage import clients as CL
from tests.test_membership_roles import _BACKENDS, _build  # noqa: F401

PAUSE = 0.05  # distinct server-clock instants between writes


@pytest.fixture(scope="module", params=_BACKENDS)
def japp(request):
    a = _build(request.param, enforced=False)
    yield a
    a._teardown()


def _now():
    return datetime.now(timezone.utc)


def _world(japp):
    """A project with clients A and B attached; returns (slug, a, b)."""
    s = japp.storage
    slug = f"chc-{uuid.uuid4().hex[:8]}"
    with japp.app_context():
        s.create_project({"slug": slug, "name": "P"})
        a = s.create_client({"name": f"A-{slug}", "currency": "EUR"}).public_id
        b = s.create_client({"name": f"B-{slug}", "currency": "EUR"}).public_id
        s.attach_client(slug, a)
        s.attach_client(slug, b)
    return slug, a, b


def _flip(s, slug, pubid, n):
    """``n`` status changes, closing one interval each."""
    for i in range(n):
        time.sleep(PAUSE)
        s.update_task(slug, pubid, {"status": "in_progress" if i % 2 == 0 else "todo"},
                      None)


def _change(japp, fn):
    """Run the client-changing write ``fn`` and return the clock bounds around it."""
    time.sleep(PAUSE)
    lo = _now()
    fn()
    hi = _now()
    time.sleep(PAUSE)
    return lo, hi


def _assert_clipped(japp, slug, pubid, a, lo, hi, n_before):
    s = japp.storage
    full = s.list_task_status_intervals(slug, pubid)
    seen = s.list_task_status_intervals(slug, pubid, client_scope=a)
    assert len(full) == n_before + 1 + 1 and len(seen) == 2  # straddler + one after
    assert seen[0].entered_at > full[n_before].entered_at     # straddler clipped
    assert lo <= seen[0].entered_at <= hi                     # to the change
    assert seen[0].left_at == full[n_before].left_at
    assert seen[1] == full[n_before + 1]                      # later one untouched
    assert all(iv.left_at > lo for iv in seen)


def test_created_under_the_client_shows_history_from_creation(japp):
    s = japp.storage
    slug, a, _ = _world(japp)
    with japp.app_context():
        pubid = s.create_task(slug, {"key": "T-1", "title": "t", "client_id": a}).public_id
        _flip(s, slug, pubid, 3)
        full = s.list_task_status_intervals(slug, pubid)
        assert len(full) == 3
        assert s.list_task_status_intervals(slug, pubid, client_scope=a) == full


def test_own_override_change_clips_to_the_move(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        pubid = s.create_task(slug, {"key": "T-1", "title": "t", "client_id": b}).public_id
        _flip(s, slug, pubid, 2)
        lo, hi = _change(japp, lambda: s.update_task(
            slug, pubid, {"client_id": a}, None))
        _flip(s, slug, pubid, 2)
        # intervals: 2 before the move; #3 straddles it; #4 after.
        _assert_clipped(japp, slug, pubid, a, lo, hi, 2)


def test_epic_override_change_clips_to_the_move(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": b})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t",
                                     "epic_key": "EX"}).public_id
        _flip(s, slug, pubid, 2)
        lo, hi = _change(japp, lambda: s.update_epic(slug, "EX", {"client_id": a}))
        _flip(s, slug, pubid, 2)
        _assert_clipped(japp, slug, pubid, a, lo, hi, 2)


def test_moving_the_task_to_another_epic_clips_to_the_move(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EB", "title": "b", "client_id": b})
        s.create_epic(slug, {"key": "EA", "title": "a", "client_id": a})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t",
                                     "epic_key": "EB"}).public_id
        _flip(s, slug, pubid, 2)
        lo, hi = _change(japp, lambda: s.update_task(
            slug, pubid, {"epic_key": "EA"}, None))
        _flip(s, slug, pubid, 2)
        _assert_clipped(japp, slug, pubid, a, lo, hi, 2)


def test_project_override_change_clips_an_inheriting_task(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.update_project(slug, {"client_id": b})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t"}).public_id
        _flip(s, slug, pubid, 2)
        lo, hi = _change(japp, lambda: s.update_project(slug, {"client_id": a}))
        _flip(s, slug, pubid, 2)
        _assert_clipped(japp, slug, pubid, a, lo, hi, 2)


def test_same_value_writes_do_not_move_the_marker(japp):
    s = japp.storage
    slug, a, _ = _world(japp)
    with japp.app_context():
        s.update_project(slug, {"client_id": a})
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": a})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t", "client_id": a,
                                     "epic_key": "EX"}).public_id
        _flip(s, slug, pubid, 2)
        time.sleep(PAUSE)
        s.update_project(slug, {"client_id": a})
        s.update_epic(slug, "EX", {"client_id": a, "title": "x2"})
        s.update_task(slug, pubid, {"client_id": a, "epic_key": "EX"}, None)
        _flip(s, slug, pubid, 1)
        full = s.list_task_status_intervals(slug, pubid)
        assert len(full) == 3
        assert s.list_task_status_intervals(slug, pubid, client_scope=a) == full


def test_staff_scope_none_sees_everything_unchanged(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        pubid = s.create_task(slug, {"key": "T-1", "title": "t", "client_id": b}).public_id
        _flip(s, slug, pubid, 2)
        s.update_task(slug, pubid, {"client_id": a}, None)
        _flip(s, slug, pubid, 2)
        full = s.list_task_status_intervals(slug, pubid)
        assert len(full) == 4
        assert full[0].entered_at < full[1].entered_at
        assert len(s.list_task_status_intervals(slug, pubid, client_scope=a)) == 2


def _drop_marker(japp, slug, level, pubid=None, epic_key=None):
    """Make ``level``'s marker absent, as on a row written before PORTAL-2."""
    s = japp.storage
    if japp._backend == "postgres":
        import sqlalchemy as sa
        from app.extensions import db
        from app.models import Epic, Project, Task
        model, where = {
            "task": (Task, Task.public_id == pubid),
            "epic": (Epic, sa.and_(Epic.key == epic_key, Epic.project.has(slug=slug))),
            "project": (Project, Project.slug == slug)}[level]
        db.session.execute(sa.update(model).where(where).values(client_changed_at=None))
        db.session.commit()
    else:
        from app.storage import keys as K
        sk = {"task": K.task_sk(pubid), "epic": K.epic_sk(epic_key or ""),
              "project": K.project_sk()}[level]
        s.table.update_item(Key={"PK": K.pk(slug), "SK": sk},
                            UpdateExpression="REMOVE #m",
                            ExpressionAttributeNames={"#m": CL.CHANGED_ATTR})


@pytest.mark.parametrize("level", ["task", "epic", "project"])
def test_a_legacy_item_without_a_marker_fails_closed(japp, level):
    s = japp.storage
    slug, a, _ = _world(japp)
    with japp.app_context():
        s.update_project(slug, {"client_id": a})
        s.create_epic(slug, {"key": "EX", "title": "x"})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t",
                                     "epic_key": "EX"}).public_id
        _flip(s, slug, pubid, 2)
        assert len(s.list_task_status_intervals(slug, pubid, client_scope=a)) == 2
        _drop_marker(japp, slug, level, pubid=pubid, epic_key="EX")
        assert s.list_task_status_intervals(slug, pubid, client_scope=a) == []
        assert len(s.list_task_status_intervals(slug, pubid)) == 2  # staff unchanged


def test_client_since_rule():
    t = [datetime(2026, 1, d, tzinfo=timezone.utc) for d in (1, 2, 3, 4)]
    since = CL.client_since
    assert since(t[0], True, True, None, False, None) == t[0]          # own: task only
    assert since(t[0], False, True, t[2], True, None) == t[2]          # epic own
    assert since(t[1], False, True, t[0], False, t[3]) == t[3]         # project
    assert since(t[0], False, False, None, False, t[1]) == t[1]        # no epic
    assert since(None, True, False, None, False, None) is None         # unknown
    assert since(t[0], False, True, None, False, t[1]) is None
    assert since(t[0], False, False, None, False, None) is None
    assert CL.clip_intervals([], None) == []


# --------------------------------------------------------------------------- #
# CLIENT-6 x PORTAL-2: a JSON import that changes a client moves the marker
# exactly as the PATCH path does, on both backends (Postgres: the mapper event;
# DynamoDB: ``_import_updated_item`` / ``_import_epic_client``).
# --------------------------------------------------------------------------- #
def _import(s, slug, edit):
    doc = s.export_doc(slug)
    edit(doc)
    out = s.import_doc(slug, doc)
    assert out["failed"] == [], out


def _epic_row(doc, key):
    return next(e for e in doc["epics"] if e["key"] == key)


def test_import_changing_a_tasks_override_clips_to_the_import(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        pubid = s.create_task(slug, {"key": "T-1", "title": "t", "client_id": b}).public_id
        _flip(s, slug, pubid, 2)

        def edit(doc):
            next(t for t in doc["tasks"] if t["public_id"] == pubid)["client_id"] = a
        lo, hi = _change(japp, lambda: _import(s, slug, edit))
        _flip(s, slug, pubid, 2)
        assert s.get_task(slug, pubid).client_id == a
        _assert_clipped(japp, slug, pubid, a, lo, hi, 2)


def test_import_changing_an_epics_override_clips_an_inheriting_task(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": b})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t",
                                     "epic_key": "EX"}).public_id
        _flip(s, slug, pubid, 2)
        lo, hi = _change(japp, lambda: _import(
            s, slug, lambda doc: _epic_row(doc, "EX").update(client_id=a)))
        _flip(s, slug, pubid, 2)
        _assert_clipped(japp, slug, pubid, a, lo, hi, 2)


def test_import_clearing_an_epics_override_clips_to_the_project_client(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.update_project(slug, {"client_id": a})
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": b})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t",
                                     "epic_key": "EX"}).public_id
        _flip(s, slug, pubid, 2)
        lo, hi = _change(japp, lambda: _import(
            s, slug, lambda doc: _epic_row(doc, "EX").update(client_id=None)))
        _flip(s, slug, pubid, 2)
        _assert_clipped(japp, slug, pubid, a, lo, hi, 2)


def test_import_changing_the_project_client_clips_an_inheriting_task(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.update_project(slug, {"client_id": b})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t"}).public_id
        _flip(s, slug, pubid, 2)
        lo, hi = _change(japp, lambda: _import(
            s, slug, lambda doc: doc["project"].update(client_id=a)))
        _flip(s, slug, pubid, 2)
        _assert_clipped(japp, slug, pubid, a, lo, hi, 2)


def test_import_moving_a_task_to_another_epic_clips_to_the_import(japp):
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EB", "title": "b", "client_id": b})
        s.create_epic(slug, {"key": "EA", "title": "a", "client_id": a})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t",
                                     "epic_key": "EB"}).public_id
        _flip(s, slug, pubid, 2)

        def edit(doc):
            next(t for t in doc["tasks"] if t["public_id"] == pubid)["epic_key"] = "EA"
        lo, hi = _change(japp, lambda: _import(s, slug, edit))
        _flip(s, slug, pubid, 2)
        _assert_clipped(japp, slug, pubid, a, lo, hi, 2)


def test_import_setting_an_epic_override_and_back_moves_no_marker(japp):
    """A document that names the epic twice, B then its stored A, changes
    nothing: no marker moves, so client A still sees the whole history."""
    s = japp.storage
    slug, a, b = _world(japp)
    with japp.app_context():
        s.create_epic(slug, {"key": "EX", "title": "x", "client_id": a})
        pubid = s.create_task(slug, {"key": "T-1", "title": "t",
                                     "epic_key": "EX"}).public_id
        _flip(s, slug, pubid, 2)
        time.sleep(PAUSE)

        def edit(doc):
            row = _epic_row(doc, "EX")
            doc["epics"] += [{**row, "client_id": b}, {**row, "client_id": a}]
        _import(s, slug, edit)
        _flip(s, slug, pubid, 1)
        full = s.list_task_status_intervals(slug, pubid)
        assert len(full) == 3
        assert s.list_task_status_intervals(slug, pubid, client_scope=a) == full


def test_dynamo_import_rebuild_stamps_the_marker_after_a_racing_transition(japp):
    """reliability-reviewer / data-reviewer P1 on dcbb99b: an import's task
    update built from a STALE read (a status change committed since the bulk
    read) loses its version pin and is rebuilt; the marker must come from the
    rebuild's own clock, never the import's start ``now``, or the interval that
    racing change closed (the OLD client's) shows to the new client. Driven
    through ``_import_put_updates`` with a stale read: no monkeypatching."""
    s = japp.storage
    if type(s).__name__ != "DynamoBackend":
        pytest.skip("DynamoDB rebuild path (Postgres stamps at flush, under the "
                    "row lock _lock_changed takes)")
    from app.storage import keys as K

    slug, a, b = _world(japp)
    with japp.app_context():
        pubid = s.create_task(slug, {"key": "T-1", "title": "t", "client_id": b}).public_id
        _flip(s, slug, pubid, 1)
        import_start = _now()                      # the import's ``now``
        stale = s._get(K.pk(slug), K.task_sk(pubid), consistent=True)
        time.sleep(PAUSE)                          # races the import:
        s.update_task(slug, pubid, {"status": "todo"}, None)  # closes in_progress
        raced = max(s.list_task_status_intervals(slug, pubid), key=lambda iv: iv.left_at)
        pid = s.get_project(slug).public_id

        def build(read):
            return s._import_updated_item(read, {CL.CLIENT_ATTR: a}, import_start)
        moved, refused = s._import_put_updates(
            [(stale, build, "T-1")], slug=slug, project_public_id=pid)
        assert (moved, refused) == (0, [])
        item = s._get(K.pk(slug), K.task_sk(pubid), consistent=True)
        assert item[CL.CLIENT_ATTR] == a
        marker = datetime.fromisoformat(item[CL.CHANGED_ATTR])
        assert marker >= raced.left_at > import_start
        # The racing transition's interval belonged to B: A never sees it.
        seen = s.list_task_status_intervals(slug, pubid, client_scope=a)
        assert all(iv.left_at > marker for iv in seen)
        assert raced.entered_at not in [iv.entered_at for iv in seen]
