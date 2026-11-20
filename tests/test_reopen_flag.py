"""BOARDUI-5 step 1 (staged, human decision 2026-11-19): ``POST /status``
accepts an optional ``reopen`` boolean and does NOT enforce it yet.

* A finished -> open ``/status`` (finished = ``TERMINAL_STATUSES``: done,
  superseded, cancelled) without ``reopen: true`` still commits, and logs ONE
  ``{"status_event": "reopen_without_flag", ...}`` WARNING after the commit.
* With ``reopen: true``, or on any other transition, nothing is logged.
* PATCH is untouched (it neither accepts the flag nor logs).
* A reopen still writes its STATUSLOG-2 interval, and a verified human
  reopening into ``in_progress`` still starts their TIME-5 timer.

Runs on both backends via the parametrised ``app`` fixture.
"""
from __future__ import annotations

import json
import logging

import pytest
from flask import g

from app.storage import reopen as RO
from app.storage import timers as T
from tests.test_timers_storage import _call, _running, _sub

SLUG = "demo"
BASE = f"/api/v1/projects/{SLUG}/tasks"
LOGGER = "app.storage.reopen"


def _mk(client, key):
    r = client.post(BASE, json={"title": key, "key": key})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _status(client, ident, status, **body):
    return client.post(f"{BASE}/{ident}/status", json={"status": status, **body})


def _finished(client, key, status="done"):
    _mk(client, key)
    r = _status(client, key, status)
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _events(caplog):
    return [json.loads(r.getMessage()) for r in caplog.records
            if r.name == LOGGER and "status_event" in r.getMessage()]


# --------------------------------------------------------------------------- #
# the shared predicate
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("frm,to,want", [
    ("done", "todo", True),
    ("superseded", "todo", True),
    ("cancelled", "in_progress", True),
    ("done", "blocked", True),
    ("done", "deferred", True),
    ("done", "cancelled", False),        # finished -> finished
    ("done", "done", False),
    ("todo", "in_progress", False),      # open -> open
    ("todo", "done", False),             # finishing
    (None, "todo", False),
])
def test_is_reopen(frm, to, want):
    assert RO.is_reopen(frm, to) is want


# --------------------------------------------------------------------------- #
# schema
# --------------------------------------------------------------------------- #
def test_reopen_is_optional_and_documented_in_openapi(app, client, project):
    spec = client.get("/openapi.json").get_json()
    props = spec["components"]["schemas"]["StatusIn"]["properties"]
    assert props["reopen"]["type"] == "boolean"
    assert "will become required" in props["reopen"]["description"]


def test_non_boolean_reopen_is_422_and_writes_nothing(app, client, project):
    t = _finished(client, "NB-1")
    r = _status(client, "NB-1", "todo", reopen="perhaps")
    assert r.status_code == 422, r.get_json()
    after = client.get(f"{BASE}/NB-1").get_json()
    assert after["status"] == "done" and after["version"] == t["version"]


# --------------------------------------------------------------------------- #
# step 1: accepted, not enforced, warned
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("finished", ["done", "superseded", "cancelled"])
def test_reopen_without_flag_still_succeeds_and_warns_once(
        app, client, project, caplog, finished):
    t = _finished(client, "RW-1", finished)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        r = _status(client, "RW-1", "todo", agent="alice")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["status"] == "todo"
    assert r.get_json()["version"] == t["version"] + 1
    (ev,) = _events(caplog)
    assert ev == {"status_event": "reopen_without_flag", "project": SLUG,
                  "task": t["public_id"], "from_status": finished,
                  "to_status": "todo", "agent": "alice"}
    (rec,) = [r for r in caplog.records if r.name == LOGGER]
    assert rec.levelno == logging.WARNING


@pytest.mark.parametrize("flag", [True, "true"])
def test_reopen_with_flag_succeeds_silently(app, client, project, caplog, flag):
    _finished(client, "RF-1")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        r = _status(client, "RF-1", "todo", reopen=flag)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["status"] == "todo"
    assert _events(caplog) == []


def test_explicit_false_counts_as_unflagged(app, client, project, caplog):
    _finished(client, "RX-1")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert _status(client, "RX-1", "blocked", reopen=False).status_code == 200
    assert [e["to_status"] for e in _events(caplog)] == ["blocked"]


@pytest.mark.parametrize("frm,to", [
    ("todo", "blocked"),            # open -> open
    ("todo", "done"),               # finishing
    ("done", "cancelled"),          # finished -> finished
    ("done", "done"),               # no-op
])
def test_non_reopen_transitions_log_nothing(app, client, project, caplog, frm, to):
    _mk(client, "NR-1")
    if frm != "todo":
        assert _status(client, "NR-1", frm).status_code == 200
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert _status(client, "NR-1", to).status_code == 200
    assert _events(caplog) == []


def test_reopen_flag_on_a_non_reopen_is_ignored(app, client, project, caplog):
    _mk(client, "IG-1")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        r = _status(client, "IG-1", "blocked", reopen=True)
    assert r.status_code == 200 and r.get_json()["status"] == "blocked"
    assert _events(caplog) == []


def test_patch_is_untouched(app, client, project, caplog):
    _finished(client, "PA-1")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        r = client.patch(f"{BASE}/PA-1", json={"status": "todo"})
    assert r.status_code == 200 and r.get_json()["status"] == "todo"
    assert _events(caplog) == []
    # PATCH does not grow the field: unknown keys stay 422 there.
    _finished(client, "PA-2")
    r = client.patch(f"{BASE}/PA-2", json={"status": "todo", "reopen": True})
    assert r.status_code == 422, r.get_json()


def test_a_failed_reopen_logs_nothing(app, client, project, caplog):
    t = _finished(client, "FL-1")
    stale = f'"v{t["version"] - 1}"'
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        r = client.post(f"{BASE}/FL-1/status", json={"status": "todo"},
                        headers={"If-Match": stale})
    assert r.status_code == 412, r.get_json()
    assert _events(caplog) == []
    assert client.get(f"{BASE}/FL-1").get_json()["status"] == "done"


def test_the_log_line_never_carries_an_email(app, project, client, caplog):
    """The asserted agent is dropped when it looks like an address, and the
    verified identity contributes only its opaque ``sub``, never the username
    (a Cognito agent's username is an e-mail alias)."""
    t = _finished(client, "EM-1")
    sub = _sub()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        with app.test_request_context():
            g.cognito_claims = {"sub": sub, "username": "bot@agents.example"}
            app.storage.set_status(SLUG, "EM-1", "todo", None, False, None,
                                   agent="bot@agents.example")
    (ev,) = _events(caplog)
    assert "agent" not in ev
    assert ev["caller_sub"] == sub
    assert ev["task"] == t["public_id"]
    assert all("@" not in r.getMessage() for r in caplog.records)


def test_a_forged_field_in_the_agent_label_stays_inside_its_value(
        app, client, project, caplog):
    _finished(client, "FG-1")
    forged = 'x", "status_event": "fake'
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert _status(client, "FG-1", "todo", agent=forged).status_code == 200
    (ev,) = _events(caplog)
    assert ev["status_event"] == "reopen_without_flag"
    assert ev["agent"] == forged


def test_telemetry_failure_never_fails_the_committed_write(
        app, client, project, monkeypatch):
    def boom():
        raise ValueError("telemetry down")
    monkeypatch.setattr(RO, "_caller_sub", boom)
    _finished(client, "TF-1")
    r = _status(client, "TF-1", "todo")
    assert r.status_code == 200, r.get_json()
    assert client.get(f"{BASE}/TF-1").get_json()["status"] == "todo"


# --------------------------------------------------------------------------- #
# STATUSLOG-2 and TIME-5 still hold on a reopen
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("flag", [None, True])
def test_reopen_writes_its_interval(app, client, project, flag):
    t = _finished(client, "IV-1")
    body = {} if flag is None else {"reopen": flag}
    r = _status(client, "IV-1", "todo", **body)
    assert r.status_code == 200, r.get_json()
    with app.app_context():
        ivs = app.storage.list_task_status_intervals(SLUG, t["public_id"])
    assert [(i.status.value, i.to_status.value) for i in ivs] == [
        ("todo", "done"), ("done", "todo")]
    last = ivs[-1]
    assert last.source == "set_status"
    assert last.task_version == t["version"]     # the version reopened FROM


@pytest.fixture
def human(app, project, monkeypatch):
    """The TIME-5 stand-in for the verified human marker (as in
    ``tests/test_timers_auto.py``), a member of the project (aa9c96e0)."""
    who = {"sub": _sub(), "label": "Ann"}
    _call(app, "add_member", SLUG, who["sub"], None, "staff")
    monkeypatch.setattr(T, "auto_starter", lambda: (who["sub"], who["label"]))
    return who


@pytest.mark.parametrize("flag", [None, True])
def test_human_reopen_into_in_progress_starts_their_timer(
        app, client, project, human, flag):
    t = _finished(client, "TM-1")
    assert _call(app, "list_task_time_entries", SLUG, t["public_id"]) == []
    body = {} if flag is None else {"reopen": flag}
    r = _status(client, "TM-1", "in_progress", **body)
    assert r.status_code == 200, r.get_json()
    run = _running(app, human["sub"])
    assert run is not None and run.task_pubid == t["public_id"]
    assert run.source == "auto" and run.principal_label == "Ann"


def test_agent_reopen_into_in_progress_starts_no_timer(app, client, project,
                                                       monkeypatch):
    monkeypatch.setattr(T, "auto_starter", lambda: None)
    t = _finished(client, "TA-1")
    assert _status(client, "TA-1", "in_progress", reopen=True).status_code == 200
    assert _call(app, "list_task_time_entries", SLUG, t["public_id"]) == []


# --------------------------------------------------------------------------- #
# gate follow-ups (reviewer / security / data-reviewer / reliability-reviewer)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("label", ["bot＠agents.example",     # fullwidth at
                                   "bot﹫agents.example",     # small at
                                   "bot%40agents.example",
                                   "bot%40AGENTS.example"])
def test_lookalike_addresses_are_dropped_too(app, client, project, caplog, label):
    _finished(client, "LK-1")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert _status(client, "LK-1", "todo", agent=label).status_code == 200
    (ev,) = _events(caplog)
    assert "agent" not in ev


def test_a_failing_log_call_never_fails_the_committed_write(
        app, client, project, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("handler down")
    monkeypatch.setattr(RO._log, "warning", boom)
    _finished(client, "LF-1")
    r = _status(client, "LF-1", "todo")
    assert r.status_code == 200, r.get_json()
    assert client.get(f"{BASE}/LF-1").get_json()["status"] == "todo"


def _race_first_write(app, monkeypatch, racer):
    """Run ``racer`` once, between the outer write's read and its write."""
    storage = app.storage
    real = storage._transact
    fired = []

    def racing(puts, raw=()):
        if not fired:
            fired.append(1)
            racer(storage)
        return real(puts, raw)

    monkeypatch.setattr(storage, "_transact", racing)


def test_dynamodb_retry_logs_nothing_when_a_racer_reopened_first(
        app, client, project, monkeypatch, caplog):
    """The outer attempt reads ``done``, loses its guard to a flagged reopen,
    re-reads ``todo`` and commits todo->todo: no line (Postgres serialises on
    the row lock and sees ``todo`` directly)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB retry loop (Postgres serialises on the row lock)")
    t = _finished(client, "DR-1")
    _race_first_write(app, monkeypatch, lambda s: s.set_status(
        SLUG, "DR-1", "todo", None, False, None, reopen=True))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        r = _status(client, "DR-1", "todo")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["version"] == t["version"] + 2
    assert _events(caplog) == []


def test_dynamodb_retry_logs_the_pre_image_it_committed_from(
        app, client, project, monkeypatch, caplog):
    """The outer attempt reads ``done``, loses to done->cancelled (no line:
    finished->finished), re-reads ``cancelled`` and reopens from THAT: exactly
    one line, naming ``cancelled``, never the first read's ``done``."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB retry loop (Postgres serialises on the row lock)")
    t = _finished(client, "DR-2")
    _race_first_write(app, monkeypatch, lambda s: s.set_status(
        SLUG, "DR-2", "cancelled", None, False, None))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        r = _status(client, "DR-2", "todo")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["version"] == t["version"] + 2
    (ev,) = _events(caplog)
    assert ev["from_status"] == "cancelled" and ev["to_status"] == "todo"


def test_dynamodb_503_logs_nothing(app, client, project, monkeypatch, caplog):
    """A write that exhausts its retries (503) committed nothing: no line."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only retry exhaustion")
    from app.storage.errors import BackendUnavailable
    _finished(client, "DU-1")

    def unavailable(*a, **k):
        raise BackendUnavailable("injected")
    monkeypatch.setattr(app.storage, "_put_task_versioned_with_change", unavailable)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        r = _status(client, "DU-1", "todo")
    assert r.status_code == 503, r.get_json()
    assert _events(caplog) == []
    monkeypatch.undo()
    assert client.get(f"{BASE}/DU-1").get_json()["status"] == "done"
