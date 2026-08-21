"""Tests for ``DELETE /projects/{slug}/tasks/{ident}/relations`` (task 449f677d,
P1): removing a single relation edge, previously impossible (405 Method Not
Allowed on the collection route).

Runs cross-backend via the parametrised ``app``/``client``/``project`` fixtures
(SLS-8 parity is a hard rule for storage-layer changes). Two invariants that
were previously suspected (and then confirmed fixed) as parity divergences
are pinned explicitly below, per-backend, rather than assumed identical.
"""
from __future__ import annotations

import pytest
import sqlalchemy as sa

from app.storage import keys as K

SLUG = "demo"
BASE = f"/api/v1/projects/{SLUG}/tasks"


def _raw_superseded_by(app, public_id: str):
    """Read the ``superseded_by`` pointer straight off storage, bypassing the
    HTTP API (``TaskOut`` deliberately does not expose this field on either
    backend -- see app/storage/dynamo.py:974)."""
    if app._backend == "postgres":
        from app.extensions import db
        from app.models import Task

        with app.app_context():
            task = db.session.execute(
                sa.select(Task).where(Task.public_id == public_id)
            ).scalar_one()
            if task.superseded_by_task_id is None:
                return None
            src = db.session.get(Task, task.superseded_by_task_id)
            return src.public_id if src else None
    else:
        item = app._dynamo_table.get_item(
            Key={"PK": K.pk(SLUG), "SK": K.task_sk(public_id)}
        ).get("Item")
        return (item or {}).get("superseded_by")


def _mk_task(client, key, **kw):
    body = {"title": key, "key": key, **kw}
    r = client.post(BASE, json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _add_relation(client, src, target, kind):
    r = client.post(f"{BASE}/{src}/relations", json={"target": target, "kind": kind})
    assert r.status_code == 201, r.get_json()
    return r


def _delete_relation(client, src, target, kind):
    return client.delete(
        f"{BASE}/{src}/relations", query_string={"target": target, "kind": kind}
    )


def _outgoing(client, ident):
    return [r for r in client.get(f"{BASE}/{ident}/relations").get_json()
            if r["direction"] == "outgoing"]


def _incoming(client, ident):
    return [r for r in client.get(f"{BASE}/{ident}/relations").get_json()
            if r["direction"] == "incoming"]


# --------------------------------------------------------------------------- #
# 1. happy path — both ends of the mirrored edge are gone
# --------------------------------------------------------------------------- #
def test_delete_relation_removes_edge_from_both_endpoints(client, project):
    _mk_task(client, "SRC-1")
    _mk_task(client, "DST-1")
    _add_relation(client, "SRC-1", "DST-1", "blocks")

    resp = _delete_relation(client, "SRC-1", "DST-1", "blocks")
    assert resp.status_code == 204
    assert resp.data == b""

    # Gone from the source's OUTGOING list...
    assert _outgoing(client, "SRC-1") == []
    # ...AND from the target's INCOMING list. This is the important half: on
    # DynamoDB the edge is two mirrored items (REL + RELIN); deleting only one
    # direction recreates the ghost-edge class fixed by P0 a476c215.
    assert _incoming(client, "DST-1") == []


# --------------------------------------------------------------------------- #
# 2. idempotency — retried delete never 500s
# --------------------------------------------------------------------------- #
def test_delete_relation_is_idempotent(client, project):
    _mk_task(client, "SRC-2")
    _mk_task(client, "DST-2")
    _add_relation(client, "SRC-2", "DST-2", "blocks")

    first = _delete_relation(client, "SRC-2", "DST-2", "blocks")
    assert first.status_code == 204

    second = _delete_relation(client, "SRC-2", "DST-2", "blocks")
    assert second.status_code == 204


# --------------------------------------------------------------------------- #
# 3. precision — no fuzzy matching on kind or on a prefix of the target ident
# --------------------------------------------------------------------------- #
def test_delete_relation_only_removes_matching_kind(client, project):
    """A-blocks-B and A-relates-B coexist; deleting kind=blocks must leave the
    relates edge fully intact."""
    _mk_task(client, "SRC-3")
    _mk_task(client, "DST-3")
    _add_relation(client, "SRC-3", "DST-3", "blocks")
    _add_relation(client, "SRC-3", "DST-3", "relates")

    resp = _delete_relation(client, "SRC-3", "DST-3", "blocks")
    assert resp.status_code == 204

    remaining = _outgoing(client, "SRC-3")
    assert len(remaining) == 1
    assert remaining[0]["kind"] == "relates"
    assert remaining[0]["task"] == "DST-3"


def test_delete_relation_target_prefix_does_not_match(client, project):
    """DST-4 is a literal string-prefix of DST-40's key. Deleting the edge to
    DST-4 must not touch the (unrelated) edge to DST-40."""
    _mk_task(client, "SRC-4")
    _mk_task(client, "DST-4")
    _mk_task(client, "DST-40")
    _add_relation(client, "SRC-4", "DST-4", "blocks")
    _add_relation(client, "SRC-4", "DST-40", "blocks")

    resp = _delete_relation(client, "SRC-4", "DST-4", "blocks")
    assert resp.status_code == 204

    remaining = _outgoing(client, "SRC-4")
    assert len(remaining) == 1
    assert remaining[0]["task"] == "DST-40"
    # And the DST-40 edge is still visible from its own incoming side.
    assert len(_incoming(client, "DST-40")) == 1
    assert _incoming(client, "DST-4") == []


# --------------------------------------------------------------------------- #
# 4. 404 when either endpoint task does not resolve
# --------------------------------------------------------------------------- #
def test_delete_relation_404_unknown_source(client, project):
    _mk_task(client, "DST-5")
    resp = _delete_relation(client, "NOPE-5", "DST-5", "blocks")
    assert resp.status_code == 404


def test_delete_relation_404_unknown_target(client, project):
    _mk_task(client, "SRC-6")
    resp = _delete_relation(client, "SRC-6", "NOPE-6", "blocks")
    assert resp.status_code == 404


# --------------------------------------------------------------------------- #
# 5. 422 on an invalid kind
# --------------------------------------------------------------------------- #
def test_delete_relation_422_invalid_kind(client, project):
    _mk_task(client, "SRC-7")
    _mk_task(client, "DST-7")
    resp = _delete_relation(client, "SRC-7", "DST-7", "not-a-real-kind")
    assert resp.status_code == 422


def test_delete_relation_422_missing_query_params(client, project):
    _mk_task(client, "SRC-8")
    resp = client.delete(f"{BASE}/SRC-8/relations")
    assert resp.status_code == 422


# --------------------------------------------------------------------------- #
# 6. supersedes: superseded_by is cleared, status stays 'superseded'
# --------------------------------------------------------------------------- #
def test_delete_supersedes_clears_pointer_but_keeps_status(client, project, app):
    old = _mk_task(client, "OLD-9")
    new = _mk_task(client, "NEW-9")
    _add_relation(client, "NEW-9", "OLD-9", "supersedes")

    old_before = client.get(f"{BASE}/OLD-9").get_json()
    assert old_before["status"] == "superseded"
    assert _raw_superseded_by(app, old["public_id"]) == new["public_id"]

    resp = _delete_relation(client, "NEW-9", "OLD-9", "supersedes")
    assert resp.status_code == 204

    old_after = client.get(f"{BASE}/OLD-9").get_json()
    # Deliberate: status must NOT revert to todo.
    assert old_after["status"] == "superseded"
    assert _raw_superseded_by(app, old["public_id"]) is None


# --------------------------------------------------------------------------- #
# 7. authorization is covered separately in tests/test_auth.py (write perm)
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 8. stranded-pointer repair -- the relation row(s) are gone OUT OF BAND but
#    superseded_by still names the source. This is the entire justification
#    for clearing the pointer whenever it names src, REGARDLESS of whether a
#    relation row was actually found and deleted -- and it shipped with ZERO
#    coverage on either backend.
# --------------------------------------------------------------------------- #
def test_delete_relation_repairs_stranded_pointer_postgres(client, project, app):
    if app._backend != "postgres":
        pytest.skip("this variant seeds the stranded state via a raw Postgres DELETE.")
    old = _mk_task(client, "OLD-12")
    new = _mk_task(client, "NEW-12")
    _add_relation(client, "NEW-12", "OLD-12", "supersedes")
    assert _raw_superseded_by(app, old["public_id"]) == new["public_id"]

    # Out-of-band: the relation row vanishes without the pointer being
    # cleared -- exactly the ghost state P0 a476c215 / reconciler 2a2875ad
    # produce. Scoped to the (new, old) pair under test -- an unscoped
    # `DELETE FROM task_relations` would wipe every relation row in this
    # session-scoped database, silently corrupting any relation left by an
    # earlier test in the same run (reliability-reviewer N4).
    with app.app_context():
        from app.extensions import db
        from app.models import Task, TaskRelation
        src_row = db.session.execute(
            sa.select(Task).where(Task.public_id == new["public_id"])
        ).scalar_one()
        dst_row = db.session.execute(
            sa.select(Task).where(Task.public_id == old["public_id"])
        ).scalar_one()
        db.session.execute(
            sa.delete(TaskRelation).where(
                TaskRelation.src_task_id == src_row.id,
                TaskRelation.dst_task_id == dst_row.id,
            )
        )
        db.session.commit()

    resp = _delete_relation(client, "NEW-12", "OLD-12", "supersedes")
    assert resp.status_code == 204
    assert _raw_superseded_by(app, old["public_id"]) is None


def test_delete_relation_repairs_stranded_pointer_dynamodb(client, project, app):
    if app._backend != "dynamodb":
        pytest.skip("this variant seeds the stranded state via raw DynamoDB deletes.")
    old = _mk_task(client, "OLD-13")
    new = _mk_task(client, "NEW-13")
    _add_relation(client, "NEW-13", "OLD-13", "supersedes")
    assert _raw_superseded_by(app, old["public_id"]) == new["public_id"]

    # Out-of-band: both relation items vanish without the pointer being
    # cleared.
    table = app._dynamo_table
    pk = K.pk(SLUG)
    rel_sk = K.relation_sk(new["public_id"], "supersedes", old["public_id"])
    rel_in_sk = K.relation_in_sk(old["public_id"], "supersedes", new["public_id"])
    table.delete_item(Key={"PK": pk, "SK": rel_sk})
    table.delete_item(Key={"PK": pk, "SK": rel_in_sk})

    resp = _delete_relation(client, "NEW-13", "OLD-13", "supersedes")
    assert resp.status_code == 204
    assert _raw_superseded_by(app, old["public_id"]) is None


# --------------------------------------------------------------------------- #
# 9. half-pair ghost sweep (DynamoDB only -- Postgres has no mirror item to
#    desync). Seed RELIN present / REL absent, assert DELETE sweeps the
#    survivor and GET .../relations is clean from both ends.
# --------------------------------------------------------------------------- #
@pytest.fixture
def dynamo_app(app):
    """The app, guarded to the DynamoDB backend (this test seeds a half-pair
    ghost directly on the raw table, which only exists on that backend)."""
    if app._backend != "dynamodb":
        pytest.skip("half-pair mirror items only exist on the DynamoDB backend.")
    return app


def test_delete_relation_sweeps_half_pair_ghost(client, project, dynamo_app):
    src = _mk_task(client, "SRC-14")
    dst = _mk_task(client, "DST-14")
    _add_relation(client, "SRC-14", "DST-14", "blocks")

    # Out-of-band: delete only the forward REL item, leaving the RELIN mirror
    # stranded -- the half-pair ghost state a delete must still sweep.
    table = dynamo_app._dynamo_table
    pk = K.pk(SLUG)
    rel_sk = K.relation_sk(src["public_id"], "blocks", dst["public_id"])
    table.delete_item(Key={"PK": pk, "SK": rel_sk})
    assert _outgoing(client, "SRC-14") == []
    assert len(_incoming(client, "DST-14")) == 1  # the stranded mirror

    resp = _delete_relation(client, "SRC-14", "DST-14", "blocks")
    assert resp.status_code == 204

    assert _outgoing(client, "SRC-14") == []
    assert _incoming(client, "DST-14") == []


# --------------------------------------------------------------------------- #
# 10. updated_at parity -- clearing the superseded_by pointer must not bump
#     dst.updated_at on either backend (pins BLOCKING-2(a): the raw sa.text
#     UPDATE on Postgres deliberately bypasses Task.updated_at's
#     onupdate=utcnow, matching the DynamoDB REMOVE #sb, which touches no
#     other attribute).
# --------------------------------------------------------------------------- #
def test_delete_supersedes_does_not_bump_destination_updated_at(client, project, app):
    old = _mk_task(client, "OLD-15")
    _mk_task(client, "NEW-15")
    _add_relation(client, "NEW-15", "OLD-15", "supersedes")

    old_before = client.get(f"{BASE}/OLD-15").get_json()
    updated_at_before = old_before["updated_at"]

    resp = _delete_relation(client, "NEW-15", "OLD-15", "supersedes")
    assert resp.status_code == 204

    old_after = client.get(f"{BASE}/OLD-15").get_json()
    assert old_after["updated_at"] == updated_at_before, (
        f"backend={app._backend}: updated_at_before={updated_at_before} "
        f"updated_at_after={old_after['updated_at']}"
    )


# --------------------------------------------------------------------------- #
# Suspected parity divergences (probe, do not paper over)
# --------------------------------------------------------------------------- #
def test_parity_destination_version_after_supersedes_delete(client, project, app):
    """(a) Invariant: after deleting a supersedes edge, the destination task's
    ``version`` is UNCHANGED, identically on both backends.

    Neither adapter bumps ``dst.version`` when clearing ``superseded_by``: the
    DynamoDB adapter's pointer clear is a targeted ``REMOVE #sb`` with no ``SET
    #v = #v + :one``, and the Postgres adapter's raw conditional UPDATE touches
    only the ``superseded_by_task_id`` column. ``superseded_by`` is not part of
    ``TaskDTO``/``task_snapshot`` on either backend, so there is nothing about
    clearing it that should ever be visible as a version bump. A future
    regression that reintroduces a bump on either backend must fail this
    test, not be waved through as a "known divergence"."""
    _mk_task(client, "OLD-10")
    new = _mk_task(client, "NEW-10")
    _add_relation(client, "NEW-10", "OLD-10", "supersedes")

    old_before = client.get(f"{BASE}/OLD-10").get_json()
    version_before = old_before["version"]

    resp = _delete_relation(client, "NEW-10", "OLD-10", "supersedes")
    assert resp.status_code == 204

    old_after = client.get(f"{BASE}/OLD-10").get_json()
    # Same operation, same starting state -> the two backends must report the
    # SAME resulting version.
    assert old_after["version"] == version_before, (
        f"backend={app._backend}: version_before={version_before} "
        f"version_after={old_after['version']} (source task={new['display_id']})"
    )


def test_parity_no_op_delete_change_log(client, project, app):
    """(b) Invariant: deleting a NON-EXISTENT edge writes NO change-log entry,
    identically on both backends.

    Both adapters check presence (forward REL item OR mirror RELIN item OR,
    for ``supersedes``, a live pointer) BEFORE allocating a change seq or
    writing anything, so a genuine no-op delete is gap-free on both backends
    -- burning a seq or emitting a change entry for a delete that removed
    nothing would be a P1 parity bug and must fail this test."""
    _mk_task(client, "SRC-11")
    _mk_task(client, "DST-11")
    # No edge has ever been created between SRC-11 and DST-11.

    with app.app_context():
        before_head = app.storage.changes_head("demo")

    resp = _delete_relation(client, "SRC-11", "DST-11", "blocks")
    assert resp.status_code == 204  # still idempotent/success

    with app.app_context():
        after_head = app.storage.changes_head("demo")
        new_changes = app.storage.list_changes("demo", before_head, 1000)

    assert after_head == before_head, (
        f"backend={app._backend}: change-log head advanced on a no-op delete "
        f"({before_head} -> {after_head}); new entries: "
        f"{[(c.seq, c.entity_type, c.op) for c in new_changes]}"
    )
    assert new_changes == []


# --------------------------------------------------------------------------- #
# 11. RES-1-style retry discrimination on the pointer's TransactWriteItems
#     (DynamoDB only) -- reviewer CHANGES-REQUESTED + reliability-reviewer's
#     independent N1: the ENTIRE defence against silently dropping a live
#     `superseded_by` clear had zero coverage before this pair. A future
#     edit treating ANY Conflict as the pointer race would pass every other
#     test in this file and only fail here. NOTE, precisely: dropping the
#     `not pointer_present or` clause ALONE does NOT turn these red -- with
#     `pointer_present` true the surviving `reasons and "ConditionalCheckFailed"
#     not in codes` clause still raises. That clause is defence-in-depth for
#     the `pointer_present=False` case, not a test-pinned property; don't
#     delete it believing a test guards it. Mirrors the precedent
#     `test_dynamo_non_collision_cancellation_not_masked_as_occupied_409` in
#     tests/test_reservation_seed.py:383-445.
# --------------------------------------------------------------------------- #
def test_delete_relation_non_collision_conflict_not_retried_dynamodb(
    client, project, app, monkeypatch,
):
    """A genuine non-collision cancellation (a TransactionConflict landing on
    an action OTHER than the pointer's own ConditionExpression) must surface
    as a 409 and must NOT be retried with the pointer Update omitted -- that
    retry would silently drop the `superseded_by` clear and leave it naming
    a live task with no surviving edge, a corruption undetectable by any
    read path (see delete_relation's docstring)."""
    if app._backend != "dynamodb":
        pytest.skip("exercises the DynamoDB-specific _transact_raw cancellation shape.")

    from app.storage.errors import Conflict

    old = _mk_task(client, "OLD-16")
    new = _mk_task(client, "NEW-16")
    _add_relation(client, "NEW-16", "OLD-16", "supersedes")
    assert _raw_superseded_by(app, old["public_id"]) == new["public_id"]

    calls = {"n": 0}

    def _fake_transact_raw(actions):
        calls["n"] += 1
        # 5 actions on a live supersedes edge: Delete REL, Delete RELIN,
        # Update pointer (index 2), Put change, Put event. Production
        # discriminates by CODE, not index -- a TransactionConflict landing
        # somewhere OTHER than the pointer's own condition is exactly the
        # "someone else's unrelated write collided" case, not the pointer
        # race.
        conflict = Conflict("transaction condition failed")
        conflict.cancellation_reasons = [
            {"Code": "None"}, {"Code": "None"}, {"Code": "TransactionConflict"},
            {"Code": "None"}, {"Code": "None"},
        ]
        raise conflict

    monkeypatch.setattr(app.storage, "_transact_raw", _fake_transact_raw)

    resp = _delete_relation(client, "NEW-16", "OLD-16", "supersedes")

    assert resp.status_code == 409, resp.get_json(silent=True)
    assert calls["n"] == 1, (
        f"a non-collision cancellation must not be retried; _transact_raw "
        f"was called {calls['n']} times (expected exactly 1, i.e. NOT the "
        f"pointer-omitted retry)"
    )


def test_delete_relation_conditionalcheckfailed_retries_pointer_omitted_dynamodb(
    client, project, app, monkeypatch,
):
    """The genuine pointer race: a ConditionalCheckFailed AT the pointer's
    own index (2 of 5) means the `#sb = :by` condition tripped -- someone
    else already re-pointed or cleared `superseded_by` concurrently. That,
    and only that, is when the retry-with-pointer-omitted path fires: exactly
    ONE retry, and the caller still gets 204."""
    if app._backend != "dynamodb":
        pytest.skip("exercises the DynamoDB-specific _transact_raw cancellation shape.")

    from app.storage.errors import Conflict

    old = _mk_task(client, "OLD-17")
    new = _mk_task(client, "NEW-17")
    _add_relation(client, "NEW-17", "OLD-17", "supersedes")

    calls = {"n": 0}
    real_transact_raw = app.storage._transact_raw

    def _fake_transact_raw(actions):
        calls["n"] += 1
        if calls["n"] == 1:
            conflict = Conflict("transaction condition failed")
            conflict.cancellation_reasons = [
                {"Code": "None"}, {"Code": "None"}, {"Code": "ConditionalCheckFailed"},
                {"Code": "None"}, {"Code": "None"},
            ]
            raise conflict
        return real_transact_raw(actions)

    monkeypatch.setattr(app.storage, "_transact_raw", _fake_transact_raw)

    resp = _delete_relation(client, "NEW-17", "OLD-17", "supersedes")

    assert resp.status_code == 204, resp.get_json(silent=True)
    assert calls["n"] == 2, (
        f"a genuine pointer-condition failure must retry EXACTLY once with "
        f"the pointer Update omitted; _transact_raw was called {calls['n']} "
        f"times (expected 2)"
    )


# --------------------------------------------------------------------------- #
# 12. Pointer-race: the pointer was concurrently repointed at a THIRD task
#     between our read and our write. Seeded deterministically (no threads)
#     by writing the pointer out of band before issuing the DELETE of the
#     now-stale edge. Both gates asked for this; must not clobber the
#     pointer that has since moved on.
# --------------------------------------------------------------------------- #
def test_delete_relation_preserves_concurrently_repointed_pointer_postgres(client, project, app):
    if app._backend != "postgres":
        pytest.skip("this variant seeds the race via a raw Postgres UPDATE.")
    old = _mk_task(client, "OLD-18")
    new = _mk_task(client, "NEW-18")
    third = _mk_task(client, "THIRD-18")
    _add_relation(client, "NEW-18", "OLD-18", "supersedes")
    assert _raw_superseded_by(app, old["public_id"]) == new["public_id"]

    # Out-of-band: repoint OLD's superseded_by at THIRD -- simulating a
    # concurrent re-supersede landing between our read and our write --
    # WITHOUT touching the relation row, so the (now stale) NEW->OLD edge
    # still exists and is the one about to be deleted below.
    with app.app_context():
        from app.extensions import db
        db.session.execute(
            sa.text(
                "UPDATE tasks SET superseded_by_task_id = "
                "(SELECT id FROM tasks WHERE public_id = :third) "
                "WHERE public_id = :old"
            ),
            {"third": third["public_id"], "old": old["public_id"]},
        )
        db.session.commit()
    assert _raw_superseded_by(app, old["public_id"]) == third["public_id"]

    resp = _delete_relation(client, "NEW-18", "OLD-18", "supersedes")
    assert resp.status_code == 204

    # The pointer must still name THIRD -- deleting the STALE NEW->OLD edge
    # must not clobber a pointer that has since moved on.
    assert _raw_superseded_by(app, old["public_id"]) == third["public_id"]


def test_delete_relation_preserves_concurrently_repointed_pointer_dynamodb(client, project, app):
    if app._backend != "dynamodb":
        pytest.skip("this variant seeds the race via a raw DynamoDB update_item.")
    old = _mk_task(client, "OLD-19")
    new = _mk_task(client, "NEW-19")
    third = _mk_task(client, "THIRD-19")
    _add_relation(client, "NEW-19", "OLD-19", "supersedes")
    assert _raw_superseded_by(app, old["public_id"]) == new["public_id"]

    table = app._dynamo_table
    table.update_item(
        Key={"PK": K.pk(SLUG), "SK": K.task_sk(old["public_id"])},
        UpdateExpression="SET superseded_by = :third",
        ExpressionAttributeValues={":third": third["public_id"]},
    )
    assert _raw_superseded_by(app, old["public_id"]) == third["public_id"]

    resp = _delete_relation(client, "NEW-19", "OLD-19", "supersedes")
    assert resp.status_code == 204

    assert _raw_superseded_by(app, old["public_id"]) == third["public_id"]


# --------------------------------------------------------------------------- #
# 13. `relation_deleted` audit event coverage (data-reviewer P2-2). Nothing
#     currently reads /events for this event type, yet the DynamoDB write
#     path just changed (post-commit _emit_event -> in-transaction Put) and
#     it is a documented consumer surface (AGENTS_API.md).
# --------------------------------------------------------------------------- #
def test_delete_relation_emits_relation_deleted_event(client, project):
    src = _mk_task(client, "SRC-20")
    _mk_task(client, "DST-20")
    _add_relation(client, "SRC-20", "DST-20", "blocks")

    resp = _delete_relation(client, "SRC-20", "DST-20", "blocks")
    assert resp.status_code == 204

    events = client.get(
        f"/api/v1/projects/{SLUG}/events", query_string={"event_type": "relation_deleted"}
    ).get_json()
    assert len(events) == 1, events
    ev = events[0]
    assert ev["message"] == "SRC-20 -blocks-> DST-20 removed"
    # No Cognito auth locally -> the verified-identity actor is None on both
    # backends -- identical, not incidentally equal.
    assert ev["agent"] is None
    assert ev["task_pubid"] == src["public_id"]


def test_delete_relation_noop_emits_no_relation_deleted_event(client, project):
    _mk_task(client, "SRC-21")
    _mk_task(client, "DST-21")
    # No edge has ever been created between SRC-21 and DST-21.

    resp = _delete_relation(client, "SRC-21", "DST-21", "blocks")
    assert resp.status_code == 204

    events = client.get(
        f"/api/v1/projects/{SLUG}/events", query_string={"event_type": "relation_deleted"}
    ).get_json()
    assert events == []


def test_stranded_pointer_repair_does_not_swallow_a_genuine_conflict_dynamodb(
    client, project, app, monkeypatch,
):
    """REGRESSION (reviewer BLOCKING-C, caught on the committed code).

    The stranded-pointer-repair path -- ``removed=False``, ``mirror_present=False``,
    ``pointer_present=True``, the case ``AGENTS_API.md`` advertises as THE
    single-edge repair -- must still surface a genuine non-collision
    cancellation as **409**, not swallow it as 204.

    The ``if not removed and not mirror_present: return False`` short-circuit
    (data-reviewer P2-1) originally sat ABOVE the cancellation-reason guard, so
    on this path ANY cancellation -- a throttle, a TransactionConflict -- was
    caught by it and reported as success while ``superseded_by`` stayed put.
    That is precisely the invisible corruption the guard exists to prevent:
    ``superseded_by`` is in neither ``TaskDTO`` nor ``task_snapshot``, and
    ``scripts/reconcile_ghost_relations.py`` only detects pointers naming a
    DELETED task -- here the source is very much alive. Postgres surfaces the
    failure, so swallowing it was also a parity break.

    Ordering is the fix and this test is what pins it: move the short-circuit
    BELOW the guard, so it is reachable only once the cancellation is provably
    the pointer's own ``#sb = :by`` losing a race.
    """
    if app._backend != "dynamodb":
        pytest.skip("exercises the DynamoDB-specific _transact_raw cancellation shape.")

    from app.storage.errors import Conflict

    old = _mk_task(client, "OLD-20")
    new = _mk_task(client, "NEW-20")
    _add_relation(client, "NEW-20", "OLD-20", "supersedes")
    assert _raw_superseded_by(app, old["public_id"]) == new["public_id"]

    # Seed the stranded state: both relation items gone, pointer left behind.
    table = app._dynamo_table
    pk = K.pk(SLUG)
    table.delete_item(
        Key={"PK": pk, "SK": K.relation_sk(new["public_id"], "supersedes", old["public_id"])})
    table.delete_item(
        Key={"PK": pk, "SK": K.relation_in_sk(old["public_id"], "supersedes", new["public_id"])})

    calls = {"n": 0}

    def _fake_transact_raw(actions):
        calls["n"] += 1
        conflict = Conflict("transaction condition failed")
        # A genuine throttle/contention cancellation -- NOT the pointer's own
        # ConditionalCheckFailed. Three actions here (2 Deletes + pointer
        # Update) plus the change and event Puts.
        conflict.cancellation_reasons = [
            {"Code": "None"}, {"Code": "None"}, {"Code": "TransactionConflict"},
            {"Code": "None"}, {"Code": "None"},
        ]
        raise conflict

    monkeypatch.setattr(app.storage, "_transact_raw", _fake_transact_raw)

    resp = _delete_relation(client, "NEW-20", "OLD-20", "supersedes")

    assert resp.status_code == 409, (
        f"a genuine non-collision cancellation on the stranded-pointer-repair "
        f"path must surface as 409, not be swallowed as "
        f"{resp.status_code}; swallowing it reports success while the pointer "
        f"stays stranded, which no read path or reconciler can detect"
    )
    assert calls["n"] == 1, f"must not retry a non-collision cancellation (called {calls['n']}x)"
    assert _raw_superseded_by(app, old["public_id"]) == new["public_id"], (
        "the pointer must be left untouched when the repair genuinely failed"
    )
