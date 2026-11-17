"""STATUSLOG-2 / STATUSLOG-8: every status-changing path writes exactly one closed
status interval, and updates the task's status clock, in the SAME transaction as
the status change, on both backends.

The contract lives in ``app/storage/status_clock.py``. These tests drive the
HTTP API (so they run on both backends via the parametrised ``app`` fixture),
read the history through the storage read methods, and read the task's clock
fields raw (they are not on the HTTP surface until STATUSLOG-3).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from flask import g

from app.extensions import db
from app.models import StatusInterval, Task
from app.storage import keys as K

SLUG = "demo"
BASE = f"/api/v1/projects/{SLUG}/tasks"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _mk(client, key, **extra):
    r = client.post(BASE, json={"title": key, "key": key, **extra})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _hist(app, pubid):
    with app.app_context():
        return app.storage.list_task_status_intervals(SLUG, pubid)


def _range(app, start, end):
    with app.app_context():
        return app.storage.list_status_intervals(SLUG, start=start, end=end)


def _parse(v):
    if v is None or isinstance(v, datetime):
        return v
    return datetime.fromisoformat(v)


def _clock(app, pubid):
    """(status_entered_at, status_entered_status, status_seconds) as stored."""
    if app._backend == "postgres":
        with app.app_context():
            t = db.session.execute(sa.select(Task).where(
                Task.public_id == pubid)).scalar_one()
            st = t.status_entered_status.value if t.status_entered_status else None
            return t.status_entered_at, st, t.status_seconds
    it = app._dynamo_table.get_item(
        Key={"PK": K.pk(SLUG), "SK": K.task_sk(pubid)}, ConsistentRead=True)["Item"]
    secs = it.get("status_seconds")
    return (_parse(it.get("status_entered_at")), it.get("status_entered_status"),
            {k: int(v) for k, v in secs.items()} if secs is not None else None)


def _set_clock(app, pubid, *, entered_at, entered_status, seconds="keep"):
    """Overwrite the stored clock (simulating skew, a legacy task, a mismatch)."""
    if app._backend == "postgres":
        with app.app_context():
            vals = {"status_entered_at": entered_at,
                    "status_entered_status": entered_status}
            if seconds != "keep":
                vals["status_seconds"] = seconds
            db.session.execute(sa.update(Task).where(
                Task.public_id == pubid).values(**vals))
            db.session.commit()
        return
    key = {"PK": K.pk(SLUG), "SK": K.task_sk(pubid)}
    names = {"#a": "status_entered_at", "#b": "status_entered_status",
             "#c": "status_seconds"}
    if entered_at is None:
        expr = "REMOVE #a, #b" + (", #c" if seconds is None else "")
        app._dynamo_table.update_item(
            Key=key, UpdateExpression=expr,
            ExpressionAttributeNames={k: v for k, v in names.items()
                                      if k in expr})
        return
    app._dynamo_table.update_item(
        Key=key, UpdateExpression="SET #a = :a, #b = :b",
        ExpressionAttributeNames={"#a": names["#a"], "#b": names["#b"]},
        ExpressionAttributeValues={":a": K.interval_ts(entered_at),
                                   ":b": entered_status})


def _status(client, ident, status, **headers):
    return client.post(f"{BASE}/{ident}/status", json={"status": status},
                       headers=headers)


# --------------------------------------------------------------------------- #
# per-path behaviour
# --------------------------------------------------------------------------- #
def test_create_opens_the_clock_and_writes_no_interval(app, client, project):
    before = datetime.now(timezone.utc)
    t = _mk(client, "C-1", status="blocked")
    entered_at, entered_status, seconds = _clock(app, t["public_id"])
    assert entered_status == "blocked"
    assert before - timedelta(seconds=5) <= entered_at <= datetime.now(timezone.utc)
    assert seconds == {}
    assert _hist(app, t["public_id"]) == []


def test_set_status_writes_one_closed_interval_and_updates_the_clock(
        app, client, project):
    t = _mk(client, "S-1")
    entered0, _, _ = _clock(app, t["public_id"])
    r = _status(client, "S-1", "blocked")
    assert r.status_code == 200, r.get_json()
    (iv,) = _hist(app, t["public_id"])
    assert iv.status.value == "todo" and iv.to_status.value == "blocked"
    assert iv.source == "set_status"
    assert iv.task_version == t["version"]          # the version BEFORE the change
    assert iv.task_pubid == t["public_id"]
    assert iv.entered_at == entered0
    assert iv.left_at >= iv.entered_at
    entered1, st1, secs1 = _clock(app, t["public_id"])
    assert st1 == "blocked" and entered1 == iv.left_at
    assert secs1 == {"todo": int((iv.left_at - iv.entered_at).total_seconds())}


def test_same_status_writes_nothing_and_keeps_the_clock(app, client, project):
    t = _mk(client, "S-2")
    clock0 = _clock(app, t["public_id"])
    assert _status(client, "S-2", "todo").status_code == 200
    assert client.patch(f"{BASE}/S-2", json={"title": "renamed"}).status_code == 200
    assert client.patch(f"{BASE}/S-2", json={"status": "todo"}).status_code == 200
    assert _hist(app, t["public_id"]) == []
    assert _clock(app, t["public_id"]) == clock0


def test_patch_status_records_the_epic_the_time_was_spent_under(
        app, client, project):
    for key in ("E-A", "E-B"):
        assert client.post(f"/api/v1/projects/{SLUG}/epics",
                           json={"key": key, "title": key}).status_code == 201
    t = _mk(client, "P-1", epic_key="E-A")
    r = client.patch(f"{BASE}/P-1", json={"status": "in_progress",
                                          "epic_key": "E-B"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["epic_key"] == "E-B"
    (iv,) = _hist(app, t["public_id"])
    assert iv.source == "patch" and iv.epic_key == "E-A"
    assert (iv.status.value, iv.to_status.value) == ("todo", "in_progress")


def test_claim_writes_the_todo_interval_and_a_linked_claimed_event(
        app, client, project):
    t = _mk(client, "CL-1")
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200 and r.get_json()["key"] == "CL-1"
    (iv,) = _hist(app, t["public_id"])
    assert iv.source == "claim" and iv.actor_label == "alice"
    assert iv.actor_sub is None                       # no verified identity here
    assert (iv.status.value, iv.to_status.value) == ("todo", "in_progress")
    assert iv.task_version == t["version"]
    # deep-dive L6: the DynamoDB claimed event now rides the claim transaction
    # and carries task_pubid, as Postgres's always did.
    with app.app_context():
        evs = app.storage.list_events(SLUG, {"event_type": "claimed",
                                             "task": "CL-1",
                                             "offset": 0, "limit": 50})
    assert [e.task_pubid for e in evs] == [t["public_id"]]


def test_reclaim_keeps_in_progress_and_writes_no_interval(app, client, project):
    t = _mk(client, "RC-1")
    assert client.post(f"{BASE}/claim-next",
                       json={"agent": "a", "lease_ttl": 1}).status_code == 200
    clock0 = _clock(app, t["public_id"])
    time.sleep(1.6)
    r = client.post(f"{BASE}/claim-next", json={"agent": "b"})
    assert r.status_code == 200 and r.get_json()["owner"] == "b"
    assert [iv.source for iv in _hist(app, t["public_id"])] == ["claim"]
    assert _clock(app, t["public_id"]) == clock0


def test_complete_writes_the_interval(app, client, project):
    t = _mk(client, "CO-1")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    r = client.post(f"{BASE}/CO-1/complete", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    ivs = _hist(app, t["public_id"])
    assert [(i.source, i.status.value, i.to_status.value) for i in ivs] == [
        ("claim", "todo", "in_progress"), ("complete", "in_progress", "done")]
    assert ivs[1].task_version == ivs[0].task_version + 1
    assert ivs[1].entered_at == ivs[0].left_at          # contiguous
    assert ivs[1].actor_label == "alice"
    _, st, secs = _clock(app, t["public_id"])
    assert st == "done" and set(secs) == {"todo", "in_progress"}


def test_release_writes_an_interval_only_when_the_status_changes(
        app, client, project):
    t = _mk(client, "RL-1")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    # reset_to == current status (in_progress): a pure take-over, no interval.
    r = client.post(f"{BASE}/RL-1/release", json={"agent": "alice", "reset_to": "in_progress"})
    assert r.status_code == 200, r.get_json()
    assert [i.source for i in _hist(app, t["public_id"])] == ["claim"]
    r = client.post(f"{BASE}/RL-1/release", json={})
    assert r.status_code == 200 and r.get_json()["status"] == "todo"
    # BOARDUI-6: a take-over INTO in_progress is one release, and counts.
    r = client.post(f"{BASE}/RL-1/release", json={"reset_to": "in_progress"})
    assert r.status_code == 200, r.get_json()
    assert [(i.source, i.status.value, i.to_status.value)
            for i in _hist(app, t["public_id"])] == [
        ("claim", "todo", "in_progress"),
        ("release", "in_progress", "todo"),
        ("release", "todo", "in_progress")]


def test_supersede_writes_the_destination_interval_once(app, client, project):
    old = _mk(client, "OLD-1")
    _mk(client, "NEW-1")
    _mk(client, "NEW-2")
    r = client.post(f"{BASE}/NEW-1/relations",
                    json={"target": "OLD-1", "kind": "supersedes"})
    assert r.status_code == 201, r.get_json()
    (iv,) = _hist(app, old["public_id"])
    assert iv.source == "supersede"
    assert (iv.status.value, iv.to_status.value) == ("todo", "superseded")
    # Re-adding the edge, or superseding by another source, changes no status.
    client.post(f"{BASE}/NEW-1/relations",
                json={"target": "OLD-1", "kind": "supersedes"})
    client.post(f"{BASE}/NEW-2/relations",
                json={"target": "OLD-1", "kind": "supersedes"})
    assert len(_hist(app, old["public_id"])) == 1


def test_delete_closes_the_open_interval_and_history_survives(
        app, client, project):
    t = _mk(client, "D-1")
    assert _status(client, "D-1", "blocked").status_code == 200
    v = client.get(f"{BASE}/D-1").get_json()["version"]
    assert client.delete(f"{BASE}/D-1").status_code == 204
    ivs = _hist(app, t["public_id"])
    assert [(i.source, i.status.value, i.to_status and i.to_status.value)
            for i in ivs] == [("set_status", "todo", "blocked"),
                              ("delete", "blocked", None)]
    assert ivs[1].task_version == v                   # delete does not bump
    # A second delete is a 404 and writes nothing more.
    assert client.delete(f"{BASE}/D-1").status_code == 404
    assert len(_hist(app, t["public_id"])) == 2


def test_import_writes_no_interval_and_restarts_the_clock(app, client, project):
    t = _mk(client, "IM-1")
    assert _status(client, "IM-1", "blocked").status_code == 200
    v_before = client.get(f"{BASE}/IM-1").get_json()["version"]
    doc = client.get(f"/api/v1/projects/{SLUG}/export?format=json").get_json()
    (row,) = [r for r in doc["tasks"] if r["key"] == "IM-1"]
    row["status"] = "deferred"
    r = client.post(f"/api/v1/projects/{SLUG}/import", json=doc)
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert r.get_json()["updated"] == 1
    after = client.get(f"{BASE}/IM-1").get_json()
    assert after["status"] == "deferred" and after["version"] == v_before + 1
    assert len(_hist(app, t["public_id"])) == 1       # only the set_status
    entered, st, secs = _clock(app, t["public_id"])
    assert st == "deferred"
    assert set(secs) == {"todo"}                      # closed time kept
    # The next transition closes the imported status from the reset clock.
    assert _status(client, "IM-1", "todo").status_code == 200
    ivs = _hist(app, t["public_id"])
    assert ivs[-1].status.value == "deferred" and ivs[-1].entered_at == entered
    assert ivs[-1].task_version == v_before + 1


def test_import_racing_a_transition_never_reuses_a_version(
        app, client, project, monkeypatch):
    """STATUSLOG-7 rider: the import's version bump is from the STORED row, so a
    transition that commits between the import's bulk read and its write can
    never see its interval version reused (Postgres: a UNIQUE 500; DynamoDB: a
    silent duplicate)."""
    import app.services as svc
    import app.specmd as specmd

    t = _mk(client, "IR-1")
    doc = client.get(f"/api/v1/projects/{SLUG}/export?format=json").get_json()
    (row,) = [r for r in doc["tasks"] if r["key"] == "IR-1"]
    row["title"] = "imported title"
    fired = []
    real = specmd.validate_doc_task

    def hooked(task_row):
        if not fired:
            fired.append(1)
            # A transition commits AFTER the import read the task (another
            # thread, so another session / connection).
            th = threading.Thread(target=lambda: fired.append(
                app.test_client().post(f"{BASE}/IR-1/status",
                                       json={"status": "blocked"}).status_code))
            th.start()
            th.join()
        return real(task_row)

    monkeypatch.setattr(specmd, "validate_doc_task", hooked)
    monkeypatch.setattr(svc, "validate_doc_task", hooked)
    r = client.post(f"/api/v1/projects/{SLUG}/import", json=doc)
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert fired == [1, 200]
    after = client.get(f"{BASE}/IR-1").get_json()
    # created v1 -> transition v2 -> import v3 (not a second v2).
    assert after["version"] == t["version"] + 2
    assert after["title"] == "imported title"
    # Both backends re-judge the task on its CURRENT state and apply the doc's
    # status (Postgres locks and re-reads the rows it changes; DynamoDB
    # re-reads on the lost condition), so the outcome is the same on both.
    assert after["status"] == "todo"
    assert _status(client, "IR-1", "deferred").status_code == 200
    versions = [i.task_version for i in _hist(app, t["public_id"])]
    assert versions == [t["version"], t["version"] + 2]


def test_import_racing_a_delete_leaves_it_deleted_on_both_backends(
        app, client, project, monkeypatch):
    """data-reviewer: a delete committed between the import's read and its
    write. Before, Postgres 500'd the whole import (0-row UPDATE) and DynamoDB
    returned 200 counting an update it never wrote."""
    import app.services as svc
    import app.specmd as specmd

    _mk(client, "DR-1")
    _mk(client, "DR-2")
    doc = client.get(f"/api/v1/projects/{SLUG}/export?format=json").get_json()
    for row in doc["tasks"]:
        row["title"] = row["title"] + " (imported)"
    fired = []
    real = specmd.validate_doc_task

    def hooked(task_row):
        if not fired:
            fired.append(1)
            th = threading.Thread(target=lambda: fired.append(
                app.test_client().delete(f"{BASE}/DR-1").status_code))
            th.start()
            th.join()
        return real(task_row)

    monkeypatch.setattr(specmd, "validate_doc_task", hooked)
    monkeypatch.setattr(svc, "validate_doc_task", hooked)
    r = client.post(f"/api/v1/projects/{SLUG}/import", json=doc)
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert fired == [1, 204]
    body = r.get_json()
    assert (body["created"], body["updated"], body["unchanged"]) == (0, 1, 1)
    assert client.get(f"{BASE}/DR-1").status_code == 404
    assert client.get(f"{BASE}/DR-2").get_json()["title"] == "DR-2 (imported)"


_SPEC = """# Demo

## To Do

### EPIC MD — markdown

- [ ] MD-1 · First task (BE).
"""


def _import_md(client, text):
    r = client.post(f"/api/v1/projects/{SLUG}/import", data=text,
                    headers={"Content-Type": "text/markdown"})
    assert r.status_code in (200, 207), r.get_data(as_text=True)[:300]
    return r.get_json()


def test_spec_md_import_restarts_the_clock_and_writes_no_interval(
        app, client, project):
    _import_md(client, _SPEC)
    t = client.get(f"{BASE}/MD-1").get_json()
    _, st, secs = _clock(app, t["public_id"])
    assert st == "todo" and secs == {}                # created: clock opened
    assert _status(client, "MD-1", "blocked").status_code == 200
    v_before = client.get(f"{BASE}/MD-1").get_json()["version"]
    body = _import_md(client, _SPEC.replace("- [ ] MD-1", "- [~] MD-1"))
    assert body["updated"] == 1
    after = client.get(f"{BASE}/MD-1").get_json()
    assert after["status"] == "in_progress" and after["version"] == v_before + 1
    assert len(_hist(app, t["public_id"])) == 1       # only the set_status
    entered, st, secs = _clock(app, t["public_id"])
    assert st == "in_progress" and set(secs) == {"todo"}
    assert _status(client, "MD-1", "deferred").status_code == 200
    ivs = _hist(app, t["public_id"])
    assert (ivs[-1].status.value, ivs[-1].entered_at, ivs[-1].task_version) == (
        "in_progress", entered, v_before + 1)


def test_spec_md_import_racing_a_transition_never_reuses_a_version(
        app, client, project, monkeypatch):
    import app.services as svc
    import app.specmd as specmd

    _import_md(client, _SPEC)
    t = client.get(f"{BASE}/MD-1").get_json()
    fired = []
    real = specmd.validate_parsed_task

    def hooked(pt):
        if not fired:
            fired.append(1)
            th = threading.Thread(target=lambda: fired.append(
                app.test_client().post(f"{BASE}/MD-1/status",
                                       json={"status": "blocked"}).status_code))
            th.start()
            th.join()
        return real(pt)

    monkeypatch.setattr(specmd, "validate_parsed_task", hooked)
    monkeypatch.setattr(svc, "validate_parsed_task", hooked)
    _import_md(client, _SPEC.replace("First task", "Renamed task"))
    assert fired == [1, 200]
    after = client.get(f"{BASE}/MD-1").get_json()
    assert after["version"] == t["version"] + 2 and after["status"] == "todo"
    assert _status(client, "MD-1", "deferred").status_code == 200
    assert [i.task_version for i in _hist(app, t["public_id"])] == [
        t["version"], t["version"] + 2]


def test_import_created_tasks_open_a_clock(app, client, project):
    doc = {"format": "spec-server-full/v1", "epics": [],
           "tasks": [{"title": "x", "key": "IMC-1", "status": "blocked"}]}
    r = client.post(f"/api/v1/projects/{SLUG}/import", json=doc)
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    pubid = client.get(f"{BASE}/IMC-1").get_json()["public_id"]
    _, st, secs = _clock(app, pubid)
    assert st == "blocked" and secs == {}


# --------------------------------------------------------------------------- #
# the writer contract (STATUSLOG-8)
# --------------------------------------------------------------------------- #
def test_clock_skew_is_clamped_and_counted(app, client, project, caplog):
    t = _mk(client, "SK-1")
    future = datetime.now(timezone.utc) + timedelta(seconds=30)
    _set_clock(app, t["public_id"], entered_at=future, entered_status="todo")
    with caplog.at_level(logging.WARNING, logger="app.storage.status_clock"):
        assert _status(client, "SK-1", "blocked").status_code == 200
    (iv,) = _hist(app, t["public_id"])
    assert iv.left_at == iv.entered_at == future      # clamped, CHECK holds
    entered, _, secs = _clock(app, t["public_id"])
    assert entered == future and secs == {"todo": 0}
    events = [json.loads(r.getMessage()) for r in caplog.records
              if "status_clock_event" in r.getMessage()]
    assert [e["status_clock_event"] for e in events] == ["clamp"]
    assert events[0]["skew_ms"] > 0


def test_mismatched_clock_writes_no_interval_and_restarts(app, client, project,
                                                          caplog):
    t = _mk(client, "MM-1")
    stale = datetime.now(timezone.utc) - timedelta(hours=1)
    _set_clock(app, t["public_id"], entered_at=stale, entered_status="blocked")
    with caplog.at_level(logging.WARNING, logger="app.storage.status_clock"):
        assert _status(client, "MM-1", "deferred").status_code == 200
    assert _hist(app, t["public_id"]) == []
    entered, st, _ = _clock(app, t["public_id"])
    assert st == "deferred" and entered > stale
    assert any('"mismatch"' in r.getMessage() for r in caplog.records)


def test_corrupt_clock_degrades_instead_of_failing_claim(app, client, project,
                                                        caplog):
    """reliability-reviewer: an unreadable stored clock must not 500 the status
    change -- on the head todo candidate that would 500 claim-next."""
    t = _mk(client, "CR-1")
    if app._backend == "postgres":
        with app.app_context():
            db.session.execute(sa.update(Task).where(
                Task.public_id == t["public_id"]).values(status_seconds={"x": "y"}))
            db.session.commit()
    else:
        app._dynamo_table.update_item(
            Key={"PK": K.pk(SLUG), "SK": K.task_sk(t["public_id"])},
            UpdateExpression="SET #b = :b",
            ExpressionAttributeNames={"#b": "status_entered_status"},
            ExpressionAttributeValues={":b": "no-such-status"})
    with caplog.at_level(logging.WARNING, logger="app.storage.status_clock"):
        r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200 and r.get_json()["key"] == "CR-1"
    assert _hist(app, t["public_id"]) == []
    _, st, secs = _clock(app, t["public_id"])
    assert st == "in_progress" and secs == {}
    assert any('"corrupt"' in r.getMessage() for r in caplog.records)


def test_task_without_a_clock_starts_one_on_its_first_transition(
        app, client, project):
    t = _mk(client, "LG-1")
    _set_clock(app, t["public_id"], entered_at=None, entered_status=None,
               seconds=None)
    assert _status(client, "LG-1", "blocked").status_code == 200
    assert _hist(app, t["public_id"]) == []
    _, st, secs = _clock(app, t["public_id"])
    assert st == "blocked" and secs == {}
    assert _status(client, "LG-1", "todo").status_code == 200
    assert [i.status.value for i in _hist(app, t["public_id"])] == ["blocked"]


def test_stale_if_match_writes_no_interval(app, client, project):
    t = _mk(client, "IF-1")
    assert _status(client, "IF-1", "blocked").status_code == 200
    r = _status(client, "IF-1", "deferred", **{"If-Match": f'"v{t["version"]}"'})
    assert r.status_code == 412
    assert len(_hist(app, t["public_id"])) == 1


def test_actor_is_the_verified_sub_never_a_body_value(app, project):
    with app.app_context():
        t = app.storage.create_task(SLUG, {"title": "a", "key": "AC-1"})
    with app.test_request_context():
        g.cognito_claims = {"sub": "sub-123", "username": "carol"}
        app.storage.set_status(SLUG, "AC-1", "blocked", None, False, None)
    with app.test_request_context():                  # no identity here
        app.storage.set_status(SLUG, "AC-1", "todo", None, False, None)
    ivs = _hist(app, t.public_id)
    assert [(i.actor_sub, i.actor_label) for i in ivs] == [
        ("sub-123", "carol"), (None, None)]


def test_dynamodb_status_change_rolls_back_when_its_interval_cannot_be_written(
        app, client, project, monkeypatch):
    """The interval Put rides the status change's TransactWriteItems: if it is
    cancelled, the status change is not written either (DynamoDB twin of the
    Postgres 412 test below)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB transaction")
    import app.storage.dynamo as ddb
    t = _mk(client, "AT-1")
    real = app.storage._interval_item

    def colliding(slug, project_pubid, iv):
        item = real(slug, project_pubid, iv)
        item["SK"] = K.task_sk(t["public_id"])      # exists: condition fails
        return item

    monkeypatch.setattr(app.storage, "_interval_item", colliding)
    monkeypatch.setattr(ddb, "_txn_backoff", lambda attempt: None)
    r = _status(client, "AT-1", "blocked")
    assert r.status_code == 503, r.get_json()
    monkeypatch.setattr(app.storage, "_interval_item", real)
    after = client.get(f"{BASE}/AT-1").get_json()
    assert after["status"] == "todo" and after["version"] == t["version"]
    assert _hist(app, t["public_id"]) == []
    _, st, _ = _clock(app, t["public_id"])
    assert st == "todo"


def test_dynamodb_retried_complete_records_the_state_it_committed_from(
        app, client, project, monkeypatch):
    """c87e7e2f merge gate (adde6a5b retry x STATUSLOG-2): a completion whose
    first attempt loses to a concurrent status change re-reads and retries;
    the interval must describe the status and version the RETRY committed
    from, not the first read."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB retry loop (Postgres serialises on the row lock)")
    t = _mk(client, "MG-1")
    assert _status(client, "MG-1", "in_progress").status_code == 200
    storage = app.storage
    real = storage._transact
    fired = []

    def racing(puts, raw=()):
        if not fired:
            fired.append(1)
            # Lands between complete's read and its write.
            storage.set_status(SLUG, "MG-1", "blocked", None, False, None)
        return real(puts, raw)

    monkeypatch.setattr(storage, "_transact", racing)
    r = client.post(f"{BASE}/MG-1/complete", json={})
    assert r.status_code == 200, r.get_json()
    monkeypatch.setattr(storage, "_transact", real)
    ivs = _hist(app, t["public_id"])
    assert [(i.source, i.status.value, i.to_status.value, i.task_version)
            for i in ivs] == [
        ("set_status", "todo", "in_progress", t["version"]),
        ("set_status", "in_progress", "blocked", t["version"] + 1),
        ("complete", "blocked", "done", t["version"] + 2)]
    assert ivs[2].entered_at == ivs[1].left_at


@pytest.mark.postgres_only
def test_postgres_duplicate_interval_maps_to_412(app, client, project):
    t = _mk(client, "DU-1")
    with app.app_context():
        task = db.session.execute(sa.select(Task).where(
            Task.public_id == t["public_id"])).scalar_one()
        now = datetime.now(timezone.utc)
        db.session.add(StatusInterval(
            project_id=task.project_id, task_public_id=task.public_id,
            task_id=task.id, status=task.status, entered_at=now, left_at=now,
            to_status=None, source="patch", task_version=task.version))
        db.session.commit()
    r = _status(client, "DU-1", "blocked")
    assert r.status_code == 412, r.get_json()
    assert client.get(f"{BASE}/DU-1").get_json()["status"] == "todo"
    assert len(_hist(app, t["public_id"])) == 1       # only the planted row


# --------------------------------------------------------------------------- #
# reads
# --------------------------------------------------------------------------- #
def test_project_range_read_is_an_overlap_test_in_sk_order(app, client, project):
    a = _mk(client, "R-1")
    b = _mk(client, "R-2")
    t0 = datetime.now(timezone.utc)
    _status(client, "R-1", "blocked")
    _status(client, "R-2", "blocked")
    _status(client, "R-1", "todo")
    t1 = datetime.now(timezone.utc)
    got = _range(app, t0, t1)
    assert [(i.task_pubid, i.status.value) for i in got] == [
        (a["public_id"], "todo"), (b["public_id"], "todo"),
        (a["public_id"], "blocked")]
    assert [i.left_at for i in got] == sorted(i.left_at for i in got)
    # An interval that closed after ``end`` but was open during it overlaps.
    first_left = got[0].left_at
    assert len(_range(app, first_left - timedelta(microseconds=1),
                      first_left - timedelta(microseconds=1))) == 2
    # A window wholly after every interval returns none.
    assert _range(app, t1 + timedelta(seconds=5), t1 + timedelta(seconds=6)) == []


def test_reads_404_an_unknown_project_and_tolerate_a_non_uuid(app, project):
    from app.storage.errors import NotFound
    with app.app_context():
        with pytest.raises(NotFound):
            app.storage.list_task_status_intervals("nope", "x")
        with pytest.raises(NotFound):
            app.storage.list_status_intervals(
                "nope", start=datetime.now(timezone.utc),
                end=datetime.now(timezone.utc))
        assert app.storage.list_task_status_intervals(SLUG, "not-a-uuid") == []


def test_dynamodb_reads_drop_intervals_stranded_under_a_reused_slug(
        app, client, project):
    """An interrupted delete_project can leave STINT# items behind; a project
    re-created under the same slug must not inherit them (the TIME-2 rule)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB item layout")
    t = _mk(client, "ST-1")
    t0 = datetime.now(timezone.utc)
    assert _status(client, "ST-1", "blocked").status_code == 200
    assert len(_hist(app, t["public_id"])) == 1
    # Simulate the stranded state: only META goes, then the slug is reused.
    app._dynamo_table.delete_item(Key={"PK": K.pk(SLUG), "SK": K.project_sk()})
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "again"}).status_code == 201
    assert _hist(app, t["public_id"]) == []
    assert _range(app, t0, datetime.now(timezone.utc)) == []


# --------------------------------------------------------------------------- #
# concurrency: one interval per transition, never two for one version
# --------------------------------------------------------------------------- #
def test_racing_status_changes_form_one_contiguous_chain(app, client, project):
    t = _mk(client, "CC-1")
    statuses = ["blocked", "deferred", "todo", "in_progress"] * 3
    errors = []

    def worker(st):
        c = app.test_client()
        r = c.post(f"{BASE}/CC-1/status", json={"status": st})
        if r.status_code != 200:
            errors.append((st, r.status_code))

    threads = [threading.Thread(target=worker, args=(s,)) for s in statuses]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert errors == []
    ivs = _hist(app, t["public_id"])
    versions = [i.task_version for i in ivs]
    assert len(versions) == len(set(versions))       # never two per version
    for prev, nxt in zip(ivs, ivs[1:]):
        assert nxt.entered_at == prev.left_at        # contiguous
        assert nxt.status == prev.to_status
    final = client.get(f"{BASE}/CC-1").get_json()
    _, st, _ = _clock(app, t["public_id"])
    assert st == final["status"]
    assert ivs and ivs[0].status.value == "todo"     # 12 changes, never all no-ops
    assert ivs[-1].to_status.value == final["status"]


def test_racing_claims_write_exactly_one_interval(app, client, project):
    t = _mk(client, "RCL-1")
    results = []

    def worker(i):
        c = app.test_client()
        results.append(c.post(f"{BASE}/claim-next",
                              json={"agent": f"agent-{i}"}).status_code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sorted(results).count(200) == 1
    assert [i.source for i in _hist(app, t["public_id"])] == ["claim"]
