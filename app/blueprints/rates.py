"""Rates (BILLING-3): the HTTP surface over BILLING-2's insert-only,
effective-dated rate storage (``app/storage/rates.py``; the "rates (BILLING-2)"
block in ``app/storage/base.py``; ``BOARDS_DEEPDIVE.md`` §8.1; decisions H6-H8).

  * ``GET  /projects/{slug}/rates``                       the project's project/epic/task rates
  * ``POST /projects/{slug}/rates``                       set a project, epic or task rate -> 201
  * ``GET  /projects/{slug}/clients/{client_id}/rates``   the client's rates
  * ``POST /projects/{slug}/clients/{client_id}/rates``   set a client rate -> 201

WHO (H1, H6, 7dd9ba19). Every route needs billing on the URL's project
(``helpers.guard_money_blueprint``, the blueprint's FIRST hook, so it runs
before any body is parsed and before any storage call other than the billing
check itself): a HUMAN (``spec-humans``) whose membership is ``manager`` or
carries ``billing: true``, with the global group for the method (``read`` for a
GET, ``write`` for a POST). A bare global ``spec-admins``, an agent (admin or
not, whatever its membership says), ``API_KEYS`` mode and a non-member get the
404 a missing project gets, byte for byte. Only after that does anything read a
rate, a scope or a currency, so a currency 422 can never answer a caller who
has no billing.

A client rate prices work on EVERY project the client is attached to, so the
client routes additionally need (second hook, still before the body is parsed)
the client attached to the URL's project and billing (same ``perm``) on every
project it is attached to; otherwise ``404 Client not found.``, the body an
unknown or malformed client id gets. A client attached to no project has no
reachable rate route. The check is not fenced against a concurrent attach: a
rate written while another project is being attached is the same end state as
the rate landing just before the attach, which the attaching billing holder
accepted.

WHAT. Rates are insert-only: no PATCH, no DELETE. A change is a new rate with a
later ``effective_from`` (default: now, never retroactive); a back-dated one is
an audited correction. Every create writes exactly one audit entry in the same
transaction, with the verified caller's ``sub`` as the actor, so open local mode
(no identity) gets 422 on a create. Lists are paged (``limit``/``offset`` with
``X-Has-More``/``X-Total-Count``/``Link``), in one stable history order. Rate
RESOLUTION (which rate prices a slice) is not exposed here: it is BILLING-5's,
together with decision 3a39d3a6 (a rate whose currency does not match the priced
work's client is skipped).

IDEMPOTENCY. A POST honours ``Idempotency-Key`` (at most 255 bytes, else 422),
scoped to the caller and the scope. The record is written in the rate's own
transaction (under the URL's project), so a retry after a lost response replays
the original 201 instead of inserting a second rate; of two concurrent
same-key creates one inserts and the other replays it. A replay body is stored
with money WITHHELD for everyone (``idempotency.withhold_money``, b25d80dc): it
has no ``rate_kind``, ``amount_minor_per_hour`` or ``currency``. Re-read the
list for those. The same key with a different body replays the first body; it
is not compared.

MONEY. Every response goes through ``schemas.RateOut`` (``rate_kind``,
``amount_minor_per_hour`` and ``currency`` are ``money_field``s), which strips
them for a caller without billing on the URL's project even if a guard were
ever missed.
"""
from __future__ import annotations

from flask import current_app, jsonify, request
from flask.views import MethodView
from flask_smorest import Blueprint

from ..helpers import (
    caller_has_project_billing,
    current_identity,
    guard_money_blueprint,
    list_page_response,
)
from ..idempotency import idempotency_key_from_request, withhold_money
from ..schemas import ClientRateIn, ClientRateQuery, RateIn, RateOut, RateQuery
from ..storage import clients as CL
from ..storage.errors import NotFound

blp = guard_money_blueprint(Blueprint(
    "rates", __name__, url_prefix="/api/v1/projects/<slug>",
    description=(
        "Billing rates (BILLING-3): insert-only, effective-dated, audited. Billing "
        "on the project only (a manager or a billing member, human); everyone "
        "else gets the missing-project 404."
    ),
))

_LIST_HEADERS = {
    "X-Has-More": {
        "description": '"true" when more rows exist beyond this page. Follow `Link`; never '
                       "compute the next offset from `limit`.",
        "schema": {"type": "string", "enum": ["true", "false"]},
    },
    "X-Total-Count": {"description": "Rows matching the query, all pages.",
                      "schema": {"type": "string"}},
    "Link": {"description": 'Relative next-page link (rel="next"), present only when '
                            'X-Has-More is "true".', "schema": {"type": "string"}},
}

_RATE_OUT = RateOut()
_RATE_OUT_MANY = RateOut(many=True)

#: The error bodies every route can answer, for the OpenAPI document.
_NF_PROJECT = ("404 `Project '<slug>' not found.`: the project does not exist, OR the "
               "caller lacks billing on it (a bare global admin, any agent, a member "
               "without billing, API_KEYS mode). The two are byte-identical.")
_NF_CLIENT = ("404 `Client not found.`: the client id is unknown or malformed, is not "
              "attached to this project, or the caller lacks billing on another project "
              "the client is attached to. One body for all.")
_POST_422 = (
    "422: a field fails validation (unknown key; `rate_kind` not tracked, agent or "
    "status:<task status>; `amount_minor_per_hour` not an integer in range; `currency` "
    "not three upper-case letters; `effective_from` naive or outside 2000-2999); "
    "`Rate currency must be the client's currency.`; `This scope has no client, so a "
    "rate on it has no currency. ...` (set a client on it or on the project first); "
    "`audit actor_sub must be the verified user id ...` (no verified identity, e.g. "
    "open local mode); `Idempotency-Key must be at most 255 bytes.`")
_CLIENT_POST_422 = (
    "422: a field fails validation (unknown key; `rate_kind` not tracked, agent or "
    "status:<task status>; `amount_minor_per_hour` not an integer in range; `currency` "
    "not three upper-case letters; `effective_from` naive or outside 2000-2999); "
    "`Rate currency must be the client's currency.`; `audit actor_sub must be the "
    "verified user id ...` (no verified identity); `Idempotency-Key must be at most "
    "255 bytes.`")
_POST_503 = ("503: the rate was not saved (storage kept conflicting, or its audit entry "
             "was refused); nothing was written. Safe to retry, ideally with the same "
             "Idempotency-Key.")


def _client_perm() -> str:
    return "read" if request.method in ("GET", "HEAD") else "write"


@blp.before_request
def _client_scope_gate():
    """SECOND hook (after the money guard): a client route needs the client
    attached to the URL's project and billing on EVERY project it is attached
    to. Runs before the body is parsed; every denial is the unknown-client 404."""
    rule = request.url_rule
    if (request.method == "OPTIONS" and rule is not None
            and getattr(rule, "provide_automatic_options", False)):
        return None
    args = request.view_args or {}
    if "client_id" not in args:
        return None
    cid = CL.parse_client_id(args["client_id"])
    perm = _client_perm()
    slugs = [s for s, _pid in current_app.storage.list_client_projects(cid)]
    if args.get("slug") not in slugs:
        raise NotFound(CL.CLIENT_NOT_FOUND)
    for other in slugs:
        if not caller_has_project_billing(other, perm):
            raise NotFound(CL.CLIENT_NOT_FOUND)
    return None


def _dump(rate) -> dict:
    return _RATE_OUT.dump(rate)


def _page(rows, args):
    offset, limit = args["offset"], args["limit"]
    return list_page_response(_RATE_OUT_MANY, rows[offset:offset + limit + 1], args,
                              total=len(rows))


def _create(data: dict, *, slug: str | None, idem_slug: str):
    out = current_app.storage.create_rate(
        data, actor_sub=(current_identity() or {}).get("sub"), slug=slug,
        idempotency_key=idempotency_key_from_request(),
        idempotency_slug=idem_slug, serialize=withhold_money(_dump))
    if out.replay_body is not None:
        return jsonify(out.replay_body), out.replay_status
    return out.result


@blp.route("/rates")
class ProjectRates(MethodView):
    @blp.arguments(RateQuery, location="query")
    @blp.response(200, RateOut(many=True), headers=_LIST_HEADERS)
    @blp.alt_response(404, description=_NF_PROJECT)
    @blp.alt_response(422, description=(
        "422: a bad query value, or `scope_id needs scope_type.`"))
    def get(self, args, slug):
        """The project's project, epic and task rates (not its clients'), every one
        ever set, ordered by scope type, scope id, kind, then `effective_from`,
        `created_at`, `public_id`. Billing on the project only.

        The rate in force at a time T for one scope and kind is the newest
        `effective_from <= T` (ties: the newest `created_at`, then `public_id`).
        A malformed `scope_id` matches nothing (an empty page)."""
        rows = current_app.storage.list_rates(
            project=slug, scope_type=args.get("scope_type"),
            scope_id=args.get("scope_id"), rate_kind=args.get("rate_kind"))
        return _page(rows, args)

    @blp.arguments(RateIn)
    @blp.response(201, RateOut)
    @blp.alt_response(404, description=(
        _NF_PROJECT + " Also 404 `Project '<slug>' not found.` when scope_type is "
        "project and scope_id is not this project's public_id, and `Epic not found.` / "
        "`Task not found.` for an unknown or malformed epic or task id."))
    @blp.alt_response(422, description=_POST_422)
    @blp.alt_response(503, description=_POST_503)
    def post(self, data, slug):
        """Set a project, epic or task rate (managers and billing members only).
        Insert-only and audited: to change a rate, POST another. Its `currency` must
        be the currency of the scope's effective client (the task's, else its
        epic's, else the project's client).

        Honours `Idempotency-Key`; a replay answers 201 with the stored body, which
        omits `rate_kind`, `amount_minor_per_hour` and `currency`."""
        return _create(data, slug=slug, idem_slug=slug)


@blp.route("/clients/<client_id>/rates")
class ClientRates(MethodView):
    @blp.arguments(ClientRateQuery, location="query")
    @blp.response(200, RateOut(many=True), headers=_LIST_HEADERS)
    @blp.alt_response(404, description=_NF_PROJECT + " " + _NF_CLIENT)
    @blp.alt_response(422, description="422: a bad query value.")
    def get(self, args, slug, client_id):
        """Every rate ever set on the client, in the history order of
        `GET /projects/{slug}/rates`. Needs billing on EVERY project the client is
        attached to, this one included."""
        rows = current_app.storage.list_rates(
            client_id=CL.parse_client_id(client_id), rate_kind=args.get("rate_kind"))
        return _page(rows, args)

    @blp.arguments(ClientRateIn)
    @blp.response(201, RateOut)
    @blp.alt_response(404, description=_NF_PROJECT + " " + _NF_CLIENT)
    @blp.alt_response(422, description=_CLIENT_POST_422)
    @blp.alt_response(503, description=_POST_503)
    def post(self, data, slug, client_id):
        """Set a client rate: the fallback for all the client's work on every project
        it is attached to (a task, epic or project rate of the same kind wins). Needs
        billing on EVERY project the client is attached to. `currency` must be the
        client's currency.

        Honours `Idempotency-Key` (recorded under this URL's project); a replay
        answers 201 with the stored body, which omits `rate_kind`,
        `amount_minor_per_hour` and `currency`."""
        body = {**data, "scope_type": "client", "scope_id": CL.parse_client_id(client_id)}
        return _create(body, slug=None, idem_slug=slug)
