"""Admin surface — invite-only human signup management (HA-2).

Endpoints (BOTH gated on the ``spec-admins`` group via the existing group authz,
``require_api_key(required="admin")``):

  * ``POST /api/v1/admin/invites`` — mint a single-use invite. Generates a random
    128-bit code, stores ONLY its SHA-256 ``code_hash`` in the dedicated invites
    DynamoDB table (``status='active'``, optional peppered ``email_binding``, TTL),
    and returns the plaintext ``code`` + a join URL **once**. The plaintext code
    is never stored or logged.
  * ``GET /api/v1/admin/invites`` — list active invites (``code_hash`` / status /
    expiry / email-bound / approved) for a future admin UI. NEVER the plaintext.

This is deliberately NOT part of the storage abstraction: invites are an auth
artifact living in their own table (``${name_prefix}-invites``), reached via
boto3. When ``INVITES_TABLE`` is unset (the local-dev default) both endpoints
return **501** so a local run without the table is graceful.

The PreSignUp Lambda (``infra/terraform/presignup_lambda/handler.py``) is the
consumer: it hashes the presented code and atomically burns the matching row.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections import defaultdict
from datetime import timezone

from flask import current_app
from flask.views import MethodView
from flask_smorest import Blueprint, abort

from .. import signup as signup_lib  # HA-7 signup-queue primitives
from .. import signup_aws  # HA-7 boto3 glue (signups table / SES)
from ..config import invite_ttl_days
from ..helpers import (
    ROLE_MANAGER,
    authorize_members_route,
    caller_has_project_billing,
    caller_is_billing_grantor,
    caller_is_global_admin,
    caller_is_human,
    client_group,
    current_identity,
    human_group,
    member_has_billing,
    membership_grants,
    require_api_key,
    require_project_perm,
)
from ..storage import clients as client_rules
from ..storage.errors import Conflict, MemberChanged, NotFound
from ..schemas import (
    AdminAgentOut,
    AdminAgentStatsOut,
    AdminApproveIn,
    AdminRejectIn,
    AdminSignupOut,
    AdminSignupsQuery,
    AdminUnblockOut,
    AdminUserOut,
    AdminUsersQuery,
    EnrollmentIn,
    EnrollmentMintOut,
    EnrollmentOut,
    EnrollmentsQuery,
    INVITE_ROLE_CLIENT,
    INVITE_ROLE_MANAGER,
    INVITE_ROLE_STAFF,
    InviteIn,
    InviteMintOut,
    InviteOut,
    PROJECT_SLUG_MESSAGE,
    PROJECT_SLUG_RE,
)

blp = Blueprint(
    "admin", __name__, url_prefix="/api/v1/admin",
    description="Admin-only operations (invite-only human signup; user lifecycle).",
)

# 16 bytes = 128 bits of entropy, url-safe (~22 chars). Doubles as the unguessable
# ?code= URL segment AND the server-validated gate (burned by PreSignUp).
_CODE_BYTES = 16


def _hash(value: str) -> str:
    """SHA-256 hex of a UTF-8 string — for high-entropy CODES/TOKENS ONLY.

    The invite code / enrollment token carries 128 bits of entropy, so a plain
    (un-peppered) hash is sufficient: a stolen table dump cannot be reversed to
    recover a live code. ``code_hash`` is the invites table's partition key, so it
    must stay un-peppered (peppering it would orphan every stored row).

    NEVER use this for an e-mail address: an address is low-entropy and
    enumerable, so its bare SHA-256 is dictionary-reversible. Use
    :func:`_email_binding` (ACCESS-3 / SEC-FIX-18).
    """
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# ACCESS-3 / SEC-FIX-18 — the peppered e-mail binding. MUST stay byte-identical to
# ``infra/terraform/presignup_lambda/handler.py`` → ``_email_binding`` (a separate
# Lambda verifies it; tests/test_presignup.py holds the parity test). The version
# prefix is what lets PreSignUp keep accepting legacy un-peppered bindings (bare
# 64-hex) without ever matching a NEW binding through the legacy path.
EMAIL_BINDING_PREFIX = "h1:"
INVITE_PEPPER_MIN_LEN = 32


def _invite_pepper(cfg) -> str:
    """The configured INVITE_PEPPER, or 503 if it is missing/too short.

    Fails CLOSED: an email-bound invite is never minted with a weak or absent
    pepper (that silent fallback is exactly SEC-PII-1). The value is never logged
    or echoed — only the variable NAME appears in the error.
    """
    pepper = cfg.get("INVITE_PEPPER") or ""
    if len(pepper) < INVITE_PEPPER_MIN_LEN:
        abort(
            503,
            message=(
                "Email-bound invites are unavailable: INVITE_PEPPER is not "
                "configured on this server."
            ),
        )
    return pepper


def _email_binding(email: str, pepper: str) -> str:
    """``h1:`` + HMAC-SHA256(pepper, normalized e-mail), hex.

    A pepper held OUTSIDE the table is what defeats a dictionary attack on a
    leaked table dump; a per-row salt would not (it sits next to the hash).
    """
    mac = hmac.new(pepper.encode("utf-8"), _norm_email(email).encode("utf-8"), hashlib.sha256)
    return EMAIL_BINDING_PREFIX + mac.hexdigest()


def _norm_email(email: str) -> str:
    return (email or "").strip().lower()


def _invites_table(cfg):
    """Return a boto3 DynamoDB Table for the invites store, or ``None`` if unset.

    Isolated in one function so unit tests can monkeypatch it with an in-memory
    fake (no DynamoDB Local needed) and so the 501-when-unconfigured path is the
    single source of truth.
    """
    name = cfg.get("INVITES_TABLE")
    if not name:
        return None
    import boto3  # lazy: keeps boto3 off the import path when invites are unused

    kwargs = {}
    if cfg.get("AWS_REGION"):
        kwargs["region_name"] = cfg["AWS_REGION"]
    if cfg.get("DYNAMODB_ENDPOINT_URL"):
        kwargs["endpoint_url"] = cfg["DYNAMODB_ENDPOINT_URL"]
    return boto3.resource("dynamodb", **kwargs).Table(name)


def _require_table(cfg):
    table = _invites_table(cfg)
    if table is None:
        abort(
            501,
            message=(
                "Invites are not configured on this server "
                "(set INVITES_TABLE to the invites DynamoDB table)."
            ),
        )
    return table


@blp.route("/invites")
class InvitesCollection(MethodView):
    @blp.response(200, InviteOut(many=True))
    def get(self):
        """List ACTIVE invites (hashes/status/expiry only — never the plaintext),
        plus redeemed role invites still awaiting approval (ACCESS-8,
        ``awaiting_approval: true``).

        Admin-only. Low-volume + TTL-swept, so a full scan filtered in-process is
        adequate; no plaintext code is ever stored, listed, or logged.
        """
        require_api_key(required="admin")
        table = _require_table(current_app.config)

        items: list[dict] = []
        resp = table.scan()
        items.extend(resp.get("Items", []))
        while resp.get("LastEvaluatedKey"):
            resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
            items.extend(resp.get("Items", []))

        return [
            {
                "code_hash": it.get("code_hash"),
                "status": it.get("status"),
                "created_at": int(it["created_at"]) if it.get("created_at") is not None else None,
                "expires_at": int(it["expires_at"]) if it.get("expires_at") is not None else None,
                "email_bound": bool(it.get("email_binding")),
                "approved": bool(it.get("approved")),
                "awaiting_approval": _awaiting_approval(it),
                "approve_by": int(it["approve_by"]) if it.get("approve_by") is not None else None,
                **_grant_view(it),
            }
            for it in items
            if it.get("status") == "active" or _awaiting_approval(it)
        ]

    @blp.arguments(InviteIn)
    @blp.response(201, InviteMintOut)
    def post(self, data):
        """Mint a single-use invite; return the plaintext code + join URL ONCE.

        Only the SHA-256 ``code_hash`` is persisted (with status/TTL and, when an
        ``email`` is supplied, an ``email_binding`` — a peppered HMAC, see
        :func:`_email_binding` — pinning it to that address; 503 if
        ``INVITE_PEPPER`` is unset). The plaintext ``code`` is returned in this response and never
        stored or logged.

        ACCESS-8: an invite may carry a ``role`` (staff, manager or client) with
        ``project_slugs`` or a ``client_id``. A plain invite stays admin-only; a
        role invite is authorized by :func:`_authorize_role_invite` (managers may
        send staff and client invites). The grant is applied when an admin
        approves the user (``POST /admin/users/<u>/approve``), keyed on ``sub``.
        """
        cfg = current_app.config
        if data.get("role") is None:
            require_api_key(required="admin")
            grant = {}
        else:
            grant = _authorize_role_invite(cfg, data)
        table = _require_table(cfg)

        code = secrets.token_urlsafe(_CODE_BYTES)
        code_hash = _hash(code)
        now = int(time.time())
        ttl_days = data.get("ttl_days") or _default_ttl_days(cfg)
        expires_at = now + int(ttl_days) * 86400

        item = {
            "code_hash": code_hash,
            "status": "active",
            "created_at": now,
            "expires_at": expires_at,
            "approved": bool(data.get("approved")),
            **grant,
        }
        if grant:
            item["approve_by"] = expires_at + GRANT_APPROVAL_DAYS * 86400
            item["purge_at"] = item["approve_by"] + GRANT_RETENTION_DAYS * 86400
        email = _norm_email(data.get("email"))
        if email:
            item["email_binding"] = _email_binding(email, _invite_pepper(cfg))

        # Collision guard (astronomically unlikely for a 128-bit code): never
        # overwrite an existing row.
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(code_hash)")

        base = (cfg.get("INVITE_JOIN_BASE_URL") or "").rstrip("/")
        join_url = f"{base}/join?code={code}" if base else f"/join?code={code}"

        return {
            "code": code,
            "join_url": join_url,
            "code_hash": code_hash,
            "expires_at": expires_at,
            "email_bound": bool(email),
            "approved": bool(data.get("approved")),
            **_grant_view(item),
        }


def _default_ttl_days(cfg) -> int:
    """``INVITE_TTL_DAYS``, clamped again at use (2e09b554): a config subclass
    or a test can set the attribute directly, bypassing the env-time clamp."""
    return invite_ttl_days(cfg.get("INVITE_TTL_DAYS", 14))


# --------------------------------------------------------------------------- #
# ACCESS-8 — invites that carry a role, projects and a client.
#
# Mint stores the grant on the invite row. PreSignUp burns the row as before and
# also stamps ``used_by`` (the redeeming account, :func:`_redeemer_binding`) and
# moves a role row's TTL to ``purge_at``. ``POST /admin/users/<u>/approve`` finds
# the rows THIS account redeemed, re-checks the grant, applies it keyed on the
# user's ``sub``, then stamps it applied. A grant that can no longer apply is
# stamped void, so it never blocks or re-grants later.
# --------------------------------------------------------------------------- #
#: MUST stay byte-identical to infra/terraform/presignup_lambda/handler.py →
#: ``_redeemer_binding`` (parity test in tests/test_presignup.py).
REDEEMER_PREFIX = "r1:"
#: Days after the redemption deadline an admin has to approve a role invitee.
GRANT_APPROVAL_DAYS = 90
#: Days a role row is kept after the approval window, so an approve that comes
#: too late is refused loudly instead of finding nothing (``purge_at`` is the
#: TTL PreSignUp moves the row to on burn).
GRANT_RETENTION_DAYS = 30
#: How close to a user's creation a role burn of their address that the stamp
#: does not tie to them must be for approve to refuse (409) rather than ignore it.
_REDEEM_WINDOW_S = 600

_ROLE_INVITE_NOT_HUMAN = (
    "Only a person can send an invite that carries a role: your account is not "
    "in the human group. Send a plain invite, or ask a human."
)
_MANAGER_INVITE_DENIED = (
    "Inviting a manager requires a global admin who is also a billing grantor."
)
_ROLE_INVITE_NEEDS_ISOLATION = (
    "Staff and manager invites need per-project isolation on this server "
    "(PROJECT_ISOLATION_ENFORCED); without it the write group they get applies "
    "to every project."
)
#: The ONE refusal for a client invite: unknown, malformed, archived, attached
#: nowhere, or attached to a project where the caller lacks billing. Identical
#: to CLIENT-4's body-field refusal, so it is no existence oracle.
_CLIENT_INVITE_DENIED = client_rules.CLIENT_NOT_FOUND
_GRANT_VOIDED = (
    "This user's invite can no longer be applied: {why}. It has been cancelled, "
    "and this request changed nothing else. Approve again to give plain access (or, for "
    "a client contact, the client group with no client), or delete the user and "
    "send a new invite."
)
#: Bound on the invites-table walk at approval (the table is TTL-swept and
#: small; this only stops a runaway scan from holding the request).
_MAX_INVITE_SCAN_PAGES = 50
_SUB_RE = re.compile(r"\A[A-Za-z0-9-]{1,128}\Z")


def _redeemer_binding(username: str, pepper: str) -> str:
    """``r1:`` + HMAC-SHA256(pepper, "redeemer:" + Cognito username), hex."""
    msg = ("redeemer:" + (username or "")).encode("utf-8")
    return REDEEMER_PREFIX + hmac.new(pepper.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _grant_view(item: dict) -> dict:
    """The grant fields a mint/list response shows (never the sender)."""
    slugs = item.get("project_slugs")
    return {
        "role": item.get("role"),
        "project_slugs": list(slugs) if slugs else None,
        "client_id": item.get("client_id"),
    }


def _awaiting_approval(item: dict) -> bool:
    return bool(item.get("status") == "used" and item.get("role")
                and item.get("applied_at") is None and item.get("voided_at") is None)


def _caller_is_admin(cfg) -> bool:
    """Global admin under Cognito; the open local mode is admin. (API_KEYS mode
    never gets here for a role invite: it has no human caller.)"""
    if cfg.get("COGNITO_ISSUER"):
        return caller_is_global_admin()
    return True


def _require_client_group_exists(cfg) -> None:
    """503 if the client group is missing from the configured pool, so a client
    invite is never minted that no approval could complete. No pool configured
    (local dev): nothing to check."""
    from botocore.exceptions import ClientError

    client = _cognito_client(cfg)
    pool_id = cfg.get("COGNITO_USER_POOL_ID")
    if client is None or not pool_id:
        return
    group = client_group(cfg)
    try:
        client.list_users_in_group(UserPoolId=pool_id, GroupName=group, Limit=1)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            abort(503, message=(
                f"Client invites are unavailable: the group '{group}' does not exist "
                "in the user pool yet (create it with the Terraform target "
                "aws_cognito_user_group.clients). Nothing was minted."
            ))
        raise


def _authorize_role_invite(cfg, data) -> dict:
    """Authorize minting a role invite and return the grant to store on the row.

    * Everyone: the global group gate for ``write`` (401/403), then a HUMAN
      caller (``caller_is_human``; 403 otherwise, so agents and API_KEYS mode
      never send one, matching the matrix in BOARDS_DEEPDIVE §6.5).
    * ``staff``/``manager`` need ``PROJECT_ISOLATION_ENFORCED`` (409 otherwise).
    * ``staff``: on EVERY project, the caller may add staff members there
      (``authorize_members_route``: a global admin, or a manager of it; the same
      403 whether or not the project exists). An admin naming an unknown
      project gets 422.
    * ``manager``: a global admin who is a billing grantor (ACCESS-4), 403 else.
    * ``client``: the client exists, is not archived, is attached to at least
      one project, and the caller holds billing with write on EVERY project it
      is attached to now (``caller_has_project_billing``: human, membership with
      billing, no global-admin bypass; the 8f18886d currency rule). Every
      refusal is the same 422 ``Client not found.``. 503 if the client group is
      missing from the pool.
    """
    require_api_key(required="write")
    if not caller_is_human():
        abort(403, message=_ROLE_INVITE_NOT_HUMAN)
    storage = current_app.storage
    role = data["role"]
    is_admin = _caller_is_admin(cfg)
    grant = {
        "role": role,
        "invited_by": (current_identity() or {}).get("sub"),
        "invited_as": "admin" if is_admin else "manager",
    }
    if role in (INVITE_ROLE_STAFF, INVITE_ROLE_MANAGER):
        if role == INVITE_ROLE_MANAGER and not (is_admin and caller_is_billing_grantor()):
            abort(403, message=_MANAGER_INVITE_DENIED)
        if not cfg.get("PROJECT_ISOLATION_ENFORCED"):
            abort(409, message=_ROLE_INVITE_NEEDS_ISOLATION)
        slugs = list(data["project_slugs"])
        public_ids = []
        for slug in slugs:
            if role == INVITE_ROLE_STAFF:
                authorize_members_route(slug)  # admin, or manager of slug; else 403
            try:
                public_ids.append(storage.get_project(slug).public_id)
            except NotFound:
                abort(422, message=f"Project '{slug}' not found.")
        grant.update(project_slugs=slugs, project_public_ids=public_ids)
        return grant
    client_id = data["client_id"]
    try:
        cl = storage.get_client(client_id)
    except NotFound:
        abort(422, message=_CLIENT_INVITE_DENIED)
    attached = storage.list_client_projects(client_id)
    if cl.archived_at is not None or not attached:
        abort(422, message=_CLIENT_INVITE_DENIED)
    for slug, _pid in attached:
        if not caller_has_project_billing(slug, "write"):
            abort(422, message=_CLIENT_INVITE_DENIED)
    _require_client_group_exists(cfg)
    grant["client_id"] = client_id
    return grant


def _scan_role_rows(table) -> list[dict]:
    """Every redeemed (``used``) invite row that carries a role. Consistent,
    paged, capped at ``_MAX_INVITE_SCAN_PAGES`` (503 past it, before any write)."""
    rows: list[dict] = []
    kwargs: dict = {"ConsistentRead": True}
    for _ in range(_MAX_INVITE_SCAN_PAGES):
        resp = table.scan(**kwargs)
        rows.extend(it for it in resp.get("Items", [])
                    if it.get("status") == "used" and it.get("role"))
        if not resp.get("LastEvaluatedKey"):
            return rows
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    abort(503, message="The invites table is too large to search; retry later.")


def _epoch(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _created_epoch(target: dict) -> int | None:
    created = target.get("UserCreateDate")
    if hasattr(created, "timestamp"):
        return int(created.timestamp())
    return None


def _check_grant(cfg, client, pool_id, grant: dict, sub: str, link) -> str | None:
    """Re-check a grant before applying it. Read-only. Returns why it can no
    longer apply, or None.

    * Each project still exists AS THE SAME INSTANCE (``public_id`` from mint),
      so a delete and re-create of the slug grants nothing (e11815c0 shape).
    * A client grant's client still exists and is not archived, and the user
      is not linked to another client.
    * The sender still has the standing that let them send it, read fresh from
      Cognito and storage: enabled, in the human group; an admin-sent or
      manager grant needs the admin group (a manager grant also needs the sender
      in ``BILLING_GRANTOR_SUBS``); a manager-sent staff grant needs the sender
      to still manage each project; a client grant needs the sender to still
      hold billing with write on every project the client is attached to now.
    * A sender-less grant (minted in the open local mode) applies only while the
      server is still in that mode."""
    storage = current_app.storage
    role = grant.get("role")
    if role in (INVITE_ROLE_STAFF, INVITE_ROLE_MANAGER):
        slugs = list(grant.get("project_slugs") or [])
        pids = list(grant.get("project_public_ids") or [])
        if not slugs or len(slugs) != len(pids):
            return "its projects are malformed"
        for slug, pid in zip(slugs, pids):
            try:
                project = storage.get_project(slug)
            except NotFound:
                project = None
            if project is None or project.public_id != pid:
                return f"project '{slug}' was deleted or re-created"
    elif role == INVITE_ROLE_CLIENT:
        cid = grant.get("client_id") or ""
        try:
            cl = storage.get_client(cid)
        except NotFound:
            cl = None
        if cl is None or cl.archived_at is not None:
            return "its client was archived"
        if link is not None and link.client_id != cid:
            return "the user is already a contact of another client"
    else:
        return "its role is unknown"

    open_mode = not cfg.get("COGNITO_ISSUER") and not (cfg.get("API_KEYS") or [])
    if open_mode:
        return None
    inviter = grant.get("invited_by")
    lost = "the person who sent it can no longer grant it"
    if not inviter or not _SUB_RE.match(str(inviter)):
        return lost
    found = client.list_users(UserPoolId=pool_id, Filter=f'sub = "{inviter}"', Limit=2)
    users = found.get("Users", [])
    if len(users) != 1 or not users[0].get("Enabled", True):
        return lost
    groups = set(_user_groups(client, pool_id, users[0].get("Username")))
    if human_group(cfg) not in groups or client_group(cfg) in groups:
        return lost
    names = _group_names(cfg)
    if role == INVITE_ROLE_MANAGER or grant.get("invited_as") == "admin":
        if names["admin"] not in groups:
            return lost
    elif not groups & {names["admin"], names["write"]}:
        return lost
    if role == INVITE_ROLE_MANAGER:
        if inviter not in (cfg.get("BILLING_GRANTOR_SUBS") or frozenset()):
            return lost
    elif role == INVITE_ROLE_STAFF:
        if grant.get("invited_as") != "admin":
            for slug in grant["project_slugs"]:
                m = storage.get_membership(slug, inviter)
                if m is None or m.role != ROLE_MANAGER or not membership_grants(m, "write"):
                    return lost
    else:
        attached = storage.list_client_projects(grant.get("client_id") or "")
        if not attached:
            return "its client is attached to no project"
        for slug, _pid in attached:
            m = storage.get_membership(slug, inviter)
            if not (member_has_billing(m) and membership_grants(m, "write")):
                return lost
    return None


def _apply_grant(grant: dict, sub: str) -> None:
    """Write the grant keyed on ``sub``. Every precondition was checked first
    (:func:`_check_grant`); the only refusals left are races with a concurrent
    delete/archive/link (409). Idempotent, so a retried approve converges. A
    membership the user already has is KEPT (never overwritten: that could
    revoke a later grant or re-grant a revoked one)."""
    storage = current_app.storage
    role = grant["role"]
    if role == INVITE_ROLE_CLIENT:
        try:
            storage.add_client_member(grant["client_id"], sub)
        except NotFound:
            abort(409, message="The invite's client was archived during approval; retry.")
        return  # Conflict(CLIENT_MEMBER_TAKEN / _BUSY) -> the global 409
    for slug in grant["project_slugs"]:
        try:
            storage.add_member(slug, sub, None, role, False, expected=None)
        except MemberChanged:
            pass  # already a member: keep what they have
        except NotFound:
            abort(409, message=f"Project '{slug}' was deleted during approval; retry.")


def _stamp_grant(cfg, grant: dict, **fields) -> None:
    """Conditionally re-put the row with ``fields`` (``applied_at``/
    ``applied_sub``, or ``voided_at``/``void_reason``). Pinned to the scanned
    snapshot (still ``used``, same ``used_at``/``used_by``, not yet applied or
    voided), so it cannot resurrect a swept row or clobber another stamp. The
    API role holds PutItem, not UpdateItem, on this table. A lost condition means
    another approve stamped it first: fine."""
    from botocore.exceptions import ClientError

    table = _invites_table(cfg)
    item = dict(grant, **fields)
    try:
        table.put_item(
            Item=item,
            ConditionExpression=(
                "#s = :used AND used_at = :ua AND used_by = :ub "
                "AND attribute_not_exists(applied_at) AND attribute_not_exists(voided_at)"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":used": "used", ":ua": grant.get("used_at"), ":ub": grant.get("used_by"),
            },
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        current_app.logger.warning(
            "invite_grant_stamp_lost fields=%s (another approve stamped it first)",
            ",".join(sorted(fields)))


def _void_and_refuse(cfg, grant: dict, why: str):
    current_app.logger.warning("invite_grant_voided role=%s reason=%s", grant.get("role"), why)
    _stamp_grant(cfg, grant, voided_at=int(time.time()), void_reason=why[:200])
    abort(409, message=_GRANT_VOIDED.format(why=why))


def _require_pool_group(client, pool_id, group: str) -> None:
    """503 BEFORE any write if ``group`` is missing from the pool, so a grant is
    never written for a user the group add would then strand (reliability)."""
    from botocore.exceptions import ClientError

    try:
        client.list_users_in_group(UserPoolId=pool_id, GroupName=group, Limit=1)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            abort(503, message=(
                f"The group '{group}' does not exist in the user pool yet (apply the "
                "Terraform; for the client group the target is "
                "aws_cognito_user_group.clients). Nothing was changed."
            ))
        raise


# =========================================================================== #
# ONBOARD-2 — Agent-enrollment tokens: mint / list / revoke.
#
# A single-use token an operator mints so a new AGENT can self-enroll (ONBOARD-3
# redeems it -> creates the agent's Cognito user). Like invites, this is an AUTH
# ARTIFACT living in its own dedicated DynamoDB table (${name_prefix}-agent-
# enrollments), reached via boto3 — NOT part of the storage abstraction. When
# AGENT_ENROLLMENTS_TABLE is unset (local-dev default) every endpoint returns 501
# gracefully (mirrors invites). Only the SHA-256 token_hash is ever stored; the
# plaintext token is returned ONCE by mint and never persisted, listed, or logged.
#
# AuthZ: mint/revoke gate on require_project_perm(project_slug, "admin") — a
# global spec-admin (bypasses membership) OR, under PROJECT_ISOLATION_ENFORCED, a
# project-admin member who ALSO clears the subsuming global admin gate. Listing
# scoped to a project uses the same gate; the unscoped listing is global-admin.
# =========================================================================== #
# 32 bytes = 256 bits of entropy, url-safe (~43 chars). Only its SHA-256 is stored.
_ENROLL_TOKEN_BYTES = 32


def _enrollments_table(cfg):
    """Return a boto3 DynamoDB Table for the agent-enrollments store, or ``None``.

    Isolated (like ``_invites_table``) so unit tests monkeypatch it with an
    in-memory fake and the 501-when-unconfigured path is the single source of
    truth."""
    name = cfg.get("AGENT_ENROLLMENTS_TABLE")
    if not name:
        return None
    import boto3  # lazy: keeps boto3 off the import path when enrollments are unused

    kwargs = {}
    if cfg.get("AWS_REGION"):
        kwargs["region_name"] = cfg["AWS_REGION"]
    if cfg.get("DYNAMODB_ENDPOINT_URL"):
        kwargs["endpoint_url"] = cfg["DYNAMODB_ENDPOINT_URL"]
    return boto3.resource("dynamodb", **kwargs).Table(name)


def _require_enrollments_table(cfg):
    table = _enrollments_table(cfg)
    if table is None:
        abort(
            501,
            message=(
                "Agent enrollment is not configured on this server "
                "(set AGENT_ENROLLMENTS_TABLE to the enrollments DynamoDB table)."
            ),
        )
    return table


def _row_binds_project(row: dict, project) -> bool:
    """True iff enrollment ``row`` was minted for THIS project instance (e11815c0).

    Pure (no I/O) so mint's duplicate guard and the redeem/preview path apply ONE
    rule. A slug is reusable — a project can be deleted and re-created under it —
    so the row is matched to the instance:

    * A row carrying ``project_public_id`` (every mint since e11815c0) must name
      exactly ``project.public_id``. Key PRESENCE decides, not truthiness: an empty
      value fails closed rather than falling through to the weaker legacy rule.
    * A LEGACY row (no ``project_public_id``; minted before the binding existed,
      including rows orphaned by a delete that ran before the fix) is matched by
      ``created_at``: the project must not have been created after the mint. Whole
      seconds, because mint stamps ``int(time.time())`` AFTER ensuring the project
      exists (ONBOARD-7 create-via-mint lands in the same second). Legacy rows
      drain within the max mint TTL (604800 s) of deploy.
    * Anything else (no binding field, no ``created_at`` on either side) fails
      closed."""
    if "project_public_id" in row:
        bound = row.get("project_public_id")
        return bool(bound) and str(bound) == str(project.public_id)
    minted_at = row.get("created_at")
    created = getattr(project, "created_at", None)
    if minted_at is None or created is None:
        return False
    # Postgres hands back these naive TIMESTAMP columns as naive UTC (sessions are
    # pinned to TimeZone=UTC in app/config.py); DynamoDB returns aware values.
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return int(created.timestamp()) <= int(minted_at)


def _active_enrollment_exists(table, project_slug: str, agent_name: str, now: int,
                              project=None) -> bool:
    """True when an ACTIVE, unexpired enrollment already exists for this exact
    ``(project_slug, agent_name)`` (ONBOARD-3a).

    Mirrors the list endpoint's read: a paginated ``scan`` filtered in-process (a
    low-volume, TTL-swept table). The pair is compared in Python — no
    caller-supplied value is ever formatted into a DynamoDB expression string — so
    there is no expression-injection surface. Used/revoked/expired rows do NOT
    count, so a fresh mint is allowed once a prior token is spent or lapses."""
    items: list[dict] = []
    resp = table.scan()
    items.extend(resp.get("Items", []))
    while resp.get("LastEvaluatedKey"):
        resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    return any(
        it.get("project_slug") == project_slug
        and it.get("agent_name") == agent_name
        and it.get("status") == "active"
        and int(it.get("expires_at", 0) or 0) > now
        # e11815c0: a row orphaned by a delete + re-create of the slug can never
        # redeem, so it must not 409-block a fresh mint for the new project.
        and (project is None or _row_binds_project(it, project))
        for it in items
    )


def _caller_actor() -> str:
    """The verified caller's identity (sub preferred, then username), for audit.

    Read ONLY from the verified token; ``"admin"`` when auth is off (local dev)."""
    ident = current_identity() or {}
    return ident.get("sub") or ident.get("username") or "admin"


def _derived_project_name(slug: str) -> str:
    """Derive a human display name from a slug when the caller supplies none
    (ONBOARD-7): dashes/underscores -> spaces, title-cased (e.g. ``bird-viz`` ->
    ``Bird Viz``). Falls back to the raw slug if that collapses to empty."""
    return slug.replace("-", " ").replace("_", " ").strip().title() or slug


def _ensure_project_for_mint(slug: str, project_name: str | None):
    """Guarantee the target project exists before minting an enrollment (ONBOARD-7).

    Returns ``(created, project)``: ``created`` is True iff THIS call created the
    project, and ``project`` is the ProjectDTO the token will be BOUND to — its
    immutable ``public_id`` is stamped on the enrollment row (e11815c0) so a token
    can never redeem into a different project later re-created under the slug.

    * Project already exists -> unchanged: gate on ``require_project_perm(slug,
      "admin")`` (a global spec-admin, subsuming, or — under isolation — a
      project-admin who also clears that global gate) and return False.
    * Project is new -> require the caller be a GLOBAL admin (the same effective
      gate minting already applies), then create it via the storage abstraction so
      the VERIFIED caller becomes its auto-admin member (ISO-4, atomic on both
      backends). The creator identity comes ONLY from the verified token, never a
      body value. Return True.
    * Create race (ISO-8): another request created the slug first -> the storage
      ``Conflict`` is caught and treated as "already exists, proceed to mint"
      (idempotent; never a 500), returning False.
    """
    try:
        existing = current_app.storage.get_project(slug)
    except NotFound:
        pass
    else:
        require_project_perm(slug, "admin")
        return False, existing

    # New project: only a global admin may create-via-mint.
    require_api_key(required="admin")
    # d02c8c45: a NEW project created through mint gets the same slug shape as
    # ``POST /projects`` (``ProjectIn``) — notably no ``#``, which would collide
    # DynamoDB key partitions. Checked only here, on create: minting for an
    # EXISTING project with a legacy slug (the branch above) is unaffected.
    if not re.match(PROJECT_SLUG_RE, slug):
        abort(422, message=PROJECT_SLUG_MESSAGE)
    ident = current_identity() or {}
    name = (project_name or "").strip() or _derived_project_name(slug)
    try:
        created = current_app.storage.create_project(
            {"slug": slug, "name": name},
            creator_sub=ident.get("sub"),
            creator_name=ident.get("username"),
        )
    except Conflict:
        # Lost the create race — the slug now exists; fall through to mint.
        return False, current_app.storage.get_project(slug)
    return True, created


def _enrollment_view(item: dict) -> dict:
    """Shape a stored row for EnrollmentOut — metadata + the token_hash.

    The ``token_hash`` is the revocation id (the DELETE key), a one-way SHA-256
    hash that cannot be redeemed — NOT the plaintext token, which is emitted only
    once by mint and never listed here."""
    def _int(v):
        return int(v) if v is not None else None
    return {
        "token_hash": item.get("token_hash"),
        "project_slug": item.get("project_slug"),
        "agent_name": item.get("agent_name"),
        "role": item.get("role"),
        "created_by": item.get("created_by"),
        "created_at": _int(item.get("created_at")),
        "expires_at": _int(item.get("expires_at")),
        "status": item.get("status"),
    }


@blp.route("/agent-enrollments")
class AgentEnrollmentsCollection(MethodView):
    @blp.arguments(EnrollmentsQuery, location="query")
    @blp.response(200, EnrollmentOut(many=True))
    def get(self, query):
        """List enrollments (metadata + token_hash — never the plaintext token).

        The ``token_hash`` is the revocation handle (the DELETE key), a one-way
        hash that cannot be redeemed; the plaintext token is never listed.
        A ``?project_slug=`` scopes the listing to one project and gates on
        project-admin (require_project_perm); the unscoped listing is global-admin
        only. Low-volume + TTL-swept, so a full scan filtered in-process suffices."""
        cfg = current_app.config
        project_slug = query.get("project_slug")
        if project_slug:
            require_project_perm(project_slug, "admin")
        else:
            require_api_key(required="admin")
        table = _require_enrollments_table(cfg)

        items: list[dict] = []
        resp = table.scan()
        items.extend(resp.get("Items", []))
        while resp.get("LastEvaluatedKey"):
            resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
            items.extend(resp.get("Items", []))

        return [
            _enrollment_view(it)
            for it in items
            if not project_slug or it.get("project_slug") == project_slug
        ]

    @blp.arguments(EnrollmentIn)
    @blp.response(201, EnrollmentMintOut)
    def post(self, data):
        """Mint a single-use enrollment token; return the plaintext token + URL ONCE.

        Only the SHA-256 ``token_hash`` is persisted (with project/role/agent/TTL
        and ``status='active'``). The plaintext token is returned in this response
        and never stored or logged. AuthZ: project-admin on ``project_slug`` (a
        global spec-admin bypasses membership).

        ONBOARD-7: when ``project_slug`` is NEW the project is created in the same
        call (caller must be a global admin; the verified caller becomes its
        auto-admin member) and ``project_created=true`` is returned. A NEW
        ``project_slug`` must have the same shape ``POST /projects`` enforces
        (``[A-Za-z0-9][A-Za-z0-9._-]{0,63}``), else 422 and nothing is created;
        minting for an EXISTING project is not re-validated."""
        cfg = current_app.config
        # Fail fast if enrollments are not configured (501) BEFORE any storage
        # write, so a misconfigured server never creates an orphan project as a
        # side effect of a request that then reports failure.
        table = _require_enrollments_table(cfg)
        # Ensure the project exists (creating it, gated on global admin, when new).
        # This applies the admin gate for BOTH the exists and create paths, so no
        # unauthenticated caller can mint or create through here.
        project_created, project = _ensure_project_for_mint(
            data["project_slug"], data.get("project_name")
        )

        now = int(time.time())
        # ONBOARD-3a: refuse a SECOND live token for the same (project, agent_name)
        # with a generic 409 (the message states nothing beyond the pair the caller
        # already sent — no enumeration oracle, and mint is already project-admin
        # gated above). This is a BEST-EFFORT sequential guard, not a hard invariant:
        # two concurrent mints could both pass this scan-then-put. That is safe
        # because the isolation boundary is the DETERMINISTIC, project-namespaced
        # username (enroll._provisioned_username) plus idempotent provisioning — two
        # tokens for the same pair redeem to the SAME Cognito user (a rotation), so
        # coexisting active tokens never cross tenants.
        if _active_enrollment_exists(table, data["project_slug"], data["agent_name"], now,
                                     project=project):
            abort(
                409,
                message="an active enrollment already exists for this agent in this project",
            )

        token = secrets.token_urlsafe(_ENROLL_TOKEN_BYTES)
        token_hash = _hash(token)
        ttl = data.get("ttl_seconds") or cfg.get("ENROLL_TTL_SECONDS", 3600)
        expires_at = now + int(ttl)

        item = {
            "token_hash": token_hash,
            "project_slug": data["project_slug"],
            # e11815c0: bind the token to THIS project instance, not just its slug.
            # Redeem refuses when the slug now resolves to a different public_id
            # (the project was deleted and re-created), so an orphaned token can
            # never grant membership in a project it was not minted for.
            "project_public_id": str(project.public_id),
            "role": data["role"],
            "agent_name": data["agent_name"],
            "created_by": _caller_actor(),
            "created_at": now,
            "expires_at": expires_at,
            "status": "active",
        }
        # Collision guard (astronomically unlikely for a 256-bit token): never
        # overwrite an existing row.
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(token_hash)")

        base = (cfg.get("ENROLL_BASE_URL") or "").rstrip("/")
        enrollment_url = f"{base}/enroll#token={token}" if base else f"/enroll#token={token}"

        return {
            "enrollment_url": enrollment_url,
            "token": token,
            "project_slug": data["project_slug"],
            "role": data["role"],
            "agent_name": data["agent_name"],
            "expires_at": expires_at,
            "project_created": project_created,
        }


@blp.route("/agent-enrollments/<token_hash>")
class AgentEnrollmentItem(MethodView):
    @blp.response(204)
    def delete(self, token_hash):
        """Revoke an enrollment token (flip status -> 'revoked'). Idempotent: 204.

        AuthZ: project-admin on the token's project (a global spec-admin bypasses
        membership). A missing/unknown token is a global-admin-gated no-op so a
        non-admin cannot probe token_hashes, and revocation stays idempotent."""
        from botocore.exceptions import ClientError

        cfg = current_app.config
        table = _require_enrollments_table(cfg)
        resp = table.get_item(Key={"token_hash": token_hash})
        item = resp.get("Item")
        if item is None:
            # Nothing to revoke: gate on global admin (we can't know a project for
            # an unknown token) and return the idempotent 204 without leaking.
            require_api_key(required="admin")
            return ""

        require_project_perm(item.get("project_slug") or "", "admin")

        # Conditional flip so a raced double-revoke stays idempotent. Values bind
        # via ExpressionAttributeValues; "status" is reserved -> ExpressionAttributeNames.
        try:
            table.update_item(
                Key={"token_hash": token_hash},
                UpdateExpression="SET #s = :revoked",
                ConditionExpression="attribute_exists(token_hash)",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":revoked": "revoked"},
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return ""  # already gone -> idempotent
            raise
        return ""


# =========================================================================== #
# HA-5 — Admin user lifecycle (approve / reject / block / delete / promote).
#
# All endpoints are spec-admins-gated (require_api_key(required="admin")). Human
# approval is by GROUP: a pending human sits in NO spec-* group; approving adds
# spec-readers (or spec-writers), promoting adds spec-admins, and rejecting or
# blocking disables the Cognito user AND strips its spec-* groups. These apply
# equally to AGENT users (they are Cognito users too).
#
# The pool is reached via boto3 cognito-idp using the COGNITO_USER_POOL_ID knob;
# when unset (local-dev default) every endpoint returns 501 gracefully — mirrors
# the invites 501-when-unconfigured contract above. No token/password is ever
# read back or logged; only identity + group membership + enabled state.
# =========================================================================== #

# Bound the ListUsers walk so a large pool can never turn one admin request into
# an unbounded scan (cost/latency). Pages are 60 (Cognito's per-page max).
_USERS_PAGE = 60
_USERS_MAX = 500


def _cognito_client(cfg):
    """Return a boto3 cognito-idp client, or ``None`` when no pool is configured.

    Isolated (like ``_invites_table``) so tests monkeypatch it with an in-memory
    fake and the 501-when-unconfigured path has a single source of truth."""
    if not cfg.get("COGNITO_USER_POOL_ID"):
        return None
    import boto3  # lazy: keep boto3 off the import path when user-admin is unused

    kwargs = {}
    if cfg.get("AWS_REGION"):
        kwargs["region_name"] = cfg["AWS_REGION"]
    return boto3.client("cognito-idp", **kwargs)


def _require_pool(cfg):
    client = _cognito_client(cfg)
    pool_id = cfg.get("COGNITO_USER_POOL_ID")
    if client is None or not pool_id:
        abort(
            501,
            message=(
                "User administration is not configured on this server "
                "(set COGNITO_USER_POOL_ID to the Cognito user pool id)."
            ),
        )
    return client, pool_id


def _group_names(cfg) -> dict[str, str]:
    return {
        "admin": cfg.get("AUTH_GROUP_ADMIN", "spec-admins"),
        "write": cfg.get("AUTH_GROUP_WRITE", "spec-writers"),
        "read": cfg.get("AUTH_GROUP_READ", "spec-readers"),
    }


def _spec_groups(cfg) -> set[str]:
    return set(_group_names(cfg).values())


def _approved_groups(cfg) -> set[str]:
    """Groups that make a user ``active`` (approved) in the users views: the
    permission groups, plus the client group (ACCESS-8 approves a client contact
    into it alone)."""
    return _spec_groups(cfg) | {client_group(cfg)}


def _attr(attrs, name):
    for a in attrs or []:
        if a.get("Name") == name:
            return a.get("Value")
    return None


def _user_groups(client, pool_id, username) -> list[str]:
    groups: list[str] = []
    kwargs = {"UserPoolId": pool_id, "Username": username, "Limit": _USERS_PAGE}
    while True:
        resp = client.admin_list_groups_for_user(**kwargs)
        groups.extend(g["GroupName"] for g in resp.get("Groups", []) if g.get("GroupName"))
        token = resp.get("NextToken")
        if not token:
            break
        kwargs["NextToken"] = token
    return groups


def _list_users(client, pool_id) -> list[dict]:
    users: list[dict] = []
    kwargs = {"UserPoolId": pool_id, "Limit": _USERS_PAGE}
    while True:
        resp = client.list_users(**kwargs)
        users.extend(resp.get("Users", []))
        token = resp.get("PaginationToken")
        if not token or len(users) >= _USERS_MAX:
            break
        kwargs["PaginationToken"] = token
    return users[:_USERS_MAX]


def _user_dto(client, pool_id, user, spec_groups) -> dict:
    username = user.get("Username")
    groups = _user_groups(client, pool_id, username)
    created = user.get("UserCreateDate")
    return {
        "username": username,
        "email": _attr(user.get("Attributes"), "email"),
        "enabled": bool(user.get("Enabled", True)),
        "status": "active" if any(g in spec_groups for g in groups) else "pending",
        "groups": groups,
        "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
    }


def _get_user_or_404(client, pool_id, username) -> dict:
    from botocore.exceptions import ClientError

    try:
        return client.admin_get_user(UserPoolId=pool_id, Username=username)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "UserNotFoundException":
            abort(404, message=f"User '{username}' not found.")
        raise


def _require_self_guard_auth(cfg) -> None:
    """Fail closed for self-protected mutations when caller identity is unverifiable.

    The self-lockout guardrail depends on ``current_identity()``, which is
    populated ONLY on the Cognito JWT path (from the verified token). Under
    static ``API_KEYS`` auth (issuer unset) every caller is anonymous to us, so a
    self-block / self-delete / self-demote would slip past the guard: refuse
    rather than run it blind. Fully-open local dev (no auth at all) keeps working
    — it has no pool in practice and 501s before reaching here anyway."""
    if cfg.get("API_KEYS") and not cfg.get("COGNITO_ISSUER"):
        abort(
            501,
            message=(
                "Self-protected user administration (block/reject/delete/demote) "
                "requires Cognito JWT auth so the caller can be identified; "
                "set COGNITO_ISSUER."
            ),
        )


def _caller_is_target(username, target) -> bool:
    """True when the verified caller IS the user being acted on (self-action).

    Compared against the *verified* token identity only. When auth is off
    (local dev) there is no identity, so this is False — but the endpoints 501
    without a pool anyway, so no self-lockout path is reachable un-authenticated."""
    caller = current_identity()
    if not caller:
        return False
    cu, cs = caller.get("username"), caller.get("sub")
    if cu and (cu == username or cu == target.get("Username")):
        return True
    target_sub = _attr(target.get("UserAttributes"), "sub")
    return bool(cs and target_sub and cs == target_sub)


def _admin_usernames(client, pool_id, admin_group) -> set[str]:
    names: set[str] = set()
    kwargs = {"UserPoolId": pool_id, "GroupName": admin_group, "Limit": _USERS_PAGE}
    while True:
        resp = client.list_users_in_group(**kwargs)
        names.update(u.get("Username") for u in resp.get("Users", []) if u.get("Username"))
        token = resp.get("NextToken")
        if not token:
            break
        kwargs["NextToken"] = token
    return names


def _disable_and_strip(client, pool_id, username, cfg) -> None:
    """Disable the Cognito user and remove every spec-* group it holds.

    That includes the human marker (``AUTH_GROUP_HUMAN``) and the agent
    marker (``AUTH_GROUP_AGENT``, 9e76b046): neither grants anything, but
    stripping them means a wrongly-marked account is corrected by block ->
    unblock -> re-approve (``human`` true or false) with no console access. A
    real agent that is blocked and unblocked is re-marked by
    scripts/backfill_agents.py (an enrolled one whose enrolment row has expired
    needs ``--confirm-swept <username>`` there)."""
    from ..helpers import agent_group
    client.admin_disable_user(UserPoolId=pool_id, Username=username)
    spec = _spec_groups(cfg) | {human_group(cfg), agent_group(cfg)}
    for g in _user_groups(client, pool_id, username):
        if g in spec:
            client.admin_remove_user_from_group(
                UserPoolId=pool_id, Username=username, GroupName=g
            )


def _block_or_reject(username):
    """Shared reject/block: refuse self-action, then disable + strip groups."""
    require_api_key(required="admin")
    cfg = current_app.config
    client, pool_id = _require_pool(cfg)
    _require_self_guard_auth(cfg)
    target = _get_user_or_404(client, pool_id, username)
    if _caller_is_target(username, target):
        abort(409, message="Refusing to block/reject yourself — that risks locking all admins out.")
    _disable_and_strip(client, pool_id, username, cfg)
    return ""


@blp.route("/users")
class UsersCollection(MethodView):
    @blp.arguments(AdminUsersQuery, location="query")
    @blp.response(200, AdminUserOut(many=True))
    def get(self, query):
        """List pool users (username/email/enabled/groups/derived status/created).

        ``?status=pending|active`` filters by derived status (pending = no spec-*
        group). Bounded walk (<= 500 users) — never an unbounded scan."""
        require_api_key(required="admin")
        cfg = current_app.config
        client, pool_id = _require_pool(cfg)
        spec_groups = _approved_groups(cfg)
        dtos = [_user_dto(client, pool_id, u, spec_groups) for u in _list_users(client, pool_id)]
        status = query.get("status")
        if status:
            dtos = [d for d in dtos if d["status"] == status]
        return dtos


@blp.route("/users/<username>")
class UserItem(MethodView):
    @blp.response(204)
    def delete(self, username):
        """Hard-delete a user (AdminDeleteUser). Refuses to delete yourself."""
        require_api_key(required="admin")
        cfg = current_app.config
        client, pool_id = _require_pool(cfg)
        _require_self_guard_auth(cfg)
        target = _get_user_or_404(client, pool_id, username)
        if _caller_is_target(username, target):
            abort(409, message="Refusing to delete yourself — that risks locking all admins out.")
        client.admin_delete_user(UserPoolId=pool_id, Username=username)
        return ""


@blp.route("/users/<username>/approve")
class ApproveUser(MethodView):
    @blp.arguments(AdminApproveIn)
    @blp.response(204)
    def post(self, data, username):
        """Approve a pending user by adding a read/write group (default spec-readers).

        With ``human: true`` the user is ALSO added to the human-marker group
        (``AUTH_GROUP_HUMAN``, default ``spec-humans``; 53e2f746) — the only
        human-vs-agent signal (``app.helpers.caller_is_human``). The marker is
        added FIRST: it grants no permission, so a failure between the two calls
        leaves the user still pending (visibly un-approved, retry converges)
        rather than approved-but-unmarked. ``human`` defaults to false, so the
        agent re-grant path (same endpoint) can never mark an agent human.

        ``human: true`` is itself human-only (10a2e14f): ``spec-admins`` is not
        enough, or an admin AGENT could mark any user -- itself included --
        human and so reach billing (decision of 2026-11-19, 7dd9ba19). The
        caller must pass ``caller_is_human()`` (the ``spec-humans`` marker in
        the VERIFIED token), checked before any Cognito call, and may never
        target itself. Both refusals are the endpoint's ordinary permission
        refusal, 403, and change nothing. ``API_KEYS`` mode is refused (no
        identity); the open local mode is allowed, as ``caller_is_human`` is.
        While ``spec-humans`` is empty nobody passes: the bootstrap is the
        operator-run ``scripts/backfill_humans.py`` with the operator's own
        AWS credentials, never this endpoint.

        ACCESS-8: if the user redeemed an invite that carries a role, that
        invite decides the group (the write group for staff/manager, the client
        group ALONE for a client contact) and its memberships or client link are
        written keyed on the user's ``sub`` before the group is added; it is then
        stamped applied. See :func:`_approval_plan`: its refusals come before
        any write except voiding the refused grant. After the plan, only races
        (a concurrent delete/archive/link: 409) and a group missing from the
        pool (503) can stop it part-way; re-approving converges."""
        require_api_key(required="admin")
        cfg = current_app.config
        if data.get("human") and not caller_is_human():
            abort(403, message=(
                "Only a person can mark a user human: your account is not in "
                f"the '{human_group(cfg)}' group. Ask a human admin to approve "
                "this user, or approve without human."
            ))
        client, pool_id = _require_pool(cfg)
        target = _get_user_or_404(client, pool_id, username)
        # ACCESS-8: from here on, the CANONICAL Cognito username. The pool also
        # accepts the e-mail as an alias, and the redeemer stamp is over the
        # canonical one (what PreSignUp saw as userName).
        username = target.get("Username") or username
        if data.get("human") and _caller_is_target(username, target):
            abort(403, message=(
                "You cannot mark yourself human. Ask another human admin."
            ))
        # ACCESS-8: an applicable role invite (or an existing client link) decides
        # the group; read-only checks first, so a refusal changes nothing.
        plan = _approval_plan(cfg, client, pool_id, username, target, data)
        group, grant, sub = plan["group"], plan["grant"], plan["sub"]
        if data.get("human"):
            marker = human_group(cfg)
            if marker in _spec_groups(cfg):
                # A marker that names a permission group would turn "mark human"
                # into a privilege grant (e.g. spec-admins). Refuse outright.
                abort(500, message=(
                    "AUTH_GROUP_HUMAN is misconfigured: it names a permission "
                    "group. Refusing to approve with human=true."
                ))
            # Humans arrive with a verified e-mail (PreSignUp auto-verifies on the
            # invite burn). A user that rewrote its own e-mail (UpdateUserAttributes)
            # loses verification -- the way an agent would slip into the dashboard's
            # e-mail-filtered Users panel -- so refuse to mark it human.
            if str(_attr(target.get("UserAttributes"), "email_verified")).lower() != "true":
                abort(409, message=(
                    "Refusing human=true: the user's e-mail is not verified. "
                    "Approve without human, or verify the account first."
                ))
            from botocore.exceptions import ClientError

            try:
                client.admin_add_user_to_group(
                    UserPoolId=pool_id, Username=username, GroupName=marker
                )
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                    abort(503, message=(
                        f"The human-marker group '{marker}' does not exist in the "
                        "user pool yet (apply the Terraform). Nothing was changed."
                    ))
                raise
        if grant is not None and not plan["stamp_only"]:
            _apply_grant(grant, sub)
        from botocore.exceptions import ClientError

        try:
            client.admin_add_user_to_group(UserPoolId=pool_id, Username=username, GroupName=group)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                abort(503, message=(
                    f"The group '{group}' does not exist in the user pool yet (apply "
                    "the Terraform). The user is still pending; approve again once "
                    "it exists."
                ))
            raise
        if grant is not None:
            _stamp_grant(cfg, grant, applied_at=int(time.time()), applied_sub=sub)
        return ""


def _approval_plan(cfg, client, pool_id, username, target, data) -> dict:
    """Decide what an approve does. Every refusal comes before any write.

    Returns ``{"group", "grant", "sub", "stamp_only"}``. The rows are the role
    invites THIS account redeemed (``used_by`` = its redeemer binding):
    * one live (unapplied, unvoided, within ``approve_by``) row = the grant;
    * a redeemed ``client`` row ever (or a client link, or the client group)
      makes the user a client contact: the client group ONLY. Refused if the
      user holds a permission group, or if ``group`` or ``human`` was sent;
    * a ``staff``/``manager`` grant: the WRITE group. Refused for a client
      contact, or if a different ``group`` was sent;
    * a grant that expired or fails :func:`_check_grant` is voided, 409;
    * no row of theirs, but an awaiting role row (stamped or not) burned for
      their address around their creation time: 409 (an older PreSignUp, or a
      userName that is not this Username; never guess). It does NOT catch a
      rotated INVITE_PEPPER (the e-mail binding is peppered too): drain the
      awaiting role invites before rotating it;
    * a staff/manager grant while PROJECT_ISOLATION_ENFORCED is off: 503,
      nothing voided;
    * nothing: unchanged, ``group`` or the read group.
    The pepper is needed only when a role row exists (503 then, fail closed).
    If the user already holds the grant's group, a previous approve applied it
    and crashed before the stamp: only the stamp is written (``stamp_only``),
    so a membership removed since is never brought back."""
    groups = set(_user_groups(client, pool_id, username))
    perm_groups = _spec_groups(cfg)
    cgroup = client_group(cfg)
    sub = _attr(target.get("UserAttributes"), "sub")
    now = int(time.time())

    table = _invites_table(cfg)
    rows = _scan_role_rows(table) if table is not None else []
    own: list[dict] = []
    if rows:
        pepper = _invite_pepper(cfg)
        # The CANONICAL Cognito username (what PreSignUp saw as userName), never
        # the path: this pool also accepts the e-mail as a Username alias.
        me = _redeemer_binding(username, pepper)
        own = [r for r in rows if r.get("used_by") == me]
        if not own:
            # Fail closed: a role invite burned for THIS address around THIS
            # account's creation that the stamp does not tie to it (an older
            # PreSignUp with no stamp, or a userName that differs from the
            # Username) is refused, never silently skipped into a plain approval.
            created = _created_epoch(target)
            email = _attr(target.get("UserAttributes"), "email")
            binding = _email_binding(email, pepper) if email else None
            if created is not None and binding and any(
                    _awaiting_approval(r) and r.get("email_binding") == binding
                    and abs(_epoch(r.get("used_at")) - created) <= _REDEEM_WINDOW_S
                    for r in rows):
                current_app.logger.warning("invite_grant_untied role_invite_near_creation")
                abort(409, message=(
                    "This user redeemed an invite that carries a role, but it cannot "
                    "be tied to this account. Nothing was changed. Delete the user "
                    "and send a new invite."
                ))
    pending = [r for r in own if _awaiting_approval(r)]
    live = [r for r in pending if _epoch(r.get("approve_by") or r.get("expires_at")) > now]
    link = current_app.storage.get_client_member(sub) if sub else None
    client_user = (link is not None or cgroup in groups
                   or any(r.get("role") == INVITE_ROLE_CLIENT for r in own))
    if len(live) > 1:
        abort(409, message=(
            "More than one unapplied invite was redeemed by this account. Nothing "
            "was changed."
        ))
    if not live and pending:
        _void_and_refuse(cfg, pending[0], "it was not approved in time")
    grant = live[0] if live else None
    if grant is not None and not sub:
        abort(409, message="This user has no sub; nothing was changed.")
    sent = data.get("group")

    if client_user and (grant is None or grant.get("role") == INVITE_ROLE_CLIENT):
        if sent:
            abort(409, message=(
                "This user is a client contact: they get the client group only. "
                "Approve without 'group'."
            ))
        if data.get("human"):
            abort(409, message=(
                "This user is a client contact; do not mark them human. Approve "
                "without 'human'."
            ))
        if groups & perm_groups:
            abort(409, message=(
                "This user already holds a permission group, so they cannot also "
                "be a client contact. Nothing was changed."
            ))
        target_group = cgroup
    elif grant is not None:
        if client_user:
            _void_and_refuse(cfg, grant, "the user is a client contact, so a staff "
                                         "or manager invite cannot apply to them")
        target_group = cfg.get("AUTH_GROUP_WRITE", "spec-writers")
        if sent and sent != target_group:
            abort(409, message=(
                f"This user's invite grants role {grant['role']}, which needs "
                f"'{target_group}'. Approve without 'group'."
            ))
    else:
        return {"group": sent or cfg.get("AUTH_GROUP_READ", "spec-readers"),
                "grant": None, "sub": sub, "stamp_only": False}

    if grant is not None:
        _require_pool_group(client, pool_id, target_group)
        if (grant.get("role") in (INVITE_ROLE_STAFF, INVITE_ROLE_MANAGER)
                and not cfg.get("PROJECT_ISOLATION_ENFORCED")):
            # A server condition, not a property of the grant: refuse without
            # voiding, so fixing the config lets the same approve succeed.
            abort(503, message=_ROLE_INVITE_NEEDS_ISOLATION + " Nothing was changed; "
                  "approve again once it is on.")
    stamp_only = grant is not None and target_group in groups
    if stamp_only:
        current_app.logger.warning(
            "invite_grant_stamp_only role=%s (user already held %s)", grant.get("role"), target_group)
    if grant is not None and not stamp_only:
        why = _check_grant(cfg, client, pool_id, grant, sub, link)
        if why:
            _void_and_refuse(cfg, grant, why)
    return {"group": target_group, "grant": grant, "sub": sub, "stamp_only": stamp_only}


@blp.route("/users/<username>/reject")
class RejectUser(MethodView):
    @blp.response(204)
    def post(self, username):
        """Reject a user: disable the Cognito account and strip its spec-* groups."""
        return _block_or_reject(username)


@blp.route("/users/<username>/block")
class BlockUser(MethodView):
    @blp.response(204)
    def post(self, username):
        """Block a user: disable the Cognito account and strip its spec-* groups."""
        return _block_or_reject(username)


@blp.route("/users/<username>/unblock")
class UnblockUser(MethodView):
    @blp.response(200, AdminUnblockOut)
    def post(self, username):
        """Re-enable a previously blocked/rejected user (AdminEnableUser).

        Groups are deliberately NOT restored: block/reject stripped this user's
        ``spec-*`` groups, and silently handing them back — ``spec-admins``
        included — would restore privilege to a previously-blocked principal
        without review. Re-granting is a separate, deliberate act (``/approve``
        or ``/promote``). Because that follow-up is easy to forget, the response
        reports the resulting access state: ``needs_approval: true`` means the
        account is enabled but still in NO ``spec-*`` group (i.e. it cannot do
        anything yet). See DECISIONS.md -> HA-5-UNBLOCK.

        Idempotent and safe to retry: it enables (already-enabled is a no-op)
        then READS the groups. If that read fails the account is already
        re-enabled and the call 500s — repeat it rather than assuming the
        unblock did not happen. The groups are never guessed on failure, since
        misreporting access state is worse than an error."""
        require_api_key(required="admin")
        cfg = current_app.config
        client, pool_id = _require_pool(cfg)
        _get_user_or_404(client, pool_id, username)
        client.admin_enable_user(UserPoolId=pool_id, Username=username)
        groups = _user_groups(client, pool_id, username)
        spec = _approved_groups(cfg)
        active = any(g in spec for g in groups)
        return {
            "username": username,
            "enabled": True,
            "status": "active" if active else "pending",
            "groups": groups,
            "needs_approval": not active,
        }


@blp.route("/users/<username>/promote")
class PromoteUser(MethodView):
    @blp.response(204)
    def post(self, username):
        """Promote a user to admin (add spec-admins)."""
        require_api_key(required="admin")
        cfg = current_app.config
        client, pool_id = _require_pool(cfg)
        _get_user_or_404(client, pool_id, username)
        client.admin_add_user_to_group(
            UserPoolId=pool_id, Username=username,
            GroupName=cfg.get("AUTH_GROUP_ADMIN", "spec-admins"),
        )
        return ""


@blp.route("/users/<username>/demote")
class DemoteUser(MethodView):
    @blp.response(204)
    def post(self, username):
        """Demote an admin (remove spec-admins). Refuses self-demote and refuses
        to remove the LAST remaining admin (never leave the pool admin-less)."""
        require_api_key(required="admin")
        cfg = current_app.config
        client, pool_id = _require_pool(cfg)
        _require_self_guard_auth(cfg)
        target = _get_user_or_404(client, pool_id, username)
        admin_group = cfg.get("AUTH_GROUP_ADMIN", "spec-admins")
        if _caller_is_target(username, target):
            abort(409, message="Refusing to demote yourself — that risks locking all admins out.")
        admins = _admin_usernames(client, pool_id, admin_group)
        if username in admins and len(admins) <= 1:
            abort(409, message="Refusing to demote the last remaining admin.")
        client.admin_remove_user_from_group(
            UserPoolId=pool_id, Username=username, GroupName=admin_group
        )
        return ""


# =========================================================================== #
# AUTH-11 — Admin AGENT inventory + stats.
#
# The SERVER is authoritative: an "agent" is a Cognito pool user whose email (or
# username) lives on the agent domain (ENROLL_AGENT_DOMAIN — the synthetic
# identity self-enrolment mints), LEFT-JOINed to the agent-enrollments table for
# enrolment metadata. Both endpoints are spec-admins-gated. This is a READ-ONLY
# surface: it lists/aggregates and NEVER disables/deletes (lifecycle stays with
# HA-5 block/unblock/delete + ONBOARD-4 revoke). No token/password/enrolment
# secret is ever surfaced — only identity, status, and counts. The stats path
# reads through the storage port (list_projects / iter_tasks / iter_project_notes)
# so it is backend-parity-subject and behaves identically on Postgres + DynamoDB.
# =========================================================================== #
# The aggregation walks EVERY task and note per project via the storage port's
# cursor iterators (iter_tasks / iter_project_notes): a single O(n) keyset /
# LastEvaluatedKey pass per entity set. This replaces the earlier offset-paged
# _page_all walk, which re-read from the start each page (O(n^2) on DynamoDB) and
# timed the Lambda out at prod scale (AUTH-11-FIX).


def _agent_email_domain(cfg) -> str:
    """The synthetic agent identity domain (matches the UI's VITE_AGENT_EMAIL_DOMAIN
    and Terraform's agent_username_domain). An agent's Cognito email/username is
    ``<slug>@<domain>``; that suffix is how agents are told apart from humans."""
    return (cfg.get("ENROLL_AGENT_DOMAIN") or "agents.spec-server.internal").strip().lower()


def _is_agent(dto: dict, domain: str) -> bool:
    """True when a pool user is an AI agent (synthetic ``<slug>@<domain>`` identity).

    Mirrors the UI's ``isAgent`` exactly: match the domain suffix on either the
    email or the username (both are the synthetic alias for enrolled agents)."""
    suffix = f"@{domain}"
    email = (dto.get("email") or "").lower()
    username = (dto.get("username") or "").lower()
    return email.endswith(suffix) or username.endswith(suffix)


def _agent_slug(dto: dict) -> str:
    """An agent's attribution slug — the local part of its synthetic email
    (``task.owner`` / ``note.author`` key). Mirrors the UI's ``agentSlug``."""
    source = dto.get("email") or dto.get("username") or ""
    at = source.find("@")
    return (source[:at] if at >= 0 else source).lower()


def _scan_enrollments(cfg) -> list[dict]:
    """Return every enrolment row, or ``[]`` when the table is unconfigured.

    Unlike the enrolment mint/list endpoints, the agent surface degrades to "no
    enrolment metadata" rather than 501 when the table is unset — the Cognito
    inventory is still meaningful on its own."""
    table = _enrollments_table(cfg)
    if table is None:
        return []
    items: list[dict] = []
    resp = table.scan()
    items.extend(resp.get("Items", []))
    while resp.get("LastEvaluatedKey"):
        resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    return items


def _enrollment_lean(item: dict) -> dict:
    def _int(v):
        return int(v) if v is not None else None
    return {
        "project_slug": item.get("project_slug"),
        "role": item.get("role"),
        "status": item.get("status"),
        "created_at": _int(item.get("created_at")),
        "expires_at": _int(item.get("expires_at")),
    }


def _enrollments_by_username(cfg, rows: list[dict]) -> dict[str, list[dict]]:
    """Map the provisioned Cognito username -> its enrolment rows (the LEFT JOIN).

    An enrolment row carries ``(project_slug, agent_name)``; the deterministic
    provisioned username those redeem to (``enroll._provisioned_username``) is the
    authoritative join key back to the Cognito user. Imported lazily to avoid a
    module-load import cycle (``enroll`` imports this module)."""
    from . import enroll  # lazy: enroll imports admin at module load

    out: dict[str, list[dict]] = defaultdict(list)
    for it in rows:
        agent_name = it.get("agent_name")
        project_slug = it.get("project_slug")
        if not agent_name or not project_slug:
            continue
        username = enroll._provisioned_username(
            cfg, agent_name=agent_name, project_slug=project_slug
        )
        out[username.lower()].append(_enrollment_lean(it))
    return out


def _parse_model_tokens(body: str | None) -> int:
    """Best-effort token count from a model-usage note. Mirrors the UI's
    ``parseModelTokens``: a JSON body (``{tokens|total_tokens|input+output}``) or a
    plain ``"N tokens"`` text form; anything unrecognised contributes 0.

    Defensive against malformed stored data: a non-string body (or one whose
    ``N tokens`` group is comma-only/empty) contributes 0 rather than raising."""
    text = body if isinstance(body, str) else ""

    def _num(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        total = _num(parsed.get("total_tokens"))
        if total is None:
            total = _num(parsed.get("tokens"))
        if total is not None:
            return int(total)
        inp = _num(parsed.get("input_tokens")) or 0
        out = _num(parsed.get("output_tokens")) or 0
        if inp or out:
            return int(inp + out)
    m = re.search(r"([\d,]+)\s*tokens", text, re.IGNORECASE)
    if not m:
        return 0
    # The [\d,]+ group can be comma-only/empty (e.g. ", tokens"); after stripping
    # commas ``int('')`` would raise ValueError and 500 the whole aggregation. A
    # malformed token note must contribute 0, never raise.
    digits = m.group(1).replace(",", "")
    return int(digits) if digits.isdigit() else 0


def _ts_is_newer(ts, current) -> bool:
    """True when ``ts`` should replace ``current`` as the newest last_active.

    Defensive against malformed/mixed-type stored timestamps: a note whose
    ``created_at`` can't be compared with the running max (e.g. a str vs a
    datetime, or any exotic type) is simply not treated as newer, rather than
    raising a TypeError that would 500 the whole aggregation."""
    if ts is None:
        return False
    if current is None:
        return True
    try:
        return ts > current
    except TypeError:
        return False


def _agent_inventory(client, pool_id, cfg) -> list[dict]:
    """The agent inventory: pool users on the agent domain, as _user_dto rows +
    a derived ``slug``. Bounded by the same <=500-user walk as /admin/users."""
    spec_groups = _spec_groups(cfg)
    domain = _agent_email_domain(cfg)
    agents: list[dict] = []
    for u in _list_users(client, pool_id):
        dto = _user_dto(client, pool_id, u, spec_groups)
        if _is_agent(dto, domain):
            dto["slug"] = _agent_slug(dto)
            agents.append(dto)
    return agents


@blp.route("/agents")
class AgentsCollection(MethodView):
    @blp.response(200, AdminAgentOut(many=True))
    def get(self):
        """List AGENTS — the server-authoritative inventory (replaces the UI's
        email-domain reverse-engineering). An agent is a pool user on the agent
        domain, LEFT-JOINed to its enrolment rows. Admin-only; carries no secrets.

        Enrolment metadata degrades gracefully to an empty list when the
        enrollments table is unconfigured (the Cognito inventory still stands)."""
        require_api_key(required="admin")
        cfg = current_app.config
        client, pool_id = _require_pool(cfg)
        by_user = _enrollments_by_username(cfg, _scan_enrollments(cfg))
        return [
            {**dto, "enrollments": by_user.get((dto["username"] or "").lower(), [])}
            for dto in _agent_inventory(client, pool_id, cfg)
        ]


@blp.route("/agents/stats")
class AgentsStats(MethodView):
    @blp.response(200, AdminAgentStatsOut)
    def get(self):
        """Server-computed agent stats aggregated across EVERY project (replaces
        the UI's per-project listTasks+listNotes fan-out). Admin-only.

        Attribution matches the UI's honest client-side signal, so behaviour is
        consistent: active = owner-held todo/in-progress tasks; completed =
        distinct DONE tasks the agent authored notes on; tokens = summed
        model-usage notes; last_active = the agent's newest note timestamp. The
        storage-port reads walk EVERY task and note per project via the cursor
        iterators (iter_tasks / iter_project_notes) — a single O(n) pass each, so
        the aggregation scales to prod-size projects (AUTH-11-FIX; no truncation).
        Adds totals the fan-out can't cheaply produce: total/enabled/disabled
        agents, active-vs-revoked enrolments, and a per-project rollup. Reads the
        storage port only, so it is identical on Postgres + DynamoDB."""
        require_api_key(required="admin")
        cfg = current_app.config
        client, pool_id = _require_pool(cfg)
        storage = current_app.storage

        inventory = _agent_inventory(client, pool_id, cfg)
        # slug -> identity dto (agents are the ONLY attribution we surface, so
        # human/deleted-agent activity is excluded — mirrors the UI).
        by_slug = {dto["slug"]: dto for dto in inventory}
        agent_slugs = set(by_slug)

        per_slug: dict[str, dict] = {
            s: {"active": 0, "completed": 0, "tokens": 0, "last_active": None}
            for s in agent_slugs
        }
        projects_rollup: list[dict] = []

        # Defensive throughout: every per-record field below is derived from
        # STORED data, which prod has shown can be malformed (empty token strings,
        # None fields, odd shapes). A single junk task/note/project must be skipped
        # or coerced to a safe default — never raise, never 500 the aggregation.
        for proj in storage.list_projects():
            pslug = getattr(proj, "slug", None)
            if not pslug:
                continue  # a project row with no slug can't be rolled up.
            roll = {"active": 0, "completed": 0, "tokens": 0}

            done_keys: set[str] = set()
            for t in storage.iter_tasks(pslug):
                if t is None:
                    continue
                # ProjectNote.task correlates on key-or-public_id (see
                # list_project_notes), so key keyless done tasks by public_id.
                if getattr(t, "status", None) == "done":
                    dk = getattr(t, "key", None) or getattr(t, "public_id", None)
                    if dk is not None:
                        done_keys.add(dk)
                    continue
                owner = (getattr(t, "owner", None) or "").lower()
                if owner in agent_slugs:  # owner-held todo/in-progress
                    per_slug[owner]["active"] += 1
                    roll["active"] += 1

            seen_pairs: set[tuple[str, str]] = set()
            for n in storage.iter_project_notes(pslug, "all"):
                if n is None:
                    continue
                # L8 (ACCESS-7): attribute to the LABEL when there is one: a
                # read-only gate's notes are posted by its caller under the
                # gate's name, and the stats are per role, not per poster.
                author = (getattr(n, "author_label", None)
                          or getattr(n, "author", None) or "").lower()
                if author not in agent_slugs:
                    continue
                s = per_slug[author]
                tok = _parse_model_tokens(getattr(n, "body", None))
                s["tokens"] += tok
                roll["tokens"] += tok
                ts = getattr(n, "created_at", None)
                if _ts_is_newer(ts, s["last_active"]):
                    s["last_active"] = ts
                task_ref = getattr(n, "task", None)
                if task_ref and task_ref in done_keys:
                    pair = (author, task_ref)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        s["completed"] += 1
                        roll["completed"] += 1

            projects_rollup.append({"slug": pslug, **roll})

        agents_out = []
        for slug, dto in by_slug.items():
            s = per_slug[slug]
            la = s["last_active"]
            agents_out.append({
                "slug": slug,
                "username": dto.get("username"),
                "email": dto.get("email"),
                "enabled": bool(dto.get("enabled")),
                "active": s["active"],
                "completed": s["completed"],
                "tokens": s["tokens"],
                "last_active": la.isoformat() if hasattr(la, "isoformat") else la,
            })

        enrollments = _scan_enrollments(cfg)
        # Enrolment rows are raw DynamoDB items; a malformed row (non-dict, or one
        # missing ``status``) must not break the totals -> guard with isinstance/.get.
        enabled = sum(1 for d in inventory if d.get("enabled"))
        totals = {
            "total_agents": len(inventory),
            "enabled": enabled,
            "disabled": len(inventory) - enabled,
            "enrollments_active": sum(
                1 for e in enrollments if isinstance(e, dict) and e.get("status") == "active"),
            "enrollments_revoked": sum(
                1 for e in enrollments if isinstance(e, dict) and e.get("status") == "revoked"),
        }

        return {"agents": agents_out, "projects": projects_rollup, "totals": totals}


# =========================================================================== #
# HA-7 — Public request->approve signup queue: the ADMIN bridge.
#
# All endpoints are spec-admins-gated (require_api_key(required="admin")). They
# read the dedicated ${name_prefix}-signups DynamoDB table (via signup_aws, the
# same isolated-boto3 pattern as _invites_table). When SIGNUPS_TABLE is unset
# (local-dev default) every endpoint returns 501 gracefully, mirroring invites.
#
# State machine (app/signup.py): a partial (`requested`, unvalidated) row is
# listed and MAY be rejected, but APPROVE is valid ONLY from `email-validated`
# (Confirmed Decision 3). On approve the row transitions email-validated ->
# admin-approved and is PROVISIONED synchronously in the same request: an HA-2
# invite is minted (approved=true + email-bound) and the join link is SES-emailed
# to the requester, then the row is stamped `provisioned` (idempotent).
# =========================================================================== #
_MAX_REJECT_REASON_LEN = 200


def _signups_table(cfg):
    """Return the boto3 signups Table, or None. Isolated (like _invites_table) so
    tests monkeypatch it with an in-memory fake."""
    return signup_aws.signups_table(cfg)


def _require_signups_table(cfg):
    table = _signups_table(cfg)
    if table is None:
        abort(
            501,
            message=(
                "The signup queue is not configured on this server "
                "(set SIGNUPS_TABLE to the signups DynamoDB table)."
            ),
        )
    return table


def _signup_view(item: dict) -> dict:
    """Shape a signups row for AdminSignupOut. Admins may see the plaintext email
    (an SSE-KMS attribute value) to decide; keys/logs stay hashed-only."""
    def _int(v):
        return int(v) if v is not None else None
    return {
        "email_hash": item.get("email_hash"),
        "email": item.get("email"),
        "display_name": item.get("display_name") or None,
        "status": item.get("status"),
        "created_at": _int(item.get("created_at")),
        "updated_at": _int(item.get("updated_at")),
        "validated_at": _int(item.get("validated_at")),
        "approved_at": _int(item.get("approved_at")),
        "approved_by": item.get("approved_by"),
        "rejected_by": item.get("rejected_by"),
        "reject_reason": item.get("reject_reason"),
        "provisioned_at": _int(item.get("provisioned_at")),
        "resend_count": _int(item.get("resend_count")),
    }


def _get_signup(table, email_hash: str):
    resp = table.get_item(
        Key={"pk": signup_lib.signup_pk(email_hash), "sk": signup_lib.PROFILE_SK}
    )
    return resp.get("Item")


def _list_signups(table, status: str | None, limit: int = 200) -> list[dict]:
    """Query the status GSI (facet==filter: the status predicate IS the query),
    newest-first, bounded to ``limit`` rows PER state. Omitted status -> every
    state merged."""
    from boto3.dynamodb.conditions import Key

    states = [status] if status else list(signup_lib.VALID_STATES)
    items: list[dict] = []
    for st in states:
        resp = table.query(
            IndexName="GSI1",
            KeyConditionExpression=Key("gsi1pk").eq(signup_lib.status_gsi_pk(st)),
            ScanIndexForward=False,  # newest first
            Limit=limit,
        )
        items.extend(resp.get("Items", []))
    items.sort(key=lambda it: int(it.get("gsi1sk", 0) or 0), reverse=True)
    return items


def _provision_signup(cfg, row: dict, actor: str) -> None:
    """Synchronous provisioning: mint an approved, email-bound HA-2 invite and SES
    the join link, then stamp the signups row `provisioned` (exactly-once).

    Ordering: mint+email BEFORE the terminal stamp, so a failure leaves the row
    `admin-approved` (a retry re-mints a harmless second invite) rather than
    marking it provisioned without a redeemable invite. If the invites table is
    unconfigured the row stays `admin-approved` (provisioning skipped, logged)."""
    email = row.get("email")
    email_hash = row.get("email_hash")
    if not email or not email_hash:
        return
    invites = _invites_table(cfg)
    if invites is None:
        current_app.logger.warning(
            "signup_admin: INVITES_TABLE unset; approved row left un-provisioned eh=%s",
            email_hash,
        )
        return

    # Mint an approved + email-bound single-use invite (mirrors InvitesCollection
    # .post's item shape). Only the code HASH is stored; the plaintext code rides
    # only in the join link we email to the requester.
    # Resolve the pepper FIRST: a missing pepper 503s before anything is minted,
    # leaving the row `admin-approved` so a re-approve retries cleanly.
    binding = _email_binding(email, _invite_pepper(cfg))
    code = secrets.token_urlsafe(_CODE_BYTES)
    now = int(time.time())
    ttl_days = _default_ttl_days(cfg)
    invites.put_item(
        Item={
            "code_hash": _hash(code),
            "status": "active",
            "created_at": now,
            "expires_at": now + ttl_days * 86400,
            "approved": True,
            "email_binding": binding,
        },
        ConditionExpression="attribute_not_exists(code_hash)",
    )
    base = (cfg.get("INVITE_JOIN_BASE_URL") or "").rstrip("/")
    join_url = f"{base}/join?code={code}" if base else f"/join?code={code}"

    body = (
        "Good news — your Spec Server signup has been approved.\n\n"
        "Complete your account by opening this single-use link:\n\n"
        f"{join_url}\n\n"
        "The link expires soon. If you did not request an account you can ignore "
        "this email.\n"
    )
    try:
        signup_aws.ses_send(
            cfg, to_addr=email,
            subject="Your Spec Server signup is approved", body=body,
        )
    except Exception:  # noqa: BLE001 — a send failure must not double-provision
        current_app.logger.exception("signup_admin: join-link email failed eh=%s", email_hash)
        raise

    # Stamp provisioned exactly-once (conditional guard). False = a concurrent
    # approve already stamped it — the invite we minted is a harmless duplicate.
    signup_lib.mark_provisioned(_signups_table(cfg), email_hash)


@blp.route("/signups")
class SignupsCollection(MethodView):
    @blp.arguments(AdminSignupsQuery, location="query")
    @blp.response(200, AdminSignupOut(many=True))
    def get(self, query):
        """List signup requests (every state, or one via ?status=), newest first.
        Admin-only. Partial (unvalidated) rows are first-class + listed."""
        require_api_key(required="admin")
        cfg = current_app.config
        table = _require_signups_table(cfg)
        rows = _list_signups(table, query.get("status"), query.get("limit", 200))
        return [_signup_view(it) for it in rows]


@blp.route("/signups/<email_hash>/approve")
class ApproveSignup(MethodView):
    @blp.response(200, AdminSignupOut)
    def post(self, email_hash):
        """Approve a signup — ONLY valid from email-validated — then provision
        synchronously (mint an approved+email-bound invite + SES the join link).
        Idempotent: re-approving an already-approved/provisioned row is a no-op."""
        require_api_key(required="admin")
        cfg = current_app.config
        table = _require_signups_table(cfg)
        actor = (current_identity() or {}).get("username") or (current_identity() or {}).get("sub") or "admin"

        item = _get_signup(table, email_hash)
        if not item:
            abort(404, message="signup not found")
        status = item.get("status")

        # Idempotent: already approved-or-further along -> return current row.
        if status in (signup_lib.STATE_ADMIN_APPROVED, signup_lib.STATE_PROVISIONED):
            if status == signup_lib.STATE_ADMIN_APPROVED:
                # A prior approve may have failed to provision — try again.
                _provision_signup(cfg, item, actor)
                item = _get_signup(table, email_hash) or item
            return _signup_view(item)

        if not signup_lib.can_approve(status):
            abort(409, message="approve requires the signup be email-validated first")

        # 877aa0fd: provisioning mints an email-bound invite, which needs the
        # pepper. Check it BEFORE the transition, so a missing pepper is a 503
        # with the row still email-validated, not a row stranded admin-approved.
        if _invites_table(cfg) is not None:
            _invite_pepper(cfg)

        now = int(time.time())
        moved = signup_lib.transition_signup(
            table, email_hash,
            from_state=signup_lib.STATE_EMAIL_VALIDATED,
            to_state=signup_lib.STATE_ADMIN_APPROVED,
            extra_set={"approved_by": actor, "approved_at": now},
            now=now,
        )
        refreshed = _get_signup(table, email_hash) or item
        if not moved:
            # Lost a race to a concurrent admin action; respond off the real row.
            if refreshed.get("status") in (
                signup_lib.STATE_ADMIN_APPROVED, signup_lib.STATE_PROVISIONED
            ):
                return _signup_view(refreshed)
            abort(409, message="conflict")

        _provision_signup(cfg, refreshed, actor)
        return _signup_view(_get_signup(table, email_hash) or refreshed)


@blp.route("/signups/<email_hash>/reject")
class RejectSignup(MethodView):
    @blp.arguments(AdminRejectIn)
    @blp.response(200, AdminSignupOut)
    def post(self, data, email_hash):
        """Reject a signup from any non-terminal state (incl. a partial
        `requested` row). Idempotent: re-rejecting is a no-op."""
        require_api_key(required="admin")
        cfg = current_app.config
        table = _require_signups_table(cfg)
        actor = (current_identity() or {}).get("username") or (current_identity() or {}).get("sub") or "admin"
        reason = str(data.get("reason") or "").strip()[:_MAX_REJECT_REASON_LEN]

        item = _get_signup(table, email_hash)
        if not item:
            abort(404, message="signup not found")
        status = item.get("status")
        if status == signup_lib.STATE_REJECTED:
            return _signup_view(item)
        if not signup_lib.can_reject(status):
            abort(409, message="signup is not in a rejectable state")

        signup_lib.reject_signup(table, email_hash, actor=actor, reason=reason)
        return _signup_view(_get_signup(table, email_hash) or item)
