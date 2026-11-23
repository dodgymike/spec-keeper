"""a0611675 / 0c2f2109: the epic open-work fact behind the sprint policy.

``StorageBackend.epic_open_state`` must give the same answer on both backends
through every task write that moves a task across the terminal boundary or to
another epic. On DynamoDB that answer comes from ``EPTASK#`` marker items kept
in the same transaction as the task write; after every step the partition is
checked with the reconcile script's own classifier (no finding = the markers
match the task items exactly). The DynamoDB-only tests cover the constant-cost
read, the capped fallback for a project that is not backfilled yet, the
advisory over the cap, and the backfill script.
"""
from __future__ import annotations

import importlib.util
import logging
import pathlib
import sys

import pytest
from boto3.dynamodb.conditions import Key

from app.storage import epic_markers as EM
from app.storage import keys as K

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
TASKS = f"{API}/tasks"
EPICS = f"{API}/epics"
ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


R = _load("reconcile_epic_markers")


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _state(app, key):
    return _call(app, "epic_open_state", SLUG, key)


def _items(app):
    t = app._dynamo_table
    out, kw = [], {"KeyConditionExpression": Key("PK").eq(K.pk(SLUG)), "ConsistentRead": True}
    while True:
        resp = t.query(**kw)
        out += resp["Items"]
        if not resp.get("LastEvaluatedKey"):
            return out
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _consistent(app):
    """DynamoDB: every task owns exactly the marker its state needs, and no
    other marker exists. Postgres: nothing to check."""
    if app._backend != "dynamodb":
        return
    findings = R.classify(_items(app))
    assert findings == [], [(f.shape, f.pubid, f.marker_sk) for f in findings]


def _ok(r, code=(200, 201)):
    assert r.status_code in ((code,) if isinstance(code, int) else code), (
        r.status_code, r.get_json())
    return r.get_json()


def _check(app, **want):
    for key, state in want.items():
        assert _state(app, key) == state, (key, state)
    _consistent(app)


def _dynamo_only(app):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB marker internals")


def _strip_markers(app):
    """Make the project look like it predates the markers: no marker items, no
    ``eptask_sk`` on any task, no ``eptask_ready`` on META."""
    t = app._dynamo_table
    for it in _items(app):
        if it.get("type") == EM.TYPE:
            t.delete_item(Key={"PK": it["PK"], "SK": it["SK"]})
        elif it.get("type") == "task" and EM.ATTR in it:
            t.update_item(Key={"PK": it["PK"], "SK": it["SK"]},
                          UpdateExpression="REMOVE #a",
                          ExpressionAttributeNames={"#a": EM.ATTR})
    t.update_item(Key={"PK": K.pk(SLUG), "SK": K.project_sk()},
                  UpdateExpression="REMOVE #r", ExpressionAttributeNames={"#r": EM.READY_ATTR})


# --------------------------------------------------------------------------- #
# both backends: every write path
# --------------------------------------------------------------------------- #
def test_open_state_follows_every_lifecycle_write(app, client, project):
    for k in ("E1", "E2"):
        _ok(client.post(EPICS, json={"key": k, "title": k}))
    _check(app, E1="empty", E2="empty")
    # create
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1"}))
    _check(app, E1="open", E2="empty")
    # claim, release: open to open
    _ok(client.post(f"{TASKS}/claim-next", json={"agent": "a1"}))
    _check(app, E1="open")
    _ok(client.post(f"{TASKS}/T-1/release", json={"agent": "a1"}))
    _check(app, E1="open")
    # complete: open to closed
    _ok(client.post(f"{TASKS}/T-1/complete", json={}))
    _check(app, E1="closed")
    # /status reopen: closed to open
    _ok(client.post(f"{TASKS}/T-1/status", json={"status": "todo", "reopen": True}))
    _check(app, E1="open")
    # /status to a terminal status
    _ok(client.post(f"{TASKS}/T-1/status", json={"status": "cancelled"}))
    _check(app, E1="closed")
    _ok(client.post(f"{TASKS}/T-1/status", json={"status": "blocked", "reopen": True}))
    _check(app, E1="open")
    # PATCH epic move, PATCH status, PATCH epic cleared
    _ok(client.patch(f"{TASKS}/T-1", json={"epic_key": "E2"}))
    _check(app, E1="empty", E2="open")
    _ok(client.patch(f"{TASKS}/T-1", json={"status": "done"}))
    _check(app, E2="closed")
    _ok(client.patch(f"{TASKS}/T-1", json={"epic_key": "E1", "status": "todo"}))
    _check(app, E1="open", E2="empty")
    _ok(client.patch(f"{TASKS}/T-1", json={"epic_key": None}))
    _check(app, E1="empty", E2="empty")
    # a PATCH that moves neither keeps the marker
    _ok(client.patch(f"{TASKS}/T-1", json={"epic_key": "E1"}))
    _ok(client.patch(f"{TASKS}/T-1", json={"title": "renamed"}))
    _check(app, E1="open")
    # supersede: the destination becomes terminal
    _ok(client.post(TASKS, json={"title": "t", "key": "T-2", "epic_key": "E2"}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-3", "epic_key": "E2"}))
    _ok(client.post(f"{TASKS}/T-3/relations", json={"target": "T-2", "kind": "supersedes"}))
    _check(app, E2="open")
    _ok(client.post(f"{TASKS}/T-3/complete", json={}))
    _check(app, E2="closed")
    # delete
    assert client.delete(f"{TASKS}/T-3").status_code == 204
    _check(app, E2="closed")       # T-2 is superseded
    assert client.delete(f"{TASKS}/T-2").status_code == 204
    _check(app, E2="empty")
    assert client.delete(f"{TASKS}/T-1").status_code == 204
    _check(app, E1="empty")


def test_epic_keys_that_share_a_prefix_stay_apart(app, client, project):
    """``#`` in an epic key cannot forge another epic's marker prefix."""
    for k in ("A", "A#o", "A#c", "A%23o"):
        _ok(client.post(EPICS, json={"key": k, "title": k}))
    _ok(client.post(TASKS, json={"title": "t", "epic_key": "A#o", "status": "done"}))
    _ok(client.post(TASKS, json={"title": "t", "epic_key": "A#c"}))
    _check(app, **{"A": "empty", "A#o": "closed", "A#c": "open", "A%23o": "empty"})


def test_json_import_creates_and_moves_markers(app, client, project):
    for k in ("E1", "E2"):
        _ok(client.post(EPICS, json={"key": k, "title": k}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1"}))
    doc = client.get(f"{API}/export?format=json").get_json()
    t1 = next(t for t in doc["tasks"] if t["key"] == "T-1")
    t1["epic_key"], t1["status"] = "E2", "done"
    doc["tasks"].append({"title": "new", "key": "T-9", "epic_key": "E1", "status": "todo"})
    body = _ok(client.post(f"{API}/import", json=doc), 200)
    assert body["created"] == 1 and body["updated"] == 1, body
    _check(app, E1="open", E2="closed")
    # a re-import is a no-op and leaves the markers as they are
    doc = client.get(f"{API}/export?format=json").get_json()
    _ok(client.post(f"{API}/import", json=doc), 200)
    _check(app, E1="open", E2="closed")


def test_specmd_import_creates_and_moves_markers(app, client, project):
    md = ("# Demo\n\n## To Do\n\n### EPIC MD — markdown\n\n"
          "- [ ] MD-1 · open one.\n- [x] MD-2 · finished.\n")
    _ok(client.post(f"{API}/import", data=md, content_type="text/markdown"), 200)
    _check(app, MD="open")
    md = md.replace("- [ ] MD-1", "- [x] MD-1")
    _ok(client.post(f"{API}/import", data=md, content_type="text/markdown"), 200)
    _check(app, MD="closed")


# --------------------------------------------------------------------------- #
# DynamoDB: the read, the cap, the advisory, the backfill
# --------------------------------------------------------------------------- #
class _Recorder:
    """A table stand-in recording every query's key condition (on a FRESH
    backend instance; the shared ``app.storage`` is never patched)."""

    def __init__(self, table):
        self._t, self.queries = table, []

    def query(self, **kw):
        self.queries.append(kw)
        return self._t.query(**kw)

    def __getattr__(self, name):
        return getattr(self._t, name)


def _fresh_backend(app):
    from app.storage.dynamo import DynamoBackend
    be = DynamoBackend(table=app._dynamo_table.name)
    rec = _Recorder(be.table)
    be.table = rec
    return be, rec


def test_ready_read_is_one_limit_one_marker_query(app, client, project):
    _dynamo_only(app)
    _ok(client.post(EPICS, json={"key": "E1", "title": "E"}))
    for i in range(30):    # plenty of task items, notes included
        _ok(client.post(TASKS, json={"title": "t", "key": f"T-{i}", "epic_key": "E1",
                                     "status": "done"}))
        _ok(client.post(f"{TASKS}/T-{i}/notes", json={"body": "x" * 2000}), (200, 201))
    be, rec = _fresh_backend(app)
    with app.app_context():
        assert be.epic_open_state(SLUG, "E1") == "closed"

    def _one_marker_query():
        assert len(rec.queries) == 1
        q = rec.queries[0]
        assert q["Limit"] == 1 and q["ConsistentRead"] is True
        assert q["ScanIndexForward"] is False and "FilterExpression" not in q
        cond = q["KeyConditionExpression"].get_expression()
        assert cond["values"][1].get_expression()["values"][1] == K.epic_task_prefix("E1")
        rec.queries.clear()
    _one_marker_query()
    _ok(client.post(TASKS, json={"title": "t", "key": "T-open", "epic_key": "E1"}))
    with app.app_context():
        assert be.epic_open_state(SLUG, "E1") == "open"
    _one_marker_query()
    _ok(client.post(EPICS, json={"key": "E0", "title": "E"}))
    with app.app_context():
        assert be.epic_open_state(SLUG, "E0") == "empty"
    rec.queries.clear()
    # A write that moves nothing plans no marker action.
    with app.app_context():
        item = be._get_task_base(SLUG, "T-open", consistent=True)
        assert be._eptask_actions(dict(item)) == []


def test_not_backfilled_project_uses_the_capped_scan(app, client, project):
    _dynamo_only(app)
    _ok(client.post(EPICS, json={"key": "E1", "title": "E"}))
    for i in range(3):
        _ok(client.post(TASKS, json={"title": "t", "key": f"T-{i}", "epic_key": "E1",
                                     "status": "done"}))
    _strip_markers(app)
    # Correct without markers (the subtree read) ...
    assert _state(app, "E1") == "closed"
    # ... and capped: one-item pages, one page allowed.
    be, rec = _fresh_backend(app)
    with app.app_context():
        with pytest.raises(EM.EpicStateUnknown):
            be._epic_open_state_scan(SLUG, "E1", max_pages=1, page_items=1)
        with pytest.raises(EM.EpicStateUnknown):
            be._epic_open_state_scan(SLUG, "E1", max_pages=99, budget_s=-1, page_items=1)
        assert be._epic_open_state_scan(SLUG, "E1", max_pages=99, page_items=1) == "closed"
    from app.storage.errors import BackendUnavailable
    assert issubclass(EM.EpicStateUnknown, BackendUnavailable)   # a 503 when strict


def test_over_the_cap_the_advisory_is_skipped_not_an_error(app, client, project,
                                                         monkeypatch, caplog):
    _dynamo_only(app)
    _ok(client.patch(API, json={"sprint_policy": "advisory"}))
    _ok(client.post(EPICS, json={"key": "E1", "title": "E"}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1",
                                 "sprint": "backlog"}))
    _strip_markers(app)
    import app.storage.dynamo as dyn
    monkeypatch.setattr(dyn, "_EPIC_SCAN_MAX_PAGES", 0)   # the module cap, not the backend
    with caplog.at_level(logging.WARNING):
        r = client.patch(f"{EPICS}/E1", json={"title": "renamed"})
    assert r.status_code == 200, r.get_json()
    assert "advisories" not in r.get_json() and "X-Spec-Advisory" not in r.headers
    assert r.get_json()["title"] == "renamed"
    assert any("epic open state unknown" in m for m in caplog.messages)
    monkeypatch.undo()
    # Under the cap the same request carries the advisory again.
    r = client.patch(f"{EPICS}/E1", json={"title": "again"})
    assert [a["code"] for a in r.get_json().get("advisories", [])] == ["sprint_missing"]


def test_new_project_is_ready_and_pins_the_marker_attribute(app, client, project):
    _dynamo_only(app)
    meta = app._dynamo_table.get_item(Key={"PK": K.pk(SLUG), "SK": K.project_sk()},
                                      ConsistentRead=True)["Item"]
    assert meta.get(EM.READY_ATTR) == 1
    from app.storage.dynamo import _UNVERSIONED_TASK_ATTRS
    assert EM.ATTR in _UNVERSIONED_TASK_ATTRS


def test_reconcile_backfills_repairs_and_marks_ready(app, client, project):
    _dynamo_only(app)
    for k in ("E1", "E2"):
        _ok(client.post(EPICS, json={"key": k, "title": k}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1"}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-2", "epic_key": "E2",
                                 "status": "done"}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-3"}))
    _strip_markers(app)
    t = app._dynamo_table
    items = _items(app)
    t2 = next(i for i in items if i.get("key") == "T-2")
    # drift an old-code write would leave: T-2 names a marker for E1/open ...
    wrong = K.epic_task_sk("E1", "o", t2["public_id"])
    t.update_item(Key={"PK": t2["PK"], "SK": t2["SK"]}, UpdateExpression="SET #a = :m",
                  ExpressionAttributeNames={"#a": EM.ATTR},
                  ExpressionAttributeValues={":m": wrong})
    t.put_item(Item=EM.marker_item(t2["PK"], wrong, t2))
    # ... and a marker no task names (its task is gone).
    ghost = K.epic_task_sk("E2", "o", "00000000-0000-4000-8000-000000000000")
    t.put_item(Item={"PK": K.pk(SLUG), "SK": ghost, "type": EM.TYPE, "epic_key": "E2",
                     "task_pubid": "00000000-0000-4000-8000-000000000000"})
    assert _state(app, "E1") == "open"         # fallback scan (not ready)

    dry = R.reconcile(t, apply=False, project=SLUG)
    assert dry.found == {"unowned": 2, "missing": 0, "stale": 1}, dry.found
    assert dry.marked_ready == 0 and _items(app) and not t.get_item(
        Key={"PK": K.pk(SLUG), "SK": K.project_sk()})["Item"].get(EM.READY_ATTR)

    done = R.reconcile(t, apply=True, project=SLUG)
    assert done.repaired == done.found and done.skipped_changed == 0
    assert done.marked_ready == 1
    _consistent(app)
    assert t.get_item(Key={"PK": K.pk(SLUG), "SK": K.project_sk()},
                      ConsistentRead=True)["Item"][EM.READY_ATTR] == 1
    _check(app, E1="open", E2="closed")
    # T-3 has no epic: no marker, no attribute.
    t3 = next(i for i in _items(app) if i.get("key") == "T-3")
    assert EM.ATTR not in t3

    again = R.reconcile(t, apply=True, project=SLUG)
    assert again.total_found == 0 and again.ready_before == 1


def test_reconcile_repair_fails_closed_when_the_task_moved(app, client, project):
    _dynamo_only(app)
    _ok(client.post(EPICS, json={"key": "E1", "title": "E"}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1"}))
    _strip_markers(app)
    t = app._dynamo_table
    findings = R.classify(_items(app))
    assert [f.shape for f in findings] == ["unowned"]
    # A write lands between the read and the repair (the online path also
    # writes the marker, so the repair must not overwrite it).
    _ok(client.post(f"{TASKS}/T-1/complete", json={}))
    from botocore.exceptions import ClientError
    with pytest.raises(ClientError):
        t.meta.client.transact_write_items(TransactItems=R.actions_for(findings[0], t.name))
    # A whole run after it: the online write already fixed T-1; ready again.
    s = R.reconcile(t, apply=True, project=SLUG)
    assert s.total_found == 0 and s.marked_ready == 1
    _check(app, E1="closed")


def test_marker_keys_are_unambiguous_and_bounded():
    import hashlib
    h = hashlib.sha256(b"A").hexdigest()
    assert K.epic_task_prefix("A", "o") == f"EPTASK#{h}#o#"
    assert K.epic_task_prefix("A") == f"EPTASK#{h}#"
    assert not K.epic_task_sk("A#o", "c", "p").startswith(K.epic_task_prefix("A", "o"))
    assert K.epic_task_prefix("100%") != K.epic_task_prefix("100%25")
    assert not K.epic_task_family().startswith("EPIC#")
    # Fixed width whatever the key (DynamoDB caps a sort key at 1024 bytes).
    pub = "00000000-0000-4000-8000-000000000000"
    for key in ("K" * 1000, "#" * 1000, "\u00e9" * 400):
        sk = K.epic_task_sk(key, "o", pub)
        assert len(sk.encode()) == len(K.epic_task_sk("A", "o", pub).encode()) < 200
        assert K.epic_task_state(sk, key) == "o"
    with pytest.raises(ValueError):
        K.epic_task_prefix("", "o")
    with pytest.raises(ValueError):
        K.epic_task_prefix("A", "x")


def test_import_update_moving_sprint_and_epic_in_one_write(app, client, project):
    """The marker actions ride before the sprint's state check, which must stay
    the transaction's LAST action."""
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    for k in ("S1", "S2"):
        _call(app, "create_sprint", SLUG, {"key": k, "name": k, "start_date": "2027-01-04",
                                           "end_date": "2027-01-15", "milestone": "M1"})
    for k in ("E1", "E2"):
        _ok(client.post(EPICS, json={"key": k, "title": k}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1",
                                 "sprint": "S1"}))
    doc = client.get(f"{API}/export?format=json").get_json()
    t1 = next(t for t in doc["tasks"] if t["key"] == "T-1")
    t1.update({"sprint": "S2", "epic_key": "E2", "status": "done"})
    body = _ok(client.post(f"{API}/import", json=doc), 200)
    assert body["updated"] == 1, body
    got = client.get(f"{TASKS}/T-1").get_json()
    assert (got["sprint"], got["epic_key"], got["status"]) == ("S2", "E2", "done")
    _check(app, E1="empty", E2="closed")


@pytest.mark.parametrize("key", ["K" * 990, "#" * 340])
def test_long_epic_keys_take_tasks_on_both_backends(app, client, project, key):
    """Data/reliability P1: an epic key that fits ``EPIC#<key>`` must also take
    tasks (Postgres 201 / DynamoDB 201, never a 409 from an oversized SK)."""
    _ok(client.post(EPICS, json={"key": key, "title": "long"}))
    body = _ok(client.post(TASKS, json={"title": "t", "epic_key": key}))
    _check(app, **{key: "open"})
    _ok(client.post(f"{TASKS}/{body['public_id']}/complete", json={}))
    _check(app, **{key: "closed"})
    assert client.delete(f"{TASKS}/{body['public_id']}").status_code == 204
    _check(app, **{key: "empty"})


def _script_table(app):
    """A FRESH table handle for the script (its own boto3 client), so a test can
    patch the client without touching anything the app shares."""
    import reconcile_ghost_relations as G
    return G.make_table(table_name=app._dynamo_table.name,
                        endpoint_url=app._dynamo_table.meta.client.meta.endpoint_url)


def test_reconcile_skips_on_a_lost_condition_and_does_not_mark_ready(app, client, project,
                                                                    monkeypatch):
    _dynamo_only(app)
    _ok(client.post(EPICS, json={"key": "E1", "title": "E"}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1"}))
    _strip_markers(app)
    from botocore.exceptions import ClientError
    t = _script_table(app)

    def _cancelled(**_kw):
        raise ClientError({"Error": {"Code": "TransactionCanceledException", "Message": "x"},
                           "CancellationReasons": [{"Code": "ConditionalCheckFailed"}]},
                          "TransactWriteItems")
    monkeypatch.setattr(t.meta.client, "transact_write_items", _cancelled)
    s = R.reconcile(t, apply=True, project=SLUG, max_tx_per_s=0)
    assert s.skipped_changed == 1 and s.marked_ready == 0 and s.total_repaired == 0
    assert not app._dynamo_table.get_item(Key={"PK": K.pk(SLUG), "SK": K.project_sk()},
                                          ConsistentRead=True)["Item"].get(EM.READY_ATTR)


def test_reconcile_main_exit_codes(app, client, project, monkeypatch):
    _dynamo_only(app)
    monkeypatch.setenv("DYNAMODB_TABLE", app._dynamo_table.name)
    _ok(client.post(EPICS, json={"key": "E1", "title": "E"}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1"}))
    assert R.main(["--project", "no-such-project"]) == 2
    assert R.main(["--project", SLUG]) == 0            # created ready, nothing to do
    _strip_markers(app)
    assert R.main(["--project", SLUG]) == 1            # dry run found work
    assert R.main(["--project", SLUG, "--apply", "--max-tx-per-s", "0"]) == 0
    assert R.main(["--project", SLUG]) == 0
    _check(app, E1="open")


def test_reconcile_one_pass_when_the_needed_marker_already_exists(app, client, project):
    """A legacy task whose needed marker exists (an out-of-band rebuild): ONE
    clean pass, no false ``stale`` finding."""
    _dynamo_only(app)
    _ok(client.post(EPICS, json={"key": "E1", "title": "E"}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1"}))
    t = app._dynamo_table
    t1 = next(i for i in _items(app) if i.get("key") == "T-1")
    t.update_item(Key={"PK": t1["PK"], "SK": t1["SK"]}, UpdateExpression="REMOVE #a",
                  ExpressionAttributeNames={"#a": EM.ATTR})
    assert [f.shape for f in R.classify(_items(app))] == ["unowned"]
    s = R.reconcile(t, apply=True, project=SLUG, max_tx_per_s=0)
    assert s.skipped_changed == 0 and s.total_repaired == 1
    _check(app, E1="open")


def test_reconcile_leaves_an_unattributed_marker_alone(app, client, project):
    _dynamo_only(app)
    _ok(client.post(EPICS, json={"key": "E1", "title": "E"}))
    _strip_markers(app)
    t = app._dynamo_table
    odd = K.epic_task_sk("E1", "o", "legacy#id")
    t.put_item(Item={"PK": K.pk(SLUG), "SK": odd, "type": EM.TYPE, "epic_key": "E1"})
    s = R.reconcile(t, apply=True, project=SLUG, max_tx_per_s=0)
    assert s.found["stale"] == 1 and s.skipped_unattributed == 1 and s.marked_ready == 0
    assert "Item" in t.get_item(Key={"PK": K.pk(SLUG), "SK": odd}, ConsistentRead=True)


def test_import_naming_a_client_also_moves_markers(app, client, project):
    """The merge with CLIENT-6: a JSON import row that newly names a client
    (the attachment checks ride its transaction) and changes epic or status
    moves its marker in the SAME transaction, for a new task (``_import_task_txn``)
    and for an update (``_import_put_moved``)."""
    cid = _ok(client.post("/api/v1/clients", json={"name": "Acme", "currency": "GBP"}),
              201)["public_id"]
    assert client.put(f"{API}/clients/{cid}").status_code == 204
    for k in ("E1", "E2"):
        _ok(client.post(EPICS, json={"key": k, "title": k}))
    _ok(client.post(TASKS, json={"title": "t", "key": "T-1", "epic_key": "E1"}))
    doc = client.get(f"{API}/export?format=json").get_json()
    t1 = next(t for t in doc["tasks"] if t["key"] == "T-1")
    t1.update({"client_id": cid, "epic_key": "E2", "status": "done"})
    doc["tasks"].append({"title": "new", "key": "T-9", "epic_key": "E1",
                         "client_id": cid})
    body = _ok(client.post(f"{API}/import", json=doc), 200)
    assert (body["created"], body["updated"], body["failed"]) == (1, 1, []), body
    assert client.get(f"{TASKS}/T-1").get_json()["client_id"] == cid
    assert client.get(f"{TASKS}/T-9").get_json()["client_id"] == cid
    _check(app, E1="open", E2="closed")
