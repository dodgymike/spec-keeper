"""Advisory resource leases — the HTTP surface (LOCK-4).

The server's third exclusivity primitive, sitting beside the two it already had:
``claim-next`` hands you WORK, ``POST /reservations`` hands you a NAME, this hands
you PERMISSION to touch something the server does not own — ``deploy:prod``, a git
worktree, a terraform run, a file path. The storage layer (LOCK-2/LOCK-3) provides
the conditional writes; this module is the thin HTTP skin over them.

Three things about this surface are deliberate and must not be "simplified":

1. **``holder`` is NEVER read from the request body when the server has a verified
   identity for the caller.** It is derived from the verified token via
   ``current_identity()``. A client-supplied holder would let any writer renew or
   release anybody else's lease just by claiming their name
   (``AGENT_MUTEX_DEEPDIVE.md`` §4.9.1) — so unlike ``ReservationIn.reserved_by``
   (a harmless audit field on a number dispenser), the body field here is a
   fallback for the two modes that have no per-principal identity to derive from:
   auth disabled (the local default), and the legacy shared-``API_KEYS`` mode,
   where every caller presents the SAME credential and so there is no principal to
   impersonate. See ``_holder_for_mutation``.
2. **Fail-fast only — there is no server-side blocking wait.** This runs on Lambda
   behind API Gateway (29 s integration timeout): a blocking wait would burn paid
   duration to sit still. A loser gets ``409`` plus a ``Retry-After`` and backs off
   client-side (§4.1).
3. **Conflicts are 409, never 412.** 412 stays reserved for ``If-Match``
   optimistic locking on tasks; overloading it would blur two different contracts.
   The two lease conflicts are told apart by the machine-readable ``code``
   (``lock_held`` / ``lock_not_held``), emitted by the error handlers registered in
   ``create_app`` (``app/__init__.py``).

A lease is ADVISORY (§4.7): it coordinates agents that call the API *before*
touching the resource. Nothing here intercepts ``terraform apply``, ``git
commit``, or an editor.
"""
from __future__ import annotations

from flask import current_app, jsonify
from flask.views import MethodView
from flask_smorest import Blueprint, abort
from marshmallow import ValidationError

from ..helpers import (
    caller_is_global_admin,
    current_identity,
    require_project_perm,
)
from ..idempotency import (  # noqa: F401  (MAX_... re-exported, see below)
    MAX_IDEMPOTENCY_KEY_BYTES,
    idempotency_key_from_request,
    withhold_money,
)
from ..schemas import (
    LockAcquireIn,
    LockBreakQuery,
    LockConflictOut,
    LockOut,
    LockQuery,
    LockReleaseIn,
    LockRenewIn,
    validate_lock_holder,
    validate_lock_resource,
)

#: OpenAPI declaration for the back-off header on a ``lock_held`` 409. Agents read
#: their retry contract out of ``/openapi.json``, so it has to be in there.
_RETRY_AFTER_HEADER = {
    "Retry-After": {
        "description": "Seconds to wait before retrying (the current lease's "
                       "remaining life, never below a 5s floor).",
        "schema": {"type": "integer"},
    }
}

blp = Blueprint(
    "locks", __name__, url_prefix="/api/v1/projects/<slug>/locks",
    description=(
        "Advisory TTL leases over resources OUTSIDE the server (deploy waves, "
        "worktrees, file paths). Fail-fast: a held resource returns 409 + "
        "Retry-After, never a blocking wait."
    ),
)


# --------------------------------------------------------------------------- #
# Identity — the security-critical part of this blueprint
# --------------------------------------------------------------------------- #
def _verified_holder() -> str | None:
    """The caller's identity from the VERIFIED access token, or None.

    ``current_identity()`` is populated only by ``_require_cognito_jwt`` from a
    token whose signature passed, so this can never be influenced by a request
    body or header. Prefers ``username`` — for the agents that actually take
    leases that IS the agent name (their Cognito users are created with explicit
    usernames), which is what makes a 409 "held by deploy-coordinator" readable —
    and falls back to the immutable ``sub``.

    Depends on ``COGNITO_TOKEN_USE`` being its default ``access``: an ID token
    spells the same claim ``cognito:username``, so a deployment that blanked that
    knob could yield two different holder strings for one principal, and the
    second would fail its own renew/release."""
    identity = current_identity() or {}
    holder = identity.get("username") or identity.get("sub")
    return str(holder) if holder else None


def _holder_for_mutation(data: dict) -> str:
    """Resolve the lease holder — server-side whenever that is possible.

    Verified identity ALWAYS wins: it is consulted first, so no request can make
    the body outrank it. The body is reached only when the server genuinely has no
    per-principal identity, and even then the Cognito branch below fails CLOSED
    (401) rather than trusting a body field, so a request that somehow reached a
    handler with auth on but no usable identity cannot name itself.

    The remaining body path covers auth-disabled local dev and the legacy shared
    ``API_KEYS`` mode. The latter is deliberate, not an oversight: every API-key
    caller presents the same credential, so there is no principal boundary for a
    spoofed holder to cross — the field is the only identity available at all."""
    holder = _verified_holder()
    if holder:
        # Validated even though it is not client-controlled: this IS the path that
        # actually populates ``holder`` in production, so a bound that fired only on
        # the dev-only body field would never fire at all. It is a POLICY bound with
        # no key-length constraint behind it on either backend (see
        # ``LOCK_HOLDER_MAX_BYTES`` in schemas.py); ``_path_resource`` below, by
        # contrast, guards a REAL 1024-byte DynamoDB sort-key split.
        try:
            return validate_lock_holder(holder)
        except ValidationError as exc:
            current_app.logger.warning(
                "lock holder rejected: %d chars, %d bytes",
                len(holder), len(holder.encode("utf-8", "replace")),
            )
            abort(422, message=(
                "Verified caller identity is not a usable lease holder: "
                f"{exc.messages} — this is derived from your token, not from your "
                "request body, so it is an identity-provider configuration problem."
            ))
    if current_app.config.get("COGNITO_ISSUER"):
        abort(401, message="No verified caller identity to hold a lease with.")
    holder = (data.get("holder") or "").strip()
    if not holder:
        abort(422, message=(
            "'holder' is required when the server has no verified caller identity "
            "(auth disabled, or shared-API-key mode)."
        ))
    try:
        # Defence in depth: every schema that accepts a body ``holder`` already
        # carries ``LOCK_HOLDER_VALIDATORS``, so this branch is currently
        # unreachable in practice. Kept so a future schema that drops the
        # validator still fails closed here instead of reaching the adapters
        # unvalidated.
        return validate_lock_holder(holder)
    except ValidationError as exc:
        abort(422, message=f"Invalid holder: {exc.messages}")


# The acquire's ``Idempotency-Key`` cap NO LONGER lives here. This blueprint
# introduced the 255-byte bound, then ``claim-next``/``reserve`` were found to
# have the same unbounded header and the same cross-backend split — so the
# constant and its 422 moved into ``app/idempotency.py``, the one place every
# guarded endpoint already reads the header, and every such endpoint now gets it.
# MAX_IDEMPOTENCY_KEY_BYTES is re-exported above (unchanged in value and in
# behaviour) so ``app.blueprints.locks.MAX_IDEMPOTENCY_KEY_BYTES`` keeps
# resolving; the rationale is in that module's
# ``idempotency_key_from_request`` docstring.
_acquire_idempotency_key = idempotency_key_from_request


def _path_resource(resource: str) -> str:
    """Validate a ``<path:resource>`` URL segment against the SAME rules as the
    acquire body (``app/schemas.py``).

    Without this, four of the six routes would hand unvalidated, unbounded text
    straight to the adapters — where an over-long name is a DynamoDB
    sort-key ``ValidationException`` (-> 503) but merely a row that matches nothing
    on Postgres. Schemas stay the single source of truth: this reuses their
    validators rather than restating them."""
    try:
        return validate_lock_resource(resource)
    except ValidationError as exc:
        abort(422, message=f"Invalid resource name: {exc.messages}")


def _require_lock_admin(slug: str) -> None:
    """Gate the force-break on the platform admin group (§4.1).

    Two layers, both required. ``require_project_perm(slug, "admin")`` applies the
    normal ladder (401 without a token, 403 when the token's groups do not grant
    ``admin``) — note the explicit override: this blueprint's other mutations need
    only ``write``, so the default method/blueprint derivation would NOT ask for
    ``admin`` here. The explicit ``caller_is_global_admin()`` check then states the
    requirement directly, so force-break can never be widened by an unrelated edit
    to that derivation table. Both read the verified token only, never a body.

    When auth is disabled entirely (the local-only default) this is open, exactly
    like every other admin route in the app — there is no identity to gate on."""
    require_project_perm(slug, "admin")
    if current_app.config.get("COGNITO_ISSUER") and not caller_is_global_admin():
        abort(403, message=(
            "Force-breaking a resource lease requires the platform admin group. "
            "Agents must never break a lease; wait for its TTL to expire."
        ))


@blp.route("")
class LocksCollection(MethodView):
    @blp.arguments(LockQuery, location="query")
    @blp.response(200, LockOut(many=True))
    def get(self, args, slug):
        """List resource leases (live only unless ``include_expired``).

        ``?holder=`` narrows to one holder's leases — the "what am I still
        holding?" query an agent runs before it reports done."""
        require_project_perm(slug, "read")
        return current_app.storage.list_locks(
            slug,
            holder=args.get("holder"),
            include_expired=args["include_expired"],
        )

    @blp.arguments(LockAcquireIn)
    @blp.response(201, LockOut)
    @blp.alt_response(200, schema=LockOut, description=(
        "Idempotent re-acquire by the holder that already had it: SAME fence, "
        "later expires_at (not reentrant, no depth counter)."))
    @blp.alt_response(409, schema=LockConflictOut, headers=_RETRY_AFTER_HEADER,
                      description=(
                          "code=lock_held — held by a live holder. Retry after the "
                          "Retry-After header says."))
    def post(self, data, slug):
        """Acquire a resource lease — or steal one that has expired.

        Free **or** expired is acquirable by this same call (there is no separate
        steal verb), which is what stops a crashed holder wedging a resource
        forever. 201 on a fresh acquire or a steal, 200 on an idempotent
        re-acquire by the current holder, 409 + ``Retry-After`` when somebody else
        holds it live. Never blocks: back off and retry."""
        require_project_perm(slug, "write")
        holder = _holder_for_mutation(data)
        result = current_app.storage.acquire_lock(
            slug,
            data["resource"],
            holder=holder,
            ttl_seconds=data.get("ttl_seconds"),
            note=data.get("note"),
            # The client's key, length-checked but NOT pre-scoped: binding it to
            # (holder, resource) is the storage layer's job now
            # (``app/storage/locks.py:acquire_idem_endpoint``), so both adapters
            # get it right by construction instead of trusting this blueprint.
            idempotency_key=_acquire_idempotency_key(),
            serialize=withhold_money(lambda lock: LockOut().dump(lock)),
        )
        if result.replay_body is not None:
            return jsonify(result.replay_body), result.replay_status
        lock = result.result
        # ``is_new`` is the storage layer's transport-only discriminator (it is not
        # part of LockOut): a fresh acquire or a steal is a creation (201), an
        # idempotent re-acquire by the same holder is not (200).
        return lock, (201 if lock.is_new else 200)


@blp.route("/<path:resource>")
class LockItem(MethodView):
    # ``path`` converter, not the default: resource names legitimately contain
    # slashes (``worktree:/abs/path``, ``path:app/blueprints/tasks.py``).
    #
    # This does NOT shadow the ``/renew`` and ``/release`` sub-routes below, and
    # the reason is worth stating precisely so nobody "fixes" it: it is not
    # non-greediness, it is Werkzeug's dynamic-transition WEIGHT ordering — a rule
    # part carrying static text (``renew``) sorts ahead of a bare converter, so
    # ``POST /locks/worktree:/abs/path/renew`` resolves to renew with
    # ``resource="worktree:/abs/path"``. Registration order is irrelevant. The two
    # also carry disjoint methods (GET/DELETE here, POST there).
    @blp.response(200, LockOut)
    def get(self, slug, resource):
        """Read one lease. 404 when the resource has never been leased."""
        require_project_perm(slug, "read")
        lock = current_app.storage.get_lock(slug, _path_resource(resource))
        if lock is None:
            abort(404, message=f"No resource lease for '{resource}'.")
        return lock

    @blp.arguments(LockBreakQuery, location="query")
    @blp.response(204)
    @blp.alt_response(403, description="Force-break requires the platform admin group.")
    def delete(self, args, slug, resource):
        """Force-break a lease (admin only) — the human escape hatch.

        Unconditional, and always audited with a ``lock_broken`` event naming who
        broke it and whose lease it was. Agents must never call this: a wedged
        holder is already handled by TTL + steal-on-expiry."""
        _require_lock_admin(slug)
        resource = _path_resource(resource)
        # Read the victim FIRST so the audit event can name the holder and fence
        # that were broken; break_lock itself overwrites them.
        #
        # KNOWN GAP, owned by task 47cf218b. LOCK-7 did NOT close it: it added a
        # `lock_broken` WARNING log line (which the adapters emit from a true
        # pre-image of the victim, so it is accurate) but deliberately left the
        # DURABILITY of the audit alone. The gap is that this is
        # get -> break -> event as three separate writes, so (a) the read is racy,
        # making previous_holder/fence best-effort, and (b) if create_event fails
        # the break stands unaudited (it is at least logged, via the 503 handler).
        # That matters because ``break_lock(broken_by=...)`` persists nothing in
        # either adapter — this event is the ONLY record of who broke the lease.
        # The fix belongs in the storage layer, where §4.8 already sanctions
        # bundling break+event into one transaction / TransactWriteItems.
        previous = current_app.storage.get_lock(slug, resource)
        # Deliberately bypasses ``validate_lock_holder``/``LOCK_HOLDER_MAX_BYTES``:
        # this is what keeps force-break working as the recovery path for a lease
        # whose STORED holder is over the bound (acquired before the bound existed,
        # or under a since-lowered cap) — break (204), then another agent acquires
        # (201). Routing this through validation would make force-break unusable on
        # exactly the leases it exists to recover. Do not "fix" this by validating.
        broken_by = _verified_holder() or "local-admin"
        reason = args.get("reason")
        current_app.storage.break_lock(
            slug, resource, broken_by=broken_by, reason=reason,
        )
        current_app.storage.create_event(slug, {
            "event_type": "lock_broken",
            "agent": broken_by,
            "message": f"Force-broke resource lease '{resource}'.",
            "payload": {
                "resource": resource,
                "reason": reason,
                "previous_holder": previous.holder if previous else None,
                "fence": previous.fence if previous else None,
            },
        })
        return ""


@blp.route("/<path:resource>/renew")
class LockRenew(MethodView):
    @blp.arguments(LockRenewIn)
    @blp.response(200, LockOut)
    @blp.alt_response(409, schema=LockConflictOut, description=(
        "code=lock_not_held — not the holder, stale fence, or already expired."))
    def post(self, data, slug, resource):
        """Heartbeat: push ``expires_at`` out. Renew every TTL/3 while working.

        409 when you are not the holder, your fence is stale, or the lease already
        expired — a renew NEVER resurrects an expired lease, or a paused holder
        could silently reclaim a resource another agent has already taken. On 409,
        stop touching the resource."""
        require_project_perm(slug, "write")
        return current_app.storage.renew_lock(
            slug, _path_resource(resource),
            holder=_holder_for_mutation(data),
            fence=data["fence"],
            ttl_seconds=data.get("ttl_seconds"),
        )


@blp.route("/<path:resource>/release")
class LockRelease(MethodView):
    @blp.arguments(LockReleaseIn)
    @blp.response(204)
    @blp.alt_response(409, schema=LockConflictOut, description=(
        "code=lock_not_held — the resource is held live by someone else."))
    def post(self, data, slug, resource):
        """Release your lease. Idempotent: 204 whether it was live or already gone.

        409 only when the resource is currently held by SOMEBODY ELSE — dropping
        another agent's lease must fail loudly rather than silently succeed."""
        require_project_perm(slug, "write")
        current_app.storage.release_lock(
            slug, _path_resource(resource),
            holder=_holder_for_mutation(data),
            fence=data["fence"],
        )
        return ""
