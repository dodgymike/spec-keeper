"""Project-membership management (ISO-3) — global-admin-gated.

Wires up the storage membership methods added (dormant) in ISO-1
(``list_members`` / ``add_member`` / ``remove_member``) as an HTTP surface:

  * ``GET    /api/v1/projects/<slug>/members``                  — list members.
  * ``POST   /api/v1/projects/<slug>/members``                  — add/update a
    member (idempotent upsert); 201 on create, 200 on update.
  * ``DELETE /api/v1/projects/<slug>/members/<principal_sub>``  — remove
    (idempotent) -> 204.

A fourth, read-only route reports the caller's OWN membership:
``GET /api/v1/projects/<slug>/members/me`` (any caller with read on the project;
404 exactly like a missing project when the verified caller holds no membership,
global admins included, and in open / API_KEYS mode where no identity exists).

The three routes above are gated on the GLOBAL admin permission (``spec-admins``) via
``require_api_key(required="admin")`` — the SAME mechanism the admin surface
(``app/blueprints/admin.py``) uses. Per-project authorization is a later task
(ISO-4); this task adds only global-admin-gated management of the records.

SECURITY INVARIANT: the authorization decision keys ONLY off the caller's
verified token (its ``cognito:groups``, checked inside ``require_api_key``). The
``principal_sub`` / ``principal_name`` / ``role`` in the request body are the
TARGET member's data and are NEVER used to authorize the CALLER — identity/authz
is never read from a request body or header.

ACCESS-4 widens this in two narrow ways, and changes nothing else:

  * **Project managers.** A caller whose token grants ``write`` and who is a
    ``manager`` member of ``<slug>`` may list members, and may add, update or
    remove members only where both the stored and the requested membership are
    ``staff`` without ``billing``. The same caller is still 403 on every other
    project. A non-admin who is not a manager gets the exact 403 body as before,
    whether or not ``<slug>`` exists.
  * **Money-bearing grants.** Granting role ``manager`` or ``billing: true``
    to a membership that does not already hold it additionally requires
    ``caller_is_billing_grantor()``: the verified ``sub`` must be in
    ``BILLING_GRANTOR_SUBS``. Being a global admin is not enough, so an admin
    agent cannot self-grant money visibility (H1). Revoking (DELETE, or a POST
    to a lesser role or ``billing: false``) needs no grantor, and neither does
    keeping what the compare-and-set read shows (7fed3218).

7fed3218 (human decision 2026-11-19): a POST on an existing member updates only
the fields sent; an omitted ``role``, ``principal_name`` or ``billing`` keeps
the stored value. The merge is made from the same read the compare-and-set
below checks, so a kept field can never undo a concurrent change.

Race safety (2484f2cf): every POST, and a manager's DELETE, is a compare-and-set
against the membership the route read and authorized from. If it changed in
between, the write is refused with 409 (``MemberChanged``, logged as a WARNING
``member_change`` with action ``*_conflict``), so a decision made from a stale
read can never overwrite a concurrent grant. A DELETE that read the member as
absent is a no-op for every caller.

Both backends raise ``NotFound`` (-> 404) for a missing project via the storage
layer, so an unknown ``<slug>`` yields 404 without an explicit lookup here. With
auth OFF (the local-only default, no ``COGNITO_ISSUER``) ``require_api_key`` is a
no-op, so these behave like every other endpoint locally.
"""
from __future__ import annotations

import json
import logging

from flask import current_app, g
from flask.views import MethodView
from flask_smorest import Blueprint, abort

from ..helpers import (
    ROLE_MANAGER,
    ROLE_STAFF,
    _ROLE_PERMISSIONS,
    _effective_permissions,
    _group_permissions,
    _token_groups,
    authorize_members_route,
    caller_is_billing_grantor,
    caller_is_global_admin,
    current_identity,
    member_has_billing,
    require_project_perm,
)
from ..storage.errors import NotFound as _NotFound
from ..schemas import MemberIn, MemberOut, MemberSelfOut
from ..storage import MemberChanged

_MANAGER_SCOPE_MSG = (
    "Project managers may only add, update or remove staff members without "
    "the billing permission."
)
_GRANTOR_MSG = (
    "Granting the manager role or the billing permission requires a billing "
    "grantor (BILLING_GRANTOR_SUBS); a global admin group is not enough."
)


def _audit(action, slug, scope, target_sub, before, role, billing,
           level=logging.INFO) -> None:
    """One structured INFO line per membership write (a WARNING, action
    ``*_conflict``, for a write refused by a lost race). Role and billing changes
    gate money (H1), so a lost grant must be reconstructable from the logs.

    The record is a single JSON object, so a request-supplied value (the target
    sub comes from the body or the URL) can never inject a key or a line break.
    Logs subs and roles only, never a token or a body."""
    current_app.logger.log(level, "member_change %s", json.dumps({
        "action": action, "project": slug, "scope": scope,
        "caller": (current_identity() or {}).get("sub"),
        "target": target_sub[:128],
        "old_role": getattr(before, "role", None),
        "old_billing": getattr(before, "billing", None),
        "new_role": role, "new_billing": billing,
    }, sort_keys=True))


def _is_plain_staff(membership) -> bool:
    """A stored membership a manager may touch: staff, no billing."""
    return membership.role == ROLE_STAFF and not member_has_billing(membership)

blp = Blueprint(
    "members", __name__, url_prefix="/api/v1/projects/<slug>/members",
    description=(
        "Project membership (principal -> role, billing). Global admins, plus "
        "project managers for staff members (ACCESS-4)."
    ),
)


@blp.route("")
class MembersCollection(MethodView):
    @blp.response(200, MemberOut(many=True))
    def get(self, slug):
        """List a project's members. 404 if the project does not exist.

        Global admins, and managers of THIS project (ACCESS-4)."""
        authorize_members_route(slug)
        return current_app.storage.list_members(slug)

    @blp.arguments(MemberIn)
    @blp.response(201, MemberOut)
    @blp.alt_response(409, description=(
        "The membership changed between this request's read and its write "
        "(2484f2cf). Re-read and retry."))
    def post(self, data, slug):
        """Add or update a member (idempotent upsert): 201 on create, 200 on
        update. 404 if the project does not exist.

        ``data`` (validated by ``MemberIn``: ``role`` must be one of
        reader/writer/admin/staff/manager, else 422) describes the TARGET member —
        never the caller, who is authorized solely by their verified token's
        groups, their own verified membership, and ``BILLING_GRANTOR_SUBS``.

        7fed3218 (human decision 2026-11-19): an update changes only the
        fields sent. An omitted ``role``, ``principal_name`` or ``billing``
        keeps its stored value; ``billing`` changes only when sent. A create
        needs ``role`` (422 without it); an omitted ``billing`` is false and an
        omitted ``principal_name`` is null there.
        403 when a manager steps outside staff-without-billing, or when the
        write would GRANT the manager role or billing the stored membership
        does not already hold and the caller is not a billing grantor.
        409 when the membership changed between this request's read and its
        write (2484f2cf): re-read and retry."""
        scope = authorize_members_route(slug)
        storage = current_app.storage
        existing = storage.get_membership(slug, data["principal_sub"])
        # 7fed3218: merge what was sent over what was READ. The write below is
        # a compare-and-set on that same read (``expected=existing``), so a
        # field kept from it can never overwrite a concurrent change: a
        # changed row is MemberChanged -> 409.
        if existing is None:
            if "role" not in data:
                abort(422, errors={"json": {
                    "role": ["Missing data for required field."]}})
            role = data["role"]
            name = data.get("principal_name")
            billing = bool(data.get("billing", False))
        else:
            role = data.get("role", existing.role)
            name = data.get("principal_name", existing.principal_name)
            billing = (bool(data["billing"]) if "billing" in data
                       else bool(getattr(existing, "billing", False)))
        if scope == "manager" and (
            role != ROLE_STAFF or billing
            or (existing is not None and not _is_plain_staff(existing))
        ):
            abort(403, message=_MANAGER_SCOPE_MSG)
        # A billing grantor is needed to GRANT money: a manager role or a
        # billing flag the stored membership does not already carry. Keeping
        # one the CAS-guarded read shows is not a grant (revoking never was).
        grants_manager = role == ROLE_MANAGER and getattr(existing, "role", None) != ROLE_MANAGER
        grants_billing = billing and not bool(getattr(existing, "billing", False))
        if (grants_manager or grants_billing) and not caller_is_billing_grantor():
            abort(403, message=_GRANTOR_MSG)
        # 2484f2cf: the write is conditional on ``existing`` being unchanged,
        # so a concurrent grant is never silently overwritten by a decision
        # made from a stale read; a lost race is MemberChanged -> 409, re-read
        # and retry.
        try:
            member = storage.add_member(
                slug, data["principal_sub"], name, role,
                billing=billing, expected=existing,
            )
        except MemberChanged:
            _audit("upsert_conflict", slug, scope, data["principal_sub"], existing,
                   role, billing, level=logging.WARNING)
            raise
        _audit("upsert", slug, scope, data["principal_sub"], existing, role, billing)
        return (member, 200) if existing is not None else member


@blp.route("/me")
class MemberSelf(MethodView):
    @blp.response(200, MemberSelfOut)
    @blp.alt_response(404, description=(
        "The project does not exist, OR the verified caller holds no membership "
        "of it (global admins without one included; open and API_KEYS modes have "
        "no identity). The body is identical in every case."))
    def get(self, slug):
        """The verified caller's own membership of ``slug``, read-only.

        Identity is the verified token's ``sub`` only. Unlike ``GET /projects/<slug>``
        this is 404 for a global admin who is not a member, and with isolation off."""
        require_project_perm(slug, "read")
        sub = (current_identity() or {}).get("sub")
        membership = current_app.storage.get_membership(slug, sub) if sub else None
        if membership is None:
            raise _NotFound(f"Project '{slug}' not found.")
        cfg = current_app.config
        claims = getattr(g, "cognito_claims", None) or {}
        perms = _effective_permissions(_token_groups(claims, cfg), _group_permissions(cfg))
        is_admin = caller_is_global_admin()
        enforced = bool(cfg.get("PROJECT_ISOLATION_ENFORCED"))
        if enforced and not is_admin:
            perms &= _ROLE_PERMISSIONS.get(membership.role, frozenset())
        return {
            "project_slug": membership.project_slug,
            "principal_sub": membership.principal_sub,
            "principal_name": membership.principal_name,
            "role": membership.role,
            "billing": bool(getattr(membership, "billing", False)),
            "created_at": membership.created_at,
            "global_admin": is_admin,
            "isolation_enforced": enforced,
            "effective_permissions": sorted(perms),
        }


@blp.route("/<principal_sub>")
class MemberItem(MethodView):
    @blp.response(204)
    @blp.alt_response(409, description=(
        "A manager's removal lost a race: the member changed after it was "
        "checked (2484f2cf). Re-read and retry."))
    @blp.alt_response(503, description=(
        "DynamoDB only, under heavy timer activity by the removed person: the "
        "removal and the stop of their running timer (cfd836f3) did not settle. "
        "Nothing was written; retry."))
    def delete(self, slug, principal_sub):
        """Remove a member (idempotent). 404 if the project does not exist.

        A manager (ACCESS-4) may remove only staff members without billing;
        removing an absent member stays an idempotent 204. A manager's removal
        is 409 if the member changed after it was checked (2484f2cf).
        Removal also stops the person's running timer in this project, in the
        same transaction (cfd836f3)."""
        scope = authorize_members_route(slug)
        storage = current_app.storage
        existing = storage.get_membership(slug, principal_sub)  # NotFound -> 404
        if scope == "manager" and existing is not None and not _is_plain_staff(existing):
            abort(403, message=_MANAGER_SCOPE_MSG)
        try:
            if scope == "manager" or existing is None:
                # 2484f2cf: conditional on what was just checked, so a member
                # promoted in the meantime is never removed by a manager (-> 409).
                # Read as absent (any caller) is the idempotent no-op at that
                # read, so a member created since is never removed unseen.
                storage.remove_member(slug, principal_sub, expected=existing)
            else:
                # An admin may remove any member whatever its state, so there
                # is no read-dependent decision to protect: unconditional.
                storage.remove_member(slug, principal_sub)
        except MemberChanged:
            _audit("remove_conflict", slug, scope, principal_sub, existing,
                   None, None, level=logging.WARNING)
            raise
        if existing is not None:
            _audit("remove", slug, scope, principal_sub, existing, None, None)
        return ""
