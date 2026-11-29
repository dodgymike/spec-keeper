"""CCPLUGIN-12: the agent-run read API (list, detail, ack) and its visibility
matrix (H-P3; CC_PLUGIN_DEEPDIVE.md §7.4). CCPLUGIN-13's summary is in
tests/test_telemetry_summary.py.

Runs on every backend in ``TEST_BACKENDS``. The shared ``app``/``client``
fixtures are auth-open local mode (every reader sees everything); the matrix at
the bottom builds a Cognito app per backend.
"""
from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import helpers
from app import telemetry as TM
from app.storage import model_prices as MP
from tests.test_membership_roles import (
    G_ADMIN, G_HUMAN, G_READ, G_WRITE, GRANTOR, KID, _BACKENDS, _build, _tok,
)

RUNS = "/api/v1/projects/demo/agent-runs"
OPUS = "claude-opus-5-5|normal|standard|base"
HAIKU = "claude-haiku-5-5|normal|standard|base"
#: Keys only a billing holder may receive, on a run and on a summary row.
RUN_MONEY = {"agent_sub", "human_wait_seconds", "usage", "producer_cost", "prompt", "cost"}
ROW_MONEY = {"human_wait_seconds", "tokens", "cost"}


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _run(started, **kw):
    body = {"contract": "agent-run/1", "run_id": str(uuid.uuid4()), "seq": 10,
            "status": "running", "started_at": started.isoformat(),
            "wall_seconds": 600, "active_seconds": 400, "human_wait_seconds": 100,
            "usage": {OPUS: {"input": 1_000_000, "output": 10}},
            "human": {"prompt_ids": ["p1"], "prompt_count": 1, "interrupts": 0,
                      "tool_denials": 0},
            "errors": {"tool_errors": {"Bash": 2}, "api_errors": 1},
            "prompt": {"sha256": "a" * 64, "length": 9, "redactions": 0},
            "producer_cost": {"usd_micros": 5, "source": "cc-cost-state"},
            "events": [{"event": "started", "at": started.isoformat(), "event_id": "e1"}]}
    body.update(kw)
    return body


def _ok(resp, code=200):
    assert resp.status_code == code, (resp.status_code, resp.get_json())
    return resp.get_json()


def _post(client, body, slug="demo"):
    _ok(client.post(f"/api/v1/projects/{slug}/agent-runs", json=body), 201)
    return body["run_id"]


def _price(app, cls, minor_per_mtok, eff="2026-01-01T00:00:00+00:00", currency="USD"):
    with app.app_context():
        return app.storage.create_model_price(
            {"price_class": cls, "currency": currency, "effective_from": eff,
             "per_mtok_minor": {"input": minor_per_mtok, "output": minor_per_mtok}},
            created_by="test")


# --------------------------------------------------------------------------- #
# List: order, paging, filters
# --------------------------------------------------------------------------- #
def test_list_is_newest_first_and_pages_by_link(app, client, project):
    base = _now() - timedelta(hours=10)
    ids = [_post(client, _run(base + timedelta(minutes=i))) for i in range(7)]
    seen, url = [], RUNS + "?limit=3"
    while True:
        r = client.get(url)
        page = _ok(r)
        seen += [x["run_id"] for x in page]
        if r.headers["X-Has-More"] == "false":
            assert "Link" not in r.headers
            break
        url = r.headers["Link"].split(">")[0].lstrip("<")
    assert seen == list(reversed(ids))


def test_equal_start_times_order_by_run_id_descending(app, client, project):
    t = _now() - timedelta(hours=1)
    ids = [_post(client, _run(t)) for _ in range(4)]
    assert [x["run_id"] for x in _ok(client.get(RUNS))] == sorted(ids, reverse=True)


def test_filters(app, client, project):
    t = _now() - timedelta(hours=5)
    task = _ok(client.post("/api/v1/projects/demo/tasks", json={"title": "T"}), 201)["public_id"]
    _ok(client.post("/api/v1/projects/demo/epics", json={"key": "E1", "title": "Epic"}), 201)
    etask = _ok(client.post("/api/v1/projects/demo/tasks",
                            json={"title": "U", "epic_key": "E1"}), 201)["public_id"]
    a = _post(client, _run(t, task_id=task, agent_label="reviewer"))
    b = _post(client, _run(t + timedelta(minutes=1), task_id=etask, agent_label="security",
                           usage={HAIKU: {"input": 5}}))
    c = _post(client, _run(t + timedelta(minutes=2)))

    def ids(q):
        return {x["run_id"] for x in _ok(client.get(RUNS + q))}

    assert ids("") == {a, b, c}
    assert ids(f"?task={task}") == {a}
    assert ids("?epic=E1") == {b}
    assert ids("?agent=reviewer") == {a}
    assert ids("?model=claude-haiku-5-5") == {b}
    assert ids("?model=claude-opus-5-5") == {a, c}
    frm = (t + timedelta(minutes=1)).isoformat().replace("+", "%2B")
    to = (t + timedelta(minutes=2)).isoformat().replace("+", "%2B")
    assert ids(f"?from={frm}&to={to}") == {b}          # half-open: [from, to)
    assert ids(f"?to={frm}") == {a}
    assert ids(f"?from={to}") == {c}
    assert ids("?epic=NOPE") == set()


def test_filtered_paging_follows_link_with_the_filter(app, client, project):
    t = _now() - timedelta(hours=8)
    mine = [_post(client, _run(t + timedelta(minutes=2 * i), agent_label="reviewer"))
            for i in range(5)]
    for i in range(5):
        _post(client, _run(t + timedelta(minutes=2 * i + 1), agent_label="security"))
    seen, url = [], RUNS + "?agent=reviewer&limit=2"
    while url:
        r = client.get(url)
        seen += [x["run_id"] for x in _ok(r)]
        url = (r.headers["Link"].split(">")[0].lstrip("<")
               if r.headers["X-Has-More"] == "true" else None)
        assert url is None or "agent=reviewer" in url
    assert seen == list(reversed(mine))


@pytest.mark.parametrize("q", ["?task=abc", "?limit=0", "?limit=201", "?agent=a%20b",
                               "?from=2026-01-01T00:00:00",
                               "?from=2026-02-01T00:00:00Z&to=2026-01-01T00:00:00Z"])
def test_bad_queries_are_422(client, project, q):
    assert client.get(RUNS + q).status_code == 422


def test_from_and_to_survive_the_link_with_any_offset(app, client, project):
    """Reviewer P2-6: a non-UTC offset with microseconds round-trips through Link."""
    t = _now() - timedelta(hours=6)
    ids = [_post(client, _run(t + timedelta(minutes=i, microseconds=7))) for i in range(5)]
    tz = timezone(timedelta(hours=5, minutes=30))
    frm = (t + timedelta(minutes=1)).astimezone(tz).isoformat().replace("+", "%2B")
    to = (t + timedelta(minutes=4, microseconds=7)).astimezone(tz).isoformat().replace("+", "%2B")
    seen, url = [], RUNS + f"?from={frm}&to={to}&limit=1"
    while url:
        r = client.get(url)
        seen += [x["run_id"] for x in _ok(r)]
        url = (r.headers["Link"].split(">")[0].lstrip("<")
               if r.headers["X-Has-More"] == "true" else None)
    assert seen == list(reversed(ids[1:4]))       # [from, to), every page kept the range


def test_the_list_reads_without_events_or_producer(app, client, project, monkeypatch):
    from app.storage import agent_runs as AR
    seen = []
    real = app.storage.iter_agent_runs

    def spy(*a, **kw):
        seen.append((kw.get("omit"), kw.get("max_rows")))
        return real(*a, **kw)

    _post(client, _run(_now() - timedelta(hours=1)))
    monkeypatch.setattr(app.storage, "iter_agent_runs", spy)
    (row,) = _ok(client.get(RUNS))
    assert seen == [(AR.LIST_OMIT, TM.MAX_RUNS_READ)]
    assert "prompt" in row and "producer_cost" in row   # auth-open: a billing reader


def test_offset_past_the_read_bound_is_422(client, project):
    assert client.get(RUNS + "?offset=5001").status_code == 422
    assert client.get(RUNS + "?offset=5000").status_code == 200


def test_reading_too_many_runs_is_422_never_partial(app, client, project, monkeypatch):
    t = _now() - timedelta(hours=3)
    for i in range(5):
        _post(client, _run(t + timedelta(minutes=i), agent_label="security"))
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 3)
    # Unfiltered, a page needs only limit + 1 runs: never refused.
    assert len(_ok(client.get(RUNS + "?limit=2"))) == 2
    # A filter that matches nothing has to read past the bound: refused.
    r = client.get(RUNS + "?agent=reviewer")
    assert r.status_code == 422 and r.get_json()["code"] == "too_many_runs"


def test_unknown_project_is_404(client):
    assert client.get("/api/v1/projects/nope/agent-runs").status_code == 404
    assert client.get("/api/v1/projects/nope/agent-runs/summary?group_by=task").status_code == 404


# --------------------------------------------------------------------------- #
# Detail and ack
# --------------------------------------------------------------------------- #
def test_detail_has_events_and_producer_and_list_does_not(app, client, project):
    rid = _post(client, _run(_now() - timedelta(hours=1),
                             producer={"name": "spec-keeper-cc-plugin", "version": "0.1.0"}))
    d = _ok(client.get(f"{RUNS}/{rid}"))
    assert d["events"][0]["event"] == "started" and d["producer"]["name"] == "spec-keeper-cc-plugin"
    assert d["models"] == ["claude-opus-5-5"]
    assert d["human"] == {"prompt_count": 1, "marked_corrections": 0, "interrupts": 0,
                          "tool_denials": 0}
    assert "prompt_ids" not in str(d)
    (row,) = _ok(client.get(RUNS))
    assert "events" not in row and "producer" not in row


@pytest.mark.parametrize("rid", ["not-a-uuid", str(uuid.uuid4()), str(uuid.uuid4()).upper()])
def test_detail_and_ack_of_a_missing_run_are_404(client, project, rid):
    for url in (f"{RUNS}/{rid}", f"{RUNS}/{rid}/ack"):
        r = client.get(url)
        assert r.status_code == 404 and r.get_json()["message"] == "Agent run not found."


def test_ack_is_seq_and_status_only(app, client, project):
    body = _run(_now() - timedelta(hours=1))
    _post(client, body)
    assert _ok(client.get(f"{RUNS}/{body['run_id']}/ack")) == {
        "run_id": body["run_id"], "seq": 10, "status": "running"}


# --------------------------------------------------------------------------- #
# Pricing: one price-table read per request, answers identical to the per-class read
# --------------------------------------------------------------------------- #
def test_cost_matches_the_per_class_storage_read(app, client, project):
    from app import billing
    t = _now() - timedelta(hours=2)
    _price(app, OPUS, 1500)
    _price(app, OPUS, 2000, eff=(t + timedelta(minutes=30)).isoformat())   # in force for the 2nd
    r1 = _post(client, _run(t))
    r2 = _post(client, _run(t + timedelta(minutes=45), usage={OPUS: {"input": 3_333_333},
                                                              HAIKU: {"input": 1}}))
    rows = {x["run_id"]: x for x in _ok(client.get(RUNS))}
    with app.app_context():
        for rid in (r1, r2):
            expect = billing.price_agent_run(app.storage, app.storage.get_agent_run("demo", rid))
            assert rows[rid]["cost"] == expect, rid
    assert rows[r1]["cost"] == {"costs": {"USD": 1500}, "unpriced": []}
    assert rows[r2]["cost"] == {"costs": {"USD": 6667}, "unpriced": [HAIKU]}


def test_pricing_many_runs_reads_the_price_table_once(app, client, project, monkeypatch):
    t = _now() - timedelta(hours=20)
    _price(app, OPUS, 1500)
    _price(app, HAIKU, 100)
    for i in range(120):
        _post(client, _run(t + timedelta(seconds=i), usage={OPUS: {"input": i + 1},
                                                            HAIKU: {"input": 2 * i + 1}}))
    calls = {"list": 0, "at": 0}
    real_list = app.storage.list_model_prices

    def counting_list(**kw):
        calls["list"] += 1
        return real_list(**kw)

    def no_point_reads(*a, **kw):
        calls["at"] += 1
        raise AssertionError("per-run price read")

    monkeypatch.setattr(app.storage, "list_model_prices", counting_list)
    monkeypatch.setattr(app.storage, "model_price_at", no_point_reads)
    assert len(_ok(client.get(RUNS + "?limit=200"))) == 120
    assert calls == {"list": 1, "at": 0}
    _ok(client.get(RUNS + "/summary?group_by=model"))
    assert calls == {"list": 2, "at": 0}


def test_price_book_answers_exactly_as_newest():
    """Randomised: ties on effective_from broken by created_at then public_id."""
    from types import SimpleNamespace as NS
    rnd = random.Random(1234)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    for i in range(300):
        rows.append(NS(price_class=rnd.choice(["a|normal|x|base", "b|fast|x|long"]),
                       effective_from=base + timedelta(days=rnd.randint(0, 9)),
                       created_at=base + timedelta(seconds=rnd.randint(0, 3)),
                       public_id=str(uuid.UUID(int=rnd.getrandbits(128))),
                       currency="USD", per_mtok_minor={"input": i}, per_request_minor={}))
    book = MP.PriceBook(rows)
    for _ in range(2000):
        cls = rnd.choice(["a|normal|x|base", "b|fast|x|long", "c|normal|x|base"])
        at = base + timedelta(days=rnd.randint(-1, 11), hours=rnd.choice([0, 0, 5]))
        assert book.at(cls, at) is MP.newest(rows, cls, at), (cls, at)


# --------------------------------------------------------------------------- #
# The visibility matrix (H-P3), Cognito on, both backends
# --------------------------------------------------------------------------- #
STAFF, MANAGER, AGENT_A, AGENT_B, OUTSIDER = (str(uuid.uuid4()) for _ in range(5))


@pytest.fixture(scope="module")
def rsa_key():
    from cryptography.hazmat.primitives.asymmetric import rsa
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def jwks_patch(monkeypatch, rsa_key):
    import jwt
    algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    k = algo.to_jwk(rsa_key.public_key(), as_dict=True)
    k.update({"kid": KID, "use": "sig", "alg": "RS256"})
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: {"keys": [k]})
    helpers._reset_jwks_cache()
    yield
    helpers._reset_jwks_cache()


@pytest.fixture(params=_BACKENDS)
def world(request, jwks_patch, rsa_key):
    a = _build(request.param, enforced=True)
    c = a.test_client()
    h = {"grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
         "staff": _tok(rsa_key, STAFF, [G_READ, G_HUMAN]),
         "manager": _tok(rsa_key, MANAGER, [G_READ, G_HUMAN]),
         "a": _tok(rsa_key, AGENT_A, [G_WRITE]), "b": _tok(rsa_key, AGENT_B, [G_WRITE]),
         "outsider": _tok(rsa_key, OUTSIDER, [G_READ, G_HUMAN]),
         "client": _tok(rsa_key, str(uuid.uuid4()), [G_READ, "spec-clients"])}
    slug = f"rr-{uuid.uuid4().hex[:8]}"
    _ok(c.post("/api/v1/projects", json={"slug": slug, "name": "P"}, headers=h["grantor"]), 201)
    for sub, role in ((STAFF, "staff"), (MANAGER, "manager"), (AGENT_A, "writer"),
                      (AGENT_B, "writer")):
        _ok(c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": role}, headers=h["grantor"]), 201)
    body = _run(_now() - timedelta(hours=1))
    _ok(c.post(f"/api/v1/projects/{slug}/agent-runs", json=body, headers=h["a"]), 201)
    with a.app_context():
        a.storage.create_model_price(
            {"price_class": OPUS, "currency": "USD", "effective_from": "2026-01-01T00:00:00Z",
             "per_mtok_minor": {"input": 1500, "output": 7500}}, created_by="test")
    yield a, c, slug, h, body["run_id"]
    a._teardown()


def _urls(slug, rid):
    base = f"/api/v1/projects/{slug}/agent-runs"
    return {"list": base, "detail": f"{base}/{rid}", "summary": f"{base}/summary?group_by=task",
            "ack": f"{base}/{rid}/ack"}


def test_staff_see_durations_counts_models_and_errors_but_no_money(world):
    _a, c, slug, h, rid = world
    u = _urls(slug, rid)
    (row,) = _ok(c.get(u["list"], headers=h["staff"]))
    detail = _ok(c.get(u["detail"], headers=h["staff"]))
    for r in (row, detail):
        assert not RUN_MONEY & set(r), sorted(RUN_MONEY & set(r))
        assert (r["wall_seconds"], r["active_seconds"]) == (600, 400)
        assert r["models"] == ["claude-opus-5-5"]
        assert r["errors"]["tool_errors"] == {"Bash": 2} and r["human"]["prompt_count"] == 1
    s = _ok(c.get(u["summary"], headers=h["staff"]))
    for r in s["rows"] + [s["totals"]]:
        assert not ROW_MONEY & set(r), sorted(ROW_MONEY & set(r))
        assert r["runs"] == 1 and r["wall_seconds"] == 600 and r["human_prompts"] == 1


def test_billing_holders_also_see_tokens_cost_and_prompt_data(world):
    _a, c, slug, h, rid = world
    u = _urls(slug, rid)
    (row,) = _ok(c.get(u["list"], headers=h["manager"]))
    detail = _ok(c.get(u["detail"], headers=h["manager"]))
    for r in (row, detail):
        assert RUN_MONEY <= set(r), sorted(RUN_MONEY - set(r))
        assert r["usage"] == {OPUS: {"input": 1_000_000, "output": 10}}
        assert r["cost"] == {"costs": {"USD": 1500}, "unpriced": []}
        assert r["prompt"]["sha256"] == "a" * 64 and r["agent_sub"] == AGENT_A
        assert r["human_wait_seconds"] == 100
    s = _ok(c.get(u["summary"], headers=h["manager"]))
    assert s["totals"]["tokens"]["claude-opus-5-5"]["input"] == 1_000_000
    assert s["totals"]["cost"] == {"costs": {"USD": 1500}, "unpriced": []}


def test_staff_read_never_reads_the_price_table(world, monkeypatch):
    a, c, slug, h, rid = world

    def boom(**kw):
        raise AssertionError("price read for a reader without billing")

    monkeypatch.setattr(a.storage, "list_model_prices", boom)
    for url in _urls(slug, rid).values():
        if not url.endswith("/ack"):
            _ok(c.get(url, headers=h["staff"]))


def test_agents_read_only_their_own_ack(world):
    _a, c, slug, h, rid = world
    u = _urls(slug, rid)
    for k in ("list", "detail", "summary"):
        for who in ("a", "b"):
            r = c.get(u[k], headers=h[who])
            assert r.status_code == 403, (k, who)
            assert r.get_json()["message"] == helpers.RUN_READ_HUMANS_ONLY
    assert _ok(c.get(u["ack"], headers=h["a"])) == {"run_id": rid, "seq": 10, "status": "running"}
    # Another agent's run is the same 404 as a missing one: no oracle.
    other = c.get(u["ack"], headers=h["b"])
    missing = c.get(f"/api/v1/projects/{slug}/agent-runs/{uuid.uuid4()}/ack", headers=h["b"])
    assert other.status_code == missing.status_code == 404
    assert other.get_data() == missing.get_data()
    # People do not use the ack (the writer gate refuses them).
    assert c.get(u["ack"], headers=h["manager"]).status_code == 403


def test_clients_get_the_unknown_url_404_everywhere(world):
    _a, c, slug, h, rid = world
    unknown = c.get("/api/v1/no-such-route", headers=h["client"])
    assert unknown.status_code == 404
    for k, url in _urls(slug, rid).items():
        r = c.get(url, headers=h["client"])
        assert r.status_code == 404, k
        assert r.get_data() == unknown.get_data(), k
    # And for a project that does not exist: the same bytes.
    r = c.get("/api/v1/projects/nope/agent-runs", headers=h["client"])
    assert r.get_data() == unknown.get_data()


def test_non_members_get_the_missing_project_404(world):
    _a, c, slug, h, rid = world
    nope = c.get("/api/v1/projects/no-such-project/agent-runs", headers=h["outsider"])
    assert nope.status_code == 404
    for k, url in _urls(slug, rid).items():
        if k == "ack":
            continue
        r = c.get(url, headers=h["outsider"])
        assert r.status_code == 404, k
        # Byte-identical to a missing project's, bar the slug it names.
        assert r.get_data().replace(slug.encode(), b"no-such-project") == nope.get_data(), k


def test_every_method_on_every_read_url_is_gated(world):
    """Reviewer P2-6: HEAD is gated like GET, other verbs are 405, OPTIONS passes."""
    _a, c, slug, h, rid = world
    u = _urls(slug, rid)
    for k in ("list", "detail", "summary"):
        assert c.head(u[k], headers=h["a"]).status_code == 403, k
        assert c.head(u[k], headers=h["client"]).status_code == 404, k
        for verb in (c.put, c.patch, c.delete):
            assert verb(u[k], headers=h["staff"]).status_code in (403, 405), (k, verb)
    assert c.head(u["ack"], headers=h["a"]).status_code == 200
    assert c.head(u["ack"], headers=h["staff"]).status_code == 403
    # GET /batch falls to /<run_id>: still behind the reader gate.
    base = f"/api/v1/projects/{slug}/agent-runs"
    assert c.get(base + "/batch", headers=h["a"]).status_code == 403
    assert c.get(base + "/batch", headers=h["staff"]).status_code == 404


def test_no_token_is_401(world):
    _a, c, slug, _h, rid = world
    for url in _urls(slug, rid).values():
        assert c.get(url).status_code == 401


def test_api_keys_mode_reads_are_refused(jwks_patch):
    for backend in _BACKENDS:
        a = _build(backend, enforced=False, cognito=False, api_keys=["k-1"])
        try:
            c = a.test_client()
            hdr = {"Authorization": "Bearer k-1"}
            _ok(c.post("/api/v1/projects", json={"slug": "ak", "name": "P"}, headers=hdr), 201)
            assert c.get("/api/v1/projects/ak/agent-runs", headers=hdr).status_code == 403
        finally:
            a._teardown()


def test_the_client_allow_list_has_no_agent_runs_route(app):
    eps = {r.endpoint for r in app.url_map.iter_rules() if "/agent-runs" in r.rule}
    assert {"telemetry.AgentRuns", "telemetry.AgentRunDetail", "telemetry.AgentRunAck",
            "telemetry.AgentRunSummary"} <= eps
    assert not {e for e, _m in helpers.CLIENT_ALLOWED_ENDPOINTS} & eps


def test_openapi_marks_the_money_fields(client):
    spec = client.get("/openapi.json").get_json()
    paths = spec["paths"]
    for p in ("/api/v1/projects/{slug}/agent-runs/{run_id}",
              "/api/v1/projects/{slug}/agent-runs/{run_id}/ack",
              "/api/v1/projects/{slug}/agent-runs/summary"):
        assert p in paths, p
    assert "get" in paths["/api/v1/projects/{slug}/agent-runs"]
    sch = spec["components"]["schemas"]
    for name, money in (("AgentRunOut", RUN_MONEY), ("AgentRunSummaryRowOut", ROW_MONEY)):
        props = sch[name]["properties"]
        assert {k for k, v in props.items() if v.get("x-money")} == money, name
    assert set(sch["AgentRunAckOut"]["properties"]) == {"run_id", "seq", "status"}
    # Declared output keys only (security P2-2): no free-form dicts on a run.
    assert "AgentRunErrorsOut" in str(sch["AgentRunOut"]["properties"]["errors"])
    assert "AgentRunEventOut" in str(sch["AgentRunDetailOut"]["properties"]["events"])


# --------------------------------------------------------------------------- #
# Read cost (performance gate, round 2): what a page is allowed to read
# --------------------------------------------------------------------------- #
def _count_run_reads(app, monkeypatch):
    """Count the runs an adapter materialises (each one a parsed item/row)."""
    st = app.storage
    name = "_run_item_view" if hasattr(st, "_run_item_view") else "_run_row_view"
    real = getattr(st, name)
    calls = {"n": 0}

    def counting(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(st, name, counting)
    return calls


def test_an_unfiltered_deep_offset_never_reads_the_skipped_runs(app, client, project, monkeypatch):
    t = _now() - timedelta(hours=4)
    ids = [_post(client, _run(t + timedelta(minutes=i))) for i in range(6)]
    calls = _count_run_reads(app, monkeypatch)
    page = _ok(client.get(RUNS + "?offset=3&limit=1"))
    assert [x["run_id"] for x in page] == [ids[2]]
    assert calls["n"] <= 2            # limit + 1, never the 3 skipped


def test_an_over_bound_summary_is_refused_before_any_run_is_read(app, client, project, monkeypatch):
    t = _now() - timedelta(hours=4)
    for i in range(5):
        _post(client, _run(t + timedelta(minutes=i)))
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 4)
    calls = _count_run_reads(app, monkeypatch)
    r = client.get(RUNS + "/summary?group_by=task")
    assert r.status_code == 422 and r.get_json()["code"] == "too_many_runs"
    assert calls["n"] == 0


def test_the_epic_filter_looks_each_task_up_once(app, client, project, monkeypatch):
    t = _now() - timedelta(hours=4)
    _ok(client.post("/api/v1/projects/demo/epics", json={"key": "E9", "title": "E"}), 201)
    tasks = [_ok(client.post("/api/v1/projects/demo/tasks", json={"title": f"T{i}"}), 201)["public_id"]
             for i in range(3)]
    for i in range(12):
        _post(client, _run(t + timedelta(minutes=i), task_id=tasks[i % 3]))
    seen = []
    real = app.storage.agent_run_task_epics

    def spy(slug, ids, **kw):
        seen.append((sorted(ids), kw.get("check_project", True)))
        return real(slug, ids, **kw)

    monkeypatch.setattr(app.storage, "agent_run_task_epics", spy)
    monkeypatch.setattr(TM, "CHUNK", 2)   # many chunks: the memo must still look each task up once
    assert _ok(client.get(RUNS + "?epic=E9")) == []
    looked_up = [i for ids, _c in seen for i in ids]
    assert sorted(looked_up) == sorted(tasks)
    assert [c for _ids, c in seen].count(True) <= 1


def test_dynamodb_a_filtered_list_reads_pointers_a_thousand_at_a_time(app, client, project, monkeypatch):
    if app.config.get("STORAGE_BACKEND") != "dynamodb":
        pytest.skip("DynamoDB call counts")
    t = _now() - timedelta(hours=10)
    for i in range(150):
        _post(client, _run(t + timedelta(seconds=i), agent_label="security"))
    st = app.storage
    calls = {"query": 0}
    real_query = st.table.query

    def q(**kw):
        if kw.get("IndexName"):          # pointer pages (the other Query is the price table)
            calls["query"] += 1
        return real_query(**kw)

    monkeypatch.setattr(st.table, "query", q)
    assert _ok(client.get(RUNS + "?agent=reviewer")) == []
    assert calls["query"] == 1        # one pointer page for 150 runs, not one per 100


def test_an_unknown_epic_is_an_empty_page_without_reading_runs(app, client, project, monkeypatch):
    t = _now() - timedelta(hours=4)
    for i in range(5):
        _post(client, _run(t + timedelta(minutes=i)))
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 2)   # a scan would 422; the epic check answers first
    calls = _count_run_reads(app, monkeypatch)
    r = client.get(RUNS + "?epic=NOPE")
    assert _ok(r) == [] and r.headers["X-Has-More"] == "false"
    assert calls["n"] == 0


def test_an_epic_naming_few_tasks_still_ends_its_page_early(app, client, project, monkeypatch):
    """Reviewer and reliability round 3: the epic lookup is batched, but a page that is
    full must not wait for 100 distinct tasks (here: one task) and read to the bound."""
    t = _now() - timedelta(hours=4)
    _ok(client.post("/api/v1/projects/demo/epics", json={"key": "E1", "title": "E"}), 201)
    task = _ok(client.post("/api/v1/projects/demo/tasks",
                           json={"title": "T", "epic_key": "E1"}), 201)["public_id"]
    ids = [_post(client, _run(t + timedelta(minutes=i), task_id=task)) for i in range(15)]
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 10)
    monkeypatch.setattr(TM, "CHUNK", 4)
    r = client.get(RUNS + "?epic=E1&limit=2")
    assert [x["run_id"] for x in _ok(r)] == [ids[14], ids[13]]
    assert r.headers["X-Has-More"] == "true"


def test_a_list_without_an_epic_filter_never_looks_tasks_up(app, client, project, monkeypatch):
    """Performance round 3 P1-1: only the epic filter needs task epics."""
    t = _now() - timedelta(hours=4)
    task = _ok(client.post("/api/v1/projects/demo/tasks", json={"title": "T"}), 201)["public_id"]
    for i in range(4):
        _post(client, _run(t + timedelta(minutes=i), task_id=task, agent_label="security"))
    calls = []
    monkeypatch.setattr(app.storage, "agent_run_task_epics",
                        lambda *a, **kw: calls.append(1) or {})
    for q in ("", "?limit=2", "?agent=security", "?agent=nobody", "?model=claude-opus-5-5",
              "?offset=2"):
        _ok(client.get(RUNS + q))
    assert calls == []


@pytest.mark.parametrize("chunk", [1000, 4])
def test_an_epic_page_the_bound_cuts_short_is_still_served(app, client, project, monkeypatch, chunk):
    """Data-reviewer round 3: 8 runs of one epic task, a bound of 6, limit=1: the page is
    full within the bound, so it is a 200 whatever the chunk, never too_many_runs."""
    t = _now() - timedelta(hours=4)
    _ok(client.post("/api/v1/projects/demo/epics", json={"key": "E1", "title": "E"}), 201)
    task = _ok(client.post("/api/v1/projects/demo/tasks",
                           json={"title": "T", "epic_key": "E1"}), 201)["public_id"]
    ids = [_post(client, _run(t + timedelta(minutes=i), task_id=task)) for i in range(8)]
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 6)
    monkeypatch.setattr(TM, "CHUNK", chunk)
    r = client.get(RUNS + "?epic=E1&limit=1")
    assert [x["run_id"] for x in _ok(r)] == [ids[7]] and r.headers["X-Has-More"] == "true"
    # A page the bound really cuts short is still the 422, never a partial page.
    _ok(client.post("/api/v1/projects/demo/epics", json={"key": "E2", "title": "E"}), 201)
    r = client.get(RUNS + "?epic=E2&limit=1")
    assert r.status_code == 422 and r.get_json()["code"] == "too_many_runs"


def test_filter_params_never_open_the_reader_gate_to_an_agent(world):
    """An agent is 403 on the summary however it is filtered (gate precedes args)."""
    _a, c, slug, h, rid = world
    base = f"/api/v1/projects/{slug}/agent-runs/summary?group_by=task"
    for who in ("a", "b"):
        for q in (f"&agent=a", "&model=claude-opus-5-5", "&epic=E1",
                  f"&task={uuid.uuid4()}", "&task=bad"):  # even an invalid one: 403, not 422
            assert c.get(base + q, headers=h[who]).status_code == 403, (who, q)
