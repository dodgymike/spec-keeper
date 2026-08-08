"""Atomic, collision-proof number reservation (migration/table/queue numbers)."""
from __future__ import annotations

from flask import current_app, jsonify, request
from flask.views import MethodView
from flask_smorest import Blueprint

from ..helpers import require_project_perm
from ..idempotency import idempotency_key_from_request
from ..schemas import CounterOut, ReservationIn, ReservationOut

blp = Blueprint(
    "reservations", __name__, url_prefix="/api/v1/projects/<slug>",
    description="Reserve collision-proof numbers in a namespace.",
)


@blp.route("/reservations")
class ReservationsCollection(MethodView):
    @blp.response(200, ReservationOut(many=True))
    def get(self, slug):
        """List reservations (audit trail), optionally by ``?namespace=``."""
        require_project_perm(slug, "read")
        return current_app.storage.list_reservations(slug, request.args.get("namespace"))

    @blp.arguments(ReservationIn)
    @blp.response(201, ReservationOut)
    @blp.alt_response(409, description=(
        "The occupied-range case: a bounded number of consecutive candidate "
        "values in this namespace were already occupied by pre-existing "
        "(orphaned) reservation audit rows, so this call could not clear the "
        "whole range in one round-trip. The counter has already advanced past "
        "some of them; simply repeat the identical request — each call clears "
        "more of the occupied range until it succeeds. A higher "
        "'initial_value' does NOT help once this happens."))
    def post(self, data, slug):
        """Atomically reserve the next number in a namespace.

        Concurrent callers on the same namespace get distinct, increasing
        values — no two agents can ever be handed the same number.

        Pass ``initial_value`` to seed a namespace used for the FIRST time over
        pre-existing numbering (seed 28 → first value 29). It applies only when
        the counter does not yet exist and is ignored — never an error, never a
        rewind — once it does.

        ``namespace`` must match ``[A-Za-z0-9][A-Za-z0-9._:/-]*``, max 64 chars,
        and may not be one of the server's own internal namespaces
        (the resource-lease fence, the change-log sequence).

        May return 409 on a namespace whose value range is already occupied by
        pre-existing (orphaned) reservation rows — see the 409 response below;
        this is expected to self-heal within a handful of identical retries."""
        require_project_perm(slug, "write")
        result = current_app.storage.reserve_number(
            slug,
            data["namespace"],
            reserved_by=data.get("reserved_by"),
            task_key=data.get("task_key"),
            note=data.get("note"),
            initial_value=data.get("initial_value", 0),
            idempotency_key=idempotency_key_from_request(),
            serialize=lambda res: ReservationOut().dump(res),
        )
        if result.replay_body is not None:
            return jsonify(result.replay_body), result.replay_status
        return result.result


@blp.route("/counters")
class CountersCollection(MethodView):
    @blp.response(200, CounterOut(many=True))
    def get(self, slug):
        """Current counter values per namespace."""
        require_project_perm(slug, "read")
        return current_app.storage.list_counters(slug)
