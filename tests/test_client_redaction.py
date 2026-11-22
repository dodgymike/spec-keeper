"""ACCESS-7: client allow-list serializers and note visibility, on every
backend in ``TEST_BACKENDS`` (BOARDS_DEEPDIVE §6.3, §10 "Note visibility").

* ``ClientTaskOut`` / ``ClientTaskListOut`` / ``ClientEpicOut`` /
  ``ClientNoteOut`` are explicit allow-lists, never derived from the staff
  schemas, and carry no owner, lease, commits, ``proof_cmd``, Jira, internal
  notes, note authors, keys, positions, time or money;
* a note is ``internal`` (default) or ``client``; a client-scoped read returns
  client notes only, filtered in the storage adapter (the notes read AND the
  task detail's notes), and a pre-ACCESS-7 DynamoDB note with no attribute is
  internal;
* staff choose the visibility; clients cannot write notes at all.

The scoped routes are allow-listed for these tests only (as in
``tests/test_client_scoping.py``); none is on the real allow-list yet.
"""
from __future__ import annotations

import os
import uuid

import pytest
import sqlalchemy as sa
from marshmallow import Schema

from app import helpers, schemas
from app.extensions import db
from app.storage import clients as CL
from app.storage import keys as K
from app.storage.errors import InvalidInput
from tests.test_client_scoping import (  # noqa: F401  (fixtures)
    SCOPED, SUB_A, _KEY_BY_TITLE, _patch_jwks, allow, japp, jwks, rsa_key, toks,
    world,
)

SENT = f"sentinel-{uuid.uuid4().hex[:10]}"

#: The exact client allow-lists. A field joins one only by editing this test.
CLIENT_TASK_FIELDS = {"public_id", "epic_key", "title", "description", "status",
                      "status_entered_at", "notes", "created_at", "updated_at",
                      "completed_at"}
CLIENT_EPIC_FIELDS = {"public_id", "key", "title", "description"}
CLIENT_NOTE_FIELDS = {"body", "created_at", "from_you"}  # from_you: PORTAL-3
CLIENT_RELATION_FIELDS = {"direction", "kind", "task_id", "created_at"}  # 21c38083
#: Never on any client schema (BOARDS_DEEPDIVE §6.3 + the ACCESS-6 checklist).
NEVER = {"owner", "lease_expires_at", "commits", "proof_cmd", "jira_issue_key",
         "jira_sync_error", "author", "visibility", "key", "display_id", "position",
         "version", "status_seconds", "client_id", "effective_client_id", "tags",
         "component", "status_note", "priority", "section"}


# --------------------------------------------------------------------------- #
# the schemas themselves
# --------------------------------------------------------------------------- #
def test_client_schemas_are_exact_allow_lists():
    assert set(schemas.ClientTaskOut().fields) == CLIENT_TASK_FIELDS
    assert set(schemas.ClientTaskListOut().fields) == CLIENT_TASK_FIELDS - {"notes"}
    assert set(schemas.ClientEpicOut().fields) == CLIENT_EPIC_FIELDS
    assert set(schemas.ClientNoteOut().fields) == CLIENT_NOTE_FIELDS
    assert not (set(schemas.ClientTaskOut().fields) & (NEVER - {"key"}))
    assert not (set(schemas.ClientTaskOut().fields) & {"key", "display_id", "position"})
    assert not (set(schemas.ClientNoteOut().fields) & NEVER)
    assert set(schemas.ClientEpicOut().fields) & NEVER == {"key"}  # the epic's own key


@pytest.mark.parametrize("client_cls, staff_cls", [
    (schemas.ClientTaskOut, schemas.TaskOut),
    (schemas.ClientTaskListOut, schemas.TaskOut),
    (schemas.ClientTaskListOut, schemas.TaskListOut),
    (schemas.ClientEpicOut, schemas.EpicOut),
    (schemas.ClientNoteOut, schemas.NoteOut),
])
def test_client_schemas_never_inherit_from_a_staff_schema(client_cls, staff_cls):
    """A field added to the staff schema must never reach a client."""
    assert staff_cls not in client_cls.__mro__
    assert Schema in client_cls.__mro__


def test_note_visibility_rules():
    assert CL.note_visibility_for_write(None) == "internal"
    assert CL.note_visibility_for_write("client") == "client"
    with pytest.raises(InvalidInput):
        CL.note_visibility_for_write("public")
    # Stored: only the exact value 'client' is client-visible (fail closed).
    for v in (None, "", "internal", "Client", "public", 1):
        assert CL.stored_note_visibility(v) == "internal"
    assert CL.stored_note_visibility("client") == "client"


# --------------------------------------------------------------------------- #
# HTTP: what a client caller is actually sent
# --------------------------------------------------------------------------- #
def _rich_task(japp, slug, a):
    """An in-scope task (client A) carrying every internal field."""
    s = japp.storage
    with japp.app_context():
        t = s.create_task(slug, {"key": "A-9", "title": "rich", "client_id": a,
                                 "proof_cmd": f"proof {SENT}", "component": f"comp-{SENT}",
                                 "priority": "P0", "tags": [f"tag-{SENT}"]})
        s.update_task(slug, "A-9", {"status_note": f"status {SENT}"}, None)
        s.claim_next(slug, f"agent-{SENT}", component=f"comp-{SENT}")
        s.add_commit(slug, "A-9", {"sha": "deadbeefcafe", "test_summary": f"ts {SENT}"})
        s.append_task_note(slug, "A-9", {"body": f"internal body {SENT}",
                                         "author": f"author-{SENT}"})
        s.append_task_note(slug, "A-9", {"body": "for the client",
                                         "author": f"author2-{SENT}",
                                         "visibility": "client"})
        got = s.get_task(slug, "A-9")
    assert got.owner == f"agent-{SENT}" and got.commits and len(got.notes) == 2
    return t.public_id


def _assert_clean(resp):
    assert resp.status_code == 200, resp.get_data(as_text=True)
    raw = resp.get_data(as_text=True)
    assert SENT not in raw and "A-9" not in raw and "deadbeef" not in raw, raw
    return resp.get_json()


def test_client_task_detail_is_the_allow_list(world, toks, allow, japp):
    c, slug, a, _, _ = world
    pub = _rich_task(japp, slug, a)
    body = _assert_clean(c.get(f"/api/v1/projects/{slug}/tasks/{pub}", headers=toks["a"]))
    assert set(body) == CLIENT_TASK_FIELDS
    assert body["public_id"] == pub and body["status"] == "in_progress"
    assert body["notes"] == [{"body": "for the client", "created_at": body["notes"][0]["created_at"],
                              "from_you": False}]
    # No ETag (no version on the allow-list).
    r = c.get(f"/api/v1/projects/{slug}/tasks/{pub}", headers=toks["a"])
    assert r.get_json() == body and "ETag" not in r.headers
    # Staff still get everything, internal notes and visibility included.
    staff = c.get(f"/api/v1/projects/{slug}/tasks/{pub}", headers=toks["writer"])
    sj = staff.get_json()
    assert staff.headers.get("ETag") and sj["owner"] == f"agent-{SENT}"
    assert sj["key"] == "A-9" and sj["commits"] and sj["proof_cmd"]
    assert [(n["body"].split()[0], n["visibility"]) for n in sj["notes"]] == [
        ("internal", "internal"), ("for", "client")]


def test_client_task_list_and_notes_are_the_allow_list(world, toks, allow, japp):
    c, slug, a, _, _ = world
    pub = _rich_task(japp, slug, a)
    rows = _assert_clean(c.get(f"/api/v1/projects/{slug}/tasks", headers=toks["a"]))
    assert rows and all(set(r) == CLIENT_TASK_FIELDS - {"notes"} for r in rows)
    assert pub in {r["public_id"] for r in rows}
    notes = _assert_clean(c.get(f"/api/v1/projects/{slug}/tasks/{pub}/notes",
                                headers=toks["a"]))
    assert [set(n) for n in notes] == [CLIENT_NOTE_FIELDS]
    assert [n["body"] for n in notes] == ["for the client"]
    staff_rows = c.get(f"/api/v1/projects/{slug}/tasks", headers=toks["writer"]).get_json()
    assert {"key", "owner", "position"} <= set(staff_rows[0])


def test_client_epics_are_the_allow_list(world, toks, allow):
    c, slug, *_ = world
    base = f"/api/v1/projects/{slug}/epics"
    lst = c.get(base, headers=toks["a"])
    assert lst.status_code == 200
    assert [set(e) for e in lst.get_json()] == [CLIENT_EPIC_FIELDS]
    one = c.get(f"{base}/EA", headers=toks["a"]).get_json()
    assert set(one) == CLIENT_EPIC_FIELDS and one["key"] == "EA"
    notes = c.get(f"{base}/EA/notes", headers=toks["a"]).get_json()
    assert notes == [{"body": "note on EA", "created_at": notes[0]["created_at"], "from_you": False}]
    staff = c.get(f"{base}/EA/notes", headers=toks["writer"]).get_json()
    assert sorted((n["body"], n["visibility"]) for n in staff) == [
        ("internal on EA", "internal"), ("note on EA", "client")]
    assert {"position", "section", "effective_client_id"} <= set(
        c.get(f"{base}/EA", headers=toks["writer"]).get_json())


def test_a_task_whose_notes_are_all_internal_shows_none(world, toks, allow):
    c, slug, _, _, ids = world
    a2 = ids["A-2"]
    one = c.get(f"/api/v1/projects/{slug}/tasks/{a2}", headers=toks["a"]).get_json()
    assert one["notes"] == []
    assert c.get(f"/api/v1/projects/{slug}/tasks/{a2}/notes", headers=toks["a"]).get_json() == []


@pytest.mark.parametrize("suffix", ["", "/notes", "/relations", "/status-history"])
def test_a_key_is_never_a_client_ident(world, toks, allow, suffix):
    """Security P2-1: a client's OWN task key answers exactly like a key that
    does not exist, so probing PREFIX-1..N maps nothing (no key-gap oracle).
    Staff still use keys."""
    c, slug, _, _, ids = world
    base = f"/api/v1/projects/{slug}/tasks"
    own = c.get(f"{base}/A-1{suffix}", headers=toks["a"])
    ghost = c.get(f"{base}/Z-9{suffix}", headers=toks["a"])
    assert own.status_code == ghost.status_code == 404
    assert own.get_data() == ghost.get_data().replace(b"Z-9", b"A-1")
    assert sorted(own.headers.items()) == sorted(ghost.headers.items())
    # A non-canonical spelling of its own public id is not accepted either.
    assert c.get(f"{base}/{ids['A-1'].upper()}{suffix}", headers=toks["a"]).status_code == 404
    assert c.get(f"{base}/{ids['A-1']}{suffix}", headers=toks["a"]).status_code == 200
    assert c.get(f"{base}/A-1{suffix}", headers=toks["writer"]).status_code == 200


@pytest.mark.parametrize("param, value", [("owner", "agent-zed"), ("priority", "P0"),
                                          ("tag", "secret")])
def test_client_cannot_filter_on_a_redacted_field(world, toks, allow, param, value):
    """Security P2-2: a filter on a field the client is never shown would be an
    oracle for it (guess a slug, watch the count). It is the unknown-parameter
    422, whatever the value, for every client; staff are unaffected."""
    c, slug, *_ = world
    url = f"/api/v1/projects/{slug}/tasks"
    r = c.get(url, query_string={param: value}, headers=toks["a"])
    assert r.status_code == 422
    assert r.get_json()["errors"] == {"query": {param: ["Unknown field."]}}
    assert c.get(url, query_string={param: value}, headers=toks["writer"]).status_code == 200
    # Allowed filters still work for the client.
    assert c.get(url, query_string={"status": "blocked"}, headers=toks["a"]).status_code == 200


def test_clients_cannot_write_notes(world, toks, allow, monkeypatch):
    """Even with the write routes allow-listed, a client token is refused by
    the project gate (clients only read) with the missing-project 404, so it
    can never write a note, internal or otherwise."""
    c, slug, *_ = world
    monkeypatch.setattr(helpers, "CLIENT_ALLOWED_ENDPOINTS",
                        helpers.CLIENT_ALLOWED_ENDPOINTS
                        | {("tasks.TaskNotes", "POST"), ("epics.EpicNotes", "POST")})
    for url in (f"/api/v1/projects/{slug}/tasks/A-1/notes",
                f"/api/v1/projects/{slug}/epics/EA/notes"):
        for vis in ("internal", "client", None):
            body = {"body": "x"} if vis is None else {"body": "x", "visibility": vis}
            r = c.post(url, json=body, headers=toks["a"])
            assert r.status_code == 404, r.get_data(as_text=True)
    staff = c.get(f"/api/v1/projects/{slug}/tasks/A-1/notes", headers=toks["writer"]).get_json()
    assert all(n["body"] != "x" for n in staff)


def test_scoped_storage_reads_filter_notes_in_the_adapter(world, japp):
    _, slug, a, _, _ = world
    s = japp.storage
    with japp.app_context():
        for fn, ident in ((s.list_task_notes, "A-1"), (s.list_epic_notes, "EA")):
            assert [n.visibility for n in fn(slug, ident, client_scope=a)] == ["client"]
            assert sorted(n.visibility for n in fn(slug, ident)) == ["client", "internal"]
        assert [n.body for n in s.get_task(slug, "A-1", client_scope=a).notes] == [
            "note on A-1"]
        assert len(s.get_task(slug, "A-1").notes) == 2


# --------------------------------------------------------------------------- #
# staff writes and reads (auth off, shared app fixture)
# --------------------------------------------------------------------------- #
def test_staff_choose_visibility_default_internal(client, project):
    base = f"/api/v1/projects/{project}"
    assert client.post(f"{base}/tasks", json={"key": "V-1", "title": "t"}).status_code == 201
    assert client.post(f"{base}/epics", json={"key": "VE", "title": "e"}).status_code == 201
    for url in (f"{base}/tasks/V-1/notes", f"{base}/epics/VE/notes"):
        r = client.post(url, json={"body": "plain"})
        assert r.status_code == 201 and r.get_json()["visibility"] == "internal"
        r = client.post(url, json={"body": "shared", "visibility": "client"})
        assert r.status_code == 201 and r.get_json()["visibility"] == "client"
        for bad in ("public", "Client", "", None):
            r = client.post(url, json={"body": "bad", "visibility": bad})
            assert r.status_code == 422, (bad, r.get_data(as_text=True))
        got = client.get(url).get_json()
        assert [(n["body"], n["visibility"]) for n in got] == [
            ("plain", "internal"), ("shared", "client")]
    feed = client.get(f"{base}/notes").get_json()
    assert sorted((n["body"], n["visibility"]) for n in feed) == [
        ("plain", "internal"), ("plain", "internal"),
        ("shared", "client"), ("shared", "client")]


def test_dynamodb_note_without_the_attribute_is_internal(app, client, project):
    """Pre-ACCESS-7 DynamoDB notes carry no ``visibility``: they read as
    internal and are never shown to a client (no backfill)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB attribute absence")
    base = f"/api/v1/projects/{project}"
    t = client.post(f"{base}/tasks", json={"key": "L-1", "title": "t"}).get_json()
    client.post(f"{base}/tasks/L-1/notes", json={"body": "old", "visibility": "client"})
    items = app._dynamo_table.query(
        KeyConditionExpression="PK = :p AND begins_with(SK, :s)",
        ExpressionAttributeValues={":p": K.pk(project),
                                   ":s": f"TASK#{t['public_id']}#NOTE#"})["Items"]
    assert len(items) == 1 and items[0]["visibility"] == "client"
    app._dynamo_table.update_item(Key={"PK": items[0]["PK"], "SK": items[0]["SK"]},
                                  UpdateExpression="REMOVE visibility")
    assert [n["visibility"] for n in client.get(f"{base}/tasks/L-1/notes").get_json()] == [
        "internal"]
    with app.app_context():
        cid = app.storage.create_client({"name": "C", "currency": "EUR"}).public_id
        app.storage.attach_client(project, cid)
        app.storage.update_task(project, "L-1", {"client_id": cid}, None)
        assert app.storage.list_task_notes(project, "L-1", client_scope=cid) == []
        assert app.storage.get_task(project, "L-1", client_scope=cid).notes == []
        assert [n.visibility for n in app.storage.list_project_notes(
            project, {"scope": "all", "offset": 0, "limit": 10})] == ["internal"]


@pytest.mark.postgres_only
def test_postgres_check_constraint_rejects_other_values(app, client, project):
    base = f"/api/v1/projects/{project}"
    client.post(f"{base}/tasks", json={"key": "C-1", "title": "t"})
    client.post(f"{base}/tasks/C-1/notes", json={"body": "n"})
    with app.app_context():
        for table in ("task_notes", "epic_notes"):
            cols = {c["name"]: c for c in sa.inspect(db.engine).get_columns(table)}
            assert cols["visibility"]["nullable"] is False
            assert "internal" in str(cols["visibility"]["default"])
        # An unexpected stored value (Postgres cannot hold one) is impossible.
        with pytest.raises(sa.exc.IntegrityError):
            db.session.execute(sa.text("UPDATE task_notes SET visibility = 'public'"))
        db.session.rollback()
        # A raw insert that names no visibility gets the server default.
        db.session.execute(sa.text(
            "INSERT INTO task_notes (task_id, body, created_at) "
            "SELECT id, 'raw', now() FROM tasks WHERE key = 'C-1'"))
        db.session.commit()
    vis = {n["body"]: n["visibility"] for n in client.get(f"{base}/tasks/C-1/notes").get_json()}
    assert vis == {"n": "internal", "raw": "internal"}


def test_migration_upgrade_downgrade_and_matches_model(app, monkeypatch):
    if app._backend != "postgres":
        pytest.skip("alembic is Postgres-only")
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.config import Config
    from alembic.migration import MigrationContext

    base = sa.engine.make_url(os.environ["TEST_DATABASE_URL"]
                              if "TEST_DATABASE_URL" in os.environ
                              else app.config["SQLALCHEMY_DATABASE_URI"])
    name = f"{base.database}_mig_{uuid.uuid4().hex[:8]}"
    admin = sa.create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            c.execute(sa.text(f'CREATE DATABASE "{name}"'))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"cannot create a scratch database: {exc}")
    url = base.set(database=name)
    q = sa.text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname LIKE 'ck_%_notes_visibility' ORDER BY conname")
    try:
        from app.config import Config as AppConfig
        monkeypatch.setattr(AppConfig, "SQLALCHEMY_DATABASE_URI",
                            url.render_as_string(hide_password=False))
        monkeypatch.setenv("STORAGE_BACKEND", "postgres")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = Config()
        cfg.set_main_option("script_location", os.path.join(root, "migrations"))
        command.upgrade(cfg, "n9deletedtasks")
        eng = sa.create_engine(url)
        command.upgrade(cfg, "head")
        with eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(
                conn, opts={"compare_server_default": True}), db.metadata)
            migrated = conn.execute(q).all()
            for table in ("task_notes", "epic_notes"):
                col = {c["name"]: c for c in sa.inspect(conn).get_columns(table)}["visibility"]
                assert col["nullable"] is False and "internal" in str(col["default"])
        assert [d for d in diffs if "visibility" in repr(d)] == []
        with app.app_context():
            fixture = db.session.execute(q).all()
        assert migrated == fixture and len(migrated) == 2
        command.downgrade(cfg, "n9deletedtasks")
        for table in ("task_notes", "epic_notes"):
            assert "visibility" not in {c["name"] for c in sa.inspect(eng).get_columns(table)}
        command.upgrade(cfg, "head")
        for table in ("task_notes", "epic_notes"):
            assert "visibility" in {c["name"] for c in sa.inspect(eng).get_columns(table)}
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_no_scoped_route_is_allow_listed_yet():
    assert not (SCOPED & helpers.CLIENT_ALLOWED_ENDPOINTS)
    assert _KEY_BY_TITLE  # the shared world names client rows by title


#: Reads that serialize notes (or their first 120 characters, in the ``note``
#: event message) WITHOUT the visibility filter. None may ever be client
#: allow-listed as they stand (reliability, data, security and architecture
#: gates on ACCESS-7): a portal feed needs its own scoped, filtered read.
UNFILTERED_NOTE_READS = {"log.ProjectNotes", "log.EventsCollection", "log.ChangesFeed"}


def test_unfiltered_note_reads_are_never_client_allow_listed(app):
    endpoints = {r.endpoint for r in app.url_map.iter_rules()}
    assert UNFILTERED_NOTE_READS <= endpoints, UNFILTERED_NOTE_READS - endpoints
    assert not {e for e, _m in helpers.CLIENT_ALLOWED_ENDPOINTS} & UNFILTERED_NOTE_READS


def test_client_relations_are_the_allow_list(world, toks, allow):
    """21c38083: a client's relation rows name the other task by public id;
    no key or display id reaches the body. Staff are unchanged."""
    assert set(schemas.ClientRelationOut().fields) == CLIENT_RELATION_FIELDS
    assert schemas.RelationOut not in schemas.ClientRelationOut.__mro__
    c, slug, _, _, ids = world
    r = c.get(f"/api/v1/projects/{slug}/tasks/{ids['A-1']}/relations", headers=toks["a"])
    assert r.status_code == 200
    rows = r.get_json()
    assert rows and all(set(row) == CLIENT_RELATION_FIELDS for row in rows)
    assert [row["task_id"] for row in rows] == [ids["A-2"]]
    raw = r.get_data(as_text=True)
    assert "A-2" not in raw and "A-1" not in raw and "B-" not in raw
    staff = c.get(f"/api/v1/projects/{slug}/tasks/A-1/relations", headers=toks["writer"])
    assert {row["task"] for row in staff.get_json()} == {"A-2", "B-1", "B-3"}
    assert all(set(row) == {"direction", "kind", "task", "created_at"}
               for row in staff.get_json())
