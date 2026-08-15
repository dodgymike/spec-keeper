"""Integration tests for the ghost-relation reconciler (one-shot cleanup of
data the pre-fix ``delete_task`` bug left in production DynamoDB).

The reconciler operates directly on the DynamoDB single table, so the shape-1/
shape-2/shape-3 detector tests below run on the DynamoDB backend only (they
self-skip on Postgres, mirroring ``tests/test_backfill_relation_mirrors.py``).
Seeding reproduces PRE-FIX damage by raw ``table.delete_item`` calls on exactly
the items the OLD buggy ``delete_task`` would have removed -- never via
``client.delete(...)``, which now runs the FIXED code and leaves no ghosts.

Two cross-backend tests at the bottom of this file cover Postgres, where this
damage cannot arise -- worth asserting, not assuming. Note the MECHANISM, which
is easy to get wrong: on the delete path it is SQLAlchemy's
``cascade="all, delete-orphan"`` (``app/models.py:273-293``, no
``passive_deletes``) that removes children and relation rows, so the DDL
``ondelete="CASCADE"`` never actually fires there. The one referential action
genuinely exercised is ``SET NULL`` on ``superseded_by_task_id``, which has no
mapped relationship. ``test_postgres_ddl_referential_actions`` therefore pins
the DDL separately, since the behavioural test would still pass if every
``ondelete=`` clause were dropped.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib

import pytest
import sqlalchemy as sa
from boto3.dynamodb.conditions import Key as CondKey
from botocore.exceptions import ClientError

from app.storage import keys as K

# Load the script as a module by file path (it lives in scripts/, not a package).
_SPEC = importlib.util.spec_from_file_location(
    "reconcile_ghost_relations",
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "reconcile_ghost_relations.py",
)
rgr = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rgr)

SLUG = "demo"
BASE = f"/api/v1/projects/{SLUG}/tasks"


@pytest.fixture
def dynamo_app(app):
    """The app, guarded to the DynamoDB backend (the reconciler targets the
    raw table)."""
    if app._backend != "dynamodb":
        pytest.skip("ghost-relation reconciler operates on the DynamoDB table.")
    return app


# --------------------------------------------------------------------------- #
# HTTP-API seeding helpers
# --------------------------------------------------------------------------- #
def _make_task(client, key, title="a task"):
    r = client.post(BASE, json={"key": key, "title": title})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _add_relation(client, src_key, dst_key, kind):
    r = client.post(f"{BASE}/{src_key}/relations",
                    json={"target": dst_key, "kind": kind})
    assert r.status_code == 201, r.get_json()


def _add_note(client, key, body):
    r = client.post(f"{BASE}/{key}/notes", json={"body": body})
    assert r.status_code == 201, r.get_json()


def _add_commit(client, key, sha):
    r = client.post(f"{BASE}/{key}/commits", json={"sha": sha})
    assert r.status_code == 201, r.get_json()


def _relations(client, ident):
    r = client.get(f"{BASE}/{ident}/relations")
    assert r.status_code == 200, r.get_json()
    return r.get_json()


# --------------------------------------------------------------------------- #
# Raw-table helpers
# --------------------------------------------------------------------------- #
def _get(table, pk, sk):
    return table.get_item(Key={"PK": pk, "SK": sk}).get("Item")


def _children_under(table, pk, pubid):
    """Every item (base + children) filed under ``TASK#<pubid>``."""
    resp = table.query(
        KeyConditionExpression=CondKey("PK").eq(pk) & CondKey("SK").begins_with(K.task_prefix(pubid)),
    )
    return resp["Items"]


def _scan_all(table):
    items = []
    scan = table.scan()
    items += scan.get("Items", [])
    while scan.get("LastEvaluatedKey"):
        scan = table.scan(ExclusiveStartKey=scan["LastEvaluatedKey"])
        items += scan.get("Items", [])
    return items


# --------------------------------------------------------------------------- #
# The multi-shape seed
# --------------------------------------------------------------------------- #
def _seed_ghosts(client, table):
    """Seed every ghost shape plus a healthy neighbour pair, by creating real
    data through the API and then reproducing exactly the raw deletes the OLD
    buggy ``delete_task`` performed (deletes ONLY items filed under the
    deleted task's own ``TASK#<pubid>`` prefix).

    Returns a dict of everything the tests need to assert on."""
    pk = K.pk(SLUG)

    # --- Shape 1: orphaned children under a deleted base ------------------ #
    z = _make_task(client, "GZ-1")
    _add_note(client, "GZ-1", "orphan note")
    _add_commit(client, "GZ-1", "deadbeef01")
    z_children = _children_under(table, pk, z["public_id"])
    assert len(z_children) == 3  # base + note + commit
    note_item = next(i for i in z_children if i["type"] == "task_note")
    commit_item = next(i for i in z_children if i["type"] == "commit")
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(z["public_id"])})

    # --- Shape 2a: N -> Z2 blocks; Z2's own prefix (base + RELIN mirror)
    #     is wiped, leaving the forward edge dangling under healthy N. ------ #
    n = _make_task(client, "GN-1")
    z2 = _make_task(client, "GZ2-1")
    _add_relation(client, "GN-1", "GZ2-1", "blocks")
    dangling_fwd_sk = K.relation_sk(n["public_id"], "blocks", z2["public_id"])
    mirror_a_sk = K.relation_in_sk(z2["public_id"], "blocks", n["public_id"])
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(z2["public_id"])})
    table.delete_item(Key={"PK": pk, "SK": mirror_a_sk})

    # --- Shape 2b (mirror direction): Z3 -> N2 blocks; Z3's own prefix
    #     (base + forward edge) is wiped, leaving the mirror dangling under
    #     healthy N2. --------------------------------------------------------#
    z3 = _make_task(client, "GZ3-1")
    n2 = _make_task(client, "GN2-1")
    _add_relation(client, "GZ3-1", "GN2-1", "blocks")
    fwd_b_sk = K.relation_sk(z3["public_id"], "blocks", n2["public_id"])
    dangling_mirror_sk = K.relation_in_sk(n2["public_id"], "blocks", z3["public_id"])
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(z3["public_id"])})
    table.delete_item(Key={"PK": pk, "SK": fwd_b_sk})

    # --- Shape 3: NEW supersedes OLD; NEW's own prefix (base + forward edge)
    #     is wiped. OLD is left with a stranded superseded_by AND (since the
    #     RELIN mirror is filed under OLD's own prefix, not NEW's) a second,
    #     shape-2 dangling relation_in edge -- both are real consequences of
    #     the same old bug and both must be found. ------------------------- #
    old = _make_task(client, "GOLD-1")
    new = _make_task(client, "GNEW-1")
    _add_relation(client, "GNEW-1", "GOLD-1", "supersedes")
    old_before = client.get(f"{BASE}/GOLD-1").get_json()
    assert old_before["status"] == "superseded"
    fwd_c_sk = K.relation_sk(new["public_id"], "supersedes", old["public_id"])
    dangling_mirror_c_sk = K.relation_in_sk(old["public_id"], "supersedes", new["public_id"])
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(new["public_id"])})
    table.delete_item(Key={"PK": pk, "SK": fwd_c_sk})

    # --- Healthy neighbour pair: everything here must survive byte-identical.
    h1 = _make_task(client, "GH1-1")
    h2 = _make_task(client, "GH2-1")
    _add_relation(client, "GH1-1", "GH2-1", "blocks")
    _add_note(client, "GH1-1", "healthy note")
    _add_commit(client, "GH1-1", "cafef00d01")
    h1_items_before = {i["SK"]: i for i in _children_under(table, pk, h1["public_id"])}
    h2_items_before = {i["SK"]: i for i in _children_under(table, pk, h2["public_id"])}

    return {
        "pk": pk,
        "orphan_skeys": [note_item["SK"], commit_item["SK"]],
        "dangling_skeys": [dangling_fwd_sk, dangling_mirror_sk, dangling_mirror_c_sk],
        "old_pubid": old["public_id"],
        "old_task_sk": K.task_sk(old["public_id"]),
        "new_pubid": new["public_id"],
        "h1_pubid": h1["public_id"],
        "h2_pubid": h2["public_id"],
        "h1_items_before": h1_items_before,
        "h2_items_before": h2_items_before,
    }


# --------------------------------------------------------------------------- #
# 1. Dry-run: reports without mutating
# --------------------------------------------------------------------------- #
def test_dry_run_reports_without_mutating(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    seed = _seed_ghosts(client, table)

    summary = rgr.reconcile(table, apply=False, log=lambda *a: None)

    assert summary.orphan_found == 2
    assert summary.dangling_found == 3
    assert summary.stranded_found == 1

    # Nothing was written: every seeded ghost item is still present.
    for sk in seed["orphan_skeys"] + seed["dangling_skeys"]:
        assert _get(table, seed["pk"], sk) is not None, sk
    old_raw = _get(table, seed["pk"], seed["old_task_sk"])
    assert old_raw is not None
    assert old_raw["superseded_by"] == seed["new_pubid"]
    assert old_raw["status"] == "superseded"


# --------------------------------------------------------------------------- #
# 2. Apply: removes each shape; healthy neighbour survives untouched
# --------------------------------------------------------------------------- #
def test_apply_removes_each_shape_and_leaves_healthy_neighbour_untouched(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    seed = _seed_ghosts(client, table)

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert (summary.orphan_found, summary.orphan_actionable) == (2, 2)
    assert (summary.dangling_found, summary.dangling_actionable) == (3, 3)
    assert (summary.stranded_found, summary.stranded_actionable) == (1, 1)

    for sk in seed["orphan_skeys"] + seed["dangling_skeys"]:
        assert _get(table, seed["pk"], sk) is None, sk

    old_raw = _get(table, seed["pk"], seed["old_task_sk"])
    assert old_raw is not None
    assert "superseded_by" not in old_raw
    # Clearing the pointer must NOT resurrect the task (REL-MIRROR-DELETE).
    assert old_raw["status"] == "superseded"
    old_after_api = client.get(f"{BASE}/GOLD-1").get_json()
    assert old_after_api["status"] == "superseded"

    # Healthy neighbour pair: byte-identical survival.
    h1_items_after = {i["SK"]: i for i in _children_under(table, seed["pk"], seed["h1_pubid"])}
    h2_items_after = {i["SK"]: i for i in _children_under(table, seed["pk"], seed["h2_pubid"])}
    assert h1_items_after == seed["h1_items_before"]
    assert h2_items_after == seed["h2_items_before"]
    assert any(e["direction"] == "outgoing" and e["kind"] == "blocks" and e["task"] == "GH2-1"
              for e in _relations(client, "GH1-1"))
    assert any(e["direction"] == "incoming" and e["kind"] == "blocks" and e["task"] == "GH1-1"
              for e in _relations(client, "GH2-1"))


# --------------------------------------------------------------------------- #
# 3. Idempotency: a second apply finds and changes nothing
# --------------------------------------------------------------------------- #
def test_second_apply_is_idempotent(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    _seed_ghosts(client, table)

    first = rgr.reconcile(table, apply=True, log=lambda *a: None)
    assert first.orphan_found + first.dangling_found + first.stranded_found > 0

    second = rgr.reconcile(table, apply=True, log=lambda *a: None)
    assert second.orphan_found == 0
    assert second.dangling_found == 0
    assert second.stranded_found == 0
    assert second.orphan_actionable == 0
    assert second.dangling_actionable == 0
    assert second.stranded_actionable == 0
    assert second.skipped_base_present == 0


# --------------------------------------------------------------------------- #
# 4. The denominator is real
# --------------------------------------------------------------------------- #
def test_scan_denominator_matches_reality(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    _seed_ghosts(client, table)

    all_items = _scan_all(table)
    live_task_count = sum(1 for i in all_items if i.get("type") == "task")

    summary = rgr.reconcile(table, apply=False, log=lambda *a: None)

    assert summary.scanned > 0
    assert summary.scanned == len(all_items)
    assert summary.live_tasks == live_task_count


# --------------------------------------------------------------------------- #
# 5. The unparsed-child guard
# --------------------------------------------------------------------------- #
def test_unparsed_child_is_never_deleted(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)
    unparsed_sk = "TASK#no-marker-here"
    table.put_item(Item={
        "PK": pk, "SK": unparsed_sk, "type": "task_note", "body": "mystery",
    })

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.unparsed_children >= 1
    assert summary.orphan_found == 0  # never mistaken for a provable orphan
    assert _get(table, pk, unparsed_sk) is not None  # left completely alone


# --------------------------------------------------------------------------- #
# 6. Shape 2 is invisible to a prefix walk under the dead task
# --------------------------------------------------------------------------- #
def test_shape2_dangling_edge_not_findable_by_prefix_walk(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    n = _make_task(client, "PW-N-1")
    z = _make_task(client, "PW-Z-1")
    _add_relation(client, "PW-N-1", "PW-Z-1", "blocks")
    dangling_fwd_sk = K.relation_sk(n["public_id"], "blocks", z["public_id"])
    mirror_sk = K.relation_in_sk(z["public_id"], "blocks", n["public_id"])
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(z["public_id"])})
    table.delete_item(Key={"PK": pk, "SK": mirror_sk})

    # A prefix walk under the dead task's own prefix finds NOTHING -- the
    # ghost edge lives under the healthy neighbour N, not under Z.
    prefix_hits = table.query(
        KeyConditionExpression=CondKey("PK").eq(pk)
        & CondKey("SK").begins_with(K.task_prefix(z["public_id"])),
    )["Items"]
    assert prefix_hits == []

    summary = rgr.reconcile(table, apply=False, log=lambda *a: None)
    assert summary.dangling_found == 1
    assert _get(table, pk, dangling_fwd_sk) is not None  # still there (dry-run)


# --------------------------------------------------------------------------- #
# 7. --project scoping
# --------------------------------------------------------------------------- #
def test_project_scoping_leaves_other_projects_alone(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    z = _make_task(client, "SCOPE-Z-1")
    _add_note(client, "SCOPE-Z-1", "orphan note")
    note_items = [i for i in _children_under(table, pk, z["public_id"]) if i["type"] == "task_note"]
    assert len(note_items) == 1
    note_sk = note_items[0]["SK"]
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(z["public_id"])})
    assert _get(table, pk, note_sk) is not None

    other_resp = client.post("/api/v1/projects", json={"slug": "other-proj", "name": "Other"})
    assert other_resp.status_code == 201, other_resp.get_json()

    scoped = rgr.reconcile(table, apply=True, project="other-proj", log=lambda *a: None)
    assert scoped.orphan_found == 0
    assert scoped.dangling_found == 0
    assert scoped.stranded_found == 0
    # The demo-project ghost must be untouched by a run scoped to another project.
    assert _get(table, pk, note_sk) is not None


# --------------------------------------------------------------------------- #
# 9. candidate_owner_pubids -- ungated unit tests (no DynamoDB required)
# --------------------------------------------------------------------------- #
def test_candidate_owner_pubids_round_trips_the_four_key_encoders():
    p = "owner-1"
    ts = "2024-01-01T00:00:00.000Z"
    uid = "u1"
    assert rgr.candidate_owner_pubids(K.task_note_sk(p, ts, uid)) == [p]
    assert rgr.candidate_owner_pubids(K.commit_sk(p, "deadbeef")) == [p]
    assert rgr.candidate_owner_pubids(K.relation_sk(p, "blocks", "dst-1")) == [p]
    assert rgr.candidate_owner_pubids(K.relation_in_sk(p, "blocks", "src-1")) == [p]


def test_candidate_owner_pubids_hash_bearing_pubid_yields_both_candidates():
    # A pubid that itself contains '#' (unvalidated on the JSON import path) --
    # the whole reason this function walks every marker segment instead of
    # splitting once. The forward edge for pubid "a#REL#b" must yield BOTH
    # "a" and "a#REL#b" as candidates so the true owner is always among them.
    sk = K.relation_sk("a#REL#b", "blocks", "X")
    assert sk == "TASK#a#REL#b#REL#blocks#X"
    assert rgr.candidate_owner_pubids(sk) == ["a", "a#REL#b"]


def test_candidate_owner_pubids_degenerate_cases():
    # Not a TASK#-prefixed SK at all.
    assert rgr.candidate_owner_pubids("LOCK#some-resource") == []
    assert rgr.candidate_owner_pubids("COUNTER#namespace") == []

    # A TASK#-prefixed SK with no recognisable marker segment.
    assert rgr.candidate_owner_pubids("TASK#abc#XYZ#1") == []

    # A pubid literally equal to a marker word must never yield an
    # empty-string candidate (the marker segment immediately after "TASK#"
    # produces an empty join, which the function must discard).
    sk = K.task_note_sk("NOTE", "2024-01-01T00:00:00.000Z", "u1")
    candidates = rgr.candidate_owner_pubids(sk)
    assert "" not in candidates
    assert candidates == ["NOTE"]


# --------------------------------------------------------------------------- #
# 10. "If ANY candidate is live, leave it alone" -- end to end
# --------------------------------------------------------------------------- #
def test_orphan_with_one_live_candidate_is_never_touched(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    # A child SK whose owning pubid embeds a marker segment, so it yields TWO
    # candidates: "ownerA" and "ownerA#NOTE#ownerB". Only "ownerA" is live.
    embedded_pubid = "ownerA#NOTE#ownerB"
    child_sk = K.task_note_sk(embedded_pubid, "2024-01-01T00:00:00.000Z", "u1")
    candidates = rgr.candidate_owner_pubids(child_sk)
    assert candidates == ["ownerA", "ownerA#NOTE#ownerB"]

    table.put_item(Item={
        "PK": pk, "SK": K.task_sk("ownerA"), "type": "task", "public_id": "ownerA",
    })
    table.put_item(Item={
        "PK": pk, "SK": child_sk, "type": "task_note", "body": "hi",
        "created_at": "2024-01-01T00:00:00.000Z",
    })

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    # Because "ownerA" IS live, the item must never be classified as an
    # orphan in the first place -- not found, not skipped, just untouched.
    assert summary.orphan_found == 0
    assert _get(table, pk, child_sk) is not None


# --------------------------------------------------------------------------- #
# 11. scan_all_items -- pagination continuation (ungated, fake table)
# --------------------------------------------------------------------------- #
def test_scan_all_items_follows_pagination_to_completion():
    calls = []

    class _FakeTable:
        def scan(self, **kwargs):
            calls.append(dict(kwargs))
            if "ExclusiveStartKey" not in kwargs:
                return {
                    "Items": [{"PK": "P#x", "SK": "A"}],
                    "LastEvaluatedKey": {"PK": "P#x", "SK": "A"},
                }
            assert kwargs["ExclusiveStartKey"] == {"PK": "P#x", "SK": "A"}
            return {"Items": [{"PK": "P#x", "SK": "B"}]}

    items = list(rgr.scan_all_items(_FakeTable()))

    assert [i["SK"] for i in items] == ["A", "B"]
    assert len(calls) == 2
    assert "ExclusiveStartKey" not in calls[0]
    assert calls[1]["ExclusiveStartKey"] == {"PK": "P#x", "SK": "A"}


# --------------------------------------------------------------------------- #
# 12. Summary.as_line -- verb switching (ungated, pure logic)
# --------------------------------------------------------------------------- #
def test_summary_as_line_verb_switching():
    s = rgr.Summary()
    s.scanned = 5
    s.live_tasks = 2
    s.orphan_found = 1
    s.orphan_actionable = 1
    s.dangling_found = 1
    s.dangling_actionable = 1
    s.stranded_found = 1
    s.stranded_actionable = 1

    dry = s.as_line(applied=False)
    assert "would-delete=" in dry
    assert "would-clear=" in dry
    assert "deleted=" not in dry
    assert "cleared=" not in dry
    assert "scanned=" in dry
    assert "live_tasks=" in dry

    applied = s.as_line(applied=True)
    assert "deleted=" in applied
    assert "cleared=" in applied
    assert "would-delete=" not in applied
    assert "would-clear=" not in applied
    assert "scanned=" in applied
    assert "live_tasks=" in applied


# --------------------------------------------------------------------------- #
# 13. Re-read / CAS guard branches -- the actual delete-safety mechanism
# --------------------------------------------------------------------------- #
def test_base_recreated_between_classify_and_write_survives(dynamo_app, client, project, monkeypatch):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    z = _make_task(client, "CAS-Z-1")
    _add_note(client, "CAS-Z-1", "orphan note")
    note_sk = next(i["SK"] for i in _children_under(table, pk, z["public_id"])
                   if i["type"] == "task_note")
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(z["public_id"])})

    # Simulate the base task being recreated (at the same pubid) in the
    # window between classification and the write phase.
    monkeypatch.setattr(rgr, "_task_is_live", lambda table, pk, pubid: True)

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.orphan_found == 1
    assert summary.orphan_actionable == 0
    assert summary.skipped_base_present == 1
    assert _get(table, pk, note_sk) is not None


def test_created_at_cas_conflict_survives(dynamo_app, client, project, monkeypatch):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    z = _make_task(client, "CAS-Z-2")
    _add_note(client, "CAS-Z-2", "orphan note")
    note_item = next(i for i in _children_under(table, pk, z["public_id"])
                     if i["type"] == "task_note")
    note_sk = note_item["SK"]
    real_created_at = note_item["created_at"]
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(z["public_id"])})

    # Feed reconcile() a stale classification snapshot in which this item's
    # created_at differs from what is actually stored -- simulating the item
    # having been rewritten in the window between the scan and the write.
    stale_items = list(rgr.scan_all_items(table))
    for it in stale_items:
        if it["PK"] == pk and it["SK"] == note_sk:
            it["created_at"] = "STALE-VALUE-NOT-IN-TABLE"

    def _fake_scan_all_items(table, project=None):
        return iter(stale_items)

    monkeypatch.setattr(rgr, "scan_all_items", _fake_scan_all_items)

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.orphan_found == 1
    assert summary.orphan_actionable == 0
    assert summary.skipped_changed_since_scan == 1
    survivor = _get(table, pk, note_sk)
    assert survivor is not None
    assert survivor["created_at"] == real_created_at


def test_stranded_pointer_repointed_between_scan_and_clear_survives(dynamo_app, client, project, monkeypatch):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    old = _make_task(client, "CAS-OLD-1")
    another = _make_task(client, "CAS-ANOTHER-1")
    new = _make_task(client, "CAS-NEW-1")
    _add_relation(client, "CAS-NEW-1", "CAS-OLD-1", "supersedes")

    old_raw_before = _get(table, pk, K.task_sk(old["public_id"]))
    assert old_raw_before["superseded_by"] == new["public_id"]

    fwd_sk = K.relation_sk(new["public_id"], "supersedes", old["public_id"])
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(new["public_id"])})
    table.delete_item(Key={"PK": pk, "SK": fwd_sk})

    # Capture the (now stale) classification snapshot BEFORE re-pointing.
    stale_items = list(rgr.scan_all_items(table))

    # Simulate a real race: between the scan and the clear, OLD gets
    # re-superseded by a DIFFERENT live task.
    table.update_item(
        Key={"PK": pk, "SK": K.task_sk(old["public_id"])},
        UpdateExpression="SET superseded_by = :v",
        ExpressionAttributeValues={":v": another["public_id"]},
    )

    def _fake_scan_all_items(table, project=None):
        return iter(stale_items)

    monkeypatch.setattr(rgr, "scan_all_items", _fake_scan_all_items)

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.stranded_found == 1
    # The condition (#sb = :by, by=new's pubid) fails against the real
    # current value (another's pubid) -- fails closed, no-op.
    assert summary.stranded_actionable == 0

    old_raw_after = _get(table, pk, K.task_sk(old["public_id"]))
    assert old_raw_after["superseded_by"] == another["public_id"]
    assert old_raw_after["status"] == "superseded"


# --------------------------------------------------------------------------- #
# 14. Fail-loud scoping -- main() must never look clean on an empty/bad scope
# --------------------------------------------------------------------------- #
def _main_env(monkeypatch, dynamo_app):
    monkeypatch.setenv("DYNAMODB_TABLE", dynamo_app._dynamo_table.name)
    monkeypatch.setenv("DYNAMODB_ENDPOINT_URL", os.environ["DYNAMODB_ENDPOINT_URL"])


def test_main_typo_project_exits_2(dynamo_app, client, project, monkeypatch):
    _main_env(monkeypatch, dynamo_app)
    assert rgr.main(["--project", "no-such-project"]) == 2


def test_main_empty_scan_exits_2(dynamo_app, client, monkeypatch):
    # No `project` fixture: the table is empty and no --project is given, so
    # the (unscoped) scan legitimately returns zero items.
    _main_env(monkeypatch, dynamo_app)
    assert rgr.main([]) == 2


def test_main_dry_run_with_findings_returns_1(dynamo_app, client, project, monkeypatch):
    table = dynamo_app._dynamo_table
    _seed_ghosts(client, table)
    _main_env(monkeypatch, dynamo_app)
    assert rgr.main(["--project", SLUG]) == 1


def test_main_clean_dry_run_returns_0(dynamo_app, client, project, monkeypatch):
    _make_task(client, "CLEAN-1")
    _main_env(monkeypatch, dynamo_app)
    assert rgr.main(["--project", SLUG]) == 0


# --------------------------------------------------------------------------- #
# 15. --max-deletes fuse: abort BEFORE any write
# --------------------------------------------------------------------------- #
def test_max_deletes_fuse_aborts_before_any_write(dynamo_app, client, project, monkeypatch):
    table = dynamo_app._dynamo_table
    seed = _seed_ghosts(client, table)  # 6 total findings (2 + 3 + 1)

    with pytest.raises(rgr.MaxDeletesExceeded):
        rgr.reconcile(table, apply=True, max_deletes=1, log=lambda *a: None)

    # Nothing was written: every seeded ghost item is still present.
    for sk in seed["orphan_skeys"] + seed["dangling_skeys"]:
        assert _get(table, seed["pk"], sk) is not None, sk
    old_raw = _get(table, seed["pk"], seed["old_task_sk"])
    assert old_raw["superseded_by"] == seed["new_pubid"]


def test_main_max_deletes_fuse_exits_2(dynamo_app, client, project, monkeypatch):
    table = dynamo_app._dynamo_table
    _seed_ghosts(client, table)
    _main_env(monkeypatch, dynamo_app)
    assert rgr.main(["--project", SLUG, "--apply", "--max-deletes", "1"]) == 2


# --------------------------------------------------------------------------- #
# 16. unknown_task_children: a TASK#-prefixed item with no recognised type
# --------------------------------------------------------------------------- #
def test_unknown_task_child_is_tallied_and_never_deleted(dynamo_app, client, project):
    # A CHILD SK (it carries a REL marker segment) whose type is not one this
    # script recognises -- e.g. a future item type.
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)
    sk = "TASK#some-pubid#REL#mystery#1"
    table.put_item(Item={"PK": pk, "SK": sk, "type": "future-item-type"})

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.unknown_task_children >= 1
    assert summary.orphan_found == 0
    assert summary.dangling_found == 0
    assert _get(table, pk, sk) is not None


def test_unknown_task_child_missing_type_is_tallied(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)
    sk = "TASK#some-pubid#RELIN#mystery#2"
    table.put_item(Item={"PK": pk, "SK": sk})  # no "type" attribute at all

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.unknown_task_children >= 1
    assert _get(table, pk, sk) is not None


def test_marker_free_task_prefixed_item_is_a_base_not_an_unknown_child(
        dynamo_app, client, project):
    """``TASK#<x>`` with no child-marker segment IS a base key (``public_id``
    may itself contain ``#``), so it counts as a live base -- reported under
    ``malformed_base`` -- rather than as an unclassifiable child. Either way it
    is never deleted; what matters is that it is never silently invisible."""
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)
    sk = "TASK#some-pubid#MYSTERY#1"
    table.put_item(Item={"PK": pk, "SK": sk, "type": "future-item-type"})

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.malformed_base >= 1
    assert summary.orphan_found == 0
    assert summary.dangling_found == 0
    assert _get(table, pk, sk) is not None


# --------------------------------------------------------------------------- #
# 17. Parity pin: the shape-3 clear bumps no version and writes no CHANGE# item
# --------------------------------------------------------------------------- #
def test_shape3_clear_bumps_no_version_and_writes_no_change_item(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    old = _make_task(client, "PARITY-OLD-1")
    new = _make_task(client, "PARITY-NEW-1")
    _add_relation(client, "PARITY-NEW-1", "PARITY-OLD-1", "supersedes")

    fwd_sk = K.relation_sk(new["public_id"], "supersedes", old["public_id"])
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(new["public_id"])})
    table.delete_item(Key={"PK": pk, "SK": fwd_sk})

    def _change_count():
        resp = table.query(
            KeyConditionExpression=CondKey("PK").eq(pk) & CondKey("SK").begins_with(K.change_prefix()),
        )
        return len(resp["Items"])

    old_raw_before = _get(table, pk, K.task_sk(old["public_id"]))
    version_before = old_raw_before["version"]
    change_count_before = _change_count()

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)
    assert summary.stranded_actionable == 1

    old_raw_after = _get(table, pk, K.task_sk(old["public_id"]))
    assert old_raw_after["version"] == version_before
    assert _change_count() == change_count_before
    assert "superseded_by" not in old_raw_after
    assert old_raw_after["status"] == "superseded"


# --------------------------------------------------------------------------- #
# 18. --journal: the pre-image of every finding is recorded BEFORE it is removed
# --------------------------------------------------------------------------- #
def test_journal_records_full_pre_image_of_every_finding(dynamo_app, client, project, tmp_path):
    """The journal is the only recovery record if an --apply dies partway, so it
    must contain the FULL item (not just its key) for every finding, written
    before the delete/clear it precedes."""
    table = dynamo_app._dynamo_table
    seed = _seed_ghosts(client, table)
    journal = tmp_path / "ghosts.jsonl"

    summary = rgr.reconcile(table, apply=True, journal_path=str(journal),
                            log=lambda *a: None)

    lines = [json.loads(ln) for ln in journal.read_text().splitlines() if ln.strip()]
    # One journal line per finding acted on: 2 orphans + 3 dangling + 1 stranded.
    assert len(lines) == 6
    assert (summary.orphan_actionable + summary.dangling_actionable
            + summary.stranded_actionable) == 6

    journalled = {ln["SK"] for ln in lines}
    for sk in seed["orphan_skeys"] + seed["dangling_skeys"]:
        assert sk in journalled, sk
    assert seed["old_task_sk"] in journalled

    # Full pre-image, not just the key: every deleted child carries its type and
    # created_at, and the stranded task carries the superseded_by value removed.
    for ln in lines:
        assert ln["PK"] == seed["pk"]
        assert len(ln) > 2, ln
    stranded_line = next(ln for ln in lines if ln["SK"] == seed["old_task_sk"])
    assert stranded_line["superseded_by"] == seed["new_pubid"]
    assert stranded_line["status"] == "superseded"


def test_journal_is_not_written_in_dry_run(dynamo_app, client, project, tmp_path):
    table = dynamo_app._dynamo_table
    _seed_ghosts(client, table)
    journal = tmp_path / "should-not-exist.jsonl"

    rgr.reconcile(table, apply=False, journal_path=str(journal),
                  log=lambda *a: None)

    assert not journal.exists()


def test_journal_appends_across_runs(dynamo_app, client, project, tmp_path):
    """Opened in append mode: a second run must never truncate the first run's
    recovery record."""
    table = dynamo_app._dynamo_table
    _seed_ghosts(client, table)
    journal = tmp_path / "ghosts.jsonl"

    rgr.reconcile(table, apply=True, journal_path=str(journal), log=lambda *a: None)
    after_first = journal.read_text()
    assert after_first

    # Seed a second, independent ghost and run again.
    z = _make_task(client, "JRN-Z-1")
    _add_note(client, "JRN-Z-1", "second-run orphan")
    table.delete_item(Key={"PK": K.pk(SLUG), "SK": K.task_sk(z["public_id"])})
    rgr.reconcile(table, apply=True, journal_path=str(journal), log=lambda *a: None)

    after_second = journal.read_text()
    assert after_second.startswith(after_first)
    assert len(after_second) > len(after_first)


# --------------------------------------------------------------------------- #
# 19. check_pitr_or_refuse: an --apply precondition, so its refusals matter
# --------------------------------------------------------------------------- #
class _FakePitrTable:
    """Minimal stand-in exposing just what check_pitr_or_refuse touches."""

    def __init__(self, response=None, exc=None):
        self.name = "fake-table"
        outer = self

        class _Client:
            def describe_continuous_backups(self, TableName):
                assert TableName == outer.name
                if exc is not None:
                    raise exc
                return response

        class _Meta:
            client = _Client()

        self.meta = _Meta()


def _pitr(status):
    return {"ContinuousBackupsDescription": {
        "PointInTimeRecoveryDescription": {"PointInTimeRecoveryStatus": status}}}


def test_pitr_enabled_is_not_a_refusal(monkeypatch):
    monkeypatch.delenv("DYNAMODB_ENDPOINT_URL", raising=False)
    assert rgr.check_pitr_or_refuse(_FakePitrTable(_pitr("ENABLED"))) is None


def test_pitr_disabled_refuses(monkeypatch):
    monkeypatch.delenv("DYNAMODB_ENDPOINT_URL", raising=False)
    refusal = rgr.check_pitr_or_refuse(_FakePitrTable(_pitr("DISABLED")))
    assert refusal is not None
    assert "DISABLED" in refusal


def test_pitr_api_error_is_a_refusal_not_a_pass(monkeypatch):
    """A failure to even ASK must never be read as a pass -- that is the
    difference between 'recovery net verified' and 'recovery net unknown'."""
    monkeypatch.delenv("DYNAMODB_ENDPOINT_URL", raising=False)
    exc = ClientError({"Error": {"Code": "AccessDeniedException",
                                 "Message": "not authorized"}},
                      "DescribeContinuousBackups")
    refusal = rgr.check_pitr_or_refuse(_FakePitrTable(exc=exc))
    assert refusal is not None
    assert "could not verify" in refusal


def test_pitr_missing_status_key_refuses(monkeypatch):
    """An empty/malformed description must refuse, not fall through to None."""
    monkeypatch.delenv("DYNAMODB_ENDPOINT_URL", raising=False)
    refusal = rgr.check_pitr_or_refuse(_FakePitrTable({}))
    assert refusal is not None


class _Explodes:
    name = "unused"

    @property
    def meta(self):  # pragma: no cover - must never be reached
        raise AssertionError("PITR must not be probed against a local endpoint")


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000",
    "http://dynamodb-local:8000", "http://ddb.localhost:8000",
])
def test_pitr_skipped_against_a_local_endpoint(monkeypatch, url):
    """DynamoDB Local has no PITR to check, so the skip is what lets the tests
    run at all -- but it must key off the HOST, not merely the variable."""
    monkeypatch.setenv("DYNAMODB_ENDPOINT_URL", url)
    assert rgr.check_pitr_or_refuse(_Explodes()) is None


@pytest.mark.parametrize("url", [
    "https://dynamodb.eu-west-1.amazonaws.com",
    "https://dynamodb.us-east-1.amazonaws.com",
    "https://evil.example.com",
])
def test_pitr_not_skipped_for_a_remote_endpoint(monkeypatch, url):
    """`DYNAMODB_ENDPOINT_URL` being SET is not evidence of a test environment:
    an AWS endpoint URL is perfectly valid and points straight at PRODUCTION.
    If merely setting it skipped the PITR gate, a leftover shell/.env value
    would disable the only interlock in front of irreversible prod deletes."""
    monkeypatch.setenv("DYNAMODB_ENDPOINT_URL", url)
    refusal = rgr.check_pitr_or_refuse(_Explodes())
    assert refusal is not None
    assert "not a local endpoint" in refusal


def test_malformed_endpoint_url_is_a_refusal_not_a_traceback(monkeypatch):
    """A malformed bracketed host raises ``ValueError`` -- from ``urlparse``
    AND, earlier, from ``boto3.resource`` inside ``make_table``. Uncaught either
    escapes as a traceback and exits 1, which the runbook's exit table reads as
    "dry-run found something". Asserted END TO END through ``main()``, not just
    on the helpers, because ``make_table`` runs first and would otherwise mask
    the helper fix."""
    monkeypatch.setenv("DYNAMODB_ENDPOINT_URL", "http://[::1]./")
    assert rgr.is_local_endpoint("http://[::1]./") is False
    refusal = rgr.check_pitr_or_refuse(_Explodes())
    assert refusal is not None
    assert "not a local endpoint" in refusal
    # The whole-program path: a clean exit 2 refusal, never a traceback.
    assert rgr.main([]) == 2


def test_is_local_endpoint_classification():
    assert rgr.is_local_endpoint("http://127.0.0.1:8000")
    assert rgr.is_local_endpoint("http://localhost:8000")
    assert not rgr.is_local_endpoint("https://dynamodb.eu-west-1.amazonaws.com")
    assert not rgr.is_local_endpoint(None)
    assert not rgr.is_local_endpoint("")
    # Not fooled by a hostname that merely CONTAINS a local-looking substring.
    assert not rgr.is_local_endpoint("https://localhost.evil.com")
    assert not rgr.is_local_endpoint("https://127.0.0.1.evil.com")


def test_main_apply_refuses_when_pitr_unverified(dynamo_app, client, project, monkeypatch):
    """End to end: --apply exits 2 and writes NOTHING when PITR is not proven."""
    table = dynamo_app._dynamo_table
    seed = _seed_ghosts(client, table)
    _main_env(monkeypatch, dynamo_app)
    monkeypatch.setattr(rgr, "check_pitr_or_refuse",
                        lambda t: "PointInTimeRecovery is 'DISABLED'")

    assert rgr.main(["--project", SLUG, "--apply"]) == 2

    for sk in seed["orphan_skeys"] + seed["dangling_skeys"]:
        assert _get(table, seed["pk"], sk) is not None, sk
    old_raw = _get(table, seed["pk"], seed["old_task_sk"])
    assert old_raw["superseded_by"] == seed["new_pubid"]


# --------------------------------------------------------------------------- #
# 20. A write phase that dies partway must REPORT, never look successful
# --------------------------------------------------------------------------- #
def test_write_phase_failure_reports_partial_work_and_exits_3(
        dynamo_app, client, project, monkeypatch, capsys, tmp_path):
    """A killed/failed --apply is the case where silence is most dangerous: some
    deletes landed, some did not. It must surface the partial Summary, the
    CAUSE, and its OWN exit code -- 3, distinct from 1 ("dry-run found
    something"), so a repeatedly-aborting --apply inside the documented
    run-until-clean loop cannot masquerade as ordinary progress.

    This also PINS THE JOURNAL ORDERING. The journal is the only recovery
    record for exactly this abort, and its value depends entirely on each line
    being written BEFORE the write it precedes. Asserting the file's contents
    after a clean run cannot detect a reordering -- so here the delete is made
    to explode on call #2, and the journal must then hold TWO lines while only
    ONE delete landed. Moving ``_journal_finding`` after the delete would make
    that 1-and-1 and fail."""
    table = dynamo_app._dynamo_table
    seed = _seed_ghosts(client, table)
    _main_env(monkeypatch, dynamo_app)
    journal = tmp_path / "abort.jsonl"

    calls = {"n": 0}
    real_delete = rgr._delete_child_if_unchanged

    def _explode_on_second(table, pk, sk, created_at):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("simulated mid-write failure")
        return real_delete(table, pk, sk, created_at)

    monkeypatch.setattr(rgr, "_delete_child_if_unchanged", _explode_on_second)

    assert rgr.main(["--project", SLUG, "--apply", "--journal", str(journal)]) == 3

    err = capsys.readouterr().err
    assert "ABORTED AFTER PARTIAL WORK" in err
    # The partial accounting is real: the one delete that DID land is reported,
    # and the denominator travels with it.
    assert "scanned=" in err
    assert "orphan_children: found=2 deleted=1" in err
    # And the CAUSE, so the operator is not left guessing why it stopped.
    assert "ABORTED BECAUSE" in err
    assert "simulated mid-write failure" in err

    # Exactly one orphan removed; everything else untouched and still findable
    # by a re-run (the convergence claim in the module docstring).
    survivors = [sk for sk in seed["orphan_skeys"]
                 if _get(table, seed["pk"], sk) is not None]
    assert len(survivors) == 1
    for sk in seed["dangling_skeys"]:
        assert _get(table, seed["pk"], sk) is not None, sk
    old_raw = _get(table, seed["pk"], seed["old_task_sk"])
    assert old_raw["superseded_by"] == seed["new_pubid"]

    # THE ORDERING PROOF: two journal lines, one completed delete. The item the
    # failed delete was ABOUT to remove is on record, which is the entire point
    # of the journal.
    lines = [json.loads(ln) for ln in journal.read_text().splitlines() if ln.strip()]
    assert len(lines) == 2, lines
    assert calls["n"] == 2
    journalled = {ln["SK"] for ln in lines}
    assert survivors[0] in journalled


def test_rerun_after_aborted_apply_converges(dynamo_app, client, project, monkeypatch):
    """The crash-safety claim: re-running after a partial apply finishes the job
    rather than compounding damage."""
    table = dynamo_app._dynamo_table
    seed = _seed_ghosts(client, table)

    calls = {"n": 0}
    real_delete = rgr._delete_child_if_unchanged

    def _explode_on_second(table, pk, sk, created_at):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("simulated mid-write failure")
        return real_delete(table, pk, sk, created_at)

    monkeypatch.setattr(rgr, "_delete_child_if_unchanged", _explode_on_second)
    with pytest.raises(rgr.ReconcileAborted):
        rgr.reconcile(table, apply=True, log=lambda *a: None)

    # Restore the real delete and re-run: it must reach a fully clean state.
    monkeypatch.setattr(rgr, "_delete_child_if_unchanged", real_delete)
    second = rgr.reconcile(table, apply=True, log=lambda *a: None)
    third = rgr.reconcile(table, apply=False, log=lambda *a: None)

    assert (third.orphan_found, third.dangling_found, third.stranded_found) == (0, 0, 0)
    assert second.orphan_actionable + second.dangling_actionable + second.stranded_actionable > 0
    for sk in seed["orphan_skeys"] + seed["dangling_skeys"]:
        assert _get(table, seed["pk"], sk) is None, sk
    assert "superseded_by" not in _get(table, seed["pk"], seed["old_task_sk"])


# --------------------------------------------------------------------------- #
# 21. A clean dry-run must not invite an --apply that has nothing to do
# --------------------------------------------------------------------------- #
def test_clean_dry_run_says_clean_not_delete_zero(dynamo_app, client, project,
                                                  monkeypatch, capsys):
    _make_task(client, "CLEANMSG-1")
    _main_env(monkeypatch, dynamo_app)

    assert rgr.main(["--project", SLUG]) == 0

    out = capsys.readouterr().out
    assert "CLEAN: nothing actionable" in out
    assert "Re-run with --apply" not in out
    # The denominator is still reported -- "clean" is only trustworthy next to it.
    assert "scanned=" in out and "live_tasks=" in out


# --------------------------------------------------------------------------- #
# 22. A base item that is PRESENT but malformed is LIVE, not dead
# --------------------------------------------------------------------------- #
def test_malformed_but_present_base_is_live_and_its_children_survive(
        dynamo_app, client, project):
    """The one failure mode that is NOT a subset of the pre-existing damage.

    If liveness required ``type == "task"``, a base item present but missing
    that attribute (hand repair, partial migration, out-of-band restore) would
    read as DEAD and every note/commit/relation of a genuinely live task would
    be deleted -- unrecoverably, and counted as success."""
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    t = _make_task(client, "MALF-1")
    _add_note(client, "MALF-1", "a real note")
    _add_commit(client, "MALF-1", "abcdef0123")
    children_before = {i["SK"]: i for i in _children_under(table, pk, t["public_id"])}
    assert len(children_before) == 3  # base + note + commit

    # Strip the attributes that identify it as a task; the ITEM still exists.
    table.update_item(
        Key={"PK": pk, "SK": K.task_sk(t["public_id"])},
        UpdateExpression="REMOVE #t, public_id",
        ExpressionAttributeNames={"#t": "type"},
    )

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    # Nothing deleted, and the malformed base is REPORTED rather than silently
    # treated as either healthy or dead.
    assert summary.orphan_found == 0
    assert summary.orphan_actionable == 0
    assert summary.malformed_base >= 1
    children_after = {i["SK"]: i for i in _children_under(table, pk, t["public_id"])}
    assert set(children_after) == set(children_before)


def test_malformed_base_does_not_strand_a_neighbours_relation(
        dynamo_app, client, project):
    """The blast radius extends past the malformed task's own prefix: a
    neighbour's edge points AT it, so misjudging it dead would delete a healthy
    neighbour's relation too (shape 2)."""
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    a = _make_task(client, "MALF-A-1")
    b = _make_task(client, "MALF-B-1")
    _add_relation(client, "MALF-A-1", "MALF-B-1", "blocks")
    fwd_sk = K.relation_sk(a["public_id"], "blocks", b["public_id"])
    mirror_sk = K.relation_in_sk(b["public_id"], "blocks", a["public_id"])

    table.update_item(
        Key={"PK": pk, "SK": K.task_sk(b["public_id"])},
        UpdateExpression="REMOVE #t, public_id",
        ExpressionAttributeNames={"#t": "type"},
    )

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.dangling_found == 0
    assert _get(table, pk, fwd_sk) is not None
    assert _get(table, pk, mirror_sk) is not None


def test_marker_containing_pubid_base_is_live_and_the_loop_converges(
        dynamo_app, client, project, monkeypatch):
    """The residual of the presence-based-liveness fix.

    A LIVE task whose ``public_id`` itself contains a marker segment
    (``a#REL#b``) cannot be recognised as a base from its SK alone, so without
    the attribute branch in ``live_task_index`` it is absent from the index.
    Its children then classify as findings that the pre-write re-read always
    refuses: no data loss, but the documented run-until-clean loop never
    converges -- dry-run exits 1 forever while ``--apply`` exits 0 having done
    nothing. Reachable because ``public_id`` is unvalidated on the import path.
    """
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)
    weird = "a#REL#b"

    table.put_item(Item={"PK": pk, "SK": K.task_sk(weird), "type": "task",
                         "public_id": weird, "status": "todo", "version": 1,
                         "created_at": "2026-01-01T00:00:00.000Z"})
    # A child of the weird-pubid task, and a healthy neighbour's edge to it.
    child_sk = K.task_note_sk(weird, "2026-01-01T00:00:00.000Z", "u1")
    table.put_item(Item={"PK": pk, "SK": child_sk, "type": "task_note",
                         "body": "hi", "created_at": "2026-01-01T00:00:00.000Z"})
    n = _make_task(client, "R11-N-1")
    edge_sk = K.relation_sk(n["public_id"], "blocks", weird)
    table.put_item(Item={"PK": pk, "SK": edge_sk, "type": "relation",
                         "kind": "blocks", "src": n["public_id"], "dst": weird,
                         "created_at": "2026-01-01T00:00:00.000Z"})

    summary = rgr.reconcile(table, apply=False, log=lambda *a: None)

    # The live task is recognised, so neither its child nor the neighbour's
    # edge is ever classified as a ghost.
    assert summary.orphan_found == 0
    assert summary.dangling_found == 0
    assert summary.actionable_remaining == 0

    _main_env(monkeypatch, dynamo_app)
    assert rgr.main(["--project", SLUG]) == 0  # loop terminates

    assert _get(table, pk, child_sk) is not None
    assert _get(table, pk, edge_sk) is not None


def test_apply_that_acts_on_nothing_exits_nonzero(dynamo_app, client, project,
                                                  monkeypatch):
    """General backstop: if classification finds N but every pre-write re-read
    refuses them, --apply must NOT report success, or the documented
    `until --dry-run; do --apply || break; done` loop spins forever."""
    table = dynamo_app._dynamo_table
    _seed_ghosts(client, table)
    _main_env(monkeypatch, dynamo_app)

    # Every candidate looks live at re-read time -> everything is refused.
    monkeypatch.setattr(rgr, "_task_is_live", lambda table, pk, pubid: True)

    assert rgr.main(["--project", SLUG, "--apply"]) == 1


def test_base_pubid_from_sk_distinguishes_base_from_child():
    assert rgr.base_pubid_from_sk(K.task_sk("p1")) == "p1"
    assert rgr.base_pubid_from_sk(K.task_note_sk("p1", "t", "u")) is None
    assert rgr.base_pubid_from_sk(K.commit_sk("p1", "sha")) is None
    assert rgr.base_pubid_from_sk(K.relation_sk("p1", "blocks", "p2")) is None
    assert rgr.base_pubid_from_sk(K.relation_in_sk("p1", "blocks", "p2")) is None
    assert rgr.base_pubid_from_sk("LOCK#x") is None
    assert rgr.base_pubid_from_sk("TASK#") is None
    # A pubid CONTAINING a marker segment is unrepresentable in the SK-shape
    # parse -- this returns None even though the SK really is a base key. That
    # is exactly why live_task_index ALSO indexes the public_id attribute, and
    # why the pre-write re-read, not this parser, is the authority.
    assert rgr.base_pubid_from_sk(K.task_sk("a#REL#b")) is None
    assert rgr.base_pubid_from_sk(K.task_sk("NOTE")) is None
    assert rgr.live_task_index([
        {"PK": "P#p", "SK": K.task_sk("a#REL#b"), "type": "task",
         "public_id": "a#REL#b"},
    ]) == {"P#p": {"a#REL#b"}}
    # SK and public_id DISAGREE -- both must count as live. The runtime files a
    # task's children under its public_id ATTRIBUTE (dynamo.py add_relation /
    # note query), so under a preference (elif) rather than a union the pubid-y
    # children would classify as orphans AND the pre-write re-read of TASK#y
    # would genuinely find nothing -- the one index gap with no backstop.
    assert rgr.live_task_index([
        {"PK": "P#p", "SK": K.task_sk("x"), "type": "task", "public_id": "y"},
    ]) == {"P#p": {"x", "y"}}
    # ...and the malformed-base case is still caught by the SK branch alone.
    assert rgr.live_task_index([
        {"PK": "P#p", "SK": K.task_sk("plain-1")},
    ]) == {"P#p": {"plain-1"}}


# --------------------------------------------------------------------------- #
# 23. Convergence: an item with no CAS anchor must not spin the run-until-clean
#     loop forever
# --------------------------------------------------------------------------- #
def test_no_cas_anchor_finding_is_tallied_separately_and_converges(
        dynamo_app, client, project, monkeypatch):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    # An orphan child with NO created_at: it can never be CAS-deleted, so no
    # run can ever act on it.
    table.put_item(Item={"PK": pk, "SK": K.task_note_sk("gone-1", "2026-01-01T00:00:00.000Z", "u1"),
                         "type": "task_note", "body": "no anchor"})

    dry = rgr.reconcile(table, apply=False, log=lambda *a: None)
    assert dry.orphan_found == 1
    assert dry.skipped_no_cas_anchor == 1
    assert dry.orphan_actionable == 0
    # It is honestly counted as FOUND, but excluded from what a further --apply
    # could achieve -- otherwise the documented loop never terminates.
    assert dry.actionable_remaining == 0

    applied = rgr.reconcile(table, apply=True, log=lambda *a: None)
    assert applied.skipped_no_cas_anchor == 1
    assert applied.orphan_actionable == 0

    _main_env(monkeypatch, dynamo_app)
    # Exit 0 => `until ... --dry-run; do ... --apply; done` terminates.
    assert rgr.main(["--project", SLUG]) == 0


# --------------------------------------------------------------------------- #
# 24. A relation item with no dst/src is tallied, never silently invisible
# --------------------------------------------------------------------------- #
def test_relation_without_ref_is_tallied_and_left_alone(dynamo_app, client, project):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    t = _make_task(client, "NOREF-1")
    sk = K.relation_sk(t["public_id"], "blocks", "whatever")
    table.put_item(Item={"PK": pk, "SK": sk, "type": "relation", "kind": "blocks",
                         "created_at": "2026-01-01T00:00:00.000Z"})  # no dst

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.unclassified_relations >= 1
    assert summary.dangling_found == 0
    assert _get(table, pk, sk) is not None


# --------------------------------------------------------------------------- #
# 25. An unwritable --journal is a refusal (exit 2), not a phantom partial run
# --------------------------------------------------------------------------- #
def test_unwritable_journal_refuses_before_any_write(dynamo_app, client, project,
                                                     monkeypatch, tmp_path):
    table = dynamo_app._dynamo_table
    seed = _seed_ghosts(client, table)
    _main_env(monkeypatch, dynamo_app)

    bad = tmp_path / "no-such-dir" / "journal.jsonl"
    assert rgr.main(["--project", SLUG, "--apply", "--journal", str(bad)]) == 2

    # Exit 2 is a REFUSAL: nothing was written, so the operator must not be
    # sent hunting for partial work.
    for sk in seed["orphan_skeys"] + seed["dangling_skeys"]:
        assert _get(table, seed["pk"], sk) is not None, sk
    old_raw = _get(table, seed["pk"], seed["old_task_sk"])
    assert old_raw["superseded_by"] == seed["new_pubid"]


def test_journal_is_created_private(dynamo_app, client, project, tmp_path):
    """It holds full item pre-images (note bodies, titles, shas), so it must not
    be world-readable."""
    table = dynamo_app._dynamo_table
    _seed_ghosts(client, table)
    journal = tmp_path / "ghosts.jsonl"

    rgr.reconcile(table, apply=True, journal_path=str(journal), log=lambda *a: None)

    assert oct(journal.stat().st_mode & 0o777) == "0o600"


# --------------------------------------------------------------------------- #
# 26. A failed shape-3 clear is accounted for, not silently dropped
# --------------------------------------------------------------------------- #
def test_failed_stranded_clear_is_tallied(dynamo_app, client, project, monkeypatch):
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)

    old = _make_task(client, "TALLY-OLD-1")
    another = _make_task(client, "TALLY-ANOTHER-1")
    new = _make_task(client, "TALLY-NEW-1")
    _add_relation(client, "TALLY-NEW-1", "TALLY-OLD-1", "supersedes")
    fwd_sk = K.relation_sk(new["public_id"], "supersedes", old["public_id"])
    table.delete_item(Key={"PK": pk, "SK": K.task_sk(new["public_id"])})
    table.delete_item(Key={"PK": pk, "SK": fwd_sk})

    stale_items = list(rgr.scan_all_items(table))
    table.update_item(
        Key={"PK": pk, "SK": K.task_sk(old["public_id"])},
        UpdateExpression="SET superseded_by = :v",
        ExpressionAttributeValues={":v": another["public_id"]},
    )
    monkeypatch.setattr(rgr, "scan_all_items", lambda t, project=None: iter(stale_items))

    summary = rgr.reconcile(table, apply=True, log=lambda *a: None)

    assert summary.stranded_found == 1
    assert summary.stranded_actionable == 0
    # The gap between found and cleared must be explained by a counter, not
    # left for the operator to grep the log for.
    assert summary.skipped_changed_since_scan >= 1


# --------------------------------------------------------------------------- #
# 8. Cross-backend: Postgres cannot have this damage at all (assert, don't assume)
# --------------------------------------------------------------------------- #
def test_delete_via_fixed_api_leaves_no_dangling_relation_or_superseded_by(client, project):
    """Runs on BOTH backends (not dynamo-gated). Deletes go through the real,
    FIXED ``client.delete`` (never a raw pre-fix simulation).

    MECHANISM, stated accurately: on DynamoDB this passes because of the
    shipped ``delete_task`` fix. On Postgres it passes because
    ``PostgresBackend.delete_task`` calls ``db.session.delete(task)`` and
    ``Task`` maps ``cascade="all, delete-orphan"`` WITHOUT
    ``passive_deletes=True`` (``app/models.py:273-293``) -- so SQLAlchemy loads
    the children and issues explicit DELETEs, and the DDL ``ondelete="CASCADE"``
    never actually fires on this path. The one place the DDL referential action
    IS exercised is ``superseded_by_task_id`` (``app/models.py:254-256``), which
    has no mapped relationship, so the database's SET NULL really does run.
    ``test_postgres_ddl_referential_actions`` pins the DDL separately."""
    _make_task(client, "PGN-1")
    _make_task(client, "PGZ-1")
    _add_relation(client, "PGN-1", "PGZ-1", "blocks")
    # Shape-1 material: children of the task that gets deleted.
    _add_note(client, "PGZ-1", "a note that must not survive its task")
    _add_commit(client, "PGZ-1", "feedface01")

    _make_task(client, "PGOLD-1")
    _make_task(client, "PGNEW-1")
    _add_relation(client, "PGNEW-1", "PGOLD-1", "supersedes")
    old_before = client.get(f"{BASE}/PGOLD-1").get_json()
    assert old_before["status"] == "superseded"

    assert client.delete(f"{BASE}/PGZ-1").status_code == 204
    assert client.delete(f"{BASE}/PGNEW-1").status_code == 204

    assert _relations(client, "PGN-1") == []

    old_after = client.get(f"{BASE}/PGOLD-1").get_json()
    assert old_after["status"] == "superseded"

    if client.application._backend == "postgres":
        from app.extensions import db
        from app.models import CommitRef, Task, TaskNote, TaskRelation

        with client.application.app_context():
            # Scoped, not global: assert no relation row has a MISSING
            # endpoint. `remaining == []` was trivially satisfiable and would
            # have passed even if relations were never created.
            task_ids = set(db.session.execute(sa.select(Task.id)).scalars().all())
            rels = db.session.execute(sa.select(TaskRelation)).scalars().all()
            dangling = [r for r in rels
                        if r.src_task_id not in task_ids
                        or r.dst_task_id not in task_ids]
            assert dangling == []

            # Shape 1 on Postgres: the deleted task's own children are gone.
            live_task_ids = task_ids
            orphan_notes = [n for n in db.session.execute(sa.select(TaskNote)).scalars().all()
                            if n.task_id is not None and n.task_id not in live_task_ids]
            assert orphan_notes == []
            orphan_commits = [c for c in db.session.execute(sa.select(CommitRef)).scalars().all()
                              if c.task_id is not None and c.task_id not in live_task_ids]
            assert orphan_commits == []

            old_row = db.session.execute(
                sa.select(Task).where(Task.key == "PGOLD-1")
            ).scalar_one()
            assert old_row.superseded_by_task_id is None
            assert old_row.status.value == "superseded"


@pytest.mark.postgres_only
def test_postgres_ddl_referential_actions(client, project):
    """Pin the DDL itself, not just the ORM cascade that currently masks it.

    The behavioural test above would still pass if someone dropped every
    ``ondelete=`` clause, because SQLAlchemy's ``cascade="all, delete-orphan"``
    deletes the children first. These constraints are the structural backstop
    for anything that writes to the database WITHOUT going through the ORM --
    which is exactly the situation this reconciler exists to clean up after.

    SCOPE, stated honestly: ``tests/conftest.py`` builds the test schema with
    ``db.create_all()``, so this pins what ``app/models.py`` EMITS, not the
    Alembic-migrated schema production runs. It therefore catches "someone
    dropped an ``ondelete=``", which is its purpose; it would NOT catch a
    models-vs-migration divergence."""
    from app.extensions import db

    with client.application.app_context():
        rows = db.session.execute(sa.text("""
            SELECT tc.table_name, kcu.column_name, rc.delete_rule
              FROM information_schema.referential_constraints rc
              JOIN information_schema.table_constraints tc
                ON tc.constraint_name = rc.constraint_name
               AND tc.constraint_schema = rc.constraint_schema
              JOIN information_schema.key_column_usage kcu
                ON kcu.constraint_name = rc.constraint_name
               AND kcu.constraint_schema = rc.constraint_schema
             WHERE tc.table_name IN ('task_relations', 'tasks', 'task_notes', 'commit_refs')
        """)).all()
        actions = {(t, c): r for t, c, r in rows}

        # Both relation endpoints cascade: no relation row can outlive a task.
        assert actions.get(("task_relations", "src_task_id")) == "CASCADE"
        assert actions.get(("task_relations", "dst_task_id")) == "CASCADE"
        # The settled decision: the pointer is nulled, and nothing touches
        # status. This is the Postgres behaviour the DynamoDB shape-3 clear
        # deliberately mirrors.
        assert actions.get(("tasks", "superseded_by_task_id")) == "SET NULL"
