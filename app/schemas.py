"""Marshmallow schemas.

These are the single source of truth for both request validation and the
auto-generated OpenAPI document that agents consume.
"""
from __future__ import annotations

import os
import re
import unicodedata
import uuid as _uuid_mod
from datetime import timedelta

from flask import current_app
from marshmallow import (
    EXCLUDE,
    Schema,
    ValidationError,
    fields,
    post_dump,
    post_load,
    pre_load,
    validate,
    validates,
    validates_schema,
)

from .jira_url import (
    DEFAULT_ALLOWED_HOST_SUFFIXES,
    JiraUrlError,
    validate_jira_base_url,
)
from .models import (Priority, RelationKind, TaskStatus, LeaseState,  # noqa: F401
                     TERMINAL_STATUSES)
from .storage.base import RESERVE_SEED_MAX
from .storage.changelog import CHANGELOG_NAMESPACE
from .storage.locks import LOCK_FENCE_NAMESPACE
from .config import INVITE_TTL_MAX_DAYS
from .storage.rates import MAX_AMOUNT_MINOR_PER_HOUR

# RES-1 P1-B: reservations share the SAME ``counters``/audit keyspace as the
# server's OWN internal counters (the resource-lease fence, the change-log
# sequence — see ``app/services.py:_next_lock_fence``/``_next_change_seq``).
# A caller-chosen ``namespace`` must never be able to seed or pollute one of
# those, so the reserved names are imported from their single source of truth
# rather than retyped as string literals here.
RESERVATION_RESERVED_NAMESPACES = frozenset({LOCK_FENCE_NAMESPACE, CHANGELOG_NAMESPACE})
_NAMESPACE_CHARSET_RE = r"\A[A-Za-z0-9][A-Za-z0-9._:/-]*\Z"


def _jira_allowed_suffixes():
    """Effective Jira host allow-list (config-driven, defaulted). Read inside a
    request/app context so a deployment can widen it via
    ``JIRA_ALLOWED_HOST_SUFFIXES`` without touching code."""
    try:
        configured = current_app.config.get("JIRA_ALLOWED_HOST_SUFFIXES")
    except RuntimeError:  # no app context (e.g. schema import at build time)
        configured = None
    return configured or DEFAULT_ALLOWED_HOST_SUFFIXES

STATUS_VALUES = [s.value for s in TaskStatus]
#: 6bd5fecf: the statuses ``POST .../release`` may reset to — the OPEN ones
#: (todo, in_progress, blocked, deferred). A terminal reset_to would finish a
#: task while skipping complete's ownership guard and recording no commit;
#: finishing goes through ``/complete``. Derived from TERMINAL_STATUSES: a new
#: terminal status must be added there (the 409 guards and renew already need
#: it); a new open status becomes a release target by default. The OpenAPI enum
#: test pins the set, so any growth is a deliberate decision.
RELEASE_RESET_VALUES = [s.value for s in TaskStatus if s not in TERMINAL_STATUSES]
PRIORITY_VALUES = [p.value for p in Priority]
RELATION_VALUES = [r.value for r in RelationKind]
# Roles an AGENT can be enrolled at (ISO-1 / ONBOARD-2). Deliberately NOT widened by
# ACCESS-4: an agent enrollment token can never mint a staff/manager membership, so
# agent principals never reach the billing permission through enrollment.
ROLE_VALUES = ["reader", "writer", "admin"]
# Every project-membership role (ACCESS-4 adds the lookhere human roles). staff ==
# writer on today's routes (read + write; own-time arrives with TIME). manager ==
# staff + manage staff members of the project + the ``billing`` permission.
MEMBER_ROLE_VALUES = ROLE_VALUES + ["staff", "manager"]
# SEC-FIX-7: the allowed board sections for tasks AND epics — the same four the
# SPEC.md parser (``specmd._section_of``) resolves to and the storage layer persists
# (services.py / dynamo.py default to "backlog"). Previously validated on epics but
# NOWHERE on tasks or the full-fidelity import path.
SECTION_VALUES = ["backlog", "to_do", "in_progress", "completed"]
# SEC-FIX-8: length caps on free-text fields. Generous enough for real usage but
# bounded well under MAX_CONTENT_LENGTH (4 MiB) to stop oversized-payload / storage
# bloat / log-amplification. ``TITLE`` for one-line headings, ``TEXT`` for prose bodies.
MAX_TITLE_LEN = 512
MAX_TEXT_LEN = 16384

from .specmd import TASK_TAG_MAX_LEN, TASK_TAGS_MAX_ITEMS  # noqa: E402  (one source, shared with SPEC.md import)


def _task_tags_field(**kw):
    """The ONE task-tags field (1db572ce): at most ``TASK_TAGS_MAX_ITEMS`` tags, each
    1..``TASK_TAG_MAX_LEN`` chars. Used by TaskIn, TaskPatch and the JSON import
    document so create, PATCH and import reject identically on both backends."""
    limits = (f"At most {TASK_TAGS_MAX_ITEMS} tags, each 1-{TASK_TAG_MAX_LEN} "
              "characters; otherwise 422.")
    md = dict(kw.pop("metadata", None) or {})
    md["description"] = f"{md['description']} {limits}" if md.get("description") else limits
    return fields.List(
        fields.Str(validate=validate.Length(min=1, max=TASK_TAG_MAX_LEN)),
        validate=validate.Length(max=TASK_TAGS_MAX_ITEMS), metadata=md, **kw)

#: Cap on the dev-only resource-lease ``holder`` body field (LOCK-4). Short: it
#: names one agent, and when auth is on the field is ignored entirely. (The
#: task-lease ``TaskRenewIn.agent`` used to borrow this constant; it now carries
#: ``TASK_OWNER_VALIDATORS`` along with the rest of the task-identity surface, so
#: the two surfaces can be retuned independently.)
LOCK_HOLDER_MAX_LEN = 200


# --------------------------------------------------------------------------- #
# Projects
# --------------------------------------------------------------------------- #
#: The shape a NEW project slug must have (d02c8c45 / 0df21f0b): an ASCII
#: alphanumeric, then up to 63 of ``[A-Za-z0-9._-]`` — 1..64 chars, URL-path-safe.
#: It excludes ``#`` in particular: the DynamoDB adapter composes keys as
#: ``P#<slug>#...``, so a slug containing ``#`` (e.g. ``a#OWN#q``) can make one
#: project's GSI partition equal another's. Enforced on CREATE only — existing
#: projects are never re-validated, so a legacy slug outside this shape stays
#: readable, patchable and deletable. Shared with ``/me/project-folders`` so a
#: project that can be created can always be filed.
PROJECT_SLUG_RE = r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z"
PROJECT_SLUG_MESSAGE = (
    "Project slug must be 1-64 characters: a letter or digit, then letters, "
    "digits, '.', '_' or '-' (no '#', '/', spaces or other characters)."
)
PROJECT_SLUG_VALIDATOR = validate.Regexp(PROJECT_SLUG_RE, error=PROJECT_SLUG_MESSAGE)


# --------------------------------------------------------------------------- #
# CLIENT-4: the client override cascade. ``client_id`` is the OVERRIDE (null =
# inherit); ``effective_client_id`` = task ?? epic ?? project, computed on read.
# The writable field is a plain string ON PURPOSE: a uuid-typed field would answer
# a malformed id with marshmallow's own 422 body, distinguishable from the storage
# layer's fixed "Client not found." 422 for an unknown or unattached one.
# --------------------------------------------------------------------------- #
_CLIENT_OVERRIDE_DESCRIPTION = (
    "Client override: the public_id of a client ATTACHED to this project, or null "
    "to inherit. An unknown, unattached, being-detached or malformed id is 422 "
    "{\"message\": \"Client not found.\"} (identical body in every case). "
    "Billing on the project (role manager, or billing: true) is needed, else 403: on a "
    "task or epic for ANY non-null value, even one equal to the inherited client "
    "(decision 6f8752fc); on the project, and for null on a task or epic, only when "
    "it would CHANGE a task's effective client (task ?? epic ?? project; decision "
    "cb325a28). Checked after a malformed id (422) and before the attachment. A task "
    "change bumps version.")


def _client_override_field():
    return fields.Str(allow_none=True, metadata={"description": _CLIENT_OVERRIDE_DESCRIPTION})


def _client_override_out():
    return fields.Str(allow_none=True, dump_only=True, metadata={
        "description": "This entity's OWN client override (null = inherits)."})


def _effective_client_out(chain: str):
    return fields.Str(allow_none=True, dump_only=True, metadata={
        "description": f"The client this work is for: {chain}. Computed on read, "
                       "never stored; null when no level names one."})


def _sprint_policy_value(value):
    """SPRINT-12/13: ``off``, ``advisory`` or ``enforced``. The switch to
    ``enforced`` has a storage precondition (``sprint_backfill``: 409
    ``sprint_backfill_required`` / ``epic_markers_not_ready``)."""
    if value not in ("off", "advisory", "enforced"):
        raise ValidationError("Must be one of: off, advisory, enforced.")


#: SPRINT-11 (H-S9). One text for ProjectOut and ProjectPatch.
_CLAIM_PREFERS_ACTIVE_SPRINT_DOC = (
    "SPRINT-11: when true, `claim-next` WITHOUT a `sprint` filter first tries the "
    "project's active sprint (active or closing), then, when that finds nothing, "
    "claims as if unfiltered (so backlog and unscheduled tasks are still handed "
    "out). A `sprint` sent in the claim body always wins. Default false: claims "
    "ignore sprints. Set with PATCH (project admin).")


class ProjectIn(Schema):
    slug = fields.Str(
        required=True,
        validate=PROJECT_SLUG_VALIDATOR,
        metadata={"description": (
            "URL-safe unique key, e.g. 'corsearch'. 1-64 chars matching "
            "``[A-Za-z0-9][A-Za-z0-9._-]{0,63}``; anything else is a 422. "
            "Immutable after creation (there is no rename).")},
    )
    name = fields.Str(required=True)
    description = fields.Str(allow_none=True)
    default_branch = fields.Str(load_default="main")


class ProjectOut(Schema):
    public_id = fields.Str(dump_only=True)
    slug = fields.Str()
    name = fields.Str()
    description = fields.Str(allow_none=True)
    default_branch = fields.Str()
    created_at = fields.DateTime(dump_only=True)
    updated_at = fields.DateTime(dump_only=True)
    # CLIENT-4: also the project's effective client (the top of the cascade).
    client_id = _client_override_out()
    claim_prefers_active_sprint = fields.Bool(dump_default=False, metadata={
        "description": _CLAIM_PREFERS_ACTIVE_SPRINT_DOC})
    sprint_policy = fields.Str(allow_none=True, metadata={"description": (
        "SPRINT-12: the project's own sprint policy (`off`, `advisory`, `enforced`), "
        "or null when never set (then `effective_sprint_policy` is the server "
        "default). See `effective_sprint_policy`.")})
    effective_sprint_policy = fields.Method("_effective_sprint_policy", dump_only=True, metadata={
        "description": (
            "SPRINT-12: the policy in force: `sprint_policy`, else the server default "
            "(`SPRINT_POLICY_DEFAULT`, `off` or `advisory`). `advisory`: a task or epic "
            "create or PATCH that leaves an open item without a sprint succeeds and "
            "carries the `sprint_missing` advisory. `off`: nothing is checked.")})
    sprint_enforce_after = fields.Date(allow_none=True, metadata={"description": (
        "SPRINT-12: informational date from which the project may require a sprint. "
        "Nothing flips on it; it is copied into each `sprint_missing` advisory.")})

    def _effective_sprint_policy(self, obj):
        from .sprint_policy import effective_policy
        return effective_policy(obj)


class SprintBackfillOut(Schema):
    """SPRINT-13: one ``POST /projects/{slug}/sprint-backfill`` request."""
    tasks_moved = fields.Int(metadata={"description": (
        "Open tasks this request moved into `backlog` (they had no sprint, or a "
        "closed/cancelled one; leaving one writes history with reason `backfill`).")})
    epics_moved = fields.Int(metadata={"description": (
        "Open epics in no open sprint that this request added to `backlog`.")})
    has_more = fields.Bool(metadata={"description": (
        "True: the time budget ran out (or a task kept changing); re-send the same "
        "request until false. False: nothing unscheduled was left when it read "
        "(apart from `failed` and `untrackable`).")})
    untrackable = fields.Int(metadata={"description": (
        "Open unscheduled items whose id is a legacy non-uuid (DynamoDB data imported "
        "before STATUSLOG-5). They cannot carry a sprint, so they are never moved and "
        "never counted against `enforced`. Always 0 on Postgres.")})
    failed = fields.List(fields.Dict(), metadata={"description": (
        "Items a write refused, as `{\"item\": \"task <public_id>\" | \"epic <key>\", "
        "\"error\"}` (at most 50). They stay unscheduled, so the switch to `enforced` "
        "is still refused until they are fixed by hand; re-sending does not help.")})


class ProjectPatch(Schema):
    name = fields.Str()
    description = fields.Str(allow_none=True)
    default_branch = fields.Str()
    # CLIENT-4: not on ProjectIn: a new project has no attachments yet, so attach
    # the client (POST /projects/{slug}/clients/{id}), then PATCH this.
    client_id = _client_override_field()
    # JSON true/false only (no "yes"/1 coercion), like the portal settings.
    claim_prefers_active_sprint = fields.Bool(truthy={True}, falsy={False}, metadata={
        "description": _CLAIM_PREFERS_ACTIVE_SPRINT_DOC})
    # SPRINT-12 (H-S6). These two need project admin OR manager (the rest of a
    # project PATCH needs admin); see ``blueprints/projects.py``.
    sprint_policy = fields.Str(allow_none=True, validate=lambda v: _sprint_policy_value(v),
                               metadata={"description": (
        "SPRINT-12: `off`, `advisory` or `enforced`; null returns the project to the "
        "server default. SPRINT-13: switching to `enforced` is refused with 409 "
        "`sprint_backfill_required` (with `unscheduled_open_count`) while any open "
        "task or epic has no open sprint (run `POST .../sprint-backfill` first), and "
        "on DynamoDB with 409 `epic_markers_not_ready` until the project's epic "
        "markers are reconciled. Project admin or manager.")})
    sprint_enforce_after = fields.Date(allow_none=True, metadata={"description": (
        "SPRINT-12: informational date (`YYYY-MM-DD`) or null. Project admin or manager.")})


# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #
class AgentIn(Schema):
    slug = fields.Str(required=True)
    display_name = fields.Str(allow_none=True)
    kind = fields.Str(load_default="agent", validate=validate.OneOf(["agent", "human"]))


class AgentOut(Schema):
    public_id = fields.Str(dump_only=True)
    project = fields.Str(allow_none=True, dump_only=True)  # owning project's slug
    slug = fields.Str()
    display_name = fields.Str(allow_none=True)
    kind = fields.Str()
    created_at = fields.DateTime(dump_only=True)


# --------------------------------------------------------------------------- #
# Project membership (ISO-1) — dormant: the data model + validation only. No
# route wires these up and nothing enforces authorization from them yet.
# --------------------------------------------------------------------------- #
class MemberIn(Schema):
    principal_sub = fields.Str(
        required=True,
        # ACCESS-4: bounded, because managers can now write it and it reaches the
        # member_change audit log. Cognito subs are 36 chars, usernames <= 128.
        validate=validate.Length(min=1, max=128),
        metadata={"description": (
            "The principal's immutable Cognito 'sub'. Server-verified identity — "
            "callers pass the sub proven by the auth layer, never a client value."
        )},
    )
    principal_name = fields.Str(
        allow_none=True,
        metadata={"description": (
            "Display label only (e.g. agent/user name); informational, not an "
            "identity. Omitted on an update -> the stored name is kept; send null "
            "to clear it (7fed3218)."
        )},
    )
    role = fields.Str(
        validate=validate.OneOf(MEMBER_ROLE_VALUES),
        metadata={"description": (
            "One of reader/writer/admin/staff/manager. Required to ADD a member "
            "(422 without it); omitted on an update, the stored role is kept "
            "(7fed3218). manager carries the billing permission; granting it "
            "requires a billing grantor (ACCESS-4)."
        )},
    )
    billing = fields.Bool(
        metadata={"description": (
            "Explicit per-project grant of the billing permission (money, rates, "
            "other people's time), independent of role. Omitted on an update -> "
            "the stored value is KEPT (7fed3218): billing changes only when sent. "
            "Omitted on a create -> false. Granting it requires a billing grantor; "
            "sending false revokes it. A global spec-admins group never implies "
            "billing (decision H1)."
        )},
    )


class MemberOut(Schema):
    project_slug = fields.Str(dump_only=True)
    principal_sub = fields.Str()
    principal_name = fields.Str(allow_none=True)
    role = fields.Str()
    billing = fields.Bool(metadata={"description": (
        "True iff this member holds an explicit billing grant. The effective "
        "billing permission is role == manager OR billing."
    )})
    created_at = fields.DateTime(dump_only=True)


class MemberSelfOut(MemberOut):
    """The VERIFIED caller's own membership of a project (``GET .../members/me``)."""
    global_admin = fields.Bool(dump_only=True, metadata={"description": (
        "True iff the verified token carries the global admin group."
    )})
    isolation_enforced = fields.Bool(dump_only=True, metadata={"description": (
        "PROJECT_ISOLATION_ENFORCED: whether membership gates this project."
    )})
    effective_permissions = fields.List(fields.Str(), dump_only=True, metadata={"description": (
        "Sorted subset of read/write/admin the caller holds on THIS project, by the "
        "same rules as the `require_project_perm` project gate: the token's global-group permissions, "
        "intersected with the role's permissions when isolation is enforced and the "
        "caller is not a global admin. Route-specific extra gates (agent-writer group, "
        "billing/human marker, manager scope) are NOT reflected. Billing is NOT reported here: it also needs "
        "the human marker, so use the stored `billing` grant only as a grant."
    )})


# --------------------------------------------------------------------------- #
# Money fields (4410e910). A field that carries an amount, a rate, per-person
# time or client-visible billing configuration is marked with ``money_field`` and
# declared on a ``BillingGatedSchema``. Its key is then dropped from every dump
# (single rows, ``many=True`` list rows, nested schemas) unless
# ``helpers.response_may_carry_money()``: billing on the URL's ``<slug>``, no
# global-admin bypass, human callers only. The key is ABSENT, never null. The
# marker is published in OpenAPI as ``x-money: true``.
#
# The marker governs RESPONSES only, so ``tests/test_money_isolation.py`` accepts
# it only on a ``dump_only`` field of a ``BillingGatedSchema``. A money INPUT
# field belongs on a money-guarded route (``helpers.guard_money_blueprint``) and
# an explicit, justified entry in that test's ``_FIELD_ALLOW_LIST``.
#
# The marker acts only where a gated schema is DUMPED. Idempotency replay bodies
# are stored once and replayed verbatim to the next caller with the same key, so
# they are dumped with money WITHHELD for everyone (``idempotency.withhold_money``,
# b25d80dc): a replay never carries a marked key. It does not reach other output
# built without a gated schema: ``EventOut.payload``, ``ChangeOut.snapshot``, the
# ``export_doc`` / import / ``copy_backend`` documents, or a ``fields.Dict``/
# ``Raw``/``Method``/``Function`` value. Keep money out of those paths.
# --------------------------------------------------------------------------- #
MONEY_FIELD_FLAG = "x-money"


def money_field(field: fields.Field) -> fields.Field:
    """Mark ``field`` as money; returns it. Declare it on a ``BillingGatedSchema``.

    Never ``fields.Pluck`` a marked key: for a caller without billing the key is
    stripped first, so the pluck raises (a 500, fail-closed, not a leak)."""
    field.metadata[MONEY_FIELD_FLAG] = True
    return field


def is_money_field(field: fields.Field) -> bool:
    return field.metadata.get(MONEY_FIELD_FLAG) is True


class BillingGatedSchema(Schema):
    """A schema whose ``money_field`` keys are stripped for callers without billing.

    The hook is a per-item ``post_dump``, so it runs for every row of a
    ``many=True`` dump and inside every ``fields.Nested`` of this class. It never
    mutates the schema, so a schema instance shared across requests is safe.
    A subclass must not override the hook or ``dump``, nor add another
    ``post_dump`` (marshmallow orders hooks by name, so one could copy a value
    before the strip): ``tests/test_money_isolation.py`` fails if it does."""

    @post_dump
    def _strip_money_fields(self, data, **kwargs):
        keys = [f.data_key if f.data_key is not None else name
                for name, f in self.dump_fields.items() if is_money_field(f)]
        if not keys or not any(k in data for k in keys):
            return data
        from .helpers import response_may_carry_money
        if not response_may_carry_money():
            for k in keys:
                data.pop(k, None)
        return data


# --------------------------------------------------------------------------- #
# Clients (CLIENT-3). The field rules live in ONE place, app/storage/clients.py,
# which both adapters also call; these schemas delegate to it, so anything the
# storage check refuses is a 422 here. The HTTP layer is stricter in one place:
# ``Length(max=255)`` measures the RAW name, storage measures it after trimming
# (do not "fix" that with a pre_load strip: strip() also removes \t/\n, which
# storage rejects as control characters). ``portal_settings`` is NOT writable here:
# it is client-visible configuration, which under H1 needs billing on a project,
# and the global client routes have no project. Unknown fields keep marshmallow's
# default RAISE, so sending it is a 422.
# --------------------------------------------------------------------------- #
class _ClientFieldsMixin:
    _client_partial = False

    @validates_schema
    def _shared_rules(self, data, **kwargs):
        from .storage.clients import validate_client_fields
        try:
            validate_client_fields(data, partial=self._client_partial)
        except ValueError as exc:  # fixed messages; never echo the input
            raise ValidationError(str(exc)) from None


class ClientIn(_ClientFieldsMixin, Schema):
    name = fields.Str(required=True, validate=validate.Length(min=1, max=255), metadata={
        "description": "Display name, at most 255 characters as sent; surrounding spaces are "
                       "trimmed before storing. No control characters."})
    currency = fields.Str(required=True, validate=validate.Regexp(r"^[A-Z]{3}$"), metadata={
        "description": "One ISO 4217 code, three upper-case letters (e.g. GBP)."})


class ClientPatch(_ClientFieldsMixin, Schema):
    _client_partial = True
    name = fields.Str(validate=validate.Length(min=1, max=255))
    currency = fields.Str(validate=validate.Regexp(r"^[A-Z]{3}$"))


class ClientQuery(Schema):
    include_archived = fields.Bool(load_default=False, metadata={
        "description": "Include archived clients (never deleted, only archived)."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


class ProjectClientQuery(Schema):
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


class ClientOut(Schema):
    """A client. Deliberately NOT ``portal_settings``: see ``ProjectClientOut``."""
    public_id = fields.Str(dump_only=True, metadata={"description": "Canonical lower-case uuid."})
    name = fields.Str(dump_only=True)
    currency = fields.Str(dump_only=True)
    archived_at = fields.DateTime(dump_only=True, allow_none=True, metadata={
        "description": "Set once archived. Archived clients stay attached and listed on "
                       "their projects but cannot be newly attached."})
    created_at = fields.DateTime(dump_only=True)
    updated_at = fields.DateTime(dump_only=True)


class ClientPortalSettingsOut(BillingGatedSchema):
    """What the client is shown of time and money (H3). Both false by default.
    Normalised server-side: a value counts as on only when it is exactly ``true``,
    and ``show_amounts`` is on only together with ``show_hours``."""
    show_hours = money_field(fields.Bool(dump_only=True))
    show_amounts = money_field(fields.Bool(dump_only=True))


class ProjectClientOut(ClientOut, BillingGatedSchema):
    portal_settings = money_field(fields.Nested(ClientPortalSettingsOut, dump_only=True, metadata={
        "description": (
            "THIS project's settings for the client (per client and project; a newly "
            "attached project starts with both false). "
            "Present ONLY when the caller holds billing on THIS project (role manager, or "
            "billing: true). Absent, not null, for everyone else, including global admins "
            "(decision H1). Test each flag for exactly true."
        )}))


# --------------------------------------------------------------------------- #
# Rates (BILLING-2; decisions H6-H8). The storage and its rules land here
# (app/storage/rates.py); the routes, and so the input schema, are BILLING-3.
# Every rate read is billing data: a route serves this only behind
# ``require_project_billing``, and the money fields are marked so a dump for a
# caller without billing drops them even if a guard is ever missed.
# --------------------------------------------------------------------------- #
class RateOut(BillingGatedSchema):
    """One insert-only, effective-dated rate. A change is a new rate; nothing is
    updated or deleted. In force at T: the newest ``effective_from <= T``, the
    most specific scope (task, epic, project, client) winning."""
    public_id = fields.Str(dump_only=True, metadata={"description": "Canonical lower-case uuid."})
    scope_type = fields.Str(dump_only=True, metadata={
        "description": "client, project, epic or task."})
    scope_id = fields.Str(dump_only=True, metadata={
        "description": "The public_id of the client, project, epic or task."})
    rate_kind = money_field(fields.Str(dump_only=True, metadata={
        "description": "tracked, agent, or status:<task status>."}))
    amount_minor_per_hour = money_field(fields.Int(dump_only=True, metadata={
        "description": "Integer minor units of currency per hour (never a float)."}))
    currency = money_field(fields.Str(dump_only=True, metadata={
        "description": "ISO 4217 code: the client's currency when the rate was set."}))
    effective_from = fields.DateTime(dump_only=True)
    created_by_sub = fields.Str(dump_only=True, metadata={
        "description": "Verified user id (Cognito sub) of the manager who set it."})
    created_at = fields.DateTime(dump_only=True)


_RATE_KIND_DOC = ("tracked (people's timers), agent (agent run time), or "
                  "status:<task status> (time a task spends in that status).")
_RATE_AMOUNT_DOC = ("Integer minor units of `currency` per hour (pence for GBP), "
                    f"0 to {MAX_AMOUNT_MINOR_PER_HOUR}. A JSON integer: a float, a string or a "
                    "boolean is a 422.")
_RATE_CURRENCY_DOC = ("ISO 4217 code. Must equal the currency of the client this "
                      "scope bills to (422 otherwise, and 422 when the scope has no "
                      "client yet).")
_RATE_EFFECTIVE_DOC = ("Optional timezone-aware time the rate takes effect from (years "
                       "2000-2999). Default: now. A past value is a back-dated "
                       "correction, recorded as such in the audit log; it never "
                       "rewrites an older rate.")


class _RateFieldsIn(Schema):
    """Fields every new rate carries. ``unknown=RAISE`` (the default) stays: an
    unknown key is a 422."""
    rate_kind = fields.Str(required=True, validate=validate.Length(min=1, max=64),
                           metadata={"description": _RATE_KIND_DOC})
    amount_minor_per_hour = fields.Int(
        required=True, strict=True, validate=validate.Range(min=0, max=MAX_AMOUNT_MINOR_PER_HOUR),
        metadata={"description": _RATE_AMOUNT_DOC})
    currency = fields.Str(required=True, validate=validate.Regexp(r"^[A-Z]{3}$"),
                          metadata={"description": _RATE_CURRENCY_DOC})
    effective_from = fields.AwareDateTime(metadata={"description": _RATE_EFFECTIVE_DOC})


class RateIn(_RateFieldsIn):
    """A new project, epic or task rate (BILLING-3). Insert-only: to change a
    rate, POST a new one. Client rates use ``/projects/{slug}/clients/{id}/rates``."""
    scope_type = fields.Str(required=True, validate=validate.OneOf(
        ["project", "epic", "task"],
        error="scope_type must be project, epic or task here; set a client rate "
              "on /projects/{{slug}}/clients/{{client_id}}/rates."),
        metadata={"description": "project, epic or task."})
    scope_id = fields.Str(required=True, validate=validate.Length(min=1, max=64), metadata={
        "description": "The public_id of this project (scope_type project), or of one of "
                       "its epics or tasks. Unknown, malformed or another project's: 404."})


class ClientRateIn(_RateFieldsIn):
    """A new client rate (BILLING-3): the fallback for every project, epic and
    task of every project the client is attached to."""


class RateQuery(Schema):
    scope_type = fields.Str(validate=validate.OneOf(["project", "epic", "task"]), metadata={
        "description": "Only rates set on this kind of scope."})
    scope_id = fields.Str(validate=validate.Length(min=1, max=64), metadata={
        "description": "Only rates set on this scope (a public_id). Needs scope_type."})
    rate_kind = fields.Str(validate=validate.Length(min=1, max=64), metadata={
        "description": "Only rates of this kind."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


class ClientRateQuery(Schema):
    rate_kind = fields.Str(validate=validate.Length(min=1, max=64), metadata={
        "description": "Only rates of this kind."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


# --------------------------------------------------------------------------- #
# Per-user project folders (/me/project-folders) — a PERSONAL layout keyed on the
# server-verified caller, never project data. The caps bound the stored document
# to ~217 KB worst case (100 x 64 astral-plane chars, each 12 bytes as an escaped
# JSON surrogate pair, + 2000 x 64-char slugs) — under DynamoDB's 400 KB item limit.
# --------------------------------------------------------------------------- #
PROJECT_FOLDERS_MAX = 100          # folders per user
PROJECT_FOLDER_NAME_MAX = 64       # chars, after trimming
PROJECT_FOLDERS_MAX_SLUGS = 2000   # slug entries across ALL folders
PROJECT_FOLDER_SLUG_MAX = 64       # chars per slug
# The project-slug shape a folder may reference — the same shape ``ProjectIn``
# enforces on create (``PROJECT_SLUG_RE``); a slug outside it is a 422 here.
PROJECT_FOLDER_SLUG_RE = PROJECT_SLUG_RE


# Rejected in a folder name: Cc control; Cs lone surrogate (Postgres JSONB rejects
# it -> would 500 on one backend and store on the other); Co private use; Zl/Zp
# line/paragraph separators; and Cf format characters (bidi overrides/isolates
# that visually reverse a name, zero-width/invisible ones that make a blank-looking
# "unique" name) — EXCEPT the two emoji need: U+200D (ZWJ sequences) and the tag
# characters U+E0020-U+E007F (subdivision flags).
_FOLDER_NAME_BAD_CATEGORIES = frozenset({"Cc", "Cs", "Co", "Zl", "Zp", "Cf"})


def _folder_name_char_ok(ch: str) -> bool:
    if ch == "\u200d" or "\U000e0020" <= ch <= "\U000e007f":
        return True
    return unicodedata.category(ch) not in _FOLDER_NAME_BAD_CATEGORIES


def _folder_name_key(value: str) -> str:
    """The UNIQUENESS key of a name: trimmed, NFC-normalised, casefolded, so
    composed/decomposed and differently-cased forms collide. The STORED name is
    only trimmed (returned exactly as sent otherwise) — the dashboard matches its
    unsaved folders to server-assigned ids by name, so the server must not
    rewrite it."""
    return unicodedata.normalize(
        "NFC", unicodedata.normalize("NFC", value.strip()).casefold())


def _validate_folder_name(value: str) -> None:
    if any(unicodedata.category(ch) == "Cs" for ch in value):
        raise ValidationError("Folder name must not contain lone surrogates.")
    name = value.strip()
    if not 1 <= len(name) <= PROJECT_FOLDER_NAME_MAX:
        raise ValidationError(
            f"Folder name must be 1-{PROJECT_FOLDER_NAME_MAX} characters after trimming.")
    if not all(_folder_name_char_ok(ch) for ch in name):
        raise ValidationError(
            "Folder name must not contain control, bidi-override or zero-width characters.")


def _validate_folder_id(value: str | None) -> None:
    if value is None:
        return
    try:
        _uuid_mod.UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise ValidationError("Folder id must be a UUID (or omitted to have one assigned).")


_FOLDER_SLUG_COMPILED = re.compile(PROJECT_FOLDER_SLUG_RE)


def _validate_folder_slugs(slugs: list) -> None:
    """ONE error per folder for the first bad slug (echoing at most 64 chars of
    it), not one per element: per-element errors let a pre-auth ~3 MB body of long
    invalid slugs come back as a ~3 MB 422."""
    for slug in slugs:
        if not _FOLDER_SLUG_COMPILED.match(slug):
            shown = slug[:PROJECT_FOLDER_SLUG_MAX] + ("..." if len(slug) > PROJECT_FOLDER_SLUG_MAX else "")
            raise ValidationError(f"'{shown}' is not a valid project slug.")


class ProjectFolderIn(Schema):
    id = fields.Str(
        allow_none=True, load_default=None, validate=_validate_folder_id,
        metadata={"description": (
            "Folder id. A valid UUID is kept (normalised to canonical lowercase); "
            "omit it (or send null) and the server assigns one.")},
    )
    name = fields.Str(
        required=True, validate=_validate_folder_name,
        metadata={"description": (
            f"1-{PROJECT_FOLDER_NAME_MAX} chars after trimming, no control, bidi or "
            "zero-width characters; unique per user, compared case-insensitively "
            "(after NFC). Stored and returned exactly as sent, minus surrounding "
            "whitespace.")},
    )
    position = fields.Int(
        allow_none=True, load_default=None,
        metadata={"description": (
            "Accepted so a GET body can be PUT back verbatim, but IGNORED: array "
            "order is authoritative and the server renumbers 0..n-1.")},
    )
    projects = fields.List(
        fields.Str(),
        load_default=list,
        validate=[validate.Length(max=PROJECT_FOLDERS_MAX_SLUGS), _validate_folder_slugs],
        metadata={"description": (
            "Project slugs in display order. A project may appear in at most one "
            "folder. Slugs the caller cannot currently see (including ones that do "
            "not exist) are silently DROPPED on write and filtered out on read.")},
    )


class ProjectFoldersIn(Schema):
    """``PUT /me/project-folders`` body: the WHOLE layout (replace, not patch)."""

    @pre_load
    def _cap_raw(self, data, **_kw):
        """Enforce the count caps on the RAW body, before any element is parsed.

        Marshmallow deserialises (and validates) every list element before a
        ``Length`` validator runs, and ``@blp.arguments`` runs before auth — so
        without this a single unauthenticated ~4 MiB body could burn seconds of
        CPU and produce a tens-of-MB error envelope. One short error instead; the
        ``Length`` validators stay as a backstop."""
        folders = data.get("folders") if isinstance(data, dict) else None
        if isinstance(folders, list):
            if len(folders) > PROJECT_FOLDERS_MAX:
                raise ValidationError(f"At most {PROJECT_FOLDERS_MAX} folders.", "folders")
            total = sum(len(f["projects"]) for f in folders
                        if isinstance(f, dict) and isinstance(f.get("projects"), list))
            if total > PROJECT_FOLDERS_MAX_SLUGS:
                raise ValidationError(
                    f"At most {PROJECT_FOLDERS_MAX_SLUGS} project entries in total.",
                    "folders")
        return data

    folders = fields.List(
        fields.Nested(ProjectFolderIn), required=True,
        validate=validate.Length(max=PROJECT_FOLDERS_MAX),
        metadata={"description": f"At most {PROJECT_FOLDERS_MAX} folders, no nesting."},
    )

    @validates_schema
    def _cross_folder(self, data, **_kw):
        folders = data.get("folders") or []
        names: set[str] = set()
        ids: set[str] = set()
        slugs: set[str] = set()
        total = 0
        for f in folders:
            key = _folder_name_key(f["name"])
            if key in names:
                raise ValidationError(
                    "Folder names must be unique (case-insensitive).", "folders")
            names.add(key)
            if f.get("id") is not None:
                fid = str(_uuid_mod.UUID(f["id"]))
                if fid in ids:
                    raise ValidationError("Folder ids must be unique.", "folders")
                ids.add(fid)
            for slug in f.get("projects") or []:
                total += 1
                if slug in slugs:
                    raise ValidationError(
                        f"Project '{slug}' appears more than once; a project may "
                        "be in at most one folder.", "folders")
                slugs.add(slug)
        if total > PROJECT_FOLDERS_MAX_SLUGS:
            raise ValidationError(
                f"At most {PROJECT_FOLDERS_MAX_SLUGS} project entries in total.",
                "folders")

    @post_load
    def _normalise(self, data, **_kw):
        """Trim names (nothing else), canonicalise/assign ids, renumber positions
        by array order."""
        data["folders"] = [
            {
                "id": str(_uuid_mod.UUID(f["id"])) if f.get("id") else str(_uuid_mod.uuid4()),
                "name": f["name"].strip(),
                "position": i,
                "projects": list(f.get("projects") or []),
            }
            for i, f in enumerate(data.get("folders") or [])
        ]
        return data


class ProjectFolderOut(Schema):
    id = fields.Str()
    name = fields.Str()
    position = fields.Int()
    projects = fields.List(fields.Str())


class ProjectFoldersOut(Schema):
    folders = fields.List(fields.Nested(ProjectFolderOut))
    version = fields.Int(metadata={"description": (
        "Optimistic-lock version; also the ETag (\"v<n>\"). 0 = never saved.")})


# --------------------------------------------------------------------------- #
# Epics
# --------------------------------------------------------------------------- #
from .storage.sprint_membership import EPIC_CREATE_SPRINTS_MAX as _EPIC_CREATE_SPRINTS_MAX  # noqa: E402,E501


class EpicIn(Schema):
    key = fields.Str(required=True, metadata={"description": "ID prefix, e.g. 'RULEPERF'"})
    title = fields.Str(required=True)
    description = fields.Str(allow_none=True)
    section = fields.Str(
        load_default="backlog",
        validate=validate.OneOf(SECTION_VALUES),
    )
    position = fields.Float(load_default=1000.0)
    client_id = _client_override_field()
    # SPRINT-6: the sprints the epic starts in. ``_sprint_ref`` is defined in the
    # sprints section below; the lambda looks it up when a value is validated.
    sprints = fields.List(
        fields.Str(validate=lambda v: _sprint_ref(v)),
        validate=validate.Length(max=_EPIC_CREATE_SPRINTS_MAX), metadata={
            "description": "SPRINT-6: sprints the new epic starts in (keys, public_ids or "
                           f"`backlog`; at most {_EPIC_CREATE_SPRINTS_MAX}). Each must be "
                           "planned or active (or the backlog): 409 `sprint_not_open` "
                           "otherwise, 404 for an unknown one. Afterwards use POST/DELETE "
                           ".../epics/{key}/sprints."})


#: SPRINT-1: the ``advisories`` key documented on write-response schemas. It is
#: filled by the app-level ``after_request`` hook (``app/advisories.py``), never
#: by the DTO, so marshmallow never emits it itself. ``AdvisoryOut`` is named,
#: not referenced, so schemas defined before it (``EpicOut``) can use this.
def _advisories_out():
    return fields.List(fields.Nested("AdvisoryOut"), dump_only=True, metadata={
        "description": "Present ONLY on a successful write (POST/PUT/PATCH/DELETE) "
                       "that has something to warn about; absent otherwise, and never "
                       "on GET or list rows. Mirrored by the X-Spec-Advisory header "
                       "(comma-separated codes)."})


class EpicOut(Schema):
    public_id = fields.Str(dump_only=True)
    key = fields.Str()
    title = fields.Str()
    description = fields.Str(allow_none=True)
    section = fields.Str()
    position = fields.Float()
    client_id = _client_override_out()
    effective_client_id = _effective_client_out("epic ?? project")
    sprints = fields.List(fields.Str(), dump_only=True, metadata={
        "description": "SPRINT-6: keys of the sprints the epic is in now, sorted (an epic "
                       "may be in several). Change with POST/DELETE .../epics/{key}/sprints; "
                       "PATCH does not accept it."})
    # SPRINT-12: ``sprint_missing`` on POST /epics and PATCH /epics/{key}.
    advisories = _advisories_out()


class ClientEpicOut(Schema):
    """An epic as a CLIENT-role caller sees it (ACCESS-7). An explicit
    ALLOW-LIST, deliberately NOT derived from ``EpicOut``. Never ``position``
    (gaps hint at hidden epics; the list is already in board order), ``section``,
    or the client fields (the effective client is always the caller's own)."""
    public_id = fields.Str(dump_only=True)
    key = fields.Str()
    title = fields.Str()
    description = fields.Str(allow_none=True)


class EpicPatch(Schema):
    title = fields.Str()
    description = fields.Str(allow_none=True)
    section = fields.Str(
        validate=validate.OneOf(SECTION_VALUES)
    )
    position = fields.Float()
    client_id = _client_override_field()


# --------------------------------------------------------------------------- #
# Milestones and sprints (SPRINT-4; SPRINTS_DEEPDIVE.md §4.1, §4.2, §5.1)
# The field rules live in app/storage/milestones.py and app/storage/sprints.py,
# which both adapters also apply. These schemas restate the bounds so OpenAPI
# shows them and a bad body is a 422 before storage sees it. Unknown fields keep
# marshmallow's default RAISE (422). Keys are checked with ``key_ok`` (a
# fullmatch), never ``validate.Regexp``: that uses ``re.match``, and ``$`` also
# matches before a final newline.
# --------------------------------------------------------------------------- #
from .storage import milestones as _MS  # noqa: E402
from .storage import sprints as _SP  # noqa: E402
from .storage.errors import InvalidInput  # noqa: E402

_PLAN_KEY_DOC = ("1-64 characters: letters, digits, '.', '_' or '-', starting with a "
                 "letter or digit. Unique per project, immutable.")


def _plan_key(value):
    if not _MS.key_ok(value):
        raise ValidationError(_MS.KEY_MESSAGE)


def _sprint_ref(value):
    if value is not None and not (_MS.key_ok(value) or _MS.public_id_ok(value)):
        raise ValidationError("Must be a sprint key, 'backlog' or null.")


_SPRINT_REF_DOC = (
    "SPRINT-5: the sprint this task is in (one at a time): a sprint key (or its "
    "public_id), `backlog` (the project's backlog sprint, created on first use) or "
    "null (no sprint). Only a planned or active sprint (or the backlog) can be "
    "joined: 409 `sprint_not_open` otherwise; an unknown sprint is 404. Sending the "
    "sprint the task is already in changes nothing. Leaving a sprint records a "
    "closed interval in the task's sprint history.")


def _sprint_ref_field():
    return fields.Str(allow_none=True, validate=_sprint_ref,
                      metadata={"description": _SPRINT_REF_DOC})


class EpicSprintIn(Schema):
    """Add an epic to one sprint (SPRINT-6). Idempotent."""
    sprint = fields.Str(required=True, validate=_sprint_ref, metadata={
        "description": "A sprint key (or public_id) or `backlog`. Already a member: 200, "
                       "nothing changes (never refused). Otherwise the sprint must be "
                       "planned or active (or the backlog): 409 `sprint_not_open`; unknown: "
                       "404."})


class SprintHistoryOut(Schema):
    """One interval of sprint membership (SPRINT-7). A row with ``left_at`` null
    is the OPEN interval: the entity is in that sprint now."""
    entity_type = fields.Str(metadata={"description": "task or epic."})
    entity_id = fields.Str(attribute="entity_pubid", metadata={
        "description": "The task's or epic's public_id (outlives the entity)."})
    entity_key = fields.Str(allow_none=True, metadata={
        "description": "Display only, as of the move."})
    sprint = fields.Str(attribute="sprint_key")
    sprint_id = fields.Str(attribute="sprint_pubid", allow_none=True)
    joined_at = fields.AwareDateTime()
    left_at = fields.AwareDateTime(allow_none=True, metadata={
        "description": "Null for the open interval (a current membership)."})
    left_reason = fields.Str(allow_none=True, metadata={
        "description": "moved, removed, deleted (later also carried_over, "
                       "sprint_cancelled, backfill); null when open."})
    to_sprint = fields.Str(attribute="to_sprint_key", allow_none=True, metadata={
        "description": "The sprint it moved to (tasks); null when removed, deleted or open."})
    actor_sub = fields.Str(allow_none=True, metadata={
        "description": "The VERIFIED caller who made the move. Null without a verified token, "
                       "on open rows, AND unless you hold billing on the project or it is "
                       "your own move (the status-history rule: a move can share a PATCH "
                       "with a status change)."})
    actor_label = fields.Str(allow_none=True, metadata={
        "description": "Display label only, never an identity (can be an e-mail address). "
                       "Null under the same rule as actor_sub."})
    entity_version = fields.Int(allow_none=True, metadata={
        "description": "Tasks: the version BEFORE the move. Null for epics and open rows."})


class SprintHistoryQuery(Schema):
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


class SprintPastMembersQuery(SprintHistoryQuery):
    kind = fields.Str(validate=validate.OneOf(("task", "epic")), metadata={
        "description": "Only tasks or only epics."})
    start = fields.AwareDateTime(metadata={"description": "Only rows that LEFT at or after "
                                                          "this time (with a zone)."})
    end = fields.AwareDateTime(metadata={"description": "Only rows that LEFT at or before "
                                                        "this time (with a zone)."})

    @validates_schema
    def _order(self, data, **kwargs):
        if data.get("start") and data.get("end") and data["end"] < data["start"]:
            raise ValidationError("end must not be before start.", "end")


def _sprint_filter(value):
    if value in ("none", "active"):
        return
    if value is not None and not (_MS.key_ok(value) or _MS.public_id_ok(value)):
        raise ValidationError("Must be a sprint key or public_id, 'backlog', "
                              "'active' or 'none'.")


class EpicListQuery(Schema):
    sprint = fields.Str(validate=lambda v: _sprint_filter(v), metadata={"description": (
        "SPRINT-8: only epics in this sprint now (a key, public_id or `backlog`); `none` "
        "for epics in no sprint; `active` for the active iteration's (empty when none). "
        "An unknown sprint is 404. Strongly consistent on both backends.")})


class SprintItemsQuery(Schema):
    kind = fields.Str(load_default="task", validate=validate.OneOf(("task", "epic")), metadata={
        "description": "`task` (default): the sprint's current tasks as task-list rows; "
                       "`epic`: its current epics as epic rows."})
    status = fields.Str(validate=validate.OneOf(STATUS_VALUES), metadata={
        "description": "Tasks only: one status."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))

    @validates_schema
    def _status_is_for_tasks(self, data, **kwargs):
        if data.get("status") and data.get("kind") == "epic":
            raise ValidationError("status applies to kind=task only.", "status")


def _no_control_chars(value):
    """Names and titles: the folder-name character rule (no control, surrogate,
    private-use, line/paragraph-separator or format characters such as bidi
    overrides and zero-width spaces; ZWJ and emoji tag characters allowed), so a
    name shown in the dashboard cannot be reversed or look blank."""
    _storable_text(value)
    if not all(_folder_name_char_ok(ch) for ch in value):
        raise ValidationError("Must not contain control, bidi-override or zero-width "
                              "characters (tabs and newlines included).")


def _storable_text(value):
    """NUL and lone surrogates: Postgres cannot store them, DynamoDB would, so
    both are refused (the same rule as storage ``milestones.require_storable``)."""
    if "\x00" in value or any(unicodedata.category(ch) == "Cs" for ch in value):
        raise ValidationError("Must not contain NUL or lone surrogate characters.")


def _page_limit():
    return fields.Int(load_default=200, validate=validate.Range(min=1, max=1000), metadata={
        "description": "Page size, 1-1000 (default 200). Follow `Link` until `X-Has-More` "
                       "is false."})


def _page_offset():
    return fields.Int(load_default=0, validate=validate.Range(min=0))


class MilestoneIn(Schema):
    key = fields.Str(required=True, validate=_plan_key, metadata={"description": _PLAN_KEY_DOC})
    title = fields.Str(required=True, validate=[
        validate.Length(min=1, max=_MS.TITLE_MAX), _no_control_chars])
    description = fields.Str(allow_none=True, validate=[
        _storable_text, validate.Length(max=_MS.DESCRIPTION_MAX)])
    due_date = fields.Date(allow_none=True, metadata={
        "description": "YYYY-MM-DD; informational, nothing changes on it."})
    state = fields.Str(validate=validate.OneOf(_MS.STATES), metadata={
        "description": "Default `open`."})


class MilestonePatch(Schema):
    title = fields.Str(validate=[validate.Length(min=1, max=_MS.TITLE_MAX), _no_control_chars])
    description = fields.Str(allow_none=True, validate=[
        _storable_text, validate.Length(max=_MS.DESCRIPTION_MAX)])
    due_date = fields.Date(allow_none=True)
    state = fields.Str(validate=validate.OneOf(_MS.STATES), metadata={
        "description": "`closed` is refused with 409 `milestone_has_open_sprints` while a "
                       "planned, active or closing sprint targets the milestone."})


class MilestoneOut(Schema):
    public_id = fields.Str()
    key = fields.Str()
    title = fields.Str()
    description = fields.Str(allow_none=True)
    due_date = fields.Date(allow_none=True)
    state = fields.Str()
    version = fields.Int()
    created_at = fields.DateTime()
    updated_at = fields.DateTime()
    created_by_sub = fields.Str(allow_none=True, metadata={
        "description": "The verified creator; null in open local or API-key mode."})
    created_by_label = fields.Str(allow_none=True)


class MilestoneQuery(Schema):
    state = fields.Str(validate=validate.OneOf(_MS.STATES))
    limit = _page_limit()
    offset = _page_offset()


_SPRINT_ITERATION_REQUIRED = ("key", "name", "start_date", "end_date", "milestone")


class SprintIn(Schema):
    """An iteration (``kind`` omitted or ``iteration``): ``key``, ``name``,
    ``start_date``, ``end_date`` and ``milestone`` required. ``{"kind":
    "backlog"}`` alone returns the project's backlog sprint, creating it on first
    use."""
    kind = fields.Str(load_default=_SP.KIND_ITERATION, validate=validate.OneOf(_SP.KINDS))
    key = fields.Str(validate=_plan_key, metadata={
        "description": _PLAN_KEY_DOC + " `backlog` (any case) is reserved."})
    name = fields.Str(validate=[validate.Length(min=1, max=_SP.NAME_MAX), _no_control_chars])
    goal = fields.Str(allow_none=True, validate=[_storable_text, validate.Length(max=_SP.GOAL_MAX)])
    start_date = fields.Date(metadata={"description": "YYYY-MM-DD; planning data only."})
    end_date = fields.Date(metadata={"description": "YYYY-MM-DD, not before start_date."})
    milestone = fields.Str(validate=_plan_key, metadata={
        "description": "Key of an OPEN milestone of this project."})

    @validates_schema
    def _by_kind(self, data, **kwargs):
        if data.get("kind") == _SP.KIND_BACKLOG:
            if set(data) - {"kind"}:
                raise ValidationError("A backlog sprint takes no other fields.", "kind")
            return
        missing = [f for f in _SPRINT_ITERATION_REQUIRED if f not in data]
        if missing:
            raise ValidationError({f: ["Missing data for required field."] for f in missing})


class SprintPatch(Schema):
    name = fields.Str(validate=[validate.Length(min=1, max=_SP.NAME_MAX), _no_control_chars])
    goal = fields.Str(allow_none=True, validate=[_storable_text, validate.Length(max=_SP.GOAL_MAX)])
    start_date = fields.Date(metadata={"description": "Only while planned or active."})
    end_date = fields.Date(metadata={"description": "Only while planned or active."})
    milestone = fields.Str(validate=_plan_key, metadata={
        "description": "Only while planned; an OPEN milestone."})


class SprintOut(Schema):
    public_id = fields.Str()
    key = fields.Str()
    name = fields.Str()
    goal = fields.Str(allow_none=True)
    start_date = fields.Date(allow_none=True)
    end_date = fields.Date(allow_none=True)
    state = fields.Str(metadata={"description": "planned, active, closing, closed or cancelled."})
    kind = fields.Str(metadata={"description": "iteration or backlog."})
    milestone = fields.Str(attribute="milestone_key", allow_none=True)
    carry_over_to = fields.Str(allow_none=True)
    closed_at = fields.DateTime(allow_none=True)
    version = fields.Int()
    created_at = fields.DateTime()
    updated_at = fields.DateTime()
    created_by_sub = fields.Str(allow_none=True)
    created_by_label = fields.Str(allow_none=True)


class SprintActionIn(Schema):
    """Start and cancel take no body. An absent body or ``{}`` is fine; any JSON
    field (or a JSON ``null``) is a 422, so a JSON ``version`` is never mistaken
    for an If-Match. A non-JSON body is not parsed at all (ignored)."""


class SprintCloseIn(Schema):
    """SPRINT-9: the optional body of ``close`` and ``cancel``. Any other field
    (or a JSON ``null`` body) is a 422, as for start."""
    carry_over_to = fields.Str(validate=_sprint_ref, metadata={
        "description": "Where unfinished tasks go: a sprint key (or public_id) or "
                       "`backlog`. Omitted: the ONE other planned sprint of the same "
                       "milestone, if there is exactly one; otherwise 422 "
                       "`carry_over_target_required` when there is unfinished work. "
                       "Ignored-equal on a resume; a different one while the recorded "
                       "target is open is 409 `close_in_progress`."})


class _JsonBool(fields.Boolean):
    """JSON ``true``/``false`` only: ``1``/``0`` hash equal to ``True``/``False``,
    so the ``truthy``/``falsy`` sets alone would accept them."""

    def _deserialize(self, value, attr, data, **kwargs):
        if not isinstance(value, bool):
            raise self.make_error("invalid", input=value)
        return value


class SprintCloseOnlyIn(SprintCloseIn):
    """The body of ``close`` only: ``cancel`` keeps ``SprintCloseIn``, so the
    field is an unknown-field 422 there."""
    confirm_cross_milestone = _JsonBool(metadata={
        "description": "Send `true` to carry unfinished tasks into the backlog or "
                       "another milestone's sprint; without it that target is 409 "
                       "`carry_over_cross_milestone`. JSON booleans only. Not "
                       "recorded: a resume (202 re-send) needs it again."})


class SprintCloseOut(SprintOut):
    """SPRINT-9: the sprint after this request plus what the sweep did."""
    carried = fields.Int(metadata={"description": "Tasks THIS request moved to the target."})
    stayed_done = fields.Int(metadata={
        "description": "Tasks of the sprint that are done (they stay in it)."})
    stayed_excluded = fields.Int(metadata={
        "description": "Tasks of the sprint that are cancelled or superseded (they stay)."})
    complete = fields.Bool(metadata={
        "description": "False (with HTTP 202): the sweep ran out of time; re-send the "
                       "same request to finish."})


class ProgressByStatusOut(Schema):
    todo = fields.Int()
    in_progress = fields.Int()
    blocked = fields.Int()
    deferred = fields.Int()
    other = fields.Int(metadata={
        "description": "A stored status outside the enum (DynamoDB imports only); "
                       "usually 0. The five keys always sum to `open`."})


class _ProgressCountsMixin(Schema):
    """SPRINT-10 counts (H-S1 A / H-S2 A: tasks, counted)."""
    total = fields.Int(attribute="counts.total", metadata={
        "description": "Tasks in scope (currently in the sprint / in a sprint targeting "
                       "the milestone)."})
    done = fields.Int(attribute="counts.done")
    excluded = fields.Int(attribute="counts.excluded", metadata={
        "description": "cancelled + superseded: out of the denominator."})
    open = fields.Int(attribute="counts.open", metadata={
        "description": "Everything else (total - done - excluded)."})
    by_status = fields.Nested(ProgressByStatusOut, attribute="counts.by_status", metadata={
        "description": "`open` split by status; every key always present, summing "
                       "to `open`."})
    percent_done = fields.Float(attribute="counts.percent_done", allow_none=True, metadata={
        "description": "100 * done / (total - excluded), one decimal; null when that is 0."})


class SprintProgressRowOut(_ProgressCountsMixin):
    sprint = fields.Str(attribute="sprint.key")
    sprint_id = fields.Str(attribute="sprint.public_id")
    name = fields.Str(attribute="sprint.name")
    state = fields.Str(attribute="sprint.state")
    start_date = fields.Date(attribute="sprint.start_date", allow_none=True)
    end_date = fields.Date(attribute="sprint.end_date", allow_none=True)


class MilestoneProgressOut(_ProgressCountsMixin):
    """SPRINT-10: a milestone's progress over every sprint that targets it."""
    milestone = fields.Str(attribute="milestone.key")
    milestone_id = fields.Str(attribute="milestone.public_id")
    title = fields.Str(attribute="milestone.title")
    state = fields.Str(attribute="milestone.state", metadata={
        "description": "The MILESTONE's state: open or closed."})
    due_date = fields.Date(attribute="milestone.due_date", allow_none=True)
    by_sprint = fields.List(fields.Nested(SprintProgressRowOut), metadata={
        "description": "Every sprint targeting the milestone (any state), ordered by "
                       "(start_date, key) as GET /sprints; zero rows included. `state` "
                       "here is the SPRINT's state."})


class SprintProgressOut(_ProgressCountsMixin):
    """SPRINT-10: a sprint's own counts plus its milestone's progress."""
    sprint = fields.Str(attribute="sprint.key")
    sprint_id = fields.Str(attribute="sprint.public_id")
    name = fields.Str(attribute="sprint.name")
    state = fields.Str(attribute="sprint.state")
    kind = fields.Str(attribute="sprint.kind")
    start_date = fields.Date(attribute="sprint.start_date", allow_none=True)
    end_date = fields.Date(attribute="sprint.end_date", allow_none=True)
    milestone = fields.Str(attribute="sprint.milestone_key", allow_none=True)
    milestone_progress = fields.Nested(MilestoneProgressOut, attribute="milestone",
                                       allow_none=True, metadata={
        "description": "The milestone's progress (as GET /milestones/{key}/progress); null "
                       "for the backlog sprint (and, on DynamoDB only, if the milestone "
                       "item is missing after a bad import)."})


def _sprint_state_filter(value):
    """One sprint state or a comma-separated list of them; the same rule
    ``list_sprints`` applies on both backends (``sprints.require_state_filter``)."""
    try:
        _SP.require_state_filter(value)
    except InvalidInput as exc:
        raise ValidationError(str(exc)) from None


class SprintQuery(Schema):
    state = fields.Str(validate=_sprint_state_filter, metadata={
        "description": "One state, or a comma-separated list such as `active,closing` (each one of "
                       "`" + "`, `".join(_SP.STATES) + "`). `active` also matches the backlog sprint, "
                       "so pair it with `kind=iteration`. The current sprint is the iteration in "
                       "`active` or `closing`: `?state=active,closing&kind=iteration` returns it in one query."})
    kind = fields.Str(validate=validate.OneOf(_SP.KINDS))
    milestone = fields.Str(validate=_plan_key, metadata={
        "description": "Only sprints targeting this milestone key."})
    limit = _page_limit()
    offset = _page_offset()


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #
class CommitRefOut(Schema):
    sha = fields.Str()
    repo = fields.Str(allow_none=True)
    test_summary = fields.Str(allow_none=True)
    created_at = fields.DateTime(dump_only=True)


#: ACCESS-7: who may read a note. ``internal`` (the default) is staff and
#: agents only; ``client`` is also shown to a client who can see the task or
#: epic. Values mirror ``app.storage.clients.NOTE_VISIBILITIES``.
NOTE_VISIBILITY_VALUES = ["internal", "client"]


class NoteIn(Schema):
    body = fields.Str(required=True, validate=validate.Length(max=MAX_TEXT_LEN),
                      metadata={"description": "The note text."})
    author = fields.Str(allow_none=True, validate=validate.Length(max=256), metadata={
        "description": "Who is writing it (an agent slug, or a gate's name when posting "
                       "on its behalf). Stored as 'author_label', unverified. Under "
                       "Cognito the stored 'author' is the verified caller instead (L8)."})
    visibility = fields.Str(
        load_default="internal", validate=validate.OneOf(NOTE_VISIBILITY_VALUES),
        metadata={"description": (
            "Who may read the note: 'internal' (default; staff and agents only) or "
            "'client' (also shown to a client who can see the task or epic). Only a "
            "HUMAN caller may write 'client' (403 otherwise).")})


class NoteOut(Schema):
    author = fields.Str(allow_none=True, metadata={"description": (
        "Who wrote it. Under Cognito: the VERIFIED caller's username, whatever "
        "the body said (on the deployed pool the username is the caller's sub, "
        "an opaque id). With auth off or static API keys: the 'author' the "
        "request sent, unverified, as before.")})
    author_label = fields.Str(allow_none=True, metadata={"description": (
        "The 'author' the request SENT, unverified: a display label, never an "
        "identity. A read-only gate's note posted by its caller keeps the gate's "
        "name here while 'author' names the poster. Null when none was sent.")})
    body = fields.Str()
    created_at = fields.DateTime(dump_only=True)
    visibility = fields.Str(metadata={"description": "'internal' or 'client'."})


class ClientNoteOut(Schema):
    """A note as a CLIENT-role caller sees it (ACCESS-7). An explicit
    ALLOW-LIST, deliberately NOT derived from ``NoteOut``: a field added to the
    internal schema must never reach a client by inheritance. No ``author``
    (staff and agent identities are never shown to clients, H8) and no
    ``visibility`` (a client is only ever given client-visible notes: the
    storage read filters them, this schema does not)."""
    body = fields.Str()
    created_at = fields.DateTime(dump_only=True)
    from_you = fields.Method("_from_you", dump_only=True, metadata={
        "description": "True when you wrote it through the portal (it carries your "
                       "client's stamp and your verified identity as its author); "
                       "false for everything else. Never who wrote it."})

    @staticmethod
    def _from_you(note) -> bool:
        """46be3e06 (folded into PORTAL-3): the stored author is the VERIFIED
        caller (L8: username, else sub) and a portal comment is stamped with the
        client it was made as, so a staff note can never match: compare both."""
        from .helpers import verified_client_scopes
        from .storage.authorship import verified_caller
        me = verified_caller()
        mine = set(verified_client_scopes().values())  # this request's verified client
        return bool(me) and getattr(note, "client_id", None) in mine \
            and getattr(note, "author", None) == me


class ProjectNoteOut(Schema):
    """A note in the project-wide feed: tagged with its scope and source key
    (`task` or `epic`, whichever it belongs to)."""
    scope = fields.Str()  # "task" | "epic"
    task = fields.Str(allow_none=True)
    epic = fields.Str(allow_none=True)
    author = fields.Str(allow_none=True, metadata={"description": (
        "Who wrote it. Under Cognito: the VERIFIED caller's username, whatever "
        "the body said (on the deployed pool the username is the caller's sub, "
        "an opaque id). With auth off or static API keys: the 'author' the "
        "request sent, unverified, as before.")})
    author_label = fields.Str(allow_none=True, metadata={"description": (
        "The 'author' the request SENT, unverified: a display label, never an "
        "identity. A read-only gate's note posted by its caller keeps the gate's "
        "name here while 'author' names the poster. Null when none was sent.")})
    body = fields.Str()
    created_at = fields.DateTime(dump_only=True)
    visibility = fields.Str(metadata={"description": "'internal' or 'client'."})


class NoteQuery(Schema):
    scope = fields.Str(
        load_default="all",
        validate=validate.OneOf(["task", "epic", "all"]),
        metadata={"description": "Which notes to include (default all)."},
    )
    author = fields.Str(metadata={"description": (
        "Filter to one author/agent: matches the verified 'author' OR the "
        "'author_label' (so a gate's notes posted by its caller are found).")})
    task = fields.Str(metadata={"description": "Filter to one task (key or public_id)."})
    epic = fields.Str(metadata={"description": "Filter to one epic (key)."})
    since = fields.DateTime(metadata={"description": "Only notes at/after this time (ISO 8601)."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


class AdvisoryOut(Schema):
    """SPRINT-1: one advisory on a successful write response (see
    ``app/advisories.py``). ``code`` is the stable contract; ``message`` is
    prose and may change."""
    code = fields.Str(required=True, metadata={
        "description": "Stable machine-readable code, e.g. reopen_without_flag. Branch on this."})
    field = fields.Str(allow_none=True, metadata={
        "description": "The request field the advisory is about, or null."})
    phase = fields.Str(metadata={
        "description": "Rollout phase: 'advisory' = accepted and warned; a later phase "
                       "will reject the same request."})
    enforce_after = fields.Str(allow_none=True, metadata={
        "description": "Informational ISO date after which enforcement is planned, or "
                       "null. Nothing flips automatically on it."})
    message = fields.Str(metadata={"description": "Human-readable prose; may change."})


class TaskOut(Schema):
    public_id = fields.Str(dump_only=True)
    display_id = fields.Str(dump_only=True)
    key = fields.Str(allow_none=True)
    epic_key = fields.Str(allow_none=True, dump_only=True)
    title = fields.Str()
    description = fields.Str(allow_none=True)
    status = fields.Enum(TaskStatus, by_value=True)
    priority = fields.Enum(Priority, by_value=True, allow_none=True)
    component = fields.Str(allow_none=True)
    proof_cmd = fields.Str(allow_none=True)
    status_note = fields.Str(allow_none=True)
    section = fields.Str()
    owner = fields.Str(allow_none=True)
    lease_expires_at = fields.DateTime(allow_none=True, dump_only=True)
    position = fields.Float()
    version = fields.Int(dump_only=True, metadata={"description": "Optimistic-lock token; send back as If-Match."})
    tags = fields.List(fields.Str(), dump_only=True)
    commits = fields.List(fields.Nested(CommitRefOut), dump_only=True)
    notes = fields.List(fields.Nested(NoteOut), dump_only=True)
    created_at = fields.DateTime(dump_only=True)
    updated_at = fields.DateTime(dump_only=True)
    completed_at = fields.DateTime(allow_none=True, dump_only=True)
    # JIRA-12 (merged from origin/main): linked Jira issue + last sync error,
    # read-only on the task. Postgres-backed (columns on the SQLAlchemy Task model);
    # null on the DynamoDB backend until the Jira feature is adapted to storage.
    jira_issue_key = fields.Str(allow_none=True, dump_only=True, metadata={"description": "Linked Jira issue key, e.g. PROJ-123."})
    jira_sync_error = fields.Str(allow_none=True, dump_only=True, metadata={"description": "Last Jira sync error message, if any."})
    # STATUSLOG-3: the task's status clock (server clock, written in the same
    # transaction as every status change). Per TASK, never per person: it is
    # the task's wall-clock time in each status, whoever moved it. Allow-listed
    # as not-money in tests/test_money_isolation.py for exactly that reason.
    status_entered_at = fields.AwareDateTime(allow_none=True, dump_only=True, metadata={
        "description": "When the task entered its CURRENT status (server clock). Set on "
                       "every task created since status history began (an import restarts "
                       "it). Null for an older task that has not changed status since, or "
                       "when the recorded clock is not timing the current status (a status "
                       "written without the clock, e.g. by an older server version after a "
                       "rollback). Time in the current status so far is "
                       "now - status_entered_at; it is NOT in status_seconds."})
    status_seconds = fields.Dict(
        keys=fields.Str(), values=fields.Int(), allow_none=True, dump_only=True, metadata={
            "description": "Cumulative CLOSED time per status, in whole seconds: "
                           "{status: seconds}. Each closed interval is floored to whole "
                           "seconds before summing, so it can be up to one second per "
                           "interval short of summing GET .../status-history. Statuses "
                           "never left are absent; the open interval is not included. "
                           "A task created since status history began starts at {}; null "
                           "for an older task that has not changed status since."})
    client_id = _client_override_out()
    effective_client_id = _effective_client_out("task ?? epic ?? project")
    # SPRINT-5: the current sprint (one at a time, H-S3).
    sprint = fields.Str(attribute="sprint_key", allow_none=True, dump_only=True, metadata={
        "description": "Key of the sprint the task is in now (`backlog` for the backlog "
                       "sprint), or null. Set it with `sprint` on create or PATCH."})
    sprint_entered_at = fields.AwareDateTime(allow_none=True, dump_only=True, metadata={
        "description": "When the task joined its current sprint; null without one."})
    advisories = _advisories_out()

    class Meta:
        # Deliberately present (not just implicit) so TaskListOut.Meta below can
        # inherit from it explicitly. A child ``class Meta`` SHADOWS the parent's
        # entirely rather than merging with it (verified empirically) — so
        # without ``class Meta(TaskOut.Meta):`` on TaskListOut, adding e.g.
        # ``unknown = EXCLUDE`` or ``ordered = True`` here later would silently
        # NOT apply to list rows, and list/detail serialization would diverge
        # without anyone touching TaskListOut at all.
        pass


class TaskListOut(TaskOut):
    """The LIST projection (``GET /projects/{slug}/tasks``): identical to
    ``TaskOut`` except ``commits`` and ``notes`` are OMITTED, not emitted
    empty — a task with hundreds of notes previously made a single list row
    megabytes wide (unbounded per-row fan-out) and forced an extra hydration
    query per row on DynamoDB. Fetch a task's notes/commits from the detail
    endpoint, ``GET /projects/{slug}/tasks/{ident}`` (still ``TaskOut``, still
    includes both in full)."""
    class Meta(TaskOut.Meta):
        # Inherits (rather than shadows) whatever TaskOut.Meta carries — see the
        # comment on TaskOut.Meta above — while still adding the list-only
        # exclusion below.
        exclude = ("commits", "notes", "advisories")


class ClientTaskOut(Schema):
    """A task as a CLIENT-role caller sees it (ACCESS-7, BOARDS_DEEPDIVE §6.3).

    An explicit ALLOW-LIST, deliberately NOT derived from ``TaskOut``: a field
    added to the internal schema must never reach a client by inheritance.
    Never: ``owner``, ``lease_expires_at``, ``commits``, ``proof_cmd``, the Jira
    fields, ``status_note``, ``component``, ``tags``, ``priority``, ``section``,
    ``version``, ``status_seconds``, the client fields, and no time or money.
    Never the task's ``key`` or ``display_id`` either (project-wide key numbers
    and prefixes can reveal hidden tasks and other clients' epics) nor
    ``position`` (gaps hint at hidden tasks): a client names a task by
    ``public_id``, and the list is already in board order. ``notes`` are the
    client-visible notes only, filtered by the storage read."""
    public_id = fields.Str(dump_only=True)
    epic_key = fields.Str(allow_none=True, dump_only=True, metadata={
        "description": "The task's epic, or null when it has none the client can see."})
    title = fields.Str()
    description = fields.Str(allow_none=True)
    status = fields.Enum(TaskStatus, by_value=True)
    status_entered_at = fields.AwareDateTime(allow_none=True, dump_only=True, metadata={
        "description": "When the task entered its current status (server clock)."})
    notes = fields.List(fields.Nested(ClientNoteOut), dump_only=True)
    created_at = fields.DateTime(allow_none=True, dump_only=True, metadata={
        "description": "When the task was created, or when it became your client's if "
                       "that was later (never earlier than the hand-over); null when the "
                       "hand-over time is not recorded."})
    updated_at = fields.DateTime(allow_none=True, dump_only=True, metadata={
        "description": "Never earlier than the hand-over; null when it is not recorded."})
    completed_at = fields.DateTime(allow_none=True, dump_only=True)


class ClientTaskListOut(ClientTaskOut):
    """The client LIST projection: ``ClientTaskOut`` without ``notes`` (the
    same rule as ``TaskListOut``). Derived from the CLIENT allow-list only."""
    class Meta:
        exclude = ("notes",)


# --------------------------------------------------------------------------- #
# STATUSLOG-3 / STATUSLOG-9: a task's status history
# (GET /projects/{slug}/tasks/{ident}/status-history)
# --------------------------------------------------------------------------- #
#: Longest ``[start, end]`` one status-history read may name (STATUSLOG-9).
STATUS_HISTORY_MAX_DAYS = 366


class StatusHistoryQuery(Schema):
    """Optional time filter plus offset paging. An interval is returned when it
    OVERLAPS ``[start, end]`` (``left_at >= start`` and ``entered_at <= end``),
    unclipped. Times must carry a zone; ``end`` must not be before ``start``;
    the two may be at most ``STATUS_HISTORY_MAX_DAYS`` apart."""
    start = fields.AwareDateTime(metadata={
        "description": "Only intervals that ended at or after this time (with a zone). "
                       "Default: no lower bound."})
    end = fields.AwareDateTime(metadata={
        "description": "Only intervals that began at or before this time (with a zone). "
                       "Default: no upper bound."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))

    @validates_schema
    def _range(self, data, **_kw):
        start, end = data.get("start"), data.get("end")
        if start is None or end is None:
            return
        if end < start:
            raise ValidationError("end must not be before start.", "end")
        if end - start > timedelta(days=STATUS_HISTORY_MAX_DAYS):
            raise ValidationError(
                f"The range may span at most {STATUS_HISTORY_MAX_DAYS} days.", "end")


class StatusIntervalClientOut(Schema):
    """One CLOSED status interval, as a CLIENT-role caller sees it (STATUSLOG-9).

    An explicit ALLOW-LIST, deliberately NOT derived from ``StatusIntervalOut``:
    a field added to the internal schema must never reach a client by
    inheritance. It never carries ``actor_sub`` or ``actor_label``."""
    task_id = fields.Str(attribute="task_pubid", metadata={
        "description": "The task's public id."})
    epic_key = fields.Str(allow_none=True, metadata={
        "description": "The task's epic when it left the status."})
    status = fields.Enum(TaskStatus, by_value=True, metadata={
        "description": "The status the task was in."})
    entered_at = fields.AwareDateTime(metadata={"description": "Entered that status (server clock)."})
    left_at = fields.AwareDateTime(metadata={"description": "Left that status (server clock)."})
    to_status = fields.Enum(TaskStatus, by_value=True, allow_none=True, metadata={
        "description": "The status it moved to; null when the task was deleted."})
    source = fields.Str(metadata={
        "description": "The operation that ended the interval: patch, set_status, claim, "
                       "complete, release, supersede or delete."})
    task_version = fields.Int(metadata={
        "description": "The task's version BEFORE the transition (unique per interval)."})


class StatusIntervalOut(StatusIntervalClientOut):
    """One CLOSED status interval, as every non-client reader sees it: the
    client allow-list plus who ended it. The actor is per-person time (TIME-5
    starts and stops the mover's timer on these transitions), so both actor
    fields are null unless the caller holds billing on the project or the row
    is the caller's own move. Open intervals are never listed (use the task's
    ``status_entered_at``)."""
    actor_sub = fields.Str(allow_none=True, metadata={
        "description": "The VERIFIED Cognito sub of the caller who ended the interval. "
                       "Null when there was no verified token (static API keys, local "
                       "auth-off), AND null unless you hold billing on the project or it "
                       "is your own sub (per-person time)."})
    actor_label = fields.Str(allow_none=True, metadata={
        "description": "A display label, NEVER an identity: the verified username when a "
                       "token was present (under Cognito this can be an e-mail address), "
                       "otherwise the agent slug the request ASSERTED (claim-next or "
                       "complete 'agent'). When actor_sub is null it is an unverified "
                       "claim. Do not authorise on it. Null under the same rule as "
                       "actor_sub."})


class TaskIn(Schema):
    # NOTE: there is deliberately NO ``owner`` field on create — a task cannot be
    # created already-owned. Ownership is only ever taken via ``ClaimNextIn.agent``
    # or assigned via ``TaskPatch.owner``, both bounded by ``TASK_OWNER_VALIDATORS``
    # below. Do not add ``owner`` here without wiring it through those.
    key = fields.Str(allow_none=True, metadata={"description": "Human ID, e.g. 'P0-1'. Optional."})
    epic_key = fields.Str(allow_none=True, metadata={"description": (
        "Create the task under this epic. An epic whose effective client (epic ?? "
        "project) is not the project's own needs billing on the project, else 403 "
        "(decision 6f8752fc).")})
    title = fields.Str(required=True, validate=validate.Length(max=MAX_TITLE_LEN))
    description = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN))
    status = fields.Str(load_default="todo", validate=validate.OneOf(STATUS_VALUES))
    priority = fields.Str(allow_none=True, validate=validate.OneOf(PRIORITY_VALUES))
    component = fields.Str(allow_none=True)
    proof_cmd = fields.Str(allow_none=True)
    section = fields.Str(load_default="backlog", validate=validate.OneOf(SECTION_VALUES))
    position = fields.Float(load_default=1000.0)
    created_by = fields.Str(allow_none=True)
    tags = _task_tags_field(load_default=list)
    client_id = _client_override_field()
    sprint = _sprint_ref_field()


#: Cap on a task's ``owner``/``agent`` — the agent slug the task-identity surface
#: writes and filters on — in CHARACTERS (what OpenAPI expresses as ``maxLength``).
#: Numerically the same 200 as ``LOCK_HOLDER_MAX_LEN``, but written as its OWN
#: literal: that constant caps a dev-only lock BODY field, and retuning one surface
#: must not silently retune the other.
TASK_OWNER_MAX_LEN = 200

#: The same cap in BYTES. Be precise about which rule does what here, because the
#: three checks in ``TASK_OWNER_VALIDATORS`` close three different failures:
#:
#: * The CHARACTER cap above is what closes the SIZE split. ``tasks.owner`` is the
#:   tail of the DynamoDB GSI2 PARTITION key ``P#<slug>#OWN#<owner>``
#:   (``app/storage/keys.py`` ``gsi2_owner_pk``), written on any task upsert and on
#:   claim, and read back as the key condition of the ``?owner=`` filter (every
#:   ``K.gsi2_owner_pk`` call site in ``app/storage/dynamo.py``). DynamoDB
#:   caps a partition key at 2048 bytes; Postgres stores ``sa.Text`` and caps
#:   nothing. Measured on this branch before the fix, a 2800-byte owner through
#:   ``PATCH /tasks/{id}`` was **200 on Postgres and 503 on DynamoDB** — and 200
#:   characters can be at most 800 bytes, so the character cap ALONE already makes
#:   that unreachable.
#: * :func:`_task_owner_storable` closes the ENCODING splits (surrogate, NUL).
#: * This byte cap is therefore a POLICY bound / defence-in-depth, exactly like
#:   ``LOCK_HOLDER_MAX_BYTES`` and unlike ``LOCK_RESOURCE_MAX_BYTES`` (a hard limit,
#:   because there the char cap does NOT imply the byte limit). Do not claim it as
#:   the parity fix; it is not.
#:
#: What it DOES buy: the bound stays expressed in the unit DynamoDB actually
#: measures, so the guarantee survives a future raise of the character cap instead
#: of silently becoming a 4x-larger byte budget.
#:
#: 512 is chosen as ``LOCK_HOLDER_MAX_BYTES`` was: 4x Cognito's 128-CHARACTER
#: username maximum, so no legitimate principal-derived slug can trip it. It also
#: sits below the 800-byte worst case the character cap permits, so the rule stays
#: live rather than dead code. Headroom against the key limit: ``P#`` + ``#OWN#``
#: cost 7 bytes, so a 512-byte owner keeps GSI2PK inside 2048 for any project slug
#: up to 1529 bytes. ``ProjectIn.slug`` is now bounded to 64 ASCII chars on
#: CREATE (``PROJECT_SLUG_RE``); legacy slugs created before that bound are not
#: re-validated, so this headroom is not a guarantee for them. A literal, not an
#: expression over ``TASK_OWNER_MAX_LEN``, so raising the character cap cannot
#: silently move the byte cap.
TASK_OWNER_MAX_BYTES = 512


def _task_owner_storable(value: str) -> None:
    """Validator: the slug is text BOTH backends can actually store.

    Two values pass every length rule and still split the backends, because the
    split happens in the driver, not in the size. Both were measured on this
    branch before the fix, same request to each backend:

    * **lone surrogate** (``"\\ud800"`` — ``json.loads`` accepts one off the wire):
      Postgres raised ``UnicodeEncodeError`` inside psycopg, an unhandled 500;
      DynamoDB answered 200 and PERSISTED the unencodable slug as the owner.
    * **embedded NUL** (``"a\\x00b"`` — one byte, legal UTF-8, so no length rule
      can see it): Postgres raised ``psycopg.DataError`` ("text fields cannot
      contain NUL"), an unhandled 500; DynamoDB again answered 200 and stored it.

    Rejecting both here makes them a deterministic 422 on both backends. This is
    the same reasoning — and the same NUL case — that ``LOCK_RESOURCE_PATTERN``
    already encodes for the lease resource; only NUL is rejected here rather than
    that field's whole control/whitespace class, because ``owner`` is not carried
    in a URL path segment and needs no URL-addressability rule.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError(
            "Owner must be valid UTF-8 (no unpaired surrogates)."
        ) from exc
    if "\x00" in value:
        raise ValidationError("Owner must not contain NUL (0x00).")


def _task_owner_byte_length(value: str) -> None:
    """Validator: the UTF-8 encoding of an owner/agent slug fits
    :data:`TASK_OWNER_MAX_BYTES`.

    Keeps its OWN ``try``, rather than assuming :func:`_task_owner_storable` ran
    first: Marshmallow executes every validator in a ``validate=[...]`` list and
    accumulates their errors, so an earlier failure does NOT short-circuit this
    one. Without the guard, a lone surrogate would still reach ``.encode`` here
    and raise ``UnicodeEncodeError`` out of the validator itself — a 500 in place
    of the 422 the other validator just produced.
    """
    try:
        encoded_len = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValidationError(
            "Owner must be valid UTF-8 (no unpaired surrogates)."
        ) from exc
    if encoded_len > TASK_OWNER_MAX_BYTES:
        raise ValidationError(
            f"Owner must be at most {TASK_OWNER_MAX_BYTES} bytes when UTF-8 encoded."
        )


#: The full rule set, shared by every request field carrying a task's agent slug so
#: they cannot drift apart: ``ClaimNextIn.agent`` and ``TaskPatch.owner`` (which
#: WRITE the GSI2 key), ``TaskQuery.owner`` (which binds it into the GSI2 key
#: CONDITION of the list filter), and ``TaskRenewIn.agent`` (which compares against
#: it). Bounding only the writers would leave the read path handing unbounded text
#: to the adapters — the same reasoning that put ``LOCK_RESOURCE_VALIDATORS`` on the
#: ``<path:resource>`` URL segment and not just the acquire body.
#:
#: ``min=1`` is deliberate, and is NOT the same question as ``allow_none``. ``null``
#: stays the documented way to un-assign an owner (the fields are ``allow_none=True``,
#: and Marshmallow skips validators for ``None``); this rejects only the EMPTY STRING,
#: which is a third state that behaved differently per backend. Measured on this
#: branch: ``PATCH {"owner": ""}`` stored ``""`` on Postgres but ``None`` on DynamoDB,
#: because ``_apply_task_gsi`` (``app/storage/dynamo.py:601-607``) treats a falsy owner
#: as absent and drops both the GSI2 key and the attribute, while Postgres does a plain
#: ``setattr``. Rejecting ``""`` at the edge makes the two agree without touching either
#: adapter — the fix belongs here, since ``""`` is not a meaningful agent slug on any
#: backend. (Note ``required=True`` on ``ClaimNextIn.agent`` does NOT reject ``""``.)
TASK_OWNER_VALIDATORS = [
    validate.Length(min=1, max=TASK_OWNER_MAX_LEN),
    _task_owner_storable,
    _task_owner_byte_length,
]


def validate_task_owner(value: str) -> str:
    """Apply :data:`TASK_OWNER_VALIDATORS`; raise ``ValidationError`` on a bad
    owner/agent slug. Exported for any future non-schema entry point (the twin of
    ``validate_lock_holder``); the schema fields above use the list directly."""
    for check in TASK_OWNER_VALIDATORS:
        check(value)
    return value


#: 1db68968 / 5d0a60ff: the agent a release, ``/status`` or PATCH acts as.
_ACTING_AGENT_DESCRIPTION = (
    "The agent you assert you are, CHECKED against the task's stored owner. A "
    "task held by another owner (owner set, not finished) cannot be changed: "
    "409 'lease_not_held'. A task with no owner, or a finished one, needs no "
    "assertion. Exempt: a project admin or manager (or global admin); and a "
    "release that sends If-Match (the deliberate take-over). Falls back to the "
    "verified identity (username, then sub) when omitted — on the DEPLOYED "
    "server that is a project-namespaced alias, never an agent slug, so send "
    "this. Not a verified identity: an integrity aid against accidental "
    "clobbering, like complete's 'agent'.")


def _acting_agent_field():
    return fields.Str(allow_none=True, validate=TASK_OWNER_VALIDATORS,
                      metadata={"description": _ACTING_AGENT_DESCRIPTION})


class TaskPatch(Schema):
    title = fields.Str(validate=validate.Length(max=MAX_TITLE_LEN))
    description = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN))
    status = fields.Str(validate=validate.OneOf(STATUS_VALUES))
    status_note = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN))
    priority = fields.Str(allow_none=True, validate=validate.OneOf(PRIORITY_VALUES))
    component = fields.Str(allow_none=True)
    proof_cmd = fields.Str(allow_none=True)
    section = fields.Str(validate=validate.OneOf(SECTION_VALUES))
    position = fields.Float()
    owner = fields.Str(allow_none=True, validate=TASK_OWNER_VALIDATORS)
    epic_key = fields.Str(allow_none=True, metadata={"description": (
        "Move the task to this epic (null = none). A move that changes the task's "
        "effective client needs billing on the project, else 403 (decision cb325a28).")})
    client_id = _client_override_field()
    sprint = _sprint_ref_field()
    # d0aacd6f: validated like ``TaskIn.tags``. REPLACE semantics, as import
    # has: the list sent becomes the task's whole tag set (de-duped, sorted).
    tags = _task_tags_field(metadata={"description": (
        "REPLACES the task's tags with this list (`[]` clears them; omit to keep "
        "them). Duplicates are dropped and tags are stored and returned sorted, "
        "as on create and import. To add one tag, "
        "GET the task, append, and PATCH the whole list with If-Match. Bumps "
        "version like every PATCH.")})
    agent = _acting_agent_field()   # not a task field: popped by the route


class TaskQuery(Schema):
    status = fields.Str(validate=validate.OneOf(STATUS_VALUES))
    owner = fields.Str(
        validate=TASK_OWNER_VALIDATORS,
        metadata={"description": "Filter to one agent's specs."},
    )
    epic = fields.Str(metadata={"description": "Epic key."})
    priority = fields.Str(validate=validate.OneOf(PRIORITY_VALUES))
    tag = fields.Str()
    q = fields.Str(metadata={"description": "Free-text match on title/description."})
    sprint = fields.Str(validate=lambda v: _sprint_filter(v), metadata={"description": (
        "SPRINT-8: a sprint key (or public_id; `backlog` included) for the tasks in it now; "
        "`none` for tasks in no sprint; `active` for the tasks of the project's active "
        "iteration (an empty page when none is active). An unknown sprint is 404. ANDed "
        "with every other filter, before limit/offset.")})
    client = fields.Str(
        validate=validate.Regexp(
            r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z",
            error="Not a client id (a lower-case uuid)."),
        metadata={"description": (
            "CLIENT-5: only tasks whose EFFECTIVE client (task ?? epic ?? project) is this "
            "client's public_id. Applied before limit/offset, so X-Total-Count, Link and "
            "X-Has-More describe the filtered set. An id no task resolves to is an empty "
            "list, never an error; a malformed one is 422.")},
    )
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


class ClaimNextIn(Schema):
    agent = fields.Str(
        required=True,
        validate=TASK_OWNER_VALIDATORS,
        metadata={"description": "Claiming agent's slug."},
    )
    epic = fields.Str(allow_none=True, metadata={"description": "Restrict to this epic."})
    priority_max = fields.Str(
        allow_none=True,
        validate=validate.OneOf(PRIORITY_VALUES),
        metadata={"description": "Only consider tasks at or above this priority."},
    )
    component = fields.Str(allow_none=True)
    lease_ttl = fields.Int(allow_none=True, metadata={"description": "Lease seconds; defaults to server config."})
    # SPRINT-11 (SPRINTS_DEEPDIVE.md §5.5, H-S9): a filter exactly like ``epic``.
    sprint = fields.Str(allow_none=True, validate=lambda v: _sprint_filter(v), metadata={
        "description": (
            "SPRINT-11: only claim a task in this sprint, with the vocabulary of "
            "`GET /tasks?sprint=`: a sprint key (or public_id) or `backlog`; `active` "
            "for the project's active (or closing) sprint; `none` for tasks in no "
            "sprint. A filter like `epic`: nothing matching is 204, `active` with no "
            "active sprint is 204, an unknown sprint is 404. Omitted or null: the "
            "project's `claim_prefers_active_sprint` setting decides (off: any "
            "task).")})


class TaskClaimIn(Schema):
    """Body of ``POST /tasks/{ident}/claim`` (9e44bf07): claim ONE named task."""
    agent = fields.Str(
        required=True,
        validate=TASK_OWNER_VALIDATORS,
        metadata={"description": (
            "Claiming agent's slug, stored as the task's `owner` — the same "
            "field, rules and trust as `claim-next`'s `agent` (the slug is "
            "taken from the body on both routes; renew and complete check "
            "it against `owner`).")},
    )
    lease_ttl = fields.Int(
        allow_none=True,
        validate=validate.Range(min=1),
        metadata={"description": (
            "Lease seconds; defaults to LEASE_DEFAULT_TTL and is CLAMPED to "
            "LEASE_MAX_TTL, as on `/renew`.")},
    )


class CompleteIn(Schema):
    commit_sha = fields.Str(allow_none=True)
    repo = fields.Str(allow_none=True)
    test_summary = fields.Str(allow_none=True)
    proof_cmd = fields.Str(allow_none=True)
    # Same agent-slug class as ``TaskRenewIn.agent``/``ClaimNextIn.agent``; shares
    # ``TASK_OWNER_VALIDATORS``.
    agent = fields.Str(
        allow_none=True,
        validate=TASK_OWNER_VALIDATORS,
        metadata={"description":
                  "The agent asserted to own this task, CHECKED against the "
                  "task's stored owner. A task WITH an owner can only be "
                  "completed by that owner (409 'lease_not_held' otherwise); a "
                  "task with no owner needs no assertion. On the DEPLOYED "
                  "server you must send this: the verified Cognito username is "
                  "a project-namespaced alias "
                  "(<agent>.<project>.<hash>@agents.spec-server.internal), so "
                  "it essentially never equals an agent slug. The fallback to "
                  "the verified identity (username, then sub) exists only for "
                  "deployments where the credential's username IS the slug."},
    )
    on_behalf_of = fields.Str(
        allow_none=True,
        validate=TASK_OWNER_VALIDATORS,
        metadata={"description":
                  "The deliberate, audited marker for completing ANOTHER "
                  "agent's claimed work (the documented spec-keeper flow): it "
                  "must MATCH the task's stored owner — a mismatch is a 409 "
                  "'lease_not_held', so you cannot clobber a claim you have "
                  "not read. Recorded in the 'completed' event payload. "
                  "Mutually exclusive with 'agent' (422 if both are sent). It "
                  "marks INTENT and is not an authorization boundary: a "
                  "project writer can reach the same outcome via 'agent', "
                  "because a task's owner is an unauthenticated agent slug, "
                  "not a verified principal."},
    )


class StatusIn(Schema):
    status = fields.Str(required=True, validate=validate.OneOf(STATUS_VALUES))
    note = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN))  # -> status_note
    agent = _acting_agent_field()
    reopen = fields.Bool(
        load_default=False,
        metadata={"description":
                  "Send reopen: true when moving a finished task (done, "
                  "superseded or cancelled) back to an open status (todo, "
                  "in_progress, blocked, deferred); it will become required "
                  "(BOARDUI-5). Not enforced yet: a reopen without it still "
                  "succeeds and is logged as a server warning. Ignored on any "
                  "other transition."},
    )


class ReleaseIn(Schema):
    reset_to = fields.Str(
        load_default="todo",
        validate=validate.OneOf(RELEASE_RESET_VALUES),
        metadata={"description":
                  "Status to set on release (default todo). Open statuses only "
                  "(todo, in_progress, blocked, deferred); done, superseded or "
                  "cancelled is a 422 — finish a task with /complete."},
    )
    agent = _acting_agent_field()


class TaskRenewIn(Schema):
    lease_ttl = fields.Int(
        allow_none=True,
        validate=validate.Range(min=1),
        metadata={"description":
                  "New lease life in seconds from now; defaults to "
                  "LEASE_DEFAULT_TTL and is CLAMPED to LEASE_MAX_TTL (a larger "
                  "value is capped, not rejected — an uncapped lease would "
                  "switch off the expired-lease reclaim that returns abandoned "
                  "tasks to the pool). Must be positive: a non-positive TTL "
                  "would write an already-dead lease."},
    )
    agent = fields.Str(
        allow_none=True,
        # The same value as ``tasks.owner`` (it is compared against it), so the same
        # bounds: characters AND bytes. It is not written to a key on this path, but
        # it IS bound into the Postgres owner comparison, where an unencodable slug
        # raises inside psycopg — a 500 — rather than simply matching no row.
        validate=TASK_OWNER_VALIDATORS,
        metadata={"description":
                  "The agent asserted to hold the task's lease, CHECKED against "
                  "the task's stored owner (a 409 'lease_not_held' when it does "
                  "not match, there is no lease, or the lease already expired). "
                  "When given, it ALWAYS wins — unlike a resource lease's "
                  "dev-only 'holder', it is never overridden by the verified "
                  "caller identity, because a task's owner is itself an "
                  "unauthenticated agent slug, not a principal (see "
                  "``_renew_agent`` in app/blueprints/tasks.py). Omit it only if "
                  "your credential's username IS your agent slug: it then "
                  "defaults to the verified identity (username, then sub)."},
    )


class RelationIn(Schema):
    target = fields.Str(required=True, metadata={"description": "Target task key or public_id."})
    kind = fields.Str(required=True, validate=validate.OneOf(RELATION_VALUES))


class CommitIn(Schema):
    sha = fields.Str(required=True)
    repo = fields.Str(allow_none=True)
    test_summary = fields.Str(allow_none=True)


# --------------------------------------------------------------------------- #
# Reservations
# --------------------------------------------------------------------------- #
class ReservationIn(Schema):
    # RES-1 P1-B: bounded shape (length + charset) and a reserved-namespace
    # denylist, so a caller can never seed/pollute the server's OWN internal
    # counters (the lock fence, the change-log sequence — they share this same
    # keyspace). Charset: first char alphanumeric, then alphanumerics/dot/
    # underscore/hyphen/colon/slash — matches every legitimate namespace
    # already in use ('migration', 'task-key-MOBILE', 'a.b_c-1'), plus ':' and
    # '/' to admit the 'lock:<repo-relative-path>' namespace convention used by
    # a live external consumer treating reserve_number as a poor-man's file
    # mutex (e.g. 'lock:pcb-ecp5-fx3-board/gen/gen_mic.py'). '#' remains
    # excluded: namespace is interpolated into DynamoDB sort keys
    # (COUNTER#<ns>, RES#<ns>#<value:020d>) and the begins_with(RES#<ns>#)
    # prefix used by the ?namespace= list filter (app/storage/keys.py,
    # app/storage/dynamo.py:list_reservations). Excluding '#' keeps the
    # namespace set prefix-free under the '#' delimiter, which is what makes
    # cross-namespace prefix-query bleed impossible and keeps the Dynamo
    # begins_with filter equivalent to Postgres's == filter. ':' and '/' are
    # not the delimiter, so admitting them preserves that property.
    namespace = fields.Str(
        required=True,
        validate=[
            validate.Length(
                min=1, max=64,
                error="namespace must be 1-64 characters.",
            ),
            validate.Regexp(
                _NAMESPACE_CHARSET_RE,
                error=(
                    "namespace must start with a letter/digit and contain "
                    "only letters, digits, '.', '_', '-', ':', or '/'."
                ),
            ),
        ],
        metadata={"description": (
            "e.g. 'migration', 'table', 'queue'. 1-64 chars, first character "
            "alphanumeric, remainder alphanumeric/'.'/'_'/'-'/':'/'/'. The "
            f"names {sorted(RESERVATION_RESERVED_NAMESPACES)!r} are reserved "
            "for the server's own internal counters and cannot be reserved "
            "against."
        )},
    )
    reserved_by = fields.Str(allow_none=True)
    task_key = fields.Str(allow_none=True)
    note = fields.Str(allow_none=True)
    # RES-SEED: seed a namespace used for the FIRST time over pre-existing data
    # (e.g. task keys MOBILE-1..28 minted by hand before the dispenser existed).
    # It is the highest number ALREADY IN USE, so the first value handed back is
    # initial_value + 1 -- seed 28 -> 29. Ignored (never an error, never a
    # rewind) once the counter exists; see reserve_number's upsert, where the
    # seed lives only in the INSERT arm. Upper bound keeps seed + 1 inside the
    # counters.current_value INTEGER column with ~1.1e9 of headroom left to
    # increment into -- RESERVE_SEED_MAX is imported (not re-literalled) so
    # this explicit path and the derived auto-seed path (storage/base.py)
    # cannot drift apart.
    # ``strict=True`` deliberately diverges from the lenient ``fields.Int``
    # elsewhere in this file: this is the number dispenser, and a float silently
    # truncating (28.9 -> 28) is precisely the class of quiet numbering bug the
    # endpoint exists to eliminate. The field is brand new, so nothing can break.
    initial_value = fields.Int(
        load_default=0,
        strict=True,
        validate=validate.Range(min=0, max=RESERVE_SEED_MAX),
        metadata={"description": (
            "Seed for a namespace's FIRST use: the highest number already in "
            "use. The first reservation returns initial_value + 1 (seed 28 -> "
            "29). Applies ONLY when the counter does not yet exist; silently "
            "IGNORED if the namespace already exists, so a counter can never "
            "move backwards. Default 0. When 0 (i.e. no explicit seed is "
            "given) and the namespace's name (or a '-'-boundary suffix of "
            "it) matches the prefix of existing task keys, the namespace's "
            "FIRST reservation instead auto-seeds from the highest matching "
            "task key -- best-effort, namespace-birth-only, never "
            "retroactive, and not a collision guarantee (see AGENTS_API.md "
            "-> 'Seed a namespace over pre-existing numbering'). Passing a "
            "non-zero initial_value explicitly SUPPRESSES auto-seed "
            "entirely; the value given is taken as-is, never merged with "
            "the derived seed."
        )},
    )

    @validates("namespace")
    def _validate_namespace(self, value, **kwargs):
        # RES-1 P1-B: reject the server's own internal namespaces so a caller
        # can never seed/pollute the lock fence or the change-log sequence
        # (they share this SAME counters keyspace with user reservations).
        if value in RESERVATION_RESERVED_NAMESPACES:
            raise ValidationError(
                f"namespace {value!r} is reserved for internal server use "
                "(the lock fence / change-log sequence) and cannot be "
                "reserved against."
            )


class ReservationOut(Schema):
    namespace = fields.Str()
    value = fields.Int()
    reserved_by = fields.Str(allow_none=True)
    note = fields.Str(allow_none=True)
    created_at = fields.DateTime(dump_only=True)


class CounterOut(Schema):
    namespace = fields.Str()
    current_value = fields.Int()


# --------------------------------------------------------------------------- #
# Advisory resource leases (LOCK-4) — the HTTP surface over the LOCK-2/LOCK-3
# storage primitive. See AGENT_MUTEX_DEEPDIVE.md §4.1 (shape) and §4.7 (what a
# TTL lease does and does NOT protect: it is advisory coordination between agents
# that call the API, never a distributed-systems safety guarantee).
#
# THE SECURITY-CRITICAL FIELD IS THE ONE THAT IS *NOT* HERE: ``holder`` is
# derived SERVER-SIDE from the verified token (``current_identity()``), never
# taken from the request body when auth is on (§4.9.1). ``holder`` below exists
# ONLY as the local-dev fallback for when Cognito auth is disabled and the server
# has no verified identity to derive from; the blueprint ignores it entirely
# whenever ``COGNITO_ISSUER`` is configured. Contrast ``ReservationIn``'s
# ``reserved_by``, which IS client-supplied — harmless for an audit field on a
# number dispenser, catastrophic for a lease (any writer could then renew or
# release anybody else's).
# --------------------------------------------------------------------------- #
#: Cap on caller-supplied resource names, in CHARACTERS (what OpenAPI can
#: express as ``maxLength``). Generous enough for a
#: ``worktree:/very/long/absolute/path``.
LOCK_RESOURCE_MAX_LEN = 500

#: The same cap in BYTES, which is the one that actually matters and which a
#: character count does NOT imply: the resource is the tail of the DynamoDB sort
#: key ``LOCK#<resource>``, and a sort key is limited to 1024 BYTES. 500
#: multi-byte characters is up to 2000 bytes, which DynamoDB rejects while
#: Postgres (``sa.Text``) accepts — i.e. a 503-vs-201 parity divergence created by
#: a missing validator. Enforced on the UTF-8 encoding, on both backends.
LOCK_RESOURCE_MAX_BYTES = 1024 - len("LOCK#")

#: A resource name must be URL-ADDRESSABLE, because four of the six lease routes
#: carry it as a ``<path:resource>`` URL segment. Anything that changes under URL
#: parsing would let a caller acquire a lease it can then never renew or release:
#:
#:  * a LEADING ``/`` makes ``/locks//abs/path`` a double slash, which Werkzeug
#:    308-redirects to ``/locks/abs/path`` — a DIFFERENT resource key, so the real
#:    lease is unaddressable until its TTL runs out;
#:  * ``?`` and ``#`` start a query string / fragment and truncate the name;
#:  * whitespace and C0/C7F control characters are ambiguous in a URL, and a NUL
#:    is a psycopg error (500) on Postgres while DynamoDB stores it happily —
#:    another parity split.
#:
#: So: no leading ``/``, and no whitespace, ``?``, ``#`` or control characters
#: anywhere. Slashes and colons elsewhere are explicitly fine — ``deploy:prod``,
#: ``worktree:/abs/path`` and ``path:app/blueprints/tasks.py`` all round-trip.
LOCK_RESOURCE_PATTERN = r"^[^/\s?#\x00-\x1f\x7f][^\s?#\x00-\x1f\x7f]*$"


def _lock_resource_byte_length(value: str) -> None:
    """Validator: the UTF-8 encoding fits DynamoDB's sort-key budget."""
    if len(value.encode("utf-8")) > LOCK_RESOURCE_MAX_BYTES:
        raise ValidationError(
            f"Resource name must be at most {LOCK_RESOURCE_MAX_BYTES} bytes "
            "when UTF-8 encoded."
        )


#: The full rule set, shared so the body field and the ``<path:resource>`` URL
#: segment cannot drift apart — validating only the body would leave GET / renew /
#: release / force-break handing unvalidated text to the adapters.
LOCK_RESOURCE_VALIDATORS = [
    validate.Length(min=1, max=LOCK_RESOURCE_MAX_LEN),
    validate.Regexp(LOCK_RESOURCE_PATTERN),
    _lock_resource_byte_length,
]


def validate_lock_resource(value: str) -> str:
    """Apply :data:`LOCK_RESOURCE_VALIDATORS`; raise ``ValidationError`` on a
    bad name. Used by ``LockAcquireIn.resource`` (body) and, via the blueprint,
    by the ``<path:resource>`` URL segment on the other four routes."""
    for check in LOCK_RESOURCE_VALIDATORS:
        check(value)
    return value


#: ``LOCK_HOLDER_MAX_LEN`` (200) counts CHARACTERS, so without a separate byte cap a
#: holder could be up to 800 UTF-8 bytes. Unlike ``LOCK_RESOURCE_MAX_BYTES`` — a HARD
#: limit, because ``resource`` is the DynamoDB sort key ``LOCK#<resource>`` and a sort
#: key is capped at 1024 bytes — ``holder`` is a plain NON-KEY attribute on both
#: backends (``sa.Text``, unindexed, ``app/models.py:554`` on Postgres; a plain item
#: attribute, ``app/storage/dynamo.py:1506``, on DynamoDB), and it is SHA-256'd to a
#: fixed 77 characters before it can reach an idempotency sort key
#: (``acquire_idem_endpoint``). There is therefore no external limit to derive from,
#: and no backend divergence at 800 bytes: this is a POLICY bound / defence-in-depth,
#: not a parity fix.
#:
#: The literal below is chosen as 4x Cognito's 128-CHARACTER username maximum — the
#: widest legitimate server-derived holder (Cognito usernames admit 4-byte UTF-8 code
#: points, e.g. emoji). That is what makes the bound safe to apply to the VERIFIED
#: identity: no valid Cognito principal can trip it, so in practice it can only ever
#: reject a body-supplied holder (the dev-only / shared-API-key path) — exactly the
#: input class that deserves bounding. Written as a literal, not an expression over
#: ``LOCK_HOLDER_MAX_LEN``, so raising the character cap can never silently move the
#: byte cap.
LOCK_HOLDER_MAX_BYTES = 512


def _lock_holder_byte_length(value: str) -> None:
    """Validator: the UTF-8 encoding fits the holder's byte budget."""
    if len(value.encode("utf-8")) > LOCK_HOLDER_MAX_BYTES:
        raise ValidationError(
            f"Holder must be at most {LOCK_HOLDER_MAX_BYTES} bytes when UTF-8 encoded."
        )


#: The full rule set for holder, shared so the body field and the server-derived
#: identity (``_holder_for_mutation``) cannot drift apart.
#:
#: Deliberately no ``min=1`` here: the field is ``allow_none=True`` (a caller may
#: omit ``holder`` entirely and let the server derive it), and non-emptiness of a
#: *provided* value is enforced post-``.strip()`` in the blueprint instead. Do not
#: "fix" this by adding ``min=1``.
LOCK_HOLDER_VALIDATORS = [
    validate.Length(max=LOCK_HOLDER_MAX_LEN),
    _lock_holder_byte_length,
]


def validate_lock_holder(value: str) -> str:
    """Apply :data:`LOCK_HOLDER_VALIDATORS`; raise ``ValidationError`` on a
    bad holder. Used by ``LockAcquireIn.holder``/``LockRenewIn.holder``/
    ``LockReleaseIn.holder`` (body) and, via the blueprint, by
    ``_holder_for_mutation`` for the server-derived identity too."""
    for check in LOCK_HOLDER_VALIDATORS:
        check(value)
    return value


#: A fence is the value of an atomic counter, so it is small — but it is compared
#: inside a DynamoDB ``ConditionExpression``, and DynamoDB numbers carry only 38
#: digits of precision. An absurd 40-digit fence would raise inside boto3's
#: serializer (caught by neither ``ClientError`` nor ``BotoCoreError``) -> an
#: unhandled 500, where Postgres simply matches no row -> 409. Bound it so both
#: backends answer 409.
LOCK_FENCE_MAX = 2 ** 63 - 1

_HOLDER_DEV_ONLY = {
    "description": (
        "IGNORED whenever the server has a VERIFIED per-principal identity for "
        "the caller (i.e. Cognito auth) — the holder is then derived from the "
        "token. Read only in local auth-disabled mode, and in the legacy shared "
        "API_KEYS mode where every caller presents the same credential and so "
        "there is no principal to impersonate in the first place."
    )
}


class LockAcquireIn(Schema):
    resource = fields.Str(
        required=True,
        validate=LOCK_RESOURCE_VALIDATORS,
        metadata={"description":
                  "Arbitrary name of something OUTSIDE the server, e.g. "
                  "'deploy:prod', 'preview-env:<branch>', 'worktree:/abs/path'. "
                  "Must be URL-addressable: no leading '/', and no whitespace, "
                  "'?', '#' or control characters."},
    )
    ttl_seconds = fields.Int(
        allow_none=True,
        metadata={"description":
                  "Requested lease duration. Omit for LOCK_DEFAULT_TTL (900s). "
                  "CLAMPED to LOCK_MAX_TTL (3600s), never rejected — read the "
                  "granted value back from the response's ttl_seconds."},
    )
    note = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN),
                      metadata={"description":
                                "Free-form 'why am I holding this', shown to whoever is blocked."})
    holder = fields.Str(allow_none=True,
                        validate=LOCK_HOLDER_VALIDATORS,
                        metadata=_HOLDER_DEV_ONLY)


class LockRenewIn(Schema):
    fence = fields.Int(required=True,
                       validate=validate.Range(min=1, max=LOCK_FENCE_MAX),
                       metadata={
                           "description":
                               "The fence from your acquire response. A stale fence is rejected "
                               "(409 lock_not_held), which is what stops a paused holder from "
                               "extending a lease somebody else has already taken."})
    ttl_seconds = fields.Int(allow_none=True, metadata={
        "description": "New TTL from now (default LOCK_DEFAULT_TTL, clamped to LOCK_MAX_TTL)."})
    holder = fields.Str(allow_none=True,
                        validate=LOCK_HOLDER_VALIDATORS,
                        metadata=_HOLDER_DEV_ONLY)


class LockReleaseIn(Schema):
    fence = fields.Int(required=True,
                       validate=validate.Range(min=1, max=LOCK_FENCE_MAX),
                       metadata={"description": "The fence from your acquire response."})
    holder = fields.Str(allow_none=True,
                        validate=LOCK_HOLDER_VALIDATORS,
                        metadata=_HOLDER_DEV_ONLY)


class LockBreakQuery(Schema):
    reason = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN),
                        metadata={
                            "description": "Recorded on the lease and in the lock_broken event."})


class LockQuery(Schema):
    holder = fields.Str(metadata={"description": "Only leases held by this holder."})
    include_expired = fields.Bool(load_default=False, metadata={
        "description": "Also return expired / released / broken leases (default: live only)."})


class LockOut(Schema):
    """A resource lease as the API reports it.

    ``state`` is the EFFECTIVE state: an expired-but-not-yet-reaped lease reads
    ``expired`` on BOTH backends, so what you see never depends on whether a
    hygiene sweep has run. ``expires_at`` is server-authoritative — re-read it
    from every renew response and never compute it locally (clock skew, §4.7)."""
    resource = fields.Str()
    holder = fields.Str(metadata={
        "description": "Server-derived identity of the holder (never client-supplied when auth is on)."})
    fence = fields.Int(metadata={
        "description": "Monotonic fencing token; required by renew/release. "
                       "Unchanged by an idempotent re-acquire (200), strictly "
                       "greater on a fresh acquire or a steal-on-expiry (201)."})
    state = fields.Str(metadata={
        "description": "Effective state: active | expired | released | broken."})
    acquired_at = fields.DateTime(dump_only=True)
    expires_at = fields.DateTime(dump_only=True)
    ttl_seconds = fields.Int(metadata={"description": "The GRANTED TTL, after clamping."})
    released_at = fields.DateTime(dump_only=True, allow_none=True)
    note = fields.Str(allow_none=True)


class TaskClaimConflictOut(Schema):
    """The 409 body of ``POST /tasks/{ident}/claim`` (9e44bf07)."""
    code = fields.Str(metadata={"description": "'task_held' or 'not_claimable'."})
    status = fields.Str()
    message = fields.Str()
    resource = fields.Str()
    owner = fields.Str(allow_none=True, metadata={"description": (
        "task_held only: the holder's slug. Equal to your own `agent`: your "
        "earlier claim landed and the task is yours. null: the task kept "
        "changing while you claimed it; re-read it and claim again.")})


class LockConflictOut(Schema):
    """The 409 body shared by both lease conflicts (never a 412 — that stays
    reserved for ``If-Match`` optimistic locking).

    ``code`` is the machine-readable discriminator: ``lock_held`` (somebody else
    holds it; ``holder``/``expires_at``/``fence`` describe them, and a
    ``Retry-After`` header says when it is worth trying again) or
    ``lock_not_held`` (you are not the holder, your fence is stale, or the lease
    already expired)."""
    code = fields.Str(metadata={"description": "'lock_held' or 'lock_not_held'."})
    status = fields.Str()
    message = fields.Str()
    resource = fields.Str()
    holder = fields.Str(allow_none=True)
    expires_at = fields.DateTime(allow_none=True)
    fence = fields.Int(allow_none=True)


class MessageOut(Schema):
    message = fields.Str()


class ExportDiffOut(Schema):
    """Dry-run diff of a posted SPEC.md against the server's rendering."""
    message = fields.Str(metadata={"description": (
        "`diff vs posted: N new (...), N only-in-server (...), N changed (...)` "
        "for tasks, then `; epics: N new (...), N only-in-server (...), "
        "N changed (...)` for epics (by key; a title change is `changed`; each "
        "epic list is cut at 20 keys), then, if any, `; N heading(s) not "
        "recognised (see warnings)`.")})
    warnings = fields.List(fields.Nested(lambda: ImportWarningOut()), metadata={
        "description": "CCPLUGIN-61: `### ` headings in the POSTED SPEC.md not "
                       "recognised as epics (an import would leave their tasks epic-less). "
                       "At most the first 50; see `warnings_total`."})
    warnings_total = fields.Int(metadata={
        "description": "How many headings were not recognised; `warnings` holds "
                       "at most the first 50."})


class ImportFailureOut(Schema):
    """One task that could not be imported (validation error). The rest of the
    import still succeeds — this is reported, not fatal."""
    task_key_or_line = fields.Str(metadata={
        "description": (
            "The offending task's key (or its title/line when keyless). For a JSON "
            "import (CLIENT-6), 'project' or 'epic <KEY>' when a project or epic "
            "field could not be applied; the rest of that row is still imported.")})
    error = fields.Str(metadata={"description": "Why the task was skipped."})


class ImportWarningOut(Schema):
    """CCPLUGIN-61: a SPEC.md ``### `` heading the parser did not recognise as an
    epic. Nothing was rejected: on import its tasks are imported with no epic (on
    export/diff, an import would do so)."""
    heading = fields.Str(metadata={"description": (
        "The heading text (without the leading `### `), flattened and truncated "
        "to 200 characters.")})
    message = fields.Str(metadata={"description": (
        "Why it was not recognised, quoting the expected form and, when the "
        "heading looks like `KEY — desc`, the corrected heading.")})


class ImportResultOut(Schema):
    """Structured result of a ``POST /projects/<slug>/import`` (PORT-6). ``total``
    = created + updated + unchanged + failed. HTTP 200 when ``failed`` is empty,
    207 (Multi-Status) when some tasks were skipped but others imported."""
    message = fields.Str()
    total = fields.Int(metadata={"description": (
        "Tasks processed (created+updated+unchanged+failed TASK rows). A JSON "
        "import's 'project' / 'epic <KEY>' rows in failed are not counted.")})
    created = fields.Int()
    updated = fields.Int()
    unchanged = fields.Int(metadata={
        "description": "Already identical — no write, no version bump (idempotent re-import)."})
    failed = fields.List(fields.Nested(ImportFailureOut))
    epics_created = fields.Int()
    epics_updated = fields.Int()
    # SPRINT-15 (``app/storage/sprint_port.py``).
    milestones_created = fields.Int(metadata={
        "description": "SPRINT-15: milestones the project did not have, created in the "
                       "document's state. An existing milestone is never changed."})
    sprints_created = fields.Int(metadata={
        "description": "SPRINT-15: sprints the project did not have, created in the "
                       "document's state. An existing sprint is never changed."})
    sprint_unknown_to_backlog = fields.Int(metadata={
        "description": "SPRINT-15: task and epic assignments to a sprint this project "
                       "does not have, placed in `backlog` instead."})
    tasks_placed_in_backlog = fields.Int(metadata={
        "description": "SPRINT-15: open tasks that would have ended without an open "
                       "sprint, placed in `backlog` because the project's effective "
                       "sprint policy is not `off`."})
    project_settings_updated = fields.List(fields.Str(), metadata={
        "description": "SPRINT-15: the project settings (`claim_prefers_active_sprint`, "
                       "`sprint_policy`, `sprint_enforce_after`) this import changed."})
    plan_failed = fields.List(fields.Nested(lambda: ImportPlanFailureOut()), metadata={
        "description": "SPRINT-15: milestones and sprints that could not be imported "
                       "(e.g. an active sprint while the project already has one); "
                       "their assignments land in `backlog`. Makes the response 207."})
    warnings = fields.List(fields.Nested(ImportWarningOut), metadata={
        "description": "CCPLUGIN-61: SPEC.md `### ` headings not recognised as epics "
                       "(e.g. `### BOOT — x` without the `EPIC` keyword); their tasks "
                       "were imported with no epic. Always `[]` for a JSON import. "
                       "Does not change the status (200). At most the first 50; see "
                       "`warnings_total`."})
    warnings_total = fields.Int(metadata={
        "description": "How many headings were not recognised; `warnings` holds "
                       "at most the first 50. 0 for a JSON import."})


class ImportPlanFailureOut(Schema):
    """SPRINT-15: one milestone or sprint an import did not create. SPRINT-13:
    or the project's switch to `enforced`, refused by its precondition after
    the import's writes (item `project sprint_policy`)."""
    item = fields.Str(metadata={"description": (
        "`milestone <key>`, `sprint <key>`, or `project sprint_policy` (SPRINT-13: the "
        "switch to `enforced` was refused; `error` starts with its code, "
        "`sprint_backfill_required` or `epic_markers_not_ready`; the policy is unchanged "
        "and everything else the import wrote is kept).")})
    error = fields.Str()


# --------------------------------------------------------------------------- #
# Full-fidelity JSON export/import (PORT-8) — the lossless MACHINE transport for
# migration. Unlike the human-readable SPEC.md (keyed tasks only), this carries
# EVERY task, keyed AND keyless, and dedups on the stable ``public_id`` so a
# re-export -> re-import is a genuine no-op. Runtime lease state (``owner``,
# ``lease_expires_at``) and the optimistic-lock token (``version``) are
# deliberately EXCLUDED — they are per-deployment runtime state, not migration
# content, and a fresh import starts each task unowned at ``version`` 1.
# --------------------------------------------------------------------------- #
#: CLIENT-6: the ``client_id`` of a project, epic or task in the export document.
_EXPORT_CLIENT_ID_DOC = (
    "The client OVERRIDE at this level (a client public_id), or null; never the "
    "effective client. On import: absent leaves the stored override alone, null "
    "clears it, an id must name a client attached to the destination project "
    "(else that row is reported in failed). Setting or clearing needs billing.")


class ExportProjectOut(Schema):
    """Project header of the export document (identity/config, not runtime)."""
    class Meta:
        unknown = EXCLUDE

    slug = fields.Str()
    name = fields.Str()
    description = fields.Str(allow_none=True)
    default_branch = fields.Str()
    # SPRINT-15: the stored settings. On import, a key that is present and
    # differs from the project's is applied (`claim_prefers_active_sprint` needs
    # project admin; the other two admin or manager, as on PATCH); absent keys
    # change nothing.
    claim_prefers_active_sprint = fields.Bool(truthy={True}, falsy={False}, metadata={
        "description": "SPRINT-15: the project's `claim_prefers_active_sprint`."})
    sprint_policy = fields.Str(allow_none=True, validate=lambda v: _sprint_policy_value(v),
                               metadata={"description": (
        "SPRINT-15: the project's STORED `sprint_policy` (null = the server default). "
        "Import accepts the same values as PATCH.")})
    sprint_enforce_after = fields.Date(allow_none=True)
    client_id = fields.Str(allow_none=True, metadata={"description": _EXPORT_CLIENT_ID_DOC})


#: SPRINT-15 (security P2-2): each imported milestone/sprint is its own write.
_IMPORT_PLAN_MAX = 1000


class ExportMilestoneOut(Schema):
    """SPRINT-15: one milestone. Import creates it when the key is new."""
    class Meta:
        unknown = EXCLUDE

    public_id = fields.Str(allow_none=True, metadata={
        "description": "Informational: an import mints its own (milestones dedup on key)."})
    key = fields.Str(required=True, validate=validate.Length(max=64))
    title = fields.Str(validate=validate.Length(max=MAX_TITLE_LEN))
    description = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN))
    due_date = fields.Date(allow_none=True)
    state = fields.Str(validate=validate.OneOf(_MS.STATES))


class ExportSprintOut(Schema):
    """SPRINT-15: one sprint, in any state. Import creates it when the key is
    new; the backlog row is informational (the backlog is created on use)."""
    class Meta:
        unknown = EXCLUDE

    public_id = fields.Str(allow_none=True, metadata={
        "description": "Informational: an import mints its own (sprints dedup on key)."})
    key = fields.Str(required=True, validate=validate.Length(max=64))
    name = fields.Str(validate=validate.Length(max=_SP.NAME_MAX))
    goal = fields.Str(allow_none=True, validate=validate.Length(max=_SP.GOAL_MAX))
    start_date = fields.Date(allow_none=True)
    end_date = fields.Date(allow_none=True)
    state = fields.Str(validate=validate.OneOf(_SP.STATES))
    kind = fields.Str(validate=validate.OneOf(_SP.KINDS))
    milestone_key = fields.Str(allow_none=True)
    carry_over_to = fields.Str(allow_none=True)
    closed_at = fields.DateTime(allow_none=True)


class ExportClientOut(Schema):
    """A client attached to the exported project (CLIENT-6). Informational on
    import: an import never creates or attaches a client, it only references
    clients already attached to the destination project."""
    class Meta:
        unknown = EXCLUDE

    public_id = fields.Str()
    name = fields.Str()
    currency = fields.Str()


class ExportEpicOut(Schema):
    class Meta:
        unknown = EXCLUDE

    public_id = fields.Str(allow_none=True)
    key = fields.Str()
    title = fields.Str()
    description = fields.Str(allow_none=True)
    section = fields.Str()
    position = fields.Float()
    sprints = fields.List(fields.Str(validate=validate.Length(max=64)),
                          validate=validate.Length(max=_IMPORT_PLAN_MAX), metadata={
        "description": "SPRINT-15: the epic's current sprint keys. Import ADDS these "
                       "memberships (never removes one); an unknown key lands in "
                       "`backlog`."})
    client_id = fields.Str(allow_none=True, metadata={"description": _EXPORT_CLIENT_ID_DOC})


class ExportTaskOut(Schema):
    """One task in the full-fidelity document. ``public_id`` is the idempotency
    anchor (present for every task, keyed or KEYLESS); ``key`` is nullable."""
    class Meta:
        unknown = EXCLUDE

    public_id = fields.Str(allow_none=True, metadata={
        "description": "Stable id — the import dedup key. Preserved on import so re-import is a no-op."})
    key = fields.Str(allow_none=True, metadata={"description": "Human id, e.g. 'PORT-8'. Nullable (keyless tasks are carried too)."})
    epic_key = fields.Str(allow_none=True)
    title = fields.Str(validate=validate.Length(max=MAX_TITLE_LEN))
    description = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN))
    # SEC-FIX-7: this schema is the LOAD/validation boundary of the JSON import path
    # (ports._import_json -> ExportDocOut().load). Gate the enums like TaskIn so a
    # crafted import document cannot inject out-of-range status/priority/section.
    status = fields.Str(validate=validate.OneOf(STATUS_VALUES),
                        metadata={"description": f"One of {STATUS_VALUES}."})
    priority = fields.Str(allow_none=True, validate=validate.OneOf(PRIORITY_VALUES),
                          metadata={"description": f"One of {PRIORITY_VALUES} or null."})
    component = fields.Str(allow_none=True)
    proof_cmd = fields.Str(allow_none=True)
    status_note = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN))
    section = fields.Str(validate=validate.OneOf(SECTION_VALUES))
    position = fields.Float()
    tags = _task_tags_field()
    created_at = fields.DateTime(allow_none=True)
    updated_at = fields.DateTime(allow_none=True)
    completed_at = fields.DateTime(allow_none=True)
    sprint = fields.Str(allow_none=True, validate=validate.Length(max=64), metadata={
        "description": (
            "SPRINT-15: the task's current sprint key, or null. On import: present = "
            "the task ends in that sprint (null = in none), absent = it keeps its "
            "sprint; a key the project does not have lands in `backlog`. While the "
            "project's effective sprint policy is not `off`, an open task left "
            "without an open sprint is placed in `backlog`.")})
    client_id = fields.Str(allow_none=True, metadata={"description": _EXPORT_CLIENT_ID_DOC})


class ExportDocOut(Schema):
    """The full-fidelity JSON migration document (PORT-8). Serves as BOTH the
    export dump AND the import body (idempotent on each task's ``public_id``).
    Runtime state (owner/lease/version) is intentionally omitted."""
    class Meta:
        unknown = EXCLUDE

    format = fields.Str(metadata={"description": "Format marker, e.g. 'spec-server-full/v1'."})
    project = fields.Nested(ExportProjectOut)
    milestones = fields.List(fields.Nested(ExportMilestoneOut),
                             validate=validate.Length(max=_IMPORT_PLAN_MAX), metadata={
        "description": f"SPRINT-15: every milestone of the project (at most {_IMPORT_PLAN_MAX})."})
    sprints = fields.List(fields.Nested(ExportSprintOut),
                          validate=validate.Length(max=_IMPORT_PLAN_MAX), metadata={
        "description": f"SPRINT-15: every sprint of the project, any state (at most "
                       f"{_IMPORT_PLAN_MAX})."})
    epics = fields.List(fields.Nested(ExportEpicOut))
    tasks = fields.List(fields.Nested(ExportTaskOut))
    clients = fields.List(fields.Nested(ExportClientOut), dump_only=True, metadata={
        "description": "The clients attached to the project (CLIENT-6). Ignored on import."})


# --------------------------------------------------------------------------- #
# Events (append-only log) and decisions
# --------------------------------------------------------------------------- #
#: PORTAL-2 (architecture P1-1): event types the server alone writes. A client
#: approval is recorded by the portal with the verified client's sub; the
#: generic events endpoint must not let a writer forge one.
RESERVED_EVENT_PREFIX = "client_"


def _not_reserved_event_type(v: str) -> None:
    if v.strip().casefold().startswith(RESERVED_EVENT_PREFIX):
        raise ValidationError("Event types starting with 'client_' are written by the "
                              "server only.")


class EventIn(Schema):
    event_type = fields.Str(load_default="note", validate=_not_reserved_event_type,
        metadata={"description": "Free text, except the reserved prefix 'client_' "
                                 "(server-written, e.g. client_approval): 422."})
    agent = fields.Str(allow_none=True, validate=validate.Length(max=256), metadata={
        "description": "Who is acting (an agent slug). Stored as sent, unverified; the "
                       "verified caller is recorded separately as 'agent_sub' (L8)."})
    task_key = fields.Str(allow_none=True)
    message = fields.Str(allow_none=True)
    payload = fields.Dict(load_default=dict)


class EventOut(Schema):
    event_type = fields.Str()
    agent = fields.Str(allow_none=True, metadata={"description": (
        "Who acted, as the request SAID (body 'agent', a note's 'author', claim-next "
        "'agent', ...): unverified, a display label, never an identity. Unchanged "
        "by L8.")})
    agent_sub = fields.Str(allow_none=True, metadata={"description": (
        "The VERIFIED Cognito sub of the caller that caused the event (L8). Null "
        "when there was no verified token (auth off, static API keys, CLI, or an "
        "event from before L8), AND null unless you hold billing on the project "
        "or it is your own sub: a claim or completion with its time is per-person "
        "time (TIME-4/TIME-5), the rule status history follows.")})
    # Stable, cross-backend pointer to the related task (its ``public_id``), or
    # null for events with no task. Identical on both storage backends.
    task_pubid = fields.Str(allow_none=True,
                            metadata={"description": "public_id of the related task, or null."})
    message = fields.Str(allow_none=True)
    payload = fields.Dict()
    created_at = fields.DateTime(dump_only=True)


class EventQuery(Schema):
    event_type = fields.Str()
    agent = fields.Str(metadata={"description": "Filter on the asserted 'agent'."})
    task = fields.Str(metadata={"description": "Task key or public_id."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


class DecisionIn(Schema):
    key = fields.Str(allow_none=True, metadata={"description": "e.g. DEC-7"})
    title = fields.Str(required=True, validate=validate.Length(max=MAX_TITLE_LEN))
    decision = fields.Str(required=True, validate=validate.Length(max=MAX_TEXT_LEN))
    context = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN))
    consequences = fields.Str(allow_none=True, validate=validate.Length(max=MAX_TEXT_LEN))
    agent = fields.Str(allow_none=True)
    task_key = fields.Str(allow_none=True)


class DecisionOut(Schema):
    public_id = fields.Str(dump_only=True)
    key = fields.Str(allow_none=True)
    title = fields.Str()
    decision = fields.Str()
    context = fields.Str(allow_none=True)
    consequences = fields.Str(allow_none=True)
    agent = fields.Str(allow_none=True)
    created_at = fields.DateTime(dump_only=True)


# --------------------------------------------------------------------------- #
# Change-log delta feed (UI-DELTA-5): incremental dashboard loading.
# --------------------------------------------------------------------------- #
CHANGE_OP_VALUES = ["upsert", "delete"]


class ChangesQuery(Schema):
    """Query args for the delta feed. ``since`` is the client's last-seen cursor
    (0 == from the beginning); ``limit`` bounds the page (client re-polls with the
    returned ``cursor`` while ``truncated`` is true)."""
    since = fields.Int(load_default=0, validate=validate.Range(min=0),
                       metadata={"description": "Last-seen cursor; entries with seq > since are returned."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))


class ChangeOut(Schema):
    """One change-log entry. ``snapshot`` is the changed entity's current lean DTO
    for ``op=upsert`` and null for ``op=delete`` (a tombstone)."""
    seq = fields.Int()
    entity_type = fields.Str(metadata={"description": (
        "`task`, `epic`, `project`, and since SPRINT-15 `milestone` and `sprint` "
        "(upserts only: neither is ever deleted). Ignore a type you do not know.")})
    entity_pubid = fields.Str()
    op = fields.Str(validate=validate.OneOf(CHANGE_OP_VALUES))
    version = fields.Int(allow_none=True)
    occurred_at = fields.DateTime()
    # Free-form: the entity's current DTO for upserts, null for delete tombstones.
    snapshot = fields.Raw(allow_none=True)


class ChangesHeadOut(Schema):
    """Tiny cheap-poll payload: the current head cursor + the retained watermark."""
    cursor = fields.Int()
    min_retained_seq = fields.Int()


class ProjectHeadsOut(Schema):
    """UI-DELTA-10 batched fan-out: one response carrying the change-log head for
    EACH of the caller's visible projects, keyed by slug, so a many-project
    dashboard decides which projects advanced in a SINGLE request instead of
    polling ``/changes/head`` once per project. Each value mirrors
    ``ChangesHeadOut`` (``cursor`` + ``min_retained_seq``). The map is
    isolation-scoped server-side — a non-member's project head is never present."""
    heads = fields.Dict(
        keys=fields.Str(metadata={"description": "project slug"}),
        values=fields.Nested(ChangesHeadOut),
        metadata={"description": "slug -> {cursor, min_retained_seq}"},
    )


class ChangesPageOut(Schema):
    """A delta page: ascending ``changes``, the new ``cursor`` (max seq in the page,
    or the head when empty), ``truncated`` (page filled to ``limit`` — re-poll), and
    ``full_resync_required`` (the cursor predates the retained window)."""
    cursor = fields.Int()
    changes = fields.Nested(ChangeOut, many=True)
    truncated = fields.Bool()
    full_resync_required = fields.Bool()
    min_retained_seq = fields.Int()


# --------------------------------------------------------------------------- #
# Chain runs and steps (LOG-3)
# --------------------------------------------------------------------------- #
STEP_STATUS_VALUES = ["pending", "running", "passed", "failed", "skipped"]
RUN_STATUS_VALUES = ["running", "passed", "failed", "aborted"]


class ChainRunIn(Schema):
    started_by = fields.Str(allow_none=True)


class ChainStepOut(Schema):
    step_name = fields.Str()
    step_order = fields.Int()
    agent = fields.Str(allow_none=True)
    status = fields.Str()
    skip_justification = fields.Str(allow_none=True)
    output_ref = fields.Str(allow_none=True)


class ChainRunOut(Schema):
    public_id = fields.Str(dump_only=True)
    status = fields.Str()
    started_by = fields.Str(allow_none=True)
    started_at = fields.DateTime(dump_only=True)
    finished_at = fields.DateTime(allow_none=True, dump_only=True)
    steps = fields.List(fields.Nested(ChainStepOut), dump_only=True)


class ChainStepIn(Schema):
    # Optional in the body: the endpoint fills it from the URL path when omitted.
    step_name = fields.Str(load_default=None)
    step_order = fields.Int(load_default=0)
    agent = fields.Str(allow_none=True)
    status = fields.Str(required=True, validate=validate.OneOf(STEP_STATUS_VALUES))
    skip_justification = fields.Str(allow_none=True)
    output_ref = fields.Str(allow_none=True)


class ChainRunPatch(Schema):
    status = fields.Str(validate=validate.OneOf(RUN_STATUS_VALUES))


class ChainRunQuery(Schema):
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


# --------------------------------------------------------------------------- #
# Invites (HA-2) — invite-only human signup. NOTE: the plaintext code is
# returned ONCE by the mint endpoint and NEVER stored or listed; the table (and
# every read schema below) only ever carries the SHA-256 `code_hash`.
# --------------------------------------------------------------------------- #
#: ACCESS-8: the roles an invite may carry. ``staff`` and ``manager`` become
#: project memberships of that role; ``client`` becomes a ``client_members``
#: link (ACCESS-5) and the client group. Applied at approval, keyed on ``sub``.
INVITE_ROLE_STAFF, INVITE_ROLE_MANAGER, INVITE_ROLE_CLIENT = "staff", "manager", "client"
INVITE_ROLES = (INVITE_ROLE_STAFF, INVITE_ROLE_MANAGER, INVITE_ROLE_CLIENT)
#: Cap on the projects one staff/manager invite may name.
INVITE_MAX_PROJECTS = 20
_CANONICAL_UUID_RE = r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"


class InviteIn(Schema):
    email = fields.Email(
        allow_none=True,
        load_default=None,
        metadata={"description": (
            "Optional address to PIN the invite to (email-bound): only this "
            "address can redeem it. Omit for an open, admin-reviewed invite. The "
            "address itself is never stored — only email_binding, a keyed HMAC-SHA256 "
            "under a server-held pepper (INVITE_PEPPER), so a leaked table cannot be "
            "dictionary-reversed without that key. 503 if the server has no pepper. "
            "REQUIRED when role is set."
        )},
    )
    ttl_days = fields.Int(
        allow_none=True,
        load_default=None,
        validate=validate.Range(min=1, max=INVITE_TTL_MAX_DAYS),
        metadata={"description": "Override the invite validity window in days (default INVITE_TTL_DAYS)."},
    )
    approved = fields.Bool(
        load_default=False,
        metadata={"description": (
            "If true, mark the invite pre-approved so a future PostConfirmation "
            "hook MAY add the invitee straight to spec-readers. Default false => "
            "the invitee lands pending until an admin grants a group."
        )},
    )
    role = fields.Str(
        allow_none=True,
        load_default=None,
        validate=validate.OneOf(INVITE_ROLES),
        metadata={"description": (
            "ACCESS-8: the access the invitee gets when an admin approves them. "
            "'staff' or 'manager' = a membership of that role on every project in "
            "project_slugs (and the write group); 'client' = a contact of client_id "
            "(the client group, no permission group). Omit for a plain invite. "
            "Needs email. Who may mint which role: see AGENTS_API.md."
        )},
    )
    project_slugs = fields.List(
        fields.Str(validate=PROJECT_SLUG_VALIDATOR),
        allow_none=True,
        load_default=None,
        validate=validate.Length(min=1, max=INVITE_MAX_PROJECTS),
        metadata={"description": (
            f"Projects a staff or manager invite grants (1-{INVITE_MAX_PROJECTS}, "
            "no duplicates). Required for those roles; not allowed otherwise."
        )},
    )
    client_id = fields.Str(
        allow_none=True,
        load_default=None,
        validate=validate.Regexp(_CANONICAL_UUID_RE, error="Client not found."),
        metadata={"description": (
            "The client a 'client' invite's contact belongs to (a lower-case uuid). "
            "Required for role client; not allowed otherwise."
        )},
    )

    @validates_schema
    def _role_shape(self, data, **kwargs):
        role = data.get("role")
        slugs = data.get("project_slugs")
        client_id = data.get("client_id")
        if role is None:
            if slugs is not None:
                raise ValidationError("project_slugs needs role staff or manager.", "project_slugs")
            if client_id is not None:
                raise ValidationError("client_id needs role client.", "client_id")
            return
        if not data.get("email"):
            raise ValidationError("An invite with a role must be pinned to an email.", "email")
        if data.get("approved"):
            raise ValidationError(
                "approved does not apply to an invite with a role: the role decides "
                "the access.", "approved")
        if role == INVITE_ROLE_CLIENT:
            if client_id is None:
                raise ValidationError("A client invite needs client_id.", "client_id")
            if slugs is not None:
                raise ValidationError(
                    "A client invite takes no project_slugs: a client contact sees "
                    "the projects its client is attached to.", "project_slugs")
            return
        if client_id is not None:
            raise ValidationError("client_id needs role client.", "client_id")
        if not slugs:
            raise ValidationError(f"A {role} invite needs project_slugs.", "project_slugs")
        if len(set(slugs)) != len(slugs):
            raise ValidationError("project_slugs has duplicates.", "project_slugs")


class InviteMintOut(Schema):
    """The mint response — the ONLY place the plaintext code is ever emitted."""
    code = fields.Str(dump_only=True, metadata={"description": "The plaintext single-use code. Shown ONCE; never stored or logged in plaintext."})
    join_url = fields.Str(dump_only=True, metadata={"description": "The signup link carrying the code (?code=...)."})
    code_hash = fields.Str(dump_only=True, metadata={"description": "SHA-256 of the code — what is actually stored."})
    expires_at = fields.Int(dump_only=True, metadata={"description": "Epoch seconds when the invite expires (TTL)."})
    email_bound = fields.Bool(dump_only=True, metadata={"description": "Whether the invite is pinned to one address."})
    approved = fields.Bool(dump_only=True)
    role = fields.Str(dump_only=True, allow_none=True, metadata={"description": "ACCESS-8: staff, manager, client, or null for a plain invite."})
    project_slugs = fields.List(fields.Str(), dump_only=True, allow_none=True)
    client_id = fields.Str(dump_only=True, allow_none=True)


class InviteOut(Schema):
    """A listed invite — hashes/status/expiry only, NEVER the plaintext code."""
    code_hash = fields.Str(dump_only=True)
    status = fields.Str(dump_only=True)
    created_at = fields.Int(dump_only=True)
    expires_at = fields.Int(dump_only=True)
    email_bound = fields.Bool(dump_only=True)
    approved = fields.Bool(dump_only=True)
    awaiting_approval = fields.Bool(dump_only=True, metadata={"description": (
        "ACCESS-8: true for a redeemed role invite whose user has not been approved "
        "yet (status 'used'); false for an active invite.")})
    approve_by = fields.Int(dump_only=True, allow_none=True, metadata={"description": (
        "ACCESS-8: for a role invite, epoch seconds by which its user must be approved "
        "(a later approve voids it). Null for a plain invite. For a redeemed row, "
        "expires_at is when the row is deleted, not this deadline.")})
    role = fields.Str(dump_only=True, allow_none=True)
    project_slugs = fields.List(fields.Str(), dump_only=True, allow_none=True)
    client_id = fields.Str(dump_only=True, allow_none=True)


# --------------------------------------------------------------------------- #
# Agent enrollment tokens (ONBOARD-2) — single-use tokens an operator mints so a
# new AGENT can self-enroll (ONBOARD-3 redeems -> creates the Cognito user). Like
# invites: the plaintext token is returned ONCE by mint and NEVER stored/listed;
# the table (and every read schema below) only ever carries the SHA-256 token_hash.
# --------------------------------------------------------------------------- #
class EnrollmentIn(Schema):
    project_slug = fields.Str(
        required=True,
        validate=validate.Length(min=1, max=100),
        metadata={"description": "Project the enrolled agent will be scoped to."},
    )
    agent_name = fields.Str(
        required=True,
        validate=validate.Length(min=1, max=100),
        metadata={"description": "Name of the agent being enrolled (the future Cognito user)."},
    )
    role = fields.Str(
        required=True,
        validate=validate.OneOf(ROLE_VALUES),
        metadata={"description": "Role to grant on redemption: one of reader/writer/admin."},
    )
    project_name = fields.Str(
        allow_none=True,
        load_default=None,
        validate=validate.Length(min=1, max=200),
        metadata={"description": (
            "Display name to use IF this call creates the project (project_slug is "
            "new). Ignored when the project already exists. Omitted -> a name is "
            "derived from the slug (dashes/underscores -> spaces, title-cased)."
        )},
    )
    ttl_seconds = fields.Int(
        allow_none=True,
        load_default=None,
        validate=validate.Range(min=60, max=604800),
        metadata={"description": "Override the token validity window in seconds (default ENROLL_TTL_SECONDS)."},
    )


class EnrollmentMintOut(Schema):
    """The mint response — the ONLY place the plaintext token is ever emitted."""
    enrollment_url = fields.Str(dump_only=True, metadata={"description": "The self-enroll link carrying the token in its fragment (#token=...)."})
    token = fields.Str(dump_only=True, metadata={"description": "The plaintext single-use token. Shown ONCE; never stored or logged."})
    project_slug = fields.Str(dump_only=True)
    role = fields.Str(dump_only=True)
    agent_name = fields.Str(dump_only=True)
    expires_at = fields.Int(dump_only=True, metadata={"description": "Epoch seconds when the token expires (TTL)."})
    project_created = fields.Bool(
        dump_only=True,
        metadata={"description": (
            "True iff THIS call created the project (project_slug was new). False "
            "when the project already existed (or a concurrent request created it "
            "first). Either way the enrollment token was minted."
        )},
    )


class EnrollmentOut(Schema):
    """A listed enrollment — metadata + the SHA-256 token_hash (the revocation id).

    The ``token_hash`` is a one-way hash, NOT the token: it cannot be redeemed and
    is the handle ``DELETE /agent-enrollments/<token_hash>`` keys off, so an
    admin-only list must surface it to enable revocation. The plaintext token is
    STILL never listed — it is emitted once by mint (EnrollmentMintOut) only."""
    token_hash = fields.Str(
        dump_only=True,
        metadata={"description": (
            "SHA-256 hash of the token — the revocation id (DELETE key), not a "
            "secret. The plaintext token cannot be recovered from it."
        )},
    )
    project_slug = fields.Str(dump_only=True)
    agent_name = fields.Str(dump_only=True)
    role = fields.Str(dump_only=True)
    created_by = fields.Str(dump_only=True, allow_none=True)
    created_at = fields.Int(dump_only=True, allow_none=True)
    expires_at = fields.Int(dump_only=True, allow_none=True)
    status = fields.Str(dump_only=True)


class EnrollmentsQuery(Schema):
    project_slug = fields.Str(
        required=False,
        validate=validate.Length(min=1, max=100),
        metadata={"description": "Scope the listing to one project (project-admin scoped when set)."},
    )


# --------------------------------------------------------------------------- #
# Agent-enrollment REDEEM (ONBOARD-3) — the PUBLIC single-use redeem endpoint.
# A new agent posts the plaintext token it was handed; the server atomically
# burns it (single-use) and provisions a real Cognito credential, returning the
# working credentials + a copy-paste setup recipe EXACTLY ONCE.
# --------------------------------------------------------------------------- #
class EnrollRedeemIn(Schema):
    token = fields.Str(
        required=True,
        validate=validate.Length(min=1, max=512),
        metadata={"description": "The single-use enrollment token handed to the agent. Never stored or logged."},
    )


class EnrollPreviewOut(Schema):
    """The NON-consuming preview response (ONBOARD-8). Reveals only whether a
    token is currently redeemable (active + unexpired) and, if so, what it will
    grant — WITHOUT burning it. A missing / used / expired token folds into the
    SAME generic ``{valid: false}`` (no enumeration oracle) and never burns."""
    valid = fields.Bool(dump_only=True, metadata={"description": "True iff the token is active and unexpired (redeemable now). Does NOT burn it."})
    project_slug = fields.Str(dump_only=True, allow_none=True, metadata={"description": "Project the redeem will scope the agent to (present only when valid)."})
    role = fields.Str(dump_only=True, allow_none=True, metadata={"description": "Role redeem will grant (reader/writer/admin) (present only when valid)."})
    agent_name = fields.Str(dump_only=True, allow_none=True, metadata={"description": "Agent name the token was minted for (present only when valid)."})
    expires_at = fields.Int(dump_only=True, allow_none=True, metadata={"description": "Epoch seconds the token expires (present only when valid)."})


class EnrollDiscoveryOut(Schema):
    """Machine-readable enrollment protocol description (ONBOARD-8). Public, needs
    no token — a headless agent GETs this to learn how to complete onboarding from
    the enrollment URL alone."""
    service = fields.Str(dump_only=True)
    preview_url = fields.Str(dump_only=True, metadata={"description": "POST {token} here to inspect a token WITHOUT consuming it."})
    redeem_url = fields.Str(dump_only=True, metadata={"description": "POST {token} here to atomically redeem (single-use) and receive a ready Bearer access token."})
    discovery_url = fields.Str(dump_only=True, metadata={"description": "This document's URL."})
    request_body = fields.Dict(dump_only=True, metadata={"description": "The JSON body shape both preview and redeem expect: {\"token\": \"...\"}."})
    token_source = fields.Str(dump_only=True, metadata={"description": "Where the token comes from: the #token=<...> fragment of the enrollment URL."})
    authorization = fields.Str(dump_only=True, metadata={"description": "How to authenticate subsequent API calls: send redeem's access_token as 'Authorization: Bearer <access_token>' (the Cognito AccessToken, NOT the IdToken)."})
    steps = fields.List(fields.Str(), dump_only=True, metadata={"description": "The ordered onboarding steps."})


class EnrollRedeemOut(Schema):
    """The redeem response — emits the generated password AND a ready Bearer
    ``access_token`` EXACTLY ONCE. Neither is stored or logged; a lost credential
    means minting a fresh enrollment token (tokens are cheap). ONBOARD-8: the
    server signs in on the agent's behalf so a headless caller needs zero Cognito
    round-trip — it can run ``import_curl`` immediately."""
    access_token = fields.Str(dump_only=True, allow_none=True, metadata={"description": "A ready Cognito AccessToken (correct token_use for this API). Send as 'Authorization: Bearer <access_token>'. Null only if the server-side sign-in fell back (see note); then use username/password to run USER_PASSWORD_AUTH yourself and take the AccessToken."})
    token_type = fields.Str(dump_only=True, metadata={"description": "Always 'Bearer'."})
    expires_in = fields.Int(dump_only=True, allow_none=True, metadata={"description": "Seconds the access_token remains valid."})
    refresh_token = fields.Str(dump_only=True, allow_none=True, metadata={"description": "Cognito refresh token to renew the access token without re-sending the password."})
    username = fields.Str(dump_only=True, metadata={"description": "The Cognito sign-in alias (email-as-username) for the new agent."})
    password = fields.Str(dump_only=True, metadata={"description": "The generated permanent password. Shown ONCE; never stored or logged."})
    api_base = fields.Str(dump_only=True, metadata={"description": "Base URL of the Spec Server API the agent should call."})
    region = fields.Str(dump_only=True, allow_none=True, metadata={"description": "AWS region of the Cognito pool (for re-auth via InitiateAuth)."})
    client_id = fields.Str(dump_only=True, allow_none=True, metadata={"description": "Cognito app-client id to re-auth against (USER_PASSWORD_AUTH, no secret)."})
    project_slug = fields.Str(dump_only=True, metadata={"description": "Project the agent was granted membership on."})
    role = fields.Str(dump_only=True, metadata={"description": "Role granted on the project (reader/writer/admin)."})
    import_url = fields.Str(dump_only=True, metadata={"description": "Where to POST a local SPEC.md backlog to migrate it into the cloud project."})
    import_curl = fields.Str(dump_only=True, metadata={"description": "A literal, copy-paste curl that imports a local SPEC.md into the project with the Bearer token already substituted."})
    next = fields.List(fields.Str(), dump_only=True, metadata={"description": "Short ordered next steps: SAVE these single-use credentials for later re-auth -> you already hold a bearer -> export your local backlog -> run import_curl."})
    note = fields.Str(dump_only=True, allow_none=True, metadata={"description": "Present only when the server-side sign-in fell back: how to mint an AccessToken yourself."})
    recipe = fields.Dict(dump_only=True, metadata={"description": "A short copy-paste setup guide (retained for compatibility)."})


# --------------------------------------------------------------------------- #
# Admin user lifecycle (HA-5) — approve/reject/block/delete/promote the Cognito
# users (humans AND agents) backing the pool. Approval is by GROUP membership:
# a pending human is in NO spec-* group; approve adds spec-readers/spec-writers,
# promote adds spec-admins, reject/block disables + strips spec-* groups.
# --------------------------------------------------------------------------- #
class AdminUsersQuery(Schema):
    status = fields.Str(
        required=False,
        validate=validate.OneOf(["pending", "active"]),
        metadata={"description": (
            "Filter by derived lifecycle status: 'pending' (in no spec-* group) "
            "or 'active' (in at least one spec-* group)."
        )},
    )


class AdminUserOut(Schema):
    """A listed pool user. Carries NO tokens/passwords — identity + status only."""
    username = fields.Str(dump_only=True)
    email = fields.Str(dump_only=True, allow_none=True)
    enabled = fields.Bool(dump_only=True, metadata={"description": "False once blocked/rejected (Cognito-disabled)."})
    status = fields.Str(dump_only=True, metadata={"description": "pending (no spec-* group) or active."})
    groups = fields.List(fields.Str(), dump_only=True, metadata={"description": "The user's Cognito group memberships."})
    created_at = fields.Str(dump_only=True, allow_none=True, metadata={"description": "ISO-8601 account creation time."})


class AdminUnblockOut(Schema):
    """Post-state of a re-enabled user (HA-5 unblock gap).

    Unblock re-enables the Cognito account ONLY: the ``spec-*`` groups that
    block/reject stripped are deliberately NOT restored (re-granting privilege
    must be a deliberate, audited admin act). This body makes that explicit so a
    caller never assumes access came back — ``needs_approval`` is True while the
    user sits in NO ``spec-*`` group and still needs ``/approve`` (or
    ``/promote``). Carries identity + group state only; never a token."""
    username = fields.Str(dump_only=True)
    enabled = fields.Bool(dump_only=True, metadata={"description": "True once re-enabled (AdminEnableUser succeeded)."})
    status = fields.Str(dump_only=True, metadata={"description": "Derived: 'pending' (no spec-* group) or 'active'."})
    groups = fields.List(fields.Str(), dump_only=True, metadata={"description": "Group memberships AFTER the re-enable — unblock adds none."})
    needs_approval = fields.Bool(dump_only=True, metadata={"description": (
        "True when the re-enabled user holds no spec-* group and therefore still "
        "has no access: an admin must call /approve (or /promote) to re-grant it."
    )})


# --------------------------------------------------------------------------- #
# Admin AGENT inventory + stats (AUTH-11). The SERVER is authoritative here: an
# "agent" is a Cognito pool user whose email/username lives on the agent domain
# (ENROLL_AGENT_DOMAIN — the same synthetic identity self-enrolment mints), so
# the UI no longer has to reverse-engineer agents from an email-domain heuristic
# or fan out per-project listTasks/listNotes to compute stats. Both endpoints are
# admin-gated and carry NO tokens/passwords/enrolment secrets — identity + status
# + counts only. The token_hash surfaced under enrollments is a one-way hash (the
# revocation id), never the plaintext token.
# --------------------------------------------------------------------------- #
class AdminAgentEnrollmentOut(Schema):
    """A LEFT-JOINed enrolment row for an agent (metadata only, no plaintext token)."""
    project_slug = fields.Str(dump_only=True)
    role = fields.Str(dump_only=True)
    status = fields.Str(dump_only=True, metadata={"description": "active | revoked (used/expired rows fold in as-stored)."})
    created_at = fields.Int(dump_only=True, allow_none=True, metadata={"description": "Epoch seconds the token was minted."})
    expires_at = fields.Int(dump_only=True, allow_none=True, metadata={"description": "Epoch seconds the token expires (TTL)."})


class AdminAgentOut(Schema):
    """A listed AGENT: a Cognito pool user on the agent domain, LEFT-JOINed to any
    enrolment rows. Identity + lifecycle only — never a token/password."""
    username = fields.Str(dump_only=True, metadata={"description": "The agent's Cognito sign-in alias (email-as-username)."})
    email = fields.Str(dump_only=True, allow_none=True)
    slug = fields.Str(dump_only=True, metadata={"description": "Attribution slug — the local part of the synthetic email (task.owner / note.author key)."})
    enabled = fields.Bool(dump_only=True, metadata={"description": "False once blocked (Cognito-disabled)."})
    status = fields.Str(dump_only=True, metadata={"description": "pending (no spec-* group) or active."})
    groups = fields.List(fields.Str(), dump_only=True, metadata={"description": "The agent's Cognito group memberships."})
    created_at = fields.Str(dump_only=True, allow_none=True, metadata={"description": "ISO-8601 account creation time."})
    enrollments = fields.List(
        fields.Nested(AdminAgentEnrollmentOut), dump_only=True,
        metadata={"description": "Every enrolment row that provisioned this agent (may be empty)."},
    )


class AdminAgentStatOut(Schema):
    """Server-computed per-agent activity, aggregated across every project."""
    slug = fields.Str(dump_only=True)
    username = fields.Str(dump_only=True)
    email = fields.Str(dump_only=True, allow_none=True)
    enabled = fields.Bool(dump_only=True)
    active = fields.Int(dump_only=True, metadata={"description": "Tasks the agent currently holds a lease on (owner-held todo/in-progress)."})
    completed = fields.Int(dump_only=True, metadata={"description": "Distinct DONE tasks the agent authored a note on."})
    tokens = fields.Int(dump_only=True, metadata={"description": "Summed model-usage tokens parsed from the agent's notes."})
    last_active = fields.Str(dump_only=True, allow_none=True, metadata={"description": "ISO-8601 timestamp of the agent's most recent note, or null."})


class AdminAgentProjectRollupOut(Schema):
    """Per-project rollup of agent activity (a total the client fan-out can't cheaply produce)."""
    slug = fields.Str(dump_only=True)
    active = fields.Int(dump_only=True)
    completed = fields.Int(dump_only=True)
    tokens = fields.Int(dump_only=True)


class AdminAgentStatsTotalsOut(Schema):
    """Top-level totals across the whole pool."""
    total_agents = fields.Int(dump_only=True)
    enabled = fields.Int(dump_only=True, metadata={"description": "Agents whose Cognito account is enabled."})
    disabled = fields.Int(dump_only=True, metadata={"description": "Agents whose Cognito account is blocked/disabled."})
    enrollments_active = fields.Int(dump_only=True)
    enrollments_revoked = fields.Int(dump_only=True)


class AdminAgentStatsOut(Schema):
    """The full agent-stats payload: per-agent rows, per-project rollup, and totals.

    Computed server-side over the storage port (list_tasks / list_project_notes),
    paginated to completion — no client FETCH_LIMIT truncation."""
    agents = fields.List(fields.Nested(AdminAgentStatOut), dump_only=True)
    projects = fields.List(fields.Nested(AdminAgentProjectRollupOut), dump_only=True)
    totals = fields.Nested(AdminAgentStatsTotalsOut, dump_only=True)


# AdminApproveIn.group's allowed values are resolved from os.environ at IMPORT
# TIME (module load), not validated with a runtime-arbitrary callable. This is
# deliberate, not an oversight:
#
#   1. `validate.OneOf(...)` is what apispec turns into the `enum` in the
#      generated /openapi.json, and agents consume that document as their
#      interface contract. A callable validator would still validate correctly
#      at request time, but it would ERASE the enum from the OpenAPI doc --
#      a contract regression. Resolving the values once at import time keeps
#      the enum accurate for a given deployment while still honouring
#      AUTH_GROUP_READ/AUTH_GROUP_WRITE overrides (mirrors app/config.py,
#      which reads the same env vars the same way).
#   2. This may only ever RENAME the two accepted values -- it must NEVER
#      widen the set, never yield an empty list, and never become "accept
#      anything". Do not "fix" this into a callable that reads
#      current_app.config at request time: there is no app context at import
#      time, and a callable here would defeat point 1 above. An unusable
#      override (unset/empty/whitespace-only) must fail safe to the built-in
#      default rather than break the enum.
#   3. ENVIRONMENT VARIABLES ONLY. app/config.py:293-295 reads the same env
#      vars the same way, so a real deployment (Lambda env, docker compose,
#      .env) always agrees with the handler's config-derived default at
#      app/blueprints/admin.py:732. The one case that does NOT flow through
#      here is a `Config` SUBCLASS that sets AUTH_GROUP_READ/WRITE as a class
#      attribute without an env var -- the idiom tests/*.py use. Under that
#      setup the enum keeps the env-derived values and an explicit `group`
#      the handler would have accepted is rejected 422. It fails CLOSED, and
#      no deployment configures the server that way, but if you are debugging
#      a surprising 422 in a test, this is why: set the env var, not the
#      Config attribute.
def _approve_group_env(env_var: str, default: str) -> str:
    """Read `env_var` from os.environ, falling back to `default` when unset,
    empty, or whitespace-only. Never returns an empty/blank value."""
    return (os.environ.get(env_var) or "").strip() or default


APPROVE_GROUP_READ = _approve_group_env("AUTH_GROUP_READ", "spec-readers")
APPROVE_GROUP_WRITE = _approve_group_env("AUTH_GROUP_WRITE", "spec-writers")
# Order-preserving dedupe: a deployment may legitimately point both knobs at
# the same group name. A TUPLE, not a list, on purpose: `validate.OneOf` keeps
# the sequence BY REFERENCE, so a mutable list would let any later
# `APPROVE_GROUP_VALUES.append(...)` silently widen a live authorization enum
# with no reload and no failing test. Immutability makes that impossible.
APPROVE_GROUP_VALUES = tuple(dict.fromkeys([APPROVE_GROUP_READ, APPROVE_GROUP_WRITE]))


class AdminApproveIn(Schema):
    group = fields.Str(
        load_default=None,
        validate=validate.OneOf(APPROVE_GROUP_VALUES),
        metadata={"description": (
            f"Group to grant on approval: '{APPROVE_GROUP_READ}' (default)"
            + (
                f" or '{APPROVE_GROUP_WRITE}'."
                if APPROVE_GROUP_WRITE != APPROVE_GROUP_READ
                else "."
            )
            + " Admin promotion is a separate /promote action."
        )},
    )
    human = fields.Bool(
        load_default=False,
        metadata={"description": (
            "If true, ALSO add the user to the human-marker group "
            "(AUTH_GROUP_HUMAN, default 'spec-humans') -- the only "
            "human-vs-agent signal the server trusts (it is read from the "
            "verified token's cognito:groups). Defaults to false so approving "
            "an AGENT (the same endpoint re-grants an unblocked agent) can "
            "never mark it human by omission; the dashboard's human Users "
            "panel sends true. The marker grants no permission on its own and "
            "is idempotent (re-approving is safe). Only a HUMAN caller (one "
            "already in the marker group) may send true, and never for itself: "
            "otherwise 403 and nothing changes, so an admin agent cannot mark "
            "anyone human. Refused under API_KEYS auth; allowed in open local "
            "mode."
        )},
    )


# --------------------------------------------------------------------------- #
# Public request->approve signup queue (HA-7, bird Path A).
#
# POST /api/v1/signup is the uniform-202 anti-enumeration intake: it does ZERO
# existence work and ALWAYS returns the identical accepted body, so it is never
# an enumeration oracle. GET /api/v1/validate redeems the single-use magic link.
# The admin signups endpoints list/approve/reject requests (approve only from
# email-validated). The plaintext email is stored ONLY as an SSE-KMS attribute
# value (never a key/GSI); logs + keys carry the email_hash.
# --------------------------------------------------------------------------- #
class SignupIn(Schema):
    email = fields.Email(
        required=True,
        metadata={"description": "The email requesting access. Existence is NEVER checked on this path."},
    )
    display_name = fields.Str(
        allow_none=True, load_default=None,
        validate=validate.Length(max=64),
        metadata={"description": "Optional display name for the request (<=64 chars)."},
    )
    turnstile_token = fields.Str(
        load_default="",
        validate=validate.Length(max=4096),
        metadata={"description": "Cloudflare Turnstile token; verified server-side only when TURNSTILE_SECRET is configured."},
    )
    hp_website = fields.Str(
        load_default="",
        validate=validate.Length(max=256),
        metadata={"description": "Honeypot — must stay empty (bounded <=256). A non-empty value is silently dropped as a bot."},
    )


class SignupAcceptedOut(Schema):
    """The ONE fixed body every processable/dropped intake returns (no oracle)."""
    message = fields.Str(dump_only=True)


class ValidateQuery(Schema):
    token = fields.Str(
        required=True,
        metadata={"description": "The single-use magic-link token (token_id.secret) from the email."},
    )


class ValidateOut(Schema):
    outcome = fields.Str(
        dump_only=True,
        metadata={"description": "'confirmed' (valid/idempotent re-click) or 'invalid' (missing/wrong/expired/used) — never distinguished."},
    )


class AdminSignupsQuery(Schema):
    status = fields.Str(
        required=False,
        validate=validate.OneOf([
            "requested", "email-validated", "admin-approved",
            "provisioned", "rejected", "expired",
        ]),
        metadata={"description": "Filter to one signup state. Omit to list every state (newest first)."},
    )
    limit = fields.Int(
        load_default=200, validate=validate.Range(min=1, max=1000),
        metadata={"description": "Max rows to return PER state queried (newest first)."},
    )


class AdminSignupOut(Schema):
    """An admin view of a signup request. Admins may see the plaintext email (an
    SSE-KMS attribute value) to decide; logs/keys stay hashed-only."""
    email_hash = fields.Str(dump_only=True)
    email = fields.Str(dump_only=True, allow_none=True)
    display_name = fields.Str(dump_only=True, allow_none=True)
    status = fields.Str(dump_only=True)
    created_at = fields.Int(dump_only=True, allow_none=True)
    updated_at = fields.Int(dump_only=True, allow_none=True)
    validated_at = fields.Int(dump_only=True, allow_none=True)
    approved_at = fields.Int(dump_only=True, allow_none=True)
    approved_by = fields.Str(dump_only=True, allow_none=True)
    rejected_by = fields.Str(dump_only=True, allow_none=True)
    reject_reason = fields.Str(dump_only=True, allow_none=True)
    provisioned_at = fields.Int(dump_only=True, allow_none=True)
    resend_count = fields.Int(dump_only=True, allow_none=True)


class AdminRejectIn(Schema):
    reason = fields.Str(
        load_default="", allow_none=True,
        metadata={"description": "Optional free-text reason recorded on the rejected row."},
    )



# --- JIRA epic + relations (merged from origin/main #1/#2) ---
class RelationOut(Schema):
    """One edge from a task's perspective — direction tells you whether this task
    is the source (outgoing) or the target (incoming) of the relation."""
    direction = fields.Str()  # "outgoing" | "incoming"
    kind = fields.Str()
    task = fields.Str(metadata={"description": "Display id of the OTHER task in this edge."})
    created_at = fields.DateTime(dump_only=True)


class ClientRelationOut(Schema):
    """One edge as a CLIENT-role caller sees it (21c38083). An explicit
    ALLOW-LIST, deliberately NOT derived from ``RelationOut``: the other task is
    named by its public id (``task_id``), never its key or display id, which
    can reveal hidden tasks and other clients' epics (ACCESS-7). Only edges
    whose other end the client can see are listed (ACCESS-6, in storage)."""
    direction = fields.Str(metadata={"description": "'outgoing' or 'incoming'."})
    kind = fields.Str()
    task_id = fields.Str(metadata={"description": "Public id of the OTHER task in this edge."})
    created_at = fields.DateTime(dump_only=True)


class JiraConfigIn(Schema):
    base_url = fields.Str(required=True, metadata={"description": "Jira instance base URL, e.g. https://myco.atlassian.net"})
    email = fields.Str(required=True, metadata={"description": "Jira user email for API auth."})
    api_token = fields.Str(required=True, metadata={"description": "Jira API token (write-only, encrypted at rest)."})
    jira_project_key = fields.Str(required=True, metadata={"description": "Jira project key, e.g. PROJ."})
    enabled = fields.Bool(load_default=False)

    @validates("base_url")
    def _validate_base_url(self, value, **kwargs):
        # SEC-FIX-1: SSRF guard — the server calls this URL server-side.
        try:
            validate_jira_base_url(value, _jira_allowed_suffixes())
        except JiraUrlError as exc:
            raise ValidationError(str(exc)) from exc


class JiraConfigUpdate(Schema):
    base_url = fields.Str(metadata={"description": "Jira instance base URL."})
    email = fields.Str(metadata={"description": "Jira user email."})
    api_token = fields.Str(metadata={"description": "New API token (write-only, encrypted at rest)."})
    jira_project_key = fields.Str(metadata={"description": "Jira project key."})
    enabled = fields.Bool()

    @validates("base_url")
    def _validate_base_url(self, value, **kwargs):
        # SEC-FIX-1: SSRF guard on update too (base_url is optional here, so this
        # runs only when the field is present in the request body).
        try:
            validate_jira_base_url(value, _jira_allowed_suffixes())
        except JiraUrlError as exc:
            raise ValidationError(str(exc)) from exc


class JiraConfigOut(Schema):
    base_url = fields.Str()
    email = fields.Str()
    jira_project_key = fields.Str()
    enabled = fields.Bool()
    has_token = fields.Bool(metadata={"description": "Whether an API token is configured."})
    updated_at = fields.DateTime(dump_only=True)


class JiraSyncRetryOut(Schema):
    synced = fields.Int(metadata={"description": "Tasks where sync succeeded (error cleared)."})
    failed = fields.Int(metadata={"description": "Tasks where sync still failed."})


# --------------------------------------------------------------------------- #
# TIME-4: timers and time entries (app/blueprints/timers.py)
# --------------------------------------------------------------------------- #
#: Longest date range one time-entry list may span (TIME-3 gate: bound ranges).
TIME_LIST_MAX_DAYS = 366
#: Range used when the caller gives none: the last 31 days.
TIME_LIST_DEFAULT_DAYS = 31


class TimeEntryOut(Schema):
    """One span of a person's time on a task. ``ended_at`` is null while the
    timer runs. A running entry older than ``TIMER_MAX_HOURS`` is shown ended at
    the cap with ``source: "cap"`` (it still holds the person's one timer until
    the next start or stop closes it: decide "can I start" from
    ``GET /me/timer``, never from ``ended_at``). ``locked`` is true once the
    entry is invoiced: it can no longer be edited or deleted."""
    id = fields.Str(attribute="public_id")
    project = fields.Str(metadata={"description": "The owning project's slug."})
    task_id = fields.Str(attribute="task_pubid", metadata={
        "description": "The task's public id. Kept after the task is deleted."})
    principal_sub = fields.Str(metadata={"description": "The person (verified Cognito sub)."})
    principal_label = fields.Str(allow_none=True)
    started_at = fields.DateTime()
    ended_at = fields.DateTime(allow_none=True)
    source = fields.Str(metadata={
        "description": "manual (a timer start), auto (a status change), edit "
                       "(entered by hand) or cap (closed at the forgotten-timer cap). "
                       "Set by the server only."})
    note = fields.Str(allow_none=True)
    locked = fields.Method("_locked", metadata={
        "description": "True once invoiced: no further edit or delete (409)."})
    version = fields.Int(metadata={"description": "The ETag; send it as If-Match."})
    created_at = fields.DateTime()
    updated_at = fields.DateTime()

    def _locked(self, obj) -> bool:
        return getattr(obj, "invoiced_at", None) is not None


_HIDDEN_DOC = ("Present (and true) only when your timer runs in a project you can no "
               "longer see: not a member, and not a global admin (cfd836f3). Nothing "
               "about that project is shown; POST /me/timer/stop stops it.")


class MyTimerOut(Schema):
    running = fields.Nested(TimeEntryOut, allow_none=True, metadata={
        "description": "Your one running timer anywhere in the deployment, or null."})
    hidden = fields.Bool(metadata={"description": _HIDDEN_DOC})


class MyTimerStopOut(Schema):
    stopped = fields.Nested(TimeEntryOut, allow_none=True, metadata={
        "description": "The entry just stopped (or already stopped), or null when "
                       "no timer was running (or it was hidden)."})
    hidden = fields.Bool(metadata={"description": _HIDDEN_DOC})


class TimerStartIn(Schema):
    switch = fields.Bool(load_default=False, metadata={
        "description": "When your timer runs on ANOTHER task: stop it and start "
                       "this one atomically, instead of answering 409 timer_running."})


class TimeEntryQuery(Schema):
    start = fields.AwareDateTime(metadata={
        "description": "Entries that started at or after this time. Default: end - 31 days."})
    end = fields.AwareDateTime(metadata={
        "description": "Entries that started at or before this time. Default: now."})
    principal_sub = fields.Str(validate=validate.Length(min=1, max=256), metadata={
        "description": "Only this person's entries. Without billing on the project "
                       "you see only your own, and naming anyone else is a 404."})
    task_id = fields.Str(validate=validate.Length(min=1, max=256), metadata={
        "description": "Only entries on this task (public id or key)."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


class TimeEntryCreateIn(Schema):
    """A finished span entered by hand (``source: "edit"``), always booked to the
    caller. Times must carry a zone; ``ended_at >= started_at``; neither in the
    future; the span is at most 7 days (422). ``source``, ``principal_sub`` and
    ``project`` are refused (422)."""
    task_id = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    started_at = fields.AwareDateTime(required=True)
    ended_at = fields.AwareDateTime(required=True)
    note = fields.Str(allow_none=True, validate=validate.Length(max=4000))


class TimeEntryPatchIn(Schema):
    """Change a finished entry's times or a note. An edit never starts or stops a
    timer (409). Setting a time on a finished entry keeps its span within 7 days
    (422). ``source``, ``principal_sub``, ``task_id`` are refused (422)."""
    started_at = fields.AwareDateTime()
    ended_at = fields.AwareDateTime(allow_none=True)
    note = fields.Str(allow_none=True, validate=validate.Length(max=4000))


# --------------------------------------------------------------------------- #
# Reports (BILLING-5): ``GET /projects/{slug}/reports`` and ``GET /reports``.
# The money is computed in app/billing.py; every amount field below is a
# ``money_field`` on a ``BillingGatedSchema``, so the dump strips it for any
# caller without billing on the report's project(s), whatever the view built.
# --------------------------------------------------------------------------- #
REPORT_INCLUDE_KINDS = ("tracked", "status")
REPORT_FORMATS = ("json", "csv")
#: Calendar dates a report range may name (``to`` is inclusive, so the range
#: ends at ``to`` + 1 day, which must stay inside the report years 2000-2999).
REPORT_MIN_DATE = "2000-01-01"
REPORT_MAX_DATE = "2999-12-30"
REPORT_MAX_DAYS = 366


class ReportQuery(Schema):
    """Query of both report routes. ``from``/``to`` are UTC calendar dates and
    ``to`` is INCLUSIVE: the report covers ``[from 00:00Z, to + 1 day 00:00Z)``,
    at most 366 days, and nothing after the server's now.

    Errors (every one an ordinary flask-smorest 422 with ``errors.query``): a
    missing or malformed date, ``to`` before ``from``, a span over 366 days, a
    date outside 2000-01-01..2999-12-30, an unknown ``group_by`` or ``format``,
    an ``include`` that is empty or names anything but ``tracked``/``status``
    (``agent`` is refused: agent run time is not recorded yet, TELEM), and
    ``group_by=principal`` with ``status`` (time-in-status has no person)."""
    from_ = fields.Date(required=True, data_key="from", metadata={
        "description": "First day (UTC), YYYY-MM-DD."})
    to = fields.Date(required=True, metadata={
        "description": "Last day (UTC), YYYY-MM-DD, inclusive. At most 366 days after `from`."})
    group_by = fields.Str(load_default="client", validate=validate.OneOf(
        ("client", "project", "epic", "task", "principal")), metadata={
        "description": "One row per client (the effective client), project, epic, task "
                       "or person. `principal` needs billing (403 otherwise) and "
                       "reports tracked time only."})
    include = fields.Str(load_default="tracked", validate=validate.Length(max=64), metadata={
        "description": "Comma-separated kinds: `tracked` (people's timers and entries) "
                       "and `status` (time-in-status). `status` needs billing (403 "
                       "otherwise). Default `tracked`."})
    format = fields.Str(load_default="json", validate=validate.OneOf(REPORT_FORMATS),
                        metadata={"description": "`json` (default) or `csv`."})

    @post_load
    def _clean(self, data, **kwargs):
        from datetime import date
        lo, hi = date.fromisoformat(REPORT_MIN_DATE), date.fromisoformat(REPORT_MAX_DATE)
        start, end = data["from_"], data["to"]
        for key, v in (("from", start), ("to", end)):
            if not lo <= v <= hi:
                raise ValidationError(
                    f"Must be from {REPORT_MIN_DATE} to {REPORT_MAX_DATE}.", key)
        if end < start:
            raise ValidationError("`to` must not be before `from`.", "to")
        if (end - start).days + 1 > REPORT_MAX_DAYS:
            raise ValidationError(f"A report may span at most {REPORT_MAX_DAYS} days.", "to")
        kinds = [k.strip() for k in data["include"].split(",")]
        if "agent" in kinds:
            raise ValidationError("Agent run time is not recorded yet, so a report "
                                  "cannot include `agent`.", "include")
        if not kinds or any(k not in REPORT_INCLUDE_KINDS for k in kinds):
            raise ValidationError("include must be a comma-separated subset of "
                                  "tracked, status.", "include")
        data["include"] = frozenset(kinds)
        if data["group_by"] == "principal" and "status" in data["include"]:
            raise ValidationError("group_by=principal reports tracked time only: "
                                  "time-in-status belongs to the task, not a person.",
                                  "group_by")
        return data


class ReportAmountOut(BillingGatedSchema):
    """Money in ONE currency, rounded half-even once from its exact sum.
    ``seconds`` is the closed, attributed time this amount prices (a rate of 0
    included); ``no_rate_seconds`` the part of it that found no usable rate (0
    money, flagged ``no_rate``)."""
    currency = money_field(fields.Str(dump_only=True))
    amount_minor = money_field(fields.Int(dump_only=True, metadata={
        "description": "Integer minor units of `currency` (cents for EUR)."}))
    seconds = money_field(fields.Int(dump_only=True))
    no_rate_seconds = money_field(fields.Int(dump_only=True))


class ReportRowOut(BillingGatedSchema):
    """One row: the group's key fields (only those of the grouping are set),
    a ``label`` (client name, project name, epic title or member name; null for
    a task, an unattributed client or no epic), and its time. ``flags``:
    ``provisional`` (holds still-running time, which is never priced) and
    ``deleted`` (a task row whose task is gone). With billing only:
    ``status_seconds``, ``amounts`` (one entry per currency) and
    ``price_flags`` (``no_rate``, ``unattributed``)."""
    project = fields.Str(dump_only=True)
    client_id = fields.Str(dump_only=True, allow_none=True)
    epic_key = fields.Str(dump_only=True, allow_none=True)
    task_id = fields.Str(dump_only=True)
    principal_sub = fields.Str(dump_only=True)
    label = fields.Str(dump_only=True, allow_none=True)
    tracked_seconds = fields.Int(dump_only=True, metadata={
        "description": "Tracked seconds. Without billing, only your own."})
    status_seconds = money_field(fields.Dict(
        keys=fields.Str(), values=fields.Int(), dump_only=True,
        metadata={"description": "Seconds per (non-terminal) status. Billing only."}))
    amounts = money_field(fields.List(fields.Nested(ReportAmountOut), dump_only=True))
    flags = fields.List(fields.Str(), dump_only=True)
    price_flags = money_field(fields.List(fields.Str(), dump_only=True))


class ReportTotalsOut(BillingGatedSchema):
    """Exact sums of every row's seconds (never of rounded values)."""
    tracked_seconds = fields.Int(dump_only=True)
    status_seconds = money_field(fields.Dict(keys=fields.Str(), values=fields.Int(),
                                             dump_only=True))


class ReportRangeOut(Schema):
    from_ = fields.Date(dump_only=True, data_key="from")
    to = fields.Date(dump_only=True)
    start = fields.AwareDateTime(dump_only=True)
    end = fields.AwareDateTime(dump_only=True, metadata={
        "description": "Exclusive end; never after `generated_at`."})


class ReportOut(BillingGatedSchema):
    """A report (BILLING-5). ``view`` is ``billing`` (everyone's time, money)
    or ``own`` (your own tracked time, no money). ``projects`` lists the
    projects it covers. ``currency_totals`` holds one entry per currency, each
    rounded once from the exact sum of every priced slice, so the rows of a
    currency may add up to a few minor units more or less than its total
    (``rounding`` = ``half_even_per_row``). ``truncated`` is always false: a
    report that would not fit is refused (422 ``report_too_large``), never cut.

    Errors: 401 no verified person; 403 an agent (slug-less route), or a caller
    without billing asking for ``status`` or ``group_by=principal``; 404 the
    project is missing or you are not a human member of it (byte-identical to a
    missing project, for global admins and agents too); 422 a bad query (see
    ``ReportQuery``) or ``code: "report_too_large"`` (more than 20,000 source
    items, more than 10,000 rows, more than 20 projects, an escaped body over
    the response cap, or more than ~10 s of building); 429 the per-person report rate limit, with ``Retry-After``;
    503 the backend is unavailable."""
    range = fields.Nested(ReportRangeOut, dump_only=True)
    generated_at = fields.AwareDateTime(dump_only=True)
    view = fields.Str(dump_only=True)
    group_by = fields.Str(dump_only=True)
    include = fields.List(fields.Str(), dump_only=True)
    projects = fields.List(fields.Str(), dump_only=True)
    rows = fields.List(fields.Nested(ReportRowOut), dump_only=True)
    totals = fields.Nested(ReportTotalsOut, dump_only=True)
    currency_totals = money_field(fields.List(fields.Nested(ReportAmountOut), dump_only=True))
    rounding = fields.Str(dump_only=True)
    truncated = fields.Bool(dump_only=True)


# --------------------------------------------------------------------------- #
# TELEM-2: agent-run telemetry ingestion (contract "agent-run v1", DECISIONS.md
# TELEM-1). Every free string is a bounded pattern, so a run summary never
# carries shell-shaped text (the WAF, 5582e608). Unknown keys are a 422 at every
# level (marshmallow's default RAISE): a new field is a new contract version.
# --------------------------------------------------------------------------- #
from .storage import agent_runs as _AR  # noqa: E402

_RUN_MAX_COUNT = 10 ** 12
_RUN_UUID_MSG = "Must be a canonical lowercase UUID."


def _canonical_uuid(v):
    try:
        ok = isinstance(v, str) and str(_uuid_mod.UUID(v)) == v
    except (ValueError, AttributeError, TypeError):
        ok = False
    if not ok:
        raise ValidationError(_RUN_UUID_MSG)


def _count(**kw):
    return fields.Int(strict=True, validate=validate.Range(min=0, max=_RUN_MAX_COUNT), **kw)


_RUN_SLUG = validate.Regexp(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z",
                            error="Must be 1-64 of letters, digits, '.', '_' or '-'.")
_RUN_ID_TOKEN = validate.Regexp(r"\A[A-Za-z0-9_-]{1,64}\Z",
                                error="Must be 1-64 of letters, digits, '_' or '-'.")
#: ``<model>|<speed>|<tier>|<context>``: the price class TELEM-3 prices.
_PRICE_CLASS = validate.Regexp(
    r"\A[A-Za-z0-9._:@/-]{1,100}\|(normal|fast)\|[a-z0-9_-]{1,32}\|(base|long)\Z",
    error="Must be '<model>|<normal|fast>|<tier>|<base|long>'.")
_TOOL_NAME = validate.Regexp(r"\A[A-Za-z0-9_.:-]{1,64}\Z",
                             error="Must be 1-64 of letters, digits, '_', '.', ':' or '-'.")
_VERSION = validate.Regexp(r"\A[A-Za-z0-9.+_-]{1,32}\Z",
                           error="Must be 1-32 of letters, digits, '.', '+', '_' or '-'.")
_HEX64 = validate.Regexp(r"\A[0-9a-f]{64}\Z", error="Must be 64 lowercase hex digits.")
_RUN_EVENTS = ("started", "blocked", "unblocked", "completed", "released", "aborted")


def _run_ts(v):
    """A run timestamp must fall in 2000-2100: a year-9999 value with an
    offset passes AwareDateTime but overflows on conversion to UTC, which would
    be a 500 that a spool retries forever (reliability-reviewer)."""
    if not (2000 <= v.year <= 2100):
        raise ValidationError("Must be a timestamp between the years 2000 and 2100.")


def _ts(**kw):
    return fields.AwareDateTime(validate=_run_ts, **kw)


class AgentRunUsageIn(Schema):
    input = _count()
    output = _count()
    thinking = _count(metadata={"description": "A subset of output, not an addition to it."})
    cache_write_5m = _count()
    cache_write_1h = _count()
    cache_read = _count()
    web_search_requests = _count()
    web_fetch_requests = _count()
    api_calls = _count()


class AgentRunHumanIn(Schema):
    prompt_ids = fields.List(fields.Str(validate=_RUN_ID_TOKEN), validate=validate.Length(max=200),
                             metadata={"description": "Transcript promptId values of human "
                                       "prompts (ids, never text), at most 200."})
    correction_prompt_ids = fields.List(
        fields.Str(validate=_RUN_ID_TOKEN), validate=validate.Length(max=200),
        metadata={"description": "The prompt_ids marked by the explicit "
                  "/spec-keeper:correction (H-P2 b); a subset of prompt_ids."})
    prompt_count = _count()
    interrupts = _count()
    tool_denials = _count()

    @validates_schema
    def _subset(self, data, **kwargs):
        extra = set(data.get("correction_prompt_ids") or ()) - set(data.get("prompt_ids") or ())
        if extra:
            raise ValidationError("correction_prompt_ids must be a subset of prompt_ids.",
                                  "correction_prompt_ids")


class AgentRunGateIn(Schema):
    changes_requested = _count()
    approved = _count()
    blocked = _count()
    source = fields.Str(validate=validate.OneOf(["explicit", "heuristic"]))


class AgentRunErrorsIn(Schema):
    tool_errors = fields.Dict(keys=fields.Str(validate=_TOOL_NAME), values=_count(),
                              validate=validate.Length(max=64))
    api_errors = _count()
    refusals = _count()
    test_failures = _count()
    hook_errors = _count()
    spool_dropped = _count()
    gate_rounds = fields.Dict(keys=fields.Str(validate=_RUN_SLUG),
                              values=fields.Nested(AgentRunGateIn),
                              validate=validate.Length(max=16))


class AgentRunPromptIn(Schema):
    sha256 = fields.Str(validate=_HEX64)
    length = _count()
    redactions = _count()
    body_gz_b64 = fields.Str(
        validate=[validate.Length(max=24_576),
                  validate.Regexp(r"\A[A-Za-z0-9_-]+={0,2}\Z", error="Must be base64url.")],
        load_only=True,
        metadata={"description": "Opt-in prompt text, gzip then base64url. TELEM-2 checks "
                  "the alphabet and the 24,576-character cap, then DISCARDS it "
                  "undecoded (prompt_stored: false); storing it is CCPLUGIN-11's."})


class AgentRunProducerIn(Schema):
    name = fields.Str(validate=_RUN_SLUG)
    version = fields.Str(validate=_VERSION)
    cc_version = fields.Str(validate=_VERSION)


class AgentRunProducerCostIn(Schema):
    usd_micros = fields.Int(strict=True, validate=validate.Range(min=0, max=10 ** 15))
    source = fields.Str(validate=_RUN_SLUG)


class AgentRunEventIn(Schema):
    event = fields.Str(required=True, validate=validate.OneOf(_RUN_EVENTS))
    at = _ts(required=True)
    event_id = fields.Str(required=True, validate=_RUN_ID_TOKEN)


class AgentRunIn(Schema):
    """One agent-run v1 post: the run's CUMULATIVE totals so far plus a
    monotonic ``seq``. The server keeps the highest ``seq``; an equal or lower
    one is a 200 ``applied: false`` (a safe retry)."""
    contract = fields.Str(required=True, validate=validate.OneOf([_AR.CONTRACT]))
    run_id = fields.Str(required=True, validate=_canonical_uuid, metadata={
        "description": "Canonical lowercase UUID, deterministic per (session, context, "
                       "task binding, ordinal): uuid5 of '<session_id>|<context_id>|"
                       "<task_public_id>|<n>'."})
    seq = fields.Int(required=True, strict=True, validate=validate.Range(min=0, max=2 ** 53 - 1))
    task_id = fields.Str(allow_none=True, validate=_canonical_uuid, metadata={
        "description": "The FULL task public_id (an 8-character prefix is a 422) or null. "
                       "Fixed at the first write."})
    parent_run_id = fields.Str(allow_none=True, validate=_canonical_uuid)
    chain_run_id = fields.Str(allow_none=True, validate=_canonical_uuid)
    chain_step = fields.Str(allow_none=True, validate=_RUN_SLUG)
    agent_label = fields.Str(allow_none=True, validate=_RUN_SLUG)
    binding_source = fields.Str(allow_none=True, validate=validate.OneOf(["cli", "explicit"]))
    producer = fields.Nested(AgentRunProducerIn, allow_none=True)
    session_ref = fields.Str(allow_none=True, validate=_HEX64,
                             metadata={"description": "sha256 of the session id (never the id)."})
    status = fields.Str(required=True, validate=validate.OneOf(list(_AR.STATUSES)))
    events = fields.List(fields.Nested(AgentRunEventIn), validate=validate.Length(max=64))
    started_at = _ts(required=True)
    ended_at = _ts(allow_none=True)
    last_activity_at = _ts(allow_none=True)
    wall_seconds = _count(allow_none=True)
    active_seconds = _count(allow_none=True)
    human_wait_seconds = _count(allow_none=True)
    usage = fields.Dict(keys=fields.Str(validate=_PRICE_CLASS),
                        values=fields.Nested(AgentRunUsageIn),
                        validate=validate.Length(max=32), metadata={
                            "description": "Token counts keyed by price class "
                                           "'<model>|<speed>|<tier>|<context>'; 'long' "
                                           "context = a request whose input, cache read and "
                                           "cache write tokens sum above 200,000."})
    human = fields.Nested(AgentRunHumanIn, allow_none=True)
    errors = fields.Nested(AgentRunErrorsIn, allow_none=True)
    prompt = fields.Nested(AgentRunPromptIn, allow_none=True)
    producer_cost = fields.Nested(AgentRunProducerCostIn, allow_none=True, metadata={
        "description": "Informational only (O-T3); never drives billing."})
    shared_prompts = fields.Bool(allow_none=True)

    @validates_schema
    def _coherent(self, data, **kwargs):
        status = data.get("status")
        events = [e["event"] for e in data.get("events") or ()]
        terminal_events = [e for e in events if e in _AR.TERMINAL_STATUSES]
        if status in _AR.TERMINAL_STATUSES:
            if data.get("ended_at") is None:
                raise ValidationError("A terminal post must carry ended_at.", "ended_at")
            if terminal_events and terminal_events[-1] != status:
                raise ValidationError("The last terminal event must equal the status.", "events")
        elif terminal_events:
            raise ValidationError("An open post may not carry a terminal event.", "events")


class AgentRunBatchIn(Schema):
    runs = fields.List(fields.Dict(), required=True,
                       validate=validate.Length(min=1, max=_AR.MAX_BATCH_RUNS), metadata={
                           "description": "1-25 AgentRunIn bodies, each validated and written "
                                          "independently, in order."})


class AgentRunWriteOut(Schema):
    """What a post returns: the STORED seq and status after it. Never tokens,
    never money."""
    run_id = fields.Str()
    seq = fields.Int()
    status = fields.Str()
    applied = fields.Bool(metadata={"description": "False: an equal or lower seq changed nothing."})
    prompt_stored = fields.Bool()


class AgentRunBatchResultOut(Schema):
    index = fields.Int()
    run_id = fields.Str(allow_none=True)
    status_code = fields.Int(metadata={"description": "The code this run would get posted alone."})
    seq = fields.Int()
    status = fields.Str()
    applied = fields.Bool()
    prompt_stored = fields.Bool()
    code = fields.Str(metadata={"description": "On an error: not_found, run_frozen, invalid, "
                                "too_large, backend_unavailable, not_attempted or deadline."})
    message = fields.Str()
    errors = fields.Dict()


class AgentRunBatchOut(Schema):
    results = fields.List(fields.Nested(AgentRunBatchResultOut))


# --------------------------------------------------------------------------- #
# CCPLUGIN-12/13: agent-run READS (H-P3; CC_PLUGIN_DEEPDIVE.md §7.4). Readers are
# human project members (``helpers.require_run_reader``). Durations, counts,
# models and errors go to every reader; tokens, cost, producer cost, the prompt
# hash/length, human-wait time and the run owner are ``money_field``s: ABSENT,
# not null, without billing on the URL's project. Never prompt ids or text.
# --------------------------------------------------------------------------- #
from .telemetry import MAX_RUNS_READ as _TM_MAX_RUNS  # noqa: E402

_RUN_MODEL = validate.Regexp(r"\A[A-Za-z0-9._:@/-]{1,100}\Z",
                             error="Must be a model id (the part of a price class before '|').")


class _RunRangeQuery(Schema):
    start = _ts(data_key="from", metadata={
        "description": "Runs that STARTED at or after this instant (ISO 8601 with an offset)."})
    end = _ts(data_key="to", metadata={
        "description": "Runs that started BEFORE this instant."})

    @validates_schema
    def _ordered(self, data, **kwargs):
        if data.get("start") and data.get("end") and data["start"] >= data["end"]:
            raise ValidationError("'from' must be before 'to'.", "from")


class _RunFilterQuery(_RunRangeQuery):
    """The run filters the list and the summary share (ff17a4e8)."""
    task = fields.Str(validate=_canonical_uuid, metadata={
        "description": "Only the runs bound to this task (its FULL public_id)."})
    epic = fields.Str(validate=validate.Regexp(r"\A[^\x00-\x1f\x7f]{1,200}\Z",
                                               error="Must be 1-200 characters, no control "
                                                     "characters."), metadata={
        "description": "Only the runs whose task is in this epic NOW (its key)."})
    agent = fields.Str(validate=_RUN_SLUG, metadata={"description": "Only this agent_label."})
    model = fields.Str(validate=_RUN_MODEL, metadata={
        "description": "Only runs that used this model id."})


class AgentRunQuery(_RunFilterQuery):
    limit = fields.Int(load_default=50, validate=validate.Range(min=1, max=200))
    # telemetry.MAX_RUNS_READ: a deeper offset could only ever be the 422.
    offset = fields.Int(load_default=0, validate=validate.Range(min=0, max=_TM_MAX_RUNS), metadata={
        "description": "At most 5,000: only the newest 5,000 runs of a query can be paged; "
                       "narrow from/to for older ones."})


class AgentRunSummaryQuery(_RunFilterQuery):
    group_by = fields.Str(required=True, validate=validate.OneOf(
        ["task", "epic", "agent", "model", "day"]), metadata={
        "description": "task | epic (the task's epic now) | agent (agent_label) | model | "
                       "day (UTC date of started_at)."})


class AgentRunHumanOut(Schema):
    prompt_count = fields.Int(dump_only=True, allow_none=True, metadata={
        "description": "Human prompts while this run was open (during the task, not "
                       "necessarily about it)."})
    marked_corrections = fields.Int(dump_only=True, metadata={
        "description": "Prompts marked with /spec-keeper:correction."})
    interrupts = fields.Int(dump_only=True, allow_none=True)
    tool_denials = fields.Int(dump_only=True, allow_none=True)


class AgentRunCostOut(BillingGatedSchema):
    """Only ever nested under a money-marked ``cost``; marked again here so the
    strip also acts if it is ever nested elsewhere."""
    costs = money_field(fields.Dict(keys=fields.Str(), values=fields.Int(), dump_only=True, metadata={
        "description": "Integer minor units per ISO 4217 currency, priced at the run's "
                       "started_at from the model price table; currencies never mix."}))
    unpriced = money_field(fields.List(fields.Str(), dump_only=True, metadata={
        "description": "Price classes with no price in force: NOT priced at 0."}))


class AgentRunGateOut(Schema):
    changes_requested = fields.Int(dump_only=True)
    approved = fields.Int(dump_only=True)
    blocked = fields.Int(dump_only=True)
    source = fields.Str(dump_only=True)


class AgentRunErrorsOut(Schema):
    """Counts and codes only; declared keys only (a key added to the stored
    record later is never published by accident; security P2-2)."""
    tool_errors = fields.Dict(keys=fields.Str(), values=fields.Int(), dump_only=True)
    api_errors = fields.Int(dump_only=True)
    refusals = fields.Int(dump_only=True)
    test_failures = fields.Int(dump_only=True)
    hook_errors = fields.Int(dump_only=True)
    spool_dropped = fields.Int(dump_only=True)
    gate_rounds = fields.Dict(keys=fields.Str(), values=fields.Nested(AgentRunGateOut),
                              dump_only=True)


class AgentRunEventOut(Schema):
    event = fields.Str(dump_only=True)
    at = fields.Str(dump_only=True)
    event_id = fields.Str(dump_only=True)


class AgentRunProducerOut(Schema):
    name = fields.Str(dump_only=True)
    version = fields.Str(dump_only=True)
    cc_version = fields.Str(dump_only=True)


class AgentRunOut(BillingGatedSchema):
    """One run as a reader sees it. Money-marked keys need billing."""
    run_id = fields.Str(dump_only=True)
    task_id = fields.Str(dump_only=True, allow_none=True)
    task_missing = fields.Bool(dump_only=True, metadata={
        "description": "The task did not exist when the run was first written: never billable."})
    parent_run_id = fields.Str(dump_only=True, allow_none=True)
    parent_missing = fields.Bool(dump_only=True)
    chain_run_id = fields.Str(dump_only=True, allow_none=True)
    chain_step = fields.Str(dump_only=True, allow_none=True)
    agent_label = fields.Str(dump_only=True, allow_none=True, metadata={
        "description": "Asserted by the producer, not verified (one principal per session)."})
    binding_source = fields.Str(dump_only=True, allow_none=True)
    status = fields.Str(dump_only=True)
    source = fields.Str(dump_only=True, metadata={"description": "producer | reaped"})
    seq = fields.Int(dump_only=True)
    started_at = fields.DateTime(dump_only=True)
    ended_at = fields.DateTime(dump_only=True, allow_none=True)
    last_activity_at = fields.DateTime(dump_only=True, allow_none=True)
    wall_seconds = fields.Int(dump_only=True, allow_none=True)
    active_seconds = fields.Int(dump_only=True, allow_none=True)
    shared_prompts = fields.Bool(dump_only=True, allow_none=True)
    models = fields.List(fields.Str(), dump_only=True)
    human = fields.Nested(AgentRunHumanOut, dump_only=True, allow_none=True)
    errors = fields.Nested(AgentRunErrorsOut, dump_only=True, allow_none=True, metadata={
        "description": "Counts and codes only."})
    agent_sub = money_field(fields.Str(dump_only=True, metadata={
        "description": "The verified principal that wrote the run. Billing only."}))
    human_wait_seconds = money_field(fields.Int(dump_only=True, allow_none=True, metadata={
        "description": "Time the run waited on a person. Billing only."}))
    usage = money_field(fields.Dict(dump_only=True, metadata={
        "description": "Token counts per price class. Billing only."}))
    producer_cost = money_field(fields.Dict(dump_only=True, allow_none=True, metadata={
        "description": "The producer's own estimate (informational, never billing). Billing only."}))
    prompt = money_field(fields.Dict(dump_only=True, allow_none=True, metadata={
        "description": "The prompt's sha256, length and redaction count. Billing only."}))
    cost = money_field(fields.Nested(AgentRunCostOut, dump_only=True, metadata={
        "description": "Server-priced cost. Billing only."}))


class AgentRunDetailOut(AgentRunOut):
    events = fields.List(fields.Nested(AgentRunEventOut), dump_only=True)
    producer = fields.Nested(AgentRunProducerOut, dump_only=True, allow_none=True)


class AgentRunAckOut(Schema):
    """O-T4: the producer's read-back of its OWN run. Never tokens or money."""
    run_id = fields.Str(dump_only=True)
    seq = fields.Int(dump_only=True)
    status = fields.Str(dump_only=True)


class AgentRunSummaryRowOut(BillingGatedSchema):
    key = fields.Str(dump_only=True, allow_none=True, metadata={
        "description": "The group value; null is the unattributed row (no task, no epic, "
                       "no agent_label, or no usage). Absent on totals."})
    runs = fields.Int(dump_only=True)
    wall_seconds = fields.Int(dump_only=True)
    active_seconds = fields.Int(dump_only=True)
    human_prompts = fields.Int(dump_only=True, metadata={
        "description": "DISTINCT human prompt ids (human corrections, H-P2), so parallel "
                       "runs never count one prompt twice."})
    marked_corrections = fields.Int(dump_only=True)
    interrupts = fields.Int(dump_only=True)
    tool_denials = fields.Int(dump_only=True)
    errors = fields.Dict(keys=fields.Str(), values=fields.Int(), dump_only=True)
    models = fields.List(fields.Str(), dump_only=True)
    human_wait_seconds = money_field(fields.Int(dump_only=True))
    tokens = money_field(fields.Dict(dump_only=True, metadata={
        "description": "Summed counts per model. Billing only."}))
    cost = money_field(fields.Nested(AgentRunCostOut, dump_only=True))


class AgentRunSummaryOut(Schema):
    group_by = fields.Str(dump_only=True)
    start = fields.DateTime(dump_only=True, allow_none=True, data_key="from")
    end = fields.DateTime(dump_only=True, allow_none=True, data_key="to")
    runs_read = fields.Int(dump_only=True)
    rows = fields.List(fields.Nested(AgentRunSummaryRowOut), dump_only=True)
    totals = fields.Nested(AgentRunSummaryRowOut, dump_only=True)


# --------------------------------------------------------------------------- #
# TELEM-3: model prices (global, insert-only, effective-dated). Billing-gated
# read only; written by the operator CLI. Amounts are money: absent, not null,
# for a caller without billing on the URL's project.
# --------------------------------------------------------------------------- #
class ModelPriceQuery(Schema):
    price_class = fields.Str(validate=_PRICE_CLASS, metadata={
        "description": "Only this price class '<model>|<speed>|<tier>|<context>'."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0))


class ModelPriceOut(BillingGatedSchema):
    """One insert-only, effective-dated model price. The price of a class at T is
    the newest ``effective_from <= T`` (ties: newest ``created_at``, then
    ``public_id``). A run is priced at its fixed ``started_at``; a class with no
    price is unpriced, never 0."""
    public_id = fields.Str(dump_only=True)
    price_class = fields.Str(dump_only=True, metadata={
        "description": "'<model>|<normal|fast>|<tier>|<base|long>', as in agent-run usage."})
    currency = money_field(fields.Str(dump_only=True, metadata={"description": "ISO 4217."}))
    effective_from = fields.DateTime(dump_only=True)
    per_mtok_minor = money_field(fields.Dict(dump_only=True, metadata={
        "description": "Integer minor units per million tokens, keyed input, output, "
                       "cache_write_5m, cache_write_1h, cache_read."}))
    per_request_minor = money_field(fields.Dict(dump_only=True, metadata={
        "description": "Integer minor units per request, keyed web_search, web_fetch."}))
    created_by = fields.Str(dump_only=True, metadata={"description": "The operator who added it."})
    created_at = fields.DateTime(dump_only=True)


#: Mirrors ``app.storage.model_prices`` (TOKEN_KEYS, REQUEST_KEYS, MAX_PRICE_MINOR,
#: MAX_BATCH); ``tests/test_model_prices_post.py`` pins that they agree.
_PRICE_TOKEN_KEYS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")
_PRICE_REQUEST_KEYS = ("web_search", "web_fetch")
_MAX_PRICE_MINOR = 10 ** 9
MODEL_PRICES_MAX_BATCH = 25


def _price_amounts(keys, unit):
    return fields.Dict(
        keys=fields.Str(validate=validate.OneOf(keys)),
        values=fields.Int(strict=True, validate=validate.Range(min=0, max=_MAX_PRICE_MINOR)),
        metadata={"description": f"Integer minor units of `currency` {unit}, keyed "
                                 + ", ".join(keys) + "."})


class ModelPriceIn(Schema):
    """One new model price row (task 7e71f6fa): the row ``flask model-prices-add``
    takes. At least one amount is required. Input only: ``x-money`` marks the
    RESPONSE fields (``ModelPriceOut``), where the per-caller strip acts; a
    marker on a loadable field would strip nothing (tests/test_money_isolation.py
    refuses it). The route itself is billing-gated."""
    price_class = fields.Str(required=True, validate=_PRICE_CLASS, metadata={
        "description": "'<model>|<normal|fast>|<tier>|<base|long>', as in agent-run usage."})
    currency = fields.Str(required=True, validate=validate.Regexp(r"^[A-Z]{3}$"),
                          metadata={"description": "ISO 4217."})
    effective_from = fields.AwareDateTime(metadata={
        "description": "When the price takes effect (an offset is required). Default: now. "
                       "An earlier value is a back-dated correction; nothing is ever updated."})
    per_mtok_minor = _price_amounts(_PRICE_TOKEN_KEYS, "per million tokens")
    per_request_minor = _price_amounts(_PRICE_REQUEST_KEYS, "per request")


class ModelPriceBatchIn(Schema):
    """``POST /projects/{slug}/model-prices`` (task 7e71f6fa): 1-25 rows, validated
    together before any is written, then written with their audit entries in one
    all-or-nothing transaction."""
    prices = fields.List(fields.Nested(ModelPriceIn), required=True,
                         validate=validate.Length(min=1, max=MODEL_PRICES_MAX_BATCH),
                         metadata={"description": "The rows to add, 1-25."})


class ModelPriceBatchOut(Schema):
    """The rows a ``POST /projects/{slug}/model-prices`` added, in input order."""
    prices = fields.List(fields.Nested(ModelPriceOut), dump_only=True)


# --------------------------------------------------------------------------- #
# PORTAL-2: the client portal (``/api/v1/portal``, app/blueprints/portal.py).
# Every response schema is a client ALLOW-LIST; the task, epic, note, relation
# and status-history ones are the ACCESS-7 / 21c38083 / STATUSLOG-9 schemas
# above. Input schemas keep marshmallow's default ``unknown=RAISE``.
# --------------------------------------------------------------------------- #
class ClientProjectOut(Schema):
    """A project as a client sees it. An explicit ALLOW-LIST, deliberately NOT
    derived from ``ProjectOut``: never ``public_id``, ``default_branch``, the
    client override or the timestamps."""
    slug = fields.Str(dump_only=True)
    name = fields.Str(dump_only=True)
    description = fields.Str(allow_none=True, dump_only=True)


#: Largest ``offset`` a portal list accepts (security round 2 P3: an unbounded
#: offset overflowed a Postgres bigint / a DynamoDB Limit).
PORTAL_MAX_OFFSET = 100_000


class PortalTaskQuery(Schema):
    """The portal board's filters. ``owner``, ``priority`` and ``tag`` name
    fields a client is never shown: sending one is a 422 (``Unknown field.``)
    whatever its value. There is no ``client`` filter: the portal always shows
    the caller's own client's work. Other unknown parameters are ignored."""
    class Meta:
        unknown = EXCLUDE

    status = fields.Str(validate=validate.OneOf(STATUS_VALUES))
    epic = fields.Str(metadata={"description": "Epic key (one the client can see; "
                                               "any other is the missing-epic 404)."})
    q = fields.Str(metadata={"description": "Free-text match on title/description."})
    limit = fields.Int(load_default=200, validate=validate.Range(min=1, max=1000))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0, max=PORTAL_MAX_OFFSET))


class PortalStatusHistoryQuery(StatusHistoryQuery):
    """The portal's status-history query: the staff one with the portal
    ``offset`` cap (architecture round 3 F1: one offset contract on every
    portal list)."""
    offset = fields.Int(load_default=0, validate=validate.Range(min=0, max=PORTAL_MAX_OFFSET))


class PortalCommentIn(Schema):
    """A client comment. ``body`` only: it is always client-visible and its
    author is the verified caller, never anything the request says."""
    body = fields.Str(required=True, validate=validate.Length(min=1, max=MAX_TEXT_LEN),
                      metadata={"description": "The comment text."})


#: H11: what a client may decide on a task (the storage rule's own tuple).
from .storage.clients import APPROVAL_COMMENT_MAX as _APPROVAL_COMMENT_MAX  # noqa: E402
from .storage.clients import APPROVAL_DECISIONS as PORTAL_APPROVAL_DECISIONS  # noqa: E402


class PortalApprovalIn(Schema):
    decision = fields.Str(required=True, validate=validate.OneOf(PORTAL_APPROVAL_DECISIONS),
                          metadata={"description": "approve or request_changes."})
    # One cap with storage (``clients.APPROVAL_COMMENT_MAX``), so the OpenAPI
    # maxLength is the real limit (architecture N3, reliability P3-4).
    comment = fields.Str(allow_none=True, load_default=None,
                         validate=validate.Length(max=_APPROVAL_COMMENT_MAX), metadata={
                             "description": "Optional reason. Kept with the approval for "
                                            "the studio; it is not posted as a comment."})


class PortalApprovalQuery(Schema):
    limit = fields.Int(load_default=50, validate=validate.Range(min=1, max=200))
    offset = fields.Int(load_default=0, validate=validate.Range(min=0, max=PORTAL_MAX_OFFSET))


class PortalApprovalOut(Schema):
    """One sign-off as recorded (H11: no task status changes)."""
    id = fields.Str(dump_only=True, metadata={"description": "The sign-off's public id."})
    task_id = fields.Str(dump_only=True, metadata={"description": "The task's public id."})
    decision = fields.Str(dump_only=True)
    comment = fields.Str(allow_none=True, dump_only=True)
    created_at = fields.DateTime(dump_only=True)
    from_you = fields.Bool(dump_only=True, metadata={
        "description": "True when you made it; false for another user of your client. "
                       "Never who that user is."})


class PortalRelationOut(ClientRelationOut):
    """A portal relation row: the client allow-list plus the other task's
    ``title``. Only edges whose other end your client can see are listed."""
    title = fields.Str(dump_only=True, metadata={"description": "The OTHER task's title."})


# --------------------------------------------------------------------------- #
# PORTAL-3: the client billing summary (H3) and the manager opt-in setter.
# Every money/time field below is a CLIENT field shown only when a manager opted
# that client in ON THAT PROJECT (the attachment's ``portal_settings``, task
# 18b3aaaf): a client never holds billing, so
# these are NOT ``money_field``s (which strip for non-billing callers); they are
# on the tripwire allow-list in tests/test_money_isolation.py with this reason.
# --------------------------------------------------------------------------- #
#: PORTAL-3: the default portal billing window (reliability F2: a cheaper
#: read on every page view than the full 366 days).
PORTAL_BILLING_DEFAULT_DAYS = 90


def _report_year(v) -> None:
    from .storage.report import MAX_YEAR, MIN_YEAR
    if not MIN_YEAR <= v.year <= MAX_YEAR:
        raise ValidationError(f"Dates must fall in the years {MIN_YEAR} to {MAX_YEAR}.")


class PortalBillingQuery(Schema):
    """``from``/``to`` are UTC calendar dates in 2000-2999, ``to`` inclusive,
    at most ``REPORT_MAX_DAYS`` apart AFTER the defaults are applied: ``to``
    defaults to today, ``from`` to ``PORTAL_BILLING_DEFAULT_DAYS`` - 1 days
    before ``to``. The filled-in range is put back on the loaded data
    (``from_``/``to`` always present)."""
    from_ = fields.Date(data_key="from", validate=_report_year,
                        metadata={"description": "First day (UTC)."})
    to = fields.Date(validate=_report_year, metadata={
        "description": "Last day (UTC), inclusive. Default today."})

    @post_load
    def _fill_and_check(self, data, **_kw):
        from datetime import datetime as _dt, timezone as _tz
        to = data.get("to") or _dt.now(_tz.utc).date()
        frm = data.get("from_") or (to - timedelta(days=PORTAL_BILLING_DEFAULT_DAYS - 1))
        if to < frm:
            raise ValidationError("to must not be before from.", "to")
        if (to - frm).days + 1 > REPORT_MAX_DAYS:
            raise ValidationError(f"The range may span at most {REPORT_MAX_DAYS} days.", "to")
        return {"from_": frm, "to": to}


class PortalBillingTotalsOut(Schema):
    hours = fields.Float(dump_only=True, metadata={
        "description": "Hours with two decimals: the sum of the task rows. Kept for "
                       "compatibility; prefer hours_hundredths."})
    hours_hundredths = fields.Int(dump_only=True, metadata={
        "description": "The same hours as an exact integer number of hundredths of an hour "
                       "(hours = hours_hundredths / 100); on a total or epic row, the integer "
                       "sum of the task rows. Use this rather than re-summing or formatting "
                       "the float."})
    fully_priced = fields.Bool(allow_none=True, dump_only=True, metadata={
        "description": "False when some of these hours have no rate your studio set, so "
                       "amount_minor covers only the rest; null unless amounts are enabled."})
    amount_minor = fields.Int(allow_none=True, dump_only=True, metadata={
        "description": "Integer minor units of `currency` (the sum of the task rows); "
                       "null unless amounts are enabled. Negative for a credit."})


class PortalBillingEpicOut(PortalBillingTotalsOut):
    epic_key = fields.Str(allow_none=True, dump_only=True, metadata={
        "description": "The epic, or null for your tasks in no epic you can see."})
    title = fields.Str(allow_none=True, dump_only=True)


class PortalBillingTaskOut(PortalBillingTotalsOut):
    public_id = fields.Str(dump_only=True)
    title = fields.Str(dump_only=True)
    epic_key = fields.Str(allow_none=True, dump_only=True)


class PortalBillingOut(Schema):
    """Your client's time (and money) on this project, as your studio chose to
    share it. Not shared: ``hours_enabled`` false and everything else empty,
    identical for every project. Hours are your tasks' closed, booked time since
    each task became yours; never rates, never per-person time. Rows are rounded
    once each (hours to hundredths, money half-even to minor units) and every
    epic row and total is the sum of its task rows, so it always adds up (the
    studio's own reports round totals from exact sums and may differ by a few
    minor units)."""
    hours_enabled = fields.Bool(dump_only=True)
    amounts_enabled = fields.Bool(dump_only=True)
    currency = fields.Str(allow_none=True, dump_only=True, metadata={
        "description": "ISO 4217 code; null unless amounts are enabled."})
    currency_exponent = fields.Int(allow_none=True, dump_only=True, metadata={
        "description": "Digits after the decimal point of the currency's minor unit "
                       "(2 for EUR/GBP, 0 for JPY); amount = amount_minor / 10**exponent."})
    from_ = fields.Date(data_key="from", dump_only=True)
    to = fields.Date(dump_only=True)
    totals = fields.Nested(PortalBillingTotalsOut, allow_none=True, dump_only=True)
    epics = fields.List(fields.Nested(PortalBillingEpicOut), dump_only=True)
    tasks = fields.List(fields.Nested(PortalBillingTaskOut), dump_only=True)


class ClientPortalSettingsIn(Schema):
    """The manager opt-in (H3), for ONE (client, project) pair. Both default
    false; ``show_amounts`` needs ``show_hours``."""
    # Strict booleans (security P3): JSON true/false only, never "yes"/"1".
    show_hours = fields.Bool(required=True, truthy={True}, falsy={False})
    show_amounts = fields.Bool(load_default=False, truthy={True}, falsy={False})

    @validates_schema
    def _amounts_need_hours(self, data, **_kw):
        if data.get("show_amounts") and not data.get("show_hours"):
            raise ValidationError("show_amounts requires show_hours.", "show_amounts")

