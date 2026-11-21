"""ACCESS-8: invites that carry a role, projects and a client (both backends).

* Mint: a plain invite stays admin-only. A role invite needs a HUMAN caller and
  email; ``staff`` needs, per project, the right to add staff there (a global
  admin or a manager of it); ``manager`` needs a global admin who is a billing
  grantor; ``client`` needs billing with write on EVERY project the client is
  attached to (no global-admin bypass), and every client refusal is one
  identical 422.
* Approve: the role invite THIS ACCOUNT redeemed (PreSignUp's ``used_by``
  stamp over the canonical username) is re-checked (project instance, client,
  sender's standing re-read from Cognito and storage), applied keyed on ``sub``
  (memberships or the client link), the group is chosen from it (write group,
  or the client group ALONE), and the invite is stamped applied. A grant that
  cannot apply is voided (409) and never blocks again; an untied role burn for
  the user's address near their creation is a 409, never a silent plain approval.
* Follow-ups folded in: INVITE_TTL_DAYS is clamped (2e09b554).

The invites table and the Cognito pool are in-memory fakes patched into the
admin module's factory functions; storage is the real backend.
"""
from __future__ import annotations

import datetime as dt
import time
import uuid

import pytest
from botocore.exceptions import ClientError

from app import helpers
from app.blueprints import admin as admin_bp
from app.config import INVITE_TTL_MAX_DAYS, TestConfig, invite_ttl_days
from tests.test_admin_users import FakeCognito
from tests.test_membership_roles import (  # noqa: F401  (fixtures)
    G_ADMIN, G_HUMAN, G_READ, G_WRITE, GRANTOR, _BACKENDS, _build, _patch_jwks,
    _tok, jwks, rsa_key,
)

POOL_ID = "us-east-1_INVITEPOOL"
G_CLIENT = helpers.CLIENT_GROUP
MANAGER = str(uuid.uuid4())
STAFF = str(uuid.uuid4())
AGENT_ADMIN = "admin-agent-sub"
ADMIN_HUMAN = str(uuid.uuid4())   # a human global admin who is NOT a grantor
URL = "/api/v1/admin/invites"


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
def _ccf():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                  "Message": "failed"}}, "PutItem")


class FakeInvites:
    """In-memory invites table: PutItem with the conditions the app uses, and a
    paged Scan (``page_size``) that records its arguments."""

    def __init__(self, page_size=1000):
        self.items: dict[str, dict] = {}
        self.scans: list[dict] = []
        self.page_size = page_size
        self.fail_stamp = False

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None, **kw):
        cur = self.items.get(Item["code_hash"])
        if ConditionExpression == "attribute_not_exists(code_hash)":
            if cur is not None:
                raise _ccf()
        elif ConditionExpression:                      # the applied/void stamp
            v = ExpressionAttributeValues or {}
            if (self.fail_stamp or cur is None or cur.get("status") != v.get(":used")
                    or cur.get("used_at") != v.get(":ua") or cur.get("used_by") != v.get(":ub")
                    or "applied_at" in cur or "voided_at" in cur):
                raise _ccf()
        self.items[Item["code_hash"]] = dict(Item)
        return {}

    def scan(self, **kw):
        self.scans.append(kw)
        keys = sorted(self.items)
        start = keys.index(kw["ExclusiveStartKey"]["code_hash"]) + 1 if "ExclusiveStartKey" in kw else 0
        page = keys[start:start + self.page_size]
        out = {"Items": [dict(self.items[k]) for k in page]}
        if start + self.page_size < len(keys):
            out["LastEvaluatedKey"] = {"code_hash": page[-1]}
        return out

    def redeem(self, code_hash, username, *, stamp=True, at=None):
        """What the ACCESS-8 PreSignUp burn does to the row."""
        it = self.items[code_hash]
        it["status"] = "used"
        it["used_at"] = int(at if at is not None else time.time())
        if stamp:
            it["used_by"] = admin_bp._redeemer_binding(username, TestConfig.INVITE_PEPPER)
        if "purge_at" in it:
            it["expires_at"] = it["purge_at"]


class GroupCheckingCognito(FakeCognito):
    """A pool that knows its groups (adding to, or listing, a missing one fails
    as Cognito does) and honours ``list_users(Filter='sub = "<sub>"')``."""

    def __init__(self, groups):
        super().__init__()
        self.pool_groups = set(groups)

    def _missing(self, op):
        return ClientError({"Error": {"Code": "ResourceNotFoundException",
                                      "Message": "no group"}}, op)

    def admin_add_user_to_group(self, UserPoolId, Username, GroupName):
        if GroupName not in self.pool_groups:
            raise self._missing("AdminAddUserToGroup")
        return super().admin_add_user_to_group(UserPoolId, Username, GroupName)

    def list_users_in_group(self, UserPoolId, GroupName, Limit=None, NextToken=None):
        if GroupName not in self.pool_groups:
            raise self._missing("ListUsersInGroup")
        return super().list_users_in_group(UserPoolId, GroupName, Limit, NextToken)

    def admin_get_user(self, UserPoolId, Username):
        # Like this pool (username_attributes = email): the e-mail is an alias.
        if Username not in self.users:
            for name, u in self.users.items():
                if u["attributes"].get("email") == Username:
                    Username = name
                    break
        return super().admin_get_user(UserPoolId, Username)

    def list_users(self, UserPoolId, Limit=None, PaginationToken=None, Filter=None):
        out = super().list_users(UserPoolId, Limit, PaginationToken)
        if Filter:
            want = Filter.split('"')[1]
            out["Users"] = [u for u in out["Users"]
                            if {"Name": "sub", "Value": want} in u["Attributes"]]
        return out


ALL_GROUPS = {G_ADMIN, G_WRITE, G_READ, G_HUMAN, G_CLIENT}


@pytest.fixture(params=_BACKENDS)
def japp(request):
    a = _build(request.param, enforced=True)
    a.config["COGNITO_USER_POOL_ID"] = POOL_ID
    a.config["INVITES_TABLE"] = "spec-test-invites"
    yield a
    a._teardown()


@pytest.fixture
def invites(monkeypatch):
    t = FakeInvites()
    monkeypatch.setattr(admin_bp, "_invites_table", lambda cfg: t)
    return t


@pytest.fixture(autouse=True)
def pool(monkeypatch):
    """The pool, with the senders in it (approve re-reads their standing).
    Autouse: no test here may reach a real Cognito."""
    fake = GroupCheckingCognito(ALL_GROUPS)
    for name, sub, groups in (("grantor", GRANTOR, {G_ADMIN, G_HUMAN}),
                              ("admin-human", ADMIN_HUMAN, {G_ADMIN, G_HUMAN}),
                              ("manager", MANAGER, {G_WRITE, G_HUMAN})):
        fake.add_user(name, email=f"{name}@studio.example", sub=sub, groups=groups)
    monkeypatch.setattr(admin_bp, "_cognito_client", lambda cfg: fake)
    return fake


@pytest.fixture
def toks(rsa_key):
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        "admin_human": _tok(rsa_key, ADMIN_HUMAN, [G_ADMIN, G_HUMAN]),
        "agent": _tok(rsa_key, AGENT_ADMIN, [G_ADMIN]),
        "manager": _tok(rsa_key, MANAGER, [G_WRITE, G_HUMAN]),
        "staff": _tok(rsa_key, STAFF, [G_WRITE, G_HUMAN]),
        "client": _tok(rsa_key, str(uuid.uuid4()), [G_CLIENT, G_HUMAN]),
    }


def _project(c, toks, members=()):
    slug = f"iv-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": slug, "name": "P"},
                  headers=toks["grantor"]).status_code == 201
    for sub, role in members:
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": role}, headers=toks["grantor"])
        assert r.status_code in (200, 201), r.get_json()
    return slug


def _client(japp, *slugs, archived=False):
    store = japp.storage
    with japp.app_context():
        cid = store.create_client({"name": f"C-{uuid.uuid4().hex[:6]}",
                                   "currency": "EUR"}).public_id
        for s in slugs:
            store.attach_client(s, cid)
        if archived:
            store.archive_client(cid)
    return cid


def _mint(c, tok, **body):
    body.setdefault("email", "new@example.com")
    return c.post(URL, json=body, headers=tok)


def _user(pool, email="new@example.com", verified=True, groups=()):
    username, sub = str(uuid.uuid4()), str(uuid.uuid4())
    pool.add_user(username, email=email, sub=sub, groups=groups)
    pool.users[username]["attributes"]["email_verified"] = "true" if verified else "false"
    return username, sub


def _approve(c, toks, username, **body):
    return c.post(f"/api/v1/admin/users/{username}/approve", json=body,
                  headers=toks["grantor"])


def _membership(japp, slug, sub):
    with japp.app_context():
        return japp.storage.get_membership(slug, sub)


def _link(japp, sub):
    with japp.app_context():
        return japp.storage.get_client_member(sub)


# --------------------------------------------------------------------------- #
# Config clamp (2e09b554) and schema validation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw,want", [
    (None, 14), ("30", 30), ("90", 90), ("91", 90), ("100000", 90), ("0", 1), ("-3", 1),
])
def test_invite_ttl_days_is_clamped(raw, want):
    assert invite_ttl_days(raw) == want


def test_invite_ttl_days_still_rejects_garbage():
    with pytest.raises(ValueError):
        invite_ttl_days("fourteen")


def test_mint_default_ttl_is_clamped_at_use(japp, invites, toks):
    japp.config["INVITE_TTL_DAYS"] = 365  # set past the env clamp
    c = japp.test_client()
    before = int(time.time())
    r = c.post(URL, json={}, headers=toks["grantor"])
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["expires_at"] <= int(time.time()) + INVITE_TTL_MAX_DAYS * 86400
    assert r.get_json()["expires_at"] >= before + INVITE_TTL_MAX_DAYS * 86400


@pytest.mark.parametrize("body,field", [
    ({"role": "staff", "project_slugs": ["a"], "email": None}, "email"),
    ({"role": "staff"}, "project_slugs"),
    ({"role": "staff", "project_slugs": []}, "project_slugs"),
    ({"role": "staff", "project_slugs": ["a", "a"]}, "project_slugs"),
    ({"role": "staff", "project_slugs": [f"p{i}" for i in range(21)]}, "project_slugs"),
    ({"role": "staff", "project_slugs": ["bad#slug"]}, "project_slugs"),
    ({"role": "staff", "project_slugs": ["a"], "client_id": str(uuid.uuid4())}, "client_id"),
    ({"role": "client"}, "client_id"),
    ({"role": "client", "client_id": str(uuid.uuid4()).upper()}, "client_id"),
    ({"role": "client", "client_id": str(uuid.uuid4()), "project_slugs": ["a"]}, "project_slugs"),
    ({"project_slugs": ["a"]}, "project_slugs"),
    ({"client_id": str(uuid.uuid4())}, "client_id"),
    ({"role": "admin", "project_slugs": ["a"]}, "role"),
    ({"role": "reader", "project_slugs": ["a"]}, "role"),
    ({"role": "staff", "project_slugs": ["a"], "approved": True}, "approved"),
])
def test_role_invite_shape_is_validated(japp, invites, toks, body, field):
    body = {"email": "x@example.com", **body}
    r = japp.test_client().post(URL, json=body, headers=toks["grantor"])
    assert r.status_code == 422, r.get_json()
    assert field in r.get_json()["errors"]["json"], r.get_json()
    assert invites.items == {}


# --------------------------------------------------------------------------- #
# Mint authorization
# --------------------------------------------------------------------------- #
def test_admin_mints_staff_invite_binding_project_instances(japp, invites, toks):
    c = japp.test_client()
    a, b = _project(c, toks), _project(c, toks)
    r = _mint(c, toks["grantor"], role="staff", project_slugs=[a, b])
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    assert (body["role"], body["project_slugs"], body["client_id"]) == ("staff", [a, b], None)
    assert body["email_bound"] is True
    row = next(iter(invites.items.values()))
    with japp.app_context():
        pids = [japp.storage.get_project(s).public_id for s in (a, b)]
    assert row["project_public_ids"] == pids
    assert (row["invited_by"], row["invited_as"]) == (GRANTOR, "admin")
    # The listing shows the grant (never the sender).
    listed = c.get(URL, headers=toks["grantor"]).get_json()
    assert listed[0]["role"] == "staff" and listed[0]["project_slugs"] == [a, b]
    assert "invited_by" not in listed[0]


def test_plain_invite_unchanged_and_still_admin_only(japp, invites, toks):
    c = japp.test_client()
    r = c.post(URL, json={}, headers=toks["agent"])          # an admin agent
    assert r.status_code == 201
    assert r.get_json()["role"] is None
    assert c.post(URL, json={}, headers=toks["manager"]).status_code == 403


def test_agent_and_api_less_callers_cannot_send_role_invites(japp, invites, toks):
    c = japp.test_client()
    p = _project(c, toks)
    r = _mint(c, toks["agent"], role="staff", project_slugs=[p])
    assert r.status_code == 403
    assert "Only a person" in r.get_json()["message"]
    assert invites.items == {}
    assert _mint(c, toks["client"], role="staff", project_slugs=[p]).status_code == 404


def test_manager_invites_staff_only_to_projects_they_manage(japp, invites, toks):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    q = _project(c, toks, members=[(MANAGER, "staff")])
    r = _mint(c, toks["manager"], role="staff", project_slugs=[p])
    assert r.status_code == 201, r.get_json()
    assert next(iter(invites.items.values()))["invited_as"] == "manager"
    denied = _mint(c, toks["manager"], role="staff", project_slugs=[p, q])
    missing = _mint(c, toks["manager"], role="staff", project_slugs=[p, "no-such-proj"])
    assert denied.status_code == missing.status_code == 403
    assert denied.get_json() == missing.get_json()        # no existence oracle
    assert _mint(c, toks["staff"], role="staff", project_slugs=[q]).status_code == 403
    assert len(invites.items) == 1


def test_admin_naming_unknown_project_is_422(japp, invites, toks):
    r = _mint(japp.test_client(), toks["grantor"], role="staff", project_slugs=["nope-x"])
    assert r.status_code == 422
    assert invites.items == {}


def test_manager_invite_needs_admin_grantor(japp, invites, toks):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    for who in ("manager", "admin_human"):
        r = _mint(c, toks[who], role="manager", project_slugs=[p])
        assert r.status_code == 403, (who, r.get_json())
    assert invites.items == {}
    assert _mint(c, toks["grantor"], role="manager", project_slugs=[p]).status_code == 201


def test_client_invite_needs_billing_on_every_attached_project(japp, invites, toks):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    q = _project(c, toks)                                  # MANAGER is not a member
    mine = _client(japp, p)
    shared = _client(japp, p, q)
    archived = _client(japp, p, archived=True)
    unattached = _client(japp)
    ok = _mint(c, toks["manager"], role="client", client_id=mine)
    assert ok.status_code == 201, ok.get_json()
    assert ok.get_json()["client_id"] == mine
    refusals = [
        _mint(c, toks["manager"], role="client", client_id=cid)
        for cid in (shared, archived, unattached, str(uuid.uuid4()))
    ]
    # A global admin (even the grantor) without billing on the project: no bypass.
    refusals.append(_mint(c, toks["admin_human"], role="client", client_id=mine))
    assert {r.status_code for r in refusals} == {422}
    assert len({str(r.get_json()) for r in refusals}) == 1
    assert refusals[0].get_json()["message"] == "Client not found."
    assert len(invites.items) == 1


# --------------------------------------------------------------------------- #
# Approval applies the grant
# --------------------------------------------------------------------------- #
def _redeemed(c, invites, pool, tok, *, email="new@example.com", verified=True, **body):
    """Mint, create the signing-up user, and redeem as the ACCESS-8 PreSignUp does."""
    r = _mint(c, tok, email=email, **body)
    assert r.status_code == 201, r.get_json()
    code_hash = r.get_json()["code_hash"]
    username, sub = _user(pool, email=email, verified=verified)
    invites.redeem(code_hash, username)
    return code_hash, username, sub


def _unchanged(japp, pool, username, sub, slug=None):
    assert pool.users[username]["groups"] == set()
    assert _link(japp, sub) is None
    if slug:
        assert _membership(japp, slug, sub) is None


def test_approve_applies_staff_grant_once(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    q = _project(c, toks, members=[(MANAGER, "manager")])
    h, username, sub = _redeemed(c, invites, pool, toks["manager"], role="staff", project_slugs=[p, q])
    listed = c.get(URL, headers=toks["grantor"]).get_json()
    row = next(i for i in listed if i["code_hash"] == h)
    assert row["awaiting_approval"] is True
    assert row["approve_by"] == invites.items[h]["approve_by"]
    invites.scans.clear()                                    # only the approve's scans below
    r = _approve(c, toks, username)
    assert r.status_code == 204, r.get_json()
    assert pool.users[username]["groups"] == {G_WRITE}
    for s in (p, q):
        m = _membership(japp, s, sub)
        assert (m.role, bool(m.billing)) == ("staff", False)
    assert invites.items[h]["applied_sub"] == sub and invites.items[h]["applied_at"]
    assert all(s.get("ConsistentRead") is True for s in invites.scans)
    assert h not in [i["code_hash"] for i in c.get(URL, headers=toks["grantor"]).get_json()]
    # A later re-approve never re-grants an applied invite.
    with japp.app_context():
        japp.storage.remove_member(p, sub)
    assert _approve(c, toks, username).status_code == 204
    assert _membership(japp, p, sub) is None


def test_approve_keeps_an_existing_membership(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    h, username, sub = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    with japp.app_context():
        japp.storage.add_member(p, sub, "Ana", "admin")
    assert _approve(c, toks, username).status_code == 204
    m = _membership(japp, p, sub)
    assert (m.role, m.principal_name) == ("admin", "Ana")
    assert invites.items[h].get("applied_at")


def test_approve_applies_manager_grant_with_write_group_and_human(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    _h, username, sub = _redeemed(c, invites, pool, toks["grantor"], role="manager", project_slugs=[p])
    assert _approve(c, toks, username, group=G_WRITE, human=True).status_code == 204
    assert _membership(japp, p, sub).role == "manager"
    assert pool.users[username]["groups"] == {G_WRITE, G_HUMAN}


def test_approve_applies_client_grant_with_client_group_only(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid = _client(japp, p)
    h, username, sub = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid)
    r = _approve(c, toks, username, human=True)
    # Pinned verbatim: the dashboard (ACCESS-10, ui/src/pages/AdminPage.tsx
    # isClientContactRefusal) offers "Approve as client contact" on this exact text.
    assert r.status_code == 409
    assert r.get_json()["message"] == (
        "This user is a client contact; do not mark them human. Approve without 'human'.")
    _unchanged(japp, pool, username, sub)
    assert _approve(c, toks, username).status_code == 204
    assert pool.users[username]["groups"] == {G_CLIENT}
    assert _link(japp, sub).client_id == cid
    assert _membership(japp, p, sub) is None
    assert invites.items[h]["applied_sub"] == sub
    rows = c.get("/api/v1/admin/users", headers=toks["grantor"]).get_json()
    assert next(u for u in rows if u["username"] == username)["status"] == "active"
    # Re-approving a client contact keeps them a client.
    pool.users[username]["groups"].clear()
    assert _approve(c, toks, username).status_code == 204
    assert pool.users[username]["groups"] == {G_CLIENT}


def test_unverified_email_still_gets_its_own_grant(japp, invites, pool, toks):
    # The grant follows the account that redeemed it, not its current address,
    # so un-verifying the e-mail cannot steer a client contact into a reader.
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid = _client(japp, p)
    _h, username, sub = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid)
    pool.users[username]["attributes"].update(email="elsewhere@example.com", email_verified="false")
    assert _approve(c, toks, username).status_code == 204
    assert pool.users[username]["groups"] == {G_CLIENT}
    assert _link(japp, sub).client_id == cid


def test_client_group_comes_from_config(japp, invites, pool, toks):
    japp.config["AUTH_GROUP_CLIENT"] = "lookhere-clients"
    pool.pool_groups.add("lookhere-clients")
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid = _client(japp, p)
    _h, username, _sub = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid)
    assert _approve(c, toks, username).status_code == 204
    assert pool.users[username]["groups"] == {"lookhere-clients"}


def test_client_invite_is_refused_while_the_group_is_missing(japp, invites, pool, toks):
    pool.pool_groups.discard(G_CLIENT)
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid = _client(japp, p)
    r = _mint(c, toks["manager"], role="client", client_id=cid)
    assert r.status_code == 503
    assert "aws_cognito_user_group.clients" in r.get_json()["message"]
    assert invites.items == {}


def test_missing_client_group_at_approve_is_503_and_converges(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid = _client(japp, p)
    h, username, sub = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid)
    pool.pool_groups.discard(G_CLIENT)              # removed after the mint
    r = _approve(c, toks, username)
    assert r.status_code == 503 and G_CLIENT in r.get_json()["message"]
    _unchanged(japp, pool, username, sub)            # checked before any write
    assert "applied_at" not in invites.items[h] and "voided_at" not in invites.items[h]
    pool.pool_groups.add(G_CLIENT)
    assert _approve(c, toks, username).status_code == 204
    assert pool.users[username]["groups"] == {G_CLIENT}
    assert _link(japp, sub).client_id == cid


@pytest.mark.parametrize("case", ["group_sent", "has_perm_group"])
def test_client_grant_refusals_change_nothing(japp, invites, pool, toks, case):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid = _client(japp, p)
    h, username, sub = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid)
    if case == "has_perm_group":
        pool.users[username]["groups"].add(G_READ)
    body = {"group": G_READ} if case == "group_sent" else {}
    r = _approve(c, toks, username, **body)
    assert r.status_code == 409, r.get_json()
    assert G_CLIENT not in pool.users[username]["groups"]
    assert _link(japp, sub) is None
    assert "applied_at" not in invites.items[h] and "voided_at" not in invites.items[h]


def test_staff_grant_refused_for_a_client_contact(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    cid = _client(japp, p)
    h, username, sub = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    with japp.app_context():
        japp.storage.add_client_member(cid, sub)
    assert _approve(c, toks, username).status_code == 409
    assert _membership(japp, p, sub) is None
    assert pool.users[username]["groups"] == set()
    assert invites.items[h]["voided_at"]
    assert _approve(c, toks, username).status_code == 204       # never blocks: client path
    assert pool.users[username]["groups"] == {G_CLIENT}
    assert _membership(japp, p, sub) is None


def test_staff_grant_with_conflicting_group_is_409(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    _h, username, sub = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    assert _approve(c, toks, username, group=G_READ).status_code == 409
    _unchanged(japp, pool, username, sub, p)


def test_recreated_project_voids_the_grant(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    h, username, sub = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    assert c.delete(f"/api/v1/projects/{p}", headers=toks["grantor"]).status_code in (200, 204)
    assert c.post("/api/v1/projects", json={"slug": p, "name": "again"},
                  headers=toks["grantor"]).status_code == 201
    r = _approve(c, toks, username)
    assert r.status_code == 409 and "re-created" in r.get_json()["message"]
    _unchanged(japp, pool, username, sub, p)
    assert invites.items[h]["voided_at"] and "applied_at" not in invites.items[h]
    # The voided grant never blocks: the next approve is a plain one.
    assert _approve(c, toks, username).status_code == 204
    assert pool.users[username]["groups"] == {G_READ}
    assert _membership(japp, p, sub) is None


@pytest.mark.parametrize("change", ["demoted", "not_grantor", "not_human", "disabled", "gone"])
def test_sender_who_lost_standing_grants_nothing(japp, invites, pool, toks, change):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid = _client(japp, p)
    staff = _redeemed(c, invites, pool, toks["manager"], role="staff", project_slugs=[p])
    contact = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid,
                        email="contact@example.com")
    boss = _redeemed(c, invites, pool, toks["grantor"], role="manager", project_slugs=[p],
                     email="boss@example.com")
    if change == "demoted":
        r = c.post(f"/api/v1/projects/{p}/members",
                   json={"principal_sub": MANAGER, "role": "staff", "billing": False},
                   headers=toks["grantor"])
        assert r.status_code == 200, r.get_json()
        refused = [staff, contact]
    elif change == "not_grantor":
        japp.config["BILLING_GRANTOR_SUBS"] = frozenset()
        refused = [boss]
    elif change == "not_human":
        pool.users["manager"]["groups"].discard(G_HUMAN)
        pool.users["grantor"]["groups"].discard(G_HUMAN)
        refused = [staff, contact, boss]
    elif change == "disabled":
        pool.users["manager"]["enabled"] = False
        refused = [staff, contact]
    else:
        del pool.users["grantor"]
        refused = [boss]
    for h, username, sub in refused:
        r = _approve(c, toks, username)
        assert r.status_code == 409, (change, r.get_json())
        assert "can no longer grant it" in r.get_json()["message"]
        _unchanged(japp, pool, username, sub, p)
        assert invites.items[h]["voided_at"]


def test_archived_or_taken_client_voids_the_grant(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid, other = _client(japp, p), _client(japp, p)
    h1, u1, s1 = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid)
    h2, u2, s2 = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid,
                           email="two@example.com")
    with japp.app_context():
        japp.storage.add_client_member(other, s2)            # linked elsewhere
    assert _approve(c, toks, u2).status_code == 409
    assert _link(japp, s2).client_id == other and invites.items[h2]["voided_at"]
    with japp.app_context():
        japp.storage.archive_client(cid)
    r = _approve(c, toks, u1)
    assert r.status_code == 409 and "archived" in r.get_json()["message"]
    _unchanged(japp, pool, u1, s1)
    # A voided client grant still confines: the re-approve is the client group, no link.
    assert _approve(c, toks, u1).status_code == 204
    assert pool.users[u1]["groups"] == {G_CLIENT} and _link(japp, s1) is None


def test_a_deleted_users_grant_never_reaches_a_new_account(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    h, old_user, _old_sub = _redeemed(c, invites, pool, toks["grantor"], role="manager",
                                      project_slugs=[p])
    assert c.delete(f"/api/v1/admin/users/{old_user}", headers=toks["grantor"]).status_code == 204
    new_user, new_sub = _user(pool)                      # same address, via a plain route
    assert _approve(c, toks, new_user).status_code == 204
    assert pool.users[new_user]["groups"] == {G_READ}
    assert _membership(japp, p, new_sub) is None
    assert "applied_at" not in invites.items[h]


def test_reinvite_after_delete_applies_only_the_new_invite(japp, invites, pool, toks):
    c = japp.test_client()
    p, q = _project(c, toks), _project(c, toks)
    _ha, old_user, _ = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    del pool.users[old_user]
    hb, new_user, new_sub = _redeemed(c, invites, pool, toks["grantor"], role="staff",
                                      project_slugs=[q])
    assert _approve(c, toks, new_user).status_code == 204
    assert _membership(japp, q, new_sub).role == "staff"
    assert _membership(japp, p, new_sub) is None
    assert invites.items[hb]["applied_sub"] == new_sub


def test_late_approval_is_refused_and_voids(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid = _client(japp, p)
    hs, us, ss = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    hc, uc, sc = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid,
                           email="contact@example.com")
    for h in (hs, hc):
        assert invites.items[h]["expires_at"] == invites.items[h]["purge_at"]   # kept on burn
        invites.items[h]["approve_by"] = int(time.time()) - 1
    for u, s in ((us, ss), (uc, sc)):
        r = _approve(c, toks, u)
        assert r.status_code == 409 and "not approved in time" in r.get_json()["message"]
        _unchanged(japp, pool, u, s, p)
    assert _approve(c, toks, us).status_code == 204
    assert pool.users[us]["groups"] == {G_READ}              # plain, and said so first
    assert _approve(c, toks, uc).status_code == 204
    assert pool.users[uc]["groups"] == {G_CLIENT}            # still a client, no client
    assert _link(japp, sc) is None


def test_unstamped_burn_near_creation_fails_closed(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    r = _mint(c, toks["grantor"], role="staff", project_slugs=[p])
    h = r.get_json()["code_hash"]
    username, sub = _user(pool)
    pool.users[username]["created"] = dt.datetime.now(dt.timezone.utc)
    invites.redeem(h, username, stamp=False)                 # a PreSignUp without ACCESS-8
    r = _approve(c, toks, username)
    assert r.status_code == 409 and "cannot be tied" in r.get_json()["message"]
    _unchanged(japp, pool, username, sub, p)
    # Long before this account existed: not theirs, so a plain approval.
    invites.items[h]["used_at"] = int(time.time()) - 86400
    assert _approve(c, toks, username).status_code == 204
    assert pool.users[username]["groups"] == {G_READ}


def test_approve_by_email_alias_applies_the_grant(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks, members=[(MANAGER, "manager")])
    cid = _client(japp, p)
    _h, username, sub = _redeemed(c, invites, pool, toks["manager"], role="client", client_id=cid,
                                  email="alias@example.com")
    assert _approve(c, toks, "alias@example.com").status_code == 204
    assert pool.users[username]["groups"] == {G_CLIENT}     # on the canonical user
    assert _link(japp, sub).client_id == cid


def test_stamped_row_for_another_account_near_creation_fails_closed(japp, invites, pool, toks):
    # A userName that differs from the Username (or any identity mismatch) is a
    # loud 409, never a silent plain approval.
    c = japp.test_client()
    p = _project(c, toks)
    r = _mint(c, toks["grantor"], role="staff", project_slugs=[p])
    h = r.get_json()["code_hash"]
    username, sub = _user(pool)
    pool.users[username]["created"] = dt.datetime.now(dt.timezone.utc)
    invites.redeem(h, "new@example.com")                     # stamped over something else
    r = _approve(c, toks, username)
    assert r.status_code == 409 and "cannot be tied" in r.get_json()["message"]
    _unchanged(japp, pool, username, sub, p)


def test_isolation_off_at_approve_is_503_and_voids_nothing(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    h, username, sub = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    japp.config["PROJECT_ISOLATION_ENFORCED"] = False
    r = _approve(c, toks, username)
    assert r.status_code == 503 and "PROJECT_ISOLATION_ENFORCED" in r.get_json()["message"]
    _unchanged(japp, pool, username, sub, p)
    assert "voided_at" not in invites.items[h]
    japp.config["PROJECT_ISOLATION_ENFORCED"] = True       # config fixed: the same approve works
    assert _approve(c, toks, username).status_code == 204
    assert _membership(japp, p, sub).role == "staff"


def test_crash_after_group_add_only_stamps(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    h, username, sub = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    pool.users[username]["groups"].add(G_WRITE)               # a previous approve got this far
    assert _approve(c, toks, username).status_code == 204
    assert _membership(japp, p, sub) is None                  # nothing re-written
    assert invites.items[h]["applied_sub"] == sub


def test_lost_stamp_race_is_harmless(japp, invites, pool, toks):
    c = japp.test_client()
    p = _project(c, toks)
    _h, username, sub = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    invites.fail_stamp = True
    assert _approve(c, toks, username).status_code == 204
    assert _membership(japp, p, sub).role == "staff"


def test_scan_pages_and_is_capped(japp, invites, pool, toks, monkeypatch):
    c = japp.test_client()
    p = _project(c, toks)
    for i in range(5):
        invites.items[f"filler-{i}"] = {"code_hash": f"filler-{i}", "status": "active"}
    _h, username, sub = _redeemed(c, invites, pool, toks["grantor"], role="staff", project_slugs=[p])
    invites.page_size = 2
    assert _approve(c, toks, username).status_code == 204
    assert _membership(japp, p, sub).role == "staff"
    assert any("ExclusiveStartKey" in s for s in invites.scans)
    monkeypatch.setattr(admin_bp, "_MAX_INVITE_SCAN_PAGES", 2)
    other, _osub = _user(pool, email="other@example.com")
    r = _approve(c, toks, other)
    assert r.status_code == 503
    assert pool.users[other]["groups"] == set()


def test_pepper_is_needed_only_when_role_invites_exist(japp, invites, pool, toks):
    japp.config["INVITE_PEPPER"] = ""
    c = japp.test_client()
    agent, _ = _user(pool, email="bot@agents.example")
    assert _approve(c, toks, agent, group=G_WRITE).status_code == 204   # no role rows yet
    invites.items["x"] = {"code_hash": "x", "status": "used", "role": "staff"}
    person, _ = _user(pool)
    r = _approve(c, toks, person)
    assert r.status_code == 503 and "INVITE_PEPPER" in r.get_json()["message"]
    assert pool.users[person]["groups"] == set()


def test_plain_approval_unchanged_without_invites_table(japp, monkeypatch, pool, toks):
    monkeypatch.setattr(admin_bp, "_invites_table", lambda cfg: None)
    username, _sub = _user(pool)
    assert _approve(japp.test_client(), toks, username, group=G_WRITE).status_code == 204
    assert pool.users[username]["groups"] == {G_WRITE}


def test_role_invites_need_project_isolation(japp, invites, toks):
    japp.config["PROJECT_ISOLATION_ENFORCED"] = False
    c = japp.test_client()
    p = _project(c, toks)
    r = _mint(c, toks["grantor"], role="staff", project_slugs=[p])
    assert r.status_code == 409 and "PROJECT_ISOLATION_ENFORCED" in r.get_json()["message"]
    assert invites.items == {}


def test_test_config_pepper_is_long_enough():
    assert len(TestConfig.INVITE_PEPPER) >= admin_bp.INVITE_PEPPER_MIN_LEN
