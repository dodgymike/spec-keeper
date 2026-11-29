"""ACCESS-11: money isolation on the shared server (decision H1, 2026-11-15).

Money, rate, time-entry, report and portal-billing data needs the ``billing``
permission held through membership of THAT project (role ``manager`` or an
explicit ``billing: true``). A bare global ``spec-admins`` token, and an admin
agent (a global admin with an ``admin`` membership and no billing grant), get the
response a non-member gets: a 404 byte-identical to a missing project.

No TIME/BILLING/PORTAL route exists yet, so this module proves the STRUCTURAL
part, which every one of those routes inherits:

* the own-time category (TIME-4): blueprints listed in ``_OWN_TIME_BLUEPRINTS``
  serve a person's OWN time without billing (human decision 2026-11-16) behind
  ``helpers.guard_own_time_blueprint``; they are walked by their own
  behavioural walk (every caller but a human member gets the missing-project
  404) and the only slug-less money routes allowed are listed exactly;
* the route walk: every registered route whose URL has a word (segments split on
  ``-``/``_``/``.``/camelCase) in ``helpers.MONEY_PATH_SEGMENTS`` is guarded (``guard_money_blueprint`` or
  ``money_route`` on every method) and is project-scoped (``<slug>``). It runs
  against the real app, so a new unguarded money route turns this file red;
* the blueprint registry: every blueprint is declared money or non-money, and a
  money blueprint carries the guard as its first hook;
* the schema-field tripwire: no Marshmallow field outside an explicit allow-list
  is named like an amount, rate, duration or time field, so a money FIELD added
  to an existing serializer (list rows, exports, feeds) turns this file red;
* the walk is not vacuous: an unguarded or half-guarded money route is caught;
* the behavioural walk: every money route, on every method, denies a global
  admin, an admin agent (also one a grantor gave billing), a billing member
  without the ``spec-humans`` marker (7dd9ba19) and a non-member with the
  missing-project 404, BEFORE
  the request body is parsed. Run on the real app (all money routes that exist)
  and on a stand-in app carrying one route of each guard form;
* the audit of today's surfaces that could carry money: the SPEC.md export
  (markdown and JSON), ``/events``, ``/changes``, ``/changes/head`` and ``/notes``
  carry no membership or billing data, and a JSON import carrying money keys
  stores none of them.

Runs on every backend in ``TEST_BACKENDS`` (Postgres + DynamoDB Local).
"""
from __future__ import annotations

import re
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from flask import Flask, jsonify
from flask.views import MethodView
from flask_smorest import Blueprint
from marshmallow import Schema, fields, post_dump

from app import helpers, schemas
from tests.test_membership_roles import (
    ADMIN,
    G_ADMIN,
    G_HUMAN,
    G_WRITE,
    GRANTOR,
    KID,
    _BACKENDS,
    _build,
    _setup,
    _tok,
)


# --------------------------------------------------------------------------- #
# Keys and tokens (same issuer/kid/audience as test_membership_roles._build)
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _patch_jwks(monkeypatch, rsa_key):
    algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    k = algo.to_jwk(rsa_key.public_key(), as_dict=True)
    k.update({"kid": KID, "use": "sig", "alg": "RS256"})
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: {"keys": [k]})
    helpers._reset_jwks_cache()
    yield
    helpers._reset_jwks_cache()


@pytest.fixture
def h(rsa_key):
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        # A global admin with NO membership of the project.
        "admin": _tok(rsa_key, ADMIN, [G_ADMIN]),
        # An admin agent: global admin AND an ``admin`` membership, no billing.
        "admin_agent": _tok(rsa_key, "admin-agent-member-sub", [G_ADMIN]),
        # An admin agent whose membership a grantor DID give billing (7dd9ba19:
        # still denied, it is not human).
        "billing_admin_agent": _tok(rsa_key, "admin-agent-billing-sub", [G_ADMIN]),
        "manager": _tok(rsa_key, "manager-sub", [G_WRITE, G_HUMAN]),
        # The manager's own membership, signed in WITHOUT the human marker.
        "manager_agent": _tok(rsa_key, "manager-sub", [G_WRITE]),
        "staff": _tok(rsa_key, "staff-sub", [G_WRITE, G_HUMAN]),
        "staff_billing": _tok(rsa_key, "staff-billing-sub", [G_WRITE, G_HUMAN]),
        "writer": _tok(rsa_key, "writer-sub", [G_WRITE, G_HUMAN]),
        "stranger": _tok(rsa_key, "stranger-sub", [G_WRITE, G_HUMAN]),
    }


# --------------------------------------------------------------------------- #
# Stand-in money routes: one per guard form. A fresh Blueprint per app, because
# Flask refuses a ``before_request`` added after a blueprint is registered.
# --------------------------------------------------------------------------- #
class _RateIn(Schema):
    amount = fields.Int(required=True)


def _money_blueprints():
    guarded_bp = helpers.guard_money_blueprint(Blueprint(
        # Not ``time-entries``: the real TIME-4 route owns that URL now.
        "t_time", __name__, url_prefix="/api/v1/projects/<slug>/timesheets"))

    @guarded_bp.route("")
    class TimeEntries(MethodView):
        @guarded_bp.arguments(_RateIn)
        def post(self, data, slug):
            return jsonify({"amount": data["amount"]}), 201

        def get(self, slug):
            return jsonify([{"minutes": 30, "person": "x"}])

    # Not ``rates``: the real BILLING-3 route owns that URL now.
    decorated_bp = Blueprint("t_rates", __name__,
                             url_prefix="/api/v1/projects/<slug>/rate-cards")

    @decorated_bp.route("")
    class Rates(MethodView):
        @helpers.money_route()
        def get(self, slug):
            return jsonify([{"rate": 100}])

        @helpers.money_route()
        @decorated_bp.arguments(_RateIn)
        def post(self, data, slug):
            return jsonify({"rate": data["amount"]}), 201

    # A view that answers OPTIONS itself: the blueprint guard must cover it.
    options_bp = helpers.guard_money_blueprint(Blueprint(
        "t_portal", __name__, url_prefix="/api/v1/projects/<slug>/portal"))

    @options_bp.route("/<int:cid>")
    class PortalSettings(MethodView):
        def get(self, slug, cid):
            return jsonify({"show_amounts": True, "cid": cid})

        def options(self, slug, cid):
            return jsonify({"leak": "portal"})

    return guarded_bp, decorated_bp, options_bp


def _app_with_money_routes(backend, **kw):
    app = _build(backend, **kw)
    for bp in _money_blueprints():
        app.register_blueprint(bp)
    return app


@pytest.fixture(params=_BACKENDS)
def backend(request):
    return request.param


@pytest.fixture
def app_on(backend):
    app = _app_with_money_routes(backend, enforced=True)
    yield app
    app._teardown()


@pytest.fixture
def app_off(backend):
    app = _app_with_money_routes(backend, enforced=False)
    yield app
    app._teardown()


def _project(c, h):
    """``_setup``'s project plus an enrolled admin agent (admin membership) and
    an admin agent a grantor gave billing (7dd9ba19: it must still be denied)."""
    slug = _setup(c, h)
    for body in ({"principal_sub": "admin-agent-member-sub", "role": "admin"},
                 {"principal_sub": "admin-agent-billing-sub", "role": "admin",
                  "billing": True}):
        r = c.post(f"/api/v1/projects/{slug}/members", json=body, headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    return slug


def _norm(resp, slug):
    return resp.get_data().replace(slug.encode(), b"S")


#: ``test_membership_roles._build`` adds the ACCESS-4 probes. ``/_t/billing`` and
#: ``/_t/billing-w`` are test-only money routes that call
#: ``require_project_billing`` inline: the structural walk skips them (they are
#: not app code), the behavioural walk still runs them. ``/_t/has-billing``
#: returns the billing PREDICATE to any reader, so it is not a money route.
_TEST_PROBES = frozenset({"t_billing", "t_billing_w"})
_NOT_MONEY_PROBES = frozenset({"t_has_billing"})


def _money_rules(app, *, include_probes=True):
    return [r for r in app.url_map.iter_rules() if helpers.is_money_rule(r)
            and r.endpoint not in _NOT_MONEY_PROBES
            and (include_probes or r.endpoint not in _TEST_PROBES)]


_CONVERTER_SAMPLES = {"int": "1", "float": "1.0", "uuid": str(uuid.UUID(int=1))}


def _url(rule, slug):
    """A concrete URL that ROUTES to ``rule``: ``<slug>`` -> slug, a typed
    converter -> a value it accepts (a routing 404 must never stand in for the
    guard's 404), anything else -> x."""
    def sub(m):
        conv, _, name = m.group(1).rpartition(":")
        if name == "slug":
            return slug
        conv = conv.split("(")[0]
        if conv == "any":
            return m.group(1).split("(")[1].split(",")[0].strip(" '\")")
        return _CONVERTER_SAMPLES.get(conv, "x")
    url = re.sub(r"<([^>]+)>", sub, rule.rule)
    return url


def _walk_methods(rule):
    """The methods a caller can reach: HEAD rides on GET, and OPTIONS counts
    only when the view answers it itself."""
    methods = set(rule.methods or ()) - {"HEAD"}
    if getattr(rule, "provide_automatic_options", False):
        methods.discard("OPTIONS")
    return sorted(methods)


#: Every caller a money route must refuse. ``billing_admin_agent`` and
#: ``manager_agent`` hold billing in their STORED membership but lack the human
#: marker (7dd9ba19), so this walk proves the use-time rule on every money route.
_DENIED = ("admin", "admin_agent", "billing_admin_agent", "manager_agent",
           "stranger", "staff", "writer")


def _assert_every_money_route_denies(app, c, h, slug):
    """Every money rule, every method: each non-billing caller gets the 404 a
    missing project gets, byte for byte, even with a body that would fail
    validation (the guard runs before parsing). Returns the rules walked."""
    ghost = "ghost-" + uuid.uuid4().hex[:8]
    # The reference body is the STORAGE adapter's own missing-project 404, not
    # the guard's, so adapter/guard message drift is caught too.
    reference = c.get(f"/api/v1/projects/{ghost}/tasks", headers=h["grantor"])
    assert reference.status_code == 404
    rules = [r for r in _money_rules(app) if not _is_listed_own_time(app, r)
             and not _is_listed_portal(app, r)]
    for rule in rules:
        url_real, url_ghost = _url(rule, slug), _url(rule, ghost)
        # The URL really routes to this rule (no werkzeug routing 404).
        adapter = app.url_map.bind("localhost")
        assert adapter.match(url_ghost, method="GET" if "GET" in rule.methods
                             else sorted(rule.methods)[0])[0] == rule.endpoint
        for method in _walk_methods(rule):
            def send(url, headers, method=method):
                kw = {"json": {"bogus": "x" * 5}} if method not in ("GET", "OPTIONS") else {}
                return c.open(url, method=method, headers=headers, **kw)
            missing = send(url_ghost, h["grantor"])
            assert missing.status_code == 404, (rule.rule, method)
            assert _norm(missing, ghost) == _norm(reference, ghost), (rule.rule, method)
            for who in _DENIED:
                denied = send(url_real, h[who])
                assert denied.status_code == 404, (rule.rule, method, who)
                assert _norm(denied, slug) == _norm(missing, ghost), (rule.rule, method, who)
    return rules


def _is_listed_own_time(app, rule) -> bool:
    """A rule whose blueprint is LISTED in ``_OWN_TIME_BLUEPRINTS`` and carries
    the own-time guard as its first hook. An own-time guard on any other
    blueprint does not count, so it cannot be used to slip a money route past
    the billing walk without editing this file."""
    bp_name = rule.endpoint.rpartition(".")[0]
    return bp_name in _OWN_TIME_BLUEPRINTS and helpers.is_own_time_guarded(app, rule)


def _is_listed_portal(app, rule) -> bool:
    """PORTAL-2: a rule whose blueprint is LISTED in ``_CLIENT_PORTAL_BLUEPRINTS``
    and carries the client-portal guard as its first hook (same rule as
    ``_is_listed_own_time``: the guard on any other blueprint does not count)."""
    bp_name = rule.endpoint.rpartition(".")[0]
    return bp_name in _CLIENT_PORTAL_BLUEPRINTS and helpers.is_client_portal_guarded(app, rule)


def _assert_every_portal_route_denies_non_clients(app, c, h, slug):
    """PORTAL-2: every portal rule, every method, answers EVERY non-client
    token (global admins, admin agents, billing holders, managers, staff,
    writers, strangers, the grantor) with the unknown-URL 404, byte for byte,
    even with a body that would fail validation (the guard runs before
    parsing); no token is 401. Returns the rules walked."""
    unknown = c.get(f"/api/v1/no-such-route-{uuid.uuid4().hex}", headers=h["grantor"])
    assert unknown.status_code == 404
    rules = [r for r in _money_rules(app) if _is_listed_portal(app, r)]
    for rule in rules:
        url = _url(rule, slug)
        for method in _walk_methods(rule):
            kw = {"json": {"bogus": "x" * 5}} if method not in ("GET", "OPTIONS") else {}
            for who in _DENIED + ("grantor",):
                r = c.open(url, method=method, headers=h[who], **kw)
                assert r.status_code == 404, (rule.rule, method, who, r.status_code)
                assert r.get_data() == unknown.get_data(), (rule.rule, method, who)
            assert c.open(url, method=method, **kw).status_code == 401, (rule.rule, method)
    return rules


_HUMAN = "spec-humans"


def _assert_every_own_time_route_denies(app, c, h, slug, rsa_key):
    """The own-time twin of the billing walk (TIME-4). On a project route every
    caller who is not a HUMAN MEMBER gets the missing-project 404, byte for byte,
    before the body is parsed: global admins (human or not, no membership),
    admin agents, non-human members (agents signed in to a manager's or staff
    membership) and human non-members. On a slug-less route (the caller's own
    data, no project) a non-human gets 403 and no data, and no token gets 401."""
    ghost = "ghost-" + uuid.uuid4().hex[:8]
    reference = c.get(f"/api/v1/projects/{ghost}/tasks", headers=h["grantor"])
    assert reference.status_code == 404
    callers = {k: h[k] for k in ("admin", "admin_agent", "billing_admin_agent",
                                 "manager_agent") if k in h}
    callers.update({
        "human_global_admin": _tok(rsa_key, ADMIN, [G_ADMIN, _HUMAN]),
        "human_stranger": _tok(rsa_key, "stranger-sub", [G_WRITE, _HUMAN]),
        "agent_on_staff": _tok(rsa_key, "staff-sub", [G_WRITE]),
        "agent_on_manager": _tok(rsa_key, "manager-sub", [G_WRITE]),
        "agent_on_billing": _tok(rsa_key, "staff-billing-sub", [G_WRITE]),
    })
    non_human = ("admin", "admin_agent", "agent_on_staff", "agent_on_manager")
    rules = [r for r in _money_rules(app) if _is_listed_own_time(app, r)]
    assert rules, "the own-time walk walked nothing"
    for rule in rules:
        for method in _walk_methods(rule):
            def send(url, headers, method=method):
                kw = {"json": {"bogus": "x" * 5}} if method not in ("GET", "OPTIONS") else {}
                return c.open(url, method=method, headers=headers or {}, **kw)
            if "<slug>" not in rule.rule:
                url = _url(rule, slug)
                assert send(url, None).status_code == 401, (rule.rule, method)
                for who in non_human:
                    r = send(url, callers[who])
                    assert r.status_code == 403, (rule.rule, method, who)
                    for leak in (b"running", b"stopped", b"principal_sub"):
                        assert leak not in r.get_data(), (rule.rule, method, who)
                continue
            missing = send(_url(rule, ghost), h["grantor"])
            assert missing.status_code == 404, (rule.rule, method)
            assert _norm(missing, ghost) == _norm(reference, ghost), (rule.rule, method)
            for who, hdr in callers.items():
                denied = send(_url(rule, slug), hdr)
                assert denied.status_code == 404, (rule.rule, method, who)
                assert _norm(denied, slug) == _norm(missing, ghost), (rule.rule, method, who)
    return rules


def test_an_own_time_guard_counts_only_first_and_only_when_listed():
    app = Flask(__name__)
    late = Blueprint("timers", __name__, url_prefix="/api/v1/projects/<slug>/timers")
    late.before_request(lambda: None)  # a hook AHEAD of the own-time guard
    helpers.guard_own_time_blueprint(late)

    @late.route("")
    class Late(MethodView):
        def get(self, slug):
            return "{}"

    unlisted = helpers.guard_own_time_blueprint(
        Blueprint("t_unlisted", __name__, url_prefix="/api/v1/projects/<slug>/rates"))

    @unlisted.route("")
    class Unlisted(MethodView):
        def get(self, slug):
            return "{}"

    for bp in (late, unlisted):
        app.register_blueprint(bp)
    verdict = {r.rule: (helpers.is_own_time_guarded(app, r), _is_listed_own_time(app, r))
               for r in _money_rules(app)}
    assert verdict == {
        "/api/v1/projects/<slug>/timers": (False, False),
        "/api/v1/projects/<slug>/rates": (True, False),
    }
    # Neither is a money-guarded route either: the structural walk flags both.
    assert not any(helpers.is_money_guarded(app, r) for r in _money_rules(app))


# =========================================================================== #
# The route walk: structural enforcement on the REAL app.
# =========================================================================== #
def test_every_money_route_in_the_app_is_guarded_and_project_scoped(backend):
    app = _build(backend)
    try:
        rules = _money_rules(app, include_probes=False)
        unguarded = [r.rule for r in rules if not helpers.is_money_guarded(app, r)
                     and not _is_listed_own_time(app, r) and not _is_listed_portal(app, r)]
        assert unguarded == [], (
            "Money/time/report routes without the ACCESS-11 guard. Register the "
            "blueprint with helpers.guard_money_blueprint, or decorate every "
            f"method with helpers.money_route: {unguarded}")
        unscoped = [r.rule for r in rules if "/projects/<slug>" not in r.rule
                    and r.rule not in _SLUGLESS_OWN_TIME_RULES | _SLUGLESS_PORTAL_RULES]
        assert unscoped == [], f"Money routes must be project-scoped: {unscoped}"
        # The slug-less allow-list is exact: an entry that no longer exists, or
        # one that lost the own-time guard, fails here too.
        slugless = {r.rule for r in rules if "/projects/<slug>" not in r.rule
                    and not _is_listed_portal(app, r)}
        assert slugless == _SLUGLESS_OWN_TIME_RULES, slugless
        # PORTAL-2: the portal rules are exact, and all carry the portal guard.
        portal_bps = {r.rule for r in app.url_map.iter_rules()
                      if r.endpoint.rpartition(".")[0] in _CLIENT_PORTAL_BLUEPRINTS}
        assert portal_bps == _PORTAL_RULES, portal_bps
        assert {r.rule for r in rules if _is_listed_portal(app, r)} == _PORTAL_RULES
        assert all(_is_listed_own_time(app, r) for r in rules if r.rule in slugless)
        # The own-time rules are exact too: every rule of a listed blueprint.
        own_bps = {r.rule for r in app.url_map.iter_rules()
                   if r.endpoint.rpartition(".")[0] in _OWN_TIME_BLUEPRINTS}
        assert own_bps == _OWN_TIME_RULES, own_bps
        assert {r.rule for r in rules if _is_listed_own_time(app, r)} == _OWN_TIME_RULES
    finally:
        app._teardown()


def test_every_money_route_in_the_app_denies_admins_like_a_missing_project(backend, h, rsa_key):
    """Behavioural twin of the walk above, over whatever money routes exist."""
    app = _build(backend)
    try:
        c = app.test_client()
        slug = _project(c, h)
        walked = _assert_every_money_route_denies(app, c, h, slug)
        own = _assert_every_own_time_route_denies(app, c, h, slug, rsa_key)
        portal = _assert_every_portal_route_denies_non_clients(app, c, h, slug)
        # Together the three walks cover every money route in the app.
        assert ({r.rule for r in walked} | {r.rule for r in own} | {r.rule for r in portal}
                == {r.rule for r in _money_rules(app)})
    finally:
        app._teardown()


def test_the_walk_catches_an_unguarded_or_half_guarded_money_route():
    app = Flask(__name__)
    open_bp = Blueprint("t_open", __name__, url_prefix="/api/v1/projects/<slug>/reports")

    @open_bp.route("")
    class Open(MethodView):
        def get(self, slug):
            return "{}"

    half_bp = Blueprint("t_half", __name__, url_prefix="/api/v1/projects/<slug>/timers")

    @half_bp.route("")
    class Half(MethodView):
        @helpers.money_route()
        def get(self, slug):
            return "{}"

        def post(self, slug):
            return "{}"

    plain = Blueprint("t_plain", __name__)
    plain.add_url_rule("/api/v1/projects/<slug>/portal/<cid>", "portal",
                       lambda slug, cid: "{}")
    plain.add_url_rule("/api/v1/projects/<slug>/billing/ok", "billing_ok",
                       helpers.money_route()(lambda slug: "{}"))
    plain.add_url_rule("/api/v1/projects/<slug>/notes-on-tasks", "not_money",
                       lambda slug: "{}")
    opts_bp = Blueprint("t_opts", __name__, url_prefix="/api/v1/projects/<slug>/invoices")

    @opts_bp.route("")
    class Opts(MethodView):
        @helpers.money_route()
        def get(self, slug):
            return "{}"

        def options(self, slug):  # answers OPTIONS itself, unguarded
            return "{}"

        def head(self, slug):  # explicit HEAD, unguarded
            return ""

    late_bp = Blueprint("t_late", __name__, url_prefix="/api/v1/projects/<slug>/hours")
    late_bp.before_request(lambda: None)  # a hook AHEAD of the guard
    helpers.guard_money_blueprint(late_bp)

    @late_bp.route("")
    class Late(MethodView):
        def get(self, slug):
            return "{}"

    for bp in (open_bp, half_bp, plain, opts_bp, late_bp):
        app.register_blueprint(bp)

    verdict = {r.rule: helpers.is_money_guarded(app, r) for r in _money_rules(app)}
    assert verdict == {
        "/api/v1/projects/<slug>/reports": False,
        "/api/v1/projects/<slug>/timers": False,
        "/api/v1/projects/<slug>/portal/<cid>": False,
        "/api/v1/projects/<slug>/billing/ok": True,
        "/api/v1/projects/<slug>/invoices": False,
        "/api/v1/projects/<slug>/hours": False,
    }


def test_no_existing_route_is_a_money_route_today(backend):
    """The audit result as of ACCESS-11. When a TIME/BILLING/PORTAL route lands
    this list grows; update it, the two walks above already cover the route.
    It also proves the word matcher has no false positive on today's routes."""
    app = _build(backend)
    try:
        # TIME-4: the own-time routes (see _OWN_TIME_RULES); BILLING-3: rates.
        assert {r.rule for r in _money_rules(app, include_probes=False)} == (
            _OWN_TIME_RULES | _RATE_RULES | _PORTAL_RULES | _CLIENT_SETTINGS_RULES)
    finally:
        app._teardown()


#: Every blueprint the app registers, classified. A new blueprint must be added
#: here on purpose: to ``_MONEY_BLUEPRINTS`` (and then registered through
#: ``helpers.guard_money_blueprint``), or to ``_NON_MONEY_BLUEPRINTS`` after
#: checking it serves no amount, rate, per-person time, report or portal data.
#: This is the classification by DECLARATION; the URL word walk is the backstop
#: for a money route added to an existing blueprint.
#: "rates" (BILLING-3): every rate route, billing on the URL project only.
#: "model_prices" (TELEM-3): the billing-only read of the global price table.
_MONEY_BLUEPRINTS: frozenset[str] = frozenset({"rates", "model_prices"})
_NON_MONEY_BLUEPRINTS = frozenset({
    # "clients" (CLIENT-3): names and currencies, no amounts. Its one money-adjacent
    # field, ProjectClientOut.portal_settings, is a schemas.money_field, stripped
    # for callers without billing (4410e910; see the field tripwire below and
    # tests/test_clients_api.py); its global routes have no <slug>, so a blueprint
    # money guard would 404 them for everyone.
    "admin", "agents", "api-docs", "chains", "clients", "enroll", "epics", "health",
    "jira_config", "jira_sync_retry", "locks", "log", "me", "members", "ports",
    "projects", "reservations", "signup", "tasks",
    # "telemetry" (TELEM-2): agent-run INGESTION, agents only. Its write
    # response, AgentRunWriteOut, is {run_id, seq, status, applied,
    # prompt_stored}. CCPLUGIN-12/13 added the reads (human project members,
    # helpers.require_run_reader); every token count, cost, prompt datum,
    # human-wait time and run owner they serve is a money_field on a
    # BillingGatedSchema (AgentRunOut, AgentRunSummaryRowOut, AgentRunCostOut),
    # so the strip, not the route, keeps money from a reader without billing.
    "telemetry",
    # "milestones", "sprints" (SPRINT-4): plan entities (keys, names, dates, state).
    # No amount, rate or per-person time; progress counts (SPRINT-10) are task
    # counts, and billing by sprint (SPRINT-20) lives in the reports blueprint.
    "milestones", "sprints",
})


#: TIME-4: blueprints that serve a person's OWN time (human decision 2026-11-16:
#: staff see and book their own time without billing; everyone else's entries
#: need billing, decided per request by ``helpers.caller_has_project_billing``).
#: They are registered through ``helpers.guard_own_time_blueprint`` (verified
#: sub, ``spec-humans``, membership of ``<slug>``, no global-admin bypass, the
#: missing-project 404) instead of the billing-only money guard, and are walked
#: by ``_assert_every_own_time_route_denies`` below plus tests/test_timers_api.py
#: (own rows only; others' only with billing). Adding a name here is a security
#: decision: it needs the security gate.
#: BILLING-5 "reports": a report without billing is the caller's OWN tracked
#: time only (no money, no status, no per-person grouping, see
#: tests/test_reports_api.py); with billing it is everything. Same gate as
#: "timers", so it is listed here rather than behind the billing-only guard.
_OWN_TIME_BLUEPRINTS = frozenset({"timers", "reports"})
#: PORTAL-2: blueprints registered through ``helpers.guard_client_portal_blueprint``
#: (a VERIFIED client token only; everyone else the unknown-URL 404). ``portal``
#: is a money word, so every rule is a money rule; walked by
#: ``_assert_every_portal_route_denies_non_clients``. A client never holds
#: billing, so any time or money a portal route shows a client is that route's
#: own H3 decision (a manager's per-client opt-in, PORTAL-3) and is tested in
#: tests/test_portal*.py. Adding a name here, or a rule below, needs the
#: security gate.
_CLIENT_PORTAL_BLUEPRINTS = frozenset({"portal"})
_PORTAL_RULES = frozenset({
    "/api/v1/portal/projects",
    "/api/v1/portal/projects/<slug>",
    "/api/v1/portal/projects/<slug>/tasks",
    "/api/v1/portal/projects/<slug>/epics",
    "/api/v1/portal/projects/<slug>/tasks/<task_id>",
    "/api/v1/portal/projects/<slug>/tasks/<task_id>/relations",
    "/api/v1/portal/projects/<slug>/tasks/<task_id>/status-history",
    "/api/v1/portal/projects/<slug>/tasks/<task_id>/comments",
    "/api/v1/portal/projects/<slug>/tasks/<task_id>/approvals",
    # PORTAL-3: the opted-in client billing summary (H3; tests/test_portal_billing.py).
    "/api/v1/portal/projects/<slug>/billing",
})
#: PORTAL-3: the H3 opt-in setter on the (non-money) clients blueprint, guarded
#: per method with ``money_route("write")`` (billing on the URL project; the
#: route also requires billing on every project the client is attached to).
_CLIENT_SETTINGS_RULES = frozenset({
    "/api/v1/projects/<slug>/clients/<client_id>/portal-settings",
})
#: The one slug-less portal rule: the client's own projects list.
_SLUGLESS_PORTAL_RULES = frozenset({"/api/v1/portal/projects"})
#: BILLING-3: the rate routes (blueprint "rates", ``guard_money_blueprint``).
_RATE_RULES = frozenset({
    "/api/v1/projects/<slug>/rates",
    "/api/v1/projects/<slug>/clients/<client_id>/rates",
    # TELEM-3: the billing-only model price table (same guard as rates).
    "/api/v1/projects/<slug>/model-prices",
})
#: The only money-word routes allowed without ``<slug>``: they serve the
#: verified caller's own data and nothing else (``GET /me/timer``: the caller's
#: one running timer, H9). Exact: the structural walk fails on any drift.
#: BILLING-5 ``GET /reports``: the caller's own tracked time across their
#: memberships, or with money only for projects ``helpers.declare_money_projects``
#: verified billing on (every one of them).
_SLUGLESS_OWN_TIME_RULES = frozenset({"/api/v1/me/timer", "/api/v1/me/timer/stop",
                                      "/api/v1/reports"})
#: EVERY route the own-time blueprints may carry, exactly. A route added to a
#: listed blueprint inherits "any human member, no billing", so it must be added
#: here on purpose, and that edit needs the security gate (a billing route
#: belongs on a ``guard_money_blueprint`` blueprint instead).
_OWN_TIME_RULES = frozenset({
    "/api/v1/me/timer",
    "/api/v1/me/timer/stop",
    "/api/v1/projects/<slug>/tasks/<task_id>/timer",
    "/api/v1/projects/<slug>/time-entries",
    "/api/v1/projects/<slug>/time-entries/<entry_id>",
    "/api/v1/projects/<slug>/time-entries/<entry_id>/stop",
    # BILLING-5
    "/api/v1/projects/<slug>/reports",
    "/api/v1/reports",
})


def test_every_blueprint_is_classified_money_or_not(backend):
    app = _build(backend)
    try:
        names = set(app.blueprints)
        assert not (_OWN_TIME_BLUEPRINTS & (_MONEY_BLUEPRINTS | _NON_MONEY_BLUEPRINTS))
        assert not (_CLIENT_PORTAL_BLUEPRINTS & (_MONEY_BLUEPRINTS | _NON_MONEY_BLUEPRINTS
                                                 | _OWN_TIME_BLUEPRINTS))
        for name in _CLIENT_PORTAL_BLUEPRINTS:
            bp = app.blueprints[name]
            assert getattr(bp, helpers._PORTAL_GUARD_ATTR, False), name
            hooks = app.before_request_funcs.get(name) or []
            assert hooks and hooks[0] is getattr(bp, helpers._PORTAL_GUARD_HOOK_ATTR), name
        for name in _OWN_TIME_BLUEPRINTS:
            bp = app.blueprints[name]
            assert getattr(bp, helpers._TIME_GUARD_ATTR, False), name
            hooks = app.before_request_funcs.get(name) or []
            assert hooks and hooks[0] is getattr(bp, helpers._TIME_GUARD_HOOK_ATTR), name
        unclassified = (names - _MONEY_BLUEPRINTS - _NON_MONEY_BLUEPRINTS - _OWN_TIME_BLUEPRINTS
                        - _CLIENT_PORTAL_BLUEPRINTS)
        assert unclassified == set(), (
            "Classify each new blueprint in tests/test_money_isolation.py "
            f"(_MONEY_BLUEPRINTS or _NON_MONEY_BLUEPRINTS): {sorted(unclassified)}")
        for name in _MONEY_BLUEPRINTS:
            bp = app.blueprints[name]
            assert getattr(bp, helpers._MONEY_GUARD_ATTR, False), name
            hooks = app.before_request_funcs.get(name) or []
            assert hooks and hooks[0] is getattr(bp, helpers._MONEY_GUARD_HOOK_ATTR), name
    finally:
        app._teardown()


@pytest.mark.parametrize("segment", [
    "rates", "rate-cards", "time-entries", "time_entry", "TimeSheet", "timesheet",
    "hours", "billing-summary", "billing.<fmt>", "<cid>-billing", "Billing",
    "costs", "expenses", "payments", "worklogs", "budget", "estimates", "pricing",
    "<any(hours, days):unit>", "client-portal", "reports", "invoice",
])
def test_word_matcher_catches_money_names(segment):
    app = Flask(__name__)
    app.add_url_rule(f"/api/v1/projects/<slug>/{segment}", "x", lambda **kw: "")
    assert helpers.is_money_rule(next(r for r in app.url_map.iter_rules()
                                      if r.endpoint == "x"))


@pytest.mark.parametrize("segment", [
    "tasks", "changes", "chain-runs", "claim-next", "project-folders", "export",
    "<path:resource>", "notes",
])
def test_word_matcher_ignores_non_money_names(segment):
    app = Flask(__name__)
    app.add_url_rule(f"/api/v1/projects/<slug>/{segment}", "x", lambda **kw: "")
    assert not helpers.is_money_rule(next(r for r in app.url_map.iter_rules()
                                          if r.endpoint == "x"))


def test_explicit_perm_can_only_raise_the_requirement():
    assert helpers._money_perm_for_method("POST", "read") == "write"
    assert helpers._money_perm_for_method("GET", "write") == "write"
    assert helpers._money_perm_for_method("GET", None) == "read"
    assert helpers._money_perm_for_method("DELETE", None) == "write"
    with pytest.raises(ValueError):
        helpers.money_route("billing")
    with pytest.raises(ValueError):
        helpers.guard_money_blueprint(Blueprint("t_bad", __name__), perm="nope")


# =========================================================================== #
# Both guard forms, on both backends.
# =========================================================================== #
_ROUTES = ("timesheets", "rate-cards")


def test_stand_in_money_routes_deny_every_non_billing_caller(app_on, h):
    c = app_on.test_client()
    slug = _project(c, h)
    walked = _assert_every_money_route_denies(app_on, c, h, slug)
    assert {r.rule for r in walked} == {
        f"/api/v1/projects/<slug>/{p}" for p in _ROUTES} | {
        "/_t/billing/<slug>", "/_t/billing-w/<slug>",
        "/api/v1/projects/<slug>/portal/<int:cid>"} | _RATE_RULES | _CLIENT_SETTINGS_RULES
    assert all(helpers.is_money_guarded(app_on, r) for r in walked
               if r.endpoint not in _TEST_PROBES)


def test_a_view_defined_options_handler_is_guarded(app_on, h):
    c = app_on.test_client()
    slug = _project(c, h)
    for who in ("admin", "admin_agent", "manager_agent", "stranger"):
        r = c.open(f"/api/v1/projects/{slug}/portal/1", method="OPTIONS", headers=h[who])
        assert r.status_code == 404 and b"leak" not in r.get_data(), who
    r = c.open(f"/api/v1/projects/{slug}/portal/1", method="OPTIONS", headers=h["manager"])
    assert r.status_code == 200


@pytest.mark.parametrize("route", _ROUTES)
def test_billing_members_reach_the_money(app_on, h, route):
    c = app_on.test_client()
    slug = _project(c, h)
    url = f"/api/v1/projects/{slug}/{route}"
    for who in ("manager", "staff_billing"):
        assert c.get(url, headers=h[who]).status_code == 200, who
        assert c.post(url, json={"amount": 5}, headers=h[who]).status_code == 201, who
    # Billing holders still get normal validation once past the guard.
    assert c.post(url, json={"bogus": 1}, headers=h["manager"]).status_code == 422


@pytest.mark.parametrize("route", _ROUTES)
def test_no_grant_lets_an_admin_agent_in(app_on, h, rsa_key, route):
    """7dd9ba19 (human decision 2026-11-19): admin agents never hold billing."""
    c = app_on.test_client()
    slug = _project(c, h)
    url = f"/api/v1/projects/{slug}/{route}"
    # The admin agent cannot grant itself billing (not a billing grantor).
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": "admin-agent-member-sub", "role": "admin",
                     "billing": True}, headers=h["admin_agent"])
    assert r.status_code == 403
    assert c.get(url, headers=h["admin_agent"]).status_code == 404
    # A grantor-made grant does not let it in either: it is not human.
    for method in ("get", "post"):
        r = getattr(c, method)(url, json={"amount": 5}, headers=h["billing_admin_agent"])
        assert r.status_code == 404, method
    # The marker is what decides: the same sub, marked human, reaches the money.
    human = _tok(rsa_key, "admin-agent-billing-sub", [G_ADMIN, G_HUMAN])
    assert c.get(url, headers=human).status_code == 200


@pytest.mark.parametrize("route", _ROUTES)
def test_isolation_off_does_not_open_the_money(app_off, h, route):
    c = app_off.test_client()
    slug = _project(c, h)
    url = f"/api/v1/projects/{slug}/{route}"
    for who in ("admin", "admin_agent", "billing_admin_agent", "manager_agent", "stranger"):
        assert c.get(url, headers=h[who]).status_code == 404, who
    assert c.get(url, headers=h["manager"]).status_code == 200


@pytest.mark.parametrize("route", _ROUTES)
def test_money_routes_need_a_token(app_on, h, route):
    c = app_on.test_client()
    slug = _project(c, h)
    assert c.get(f"/api/v1/projects/{slug}/{route}").status_code == 401


def test_blueprint_guard_lets_cors_preflight_through(app_on, h):
    c = app_on.test_client()
    slug = _project(c, h)
    r = c.open(f"/api/v1/projects/{slug}/timesheets", method="OPTIONS")
    assert r.status_code == 200 and b"minutes" not in r.get_data()


@pytest.mark.parametrize("route", _ROUTES)
def test_api_keys_mode_denies_and_open_mode_allows(backend, route):
    ak = _app_with_money_routes(backend, enforced=False, cognito=False, api_keys=["k1"])
    try:
        c = ak.test_client()
        hk = {"Authorization": "Bearer k1"}
        assert c.post("/api/v1/projects", json={"slug": "mk", "name": "M"},
                      headers=hk).status_code == 201
        assert c.get(f"/api/v1/projects/mk/{route}", headers=hk).status_code == 404
        assert c.get(f"/api/v1/projects/ghost/{route}", headers=hk).get_data().replace(
            b"ghost", b"S") == c.get(f"/api/v1/projects/mk/{route}",
                                     headers=hk).get_data().replace(b"mk", b"S")
    finally:
        ak._teardown()
    op = _app_with_money_routes(backend, enforced=False, cognito=False)
    try:
        c = op.test_client()
        assert c.post("/api/v1/projects", json={"slug": "mo", "name": "M"}).status_code == 201
        assert c.get(f"/api/v1/projects/mo/{route}").status_code == 200
    finally:
        op._teardown()


# =========================================================================== #
# Audit of today's surfaces: nothing carries membership or billing data.
# =========================================================================== #
def test_export_and_change_feeds_carry_no_membership_or_billing(app_on, h):
    """Granting and revoking billing writes no event or change entry, and the
    SPEC.md export has no membership section, so an admin agent that reads
    them learns nothing about who holds money access."""
    c = app_on.test_client()
    slug = _project(c, h)
    r = c.post(f"/api/v1/projects/{slug}/tasks", json={"title": "t"}, headers=h["grantor"])
    assert r.status_code == 201, r.get_json()
    for billing in (True, False):
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": "staff-sub", "role": "staff", "billing": billing},
                   headers=h["grantor"])
        assert r.status_code == 200, r.get_json()
    for path in ("events", "changes", "changes/head", "notes", "export",
                 "export?format=json"):
        r = c.get(f"/api/v1/projects/{slug}/{path}", headers=h["admin_agent"])
        assert r.status_code == 200, path
        text = r.get_data(as_text=True)
        for needle in ("billing", "staff-sub", "manager-sub", "principal_sub"):
            assert needle not in text, (path, needle)


# =========================================================================== #
# Field tripwire: money arriving as a FIELD of an existing serializer.
# =========================================================================== #
#: Words that mark a field as money or per-person time, beyond the route words.
_MONEY_FIELD_WORDS = helpers.MONEY_PATH_SEGMENTS | {
    "minutes", "minute", "duration", "durations", "seconds", "elapsed", "spent",
    # CCPLUGIN-12 (from the TELEM-2 security gate): a producer's ``usd_micros``.
    "usd", "micros",
}

#: ``Schema.field`` names that match a money word and are NOT money-marked, each
#: with the reason. A new entry is allowed only for a field that is not money
#: (a TTL, a grant flag), or a money INPUT field of a money-guarded route. A money
#: field in a response is marked instead (``schemas.money_field``, see below).
_FIELD_ALLOW_LIST = {
    # The ACCESS-4 grant flag itself: membership metadata, not an amount.
    "MemberIn.billing", "MemberOut.billing", "MemberSelfOut.billing",
    # Advisory-lease / enrollment-token lifetimes: a server TTL, not per-person time.
    "LockAcquireIn.ttl_seconds", "LockRenewIn.ttl_seconds", "LockOut.ttl_seconds",
    "EnrollmentIn.ttl_seconds",
    # STATUSLOG-3: the TASK's wall-clock time in each status, summed over every
    # actor -- never per person, never billable hours (those are time entries,
    # TIME-4). Same audience as the task's own status/updated_at. A per-PERSON
    # time-in-status aggregate would be a money report and is NOT allowed here.
    # Caveats (security gate): on a task one person alone ever worked it collapses
    # to that person's time; under H7 a status rate times it is an amount, so any
    # report that multiplies it must be billing-gated; and it must stay off the
    # CLIENT-6 ClientTaskOut (79d91fd4) unless H3 "hours" is enabled. NOTE: the
    # field walk cannot see per-person time built from TWO TIMESTAMPS PLUS AN
    # ACTOR (status-history intervals); that is stripped by
    # app/blueprints/tasks.py:_redact_actors, tested in test_status_history_api.
    "TaskOut.status_seconds", "TaskListOut.status_seconds",
    # BILLING-3: money INPUTS of the money-guarded "rates" blueprint (the body
    # and query of /projects/<slug>/rates and .../clients/<id>/rates). The
    # response, RateOut, marks the same fields instead.
    "_RateFieldsIn.rate_kind", "_RateFieldsIn.amount_minor_per_hour",
    "RateIn.rate_kind", "RateIn.amount_minor_per_hour",
    "ClientRateIn.rate_kind", "ClientRateIn.amount_minor_per_hour",
    "RateQuery.rate_kind", "ClientRateQuery.rate_kind",
    # BILLING-5 reports: tracked seconds a caller WITHOUT billing receives only
    # for their own time (the route forces the person filter to the verified
    # sub, tests/test_reports_api.py), and everyone's only with billing on
    # every project the report covers. Every other report time or money field
    # is marked and stripped.
    "ReportRowOut.tracked_seconds", "ReportTotalsOut.tracked_seconds",
    # TELEM-2: INPUTS of the agents-only ingestion route (telemetry blueprint).
    # The durations are an AGENT run's, not a person's time; producer_cost is
    # the producer's own informational estimate (O-T3), never billing. None is
    # ever dumped: the route's only response is AgentRunWriteOut, which has
    # none of them. Any read schema that returns them must mark them
    # money_field (DECISIONS.md, TELEM-1 "Visibility").
    "AgentRunIn.wall_seconds", "AgentRunIn.active_seconds",
    "AgentRunIn.human_wait_seconds", "AgentRunIn.producer_cost",
    "AgentRunProducerCostIn.usd_micros",
    # CCPLUGIN-12/13 (H-P3): an agent RUN's wall and active time, which every
    # human project reader sees (the route gate admits no agent and no client).
    # They are an agent's time, not a person's. The person-shaped figure, the
    # time a run waited on a human (``human_wait_seconds``), is a money_field on
    # every read schema, as are tokens, cost, producer cost, prompt data and the
    # run owner (tests/test_agent_runs_read.py).
    "AgentRunOut.wall_seconds", "AgentRunOut.active_seconds",
    "AgentRunDetailOut.wall_seconds", "AgentRunDetailOut.active_seconds",
    "AgentRunSummaryRowOut.wall_seconds", "AgentRunSummaryRowOut.active_seconds",
    # TELEM-3: a price CLASS is the key '<model>|<speed>|<tier>|<context>', not
    # an amount (the amounts and currency on ModelPriceOut are money_fields).
    # ModelPriceQuery.price_class is the filter of the money-guarded route.
    "ModelPriceOut.price_class", "ModelPriceQuery.price_class",
    # 7e71f6fa: the POST's input key, and the two batch lists. A list holds
    # ModelPriceIn/ModelPriceOut rows whose amounts and currency are themselves
    # money_fields on a BillingGatedSchema, so the strip acts inside each row.
    "ModelPriceIn.price_class", "ModelPriceBatchIn.prices", "ModelPriceBatchOut.prices",
    # The POST's money INPUTS (a money input of a money-guarded route; the
    # response rows carry the markers).
    "ModelPriceIn.currency", "ModelPriceIn.per_mtok_minor", "ModelPriceIn.per_request_minor",
    # PORTAL-3 (H3): the client billing summary. A client never holds billing,
    # so a money_field would strip these for the only audience they have; they
    # are served only on the client-portal-guarded route, only for the
    # caller's own client, and only when a manager opted that client in
    # (``portal_settings``; disabled = every field empty). Totals per task and
    # per epic, never rates or per-person time (tests/test_portal_billing.py).
    "PortalBillingOut.hours_enabled", "PortalBillingOut.amounts_enabled",
    "PortalBillingTotalsOut.hours", "PortalBillingTotalsOut.amount_minor",
    "PortalBillingEpicOut.hours", "PortalBillingEpicOut.amount_minor",
    "PortalBillingTaskOut.hours", "PortalBillingTaskOut.amount_minor",
    # f85121a6: the same hours as an exact integer of hundredths (hours, not money).
    "PortalBillingTotalsOut.hours_hundredths", "PortalBillingEpicOut.hours_hundredths",
    "PortalBillingTaskOut.hours_hundredths",
    # PORTAL-3: the INPUT of the billing-guarded opt-in setter (money_route).
    "ClientPortalSettingsIn.show_hours", "ClientPortalSettingsIn.show_amounts",
}


def _schema_classes():
    import marshmallow

    import app.schemas  # noqa: F401  (register every app schema)

    seen, ids, stack = [], set(), list(marshmallow.Schema.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        if id(cls) in ids:  # multiple inheritance reaches a class twice
            continue
        ids.add(id(cls))
        if cls.__module__.startswith("app.") and not _superseded(cls):
            seen.append(cls)
    return seen


def _superseded(cls) -> bool:
    """True only for a class left behind by an ``importlib.reload`` of
    ``app.schemas`` (tests/test_admin_users.py does one): its MRO holds a STALE
    ``BillingGatedSchema``, which no live class can subclass. Stale classes
    without the gate are kept; they judge the same as their live copies."""
    base = schemas.BillingGatedSchema
    return any(b.__module__ == base.__module__ and b.__qualname__ == base.__qualname__
               and b is not base for b in cls.__mro__)


def _schema_fields():
    return {f"{cls.__name__}.{name}": name for cls in _schema_classes()
            for name in getattr(cls, "_declared_fields", {})}


#: Class attributes every Schema subclass gets from Python, ``abc`` or
#: marshmallow's metaclass, plus ``Meta``. Anything else a gated schema defines
#: that ``Schema`` also has is an override of the dump machinery.
_SCHEMA_BOOKKEEPING = frozenset({
    "Meta", "opts", "_declared_fields", "_hooks", "_abc_impl",
    "__abstractmethods__", "__dict__", "__doc__", "__module__", "__weakref__",
})


def _shadowed_schema_attrs(cls) -> set:
    base = schemas.BillingGatedSchema
    return {n for k in cls.__mro__ if k not in Schema.__mro__
            for n in vars(k) if hasattr(Schema, n)} - _SCHEMA_BOOKKEEPING - (
        {"_strip_money_fields"} if cls is base else set())


def _strip_is_intact(cls) -> bool:
    """``cls`` runs the base strip hook, and nothing can undo or pre-empt it: the
    hook is not overridden (an undecorated override drops it), no ``Schema``
    attribute is shadowed (``dump``, ``_serialize``, ``_invoke_dump_processors``,
    ``get_attribute``, ``__init__``, ...), and it is the ONLY ``post_dump``
    (marshmallow orders hooks by name, so another one could copy a money value
    before the strip)."""
    base = schemas.BillingGatedSchema
    hooks = getattr(cls, "_hooks", {}).get("post_dump", [])
    return (issubclass(cls, base)
            and cls._strip_money_fields is base._strip_money_fields
            and not _shadowed_schema_attrs(cls)
            and [h[0] for h in hooks] == ["_strip_money_fields"])


def _is_effectively_marked(cls, field) -> bool:
    """A ``money_field`` counts only where the strip hook really runs: a
    ``dump_only`` field declared on an intact ``BillingGatedSchema`` subclass. A
    marker on a loadable field, a plain ``Schema``, or a schema that overrides
    or pre-empts the hook is a false promise."""
    return (schemas.is_money_field(field) and field.dump_only
            and _strip_is_intact(cls))


def _money_names(name, field) -> set:
    """Money words in the declared name, the ``attribute`` it reads and the
    ``data_key`` it emits, so an alias cannot rename money past the tripwire."""
    words = set()
    for n in (name, field.attribute, field.data_key):
        if isinstance(n, str):
            for part in n.split("."):
                words |= set(helpers._segment_tokens(part))
    return words & _MONEY_FIELD_WORDS


def _money_field_violations(classes, allow):
    """``(unmarked, false_markers)``: money-named fields neither effectively
    marked nor allow-listed, and markers that would not strip anything."""
    unmarked, false_markers = [], []
    for cls in classes:
        for name, field in getattr(cls, "_declared_fields", {}).items():
            qual = f"{cls.__name__}.{name}"
            named = _money_names(name, field)
            if schemas.is_money_field(field) and not _is_effectively_marked(cls, field):
                false_markers.append(qual)
            elif named and not _is_effectively_marked(cls, field) and qual not in allow:
                unmarked.append(qual)
    return sorted(set(unmarked)), sorted(set(false_markers))


def test_no_serializer_field_is_named_like_money_outside_the_allow_list():
    unmarked, false_markers = _money_field_violations(_schema_classes(), _FIELD_ALLOW_LIST)
    assert unmarked == [], (
        "Serializer fields named like money or per-person time. Mark them "
        "(schemas.money_field, dump_only, on a schemas.BillingGatedSchema) so "
        "they are stripped for callers without billing, or, for a field that is "
        "not money or a money INPUT of a money-guarded route, add them with a "
        "reason to _FIELD_ALLOW_LIST in tests/test_money_isolation.py, or rename "
        f"them: {unmarked}")
    assert false_markers == [], (
        "money_field markers the strip hook never applies (the field is "
        "loadable, or its schema is not a BillingGatedSchema): " f"{false_markers}")


def test_allow_list_holds_no_marked_field():
    """A marked field needs no allow-list entry; one there would survive the
    marker's removal unnoticed."""
    marked = {f"{cls.__name__}.{name}" for cls in _schema_classes()
              for name, f in getattr(cls, "_declared_fields", {}).items()
              if schemas.is_money_field(f)}
    assert not (_FIELD_ALLOW_LIST & marked), sorted(_FIELD_ALLOW_LIST & marked)


def test_tripwire_rejects_unmarked_and_falsely_marked_money_fields():
    """The tripwire is not vacuous: an unmarked money name fails, a marker on a
    plain Schema or on a loadable field fails, and only an effective marker (or
    an allow-list entry) passes."""
    class Unmarked(schemas.BillingGatedSchema):
        hourly_rate = fields.Int(dump_only=True)

    class PlainSchema(Schema):
        amount = schemas.money_field(fields.Int(dump_only=True))

    class Loadable(schemas.BillingGatedSchema):
        amount = schemas.money_field(fields.Int())

    class Marked(schemas.BillingGatedSchema):
        amount = schemas.money_field(fields.Int(dump_only=True))
        minutes = schemas.money_field(fields.Int(dump_only=True, data_key="mins"))

    class Alias(schemas.BillingGatedSchema):
        x = fields.Int(attribute="amount", dump_only=True)
        y = fields.Int(data_key="cost_copy", dump_only=True)

    class Override(schemas.BillingGatedSchema):
        amount = schemas.money_field(fields.Int(dump_only=True))

        def _strip_money_fields(self, data, **kwargs):  # drops the hook
            return data

    class EarlyHook(schemas.BillingGatedSchema):
        amount = schemas.money_field(fields.Int(dump_only=True))

        @post_dump
        def _a_copy(self, data, **kwargs):  # runs before the strip
            data["copy"] = data.get("amount")
            return data

    class DumpOverride(schemas.BillingGatedSchema):
        amount = schemas.money_field(fields.Int(dump_only=True))

        def dump(self, obj, *, many=None):
            return dict(obj)

    class SerializeOverride(schemas.BillingGatedSchema):
        amount = schemas.money_field(fields.Int(dump_only=True))

        def _serialize(self, obj, *, many=False):
            out = super()._serialize(obj, many=many)
            out["copy"] = obj["amount"]
            return out

    class ProcessorOverride(schemas.BillingGatedSchema):
        amount = schemas.money_field(fields.Int(dump_only=True))

        def _invoke_dump_processors(self, tag, data, *, many, original_data=None):
            return data

    class AttributeOverride(schemas.BillingGatedSchema):
        other = fields.Int(dump_only=True)
        amount = schemas.money_field(fields.Int(dump_only=True))

        def get_attribute(self, obj, attr, default):
            return obj["amount"]

    class InitOverride(schemas.BillingGatedSchema):
        amount = schemas.money_field(fields.Int(dump_only=True))

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.dump_fields["amount"].metadata.pop(schemas.MONEY_FIELD_FLAG)

    classes = [Unmarked, PlainSchema, Loadable, Marked, Alias, Override, EarlyHook,
               DumpOverride, SerializeOverride, ProcessorOverride, AttributeOverride,
               InitOverride]
    assert _money_field_violations(classes, set()) == (
        ["Alias.x", "Alias.y", "Unmarked.hourly_rate"],
        ["AttributeOverride.amount", "DumpOverride.amount", "EarlyHook.amount",
         "InitOverride.amount", "Loadable.amount", "Override.amount",
         "PlainSchema.amount", "ProcessorOverride.amount", "SerializeOverride.amount"])
    assert _money_field_violations(classes, {"Unmarked.hourly_rate", "Alias.x",
                                             "Alias.y"})[0] == []
    assert _money_field_violations([Marked], set()) == ([], [])
    # The probes really do leak, so the tripwire is what stops them.
    assert Override().dump({"amount": 5}) == {"amount": 5}
    assert EarlyHook().dump({"amount": 5}) == {"copy": 5}
    assert SerializeOverride().dump({"amount": 5}) == {"copy": 5}
    assert ProcessorOverride().dump({"amount": 5}) == {"amount": 5}
    assert AttributeOverride().dump({"amount": 5}) == {"other": 5}
    assert InitOverride().dump({"amount": 5}) == {"amount": 5}


def test_reload_skip_never_hides_a_live_class():
    """``_superseded`` skips only classes on a STALE gate: a live class that its
    module rebinds, or a nested class sharing a module-level name, is walked."""
    import sys
    import types

    mod = types.ModuleType("app.zz_probe_4410")
    sys.modules[mod.__name__] = mod
    try:
        exec(
            "from marshmallow import Schema, fields\n"
            "class Leaky(Schema):\n    amount = fields.Int(dump_only=True)\n"
            "LIVE = Leaky\n"
            "class Leaky(Schema):\n    name = fields.Str()\n"
            "class Inner(Schema):\n    name = fields.Str()\n"
            "class Holder:\n"
            "    class Inner(Schema):\n        hourly_rate = fields.Int(dump_only=True)\n",
            mod.__dict__)
        walked = [c for c in _schema_classes() if c.__module__ == mod.__name__]
        assert mod.LIVE in walked and mod.Holder.Inner in walked
        unmarked = _money_field_violations(walked, set())[0]
        assert unmarked == ["Inner.hourly_rate", "Leaky.amount"]
    finally:
        # The probe classes live on in Schema.__subclasses__(); move them out of
        # "app." so no later walk sees them.
        for obj in (mod.__dict__.get("LIVE"), mod.__dict__.get("Leaky"),
                    mod.__dict__.get("Inner"), getattr(mod.__dict__.get("Holder"), "Inner", None)):
            if obj is not None:
                obj.__module__ = "tests.gone_probe_4410"
        del sys.modules[mod.__name__]


def test_every_app_billing_gated_schema_keeps_the_strip_intact():
    """Even a gated schema with no marked field of its own (it may be nested,
    or gain one later) must not override, pre-empt or bypass the hook."""
    broken = sorted(c.__name__ for c in _schema_classes()
                    if issubclass(c, schemas.BillingGatedSchema)
                    and not _strip_is_intact(c))
    assert broken == []


def test_marked_fields_are_published_in_openapi(backend):
    app = _build(backend)
    try:
        spec = app.test_client().get("/openapi.json").get_json()
        props = spec["components"]["schemas"]["ProjectClientOut"]["properties"]
        assert props["portal_settings"].get("x-money") is True
        assert "x-money" not in props["name"]
    finally:
        app._teardown()


def test_money_fields_outside_a_request_are_stripped():
    """Fail closed: a dump outside a request (a script, an export job) has no
    caller, so nobody holds billing."""
    class Out(schemas.BillingGatedSchema):
        name = fields.Str(dump_only=True)
        amount = schemas.money_field(fields.Int(dump_only=True, data_key="amt"))

    assert Out().dump({"name": "n", "amount": 3}) == {"name": "n"}
    assert Out(many=True).dump([{"name": "n", "amount": 3}]) == [{"name": "n"}]


def test_field_allow_list_has_no_stale_entries():
    """An allow-list entry for a field that no longer exists is removed, so the
    list cannot silently pre-approve a future field of the same name."""
    assert _FIELD_ALLOW_LIST <= set(_schema_fields()), sorted(
        _FIELD_ALLOW_LIST - set(_schema_fields()))


def test_json_import_stores_no_money_keys(app_on, h):
    """A full-fidelity JSON import that carries rates/time entries writes none of
    them: the export a non-billing admin can read back has no such key."""
    c = app_on.test_client()
    slug = _project(c, h)
    doc = c.get(f"/api/v1/projects/{slug}/export?format=json", headers=h["grantor"]).get_json()
    doc["rates"] = [{"person": "x", "rate": 100}]
    doc["time_entries"] = [{"person": "x", "minutes": 30}]
    doc.setdefault("tasks", []).append({
        "public_id": str(uuid.uuid4()), "title": "imported", "status": "todo",
        "priority": "P2", "rate": 100, "minutes": 30, "amount": 3000,
    })
    r = c.post(f"/api/v1/projects/{slug}/import", json=doc, headers=h["grantor"])
    assert r.status_code in (200, 207), r.get_json()
    out = c.get(f"/api/v1/projects/{slug}/export?format=json", headers=h["admin_agent"])
    assert out.status_code == 200
    text = out.get_data(as_text=True)
    assert '"imported"' in text  # the task itself did land
    for needle in ('"rates"', '"time_entries"', '"rate"', '"minutes"', '"amount"'):
        assert needle not in text, needle


# =========================================================================== #
# The money-field marker (4410e910), behaviourally, on both backends.
# =========================================================================== #
class _PartOut(schemas.BillingGatedSchema):
    label = fields.Str(dump_only=True)
    cost = schemas.money_field(fields.Int(dump_only=True))


class _WidgetOut(schemas.BillingGatedSchema):
    name = fields.Str(dump_only=True)
    price = schemas.money_field(fields.Int(dump_only=True, data_key="unit_price"))
    # The container is NOT marked; the nested schema strips its own money.
    parts = fields.Nested(_PartOut, many=True, dump_only=True)


_WIDGETS = [{"name": "w1", "price": 7, "parts": [{"label": "a", "cost": 3}]},
            {"name": "w2", "price": 9, "parts": []}]
_WIDGETS_STRIPPED = [{"name": "w1", "parts": [{"label": "a"}]},
                     {"name": "w2", "parts": []}]


def _app_with_marked_route(backend):
    """A NON-money route (no money word, not money-guarded) on the real app whose
    rows carry marked fields: list rows, one row, nested rows, a ``data_key``,
    and a slug-less route."""
    app = _build(backend, enforced=True)
    bp = Blueprint("t_marked", __name__, url_prefix="/api/v1")

    @bp.route("/projects/<slug>/widgets")
    class Widgets(MethodView):
        @bp.response(200, _WidgetOut(many=True))
        def get(self, slug):
            helpers.require_project_perm(slug, "read")
            return _WIDGETS

    @bp.route("/projects/<slug>/widgets/one")
    class Widget(MethodView):
        @bp.response(200, _WidgetOut)
        def get(self, slug):
            helpers.require_project_perm(slug, "read")
            return _WIDGETS[0]

    @bp.route("/widgets-everywhere")
    class Slugless(MethodView):
        @bp.response(200, _WidgetOut(many=True))
        def get(self):
            helpers.require_api_key(required="read")
            return _WIDGETS

    app.register_blueprint(bp)
    return app


@pytest.fixture
def app_marked(backend):
    app = _app_with_marked_route(backend)
    yield app
    app._teardown()


def test_marked_fields_reach_only_billing_holders(app_marked, h):
    c = app_marked.test_client()
    slug = _project(c, h)
    for who in ("manager", "staff_billing"):
        r = c.get(f"/api/v1/projects/{slug}/widgets", headers=h[who])
        assert r.status_code == 200, who
        assert r.get_json() == [
            {"name": "w1", "unit_price": 7, "parts": [{"label": "a", "cost": 3}]},
            {"name": "w2", "unit_price": 9, "parts": []}], who
        one = c.get(f"/api/v1/projects/{slug}/widgets/one", headers=h[who]).get_json()
        assert one["unit_price"] == 7 and one["parts"][0]["cost"] == 3, who
    # Readers of the project without billing: a global admin (no membership),
    # admin agents (one even holding a stored grant), a manager's membership
    # without the human marker (7dd9ba19), staff and a writer. Keys ABSENT.
    for who in ("admin", "admin_agent", "billing_admin_agent", "manager_agent",
                "staff", "writer"):
        r = c.get(f"/api/v1/projects/{slug}/widgets", headers=h[who])
        assert r.status_code == 200, who
        assert r.get_json() == _WIDGETS_STRIPPED, who
        assert b"unit_price" not in r.get_data() and b"cost" not in r.get_data(), who
        one = c.get(f"/api/v1/projects/{slug}/widgets/one", headers=h[who]).get_json()
        assert one == _WIDGETS_STRIPPED[0], who


def test_marked_fields_never_leave_a_slugless_route(app_marked, h):
    """No ``<slug>``, no project, so nobody holds billing: a manager too."""
    c = app_marked.test_client()
    _project(c, h)
    for who in ("grantor", "manager", "staff_billing"):
        r = c.get("/api/v1/widgets-everywhere", headers=h[who])
        assert r.status_code == 200, who
        assert r.get_json() == _WIDGETS_STRIPPED, who



def test_billing_decision_is_not_shared_across_requests_in_one_app_context(app_marked, h):
    """``g`` belongs to the app context, which an outer ``app.app_context()``
    shares across requests: the decision must be cached per REQUEST, or a
    billing holder's True would reach the next caller."""
    c = app_marked.test_client()
    slug = _project(c, h)
    with app_marked.app_context():
        r = c.get(f"/api/v1/projects/{slug}/widgets", headers=h["manager"])
        assert r.get_json()[0].get("unit_price") == 7
        r = c.get(f"/api/v1/projects/{slug}/widgets", headers=h["staff"])
        assert r.get_json() == _WIDGETS_STRIPPED
