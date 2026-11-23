"""Regression test for the ``copy_backend.py`` P0 (spec-server task 7972fe66
fix): the LIST-projection change (``list_tasks``/``list_tasks_page`` return
DTOs with ``commits``/``notes`` always empty, see ``app/storage/base.py``)
silently broke ``scripts/copy_backend.py``'s ``Copier._all_tasks`` -- the sole
enumeration point ``copy_commits``/``copy_task_notes`` both read
``t.commits``/``t.notes`` off of directly. Before the fix, a full backend
migration copied ZERO notes and ZERO commits while reporting success --
total silent loss of the task audit journal.

The fix re-hydrates each row through ``get_task`` (the DETAIL projection) in
``_all_tasks``. This test proves the enumeration returns populated DTOs, and
that the two real consumers (``copy_commits``/``copy_task_notes``) actually
carry that data through to the destination writer -- the same DTO list that
was previously always empty here after the projection split.

Runs cross-backend (``app``/``project`` fixtures parametrise the source over
``STORAGE_BACKEND``): the source backend is whichever the test is running
under, the destination is a fake in-process recorder so the test needs no
second live backend to prove the DTOs are populated and consumed.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

from app.storage.errors import BackendUnavailable, NotFound

# ``scripts/`` is not a package -- load the script as a module by file path,
# mirroring tests/test_reconcile_ghost_relations.py. Registered in
# sys.modules (unlike that simpler precedent) because copy_backend.py uses
# module-level ``@dataclass``, which needs ``sys.modules[cls.__module__]`` to
# resolve type hints -- exec_module on an unregistered module raises
# AttributeError on the first ``@dataclass`` class.
_SPEC = importlib.util.spec_from_file_location(
    "copy_backend",
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "copy_backend.py",
)
copy_backend = importlib.util.module_from_spec(_SPEC)
sys.modules["copy_backend"] = copy_backend
_SPEC.loader.exec_module(copy_backend)

BASE = "/api/v1/projects/demo/tasks"


def _seed_task_with_note_and_commit(client, key="CB-1"):
    client.post(BASE, json={"title": "t", "key": key})
    client.post(f"{BASE}/{key}/notes", json={"body": "a note", "visibility": "client",
                                           "author": "reviewer"})
    client.post(f"{BASE}/{key}/commits", json={"sha": "deadbeef"})


class _FakeDestImpl:
    """Records what the writers were handed, without touching a real backend."""

    def __init__(self):
        self.commit_calls = []
        self.note_calls = []

    def add_commit(self, slug, ident, data):
        self.commit_calls.append((slug, ident, data))
        return None

    def append_task_note(self, slug, ident, data, *, author_label=None):
        # L8: the copier passes the source label as a keyword, not in ``data``.
        self.note_calls.append((slug, ident, {**data, "author_label": author_label}))
        return None


def test_all_tasks_rehydrates_notes_and_commits(app, client, project):
    """``Copier._all_tasks`` must hand back DTOs with notes/commits POPULATED,
    never empty -- this is the exact defect: ``list_tasks`` alone (the LIST
    projection) would return them empty here."""
    _seed_task_with_note_and_commit(client, "CB-1")

    src = copy_backend.Backend(role="source", kind=app._backend, impl=app.storage)
    dest = copy_backend.Backend(role="dest", kind="fake", impl=_FakeDestImpl())
    report = copy_backend.Report(dry_run=False)
    copier = copy_backend.Copier(src, dest, report)

    # The Postgres adapter reads the global Flask-SQLAlchemy session, which
    # needs a pushed app context outside of a request (the test client pushes
    # one only for the duration of each request it makes).
    with app.app_context():
        tasks = copier._all_tasks(src.impl, project)

    task = next(t for t in tasks if t.key == "CB-1")
    assert len(task.notes) >= 1, "notes must not be empty after re-hydration"
    assert len(task.commits) >= 1, "commits must not be empty after re-hydration"


def test_copy_commits_and_notes_consume_populated_dtos(app, client, project):
    """The highest-value assertion: the real ``copy_commits``/``copy_task_notes``
    consumers, fed the DTO list ``_all_tasks`` returns, must actually copy
    something -- before the fix they always copied 0 of each and the run
    still reported success."""
    _seed_task_with_note_and_commit(client, "CB-2")

    src = copy_backend.Backend(role="source", kind=app._backend, impl=app.storage)
    fake_dest_impl = _FakeDestImpl()
    dest = copy_backend.Backend(role="dest", kind="fake", impl=fake_dest_impl)
    report = copy_backend.Report(dry_run=False)
    copier = copy_backend.Copier(src, dest, report)

    with app.app_context():
        tasks = copier._all_tasks(src.impl, project)
        copier.copy_commits(project, tasks)
        copier.copy_task_notes(project, tasks)

    assert fake_dest_impl.commit_calls, "copy_commits copied zero commits"
    assert fake_dest_impl.note_calls, "copy_task_notes copied zero notes"
    # ACCESS-7: the note's visibility is carried, never reset to the default.
    assert {d["visibility"] for _, _, d in fake_dest_impl.note_calls} == {"client"}
    # L8: the label is carried as stored, never re-derived by the copier.
    assert {d["author_label"] for _, _, d in fake_dest_impl.note_calls} == {"reviewer"}
    assert report.stats["commits"].copied >= 1
    assert report.stats["task_notes"].copied >= 1


class _FlakyGetTaskBackend:
    """Wraps a real backend impl, delegating everything to it except
    ``get_task``: raises ``not_found_for`` (once) with the given exception,
    and delegates to the real ``get_task`` for every other public_id."""

    def __init__(self, real_impl, not_found_for: str, exc):
        self._real = real_impl
        self._not_found_for = not_found_for
        self._exc = exc

    def list_tasks(self, slug, params):
        return self._real.list_tasks(slug, params)

    def get_task(self, slug, ident):
        if ident == self._not_found_for:
            raise self._exc
        return self._real.get_task(slug, ident)


def test_all_tasks_skips_task_deleted_between_list_and_rehydrate(
    app, client, project
):
    """A task deleted between the ``list_tasks`` page read and the per-task
    ``get_task`` re-read (TOCTOU) must be SKIPPED, not abort the whole
    migration: ``_all_tasks`` must not raise, must return every other task,
    and must record a ``report.warn`` naming the skipped task.

    Also covers the reliability-reviewer P1 fix: a skipped task must be
    counted as ``failed`` in ``report.stats["tasks"]`` (not left uncounted,
    and not counted as ``skipped``, which in this tool means an idempotent
    no-op already present on the destination and does NOT affect the exit
    code). ``main`` computes ``total_failed = sum(s.failed for s in
    report.stats.values())`` and exits 1 iff that is non-zero, so this test
    asserts directly on that aggregate expression -- the same one driving
    the exit code -- rather than invoking ``main`` itself."""
    _seed_task_with_note_and_commit(client, "CB-3")
    _seed_task_with_note_and_commit(client, "CB-4")

    with app.app_context():
        gone = app.storage.get_task(project, "CB-3")

    flaky = _FlakyGetTaskBackend(app.storage, gone.public_id, NotFound())
    report = copy_backend.Report(dry_run=False)
    src = copy_backend.Backend(role="source", kind=app._backend, impl=flaky)
    dest = copy_backend.Backend(role="dest", kind="fake", impl=_FakeDestImpl())
    copier = copy_backend.Copier(src, dest, report)

    with app.app_context():
        tasks = copier._all_tasks(flaky, project)

    keys = {t.key for t in tasks}
    assert "CB-3" not in keys, "the deleted-mid-run task must be skipped"
    assert "CB-4" in keys, "other tasks must still be returned"
    assert any("CB-3" in w for w in report.warnings), (
        "a NotFound during re-hydration must be recorded as a named warning"
    )
    assert report.stats["tasks"].failed == 1, (
        "a task dropped during re-hydration must be counted as failed, or "
        "the migration silently loses data while reporting success"
    )
    assert report.stats["tasks"].skipped == 0, (
        "a dropped task is a genuine failure to copy it, not an idempotent "
        "skip -- it must not be counted as skipped"
    )
    total_failed = sum(s.failed for s in report.stats.values())
    assert total_failed >= 1, (
        "the aggregate that main() sums to decide the exit code must be "
        "non-zero so a run that drops a task exits 1, not 0"
    )


def test_all_tasks_does_not_swallow_backend_unavailable(app, client, project):
    """The guard catches ``NotFound`` narrowly, not a broad ``except
    Exception`` -- a real backend outage (``BackendUnavailable``) during
    re-hydration must still abort ``_all_tasks`` rather than being
    misreported as a skipped task."""
    _seed_task_with_note_and_commit(client, "CB-5")

    with app.app_context():
        target = app.storage.get_task(project, "CB-5")

    flaky = _FlakyGetTaskBackend(
        app.storage, target.public_id, BackendUnavailable("down")
    )
    report = copy_backend.Report(dry_run=False)
    src = copy_backend.Backend(role="source", kind=app._backend, impl=flaky)
    dest = copy_backend.Backend(role="dest", kind="fake", impl=_FakeDestImpl())
    copier = copy_backend.Copier(src, dest, report)

    with app.app_context():
        try:
            copier._all_tasks(flaky, project)
        except BackendUnavailable:
            pass
        else:
            raise AssertionError(
                "BackendUnavailable must propagate out of _all_tasks, not be "
                "swallowed as a skipped task"
            )


def test_task_list_out_field_set_is_task_out_minus_commits_notes():
    """Schema unit test: the LIST projection (``TaskListOut``) exposes exactly
    the DETAIL projection's (``TaskOut``) field set minus ``commits`` and
    ``notes`` -- no other field is added, dropped, or renamed between the two
    projections. This does NOT assert anything about how ``class Meta`` on
    either schema relates to the other -- see
    ``test_task_list_out_meta_inherits_task_out_meta`` for that."""
    from app.schemas import TaskListOut, TaskOut

    detail_fields = set(TaskOut().fields)
    list_fields = set(TaskListOut().fields)
    # SPRINT-1: ``advisories`` is documented on the detail schema only (it is a
    # write-response key, never on a list row), so it is excluded too.
    omitted = {"commits", "notes", "advisories"}
    assert detail_fields - list_fields == omitted
    assert list_fields == detail_fields - omitted


def test_task_list_out_meta_inherits_task_out_meta():
    """Structural guard: ``TaskListOut.Meta`` must actually SUBCLASS
    ``TaskOut.Meta`` (``class Meta(TaskOut.Meta): ...``), not merely happen to
    look similar -- a child ``class Meta`` SHADOWS rather than merges with its
    parent's (verified empirically), so a future ``Meta`` option added to
    ``TaskOut`` (e.g. ``unknown``/``ordered``) would silently fail to apply to
    ``TaskListOut`` if this inheritance link were ever dropped in favour of a
    bare ``class Meta:``. This passes or fails purely on the inheritance
    relationship -- it holds even if ``TaskOut.Meta`` carries no options at
    all today, and it does NOT re-check the field-set delta (see the sibling
    test above for that)."""
    from app.schemas import TaskListOut, TaskOut

    assert "Meta" in TaskOut.__dict__, (
        "TaskOut must declare an explicit class Meta for TaskListOut to "
        "inherit from, rather than relying on marshmallow's implicit default"
    )
    assert issubclass(TaskListOut.Meta, TaskOut.Meta), (
        "TaskListOut.Meta must subclass TaskOut.Meta (class "
        "Meta(TaskOut.Meta): ...) -- a bare `class Meta:` would shadow "
        "rather than inherit TaskOut's Meta options"
    )


def test_storage_honours_the_copier_label_and_sub_keywords(app, client, project):
    """L8 (ACCESS-7): the trusted copier's keyword-only ``author_label=`` /
    ``agent_sub=`` are written verbatim by BOTH adapters (outside a request,
    as the copier runs), so a copy keeps the source row's label and verified
    sub instead of re-deriving them."""
    import uuid
    client.post(BASE, json={"title": "t", "key": "CB-9"})
    sub = str(uuid.uuid4())
    with app.app_context():
        app.storage.append_task_note(project, "CB-9", {"body": "n", "author": sub},
                                     author_label="reviewer")
        app.storage.create_event(project, {"event_type": "ping", "agent": "planner",
                                           "payload": {}}, agent_sub=sub)
        (n,) = app.storage.list_task_notes(project, "CB-9")
        assert (n.author, n.author_label) == (sub, "reviewer")
        (e,) = app.storage.list_events(project, {"event_type": "ping", "offset": 0,
                                                 "limit": 5})
        assert (e.agent, e.agent_sub) == ("planner", sub)
        # Without the keywords, outside a request: asserted values, no sub.
        app.storage.append_task_note(project, "CB-9", {"body": "m", "author": "x"})
        assert app.storage.list_task_notes(project, "CB-9")[-1].author_label == "x"
