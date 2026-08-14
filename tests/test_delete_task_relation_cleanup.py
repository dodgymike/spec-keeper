"""Cross-backend proof that deleting a task cleans up EVERY relation edge that
touches it, not just the ones filed under its own key prefix.

Relations are stored as a PAIR on the DynamoDB backend: a forward edge under
the SOURCE task's prefix (``TASK#<src>#REL#<kind>#<dst>``) and a mirror under
the DESTINATION task's prefix (``TASK#<dst>#RELIN#<kind>#<src>``) — see
``app/storage/keys.py`` and ``add_relation`` in ``app/storage/dynamo.py``.
``delete_task`` only sweeps items under the DELETED task's own prefix, so the
counterpart filed under the neighbour survives the delete and a stale edge
leaks into ``GET /tasks/<neighbour>/relations`` forever. Postgres cascades via
an FK (``ondelete=CASCADE`` on both ``TaskRelation`` sides) and never leaks.

Also: for ``supersedes``, ``add_relation`` writes ``superseded_by`` onto the
DESTINATION task's own base item. That item lives entirely under its own
prefix (never the deleted source's), so no sweep of any width would catch it —
deleting the superseding task must actively clear it. Postgres's equivalent
column is ``ondelete="SET NULL"``. ``superseded_by`` is not exposed in
``TaskDTO`` on either backend, so it can only be asserted on the raw DynamoDB
item (see ``tests/test_backfill_relation_mirrors.py`` for the same pattern).

These tests pin the fixed behaviour on BOTH backends: deleting a task must
never leave a stale relation edge on a neighbour, must never touch an edge
that does not name the deleted task (no over-deletion), must clear a
neighbour's ``superseded_by`` only when it still names the task being
deleted (never a later superseder), and must clean up correctly even when
the child set to delete crosses the ``BatchWriteItem`` 25-item cap.
"""
from __future__ import annotations

import pytest
from boto3.dynamodb.conditions import Key

from app.storage import keys as K

BASE = "/api/v1/projects/demo/tasks"


def _make_task(client, key="T-1", **kw):
    body = {"title": "do a thing", "key": key, **kw}
    resp = client.post(BASE, json=body)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def _add_relation(client, src_key, dst_key, kind):
    resp = client.post(f"{BASE}/{src_key}/relations",
                       json={"target": dst_key, "kind": kind})
    assert resp.status_code == 201, resp.get_json()


def _relations(client, ident):
    resp = client.get(f"{BASE}/{ident}/relations")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def test_delete_source_leaves_no_stale_incoming_edge_on_neighbour(client, project):
    """A -> N (forward edge filed under A). Deleting A must not leave a stale
    incoming edge dangling under N."""
    _make_task(client, key="A-1")
    _make_task(client, key="N-1")
    _add_relation(client, "A-1", "N-1", "blocks")

    resp = client.delete(f"{BASE}/A-1")
    assert resp.status_code == 204

    assert _relations(client, "N-1") == []


def test_delete_target_leaves_no_stale_outgoing_edge_on_neighbour(client, project):
    """N -> A (forward edge filed under N, mirror filed under A). Deleting A
    (the destination) must not leave the forward edge on N pointing at a
    task that no longer exists."""
    _make_task(client, key="N-2")
    _make_task(client, key="A-2")
    _add_relation(client, "N-2", "A-2", "blocks")

    resp = client.delete(f"{BASE}/A-2")
    assert resp.status_code == 204

    assert _relations(client, "N-2") == []


def test_delete_superseding_task_clears_and_does_not_strand_old(client, project):
    """NEW supersedes OLD flips OLD to status=superseded and points
    superseded_by at NEW. Deleting NEW must not leave OLD with a stale
    relation entry OR a dead-end superseded_by, and there must still be a
    route back (a plain status transition) — a regression guard against
    stranding OLD permanently in `superseded`."""
    _make_task(client, key="OLD-1")
    _make_task(client, key="NEW-1")
    _add_relation(client, "NEW-1", "OLD-1", "supersedes")

    old_before = client.get(f"{BASE}/OLD-1").get_json()
    assert old_before["status"] == "superseded"

    resp = client.delete(f"{BASE}/NEW-1")
    assert resp.status_code == 204

    assert _relations(client, "OLD-1") == []

    old_after = client.get(f"{BASE}/OLD-1")
    assert old_after.status_code == 200
    # Deleting the superseder must NOT resurrect OLD: Postgres's
    # ondelete="SET NULL" (app/models.py:254-256) clears the pointer WITHOUT
    # touching status, and the DynamoDB clear must match exactly. Only an
    # explicit status transition (the POST below) may move OLD off
    # `superseded` -- a delete alone must never do it.
    assert old_after.get_json()["status"] == "superseded"

    reset = client.post(f"{BASE}/OLD-1/status", json={"status": "todo"})
    assert reset.status_code == 200
    assert reset.get_json()["status"] == "todo"

    reread = client.get(f"{BASE}/OLD-1")
    assert reread.get_json()["status"] == "todo"


def test_delete_superseding_task_clears_raw_superseded_by(client, project):
    """DynamoDB-only: the raw base item for OLD must not still carry
    ``superseded_by`` pointing at NEW's (now-deleted) public_id.
    ``superseded_by`` is not on TaskDTO, so Postgres has no equivalent
    surface to assert on here (its FK is ``ondelete=SET NULL`` and is proven
    indirectly by the ORM/DTO already being consistent)."""
    if client.application._backend != "dynamodb":
        pytest.skip("superseded_by is a raw DynamoDB item field, not on TaskDTO.")

    old = _make_task(client, key="OLD-2")
    new = _make_task(client, key="NEW-2")
    _add_relation(client, "NEW-2", "OLD-2", "supersedes")

    table = client.application._dynamo_table
    slug = "demo"
    raw_before = table.get_item(
        Key={"PK": K.pk(slug), "SK": K.task_sk(old["public_id"])}
    ).get("Item")
    assert raw_before["superseded_by"] == new["public_id"]

    resp = client.delete(f"{BASE}/NEW-2")
    assert resp.status_code == 204

    raw_after = table.get_item(
        Key={"PK": K.pk(slug), "SK": K.task_sk(old["public_id"])}
    ).get("Item")
    assert raw_after is not None
    assert raw_after.get("superseded_by") is None


def test_delete_task_still_sweeps_own_notes_and_commits(client, project):
    """No-regression guard: an ordinary child collection (notes, commits)
    filed under the DELETED task's own prefix must still be swept -- the fix
    for the cross-task leak must not weaken the existing same-prefix sweep."""
    task = _make_task(client, key="D-1")
    note = client.post(f"{BASE}/D-1/notes", json={"body": "a note"})
    assert note.status_code == 201, note.get_json()
    commit = client.post(f"{BASE}/D-1/commits", json={"sha": "deadbeef"})
    assert commit.status_code == 201, commit.get_json()

    resp = client.delete(f"{BASE}/D-1")
    assert resp.status_code == 204

    if client.application._backend == "dynamodb":
        table = client.application._dynamo_table
        rows = table.query(
            KeyConditionExpression=Key("PK").eq(K.pk("demo"))
            & Key("SK").begins_with(K.task_prefix(task["public_id"])),
        )["Items"]
        assert rows == []
    else:
        assert client.get(f"{BASE}/D-1").status_code == 404


def test_delete_does_not_over_delete_an_unrelated_neighbours_edge(client, project):
    """Over-deletion guard: every OTHER test in this file asserts a neighbour's
    relation list is `[]`, so a computed counterpart key that was too BROAD
    (matching more than the exact edge that names the deleted task) would
    delete a neighbour's UNRELATED edge and every other test would still
    pass. The failure mode is asymmetric -- too-narrow fails loudly (a stale
    edge lingers), too-broad destroys data silently (an edge nobody asked to
    remove vanishes). A -> N and M -> N both `blocks`; deleting A must clear
    ONLY A's edge, leaving M's edge on N completely intact."""
    _make_task(client, key="A-3")
    _make_task(client, key="M-3")
    _make_task(client, key="N-3")
    _add_relation(client, "A-3", "N-3", "blocks")
    _add_relation(client, "M-3", "N-3", "blocks")

    resp = client.delete(f"{BASE}/A-3")
    assert resp.status_code == 204

    remaining = _relations(client, "N-3")
    assert len(remaining) == 1
    assert remaining[0]["direction"] == "incoming"
    assert remaining[0]["kind"] == "blocks"
    assert remaining[0]["task"] == "M-3"


def test_delete_leaves_a_re_superseded_neighbours_pointer_alone(client, project):
    """DynamoDB-only: the negative direction of the `#sb = :by` condition in
    `_clear_stranded_superseded_by`. OLD is superseded first by NEW1, then
    re-superseded by NEW2 (so the raw item's `superseded_by` now names NEW2,
    not NEW1). Deleting NEW1 must NOT clear a pointer that no longer names
    it -- this mirrors Postgres, where the FK `SET NULL` fires on NEW1's own
    row and never touches OLD's row once it points at NEW2 instead."""
    if client.application._backend != "dynamodb":
        pytest.skip("superseded_by is a raw DynamoDB item field, not on TaskDTO.")

    old = _make_task(client, key="OLD-3")
    new1 = _make_task(client, key="NEW1-3")
    new2 = _make_task(client, key="NEW2-3")
    _add_relation(client, "NEW1-3", "OLD-3", "supersedes")
    _add_relation(client, "NEW2-3", "OLD-3", "supersedes")

    table = client.application._dynamo_table
    slug = "demo"
    raw_mid = table.get_item(
        Key={"PK": K.pk(slug), "SK": K.task_sk(old["public_id"])}
    ).get("Item")
    assert raw_mid["superseded_by"] == new2["public_id"]

    resp = client.delete(f"{BASE}/NEW1-3")
    assert resp.status_code == 204

    raw_after = table.get_item(
        Key={"PK": K.pk(slug), "SK": K.task_sk(old["public_id"])}
    ).get("Item")
    assert raw_after is not None
    assert raw_after["superseded_by"] == new2["public_id"]


def test_delete_task_with_children_crossing_batch_write_boundary(client, project):
    """BatchWriteItem caps at 25 items per request, so the delete set has to
    be chunked. Prove a task with enough same-prefix children to cross that
    boundary on its own (30 notes) still deletes cleanly, with nothing left
    behind under its prefix.

    Scope, stated honestly: this pins the CHUNKING only. It creates no
    relations, so it does not exercise the counterpart-mirror path that can
    double the delete set -- ``batch_writer`` chunks the same way either way,
    and the counterpart logic is covered by the tests above."""
    task = _make_task(client, key="BATCH-1")
    for i in range(30):
        note = client.post(f"{BASE}/BATCH-1/notes", json={"body": f"note {i}"})
        assert note.status_code == 201, note.get_json()

    resp = client.delete(f"{BASE}/BATCH-1")
    assert resp.status_code == 204

    if client.application._backend == "dynamodb":
        table = client.application._dynamo_table
        rows = table.query(
            KeyConditionExpression=Key("PK").eq(K.pk("demo"))
            & Key("SK").begins_with(K.task_prefix(task["public_id"])),
        )["Items"]
        assert rows == []
    else:
        assert client.get(f"{BASE}/BATCH-1").status_code == 404
