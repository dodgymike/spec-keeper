"""Project-membership management (ISO-3) — global-admin-gated.

Wires up the storage membership methods added (dormant) in ISO-1
(``list_members`` / ``add_member`` / ``remove_member``) as an HTTP surface:

  * ``GET    /api/v1/projects/<slug>/members``                  — list members.
  * ``POST   /api/v1/projects/<slug>/members``                  — add/update a
    member (idempotent upsert); 201 on create, 200 on update.
  * ``DELETE /api/v1/projects/<slug>/members/<principal_sub>``  — remove
    (idempotent) -> 204.

All three routes are gated on the GLOBAL admin permission (``spec-admins``) via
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
  * **Money-bearing grants.** Writing a membership with role ``manager`` or
    ``billing: true`` additionally requires ``caller_is_billing_grantor()``: the
    verified ``sub`` must be in ``BILLING_GRANTOR_SUBS``. Being a global admin is
    not enough, so an admin agent cannot self-grant money visibility (H1).
    Revoking (DELETE, or a POST to a lesser role) needs no grantor.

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

from flask import current_app
from flask.views import MethodView
from flask_smorest import Blueprint, abort

from ..helpers import (
    ROLE_MANAGER,
    ROLE_STAFF,
    authorize_members_route,
    caller_is_billing_grantor,
    current_identity,
    member_has_billing,
)
from ..schemas import MemberIn, MemberOut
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

        The membership is replaced whole: an omitted ``billing`` is false.
        403 when a manager steps outside staff-without-billing, or when the
        result would carry billing and the caller is not a billing grantor.
        409 when the membership changed between this request's read and its
        write (2484f2cf): re-read and retry."""
        scope = authorize_members_route(slug)
        storage = current_app.storage
        existing = storage.get_membership(slug, data["principal_sub"])
        role, billing = data["role"], bool(data.get("billing", False))
        if scope == "manager" and (
            role != ROLE_STAFF or billing
            or (existing is not None and not _is_plain_staff(existing))
        ):
            abort(403, message=_MANAGER_SCOPE_MSG)
        if (role == ROLE_MANAGER or billing) and not caller_is_billing_grantor():
            abort(403, message=_GRANTOR_MSG)
        # 2484f2cf: the write is conditional on ``existing`` being unchanged,
        # so a concurrent grant is never silently overwritten by a decision
        # made from a stale read; a lost race is MemberChanged -> 409, re-read
        # and retry.
        try:
            member = storage.add_member(
                slug, data["principal_sub"], data.get("principal_name"), role,
                billing=billing, expected=existing,
            )
        except MemberChanged:
            _audit("upsert_conflict", slug, scope, data["principal_sub"], existing,
                   role, billing, level=logging.WARNING)
            raise
        _audit("upsert", slug, scope, data["principal_sub"], existing, role, billing)
        return (member, 200) if existing is not None else member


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
