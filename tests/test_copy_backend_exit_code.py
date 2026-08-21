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


def test_a_benign_warning_alone_does_not_change_the_exit_code(monkeypatch):
    """The over-correction this fix could most plausibly have made, and the one
    the other guard tests do NOT catch: counting ``len(report.warnings)``
    instead of a dedicated counter would pass every other test in this file
    while regressing a keyless-task run to exit 1.

    ``warn`` is advisory by design -- ``copy_commits``/``copy_task_notes``/
    ``copy_relations``/``copy_chain_runs`` all emit one for a task with no
    human key -- so a run whose only blemish is a warning must still exit 0."""
    _stub_build_backend(monkeypatch)

    def _warn_only(self, slug):
        self.report.add("tasks", copied=1)
        self.report.warn("commits: task 'x' keyless — skipped")

    monkeypatch.setattr(copy_backend.Copier, "copy_project_all", _warn_only)

    assert copy_backend.main(ARGV) == 0, (
        "a warning is advisory and must not trip the exit code; only a "
        "`failed` item or an aborted project may"
    )


def test_all_projects_one_aborts_one_succeeds(monkeypatch, capsys):
    """The multi-project path: ``--all`` with project 1 aborting and project 2
    copying cleanly must exit 1, AND must still render project 2's rows -- the
    per-project ``except`` exists precisely so one bad project does not abort
    the rest, and that has to keep working."""
    _stub_build_backend(monkeypatch)

    class _ManyProjects:
        def list_projects(self):
            return [type("P", (), {"slug": "p1"})(), type("P", (), {"slug": "p2"})()]

    monkeypatch.setattr(
        copy_backend, "build_backend",
        lambda role, kind: copy_backend.Backend(
            role=role, kind=kind, impl=_ManyProjects(),
        ),
    )

    def _one_bad(self, slug):
        if slug == "p1":
            raise BackendUnavailable("simulated outage on p1")
        self.report.add("tasks", copied=7)

    monkeypatch.setattr(copy_backend.Copier, "copy_project_all", _one_bad)

    rc = copy_backend.main(["--source", "postgres", "--dest", "dynamodb", "--all"])

    out = capsys.readouterr().out
    assert rc == 1, "one aborted project must fail the whole run"
    # Anchor on the tasks ROW, not on the bare digit anywhere in stdout: "7"
    # would match incidentally elsewhere in the output.
    task_rows = [ln for ln in out.splitlines() if ln.startswith("tasks")]
    assert task_rows and "7" in task_rows[0], (
        "the healthy project's rows must still be reported when a sibling "
        "project aborted"
    )


def test_dry_run_abort_does_not_claim_the_destination_was_touched(
    monkeypatch, capsys
):
    """A dry run never writes, so the abort line must not tell the operator the
    DESTINATION is incomplete -- that would send them to inspect or clean a
    destination this run did not touch. What is incomplete is the PREVIEW."""
    _stub_build_backend(monkeypatch)

    def _boom(self, slug):
        self.report.add("projects", would=1)
        raise BackendUnavailable("simulated outage mid-project")

    monkeypatch.setattr(copy_backend.Copier, "copy_project_all", _boom)

    rc = copy_backend.main(ARGV + ["--dry-run"])

    out = capsys.readouterr().out
    assert rc == 1, (
        "a dry run that could not finish its survey must still exit 1 -- in "
        "dry-run nothing records `failed`, so before this fix a dry run could "
        "only ever return 0 and silently under-reported"
    )
    assert "aborted projects: 1" in out
    assert "destination is INCOMPLETE" not in out, (
        "nothing was written in --dry-run; claiming the destination is "
        "incomplete sends the operator after a destination this run never "
        "touched"
    )
    assert "UNDER-REPORT" in out, (
        "the dry-run wording must say the 'would' counts under-report"
    )


def test_the_aborted_project_is_named_even_past_the_warning_truncation(
    monkeypatch, capsys
):
    """The abort's IDENTITY must survive ``render``'s 50-warning truncation.

    This is the most likely abort profile, not a corner case: a degrading
    backend throws per-item many times before it throws fatally, so the abort
    warning -- appended LAST -- is exactly the line truncation eats. Announcing
    "aborted projects: 1" while the slug has been truncated away tells the
    operator something is half-copied on an ``--all`` run without telling them
    WHICH, which is the decision the non-zero exit exists to prompt.
    """
    _stub_build_backend(monkeypatch)

    def _noisy_then_boom(self, slug):
        for i in range(60):
            self.report.add("tasks", failed=1)
            self.report.warn(f"tasks: item {i} failed")
        raise BackendUnavailable("simulated outage after many item failures")

    monkeypatch.setattr(copy_backend.Copier, "copy_project_all", _noisy_then_boom)

    rc = copy_backend.main(ARGV)
    out = capsys.readouterr().out

    assert rc == 1
    # The warnings list IS truncated -- that is the precondition this guards.
    assert "and 11 more" in out, "precondition: the warnings list must truncate"
    # The abort warning naming the project really was eaten by truncation.
    assert "project demo: aborted" not in out, (
        "precondition: the abort WARNING must have been truncated away, or "
        "this test is not exercising the case it claims to"
    )
    # Anchor on the abort LINE itself, not on the whole pre-warnings region:
    # the run header ("copying 1 project(s) ...: demo") also contains the slug,
    # so asserting against the region would pass without the fix.
    abort_lines = [ln for ln in out.splitlines()
                   if ln.startswith("aborted projects:")]
    assert abort_lines, "the report must carry an 'aborted projects:' line"
    assert "demo" in abort_lines[0], (
        "the aborted project's slug must be named ON the abort line, which "
        "truncation cannot reach -- not only in the warning that truncation ate"
    )
