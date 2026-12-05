"""Tasks: CRUD plus the concurrency-critical claim/complete/reserve flows.

Blueprints are now thin: they validate/deserialize (Marshmallow), enforce auth
and parse HTTP-level concerns (If-Match, Idempotency-Key), then delegate every
data operation to ``current_app.storage`` (the storage abstraction, SLS-2).
The atomic guarantees live in the adapter, unchanged.
"""
from __future__ import annotations

import dataclasses
from datetime import datetime

from flask import Response, current_app, jsonify
from flask.views import MethodView
from flask_smorest import Blueprint, abort

from ..helpers import (
    caller_has_project_billing,
    caller_may_override_task_owner,
    current_identity,
    etag_headers,
    expected_version_from_request,
    list_page_response,
    client_change_allowed,
    require_client_note_writer,
    require_project_perm,
)
from ..scoped_reads import scoped_reads
from ..storage.sprint_close import SprintUnprocessable
from .. import sprint_policy
from ..idempotency import idempotency_key_from_request, withhold_money
from ..jira_sync import sync_task_completed, sync_task_created
from ..schemas import (
    ClaimNextIn,
    ClientNoteOut,
    ClientRelationOut,
    ClientTaskListOut,
    ClientTaskOut,
    CommitIn,
    CompleteIn,
    MessageOut,
    NoteIn,
    NoteOut,
    RelationIn,
    RelationOut,
    ReleaseIn,
    SprintHistoryOut,
    SprintHistoryQuery,
    StatusHistoryQuery,
    StatusIn,
    StatusIntervalClientOut,
    StatusIntervalOut,
    TaskClaimConflictOut,
    TaskClaimIn,
    TaskIn,
    TaskListOut,
    TaskOut,
    TaskPatch,
    TaskQuery,
    TaskRenewIn,
)

blp = Blueprint(
    "tasks", __name__, url_prefix="/api/v1/projects/<slug>/tasks",
    description="The task backlog. Atomically claim, complete and assign tasks.",
)

#: OpenAPI declaration for the list-truncation headers (app.helpers.
#: list_page_response). ``X-Total-Count`` is emitted here because
#: ``list_tasks_page`` computes it on both backends; the events list (below)
#: deliberately omits it — see app/blueprints/log.py.
_LIST_TRUNCATION_HEADERS = {
    "X-Has-More": {
        "description": (
            '"true" when the page was truncated (more rows exist beyond it, '
            "whether by limit or the LIST_MAX_BYTES byte budget)."
        ),
        "schema": {"type": "string", "enum": ["true", "false"]},
    },
    "X-Total-Count": {
        "description": (
            "Count matching the filter, ignoring limit/offset. Taken from a "
            "recent snapshot and NOT guaranteed atomic with the page — "
            "advisory, for progress/UI only. A page may be SHORTER than "
            "`limit` (response byte budget), so never compute the next "
            "offset from `limit` or from this count: follow `Link`, or use "
            "`offset + len(page)`. `X-Has-More` is the exact loop terminator."
        ),
        "schema": {"type": "integer"},
    },
    "Link": {
        "description": (
            'RFC 8288 next-page link, relative URI-reference (rel="next"). '
            'Present only when X-Has-More is "true".'
        ),
        "schema": {"type": "string"},
    },
}

#: Hot Lambda path (every GET/POST .../tasks) — instantiate the (many=True)
#: schema once at import time rather than once per request. The bare
#: ``TaskOut`` used by single-item responses is still resolved per-decorator
#: by flask-smorest, unaffected. ``TaskListOut``, not ``TaskOut``: list rows
#: omit ``notes``/``commits`` (see the schema docstring); this MUST match the
#: ``@blp.response`` schema on ``TasksCollection.get`` below or the OpenAPI
#: doc (driven by the decorator) would lie about what's actually serialized.
_TASK_LIST_OUT_MANY = TaskListOut(many=True)
#: ACCESS-7: the client allow-lists. A client-role caller (one with a
#: ``client_read_scope``) is serialized with these instead of the route's
#: staff schema. The OpenAPI document describes the staff shape only.
_CLIENT_TASK_LIST_OUT_MANY = ClientTaskListOut(many=True)
_CLIENT_TASK_OUT = ClientTaskOut()
_CLIENT_NOTES_OUT = ClientNoteOut(many=True)
_CLIENT_RELATIONS_OUT = ClientRelationOut(many=True)  # 21c38083


#: SPRINT-14 (§7.2): the OpenAPI text of the enforced-policy refusals.
_SPRINT_REQUIRED = (
    "Validation error (integer `code` 422), or SPRINT-14 `code: sprint_required` "
    "(a STRING code, with `field: sprint`): the project's effective `sprint_policy` "
    "is `enforced` and this write would leave an open task or epic in no open sprint "
    "(none sent, `sprint: null`, or kept in a closed/cancelled sprint). Nothing was "
    "written. Add a sprint (a planned or active sprint key, or `backlog`) and retry once.")
_SPRINT_POLICY_UNAVAILABLE = (
    "The backend is unavailable, including (SPRINT-14) when an `enforced` sprint-policy "
    "check could not read what it needs (e.g. an epic's open state). Nothing was "
    "written; safe to retry.")


@blp.route("")
class TasksCollection(MethodView):
    @blp.arguments(TaskQuery, location="query")
    @blp.response(200, TaskListOut(many=True), headers=_LIST_TRUNCATION_HEADERS)
    def get(self, args, slug):
        """List/filter tasks. Filter by ``owner`` to see one agent's specs.

        Truncation is signalled via headers, never an envelope: ``X-Has-More``,
        ``X-Total-Count`` (advisory, see the header description), and — when
        truncated — a ``Link: rel="next"`` header carrying the next page's
        query string. Never loop on ``limit``/``X-Total-Count``: follow
        ``Link``, or compute the next offset as ``offset + len(page)``.

        List rows OMIT ``notes`` and ``commits`` (see ``TaskListOut``); fetch
        ``GET /api/v1/projects/{slug}/tasks/{ident}`` for a task's full notes
        and commits.

        A client-role caller (ACCESS-6) sees only tasks whose effective client
        is its own, filtered before pagination; ``client`` narrows within that
        and never widens it."""
        reads = scoped_reads(slug)  # 257ba424: the gate + the scope, together
        # Over-fetch by one so has_more is derived from whether the extra row
        # came back, never a second count/scan. A NEW dict — args is not
        # mutated in place (list_page_response below re-reads its own limit).
        over_fetch = dict(args)
        over_fetch["limit"] = args["limit"] + 1
        page = reads.list_tasks_page(over_fetch)
        schema = _CLIENT_TASK_LIST_OUT_MANY if reads.is_client else _TASK_LIST_OUT_MANY
        return list_page_response(schema, page.items, args, total=page.total)

    @blp.arguments(TaskIn)
    @blp.response(201, TaskOut)
    @blp.alt_response(422, description=_SPRINT_REQUIRED + (
        " Also 422 when the Idempotency-Key header exceeds 255 bytes."))
    @blp.alt_response(503, description=_SPRINT_POLICY_UNAVAILABLE)
    def post(self, data, slug):
        """Create a task.

        ``Idempotency-Key`` (optional, at most 255 bytes else 422): a re-send
        with the same key, from the same caller, replays the ORIGINAL 201 body
        verbatim, with no second task, no Jira sync and no advisories. The body
        is not compared: the same key with a different body replays the first
        (use a fresh key for a different task). The replayed body is the task
        as created (Jira fields and later changes are not reflected: GET it).
        The replay is checked before the sprint-policy 422 too, so a re-send
        replays even if the policy became ``enforced`` meanwhile. 401 when the
        caller's verified identity has no ``sub`` (a key needs a caller scope).
        No key: unchanged."""
        require_project_perm(slug, "write")
        idempotency_key = idempotency_key_from_request()  # 422 before any write
        principal = None
        if idempotency_key:
            ident = current_identity()
            if ident is not None:
                # Verified claims without a ``sub`` must never share the ""
                # scope: refuse rather than replay across callers.
                principal = ident.get("sub")
                if not principal:
                    abort(401, message="Verified identity has no subject; "
                                       "cannot scope an Idempotency-Key.")
        # SPRINT-14: under ``enforced``, refused (422) before anything is written.
        try:
            project = sprint_policy.enforce_task_create(slug, data)
        except SprintUnprocessable as exc:
            # 6183a460: a re-send of a create that committed before the policy
            # became ``enforced`` replays instead of 422 (only on this path).
            if exc.code == sprint_policy.REQUIRED and idempotency_key:
                replay = current_app.storage.lookup_task_create_replay(
                    slug, idempotency_key, principal)
                if replay is not None:
                    return jsonify(replay.replay_body), replay.replay_status
            raise
        # 6f8752fc: an explicit client_id, or an epic whose effective client is
        # not the project's, needs billing; storage decides from one snapshot.
        outcome = current_app.storage.create_task_idempotent(
            slug, data, client_change_allowed=client_change_allowed(
                slug, data, ("client_id", "epic_key")),
            idempotency_key=idempotency_key,
            idempotency_principal=principal,
            serialize=withhold_money(lambda t: TaskOut().dump(t)))
        if outcome.replay_body is not None:
            # 6183a460: no Jira sync, no sprint advisories for a replay.
            return jsonify(outcome.replay_body), outcome.replay_status
        task = outcome.result
        # Best-effort Jira auto-sync (never raises). No-op — and NO outbound Jira
        # call — when the project has no/disabled Jira config (a single cheap
        # get_jira_config singleton read). It returns the create's DTO with any
        # jira_issue_key / jira_sync_error it recorded (record_jira_sync does
        # not bump version, so the ETag is unchanged). 1eb7386d: NO re-read
        # after the commit — on DynamoDB that read is eventually consistent and
        # can miss the write or fail, turning a committed create into a 404/503.
        task = sync_task_created(slug, task)
        # SPRINT-12: after the commit, from what was written (§7.3).
        sprint_policy.check_task(slug, task, project=project)
        return task


@blp.route("/claim-next")
class ClaimNext(MethodView):
    @blp.arguments(ClaimNextIn)
    @blp.response(200, TaskOut)
    @blp.alt_response(204, description="No claimable task available.")
    def post(self, data, slug):
        """Atomically claim the next todo task (FOR UPDATE SKIP LOCKED).

        Two agents calling at the same time never receive the same task.
        Returns 204 when nothing is claimable. SPRINT-11: ``sprint`` filters
        like ``epic``; without it, a project with
        ``claim_prefers_active_sprint`` tries its active sprint first."""
        require_project_perm(slug, "write")
        result = current_app.storage.claim_next(
            slug,
            agent=data["agent"],
            epic=data.get("epic"),
            priority_max=data.get("priority_max"),
            component=data.get("component"),
            lease_ttl=data.get("lease_ttl"),
            sprint=data.get("sprint"),
            idempotency_key=idempotency_key_from_request(),
            serialize=withhold_money(lambda task: TaskOut().dump(task)),
        )
        if result.replay_body is not None:
            return jsonify(result.replay_body), result.replay_status
        if result.result is None:
            return Response(status=204)
        task = result.result
        return task, 200, etag_headers(task)


@blp.route("/<ident>/claim")
class TaskClaim(MethodView):
    @blp.arguments(TaskClaimIn)
    @blp.response(200, TaskOut)
    @blp.alt_response(409, schema=TaskClaimConflictOut, description=(
        "code=task_held — another owner holds it (a live lease, a todo task "
        "owned by someone else, or a task claimed with no lease), or you "
        "already do; the body's `owner` names the holder. code=not_claimable — its status is not todo (blocked, "
        "deferred, done, superseded, cancelled, or in_progress with no "
        "owner). Nothing was written on either."))
    @blp.alt_response(503, description=(
        "DynamoDB only: the claim kept losing to transient backend "
        "cancellations (throttling, transaction conflicts) and was not "
        "resolved. Nothing was written; safe to retry."))
    def post(self, data, slug, ident):
        """Atomically claim ONE named task, with a lease (9e44bf07).

        For a task you were dispatched to, where ``claim-next`` could hand
        you a different one. Same atomicity, predicate and lease as
        ``claim-next``: it succeeds only if the task is todo and unowned (or
        owned by you), or in_progress with an EXPIRED lease (an abandoned
        task is reclaimed, whoever held it). N concurrent claimers of one
        task get one 200 and N-1 409 ``task_held``. Returns the claimed task
        and its new ETag; keep the lease alive with ``/renew``.

        404 for an unknown task or one in another project. ``If-Match`` is
        optional: sent and stale, 412 before anything else is checked.
        ``Idempotency-Key`` is not honoured: a retried claim that already
        landed answers 409 ``task_held`` naming you as owner."""
        require_project_perm(slug, "write")
        task = current_app.storage.claim_task(
            slug, ident, data["agent"], lease_ttl=data.get("lease_ttl"),
            expected_version=expected_version_from_request())
        return task, 200, etag_headers(task)


@blp.route("/<ident>")
class TaskItem(MethodView):
    @blp.response(200, TaskOut)
    def get(self, slug, ident):
        """Get a task by key or public_id. Returns an ETag for optimistic locking."""
        reads = scoped_reads(slug)
        task = reads.get_task(ident)
        # ACCESS-7: a client gets the allow-list and no ETag (clients do not
        # write tasks, and ``version`` is not on the allow-list).
        if reads.is_client:
            return reads.serialize(task, _CLIENT_TASK_OUT)
        return task, 200, etag_headers(task)

    @blp.arguments(TaskPatch)
    @blp.response(200, TaskOut)
    @blp.alt_response(422, description=_SPRINT_REQUIRED)
    @blp.alt_response(409, description=(
        "code=lease_not_held — the task is held by another owner than the "
        "asserted 'agent' and you are not a project admin or manager "
        "(1db68968 / 5d0a60ff). Nothing was written. Release it with If-Match "
        "first to take it over deliberately."))
    @blp.alt_response(503, description=(
        "DynamoDB only: the write kept losing to concurrent writes through "
        "every internal retry (BOARDS-PRE-8) — with no If-Match, or with a "
        "still-current If-Match losing to a lease heartbeat or Jira write-back, "
        "which bump no version (39d1ef7d), or to a transient backend conflict "
        "(c5fb5e4b); or the backend rejected it outright (e.g. an item-size "
        "limit), with or without If-Match (e0d057e8). Nothing was written; "
        "safe to retry, but a rejection can recur: bound your retries. Also "
        "(both backends, SPRINT-14): an `enforced` sprint-policy check could "
        "not read what it needs."))
    def patch(self, data, slug, ident):
        """Update task fields. Honours ``If-Match`` (412 on version conflict).

        Ownership-guarded (1db68968 / 5d0a60ff): a task held by another owner
        is 409 ``lease_not_held`` unless you assert its owner in ``agent`` or
        are a project admin/manager. ``If-Match`` does not exempt a PATCH —
        take the task over with a release first."""
        require_project_perm(slug, "write")
        patch = dict(data)
        guard = _owner_guard(slug, patch.pop("agent", None))
        # cb325a28: a PATCH of client_id or epic_key may change the task's
        # effective client; storage refuses that (403) without billing.
        guard["client_change_allowed"] = client_change_allowed(
            slug, data, ("client_id", "epic_key"))
        # SPRINT-14: under ``enforced``, refused (422) before anything is written.
        expected = expected_version_from_request()
        project = sprint_policy.enforce_task_patch(slug, ident, patch, expected)
        task = current_app.storage.update_task(slug, ident, patch, expected, **guard)
        sprint_policy.check_task(slug, task, project=project)  # SPRINT-12: after the commit
        return task, 200, etag_headers(task)

    @blp.response(204)
    @blp.alt_response(404, description=(
        "No such task — including when a concurrent DELETE removed it first "
        "(STATUSLOG-7: of N racing deletes, exactly one gets 204)."))
    @blp.alt_response(503, description=(
        "DynamoDB only: the delete kept losing to concurrent writes to the task "
        "through every internal retry. Nothing was deleted; re-send it."))
    def delete(self, slug, ident):
        """Delete a task."""
        require_project_perm(slug, "write")
        current_app.storage.delete_task(slug, ident)
        return ""


def _acting_agent(asserted: str | None) -> str | None:
    """Who a release / ``/status`` / PATCH asserts it acts as (1db68968).

    Same resolution as ``_completing_agent`` (minus ``on_behalf_of``, which
    these routes do not accept): the body's ``agent``, else the verified
    identity (username, then sub), else ``None`` — which can never equal an
    owner, so it is refused on any held task. Like every task-owner check here
    it compares an unauthenticated agent SLUG: an integrity aid against
    accidental clobbering, not an identity boundary (see ``_renew_agent``)."""
    asserted = (asserted or "").strip()
    if asserted:
        return asserted
    identity = current_identity() or {}
    inferred = identity.get("username") or identity.get("sub")
    return str(inferred) if inferred else None


def _owner_guard(slug: str, asserted: str | None, *, take_over: bool = False) -> dict:
    """Storage kwargs for the ownership guard (1db68968 / 5d0a60ff, authorised
    2026-11-17). The guard is OFF for a project admin/manager (or global admin)
    and for the Boards take-over — a release that sent ``If-Match`` (decision
    H5); the membership read is skipped for the take-over."""
    require = not take_over and not caller_may_override_task_owner(slug)
    return {"agent": _acting_agent(asserted), "require_owner": require}


def _completing_agent(data: dict) -> str | None:
    """Resolve the asserted owner for a completion.

    Mirrors ``_renew_agent``'s reasoning below: a task's ``owner`` is an
    unauthenticated agent SLUG, not a verified principal, so who is "allowed"
    to complete an owned task is an OWNERSHIP check against that slug, not an
    identity check. The actual enforcement lives in the storage layer's
    guarded write (``complete_task``); this only resolves what to assert.

    Unlike ``_renew_agent`` this deliberately does NOT ``abort(422)`` when
    nothing can be resolved. Returning ``None`` means "the caller asserts
    nothing" — the STRICTEST possible outcome, since ``None`` can never equal
    a stored ``owner``. It is not a loophole: it simply means the storage
    guard rejects completion of any task that still has an owner, and only
    allows it through for a task with no owner at all.

    ``on_behalf_of`` is a DELIBERATE, RECORDED marker of intent, not an
    authorization boundary — there is no permission gate on it beyond the
    endpoint's existing ``write`` permission. It records in the ``completed``
    event payload that the caller knowingly completed someone else's claimed
    work, and it still cannot clobber a claim the caller has not read: it
    must MATCH the stored owner (checked by the same storage-layer guard) or
    the request 409s. But a project WRITER can achieve the identical outcome
    via plain ``agent`` — sending ``{"agent": "<owner-slug>"}`` hits the same
    guard term — because a task's ``owner`` is an unauthenticated agent slug,
    not a verified principal. That is the same pre-existing gap
    ``_renew_agent`` documents; its proper fix (binding agent slugs to
    verified principals across claim / ``PATCH owner`` / renew / complete) is
    a filed follow-up, not this function. An earlier version of this gated
    ``on_behalf_of`` behind the ``admin`` permission, which conferred no real
    capability (a writer had the identical path via ``agent``) and actively
    broke the workflow it existed for: the deployed ``spec-keeper`` agent
    authenticates in ``spec-writers``, not ``spec-admins``, so it could never
    reach the admin-gated path.

    ``agent`` and ``on_behalf_of`` are mutually exclusive: sending both is
    ambiguous (which is the assertion?) and previously silently dropped
    ``agent`` — now it is a 422. Both are left in ``data`` so whichever one
    was sent reaches the ``completed`` event payload on BOTH adapters — that
    is the audit record, and both adapters already build the payload as
    ``{k: v for k, v in data.items() if v}``, so this stays parity-identical
    for free."""
    obo = (data.get("on_behalf_of") or "").strip()
    asserted = (data.get("agent") or "").strip()
    if obo and asserted:
        abort(422, message=(
            "send one or the other: 'agent' asserts you ARE the owner, "
            "'on_behalf_of' asserts you are completing for the named owner"
        ))
    if obo:
        return obo
    if asserted:
        return asserted
    identity = current_identity() or {}
    inferred = identity.get("username") or identity.get("sub")
    return str(inferred) if inferred else None


@blp.route("/<ident>/complete")
class TaskComplete(MethodView):
    @blp.arguments(CompleteIn)
    @blp.response(200, TaskOut)
    @blp.alt_response(409, description=(
        "code=lease_not_held — the task is owned by another agent (or the "
        "request asserted no agent); code=already_complete — the task is "
        "already done, superseded, or cancelled."))
    @blp.alt_response(503, description=(
        "DynamoDB only: the completion kept losing races the caller did not "
        "cause (a concurrent write with no If-Match sent, a lease heartbeat or "
        "Jira write-back, or a transient backend conflict) through every "
        "internal retry (adde6a5b), or the backend rejected it. Nothing was "
        "written; safe to re-send."))
    def post(self, data, slug, ident):
        """Complete a task: flip to done, close its lease, record commit/proof.

        This is the spec-keeper 'flip the checkbox to [x]' operation.

        Guarded: a task with an owner can only be completed by that owner,
        asserted via ``agent`` (or the verified caller identity when
        ``agent`` is omitted), or deliberately on their behalf via
        ``on_behalf_of``. This closes the race where agent A claims a task,
        its lease lapses, agent B legitimately re-claims it via
        ``claim-next``, and A's late ``complete`` would otherwise silently
        overwrite B's in-progress work — that now 409s (``lease_not_held``)
        instead. Unlike an earlier version of this guard, an EXPIRED lease
        alone is not enough to let a non-owner through — only the owner
        field matters, because lease-liveness re-opens the same race one
        expiry later (see the guard contract on
        ``StorageBackend.complete_task``). A task with no owner needs no
        assertion and completes normally. Re-completing an already-terminal
        task (``done``/``superseded``/``cancelled``) also 409s
        (``already_complete``) rather than silently overwriting who actually
        finished it, or resurrecting superseded work.

        ``on_behalf_of`` is a deliberate, RECORDED marker of intent (the
        documented spec-keeper flow), not an authorization boundary: it must
        match the stored owner or it 409s the same way, but any project
        writer can achieve the same effect via plain ``agent`` — a task's
        ``owner`` is an unauthenticated agent slug, not a verified principal.
        This endpoint is an integrity aid against ACCIDENTAL stale
        completion, not an enforcement boundary. Since 1db68968 / 5d0a60ff
        ``POST /release``, ``PATCH`` and ``POST /status`` carry the same
        owner-slug guard, but a determined writer can still assert the owner's
        slug, or take the task over with a release that sends ``If-Match``.

        ``If-Match`` is unrelated to this guard and still governs only 412
        (optimistic-lock version mismatch), checked first."""
        require_project_perm(slug, "write")
        agent = _completing_agent(data)
        task = current_app.storage.complete_task(
            slug, ident, data, expected_version_from_request(), agent=agent,
        )
        # Best-effort Jira auto-sync (never raises); no-op with NO outbound Jira
        # call when Jira is unconfigured/disabled. Re-read so the response mirrors
        # any jira_issue_key / jira_sync_error write (version — hence ETag —
        # unchanged, per record_jira_sync's D2 contract).
        sync_task_completed(slug, task)
        task = current_app.storage.get_task(slug, task.public_id)
        return task, 200, etag_headers(task)


@blp.route("/<ident>/release")
class TaskRelease(MethodView):
    @blp.arguments(ReleaseIn)
    @blp.response(200, TaskOut)
    @blp.alt_response(412, description=(
        "If-Match was sent and does not match the task's current version: the "
        "task changed since you read it. Nothing was written; re-read and "
        "retry. A 412 means only a stale If-Match: a backend failure is a 503 "
        "(e0d057e8). Without If-Match the release is unconditional, as before."))
    @blp.alt_response(409, description=(
        "code=already_complete — the task is done, superseded or cancelled. A "
        "finished task is never released back to an open status; nothing was "
        "written. Re-open it with POST /status sending reopen: true if that is "
        "really what you mean. code=lease_not_held — sent WITHOUT If-Match, the "
        "task is held by another owner than the asserted 'agent' and you are not a project "
        "admin or manager (1db68968); nothing was written. Re-read it and "
        "re-send with If-Match to take it over deliberately."))
    @blp.alt_response(503, description=(
        "DynamoDB only: the release kept losing to concurrent writes through "
        "every internal retry (BOARDS-PRE-8) — with no If-Match, or with a "
        "still-current If-Match losing to a lease heartbeat or Jira write-back "
        "(39d1ef7d) or to a transient backend conflict (c5fb5e4b); or the "
        "backend rejected it outright (e.g. an item-size limit), with or "
        "without If-Match (e0d057e8; a rejection can recur, so bound your "
        "retries). Nothing was written. If you sent "
        "If-Match, re-send with the SAME If-Match (a 412 "
        "then means the task moved: stop). Never take a fresh If-Match from a "
        "re-read to re-send: that can release another agent's fresh claim."))
    def post(self, data, slug, ident):
        """Release a claimed task without completing it (back to todo).

        Honours an optional ``If-Match`` (BOARDS-PRE-6), like PATCH and
        ``/status``: a stale version is 412 on both backends.

        Ownership-guarded (1db68968): WITHOUT ``If-Match`` a task held by
        another owner is 409 ``lease_not_held`` unless ``agent`` names its
        owner or you are a project admin/manager. WITH a matching ``If-Match``
        it is the deliberate Boards take-over (decision H5) and releases
        whoever holds it."""
        require_project_perm(slug, "write")
        expected = expected_version_from_request()
        guard = _owner_guard(slug, data.get("agent"), take_over=expected is not None)
        task = current_app.storage.release_task(
            slug, ident, data["reset_to"], expected, **guard)
        return task, 200, etag_headers(task)


def _renew_agent(data: dict) -> str:
    """Resolve who the renew is FOR — an OWNERSHIP check, not an identity one.

    This deliberately differs from ``locks.py::_holder_for_mutation``, which
    lets the VERIFIED identity always outrank the request body. It cannot do
    that here: a task lease's holder is ``tasks.owner``, an agent SLUG this
    system never authenticates. ``claim-next`` takes that slug straight from
    the request body (``ClaimNextIn.agent``) and ``PATCH /tasks/{id}`` can set
    ``owner`` outright — there is no verified principal to derive it from. A
    Cognito agent's ``username`` is a project-namespaced email alias
    (``app/blueprints/enroll.py::_provisioned_username``), not the slug, so it
    cannot be trusted to equal ``owner`` either.

    So renew checks that the CALLER'S ASSERTED agent equals the task's stored
    ``owner`` (enforced by ``renew_task_lease``'s guarded write, not here); the
    verified identity is used only as a convenience DEFAULT when the body omits
    ``agent``, exactly like a client that already knows its own slug would.

    Residual risk, and its bound: a project WRITER can extend another agent's
    task lease by naming it in the body, which can only DELAY that task's
    automatic reclaim by claim-next — it can never let the writer take the
    task. The same writer can already release/complete/re-own ANY task by
    asserting its owner's slug (or by the If-Match take-over, 1db68968), so
    this adds no new capability. The proper
    fix — binding agent slugs to verified principals across claim/patch-owner/
    renew — is filed as a follow-up and belongs to the whole task surface, not
    to this one route."""
    asserted = (data.get("agent") or "").strip()
    if asserted:
        return asserted
    identity = current_identity() or {}
    inferred = identity.get("username") or identity.get("sub")
    if inferred:
        return str(inferred)
    abort(422, message=(
        "'agent' is required: the server has no verified caller identity to "
        "infer the lease holder from."
    ))


@blp.route("/<ident>/renew")
class TaskRenew(MethodView):
    @blp.arguments(TaskRenewIn)
    @blp.response(200, TaskOut)
    @blp.alt_response(409, description=(
        "code=lease_not_held — not the owner, no lease, or already expired."))
    def post(self, data, slug, ident):
        """Heartbeat: extend your claimed task's lease.

        Call this at least every ``LEASE_DEFAULT_TTL / 3`` while you work a
        claimed task. 200 returns the task with its extended
        ``lease_expires_at``. 409 (``lease_not_held``) means you are not the
        owner, there is no active lease, or it already expired — on 409 STOP
        working the task and re-claim it via ``claim-next`` rather than
        assuming you still hold it.

        Deliberately does NOT honour ``If-Match`` and does NOT bump
        ``version`` (unlike ``patch``/``complete``/``status``): the heartbeat
        does not change the task's versioned semantic state, and bumping it on
        every renew would invalidate every agent's cached ETag. Its
        concurrency control is the owner+liveness guard in the storage layer,
        not optimistic locking. The ETag header is still returned (unchanged)
        so callers can keep treating the response like any other task
        response."""
        require_project_perm(slug, "write")
        task = current_app.storage.renew_task_lease(
            slug, ident, agent=_renew_agent(data), lease_ttl=data.get("lease_ttl"))
        return task, 200, etag_headers(task)


@blp.route("/<ident>/status")
class TaskStatusUpdate(MethodView):
    @blp.arguments(StatusIn)
    @blp.response(200, TaskOut)
    @blp.alt_response(409, description=(
        "code=lease_not_held — the task is held by another owner than the "
        "asserted 'agent' and you are not a project admin or manager "
        "(5d0a60ff). Nothing was written. Release it with If-Match first to "
        "take it over deliberately."))
    @blp.alt_response(503, description=(
        "DynamoDB only: the write kept losing to concurrent writes through "
        "every internal retry (BOARDS-PRE-8) — with no If-Match, or with a "
        "still-current If-Match losing to a lease heartbeat or Jira write-back, "
        "which bump no version (39d1ef7d), or to a transient backend conflict "
        "(c5fb5e4b); or the backend rejected it outright (e.g. an item-size "
        "limit), with or without If-Match (e0d057e8). Nothing was written; "
        "safe to retry, but a rejection can recur: bound your retries."))
    def post(self, data, slug, ident):
        """Set an explicit status (blocked/deferred/superseded/...) with a note.

        Ownership-guarded (5d0a60ff): a task held by another owner is 409
        ``lease_not_held`` unless ``agent`` names its owner or you are a
        project admin/manager. ``If-Match`` does not exempt it.

        Reopen (BOARDUI-5 step 1): send ``reopen: true`` when moving a
        finished task (done, superseded, cancelled) back to an open status; it
        will become required. Not enforced yet: without it the move still
        succeeds, the server logs a ``reopen_without_flag`` warning, and the
        response carries a ``reopen_without_flag`` entry in ``advisories``
        plus an ``X-Spec-Advisory: reopen_without_flag`` header (SPRINT-1)."""
        require_project_perm(slug, "write")
        guard = _owner_guard(slug, data.get("agent"))
        task = current_app.storage.set_status(
            slug, ident, data["status"], data.get("note"), "note" in data,
            expected_version_from_request(), reopen=data["reopen"], **guard,
        )
        return task, 200, etag_headers(task)


@blp.route("/<ident>/commits")
class TaskCommits(MethodView):
    @blp.arguments(CommitIn)
    @blp.response(201, TaskOut)
    def post(self, data, slug, ident):
        """Attach a commit reference (and optional test summary) to a task."""
        require_project_perm(slug, "write")
        return current_app.storage.add_commit(slug, ident, data)


@blp.route("/<ident>/notes")
class TaskNotes(MethodView):
    @blp.response(200, NoteOut(many=True))
    def get(self, slug, ident):
        """List a task's notes, oldest first."""
        reads = scoped_reads(slug)
        return reads.serialize(reads.list_task_notes(ident), _CLIENT_NOTES_OUT)

    @blp.arguments(NoteIn)
    @blp.response(201, NoteOut)
    def post(self, data, slug, ident):
        """Add a timestamped note (comment) to a task.

        Under Cognito the stored ``author`` is the verified caller and the body
        ``author`` is kept as ``author_label`` (L8). ``visibility: client`` needs
        a human caller (403 otherwise)."""
        require_project_perm(slug, "write")
        require_client_note_writer(data)
        return current_app.storage.append_task_note(slug, ident, data)


#: STATUSLOG-3 / STATUSLOG-9: the two status-history serializers. A client-role
#: caller (``helpers.caller_is_client``) gets the allow-list without the actor.
_INTERVALS_OUT = StatusIntervalOut(many=True)
_INTERVALS_CLIENT_OUT = StatusIntervalClientOut(many=True)


def _redact_actors(slug: str, rows: list) -> list:
    """STATUSLOG-3 (security gate P1): the actor of a status change is
    per-person time. TIME-5 starts the MOVER's timer on a move into
    ``in_progress`` and stops it on the move out, so an actor plus the interval
    bounds rebuilds that person's auto-timer entries. So ``actor_sub`` /
    ``actor_label`` are shown only to a caller holding billing on the project
    (``caller_has_project_billing``: human, membership grant, no global-admin
    bypass), or on rows whose ``actor_sub`` is the caller's OWN verified sub
    (own time needs no billing, TIME-4). Everyone else gets both as null."""
    if caller_has_project_billing(slug):
        return rows
    me = (current_identity() or {}).get("sub")
    return [iv if (me and iv.actor_sub == str(me))
            else dataclasses.replace(iv, actor_sub=None, actor_label=None)
            for iv in rows]


@blp.route("/<ident>/status-history")
class TaskStatusHistory(MethodView):
    @blp.arguments(StatusHistoryQuery, location="query")
    @blp.response(200, StatusIntervalOut(many=True), headers=_LIST_TRUNCATION_HEADERS)
    @blp.alt_response(404, description=(
        "No such task -- or a task you cannot see. A DELETED task's history is "
        "kept, but it answers exactly like a task that never existed."))
    @blp.alt_response(422, description=(
        "A time without a zone, end before start, or a range over 366 days."))
    def get(self, flt, slug, ident):
        """A task's CLOSED status intervals, oldest first (``entered_at``, then
        ``task_version``), paginated: ``X-Has-More``, ``Link``, ``X-Total-Count``.

        One interval per status change (claim, complete, release, ``/status``,
        PATCH of ``status``, supersede, delete), written from the server clock
        in the same transaction as the change. The open interval is not listed:
        it is the task's ``status_entered_at``. An interval is returned when it
        overlaps ``[start, end]``. ``actor_sub``/``actor_label`` are
        per-person time: they are null unless you hold billing on the project
        or the row is your own move, and client-role callers never receive the
        keys at all. On DynamoDB the history is read from a
        global secondary index, which is eventually consistent: a status change
        made a moment ago can be missing for a short while (Postgres is
        immediate). History recorded before status history began (STATUSLOG-2),
        and status changes made by an import, are not in it."""
        reads = scoped_reads(slug)  # 257ba424
        # The existence check IS the task read (the same call as task detail),
        # so a task the caller cannot see -- including a deleted one whose
        # intervals survive, keyed on its public id -- is the same 404 as a
        # task that never existed: no existence oracle. History is always read
        # by the RESOLVED public id, never by ``ident``, so a key reused by a
        # new task cannot surface the old task's history.
        task = reads.get_task(ident)  # ACCESS-6: confined inside get_task
        start, end = flt.get("start"), flt.get("end")
        rows = [iv for iv in reads.list_task_status_intervals(task.public_id)
                if (start is None or iv.left_at >= start)
                and (end is None or iv.entered_at <= end)]
        offset, limit = flt["offset"], flt["limit"]
        page = rows[offset:offset + limit + 1]
        if reads.is_client:  # == caller_is_client() here (ACCESS-7: one rule)
            schema = _INTERVALS_CLIENT_OUT
        else:
            schema = _INTERVALS_OUT
            page = _redact_actors(slug, page)
        link = {k: (v.isoformat() if isinstance(v, datetime) else v)
                for k, v in flt.items()}
        return list_page_response(schema, page, link, total=len(rows))


_SPRINT_HISTORY_OUT = SprintHistoryOut(many=True)


def sprint_history_page(slug, rows, flt, *, total=None, sliced=False):
    """SPRINT-7: a page of sprint-history rows with the ``Link`` /
    ``X-Has-More`` / ``X-Total-Count`` contract. ``actor_sub``/``actor_label``
    follow status-history's rule (``_redact_actors``: billing, or your own
    move): a sprint move can ride in the same PATCH as a status change, at the
    same version and instant, so an unredacted mover would reveal the status
    change's actor (security + reviewer P1). ``sliced``: ``rows`` is already
    the over-fetched page (storage paged it) and ``total`` its count."""
    offset, limit = flt["offset"], flt["limit"]
    page = rows if sliced else rows[offset:offset + limit + 1]
    link = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in flt.items()}
    return list_page_response(_SPRINT_HISTORY_OUT, _redact_actors(slug, page), link,
                              total=len(rows) if total is None else total)


@blp.route("/<ident>/sprint-history")
class TaskSprintHistory(MethodView):
    @blp.arguments(SprintHistoryQuery, location="query")
    @blp.response(200, SprintHistoryOut(many=True), headers=_LIST_TRUNCATION_HEADERS)
    @blp.alt_response(404, description="No such task (a deleted task's history is kept "
                                        "but answers like a task that never existed).")
    def get(self, flt, slug, ident):
        """The task's sprint membership history (SPRINT-7), oldest first: one
        CLOSED interval per sprint it left, then the OPEN interval (``left_at``
        null) for the sprint it is in now. Strongly consistent on both
        backends. Paginated: ``X-Has-More``, ``Link``, ``X-Total-Count``."""
        reads = scoped_reads(slug)
        task = reads.get_task(ident)
        rows = current_app.storage.sprint_history(slug, "task", task.public_id)
        return sprint_history_page(slug, rows, flt)


@blp.route("/<ident>/relations")
class TaskRelations(MethodView):
    @blp.response(200, RelationOut(many=True))
    def get(self, slug, ident):
        """List every edge touching this task (outgoing + incoming)."""
        reads = scoped_reads(slug)
        # 21c38083: a client gets the other end by public id, never its key.
        return reads.serialize(reads.list_relations(ident), _CLIENT_RELATIONS_OUT)

    @blp.arguments(RelationIn)
    @blp.response(201, MessageOut)
    @blp.alt_response(503, description=(
        "Residual (DynamoDB only, under sustained contention or throttling): a "
        "'supersedes' edge whose destination task kept changing concurrently "
        "through every internal retry. Nothing was written; retry-safe, since "
        "re-adding an edge that now exists leaves the destination untouched."))
    def post(self, data, slug, ident):
        """Add a blocks/supersedes/relates/follow_up edge to another task."""
        require_project_perm(slug, "write")
        # Resolve both ends (404 if absent) and reject self-relations (422)
        # before mutating — mirrors the original blueprint's ordering.
        src = current_app.storage.get_task(slug, ident)
        dst = current_app.storage.get_task(slug, data["target"])
        if src.public_id == dst.public_id:
            abort(422, message="A task cannot relate to itself.")
        message = current_app.storage.add_relation(slug, ident, data["target"], data["kind"])
        return {"message": message}

    @blp.arguments(RelationIn, location="query")
    @blp.response(204)
    @blp.alt_response(404, description="Either 'ident' or 'target' does not resolve to a task.")
    @blp.alt_response(422, description="Invalid or missing 'target'/'kind'.")
    @blp.alt_response(409, description=(
        "Residual: the storage transaction was cancelled for a reason other "
        "than the destination's 'superseded_by' pointer having already "
        "changed concurrently — e.g. a concurrent write to the destination "
        "task, or backend throttling/TransactionConflict — surfaced "
        "directly rather than retried, so a genuine write collision is "
        "never mistaken for (and masked as) the pointer race, which IS "
        "retried once internally and does not reach the caller as a 409."))
    def delete(self, data, slug, ident):
        """Remove a blocks/supersedes/relates/follow_up edge to another task.

        ``target``/``kind`` are query parameters (``RelationIn`` reused as the
        single source of truth for both validation and OpenAPI, same schema
        ``post`` uses for its body). Requires ``write`` — the same permission
        that deletes the whole task (a strictly more destructive act), so
        requiring ``admin`` to remove one edge would be incoherent.

        Both endpoint tasks must resolve (404 if either is absent) — ``ident``
        via this route's own lookup inside ``delete_relation``, ``target`` via
        the same call, so a typo in either is always caught, never silently
        treated as "no such edge". Idempotent otherwise: 204 whether or not a
        matching edge actually existed, so a retried delete never 500s. A
        ``supersedes`` edge additionally clears the destination's
        ``superseded_by`` pointer but leaves its status at ``superseded`` —
        see ``delete_relation`` in the storage adapters for the full
        rationale."""
        require_project_perm(slug, "write")
        identity = current_identity() or {}
        actor = identity.get("username") or identity.get("sub")
        current_app.storage.delete_relation(slug, ident, data["target"], data["kind"],
                                            actor=str(actor) if actor else None)
        return ""
