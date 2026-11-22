"""L8 (ACCESS-7, human decision b139a8f3 option (a)): verified note and event
authorship, on every backend in ``TEST_BACKENDS``.

* Under Cognito a note's ``author`` is the VERIFIED caller (username, else
  sub; on the deployed pool the username IS the sub, which the tokens here
  reproduce); the asserted body value is kept as ``author_label``. A gate's
  note posted by its caller keeps the gate's name as the label.
* An event keeps its asserted ``agent`` and gains the verified ``agent_sub``,
  shown only to billing holders or the caller themselves (TIME-4).
* With auth off or static API keys nothing changes for notes (the label equals
  the author) and events carry no ``agent_sub``.
* ``?author=`` matches the verified author or the label; ``?agent=`` the
  asserted agent only.
* A ``client`` note needs a human caller (BOARDS_DEEPDIVE §6.5); the note
  event records the note's visibility.
"""
from __future__ import annotations

import os
import time
import uuid

import jwt
import pytest
import sqlalchemy as sa

from app import helpers
from app.extensions import db
from app.storage import keys as K
from tests.test_membership_roles import (  # noqa: F401  (fixtures)
    AUDIENCE, G_ADMIN, G_HUMAN, G_WRITE, GRANTOR, ISSUER, KID, _BACKENDS, _build,
    _patch_jwks, _tok, jwks, rsa_key,
)

POSTER_SUB, NAMELESS_SUB, HUMAN_SUB, MANAGER_SUB = (str(uuid.uuid4()) for _ in range(4))


def _named(rsa_key, sub, username, groups):
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": sub, "client_id": AUDIENCE, "aud": AUDIENCE,
              "token_use": "access", "iat": now, "nbf": now - 1, "exp": now + 3600,
              "cognito:groups": list(groups)}
    if username is not None:
        claims["username"] = username
    t = jwt.encode(claims, rsa_key, algorithm="RS256", headers={"kid": KID})
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture(scope="module", params=_BACKENDS)
def japp(request):
    a = _build(request.param, enforced=False)
    yield a
    a._teardown()


@pytest.fixture
def toks(rsa_key):
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        # A spec-keeper agent token posting on a gate's behalf (no human marker).
        # Realistic: on the deployed email-username pool, username == sub.
        "poster": _named(rsa_key, POSTER_SUB, POSTER_SUB, [G_WRITE]),
        "human": _named(rsa_key, HUMAN_SUB, HUMAN_SUB, [G_WRITE, G_HUMAN]),
        "nameless": _named(rsa_key, NAMELESS_SUB, None, [G_WRITE]),
        # A human manager holding billing on the project (sees agent_sub).
        "manager": _named(rsa_key, MANAGER_SUB, MANAGER_SUB, [G_WRITE, G_HUMAN]),
        # A pool configured with readable usernames (not the deployed one).
        "readable": _named(rsa_key, str(uuid.uuid4()), "spec-keeper", [G_WRITE]),
    }


@pytest.fixture
def proj(japp, toks):
    c = japp.test_client()
    slug = f"au-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": slug, "name": "A"},
                  headers=toks["grantor"]).status_code == 201
    assert c.post(f"/api/v1/projects/{slug}/tasks", json={"key": "AU-1", "title": "t"},
                  headers=toks["grantor"]).status_code == 201
    assert c.post(f"/api/v1/projects/{slug}/epics", json={"key": "AE", "title": "e"},
                  headers=toks["grantor"]).status_code == 201
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": MANAGER_SUB, "role": "manager", "billing": True},
               headers=toks["grantor"])
    assert r.status_code == 201, r.get_json()
    return c, slug


def test_a_gate_note_posted_by_its_caller_keeps_the_gate_as_label(proj, toks):
    c, slug = proj
    base = f"/api/v1/projects/{slug}"
    for url in (f"{base}/tasks/AU-1/notes", f"{base}/epics/AE/notes"):
        r = c.post(url, json={"body": "kind=response; PASS", "author": "reviewer"},
                   headers=toks["poster"])
        assert r.status_code == 201, r.get_json()
        assert (r.get_json()["author"], r.get_json()["author_label"]) == (
            POSTER_SUB, "reviewer")
        (n,) = c.get(url, headers=toks["poster"]).get_json()
        assert (n["author"], n["author_label"]) == (POSTER_SUB, "reviewer")
    (d,) = c.get(f"{base}/tasks/AU-1", headers=toks["poster"]).get_json()["notes"]
    assert (d["author"], d["author_label"]) == (POSTER_SUB, "reviewer")
    # The feed filter finds it by the gate's name AND by the verified poster.
    for who in ("reviewer", POSTER_SUB):
        feed = c.get(f"{base}/notes", query_string={"author": who},
                     headers=toks["poster"]).get_json()
        assert len(feed) == 2 and all(f["author_label"] == "reviewer" for f in feed)
    assert c.get(f"{base}/notes", query_string={"author": "nobody"},
                 headers=toks["poster"]).get_json() == []
    # The note event: asserted agent (as before L8), the verified sub (the
    # poster's own events, so shown to it), the note's visibility.
    ev = c.get(f"{base}/events", query_string={"event_type": "note"},
               headers=toks["poster"]).get_json()
    assert len(ev) == 2
    assert all((e["agent"], e["agent_sub"], e["payload"]) == (
        "reviewer", POSTER_SUB, {"visibility": "internal"}) for e in ev)
    assert len(c.get(f"{base}/events", query_string={"agent": "reviewer"},
                     headers=toks["poster"]).get_json()) == 2


def test_a_body_can_never_claim_the_verified_author(proj, toks):
    """The verified half comes only from the token: a body naming another
    author changes only the label, and ``author_label`` is not a request field."""
    c, slug = proj
    url = f"/api/v1/projects/{slug}/tasks/AU-1/notes"
    r = c.post(url, json={"body": "b", "author": HUMAN_SUB}, headers=toks["poster"])
    assert (r.get_json()["author"], r.get_json()["author_label"]) == (POSTER_SUB, HUMAN_SUB)
    r = c.post(url, json={"body": "b", "author_label": "x"}, headers=toks["poster"])
    assert r.status_code == 422
    r = c.post(url, json={"body": "no author"}, headers=toks["poster"])
    assert (r.get_json()["author"], r.get_json()["author_label"]) == (POSTER_SUB, None)
    for bad in ({"agent_sub": "x"}, {"agent_label": "x"}):
        r = c.post(f"/api/v1/projects/{slug}/events", json=bad, headers=toks["poster"])
        assert r.status_code == 422
    # A readable-username pool (not the deployed one) stores that username.
    r = c.post(url, json={"body": "b", "author": "reviewer"}, headers=toks["readable"])
    assert (r.get_json()["author"], r.get_json()["author_label"]) == ("spec-keeper", "reviewer")
    # Length bound on the asserted value (stored once as author, once as label).
    r = c.post(url, json={"body": "b", "author": "x" * 257}, headers=toks["poster"])
    assert r.status_code == 422


def test_a_token_without_a_username_is_attributed_to_its_sub(proj, toks):
    c, slug = proj
    r = c.post(f"/api/v1/projects/{slug}/tasks/AU-1/notes",
               json={"body": "b", "author": "planner"}, headers=toks["nameless"])
    assert (r.get_json()["author"], r.get_json()["author_label"]) == (NAMELESS_SUB, "planner")


def test_every_event_records_the_verified_sub_shown_only_to_billing_or_self(proj, toks):
    """One chokepoint per adapter (POST /events and an auto-emitted claim).
    ``agent_sub`` with its time is per-person time (TIME-4): a reader without
    billing sees it only on its own events; a billing manager sees all."""
    c, slug = proj
    base = f"/api/v1/projects/{slug}"
    r = c.post(f"{base}/events", json={"event_type": "ping", "agent": "deep-diver"},
               headers=toks["poster"])
    assert r.status_code == 201, r.get_json()
    assert (r.get_json()["agent"], r.get_json()["agent_sub"]) == ("deep-diver", POSTER_SUB)
    r = c.post(f"{base}/tasks/claim-next", json={"agent": "feature-runner"},
               headers=toks["human"])
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["owner"] == "feature-runner"  # ownership is unchanged

    def claimed(who):
        (ev,) = c.get(f"{base}/events", query_string={"event_type": "claimed"},
                      headers=toks[who]).get_json()
        return ev["agent"], ev["agent_sub"]
    assert claimed("human") == ("feature-runner", HUMAN_SUB)     # its own
    assert claimed("poster") == ("feature-runner", None)         # someone else's
    assert claimed("manager") == ("feature-runner", HUMAN_SUB)   # billing
    # The filter is on the asserted agent only: a sub never matches.
    assert c.get(f"{base}/events", query_string={"agent": HUMAN_SUB},
                 headers=toks["manager"]).get_json() == []


def test_only_a_human_may_write_a_client_note(proj, toks):
    c, slug = proj
    base = f"/api/v1/projects/{slug}"
    for url in (f"{base}/tasks/AU-1/notes", f"{base}/epics/AE/notes"):
        r = c.post(url, json={"body": "for the client", "visibility": "client"},
                   headers=toks["poster"])
        assert r.status_code == 403
        assert r.get_json()["message"] == helpers.CLIENT_NOTE_NEEDS_HUMAN
        assert c.post(url, json={"body": "internal is fine"},
                      headers=toks["poster"]).status_code == 201
        r = c.post(url, json={"body": "for the client", "visibility": "client",
                              "author": "alice"}, headers=toks["human"])
        assert r.status_code == 201 and r.get_json()["author"] == HUMAN_SUB
        bodies = [n["body"] for n in c.get(url, headers=toks["poster"]).get_json()]
        assert bodies == ["internal is fine", "for the client"]
    ev = c.get(f"{base}/events", query_string={"agent": "alice"},
               headers=toks["poster"]).get_json()
    assert [e["payload"] for e in ev] == [{"visibility": "client"}] * 2


# --------------------------------------------------------------------------- #
# auth off (shared app) and static keys: unchanged behaviour
# --------------------------------------------------------------------------- #
def test_auth_off_keeps_the_asserted_author(app, client, project):
    base = f"/api/v1/projects/{project}"
    client.post(f"{base}/tasks", json={"key": "OF-1", "title": "t"})
    r = client.post(f"{base}/tasks/OF-1/notes", json={"body": "b", "author": "reviewer"})
    assert (r.get_json()["author"], r.get_json()["author_label"]) == ("reviewer", "reviewer")
    r = client.post(f"{base}/tasks/OF-1/notes", json={"body": "b"})
    assert (r.get_json()["author"], r.get_json()["author_label"]) == (None, None)
    r = client.post(f"{base}/events", json={"event_type": "ping", "agent": "x"})
    assert (r.get_json()["agent"], r.get_json()["agent_sub"]) == ("x", None)
    (e,) = client.get(f"{base}/events", query_string={"event_type": "ping"}).get_json()
    assert (e["agent"], e["agent_sub"]) == ("x", None)
    # Open local mode counts as human (helpers.caller_is_human): client notes allowed.
    assert client.post(f"{base}/tasks/OF-1/notes",
                       json={"body": "c", "visibility": "client"}).status_code == 201


def test_static_api_keys_keep_the_asserted_author_and_deny_client_notes():
    a = _build(_BACKENDS[0], enforced=False, cognito=False, api_keys=["k1"])
    try:
        c = a.test_client()
        h = {"Authorization": "Bearer k1"}
        slug = f"ak-{uuid.uuid4().hex[:8]}"
        assert c.post("/api/v1/projects", json={"slug": slug, "name": "K"},
                      headers=h).status_code == 201
        c.post(f"/api/v1/projects/{slug}/tasks", json={"key": "K-1", "title": "t"}, headers=h)
        r = c.post(f"/api/v1/projects/{slug}/tasks/K-1/notes",
                   json={"body": "b", "author": "planner"}, headers=h)
        assert (r.get_json()["author"], r.get_json()["author_label"]) == ("planner", "planner")
        r = c.post(f"/api/v1/projects/{slug}/tasks/K-1/notes",
                   json={"body": "b", "visibility": "client"}, headers=h)
        assert r.status_code == 403  # a shared key proves no human
    finally:
        a._teardown()


def test_dynamodb_items_without_labels_read_as_none(app, client, project):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB attribute absence")
    base = f"/api/v1/projects/{project}"
    t = client.post(f"{base}/tasks", json={"key": "D-1", "title": "t"}).get_json()
    client.post(f"{base}/tasks/D-1/notes", json={"body": "old", "author": "a"})
    tbl = app._dynamo_table
    (note,) = tbl.query(
        KeyConditionExpression="PK = :p AND begins_with(SK, :s)",
        ExpressionAttributeValues={":p": K.pk(project),
                                   ":s": f"TASK#{t['public_id']}#NOTE#"})["Items"]
    tbl.update_item(Key={"PK": note["PK"], "SK": note["SK"]},
                    UpdateExpression="REMOVE author_label")
    (n,) = client.get(f"{base}/tasks/D-1/notes").get_json()
    assert (n["author"], n["author_label"]) == ("a", None)


def test_migration_p14_upgrade_downgrade_and_matches_model(app, monkeypatch):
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
    cols = (("task_notes", "author_label"), ("epic_notes", "author_label"),
            ("events", "agent_sub"))
    try:
        from app.config import Config as AppConfig
        monkeypatch.setattr(AppConfig, "SQLALCHEMY_DATABASE_URI",
                            url.render_as_string(hide_password=False))
        monkeypatch.setenv("STORAGE_BACKEND", "postgres")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = Config()
        cfg.set_main_option("script_location", os.path.join(root, "migrations"))
        command.upgrade(cfg, "head")
        eng = sa.create_engine(url)
        with eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(
                conn, opts={"compare_server_default": True}), db.metadata)
            assert [d for d in diffs if "_label" in repr(d)] == []
            for table, column in cols:
                col = {c["name"]: c for c in sa.inspect(conn).get_columns(table)}[column]
                assert col["nullable"] is True and col["default"] is None
        # Idempotent upgrade: a roll-forward that forgot to re-stamp re-runs it.
        command.stamp(cfg, "o10notevisibility")
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "o10notevisibility")
        for table, column in cols:
            assert column not in {c["name"] for c in sa.inspect(eng).get_columns(table)}
        command.upgrade(cfg, "head")
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
