"""Model prices (TELEM-3): the one HTTP surface over the global, insert-only,
effective-dated price table (``app/storage/model_prices.py``; DECISIONS.md
TELEM-1 "Pricing", H-P4 a).

* ``GET /projects/{slug}/model-prices`` -- the price rows, paged. Billing on the
  URL's project (``helpers.guard_money_blueprint``, the FIRST hook): a human
  manager or billing member. Everyone else (agents, staff, a bare global admin,
  API_KEYS mode, clients) gets the missing-project 404, byte for byte.
* There is NO write route. Prices are vendor list prices, global to the server,
  so no project's billing holder may change everyone's: the operator adds rows
  with ``flask model-prices-add``. With no POST there is also no Idempotency-Key
  record, so no stored replay body can ever carry an amount.
* The amounts and currency are ``money_field``s on ``ModelPriceOut``: absent,
  not null, if the strip ever has to act.
"""
from __future__ import annotations

from flask import current_app
from flask.views import MethodView
from flask_smorest import Blueprint

from ..helpers import guard_money_blueprint, list_page_response
from ..schemas import ModelPriceOut, ModelPriceQuery

blp = guard_money_blueprint(Blueprint(
    "model_prices", __name__, url_prefix="/api/v1/projects/<slug>",
    description=(
        "Model prices (TELEM-3): the global, effective-dated price table agent runs "
        "are priced from. Billing on the project only; read-only over HTTP."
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
