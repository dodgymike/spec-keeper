"""SPRINT-15 x CLIENT-6: the JSON import carries both sprint placement and
client overrides, on BOTH backends.

Pins the interaction the two features were each built without:

* an import that changes an epic's client keeps that epic's sprint memberships
  (on DynamoDB the epic's ``sprint_keys`` and its ``SPITEM#`` pointers; the
  override is a field-level write, never a re-put of the epic), whether the
  epic already exists or the import creates it;
* an import that places tasks in a sprint keeps the CLIENT-6 billing gate: a
  document naming a client is 403 without billing and nothing moves; a
  billing-refused row is neither written, moved, nor counted as placed; with
  billing, a client change and a sprint move land in the same write.

Ported from agent/sprint-land-superseded-f2da882 onto the gated sprint-final
consolidation. Its Postgres FK-trip re-run counting test was restored by task
7710bb3e, with the fix it pins (each attempt counts on a fresh plan copy).
"""
from __future__ import annotations

import copy
import uuid

import pytest

from app.storage import clients as CL
from tests import test_clients_api as CA
from tests.test_clients_api import _patch_jwks, backend, capp, h, rsa_key  # noqa: F401

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
FMT = "spec-server-full/v1"


def _ok(r, code=200):
    assert r.status_code == code, (r.status_code, r.get_json())
    return r.get_json()


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _plan(app, slug):
    """M1 (open) <- S1 (active), S2 (planned), S3 (planned)."""
    _call(app, "create_milestone", slug, {"key": "M1", "title": "M1"})
    for k in ("S1", "S2", "S3"):
        _call(app, "create_sprint", slug, {"key": k, "name": k, "milestone": "M1",
                                           "start_date": "2027-01-04",
                                           "end_date": "2027-01-15"})
    _call(app, "start_sprint", slug, "S1")


def _epic_members(c, base, sprint, headers=None):
    r = c.get(f"{base}/sprints/{sprint}/items?kind=epic", headers=headers or {})
    return sorted(x["key"] for x in _ok(r))


def _task_members(c, base, sprint, headers=None):
    return sorted(t["key"] for t in _ok(c.get(f"{base}/tasks?sprint={sprint}",
                                               headers=headers or {})))


def _dynamo_epic_pointers(app, slug, ekey):
    """The ``SPITEM#`` pointers of epic ``ekey`` (DynamoDB), as sprint keys."""
    from boto3.dynamodb.conditions import Key

    from app.storage import keys as K
    t = app._dynamo_table
    epic = t.get_item(Key={"PK": K.pk(slug), "SK": K.epic_sk(ekey)},
                      ConsistentRead=True)["Item"]
    rows = t.query(KeyConditionExpression=Key("PK").eq(K.pk(slug))
                   & Key("SK").begins_with("SPITEM#"), ConsistentRead=True)["Items"]
    pointers = sorted(r["sprint_key"] for r in rows if r.get("entity_type") == "epic"
                      and r.get("entity_pubid") == epic["public_id"])
    return sorted(epic.get("sprint_keys") or ()), pointers


# --------------------------------------------------------------------------- #
# 1. an import that changes an epic's client keeps its sprint memberships
# --------------------------------------------------------------------------- #
@pytest.fixture
def world(app, client, project):
    """``demo``: clients A, B attached; epic E (override A) in S1+S2; T-1 in E
    and in S1."""
    a = _ok(client.post("/api/v1/clients", json={"name": "A", "currency": "GBP"}), 201)
    b = _ok(client.post("/api/v1/clients", json={"name": "B", "currency": "GBP"}), 201)
    for cid in (a["public_id"], b["public_id"]):
        assert client.put(f"{API}/clients/{cid}").status_code == 204
    _plan(app, SLUG)
    _call(app, "create_epic", SLUG, {"key": "E", "title": "Epic", "sprints": ["S1", "S2"]})
    _ok(client.patch(f"{API}/epics/E", json={"client_id": a["public_id"]}))
    _ok(client.post(f"{API}/tasks", json={"key": "T-1", "title": "t1", "epic_key": "E",
                                          "sprint": "S1"}), 201)
    return type("W", (), {"a": a["public_id"], "b": b["public_id"]})


def test_an_epic_client_change_by_import_keeps_its_sprints(app, client, world):
    doc = _ok(client.get(f"{API}/export?format=json"))
    (e,) = doc["epics"]
    assert (e["client_id"], e["sprints"]) == (world.a, ["S1", "S2"])
    e["client_id"] = world.b
    # The row no longer lists the sprints, so the import cannot re-add them: a
    # surviving S1/S2 proves the override write itself kept them (reviewer P3).
    del e["sprints"]
    body = _ok(client.post(f"{API}/import", json=doc))
    assert body["failed"] == [] and body["epics_updated"] == 1
    got = _ok(client.get(f"{API}/epics/E"))
    assert (got["client_id"], got["sprints"]) == (world.b, ["S1", "S2"])
    assert _epic_members(client, API, "S1") == _epic_members(client, API, "S2") == ["E"]
    # The task under it: effective client follows the epic, sprint untouched.
    t = _ok(client.get(f"{API}/tasks/T-1"))
    assert (t["sprint"], t["effective_client_id"]) == ("S1", world.b)
    assert _task_members(client, API, "S1") == ["T-1"]
    if app._backend == "dynamodb":
        assert _dynamo_epic_pointers(app, SLUG, "E") == (["S1", "S2"], ["S1", "S2"])
    # Re-importing the same document is a no-op on both halves.
    again = _ok(client.post(f"{API}/import", json=doc))
    assert (again["epics_updated"], again["unchanged"], again["failed"]) == (1, 1, [])
    assert _ok(client.get(f"{API}/epics/E"))["sprints"] == ["S1", "S2"]


def test_an_epic_client_change_and_a_new_membership_in_one_row(app, client, world):
    """The same epic row changes the client AND adds S3: both land, the old
    memberships are kept (import ADDS memberships, never removes one)."""
    doc = _ok(client.get(f"{API}/export?format=json"))
    (e,) = doc["epics"]
    e.update(client_id=None, sprints=["S3"])
    body = _ok(client.post(f"{API}/import", json=doc))
    assert body["failed"] == []
    got = _ok(client.get(f"{API}/epics/E"))
    assert (got["client_id"], got["sprints"]) == (None, ["S1", "S2", "S3"])
    for s in ("S1", "S2", "S3"):
        assert _epic_members(client, API, s) == ["E"], s
    if app._backend == "dynamodb":
        assert _dynamo_epic_pointers(app, SLUG, "E") == (["S1", "S2", "S3"],) * 2


def test_a_new_epic_with_a_client_and_sprints_round_trips(app, client, world):
    """The import CREATES the epic (pointers in its group) and then writes its
    override as a field-level Update: the memberships survive the override."""
    doc = _ok(client.get(f"{API}/export?format=json"))
    (e,) = doc["epics"]
    e["client_id"] = world.b
    # Postgres task public_ids are global: the source goes first.
    assert client.delete(API).status_code in (200, 204)
    dst = "/api/v1/projects/dest"
    _ok(client.post("/api/v1/projects", json={"slug": "dest", "name": "D"}), 201)
    for cid in (world.a, world.b):
        assert client.put(f"{dst}/clients/{cid}").status_code == 204
    body = _ok(client.post(f"{dst}/import", json=doc))
    assert (body["failed"], body["plan_failed"], body["epics_created"]) == ([], [], 1)
    got = _ok(client.get(f"{dst}/epics/E"))
    assert (got["client_id"], got["sprints"]) == (world.b, ["S1", "S2"])
    assert _epic_members(client, dst, "S1") == _epic_members(client, dst, "S2") == ["E"]
    assert _task_members(client, dst, "S1") == ["T-1"]
    if app._backend == "dynamodb":
        assert _dynamo_epic_pointers(app, "dest", "E") == (["S1", "S2"], ["S1", "S2"])


# --------------------------------------------------------------------------- #
# 2. an import that places tasks in a sprint keeps the client gating
# --------------------------------------------------------------------------- #
def _gated(capp, c, h):
    """An enforced-auth project: client B attached; S1 active, S2 planned; task
    T (override B) in S1, task U (no override) in S1."""
    slug = CA._proj(c, h)
    b = CA._client(c, h, name="B")
    CA._attach(c, h, slug, b)
    _plan(capp, slug)
    base = f"/api/v1/projects/{slug}"
    _ok(c.post(f"{base}/tasks", json={"key": "T", "title": "T", "client_id": b,
                                      "sprint": "S1"}, headers=h["boss"]), 201)
    _ok(c.post(f"{base}/tasks", json={"key": "U", "title": "U", "sprint": "S1"},
               headers=h["staff"]), 201)
    return type("G", (), {"slug": slug, "b": b, "base": base})


def _sprints(c, g, h):
    return {t["key"]: (t["sprint"], t["client_id"], t["version"])
            for t in _ok(c.get(f"{g.base}/tasks", headers=h["staff"]))}


def test_a_sprint_placing_import_naming_a_client_needs_billing(capp, h):
    c = capp.test_client()
    g = _gated(capp, c, h)
    doc = _ok(c.get(f"{g.base}/export?format=json", headers=h["staff"]))
    for t in doc["tasks"]:
        t["sprint"] = "S2"
    before = _sprints(c, g, h)
    r = c.post(f"{g.base}/import", json=doc, headers=h["staff"])
    assert (r.status_code, r.get_json()["message"]) == (403, CL.CLIENT_CHANGE_NEEDS_BILLING)
    assert _sprints(c, g, h) == before            # nothing moved, nothing written
    assert _task_members(c, g.base, "S2", h["staff"]) == []
    body = _ok(c.post(f"{g.base}/import", json=doc, headers=h["staff_billing"]))
    assert (body["updated"], body["failed"]) == (2, [])
    assert _task_members(c, g.base, "S2", h["staff"]) == ["T", "U"]


def test_a_billing_refused_row_is_not_moved_or_counted(capp, h):
    """Without billing, ``client_id: null`` over T's stored override is a
    ``failed`` row: T is not written, so it does not move to S2 and is not
    counted; U (no override) moves. With the policy on, the refused row is
    also not counted in ``tasks_placed_in_backlog``."""
    c = capp.test_client()
    g = _gated(capp, c, h)
    _ok(c.patch(g.base, json={"sprint_policy": "advisory"}, headers=h["boss"]))
    doc = _ok(c.get(f"{g.base}/export?format=json", headers=h["staff"]))
    for t in doc["tasks"]:
        t["client_id"] = None
        t["sprint"] = None   # policy on: an open task left unscheduled -> backlog
    before = _sprints(c, g, h)
    r = c.post(f"{g.base}/import", json=doc, headers=h["staff"])
    assert r.status_code == 207, r.get_json()
    body = r.get_json()
    assert body["failed"] == [{"task_key_or_line": "T",
                               "error": CL.CLIENT_CHANGE_NEEDS_BILLING}]
    assert (body["updated"], body["tasks_placed_in_backlog"]) == (1, 1)
    after = _sprints(c, g, h)
    assert after["T"] == before["T"]                       # untouched: S1, B, same version
    assert after["U"] == ("backlog", None, before["U"][2] + 1)
    hist = _ok(c.get(f"{g.base}/tasks/T/sprint-history", headers=h["staff"]))
    assert [x for x in hist if x["left_at"] is not None] == []
    # With billing the same document clears T's override and places it too.
    body = _ok(c.post(f"{g.base}/import", json=doc, headers=h["staff_billing"]))
    assert (body["failed"], body["tasks_placed_in_backlog"]) == ([], 1)
    assert _sprints(c, g, h)["T"][:2] == ("backlog", None)


def test_a_client_change_and_a_sprint_move_land_in_one_write(capp, h):
    """With billing: an existing task that gains a client it did not name AND
    moves sprint (DynamoDB: one transaction with the override checks and the
    move), and a NEW task that names a client AND joins a sprint (its pointer
    and sprint check ride the override transaction)."""
    c = capp.test_client()
    g = _gated(capp, c, h)
    doc = _ok(c.get(f"{g.base}/export?format=json", headers=h["staff"]))
    u = next(t for t in doc["tasks"] if t["key"] == "U")
    u.update(client_id=g.b, sprint="S2")
    doc["tasks"].append({"public_id": str(uuid.uuid4()), "key": "N", "title": "new",
                         "status": "todo", "client_id": g.b, "sprint": "S2"})
    before = _sprints(c, g, h)
    body = _ok(c.post(f"{g.base}/import", json=copy.deepcopy(doc),
                      headers=h["staff_billing"]))
    assert (body["created"], body["updated"], body["failed"]) == (1, 1, []), body
    after = _sprints(c, g, h)
    assert after["U"] == ("S2", g.b, before["U"][2] + 1)
    assert after["N"][:2] == ("S2", g.b)
    assert _task_members(c, g.base, "S2", h["staff"]) == ["N", "U"]
    assert _task_members(c, g.base, "S1", h["staff"]) == ["T"]
    hist = _ok(c.get(f"{g.base}/tasks/U/sprint-history", headers=h["staff"]))
    assert [(x["left_reason"]) for x in hist if x["left_at"] is not None] == ["moved"]
    # Converges: the same document again writes nothing.
    again = _ok(c.post(f"{g.base}/import", json=doc, headers=h["staff_billing"]))
    assert (again["created"], again["updated"], again["unchanged"]) == (0, 0, 3)


def test_postgres_fk_trip_rerun_counts_placements_once(capp, h, monkeypatch):
    """reliability-reviewer P2: a composite-FK trip at the END of a real first
    attempt (placements already decided) re-runs the transaction on a fresh
    copy of the plan's counters, so nothing is counted twice. Patched on THIS
    test's own app (``capp`` is built per test), never the shared backend."""
    if capp._backend != "postgres":
        pytest.skip("Postgres only: the FK-trip re-run is the Postgres path")
    from app.storage import postgres as PGM
    c = capp.test_client()
    g = _gated(capp, c, h)
    _ok(c.patch(g.base, json={"sprint_policy": "advisory"}, headers=h["boss"]))
    doc = _ok(c.get(f"{g.base}/export?format=json", headers=h["staff"]))
    for t in doc["tasks"]:
        t["sprint"] = None   # policy on: both open tasks are placed in backlog
    doc["epics"] = [{"key": "EX", "title": "x", "sprints": ["NOPE"]}]  # unknown -> backlog
    storage = capp.storage
    real = storage._import_project_head
    calls = []

    def tripping(*a, **kw):
        calls.append(1)
        out = real(*a, **kw)
        if len(calls) == 1:
            PGM.db.session.rollback()
            raise PGM._ImportFkTrip()
        return out

    monkeypatch.setattr(storage, "_import_project_head", tripping)
    body = _ok(c.post(f"{g.base}/import", json=doc, headers=h["staff_billing"]))
    assert len(calls) == 2
    assert (body["tasks_placed_in_backlog"], body["sprint_unknown_to_backlog"]) == (2, 1), body
    assert (body["updated"], body["epics_created"]) == (2, 1), body
    s = _sprints(c, g, h)
    assert s["T"][0] == s["U"][0] == "backlog"


def test_dynamo_a_detach_during_a_sprint_move_or_join_writes_nothing(capp, h):
    """data-reviewer P2-1: the attachment is being detached (still attached to
    the pre-check, refused by the in-transaction check). An existing task that
    moves sprint AND gains the client, and a new task that names it AND joins a
    sprint, are ``failed`` rows: no task write, no pointer, no history. (No
    policy is on, so the zero placement count here does not prove the plan
    forgot them; see test_a_billing_refused_row_is_not_moved_or_counted.)
    Driven through stored data, never a patched backend."""
    if capp._backend != "dynamodb":
        pytest.skip("DynamoDB only: Postgres trips the composite FK instead")
    from boto3.dynamodb.conditions import Key

    from app.storage import keys as K
    c = capp.test_client()
    g = _gated(capp, c, h)
    doc = _ok(c.get(f"{g.base}/export?format=json", headers=h["staff"]))
    u = next(t for t in doc["tasks"] if t["key"] == "U")
    u.update(client_id=g.b, sprint="S2")
    doc["tasks"].append({"public_id": str(uuid.uuid4()), "key": "N", "title": "new",
                         "status": "todo", "client_id": g.b, "sprint": "S2"})
    table = capp.storage.table   # this test's own app and table
    table.update_item(Key={"PK": K.pk(g.slug), "SK": K.project_client_sk(g.b)},
                      UpdateExpression="SET detaching = :t",
                      ExpressionAttributeValues={":t": True})

    def pointers():
        rows = table.query(KeyConditionExpression=Key("PK").eq(K.pk(g.slug))
                           & Key("SK").begins_with("SPITEM#"), ConsistentRead=True)["Items"]
        return sorted(r["SK"] for r in rows)

    before, ptr = _sprints(c, g, h), pointers()
    r = c.post(f"{g.base}/import", json=doc, headers=h["staff_billing"])
    assert r.status_code == 207, r.get_json()
    body = r.get_json()
    assert sorted(f["task_key_or_line"] for f in body["failed"]) == ["N", "U"]
    assert {f["error"] for f in body["failed"]} == {CL.CLIENT_NOT_FOUND}
    assert (body["created"], body["updated"], body["tasks_placed_in_backlog"]) == (0, 0, 0)
    assert _sprints(c, g, h) == before and "N" not in before
    assert pointers() == ptr
    hist = _ok(c.get(f"{g.base}/tasks/U/sprint-history", headers=h["staff"]))
    assert [x for x in hist if x["left_at"] is not None] == []
    # The detach is abandoned: the same document now applies both.
    table.update_item(Key={"PK": K.pk(g.slug), "SK": K.project_client_sk(g.b)},
                      UpdateExpression="REMOVE detaching")
    body = _ok(c.post(f"{g.base}/import", json=doc, headers=h["staff_billing"]))
    assert (body["created"], body["updated"], body["failed"]) == (1, 1, [])
    assert _task_members(c, g.base, "S2", h["staff"]) == ["N", "U"]
