"""delete_project strands nothing, and a re-used slug inherits nothing
(d694ce14-e8c0-4e84-8310-25783c1e0ba3, 8594dcd8-a671-4ccb-81b2-2c214d1402da).

The leak: DynamoDB deletes a project's partition in many batches. The old code
could delete ``META`` (the item that makes the slug exist) before the rest, so an
interrupted delete left MEMBER, TASK, LOCK, ... items under a slug that read as
free, and a new project with that slug took them over. Stranded MEMBER items
gave the old principals access to the new project.

These tests run on BOTH backends:

* a clean delete then a re-create leaves the new project with nothing of the
  old one: no members, client attachments, tasks, epics, agents, locks, status
  intervals, reservations or counters, and nothing left in raw storage;
* a delete interrupted at every step leaves the project visible (so the slug
  cannot be re-created), a repeat of the DELETE finishes it, and the re-created
  project still inherits nothing. On Postgres the delete is one transaction, so
  an interrupted delete must leave every row in place, which the test checks.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from app.extensions import db
from app.storage import keys as K
from app.storage.errors import BackendUnavailable

SLUG = "demo"
PROJ = f"/api/v1/projects/{SLUG}"
OLD_SUBS = ("sub-old-admin", "sub-old-member")
N_TASKS = 30  # with their children this spans several 25-item batches


def _seed(app, client) -> dict:
    """Give project ``demo`` one of everything a project can own."""
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    with app.app_context():
        for sub in OLD_SUBS:
            app.storage.add_member(SLUG, sub, sub, "admin")
    assert client.post(f"{PROJ}/agents", json={"slug": "old-agent"}).status_code in (200, 201)
    assert client.post(f"{PROJ}/epics", json={"key": "OLD", "title": "old"}).status_code == 201
    ids = []
    for i in range(N_TASKS):
        r = client.post(f"{PROJ}/tasks", json={"title": f"old {i}", "epic_key": "OLD",
                                               "priority": "P1"})
        assert r.status_code == 201, r.get_json()
        ids.append(r.get_json()["public_id"])
    r = client.post(f"{PROJ}/tasks/{ids[0]}/notes", json={"body": "old note"})
    assert r.status_code in (200, 201), r.get_json()
    # Children of tasks and epics, so the Postgres check covers their tables.
    r = client.post(f"{PROJ}/tasks/{ids[2]}/relations",
                    json={"target": ids[3], "kind": "blocks"})
    assert r.status_code in (200, 201), r.get_json()
    r = client.post(f"{PROJ}/tasks/{ids[4]}/complete", json={"commit_sha": "abc123"})
    assert r.status_code == 200, r.get_json()
    r = client.post(f"{PROJ}/epics/OLD/notes", json={"body": "old epic note"})
    assert r.status_code == 201, r.get_json()
    r = client.post(f"{PROJ}/decisions", json={"key": "DEC-OLD", "title": "old",
                                               "decision": "old decision"})
    assert r.status_code in (200, 201), r.get_json()
    r = client.post(f"{PROJ}/tasks/claim-next",
                    json={"agent": "old-agent"}, headers={"Idempotency-Key": "old-key"})
    assert r.status_code == 200, r.get_json()
    for _ in range(3):
        r = client.post(f"{PROJ}/reservations", json={"namespace": "migration"})
        assert r.status_code == 201, r.get_json()
    r = client.post(f"{PROJ}/locks", json={"resource": "deploy", "holder": "old-agent",
                                           "ttl_seconds": 600})
    assert r.status_code == 201, r.get_json()

    # Status intervals and client attachments are seeded raw: their write paths
    # land in other tasks (STATUSLOG-2/3, CLIENT-2), and what matters here is
    # only that the item exists and is owned by the project.
    left = datetime.now(timezone.utc)
    entered = left - timedelta(hours=1)
    client_id = str(uuid.uuid4())
    with app.app_context():
        if app._backend == "postgres":
            from app.models import Project, StatusInterval, TaskStatus
            pid = db.session.execute(
                sa.select(Project.id).where(Project.slug == SLUG)).scalar_one()
            db.session.add(StatusInterval(
                project_id=pid, task_public_id=ids[1], status=TaskStatus.todo,
                entered_at=entered, left_at=left, to_status=TaskStatus.in_progress,
                source="patch", task_version=1))
            # Client attachment (CLIENT-1).
            db.session.execute(db.metadata.tables["clients"].insert().values(
                public_id=client_id, name="Old client", currency="EUR",
                created_at=left, updated_at=left))
            cid = db.session.execute(sa.text(
                "SELECT id FROM clients WHERE public_id = :p"),
                {"p": client_id}).scalar_one()
            db.session.execute(db.metadata.tables["project_clients"].insert()
                               .values(project_id=pid, client_id=cid,
                                       created_at=left))
            db.session.commit()
        else:
            table = app.storage.table
            table.put_item(Item={
                "PK": K.pk(SLUG), "SK": K.status_interval_sk(left, ids[1], 1),
                "type": "status_interval", "task_public_id": ids[1],
                "status": "todo", "to_status": "in_progress",
                "entered_at": K.interval_ts(entered), "left_at": K.interval_ts(left),
                "source": "patch", "task_version": 1,
                "GSI1PK": K.gsi1_status_task_pk(SLUG, ids[1]),
                "GSI1SK": K.gsi1_status_task_sk(entered, 1),
            })
            # Client attachment (CLIENT-1).
            table.put_item(Item={
                "PK": K.pk(SLUG), "SK": K.project_client_sk(client_id),
                "type": "project_client", "client_id": client_id,
                "created_at": K.interval_ts(left),
            })
    return {"task_ids": ids}


def _raw_partition(app) -> set[str]:
    resp = app.storage.table.query(KeyConditionExpression=Key("PK").eq(K.pk(SLUG)),
                                   ConsistentRead=True)
    items = resp["Items"]
    while resp.get("LastEvaluatedKey"):
        resp = app.storage.table.query(
            KeyConditionExpression=Key("PK").eq(K.pk(SLUG)), ConsistentRead=True,
            ExclusiveStartKey=resp["LastEvaluatedKey"])
        items += resp["Items"]
    return {it["SK"] for it in items}


def _pg_rows_by_project(app) -> dict[str, dict[int, int]]:
    """{table: {project_id: row count}} for every table with a project_id column."""
    out = {}
    for name, table in db.metadata.tables.items():
        if "project_id" in table.c:
            rows = db.session.execute(
                sa.select(table.c.project_id, sa.func.count())
                .group_by(table.c.project_id)).all()
            out[name] = {pid: n for pid, n in rows}
    return out


def _assert_inherits_nothing(app, client, old_ids):
    """The slug is free; create it again and check the newcomer is empty."""
    r = client.post("/api/v1/projects", json={"slug": SLUG, "name": "New"})
    assert r.status_code == 201, r.get_json()
    assert client.get(f"{PROJ}/tasks").get_json() == []
    assert client.get(f"{PROJ}/epics").get_json() == []
    assert client.get(f"{PROJ}/agents").get_json() == []
    assert client.get(f"{PROJ}/locks").get_json() == []
    assert client.get(f"{PROJ}/reservations").get_json() == []
    # A stranded counter would continue the old numbering at 4.
    r = client.post(f"{PROJ}/reservations", json={"namespace": "migration"})
    assert r.get_json()["value"] == 1, r.get_json()
    # A stranded idempotency record would replay the old claim.
    client.post(f"{PROJ}/tasks", json={"title": "new"})
    r = client.post(f"{PROJ}/tasks/claim-next", json={"agent": "x"},
                    headers={"Idempotency-Key": "old-key"})
    assert r.status_code == 200 and r.get_json()["title"] == "new", r.get_json()
    now = datetime.now(timezone.utc)
    with app.app_context():
        assert app.storage.list_members(SLUG) == []
        for sub in OLD_SUBS:
            assert app.storage.get_membership(SLUG, sub) is None
            assert app.storage.list_projects_for_principal(sub) == []
        if app._backend == "postgres":
            from app.models import Project
            pid = db.session.execute(
                sa.select(Project.id).where(Project.slug == SLUG)).scalar_one()
            counts = _pg_rows_by_project(app)
            # The new task's claim writes its own interval (STATUSLOG-2); no
            # interval of an OLD task may survive.
            assert counts.get("status_intervals", {}) == {pid: 1}
            assert not db.session.execute(sa.text(
                "SELECT count(*) FROM status_intervals "
                "WHERE task_public_id::text = ANY(:ids)"),
                {"ids": list(old_ids)}).scalar()
            if "project_clients" in counts:
                assert counts["project_clients"] == {}
            leftovers = {t: c for t, c in counts.items()
                         if any(p != pid for p in c)}
            assert leftovers == {}, leftovers
        else:
            sks = _raw_partition(app)
            expected_prefixes = ("META", "TASK#", "COUNTER#", "RES#", "IDEM#",
                                 "EVT#", "CHANGE#", "STINT#")
            assert not any(sk.startswith(("MEMBER#", "PCLIENT#", "LOCK#", "EPIC#",
                                          "AGENT#")) for sk in sks), sks
            assert all(sk.startswith(expected_prefixes) for sk in sks), sks
            # Every TASK item belongs to the one new task; none survived.
            tasks = {sk.split("#")[1] for sk in sks if sk.startswith("TASK#")}
            assert len(tasks) == 1, tasks
            # No status interval of an OLD task survived.
            assert not any(sk.startswith("STINT#") and sk.split("#")[2] in old_ids
                           for sk in sks), sks


def test_delete_then_recreate_inherits_nothing(app, client):
    """A completed delete leaves nothing behind for a re-used slug (both backends)."""
    seeded = _seed(app, client)
    with app.app_context():
        if app._backend == "postgres":
            seeded_rows = _pg_rows_by_project(app)
            for name in ("status_intervals", "project_clients", "project_members",
                         "resource_locks", "tasks"):
                assert seeded_rows[name], name  # the seed really created it
        else:
            sks = _raw_partition(app)
            for prefix in ("MEMBER#", "PCLIENT#", "STINT#", "LOCK#", "TASK#"):
                assert any(sk.startswith(prefix) for sk in sks), prefix
    assert client.delete(PROJ).status_code == 204
    assert client.get(PROJ).status_code == 404
    with app.app_context():
        if app._backend == "postgres":
            counts = _pg_rows_by_project(app)
            assert all(c == {} for c in counts.values()), counts
            # demo was the only project, so every project-owned table, child
            # tables (notes, commits, relations, leases, ...) included, is empty.
            # Clients span projects and folders belong to a user: they stay.
            not_owned = {"clients", "user_project_folders"}
            left = {name: n for name, t in db.metadata.tables.items()
                    if name not in not_owned
                    and (n := db.session.execute(
                        sa.select(sa.func.count()).select_from(t)).scalar())}
            assert left == {}, left
            # The client itself spans projects and survives (RESTRICT FK).
            assert db.session.execute(sa.text("SELECT count(*) FROM clients")
                                      ).scalar() == 1
        else:
            assert _raw_partition(app) == set()
            for sub in OLD_SUBS:
                assert app.storage.list_projects_for_principal(sub) == []
    _assert_inherits_nothing(app, client, seeded["task_ids"])


class _Crash(Exception):
    pass


def _arm_dynamo_crash(app, monkeypatch, crash_at):
    """Make the delete fail after ``crash_at`` successful batch writes, or on
    the final META delete when ``crash_at == 'meta'``. Records every batch."""
    client = app.storage.table.meta.client
    state = {"batches": [], "meta_deletes": 0, "fired": 0}
    orig_batch = client.batch_write_item
    orig_delete = client.delete_item

    def batch(**kw):
        sks = [r["DeleteRequest"]["Key"]["SK"]
               for reqs in kw["RequestItems"].values() for r in reqs]
        hit = (any(sk.startswith("MEMBER#") for sk in sks) if crash_at == "members"
               else crash_at != "meta" and len(state["batches"]) == crash_at)
        if hit:
            state["fired"] += 1
            raise ClientError({"Error": {"Code": "InternalServerError",
                                         "Message": "injected"}}, "BatchWriteItem")
        state["batches"].append(sks)
        return orig_batch(**kw)

    def delete(**kw):
        if kw.get("Key", {}).get("SK") == K.project_sk():
            state["meta_deletes"] += 1
            if crash_at == "meta":
                state["fired"] += 1
                raise ClientError({"Error": {"Code": "InternalServerError",
                                             "Message": "injected"}}, "DeleteItem")
        return orig_delete(**kw)

    monkeypatch.setattr(client, "batch_write_item", batch)
    monkeypatch.setattr(client, "delete_item", delete)
    return state


def _rank(sk: str) -> int:
    if sk.startswith("PCLIENT#"):
        return 0
    if sk.startswith("MEMBER#"):
        return 2
    return 1


@pytest.mark.parametrize("crash_at", [0, 1, 2, 3, "members", "meta"])
def test_interrupted_delete_resumes_and_strands_nothing(app, client, monkeypatch,
                                                        crash_at):
    """A delete that dies at any step leaves the slug taken; repeating the
    DELETE finishes it; the re-created project inherits nothing."""
    if app._backend == "postgres" and crash_at != 0:
        pytest.skip("Postgres deletes in one transaction: one crash point covers it.")
    seeded = _seed(app, client)
    with app.app_context():
        if app._backend == "postgres":
            before = _pg_rows_by_project(app)

            def commit_then_crash(self, *a, **kw):
                self.flush()  # the DELETE and its cascades really run
                inside = _pg_rows_by_project(app)
                assert all(c == {} for c in inside.values()), inside
                raise _Crash("injected before commit")
            # Patch the Session CLASS, as test_idempotency_atomic does: setattr
            # on the scoped_session proxy would leave an instance attribute
            # behind after undo that shadows later class-level patches.
            monkeypatch.setattr(type(db.session), "commit", commit_then_crash)
            with pytest.raises(_Crash):
                app.storage.delete_project(SLUG)
            monkeypatch.undo()
            db.session.rollback()
            # One transaction: nothing at all was deleted.
            assert _pg_rows_by_project(app) == before
        else:
            state = _arm_dynamo_crash(app, monkeypatch, crash_at)
            with pytest.raises(BackendUnavailable):
                app.storage.delete_project(SLUG)
            monkeypatch.undo()
            assert state["fired"] == 1, state  # the fault really landed
            # META is never in a batch, and the groups go in order.
            flat = [sk for b in state["batches"] for sk in b]
            assert K.project_sk() not in flat
            assert [_rank(sk) for sk in flat] == sorted(_rank(sk) for sk in flat)
            assert K.project_sk() in _raw_partition(app)
            if crash_at == "members":
                left = _raw_partition(app)
                # Everything but the members (and META) went first.
                assert left and all(sk.startswith("MEMBER#") or sk == "META"
                                    for sk in left), left
    # The project is still there, so its slug cannot be taken over.
    assert client.get(PROJ).status_code == 200
    r = client.post("/api/v1/projects", json={"slug": SLUG, "name": "Thief"})
    assert r.status_code == 409, r.get_json()
    # Repeating the DELETE finishes the job.
    assert client.delete(PROJ).status_code == 204
    assert client.get(PROJ).status_code == 404
    with app.app_context():
        if app._backend == "dynamodb":
            assert _raw_partition(app) == set()
    _assert_inherits_nothing(app, client, seeded["task_ids"])


def test_dynamo_delete_sweeps_items_written_during_the_delete(app, client, monkeypatch):
    """A write that lands while the partition is being emptied is caught by the
    next read-delete pass, so META still goes last and nothing is stranded."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres deletes in one transaction.")
    _seed(app, client)
    table = app.storage.table
    dclient = table.meta.client
    orig = dclient.batch_write_item
    state = {"late": 0}

    def batch(**kw):
        out = orig(**kw)
        if not state["late"]:
            state["late"] += 1
            table.put_item(Item={"PK": K.pk(SLUG), "SK": K.member_sk("sub-late"),
                                 "type": "member", "project_slug": SLUG,
                                 "principal_sub": "sub-late", "role": "admin",
                                 "created_at": "2026-01-01T00:00:00Z",
                                 "GSI6PK": K.gsi6_member_pk("sub-late"),
                                 "GSI6SK": K.gsi6_sk(SLUG)})
        return out

    monkeypatch.setattr(dclient, "batch_write_item", batch)
    with app.app_context():
        app.storage.delete_project(SLUG)
    monkeypatch.undo()
    assert state["late"] == 1
    with app.app_context():
        assert _raw_partition(app) == set()
        assert app.storage.list_projects_for_principal("sub-late") == []


def test_dynamo_delete_groups_go_in_order(app, client, monkeypatch):
    """An uninterrupted delete sends client attachments, then the bulk, then
    memberships, and META on its own after every batch."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres deletes in one transaction.")
    _seed(app, client)
    dclient = app.storage.table.meta.client
    calls = []
    orig_batch, orig_delete = dclient.batch_write_item, dclient.delete_item

    def batch(**kw):
        calls.append([r["DeleteRequest"]["Key"]["SK"]
                      for reqs in kw["RequestItems"].values() for r in reqs])
        return orig_batch(**kw)

    def delete(**kw):
        calls.append(["DELETE " + kw["Key"]["SK"]])
        return orig_delete(**kw)

    monkeypatch.setattr(dclient, "batch_write_item", batch)
    monkeypatch.setattr(dclient, "delete_item", delete)
    with app.app_context():
        app.storage.delete_project(SLUG)
    monkeypatch.undo()
    assert calls[-1] == ["DELETE META"], calls[-1]
    ranks = [_rank(sk) for b in calls[:-1] for sk in b]
    assert ranks == sorted(ranks)
    assert set(ranks) == {0, 1, 2}, set(ranks)  # attachments, bulk, members
    assert not any(sk == "META" for b in calls[:-1] for sk in b)


def test_dynamo_meta_delete_applied_but_response_lost(app, client, monkeypatch):
    """The META delete lands but the caller sees an error: the project is gone,
    nothing is stranded, and a repeat DELETE answers 404 (also "done")."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres deletes in one transaction.")
    seeded = _seed(app, client)
    dclient = app.storage.table.meta.client
    orig_delete = dclient.delete_item

    def delete(**kw):
        out = orig_delete(**kw)
        if kw.get("Key", {}).get("SK") == K.project_sk():
            raise ClientError({"Error": {"Code": "InternalServerError",
                                         "Message": "injected"}}, "DeleteItem")
        return out

    monkeypatch.setattr(dclient, "delete_item", delete)
    with app.app_context(), pytest.raises(BackendUnavailable):
        app.storage.delete_project(SLUG)
    monkeypatch.undo()
    with app.app_context():
        assert _raw_partition(app) == set()
    assert client.delete(PROJ).status_code == 404
    _assert_inherits_nothing(app, client, seeded["task_ids"])


def test_dynamo_delete_stops_at_time_budget_and_resumes(app, client, monkeypatch):
    """Past the time budget the delete stops between chunks with a 503, after
    at least one chunk, so repeated DELETEs always make progress."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres deletes in one transaction.")
    seeded = _seed(app, client)
    import app.storage.dynamo as dyn
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_CHUNK", 10)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_BUDGET_S", -1.0)  # always over
    sizes = []
    for _ in range(50):
        with app.app_context():
            sizes.append(len(_raw_partition(app)))
        r = client.delete(PROJ)
        if r.status_code == 204:
            break
        assert r.status_code == 503, r.get_json()
        assert client.get(PROJ).status_code == 200
    else:
        pytest.fail(f"delete never finished: {sizes}")
    assert len(sizes) > 2, sizes  # it really stopped part-way, more than once
    assert sizes == sorted(sizes, reverse=True) and len(set(sizes)) == len(sizes)
    monkeypatch.undo()
    _assert_inherits_nothing(app, client, seeded["task_ids"])
