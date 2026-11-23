"""257ba424: client confinement that cannot be forgotten, on every backend in
``TEST_BACKENDS``.

* every scoped read route goes through ``app.scoped_reads.scoped_reads``;
* the per-read guard: an UNSCOPED scoped read inside a client request is the
  missing-project 404 (a composite route fails closed per read);
* the response backstop: a client 2xx with no scoped read for every verified
  project is the uniform unknown-URL 404 (headers too, CORS on), keyed on the
  client token, not on a slug gate;
* only scope-tested GET endpoints may be client allow-listed (relations
  joined with their client serializer, 21c38083);
* every log line carries the endpoint only.
"""
from __future__ import annotations

import logging
import uuid

import pytest

from app import helpers, scoped_reads as SR
from app.blueprints import epics as epics_bp, tasks as tasks_bp
from tests.test_client_scoping import (  # noqa: F401  (fixtures)
    SCOPED, SUB_A, SUB_B, SUB_NONE, _BACKENDS, _build, _patch_jwks, _tok, _unknown,
    _world, jwks, rsa_key, toks,
)
from tests.test_client_scoping import G_CLIENT, G_HUMAN

ORIGIN = "https://dash.example.test"
PROBES = {("probe_unscoped", "GET"), ("probe_scoped", "GET"), ("probe_composite", "GET"),
          ("probe_noread", "GET"), ("probe_slugless", "GET"), ("probe_events", "GET"),
          ("probe_wrongscope", "GET"), ("probe_safe", "GET")}
_FLT = {"offset": 0, "limit": 100}


@pytest.fixture(scope="module", params=_BACKENDS)
def japp(request):
    from app.config import TestConfig
    old = getattr(TestConfig, "CORS_ORIGINS", None)
    TestConfig.CORS_ORIGINS = [ORIGIN]  # app-level CORS on, to pin header identity
    try:
        a = _build(request.param, enforced=True)
    finally:
        TestConfig.CORS_ORIGINS = old
    from flask import current_app, jsonify, request

    def unscoped(slug):  # gate, then a RAW unscoped read: the guard's case
        helpers.require_project_perm(slug, "read")
        return jsonify([t.title for t in current_app.storage.list_tasks(slug, _FLT)])

    def composite(slug):  # one facade read, then a raw one: still the guard
        reads = SR.scoped_reads(slug)
        n = len(reads.list_tasks(_FLT))
        return jsonify([n, len(current_app.storage.list_epics(slug))])

    def noread(slug):  # gate, then answers without any read: the backstop's case
        helpers.require_project_perm(slug, "read")
        return jsonify(["ok"])

    def slugless():  # no project gate at all: the backstop still applies
        return jsonify(["ok"])

    def scoped(slug):
        reads = SR.scoped_reads(slug)
        return jsonify([t.title for t in reads.list_tasks(_FLT)])

    def events(slug):  # a facade read, then a raw read OUTSIDE the nine
        reads = SR.scoped_reads(slug)
        reads.list_tasks(_FLT)
        return jsonify(len(current_app.storage.list_events(slug, {"offset": 0, "limit": 50})))

    def safe(slug):  # a facade read, then a client-SAFE method with others' args
        reads = SR.scoped_reads(slug)
        reads.list_epics()
        what, arg = request.args["what"], request.args["arg"]
        st = current_app.storage
        if what == "get_client":
            return jsonify(st.get_client(arg).name)
        if what == "get_project":
            return jsonify(st.get_project(arg).slug)
        if what == "get_client_member":
            return jsonify(bool(st.get_client_member(arg)))
        if what == "client_attached":
            return jsonify(st.client_attached(slug, arg))
        if what == "client_portal_settings":  # task 18b3aaaf: (slug, client) pair
            return jsonify(st.client_portal_settings(
                request.args.get("sl", slug), request.args["arg"]) or {})
        return jsonify(st.get_project(slug).slug)  # own project: allowed

    def wrongscope(slug):  # a raw read of the nine with ANOTHER client's scope
        reads = SR.scoped_reads(slug)
        other = request.args["other"]
        return jsonify(len(current_app.storage.list_tasks(slug, _FLT, client_scope=other)
                           ) + len(reads.list_epics()))

    for name, rule, fn in (("probe_unscoped", "<slug>/probe-unscoped", unscoped),
                           ("probe_composite", "<slug>/probe-composite", composite),
                           ("probe_noread", "<slug>/probe-noread", noread),
                           ("probe_scoped", "<slug>/probe-scoped", scoped),
                           ("probe_events", "<slug>/probe-events", events),
                           ("probe_wrongscope", "<slug>/probe-wrongscope", wrongscope),
                           ("probe_safe", "<slug>/probe-safe", safe),
                           ("probe_slugless", "probe-slugless", slugless)):
        a.add_url_rule(f"/api/v1/projects/{rule}", name, fn)
    yield a
    a._teardown()


def _strip(headers):
    return sorted((k, v) for k, v in headers.items() if k not in ("Date", "Content-Length"))


@pytest.fixture
def world(japp, toks):
    c = japp.test_client()
    slug, a, b, ids = _world(c, japp, toks)
    yield c, slug, a, b, ids
    with japp.app_context():
        for sub, cid in ((SUB_A, a), (SUB_B, b)):
            japp.storage.remove_client_member(cid, sub)


@pytest.fixture
def allow(monkeypatch):
    monkeypatch.setattr(helpers, "CLIENT_ALLOWED_ENDPOINTS",
                        helpers.CLIENT_ALLOWED_ENDPOINTS | SCOPED | PROBES)


def _events(caplog, name):
    return [rec.getMessage() for rec in caplog.records if f'"client_event":"{name}"' in rec.getMessage()]


@pytest.mark.parametrize("probe", ["probe-unscoped", "probe-composite"])
def test_an_unscoped_read_in_a_client_request_fails_closed_per_read(world, toks, allow,
                                                                    caplog, probe):
    c, slug, *_ = world
    with caplog.at_level(logging.ERROR, logger="app.scoped_reads"):
        r = c.get(f"/api/v1/projects/{slug}/{probe}", headers=toks["a"])
    ghost = c.get("/api/v1/projects/no-such-project/tasks", headers=toks["writer"])
    assert r.status_code == ghost.status_code == 404
    # The missing-project body, exactly as a project that does not exist.
    assert r.get_data() == ghost.get_data().replace(b"no-such-project", slug.encode())
    (line,) = _events(caplog, "client_unscoped_read")
    read = "list_tasks" if probe == "probe-unscoped" else "list_epics"
    assert line == ('{"client_event":"client_unscoped_read","read":"%s",'
                    '"endpoint":"%s","method":"GET"}' % (read, probe.replace("-", "_")))
    assert SUB_A not in caplog.text and slug not in caplog.text
    # Staff are never touched (no verified client token).
    staff = c.get(f"/api/v1/projects/{slug}/{probe}", headers=toks["writer"])
    assert staff.status_code == 200


@pytest.mark.parametrize("path", ["{slug}/probe-noread", "probe-slugless"])
def test_a_client_2xx_with_no_scoped_read_is_the_uniform_404(world, toks, allow, caplog, path):
    """The backstop, keyed on the client token: with or without a slug gate.
    Body AND headers equal the unknown-URL 404 (CORS on, Origin sent)."""
    c, slug, *_ = world
    h = {**toks["a"], "Origin": ORIGIN}
    want = c.get(f"/api/v1/no-such-route-{uuid.uuid4().hex}", headers=h)
    with caplog.at_level(logging.ERROR, logger="app.scoped_reads"):
        r = c.get(f"/api/v1/projects/{path.format(slug=slug)}", headers=h)
    assert r.status_code == want.status_code == 404
    assert r.get_data() == want.get_data()
    assert _strip(r.headers) == _strip(want.headers)
    assert r.headers.get("Access-Control-Allow-Origin") == ORIGIN
    endpoint = "probe_noread" if "noread" in path else "probe_slugless"
    assert _events(caplog, "client_scope_unused") == [
        '{"client_event":"client_scope_unused","endpoint":"%s","method":"GET"}' % endpoint]
    assert c.get(f"/api/v1/projects/{path.format(slug=slug)}",
                 headers=toks["writer"]).status_code == 200


def test_a_route_through_the_facade_is_confined_and_passes(world, toks, allow):
    c, slug, *_ = world
    r = c.get(f"/api/v1/projects/{slug}/probe-scoped", headers=toks["a"])
    assert r.status_code == 200
    assert sorted(r.get_json()) == ["a needle", "plain", "under B's epic"]
    assert len(c.get(f"/api/v1/projects/{slug}/probe-scoped",
                     headers=toks["writer"]).get_json()) == 6


def test_every_scoped_read_route_passes_the_backstop(world, toks, allow):
    """The real routes all use the facade, so none is turned into a 404."""
    c, slug, _, _, ids = world
    a1 = ids["A-1"]
    for path in ("tasks", f"tasks/{a1}", f"tasks/{a1}/notes", f"tasks/{a1}/status-history",
                 f"tasks/{a1}/relations", "epics", "epics/EA", "epics/EA/notes"):
        r = c.get(f"/api/v1/projects/{slug}/{path}", headers=toks["a"])
        assert r.status_code == 200, (path, r.get_data(as_text=True))
    # Health and the OpenAPI document carry no scope and are left alone.
    for path in ("/healthz", "/readyz", "/openapi.json"):
        assert c.get(path, headers=toks["a"]).status_code == 200, path
    assert c.get("/readyz", headers=toks["a"]).get_json() == {"status": "ready"}


def test_a_gate_denial_logs_the_endpoint_only(world, toks, allow, rsa_key, caplog):
    c, slug, *_ = world
    none = _tok(rsa_key, SUB_NONE, [G_CLIENT, G_HUMAN])  # a client with no link
    with caplog.at_level(logging.INFO, logger="app.helpers"):
        assert c.get(f"/api/v1/projects/{slug}/tasks", headers=none).status_code == 404
    msgs = [rec.getMessage() for rec in caplog.records if "client_scope_denied" in rec.getMessage()]
    assert msgs == ["client_scope_denied endpoint=tasks.TasksCollection method=GET"]
    assert SUB_NONE not in caplog.text and slug not in caplog.text


def test_scoped_routes_use_the_facade():
    """Static guard: no scoped read route calls client_read_scope itself."""
    import inspect
    for mod in (tasks_bp, epics_bp):
        src = inspect.getsource(mod)
        assert "client_read_scope(" not in src, mod.__name__
        assert "client_scope=" not in src, mod.__name__


def test_only_scope_tested_get_endpoints_may_be_client_allow_listed(japp):
    rules = {r.endpoint: r.rule for r in japp.url_map.iter_rules()}
    for entry in helpers.CLIENT_ALLOWED_ENDPOINTS:   # whatever the URL shape
        assert entry in (SR.SCOPE_TESTED_ENDPOINTS | SR.CLIENT_UNSCOPED_ENDPOINTS
                         | SR.CLIENT_WRITE_ENDPOINTS), entry
    # Reads are GET only. The backstop runs after the handler, so a client
    # WRITE would already be committed when it fired: the only writes are
    # PORTAL-2's two, each made through a facade-sanctioned storage write that
    # the guard refuses otherwise (tests/test_portal.py pins both).
    assert {m for _e, m in SR.SCOPE_TESTED_ENDPOINTS | SR.CLIENT_UNSCOPED_ENDPOINTS} == {"GET"}
    assert SR.CLIENT_WRITE_ENDPOINTS == {("portal.PortalTaskComments", "POST"),
                                         ("portal.PortalTaskApprovals", "POST")}
    # The registry is exactly the scoped routes the confinement tests pin
    # (relations included since 21c38083 gave them a client serializer), plus
    # the PORTAL-2 portal reads (tests/test_portal.py).
    from tests.test_portal import PORTAL_READS
    assert SR.SCOPE_TESTED_ENDPOINTS == SCOPED | PORTAL_READS
    for endpoint, _m in SR.SCOPE_TESTED_ENDPOINTS | SR.CLIENT_WRITE_ENDPOINTS:
        assert endpoint in rules, endpoint
    # The production allow-list is exactly health, the OpenAPI document and the portal.
    assert helpers.CLIENT_ALLOWED_ENDPOINTS == (SR.CLIENT_UNSCOPED_ENDPOINTS | PORTAL_READS
                                                | SR.CLIENT_WRITE_ENDPOINTS)


def test_the_facade_is_unconfined_for_staff(japp):
    """``scope`` None (staff, agents, keys, open mode): plain storage calls."""
    r = SR._ScopedReads("p", None)
    assert not r.is_client
    assert r.serialize("x", None) == "x"
    assert r.serialize("x", None, staff=("x", 200, {"ETag": "v1"})) == ("x", 200, {"ETag": "v1"})


def test_the_guard_wraps_only_the_instance(japp):
    """``type(storage)`` and the class methods are untouched; out of a request
    an unscoped read works (CLI, copier, tests)."""
    s = japp.storage
    for name in SR.SCOPED_READS + ("list_events", "get_project", "create_task"):
        assert name in vars(s), name
        assert getattr(type(s), name) is not vars(s)[name]
    with japp.app_context():
        assert s.list_epics.__wrapped__ is not None


@pytest.mark.parametrize("slug", ["", str(uuid.uuid4())])
def test_backstop_ignores_non_client_and_non_2xx(japp, slug):
    with japp.test_request_context("/"):
        from flask import Response
        ok = Response("x", status=200)
        assert SR.client_scope_backstop(ok) is ok           # no scope verified
        from flask import request
        request.environ[helpers._CLIENT_SCOPE_ENV] = {"p": str(uuid.uuid4())}
        assert SR.client_scope_backstop(ok) is ok            # no client token
        bad = Response("x", status=404)
        assert SR.client_scope_backstop(bad) is bad          # not a 2xx


@pytest.mark.parametrize("probe, event, read", [
    ("probe-events", "client_storage_denied", "list_events"),
    ("probe-wrongscope", "client_unscoped_read", "list_tasks"),
])
def test_any_other_storage_call_in_a_client_request_is_denied(world, toks, allow, caplog,
                                                              probe, event, read):
    """Deny by default (257ba424 security P2-1, P2-2): after a facade read, a
    raw read outside the nine, or one of the nine with another client's scope,
    is still the missing-project 404."""
    c, slug, a, b, _ = world
    with caplog.at_level(logging.ERROR, logger="app.scoped_reads"):
        r = c.get(f"/api/v1/projects/{slug}/{probe}", query_string={"other": b},
                  headers=toks["a"])
    assert r.status_code == 404, r.get_data(as_text=True)
    assert _events(caplog, event) == [
        '{"client_event":"%s","read":"%s","endpoint":"%s","method":"GET"}'
        % (event, read, probe.replace("-", "_"))]
    staff = c.get(f"/api/v1/projects/{slug}/{probe}", query_string={"other": b},
                  headers=toks["writer"])
    assert staff.status_code == 200


def test_the_unscoped_endpoints_are_exactly_health_and_openapi():
    """Nothing may be added there to dodge the backstop (security P3-2)."""
    assert SR.CLIENT_UNSCOPED_ENDPOINTS == {
        ("health.healthz", "GET"), ("health.readyz", "GET"), ("api-docs.openapi_json", "GET")}


def test_readyz_for_a_client_is_ready_and_logs_nothing(world, toks, caplog):
    """/readyz is client allow-listed: its storage ping must not be refused
    (architecture/reviewer/reliability/security round 2)."""
    c, *_ = world
    with caplog.at_level(logging.ERROR):
        r = c.get("/readyz", headers=toks["a"])
    assert r.status_code == 200 and r.get_json() == {"status": "ready"}
    assert "client_event" not in caplog.text and "ping failed" not in caplog.text


@pytest.mark.parametrize("what", ["get_client", "get_project", "get_client_member",
                                  "client_attached"])
def test_client_safe_methods_take_only_the_callers_own_arguments(world, toks, allow,
                                                                 caplog, japp, what):
    """Security round 2 P2-B: another client's id, a project the gate did not
    verify, another user's sub: refused like any other storage call."""
    c, slug, a, b, _ = world
    arg = {"get_client": b, "client_attached": b, "get_client_member": SUB_B,
           "get_project": f"unattached-{uuid.uuid4().hex[:6]}"}[what]
    if what == "get_project":
        assert c.post("/api/v1/projects", json={"slug": arg, "name": "U"},
                      headers=toks["grantor"]).status_code == 201
    with caplog.at_level(logging.ERROR, logger="app.scoped_reads"):
        r = c.get(f"/api/v1/projects/{slug}/probe-safe",
                  query_string={"what": what, "arg": arg}, headers=toks["a"])
    assert r.status_code == 404, r.get_data(as_text=True)
    assert _events(caplog, "client_storage_denied") == [
        '{"client_event":"client_storage_denied","read":"%s","endpoint":"probe_safe",'
        '"method":"GET"}' % what]
    if what != "get_project":  # the refused value never reaches the body
        assert arg not in r.get_data(as_text=True)
    # The caller's own project is fine.
    ok = c.get(f"/api/v1/projects/{slug}/probe-safe",
               query_string={"what": "own", "arg": "-"}, headers=toks["a"])
    assert ok.status_code == 200 and ok.get_json() == slug


@pytest.mark.parametrize("which", ["other_client", "unverified_slug"])
def test_client_portal_settings_takes_only_the_callers_own_pair(world, toks, allow, caplog,
                                                                 japp, which):
    """Task 18b3aaaf: ``client_portal_settings`` is client-safe ONLY for the
    caller's own client id (arg 1) AND a slug the gate verified (arg 0)."""
    c, slug, a, b, _ = world
    q = {"what": "client_portal_settings", "arg": a}
    if which == "other_client":
        q["arg"] = b
    else:
        other = f"unattached-{uuid.uuid4().hex[:6]}"
        assert c.post("/api/v1/projects", json={"slug": other, "name": "U"},
                      headers=toks["grantor"]).status_code == 201
        with japp.app_context():
            japp.storage.attach_client(other, a)  # attached, but never verified here
        q["sl"] = other
    with caplog.at_level(logging.ERROR, logger="app.scoped_reads"):
        r = c.get(f"/api/v1/projects/{slug}/probe-safe", query_string=q,
                  headers=toks["a"])
    assert r.status_code == 404, r.get_data(as_text=True)
    assert _events(caplog, "client_storage_denied") == [
        '{"client_event":"client_storage_denied","read":"client_portal_settings",'
        '"endpoint":"probe_safe","method":"GET"}']
    # The caller's own client and verified project is fine.
    ok = c.get(f"/api/v1/projects/{slug}/probe-safe",
               query_string={"what": "client_portal_settings", "arg": a},
               headers=toks["a"])
    assert ok.status_code == 200 and ok.get_json() == {}


def test_a_refusal_has_its_own_type_and_the_routes_slug():
    from app.storage.errors import NotFound
    assert issubclass(SR.ClientScopeRefused, NotFound)


def test_every_client_scope_reader_is_guarded_on_both_adapters():
    """Architecture round 2 P2-3: every public storage method that takes
    ``client_scope`` is one of ``SCOPED_CALLS`` (the scoped reads plus the PORTAL-2 client writes), identically on both adapters."""
    import inspect
    from app.storage.dynamo import DynamoBackend
    from app.storage.postgres import PostgresBackend
    found = {}
    for cls in (PostgresBackend, DynamoBackend):
        found[cls.__name__] = {
            n for n in dir(cls) if not n.startswith("_") and callable(getattr(cls, n))
            and "client_scope" in inspect.signature(getattr(cls, n)).parameters}
    assert found["PostgresBackend"] == found["DynamoBackend"] == set(SR.SCOPED_CALLS)


def test_a_class_level_patch_applies_and_stays_guarded(japp, monkeypatch):
    """Architecture round 2 P2-2: the method is looked up on the class at call
    time, so a class-level test patch is not shadowed by the instance wrapper."""
    cls = type(japp.storage)
    monkeypatch.setattr(cls, "ping", lambda self: "patched")
    with japp.app_context():
        assert japp.storage.ping() == "patched"


def test_class_level_storage_calls_stay_in_two_files():
    """Architecture (PORTAL-3 P1-2): ``type(store).<method>(store, ...)`` steps
    past the per-instance client guard. Only the guard itself
    (``app/scoped_reads.py``) and the one scoped composite read
    (``app/storage/client_billing.py``) may take a class that way; anywhere else
    under ``app/`` it is a red test. ``type(x).__name__`` (logging) is fine."""
    import ast
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent / "app"
    allowed = {"scoped_reads.py", "storage/client_billing.py"}

    def is_type_call(node):
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "type" and len(node.args) == 1)
    hits = []
    for path in root.rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        if rel in allowed:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and is_type_call(node.value) \
                    and node.attr != "__name__":
                hits.append((rel, node.lineno))
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and is_type_call(node.value):
                hits.append((rel, node.lineno))
    assert hits == [], hits

