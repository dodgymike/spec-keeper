"""``scripts/copy_backend.py`` must exit NON-ZERO when a project aborts mid-copy.

``main`` wraps each project in ``except Exception`` so that one bad project does
not abort the whole run (deliberate). But the handler only called
``Report.warn``, which appends to a list that **nothing in the exit-code path
reads** -- and entities never reached contribute no ``failed``. So an exception
escaping ``copy_project_all`` (a DynamoDB throttle, a dropped Postgres
connection, ...) left a HALF-COPIED destination and returned **0**: an
automated caller saw success.

Two details make it invisible rather than merely wrong:

* ``Report.render`` skips entities absent from ``stats``, so the operator sees a
  table listing only what *succeeded* -- not zero rows for what was missed.
* the run is reported entity-by-entity, so "projects 1 / epics 3" reads exactly
  like a small project that copied cleanly.

These tests are unit-level on purpose: ``build_backend`` is stubbed, so no
Postgres and no DynamoDB Local are involved, and the assertion is on ``main``'s
RETURN VALUE -- the thing a CI job or shell caller actually branches on -- not
on an internal aggregate that merely feeds it.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

from app.storage.errors import BackendUnavailable

# ``scripts/`` is not a package -- load the script as a module by file path.
# Registered in sys.modules because copy_backend.py uses module-level
# ``@dataclass``, which needs ``sys.modules[cls.__module__]`` to resolve hints.
_SPEC = importlib.util.spec_from_file_location(
    "copy_backend",
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "copy_backend.py",
)
copy_backend = importlib.util.module_from_spec(_SPEC)
sys.modules["copy_backend"] = copy_backend
_SPEC.loader.exec_module(copy_backend)

ARGV = ["--source", "postgres", "--dest", "dynamodb", "--project", "demo"]


class _StubImpl:
    """Never called: every test here patches ``copy_project_all`` above it."""


def _stub_build_backend(monkeypatch):
    """Stub ``build_backend`` so ``main`` needs no live backend of either kind."""
    def _build(role, kind):
        return copy_backend.Backend(role=role, kind=kind, impl=_StubImpl())

    monkeypatch.setattr(copy_backend, "build_backend", _build)


def test_main_exits_nonzero_when_a_project_aborts_midway(monkeypatch, capsys):
    """THE regression: an exception escaping ``copy_project_all`` after partial
    progress must make ``main`` return 1, not 0."""
    _stub_build_backend(monkeypatch)

    def _boom(self, slug):
        # Partial progress: the projects row and its epics landed on the dest,
        # then the backend went away. Everything after this point -- tasks,
        # notes, commits, relations, reservations, counters, events, decisions,
        # chain runs -- is never attempted, so it contributes no ``failed``.
        self.report.add("projects", copied=1)
        self.report.add("epics", copied=3)
        raise BackendUnavailable("simulated outage mid-project")

    monkeypatch.setattr(copy_backend.Copier, "copy_project_all", _boom)

    rc = copy_backend.main(ARGV)

    assert rc == 1, (
        "a project aborted mid-copy left a half-copied destination; main() "
        "must return non-zero or an automated caller reads the run as a success"
    )


def test_aborted_project_is_visible_in_the_rendered_report(monkeypatch, capsys):
    """The operator-facing half: the abort must appear in the report body, not
    only in a warning list that the exit code ignores."""
    _stub_build_backend(monkeypatch)

    def _boom(self, slug):
        self.report.add("projects", copied=1)
        raise BackendUnavailable("simulated outage mid-project")

    monkeypatch.setattr(copy_backend.Copier, "copy_project_all", _boom)

    copy_backend.main(ARGV)

    out = capsys.readouterr().out
    # Assert on the REPORT TABLE, not the warnings list: the warnings block
    # already said "aborted" before the fix, and it is precisely the signal the
    # exit-code path ignores -- so matching it anywhere in stdout would pass on
    # the broken behaviour. Everything before the "warnings (" block is the
    # rendered table.
    table = out.split("warnings (")[0]
    assert "aborted" in table.lower(), (
        "the rendered report TABLE must state that a project aborted; a run "
        "that tabulates only the entities it managed to copy reads as clean"
    )


def test_main_still_exits_zero_on_a_fully_clean_run(monkeypatch):
    """Guard against over-correcting to 'always 1': a run where every project
    completes must still return 0."""
    _stub_build_backend(monkeypatch)

    def _ok(self, slug):
        self.report.add("projects", copied=1)

    monkeypatch.setattr(copy_backend.Copier, "copy_project_all", _ok)

    assert copy_backend.main(ARGV) == 0


def test_failed_items_still_drive_the_exit_code(monkeypatch):
    """The pre-existing signal must keep working: a per-item ``failed`` (no
    abort at all) still exits 1."""
    _stub_build_backend(monkeypatch)

    def _partial(self, slug):
        self.report.add("tasks", copied=2, failed=1)

    monkeypatch.setattr(copy_backend.Copier, "copy_project_all", _partial)

    assert copy_backend.main(ARGV) == 1
