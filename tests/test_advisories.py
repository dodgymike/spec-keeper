"""SPRINT-1: the generic ``advisories`` mechanism on write responses.

* A 2xx POST/PUT/PATCH/DELETE whose JSON body is an object gains a top-level
  ``advisories`` array; the ``X-Spec-Advisory`` header mirrors the codes.
* The key is ABSENT when there is nothing to say, on GET, and on errors.
* BOARDUI-5's ``reopen_without_flag`` is carried through it.

The HTTP cases run on both backends via the parametrised ``app`` fixture; the
hook cases drive :func:`app.advisories.apply` directly under a request context.
"""
from __future__ import annotations

import json
import logging

import pytest
from flask import jsonify

from app import advisories as A

SLUG = "demo"
BASE = f"/api/v1/projects/{SLUG}/tasks"
HEADER = "X-Spec-Advisory"
#: Made-up codes the hook tests below emit. SPRINT-12: ``add`` refuses a code
#: that is not in ``A.EMITTERS``, so they are registered (with no route) here.
_TEST_CODES = ("demo_code", "one", "two", "three", "five", "cli_code")


@pytest.fixture(autouse=True)
def _test_codes(monkeypatch):
    monkeypatch.setattr(A, "EMITTERS", {**A.EMITTERS, **{c: () for c in _TEST_CODES}})


def _mk(client, key):
    r = client.post(BASE, json={"title": key, "key": key})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _status(client, ident, status, **body):
    return client.post(f"{BASE}/{ident}/status", json={"status": status, **body})


def _done(client, key):
    _mk(client, key)
    r = _status(client, key, "done")
    assert r.status_code == 200, r.get_json()
    assert "advisories" not in r.get_json() and HEADER not in r.headers
    return r.get_json()


# --------------------------------------------------------------------------- #
# reopen_without_flag, end to end
# --------------------------------------------------------------------------- #
def test_unflagged_reopen_carries_the_advisory_in_body_and_header(app, client, project):
    t = _done(client, "AD-1")
    r = _status(client, "AD-1", "todo")
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["status"] == "todo" and body["version"] == t["version"] + 1
    assert body["advisories"] == [{
        "code": "reopen_without_flag", "field": "reopen", "phase": "advisory",
        "enforce_after": None, "message": body["advisories"][0]["message"]}]
    assert '"reopen": true' in body["advisories"][0]["message"]
    assert r.headers[HEADER] == "reopen_without_flag"
    # The ETag is the version, unaffected by the extra key.
    assert r.headers["ETag"] == f'"v{body["version"]}"'


def test_the_next_read_carries_no_advisory(app, client, project):
    _done(client, "AD-2")
    assert "advisories" in _status(client, "AD-2", "todo").get_json()
    r = client.get(f"{BASE}/AD-2")
    assert "advisories" not in r.get_json() and HEADER not in r.headers
    rows = client.get(BASE).get_json()
    assert all("advisories" not in row for row in rows)


@pytest.mark.parametrize("flag", [True, "true"])
def test_flagged_reopen_has_no_advisory(app, client, project, flag):
    _done(client, "AD-3")
    r = _status(client, "AD-3", "todo", reopen=flag)
    assert r.status_code == 200
    assert "advisories" not in r.get_json() and HEADER not in r.headers


def test_ordinary_writes_have_no_advisory(app, client, project):
    r = client.post(BASE, json={"title": "x", "key": "AD-4"})
    assert r.status_code == 201
    assert "advisories" not in r.get_json() and HEADER not in r.headers
    r = client.patch(f"{BASE}/AD-4", json={"title": "y"})
    assert r.status_code == 200
    assert "advisories" not in r.get_json() and HEADER not in r.headers
    r = _status(client, "AD-4", "blocked")
    assert "advisories" not in r.get_json() and HEADER not in r.headers


def test_a_failed_reopen_carries_no_advisory(app, client, project):
    t = _done(client, "AD-5")
    r = client.post(f"{BASE}/AD-5/status", json={"status": "todo"},
                    headers={"If-Match": f'"v{t["version"] - 1}"'})
    assert r.status_code == 412
    assert "advisories" not in r.get_json() and HEADER not in r.headers


def test_advisories_do_not_leak_between_requests(app, client, project):
    """Two requests under one held app context (as some tests and the CLI do):
    the collector is per request, so the second response is clean."""
    _done(client, "AD-6")
    with app.app_context():
        assert "advisories" in _status(client, "AD-6", "todo").get_json()
        r = client.patch(f"{BASE}/AD-6", json={"title": "after"})
    assert r.status_code == 200
    assert "advisories" not in r.get_json() and HEADER not in r.headers


def test_openapi_documents_advisories_on_the_detail_schema_only(app, client):
    schemas = client.get("/openapi.json").get_json()["components"]["schemas"]
    prop = schemas["TaskOut"]["properties"]["advisories"]
    assert prop["type"] == "array" and prop["readOnly"] is True
    assert "X-Spec-Advisory" in prop["description"]
    assert "advisories" not in schemas["TaskListOut"]["properties"]
    adv = schemas["AdvisoryOut"]["properties"]
    assert set(adv) == {"code", "field", "phase", "enforce_after", "message"}


# --------------------------------------------------------------------------- #
# the hook, driven directly
# --------------------------------------------------------------------------- #
def _apply(app, method, make_response):
    with app.test_request_context("/x", method=method):
        A.add("demo_code", field="f", message="m", log=False)
        return A.apply(make_response())


def test_hook_injects_into_a_json_object_on_a_write(app):
    resp = _apply(app, "PATCH", lambda: jsonify({"a": 1}))
    assert resp.headers[HEADER] == "demo_code"
    assert json.loads(resp.get_data()) == {"a": 1, "advisories": [
        {"code": "demo_code", "field": "f", "phase": "advisory",
         "enforce_after": None, "message": "m"}]}
    assert int(resp.headers["Content-Length"]) == len(resp.get_data())
    # Byte-identical formatting to an ordinary response (compact, newline).
    assert resp.get_data() == app.json.response(json.loads(resp.get_data())).get_data()
    assert b'", "' not in resp.get_data() and resp.get_data().endswith(b"\n")


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_hook_ignores_reads(app, method):
    resp = _apply(app, method, lambda: jsonify({"a": 1}))
    assert HEADER not in resp.headers
    assert json.loads(resp.get_data()) == {"a": 1}


@pytest.mark.parametrize("status", [409, 412, 422, 500])
def test_hook_ignores_errors(app, status):
    def mk():
        r = jsonify({"code": "x"})
        r.status_code = status
        return r
    resp = _apply(app, "POST", mk)
    assert HEADER not in resp.headers and "advisories" not in json.loads(resp.get_data())


def test_hook_sets_only_the_header_on_a_list_or_empty_body(app):
    resp = _apply(app, "POST", lambda: jsonify([1, 2]))
    assert resp.headers[HEADER] == "demo_code" and json.loads(resp.get_data()) == [1, 2]
    resp = _apply(app, "DELETE", lambda: app.response_class(status=204))
    assert resp.headers[HEADER] == "demo_code" and resp.get_data() == b""


def test_hook_never_overwrites_an_existing_key(app):
    resp = _apply(app, "POST", lambda: jsonify({"advisories": "mine"}))
    assert json.loads(resp.get_data()) == {"advisories": "mine"}
    assert resp.headers[HEADER] == "demo_code"


def test_add_dedupes_validates_and_logs(app, caplog):
    with caplog.at_level(logging.INFO, logger="app.advisories"):
        with app.test_request_context("/x", method="POST"):
            A.add("one", message="m", field="a", project="demo")
            A.add("one", message="again", field="a")       # same (code, field)
            A.add("one", message="m", field="b")
            A.add("Bad\r\nX-Evil: 1", message="m")          # dropped, never raises
            A.add("two", message="m", phase="enforced")      # unknown phase: dropped
            A.add("three", message="m", field="a\r\nX: y")    # bad field: dropped
            A.add("four\n", message="m")                       # `$` before \n: dropped
            A.add("five", message="m", field="f\n")            # likewise
            got = A.current()
            resp = A.apply(jsonify({}))
    assert [(e["code"], e["field"]) for e in got] == [("one", "a"), ("one", "b")]
    assert resp.headers[HEADER] == "one"
    lines = [json.loads(r.getMessage()) for r in caplog.records
             if r.name == "app.advisories" and r.levelno == logging.INFO]
    assert lines == [{"advisory": "one", "field": "a", "phase": "advisory",
                      "project": "demo"},
                     {"advisory": "one", "field": "b", "phase": "advisory"}]
    assert all("Evil" not in r.getMessage() or r.levelno >= logging.ERROR
               for r in caplog.records)


def test_info_line_names_the_routes_project(app, project, caplog):
    """The readiness signal (SPRINTS_DEEPDIVE §7.4) is per project: the INFO
    line carries the route's slug without the producer passing it."""
    with caplog.at_level(logging.INFO, logger="app.advisories"):
        with app.test_request_context(f"/api/v1/projects/{project}/tasks", method="POST"):
            from flask import request
            request.view_args = {"slug": project}
            A.add("one", message="m")
    # INFO only: "one" is a test code with no registered route, so the
    # SPRINT-12 route check also logs an ERROR here.
    (line,) = [json.loads(r.getMessage()) for r in caplog.records
               if r.name == "app.advisories" and r.levelno == logging.INFO]
    assert line == {"advisory": "one", "field": None, "phase": "advisory",
                    "project": project}


def test_add_outside_a_request_only_logs(app):
    with app.app_context():
        A.add("cli_code", message="m", log=False)   # must not raise
        assert A.current() == []


# --------------------------------------------------------------------------- #
# SPRINT-12: the code -> route -> schema guard SPRINT-1 deferred
# --------------------------------------------------------------------------- #
def _schema_props(spec, ref_or_schema):
    s = ref_or_schema
    if "$ref" in s:
        s = spec["components"]["schemas"][s["$ref"].rsplit("/", 1)[-1]]
    if s.get("type") == "array":
        return _schema_props(spec, s["items"])
    return s.get("properties", {})


def test_every_emitting_route_documents_advisories(app, client):
    """Each route a registered code is emitted from documents ``advisories`` on
    every 2xx JSON response schema it declares."""
    spec = client.get("/openapi.json").get_json()
    real = {c: r for c, r in A.EMITTERS.items() if c not in _TEST_CODES}
    assert {"reopen_without_flag", "sprint_missing"} <= set(real)
    for code, routes in real.items():
        assert routes, f"{code} has no emitting route"
        for method, path in routes:
            op = spec["paths"][path][method]
            ok = [s for st, r in op["responses"].items() if st.startswith("2")
                  for s in [r.get("content", {}).get("application/json", {}).get("schema")]
                  if s]
            assert ok, (code, method, path)
            for schema in ok:
                assert "advisories" in _schema_props(spec, schema), (code, method, path)


def test_an_unregistered_code_is_dropped(app, caplog, monkeypatch):
    monkeypatch.setattr(A, "EMITTERS", {k: v for k, v in A.EMITTERS.items()
                                        if k not in _TEST_CODES})
    with caplog.at_level(logging.INFO, logger="app.advisories"):
        with app.test_request_context("/x", method="POST"):
            A.add("not_registered", message="m")
            assert A.current() == []
    assert any(r.levelno == logging.ERROR for r in caplog.records
               if r.name == "app.advisories")
