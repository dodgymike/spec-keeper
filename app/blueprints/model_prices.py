"""Model prices (TELEM-3): the one HTTP surface over the global, insert-only,
effective-dated price table (``app/storage/model_prices.py``; DECISIONS.md
TELEM-1 "Pricing", H-P4 a).

* ``GET /projects/{slug}/model-prices`` -- the price rows, paged. Billing on the
  URL's project (``helpers.guard_money_blueprint``, the FIRST hook): a human
  manager or billing member. Everyone else (agents, staff, a bare global admin,
  API_KEYS mode, clients) gets the missing-project 404, byte for byte.
* ``POST /projects/{slug}/model-prices`` (task 7e71f6fa) -- add 1-25 rows,
  insert-only and effective-dated like ``flask model-prices-add``. Prices are
  vendor list prices, GLOBAL to the server, so billing on one project is not
  enough to change everyone's: after the money guard (billing, ``write``, on the
  URL's project; else the missing-project 404) the caller must also be a global
  admin who is a billing grantor (``helpers.caller_may_write_model_prices``;
  else a fixed 403). The route is project-scoped, not ``/api/v1/model-prices``,
  because a money route must be (``helpers._require_money_access`` fails closed
  without a ``<slug>``) and because the URL's project is where the batch's audit
  entries (one per row, entity ``model_price``) and its Idempotency-Key record
  live; the prices themselves stay global. Every row is validated before any is
  written, and the rows, their audit entries and the key record commit
  all-or-nothing. A stored replay body carries no amount or currency
  (``idempotency.withhold_money``, b25d80dc).
* The amounts and currency are ``money_field``s on ``ModelPriceOut``: absent,
  not null, if the strip ever has to act.
"""
from __future__ import annotations

from flask import current_app, jsonify, request
from flask.views import MethodView
from flask_smorest import Blueprint, abort

from ..helpers import (
    caller_may_write_model_prices,
    current_identity,
    guard_money_blueprint,
    list_page_response,
)
from ..idempotency import idempotency_key_from_request, withhold_money
from ..schemas import ModelPriceBatchIn, ModelPriceBatchOut, ModelPriceOut, ModelPriceQuery

blp = guard_money_blueprint(Blueprint(
    "model_prices", __name__, url_prefix="/api/v1/projects/<slug>",
    description=(
        "Model prices (TELEM-3): the global, effective-dated price table agent runs "
        "are priced from. Billing on the project to read; to add rows, also a "
        "global admin who is a billing grantor. Insert-only and audited."
    ),
))

_LIST_HEADERS = {
    "X-Has-More": {"description": '"true" when more rows exist beyond this page. Follow '
                                  "`Link`.", "schema": {"type": "string", "enum": ["true", "false"]}},
    "X-Total-Count": {"description": "Rows matching the query, all pages.",
                      "schema": {"type": "string"}},
    "Link": {"description": 'Relative next-page link (rel="next").', "schema": {"type": "string"}},
}
_OUT_MANY = ModelPriceOut(many=True)
_BATCH_OUT = ModelPriceBatchOut()

#: The fixed 403 for a billing holder who is not the global price authority.
WRITE_FORBIDDEN = ("Model prices are global: adding one needs a global admin "
                   "(spec-admins) who is a billing grantor, with billing on this project.")


@blp.before_request
def _global_price_gate():
    """SECOND hook (after the money guard, which already 404ed a caller without
    billing): a write also needs the global price authority. Before the body is
    parsed, so such a caller gets the fixed 403, never a 422."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    if not caller_may_write_model_prices():
        abort(403, message=WRITE_FORBIDDEN)
    return None


def _dump(dtos) -> dict:
    return _BATCH_OUT.dump({"prices": dtos})


@blp.route("/model-prices")
class ModelPrices(MethodView):
    @blp.arguments(ModelPriceQuery, location="query")
    @blp.response(200, ModelPriceOut(many=True), headers=_LIST_HEADERS)
    @blp.alt_response(404, description=(
        "404 `Project '<slug>' not found.`: the project does not exist, OR the caller "
        "lacks billing on it. The two are byte-identical."))
    def get(self, args, slug):
        """Every model price row, ordered by price class, then `effective_from`,
        `created_at`, `public_id`. Billing on the project only."""
        rows = current_app.storage.list_model_prices(price_class=args.get("price_class"))
        offset, limit = args["offset"], args["limit"]
        return list_page_response(_OUT_MANY, rows[offset:offset + limit + 1], args,
                                  total=len(rows))

    @blp.arguments(ModelPriceBatchIn)
    @blp.response(201, ModelPriceBatchOut)
    @blp.alt_response(403, description="403 `" + WRITE_FORBIDDEN + "`: the caller holds "
                      "billing on this project but is not a global admin who is a billing "
                      "grantor (prices are global).")
    @blp.alt_response(404, description=(
        "404 `Project '<slug>' not found.`: the project does not exist, OR the caller "
        "lacks billing on it. The two are byte-identical."))
    @blp.alt_response(422, description=(
        "422: a row fails validation (unknown key; `price_class` not "
        "'<model>|<normal|fast>|<tier>|<base|long>'; `currency` not three upper-case "
        "letters; `effective_from` without an offset or outside 2000-2999; an amount key "
        "unknown or an amount not an integer 0-1000000000; no amount at all), naming the "
        "row as `prices[<i>]`; `prices` empty or over 25 rows; `audit actor_sub must be "
        "the verified user id ...` (no verified identity, e.g. open local mode); "
        "`Idempotency-Key must be at most 255 bytes.`. Nothing is written."))
    @blp.alt_response(503, description=(
        "503: storage kept conflicting, an audit entry was refused, or the backend was "
        "unavailable. A cancelled write wrote nothing, but a 5xx can also follow a commit "
        "that landed: retry with the SAME Idempotency-Key (without one, a retry may add a "
        "duplicate batch)."))
    def post(self, data, slug):
        """Add 1-25 model price rows (global, insert-only, effective-dated, audited).
        Needs billing on this project AND a global admin who is a billing grantor.
        To change a price, POST a row with a later `effective_from`; a back-dated
        row is a correction. Every row is validated before any is written, and all
        rows commit together with one audit entry each, under this project.

        Honours `Idempotency-Key` (scoped to the caller); a replay answers 201 with
        the stored body, which omits `currency`, `per_mtok_minor` and
        `per_request_minor`. Re-read `GET` for those."""
        out = current_app.storage.create_model_prices(
            data["prices"], actor_sub=(current_identity() or {}).get("sub"), slug=slug,
            idempotency_key=idempotency_key_from_request(),
            serialize=withhold_money(_dump))
        if out.replay_body is not None:
            return jsonify(out.replay_body), out.replay_status
        return {"prices": out.result}
