"""e11815c0 — an agent-enrollment token is bound to the project INSTANCE it was
minted for, not merely its slug.

The bug: an unredeemed enrollment row named its project only by ``project_slug``.
``delete_project`` does not touch the (separate, boto3) enrollments table, so after
a delete + re-create of the same slug the orphaned token granted membership in the
NEW project — an inherited-access path.

The fix binds at redeem time (``app.blueprints.enroll._bound_project``): new rows
carry the project's immutable ``public_id``; LEGACY rows (minted before the binding
existed — including those orphaned by a delete that ran before this fix) are bound
by ``created_at``: the project now under the slug must not postdate the mint.

These tests run on BOTH storage backends (the shared parametrised ``app`` fixture;
``TEST_BACKENDS=postgres,dynamodb``), because the binding reads ``public_id`` /
``created_at`` through the storage abstraction and the two adapters return them
differently (Postgres: a NAIVE UTC datetime; DynamoDB: an aware ISO string).
The enrollments table and Cognito are in-memory fakes (they are auth artefacts
outside the storage abstraction); project create / delete / membership are real.
"""
from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.blueprints import admin as admin_bp
from app.blueprints import enroll as enroll_bp
from app.extensions import db
from tests.test_enroll_redeem import FakeCognito, FakeEnrollTable, _sha

GENERIC = "invalid or expired enrollment token"


class MintableEnrollTable(FakeEnrollTable):
    """The redeem fake plus the two calls the MINT endpoint makes (put + scan)."""

    def put_item(self, Item, ConditionExpression=None):
        self.items[Item["token_hash"]] = dict(Item)
        return {}

    def scan(self, ExclusiveStartKey=None):
        return {"Items": [dict(v) for v in self.items.values()]}


@pytest.fixture
def wired(app, monkeypatch):
    """One shared fake table behind BOTH mint (admin) and redeem (enroll)."""
    table = MintableEnrollTable()
    cog = FakeCognito()
    monkeypatch.setattr(admin_bp, "_enrollments_table", lambda cfg: table)
    monkeypatch.setattr(enroll_bp, "_enrollments_table", lambda cfg: table)
    monkeypatch.setattr(enroll_bp, "_cognito_client", lambda cfg: cog)
    for k, v in {
        "AGENT_ENROLLMENTS_TABLE": "t",
        "COGNITO_USER_POOL_ID": "eu-west-1_TESTPOOL",
        "AWS_REGION": "eu-west-1",
        "ENROLL_COGNITO_CLIENT_ID": "test-client-id",
        "ENROLL_API_BASE": "https://api.example.com",
    }.items():
        monkeypatch.setitem(app.config, k, v)
    return table, cog


def _mint(c, slug, agent="bot"):
    r = c.post("/api/v1/admin/agent-enrollments",
               json={"project_slug": slug, "agent_name": agent, "role": "writer"})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["token"]


def _mk(c, slug):
    r = c.post("/api/v1/projects", json={"slug": slug, "name": "P"})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


def _rm(c, slug):
    r = c.delete(f"/api/v1/projects/{slug}")
    assert r.status_code == 204, r.get_data(as_text=True)


def _members(app, slug):
    with app.app_context():
        return app.storage.list_members(slug)


def _redeem(c, token):
    return c.post("/api/v1/agent-enrollments/redeem", json={"token": token})


def test_mint_stamps_project_public_id_and_redeem_still_works(app, client, wired):
    table, cog = wired
    slug = f"bind-{uuid.uuid4().hex[:8]}"
    pid = _mk(client, slug)
    token = _mint(client, slug)
    assert table.items[_sha(token)]["project_public_id"] == pid

    r = _redeem(client, token)
    assert r.status_code == 201, r.get_json()
    assert any(m.principal_name == "bot" for m in _members(app, slug))


def test_token_refused_after_delete_and_recreate_same_slug(app, client, wired):
    """The acceptance test: delete, re-create the slug, redeem the OLD token ->
    refused, no membership, no Cognito user, and the SAME body as a junk token."""
    table, cog = wired
    slug = f"reuse-{uuid.uuid4().hex[:8]}"
    old_pid = _mk(client, slug)
    token = _mint(client, slug)

    _rm(client, slug)
    new_pid = _mk(client, slug)
    assert new_pid != old_pid
    before = {m.principal_sub for m in _members(app, slug)}

    r = _redeem(client, token)
    junk = _redeem(client, "tok-" + uuid.uuid4().hex)

    assert r.status_code == 400
    # Indistinguishable from a token that never existed: the refusal does not
    # say whether the project exists or ever existed.
    assert r.get_json() == junk.get_json()
    assert r.get_json()["message"] == GENERIC
    # No membership in the new project, and no Cognito user was provisioned.
    assert {m.principal_sub for m in _members(app, slug)} == before
    assert cog.create_calls == 0 and cog.group_calls == []
    # Refused by the pre-burn check, so NOT burned: a retry gets the SAME generic
    # body again (never "already redeemed", which would reveal a binding refusal).
    assert table.items[_sha(token)]["status"] == "active"
    again = _redeem(client, token)
    assert again.status_code == 400 and again.get_json() == junk.get_json()
    assert {m.principal_sub for m in _members(app, slug)} == before


def test_project_swapped_between_precheck_and_burn_is_refused(app, client, wired):
    """Step 4b (the authoritative check on the burned row): a delete + re-create
    landing after the pre-burn check but before the burn is still refused."""
    table, cog = wired
    slug = f"burnrace-{uuid.uuid4().hex[:8]}"
    old_pid = _mk(client, slug)
    token = _mint(client, slug)
    real_burn = table.update_item

    def swap_then_burn(**kw):
        _rm(client, slug)
        assert _mk(client, slug) != old_pid
        return real_burn(**kw)

    table.update_item = swap_then_burn
    r = _redeem(client, token)
    assert r.status_code == 400 and r.get_json()["message"] == GENERIC
    assert table.items[_sha(token)]["status"] == "used"
    assert cog.create_calls == 0
    assert all(m.principal_name != "bot" for m in _members(app, slug))


def test_remint_after_recreate_is_not_blocked_by_orphan(app, client, wired):
    """The orphaned active token can never redeem, so it must not 409 a fresh
    mint for the same agent_name in the re-created project."""
    table, cog = wired
    slug = f"remint-{uuid.uuid4().hex[:8]}"
    _mk(client, slug)
    _mint(client, slug, agent="same")
    _rm(client, slug)
    _mk(client, slug)
    fresh = _mint(client, slug, agent="same")  # asserts 201
    r = _redeem(client, fresh)
    assert r.status_code == 201, r.get_json()
    assert any(m.principal_name == "same" for m in _members(app, slug))


def test_live_duplicate_mint_still_409s(app, client, wired):
    table, cog = wired
    slug = f"dup-{uuid.uuid4().hex[:8]}"
    _mk(client, slug)
    _mint(client, slug, agent="twice")
    r = client.post("/api/v1/admin/agent-enrollments",
                    json={"project_slug": slug, "agent_name": "twice", "role": "writer"})
    assert r.status_code == 409


def test_empty_project_public_id_fails_closed(app, client, wired):
    table, cog = wired
    slug = f"empty-{uuid.uuid4().hex[:8]}"
    _mk(client, slug)
    token = "tok-" + uuid.uuid4().hex
    th = table.seed(token, project_slug=slug)  # legacy row that WOULD pass
    table.items[th]["project_public_id"] = ""
    r = _redeem(client, token)
    assert r.status_code == 400 and r.get_json()["message"] == GENERIC
    assert cog.create_calls == 0


def test_token_refused_when_project_deleted_and_not_recreated(app, client, wired):
    table, cog = wired
    slug = f"gone-{uuid.uuid4().hex[:8]}"
    _mk(client, slug)
    token = _mint(client, slug)
    _rm(client, slug)

    r = _redeem(client, token)
    assert r.status_code == 400 and r.get_json()["message"] == GENERIC
    assert cog.create_calls == 0


def test_legacy_token_orphaned_by_a_pre_fix_delete_is_refused(app, client, wired):
    """A row minted BEFORE the binding existed has no project_public_id. If the
    slug was deleted and re-created after the mint (e.g. by a delete that ran
    before this fix), the created_at fallback refuses it."""
    table, cog = wired
    slug = f"legacy-{uuid.uuid4().hex[:8]}"
    token = "tok-" + uuid.uuid4().hex
    # Minted 60 s ago for the ORIGINAL project, which has since been deleted.
    table.seed(token, project_slug=slug, agent_name="old",
               created_at=int(time.time()) - 60)
    _mk(client, slug)  # the re-created project postdates the mint

    r = _redeem(client, token)
    assert r.status_code == 400 and r.get_json()["message"] == GENERIC
    assert all(m.principal_name != "old" for m in _members(app, slug))
    assert cog.create_calls == 0


def test_legacy_token_for_the_original_project_still_redeems(app, client, wired):
    """No regression for outstanding pre-fix tokens whose project was never
    deleted: the project predates (or shares the second of) the mint."""
    table, cog = wired
    slug = f"legacyok-{uuid.uuid4().hex[:8]}"
    _mk(client, slug)
    token = "tok-" + uuid.uuid4().hex
    table.seed(token, project_slug=slug, agent_name="keeper")

    r = _redeem(client, token)
    assert r.status_code == 201, r.get_json()
    assert any(m.principal_name == "keeper" for m in _members(app, slug))


def test_legacy_row_without_created_at_fails_closed(app, client, wired):
    table, cog = wired
    slug = f"nots-{uuid.uuid4().hex[:8]}"
    _mk(client, slug)
    token = "tok-" + uuid.uuid4().hex
    th = table.seed(token, project_slug=slug)
    del table.items[th]["created_at"]

    r = _redeem(client, token)
    assert r.status_code == 400 and r.get_json()["message"] == GENERIC
    assert cog.create_calls == 0


def test_preview_reports_stale_token_as_generic_invalid(app, client, wired):
    table, cog = wired
    slug = f"prev-{uuid.uuid4().hex[:8]}"
    _mk(client, slug)
    token = _mint(client, slug)
    ok = client.post("/api/v1/agent-enrollments/preview", json={"token": token})
    assert ok.get_json()["valid"] is True

    _rm(client, slug)
    _mk(client, slug)
    r = client.post("/api/v1/agent-enrollments/preview", json={"token": token})
    junk = client.post("/api/v1/agent-enrollments/preview",
                       json={"token": "tok-" + uuid.uuid4().hex})
    assert r.status_code == 200 and r.get_json() == {"valid": False} == junk.get_json()
    # Preview never burns.
    assert table.items[_sha(token)]["status"] == "active"


def test_recreate_during_provisioning_grants_no_membership(app, client, wired, monkeypatch):
    """The binding is re-checked right before add_member: a delete + re-create
    that has COMPLETED while Cognito is being provisioned still grants nothing.
    (A delete still in progress on DynamoDB is not detected — see AGENTS_API.md.)"""
    table, cog = wired
    slug = f"race-{uuid.uuid4().hex[:8]}"
    old_pid = _mk(client, slug)
    token = _mint(client, slug)
    swapped = {}

    real = cog.admin_add_user_to_group

    def swap_project(**kw):
        out = real(**kw)
        _rm(client, slug)
        swapped["pid"] = _mk(client, slug)
        return out

    raised = []

    class SpyMoved(enroll_bp.EnrollProjectMoved):
        def __init__(self, *a):
            raised.append(True)
            super().__init__(*a)

    monkeypatch.setattr(enroll_bp, "EnrollProjectMoved", SpyMoved)
    cog.admin_add_user_to_group = swap_project
    r = _redeem(client, token)
    # Prove the swap really happened and that the re-check was the refusal, so
    # the 500 cannot come from an unrelated failure inside the test hook.
    assert swapped.get("pid") and swapped["pid"] != old_pid
    assert raised == [True]
    assert r.status_code == 500
    assert all(m.principal_name != "bot" for m in _members(app, slug))


def test_naive_created_at_is_read_as_utc_regardless_of_host_zone():
    """admin._row_binds_project normalises a NAIVE created_at (what Postgres hands
    back for projects.created_at) as UTC, never as host-local time. This covers the
    CLIENT side only; the server side (the session TimeZone the value was stored
    under) is pinned and tested in test_postgres_session_timezone_is_pinned_utc."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset unavailable")
    saved = os.environ.get("TZ")
    os.environ["TZ"] = "Pacific/Kiritimati"  # UTC+14
    time.tzset()
    try:
        created_aware = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        proj = SimpleNamespace(public_id="p", created_at=created_aware.replace(tzinfo=None))
        minted = int(created_aware.timestamp())
        # Minted 1 s BEFORE the project was created -> refused, whatever the zone.
        assert admin_bp._row_binds_project({"created_at": minted - 1}, proj) is False
        assert admin_bp._row_binds_project({"created_at": minted}, proj) is True
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


@pytest.mark.postgres_only
def test_postgres_session_timezone_is_pinned_utc(app, client):
    """data-reviewer P1-1: psycopg 3 binds an aware utcnow() as timestamptz and
    Postgres stores it into a naive TIMESTAMP using the SESSION TimeZone. Under a
    non-UTC database default, projects.created_at would hold local wall time and
    the legacy created_at binding would fail OPEN west of UTC. The engine pins
    TimeZone=UTC per connection (app/config.py), which outranks the database
    default set here."""
    with app.app_context():
        dbname = db.session.execute(sa.text("SELECT current_database()")).scalar()
        db.session.commit()
        db.session.execute(sa.text(
            f'ALTER DATABASE "{dbname}" SET timezone = \'America/Los_Angeles\''))
        db.session.commit()
        db.session.remove()
        db.engine.dispose()
    try:
        with app.app_context():
            assert db.session.execute(sa.text("SHOW TimeZone")).scalar() == "UTC"
            db.session.commit()
        before = datetime.now(timezone.utc)
        slug = f"tz-{uuid.uuid4().hex[:8]}"
        _mk(client, slug)
        with app.app_context():
            created = app.storage.get_project(slug).created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        assert abs((created - before).total_seconds()) < 60
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
            db.session.execute(sa.text(f'ALTER DATABASE "{dbname}" RESET timezone'))
            db.session.commit()
            db.session.remove()
            db.engine.dispose()
