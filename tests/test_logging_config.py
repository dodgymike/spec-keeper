"""LOG_LEVEL-driven root logging config (follow-up to LOCK-7).

Covers ``app._configure_logging``/``app._resolve_level`` (``app/__init__.py``),
which now runs as the FIRST thing ``create_app()`` does. Before this existed,
nothing in ``app/`` ever called ``logging.basicConfig``/``dictConfig``, so root
sat at the ``logging`` module's built-in default (``WARNING``) and every INFO
lock line (``lock_acquired``/``lock_released``/``lock_recovered``/``lock_reaped``,
``app/storage/locks.py``) was silently dropped before it ever reached a handler.

Most tests below build their OWN app via a local ``_build_app`` helper (a
``TestConfig`` subclass with an explicit ``LOG_LEVEL``, never ``os.environ``
mutation) rather than reusing the shared, session-scoped ``app`` fixture from
``conftest.py``: each test needs to observe what a FRESH ``create_app()`` call
does to the ROOT logger under a specific ``LOG_LEVEL``, and the session
fixture's own ``create_app()`` call already happened once, before any test in
this file runs. ``_build_app`` never touches the database (``create_app`` itself
never calls ``db.create_all``/``drop_all`` — only the ``flask init-db`` CLI and
the session ``app`` fixture do), so it cannot race the session-scoped fixture
that owns the schema's lifecycle for the whole suite.

The one exception is ``test_stock_app_default_level_emits_lock_acquired`` (the
task's own recorded ``proof_cmd`` target): it needs a REAL lock acquire through
the storage layer against a real database, so it reuses the established
``app``/``project`` fixtures and the local ``store`` fixture pattern from
``tests/test_locks_observability.py``.

Hygiene: every test here mutates PROCESS-GLOBAL logging state (root's level,
root's handler list, the "app" logger's level/handlers, and the level of every
library logger either floor tuple names, plus "app.storage.locks"). The autouse
``_isolate_logging_state`` fixture snapshots and restores all of it around every
test in this file, so a leaked DEBUG root level or a stray handler can never
poison an unrelated test elsewhere in the (large, session-fixture-sharing) suite.
"""
from __future__ import annotations

import io
import json
import logging

import pytest

from app import _resolve_level, create_app
from app.config import TestConfig

#: Mirrors app.__init__._LIB_INFO_FLOOR — deliberately duplicated (not imported)
#: so a regression that shrinks that tuple in app/__init__.py fails a test here
#: instead of silently changing a constant nobody re-checks.
_LIB_INFO_FLOOR = ("werkzeug", "requests")

#: Mirrors app.__init__._LIB_WARNING_FLOOR — same reasoning, same duplication.
_LIB_WARNING_FLOOR = (
    "sqlalchemy", "psycopg", "mangum", "botocore", "boto3", "urllib3", "s3transfer",
    "alembic",
)

#: Every logger this file's tests may mutate the level of, watched by the
#: autouse isolation fixture below.
_WATCHED_LOGGER_NAMES = _LIB_INFO_FLOOR + _LIB_WARNING_FLOOR + ("app.storage.locks",)


@pytest.fixture(autouse=True)
def _isolate_logging_state():
    """Snapshot and restore every piece of process-global logging state this
    file's tests can mutate, around EACH test.

    Handler lists are restored via slice-assignment (``handlers[:] = ...``) so
    the SAME list object other code may already hold a reference to (e.g.
    pytest's own logging plugins) is kept, rather than replaced."""
    root = logging.getLogger()
    saved_root_level = root.level
    saved_root_handlers = list(root.handlers)

    app_logger = logging.getLogger("app")
    saved_app_level = app_logger.level
    saved_app_handlers = list(app_logger.handlers)

    saved_lib_levels = {
        name: logging.getLogger(name).level for name in _WATCHED_LOGGER_NAMES
    }
    try:
        yield
    finally:
        root.setLevel(saved_root_level)
        root.handlers[:] = saved_root_handlers
        app_logger.setLevel(saved_app_level)
        app_logger.handlers[:] = saved_app_handlers
        for name, level in saved_lib_levels.items():
            logging.getLogger(name).setLevel(level)


def _build_app(log_level="INFO"):
    """A fresh app via ``create_app()`` with an explicit ``LOG_LEVEL`` on a
    ``TestConfig`` subclass. Never mutates ``os.environ``; never touches the
    database (see module docstring)."""
    class _Cfg(TestConfig):
        LOG_LEVEL = log_level

    return create_app(_Cfg)


# --------------------------------------------------------------------------- #
# 1. Lambda shape: the load-bearing test. The AWS Lambda runtime installs its
# own root handler and (per infra/terraform/lambda.tf, which sets no LOG_LEVEL)
# leaves root at WARNING before any app code runs. create_app() must still (a)
# move root's LEVEL to LOG_LEVEL's resolved value despite the pre-existing
# handler — the exact thing logging.basicConfig() would NOT do, since it is a
# documented no-op once root already has a handler; (b) add no second handler
# (a second handler would duplicate every line and break Lambda's log format);
# and (c) let a real INFO record from "app.storage.locks" reach that
# pre-existing handler EXACTLY ONCE — the duplicate-line regression guard for
# Flask's default_handler NOT also attaching to logger "app".
# --------------------------------------------------------------------------- #
def test_lambda_shape_overrides_runtime_level_without_adding_a_handler_or_duplicating_lines():
    root = logging.getLogger()
    root.handlers[:] = []  # isolate from pytest's own logging-plugin handlers

    stream = io.StringIO()
    lambda_handler = logging.StreamHandler(stream)
    lambda_handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(lambda_handler)
    root.setLevel(logging.WARNING)  # the measured pre-fix deployed Lambda level

    before_handlers = list(root.handlers)

    _build_app(log_level="INFO")

    # (a) LEVEL was actually applied despite the pre-existing handler.
    assert root.level == logging.INFO
    # (b) handler COUNT is unchanged — no second handler was added.
    assert len(root.handlers) == len(before_handlers)
    assert list(root.handlers) == before_handlers

    marker = "lambda-shape-marker-9f3c"
    logging.getLogger("app.storage.locks").info(marker)

    # (c) the line reaches the pre-existing handler EXACTLY ONCE.
    assert stream.getvalue().count(marker) == 1
    # (c2) and the real duplicate-line mechanism is asserted directly: Flask's
    # default_handler must NOT have been attached to logger "app" (the ancestor
    # of app.storage.locks). Counting this stream alone cannot catch that —
    # Flask's handler writes to wsgi_errors_stream/sys.stderr, not here — so the
    # second emission would be invisible to (c). _configure_logging running
    # before anything touches app.logger is what makes has_level_handler find
    # root's handler and attach nothing.
    application = create_app(TestConfig)
    assert application.logger.handlers == []
    assert logging.getLogger("app").handlers == []


# --------------------------------------------------------------------------- #
# 2. Idempotency with a bare root: create_app() called twice must add exactly
# one handler in total, not one per call.
# --------------------------------------------------------------------------- #
def test_idempotent_handler_install_on_bare_root_across_two_creates():
    root = logging.getLogger()
    root.handlers[:] = []

    _build_app()
    assert len(root.handlers) == 1

    _build_app()  # a second create_app() must add nothing further.
    assert len(root.handlers) == 1


# --------------------------------------------------------------------------- #
# 3. _resolve_level parsing table.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raw, expected_level, expected_bad",
    [
        ("INFO", logging.INFO, None),
        ("info", logging.INFO, None),
        ("debug", logging.DEBUG, None),
        ("20", logging.INFO, None),
        (logging.DEBUG, logging.DEBUG, None),  # non-str int input must not raise
        (None, logging.INFO, None),            # unset -> the default, no warning
        ("", logging.INFO, None),              # empty -> the default, no warning
        ("NOTSET", logging.INFO, "NOTSET"),    # NOTSET on root means "emit everything"
        ("0", logging.INFO, "0"),              # same trap via the numeric path
        ("999", logging.INFO, "999"),          # above CRITICAL
        ("bogus", logging.INFO, "bogus"),      # unparseable
    ],
)
def test_resolve_level_parsing_table(raw, expected_level, expected_bad):
    level, bad_value = _resolve_level(raw)
    assert level == expected_level
    assert bad_value == expected_bad


# --------------------------------------------------------------------------- #
# 4. An invalid LOG_LEVEL is logged safely: no raw newline reaches the log
# stream (a log-injection guard — %r/repr escapes it) and a >50-char value is
# truncated. Boot must not fail.
# --------------------------------------------------------------------------- #
def test_invalid_log_level_with_newline_is_logged_safely_and_truncated(caplog):
    caplog.set_level(logging.WARNING, logger="app")
    raw = "bogus\nINJECTED" + "z" * 100
    assert len(raw) > 50

    application = _build_app(log_level=raw)
    assert application is not None  # boot must not fail on a hostile LOG_LEVEL

    hits = [
        r for r in caplog.records
        if r.name == "app" and r.levelno == logging.WARNING
        and "invalid LOG_LEVEL" in r.getMessage()
    ]
    assert len(hits) == 1, [r.getMessage() for r in caplog.records]
    message = hits[0].getMessage()

    # No raw newline reached the formatted message — %r escapes it.
    assert "\n" not in message
    # Truncated to 50 chars BEFORE being repr'd/quoted.
    assert repr(raw[:50]) in message
    assert repr(raw) not in message


# --------------------------------------------------------------------------- #
# 5. Library floors: at DEBUG every _LIB_WARNING_FLOOR name floors to at least
# WARNING and every _LIB_INFO_FLOOR name floors to at least INFO (this is what
# stops mangum.http's per-request INFO line writing a Cognito email — usernames
# ARE emails — into CloudWatch, and stops botocore/urllib3 credential/URL
# detail). At ERROR the floors must NOT make them louder — both use max(), so a
# library never gets LOUDER than LOG_LEVEL, only quieter.
# --------------------------------------------------------------------------- #
def test_library_floors_hold_at_debug_and_do_not_get_louder_at_error():
    _build_app(log_level="DEBUG")
    for name in _LIB_INFO_FLOOR:
        assert logging.getLogger(name).level >= logging.INFO, name
    for name in _LIB_WARNING_FLOOR:
        assert logging.getLogger(name).level >= logging.WARNING, name

    _build_app(log_level="ERROR")
    for name in _LIB_INFO_FLOOR + _LIB_WARNING_FLOOR:
        assert logging.getLogger(name).level == logging.ERROR, name


# --------------------------------------------------------------------------- #
# THE acceptance criterion (the task's own recorded proof_cmd targets this test
# by name: `pytest -q tests/test_logging_config.py -k "lock_acquired and
# default_level"`).
# --------------------------------------------------------------------------- #
@pytest.fixture()
def store(app, project):
    """Established pattern, reused verbatim from
    tests/test_locks_observability.py: the storage handle for the shared,
    session-scoped, backend-parametrised ``app`` fixture."""
    with app.app_context():
        yield app.storage


def test_stock_app_default_level_emits_lock_acquired(store, caplog):
    """A STOCK app (default LOG_LEVEL, i.e. the shared session ``app`` fixture
    from conftest.py, which never overrides LOG_LEVEL) actually surfaces the
    lock_acquired INFO line through a REAL lock acquire driven through the
    storage layer. This is the one test that proves root ended up at INFO in a
    real, wired-together app — not merely that _configure_logging computed the
    right int in isolation.

    Deliberately NO caplog.set_level()/at_level() call, and root's level is
    never hand-set here — that is exactly what this criterion forbids. A future
    reader must not "helpfully" add a set_level: doing so would make this test
    pass even if _configure_logging regressed to a no-op (root back at
    WARNING), which defeats the entire point — this test must observe whatever
    the app's OWN boot path actually configured, via the plain caplog fixture,
    same as production log capture."""
    store.acquire_lock("demo", "res:log-level-check", holder="agent-x",
                        ttl_seconds=60)

    hits = []
    for record in caplog.records:
        if record.name != "app.storage.locks":
            continue
        try:
            payload = json.loads(record.getMessage())
        except ValueError:
            continue
        if payload.get("lock_event") == "lock_acquired":
            hits.append((record, payload))

    assert hits, (
        "no lock_acquired record observed via plain caplog; the plain fixture "
        "only captures what actually propagates through the ROOT logger's "
        "configured level, so an empty result here means root is back at (or "
        "above) WARNING — exactly the pre-fix bug."
    )
    record, payload = hits[-1]
    assert record.levelno == logging.INFO
    assert payload["holder"] == "agent-x"
    assert payload["resource"] == "res:log-level-check"
