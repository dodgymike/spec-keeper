"""TELEM-3: the model price table, run pricing, and the agent-run reaper.

Runs on every backend in ``TEST_BACKENDS``. Contract: DECISIONS.md, TELEM-1
("Pricing", "Statuses and freezing"). The shared ``app``/``client`` fixtures run
in auth-open local mode; the billing gate tests build a Cognito app per backend.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import billing, helpers
from app.storage import agent_runs as AR
from app.storage import keys as K
from app.storage import model_prices as MP
from app.storage.errors import InvalidInput

C = "claude-opus-5-5|normal|standard|base"
FAST = "claude-opus-5-5|fast|standard|base"
RUNS = "/api/v1/projects/demo/agent-runs"


def _now():
    return datetime.now(timezone.utc)


def _ok(resp, code):
    assert resp.status_code == code, (resp.status_code, resp.get_json())
    return resp.get_json()


class _Row:
    def __init__(self, cls, cur, mtok, req=None):
        self.price_class, self.currency = cls, cur
        self.per_mtok_minor, self.per_request_minor = mtok, req or {}


# --------------------------------------------------------------------------- #
# Pricing arithmetic (shared code, so both backends price identically)
# --------------------------------------------------------------------------- #
def test_price_usage_exact_and_half_even():
    rows = {C: _Row(C, "USD", {"input": 1500, "output": 7500, "cache_read": 150},
                    {"web_search": 1})}
    usage = {C: {"input": 1_000_000, "output": 200_000, "cache_read": 3_000_000,
                 "thinking": 150_000, "api_calls": 9, "web_search_requests": 2}}
    # 1500 + 0.2*7500 + 3*150 = 3450, + 2 requests * 1 = 3452 (thinking/api_calls free)
    assert MP.price_usage(usage, rows.get) == {"costs": {"USD": 3452}, "unpriced": []}
    # Half-even: 500_000 tokens at 1 minor/Mtok = 0.5 -> 0; 1_500_000 -> 1.5 -> 2.
    one = {C: _Row(C, "USD", {"input": 1})}
    assert MP.price_usage({C: {"input": 500_000}}, one.get)["costs"] == {"USD": 0}
    assert MP.price_usage({C: {"input": 1_500_000}}, one.get)["costs"] == {"USD": 2}
    assert MP.price_usage({C: {"input": 2_500_000}}, one.get)["costs"] == {"USD": 2}


def test_unknown_or_partly_priced_class_is_unpriced_never_zero():
    rows = {C: _Row(C, "USD", {"input": 100})}
    out = MP.price_usage({C: {"input": 10, "output": 5}, FAST: {"input": 1}}, rows.get)
    assert out == {"costs": {}, "unpriced": [FAST, C]}  # sorted class order
    # A zero count needs no price.
    assert MP.price_usage({C: {"input": 10 ** 6, "output": 0}}, rows.get)["costs"] == {"USD": 100}


def test_currencies_are_never_mixed():
    rows = {C: _Row(C, "USD", {"input": 100}), FAST: _Row(FAST, "EUR", {"input": 200})}
    out = MP.price_usage({C: {"input": 10 ** 6}, FAST: {"input": 10 ** 6}}, rows.get)
    assert out["costs"] == {"EUR": 200, "USD": 100}


@pytest.mark.parametrize("bad", [
    {"price_class": "opus", "currency": "USD", "per_mtok_minor": {"input": 1}},
    {"price_class": C, "currency": "usd", "per_mtok_minor": {"input": 1}},
    {"price_class": C, "currency": "USD", "per_mtok_minor": {"input": 1.5}},
    {"price_class": C, "currency": "USD", "per_mtok_minor": {"input": -1}},
    {"price_class": C, "currency": "USD", "per_mtok_minor": {"thinking": 1}},
    {"price_class": C, "currency": "USD", "per_mtok_minor": {}},
    {"price_class": C, "currency": "USD", "per_mtok_minor": {"input": 1},
     "effective_from": "2026-01-01T00:00:00"},
    {"price_class": C, "currency": "USD", "per_mtok_minor": {"input": 1}, "x": 1},
])
def test_invalid_price_rows(bad):
    with pytest.raises(InvalidInput):
        MP.validate_new(bad, now=_now())


# --------------------------------------------------------------------------- #
# Storage: insert-only, effective-dated, identical on both backends
# --------------------------------------------------------------------------- #
def _add(app, cls=C, cur="USD", mtok=None, eff=None, by="op"):
    data = {"price_class": cls, "currency": cur, "per_mtok_minor": mtok or {"input": 100}}
    if eff is not None:
        data["effective_from"] = eff.isoformat()
    with app.app_context():
        return app.storage.create_model_price(data, created_by=by)


def test_effective_dated_lookup(app):
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    a = _add(app, mtok={"input": 100}, eff=t0)
    b = _add(app, mtok={"input": 200}, eff=t0 + timedelta(days=10))
    _add(app, cls=FAST, mtok={"input": 999}, eff=t0)
    with app.app_context():
        s = app.storage
        assert s.model_price_at(C, t0 - timedelta(seconds=1)) is None
        assert s.model_price_at(C, t0).public_id == a.public_id
        assert s.model_price_at(C, t0 + timedelta(days=9)).public_id == a.public_id
        assert s.model_price_at(C, t0 + timedelta(days=10)).public_id == b.public_id
        # A back-dated correction (same effective_from, later created_at) wins.
        c = s.create_model_price({"price_class": C, "currency": "USD",
                                  "per_mtok_minor": {"input": 150},
                                  "effective_from": t0.isoformat()}, created_by="op")
        assert s.model_price_at(C, t0 + timedelta(days=1)).public_id == c.public_id
        rows = s.list_model_prices()
        assert [r.price_class for r in rows] == sorted(r.price_class for r in rows)
        assert len(s.list_model_prices(price_class=C)) == 3
        assert rows == sorted(rows, key=MP.sort_key)
        assert all(r.created_by == "op" and r.effective_from.tzinfo for r in rows)


def test_price_agent_run_at_its_fixed_started_at(app, client, project):
    t0 = _now() - timedelta(hours=5)
    _add(app, mtok={"input": 1000, "output": 5000}, eff=t0 - timedelta(days=1))
    _add(app, mtok={"input": 9999, "output": 9999}, eff=t0 + timedelta(hours=1))
    body = {"contract": "agent-run/1", "run_id": str(uuid.uuid4()), "seq": 1,
            "status": "running", "started_at": t0.isoformat(),
            "usage": {C: {"input": 2_000_000, "output": 100_000}, FAST: {"input": 7}}}
    _ok(client.post(RUNS, json=body), 201)
    with app.app_context():
        run = app.storage.get_agent_run("demo", body["run_id"])
        out = billing.price_agent_run(app.storage, run)
    # Priced by the row in force at started_at (2*1000 + 0.1*5000), not the later one.
    assert out == {"costs": {"USD": 2500}, "unpriced": [FAST]}


# --------------------------------------------------------------------------- #
# The reaper
# --------------------------------------------------------------------------- #
def _run(**kw):
    b = {"contract": "agent-run/1", "run_id": str(uuid.uuid4()), "seq": 10,
         "status": "running", "started_at": (_now() - timedelta(hours=2)).isoformat()}
    b.update(kw)
    return b


def _reap(app, slug="demo", future=True, limit=500):
    cutoff = _now() + timedelta(hours=1) if future else _now() - timedelta(hours=1)
    with app.app_context():
        return app.storage.reap_agent_runs(slug, cutoff=cutoff, limit=limit)


def _stored(app, rid, slug="demo"):
    with app.app_context():
        return app.storage.get_agent_run(slug, rid)


def _marker(app, rid, slug="demo"):
    if app._backend != "dynamodb":
        return None
    it = app._dynamo_table.get_item(Key={"PK": K.pk(slug), "SK": K.run_index_sk(rid)},
                                    ConsistentRead=True).get("Item")
    return None if it is None else ("GSI2PK" in it)


def test_reaper_closes_only_stale_open_runs(app, client, project):
    act = _now() - timedelta(minutes=30)
    stale = _run(last_activity_at=act.isoformat())
    blocked = _run(status="blocked")
    done = _run(status="completed", ended_at=_now().isoformat())
    for b in (stale, blocked, done):
        _ok(client.post(RUNS, json=b), 201)
    assert _reap(app, future=False) == 0          # nothing is older than the TTL yet
    assert _reap(app) == 2
    for b in (stale, blocked):
        got = _stored(app, b["run_id"])
        assert (got["status"], got["source"]) == ("aborted", "reaped")
        assert _marker(app, b["run_id"]) in (None, False)
    got = _stored(app, stale["run_id"])
    assert abs((got["ended_at"] - act).total_seconds()) < 1
    # The blocked run had no last_activity_at: it ends at its last post's receipt.
    got = _stored(app, blocked["run_id"])
    assert got["ended_at"] == got["last_received_at"]
    assert _stored(app, done["run_id"])["source"] == "producer"
    assert _reap(app) == 0                        # idempotent


def test_reaped_run_reopens_and_reaper_respects_limit(app, client, project):
    runs = [_run() for _ in range(3)]
    for b in runs:
        _ok(client.post(RUNS, json=b), 201)
    assert _reap(app, limit=2) == 2
    assert _reap(app, limit=2) == 1
    b = runs[0]
    out = _ok(client.post(RUNS, json=dict(b, seq=11)), 200)
    assert (out["applied"], out["status"]) == (True, "running")
    assert _marker(app, b["run_id"]) in (None, True)
    assert _stored(app, b["run_id"])["source"] == "producer"
    assert _reap(app) == 1


def test_reaper_reconciles_stale_markers_dynamodb(app, client, project):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB marker reconciliation")
    t = app._dynamo_table
    b = _run()
    _ok(client.post(RUNS, json=b), 201)
    _ok(client.post(RUNS, json=dict(b, seq=20, status="completed",
                                    ended_at=_now().isoformat())), 200)
    # Break the invariant by hand: a terminal run still marked open.
    t.update_item(Key={"PK": K.pk("demo"), "SK": K.run_index_sk(b["run_id"])},
                  UpdateExpression="SET GSI2PK = :p, GSI2SK = :s",
                  ExpressionAttributeValues={":p": K.gsi2_open_runs_pk("demo"),
                                             ":s": b["run_id"]})
    # And an orphan pointer whose run does not exist.
    ghost = str(uuid.uuid4())
    t.put_item(Item={"PK": K.pk("demo"), "SK": K.run_index_sk(ghost), "run_id": ghost,
                     "project_public_id": "gone", "GSI2PK": K.gsi2_open_runs_pk("demo"),
                     "GSI2SK": ghost})
    assert _reap(app) == 0
    assert _marker(app, b["run_id"]) is False
    assert "Item" not in t.get_item(Key={"PK": K.pk("demo"), "SK": K.run_index_sk(ghost)})
    assert _stored(app, b["run_id"])["status"] == "completed"


def test_reaper_loses_to_a_racing_post(app, client, project, monkeypatch):
    """A post that lands between the reaper's read and its close wins: the
    close is conditioned on the seq it read (DynamoDB) or the row lock and
    the re-evaluated WHERE (Postgres)."""
    b = _run()
    _ok(client.post(RUNS, json=b), 201)
    if app._backend == "dynamodb":
        real = app.storage._batch_get_runs

        def read_then_race(slug, ids):
            out = real(slug, ids)
            _ok(app.test_client().post(RUNS, json=dict(b, seq=11)), 200)
            return out

        monkeypatch.setattr(app.storage, "_batch_get_runs", read_then_race)
        assert _reap(app) == 0
        got = _stored(app, b["run_id"])
        assert (got["status"], got["seq"]) == ("running", 11)
    else:
        # Postgres: a post that holds the row lock is skipped (SKIP LOCKED),
        # and the run is reaped once the lock is gone.
        import sqlalchemy as sa
        from app.extensions import db
        with app.app_context():
            conn = db.engine.connect()
            tx = conn.begin()
            conn.execute(sa.text("SELECT id FROM agent_runs WHERE run_id = :r FOR UPDATE"),
                         {"r": b["run_id"]})
            try:
                assert _reap(app) == 0
            finally:
                tx.rollback()
                conn.close()
        assert _stored(app, b["run_id"])["status"] == "running"
        assert _reap(app) == 1


def test_reaped_runs_are_always_terminal_on_both_backends(app, client, project):
    b = _run()
    _ok(client.post(RUNS, json=b), 201)
    _reap(app)
    got = _stored(app, b["run_id"])
    assert got["source"] == "reaped" and AR.is_terminal(got["status"])


def test_cli_reap_and_add_prices(app, client, project, tmp_path):
    _ok(client.post(RUNS, json=_run()), 201)
    import time
    time.sleep(0.5)  # past the 0.36 s TTL below
    runner = app.test_cli_runner()
    res = runner.invoke(args=["reap-agent-runs", "demo", "--ttl-hours", "0.0001"])
    assert res.exit_code == 0, res.output
    assert "demo: 1 run(s) reaped" in res.output
    assert runner.invoke(args=["reap-agent-runs", "nope"]).exit_code != 0
    f = tmp_path / "p.json"
    f.write_text(json.dumps([{"price_class": C, "currency": "USD",
                              "per_mtok_minor": {"input": 1500, "output": 7500}},
                             {"price_class": FAST, "currency": "USD",
                              "per_mtok_minor": {"input": 3000}}]))
    res = runner.invoke(args=["model-prices-add", str(f), "--by", "op"])
    assert res.exit_code == 0, res.output
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{"price_class": C, "currency": "USD",
                                "per_mtok_minor": {"input": 1}}, {"price_class": "x"}]))
    res = runner.invoke(args=["model-prices-add", str(bad), "--by", "op"])
    assert res.exit_code != 0 and "row 1" in res.output
    with app.app_context():
        assert len(app.storage.list_model_prices()) == 2   # nothing from the bad file


# --------------------------------------------------------------------------- #
# The billing-gated read route: money is billing-only, no oracle
# --------------------------------------------------------------------------- #
from tests.test_membership_roles import (  # noqa: E402
    G_ADMIN, G_HUMAN, G_READ, G_WRITE, GRANTOR, KID, _BACKENDS, _build, _tok)

MGR, STAFF, AGENT = (str(uuid.uuid4()) for _ in range(3))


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
def capp(request, jwks_patch):
    a = _build(request.param, enforced=True)
    yield a
    a._teardown()


def test_model_prices_route_is_billing_only(capp, rsa_key):
    c = capp.test_client()
    h = {"grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
         "mgr": _tok(rsa_key, MGR, [G_WRITE, G_HUMAN]),
         "staff": _tok(rsa_key, STAFF, [G_WRITE, G_HUMAN]),
         "agent": _tok(rsa_key, AGENT, [G_WRITE]),
         "admin": _tok(rsa_key, str(uuid.uuid4()), [G_ADMIN]),
         "client": _tok(rsa_key, str(uuid.uuid4()), [G_READ, "spec-clients"])}
    slug = f"mp-{uuid.uuid4().hex[:8]}"
    _ok(c.post("/api/v1/projects", json={"slug": slug, "name": "P"}, headers=h["grantor"]), 201)
    for sub, role in ((MGR, "manager"), (STAFF, "staff"), (AGENT, "writer")):
        _ok(c.post(f"/api/v1/projects/{slug}/members", json={"principal_sub": sub, "role": role},
                   headers=h["grantor"]), 201)
    with capp.app_context():
        capp.storage.create_model_price({"price_class": C, "currency": "USD",
                                         "per_mtok_minor": {"input": 1500}}, created_by="op")
    url = f"/api/v1/projects/{slug}/model-prices"
    rows = _ok(c.get(url, headers=h["mgr"]), 200)
    assert rows[0]["per_mtok_minor"] == {"input": 1500} and rows[0]["currency"] == "USD"
    missing = c.get(f"/api/v1/projects/nope-{uuid.uuid4().hex[:6]}/model-prices",
                    headers=h["mgr"])
    for who in ("staff", "agent", "admin", "client"):
        r = c.get(url, headers=h[who])
        assert r.status_code == 404, (who, r.get_json())
        if who != "client":
            assert r.get_json()["message"] == f"Project '{slug}' not found."
    assert missing.status_code == 404
    # a write needs billing (404 otherwise) AND the global price authority (403): 7e71f6fa
    assert c.post(url, json={}, headers=h["staff"]).status_code == 404
    r = c.post(url, json={}, headers=h["mgr"])
    assert r.status_code == 403 and "global" in r.get_json()["message"]


def test_openapi_marks_price_amounts_as_money(client):
    spec = client.get("/openapi.json").get_json()
    props = spec["components"]["schemas"]["ModelPriceOut"]["properties"]
    for k in ("per_mtok_minor", "per_request_minor", "currency"):
        assert props[k].get("x-money") is True, k
    post = spec["paths"]["/api/v1/projects/{slug}/model-prices"]["post"]  # 7e71f6fa
    assert {"201", "403", "404", "422", "503"} <= set(post["responses"])
    # the 201 rows are ModelPriceOut, whose amounts and currency are x-money
    out = post["responses"]["201"]["content"]["application/json"]["schema"]
    assert out["$ref"].endswith("/ModelPriceBatchOut")


def test_reaper_limit_picks_the_same_runs_on_both_backends(app, client, project):
    """Oldest last_received_at first (then run_id): the two backends close the
    same runs when --limit stops a sweep early."""
    import time
    order = []
    for _ in range(3):
        b = _run()
        _ok(client.post(RUNS, json=b), 201)
        order.append(b["run_id"])
        time.sleep(0.01)
    assert _reap(app, limit=2) == 2
    states = [_stored(app, r)["status"] for r in order]
    assert states == ["aborted", "aborted", "running"]


def test_reaper_throttle_is_a_failure_not_a_skip_dynamodb(app, client, project, monkeypatch):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB transaction cancellation reasons")
    from app.storage.errors import BackendUnavailable, Conflict
    _ok(client.post(RUNS, json=_run()), 201)

    def throttled(actions):
        exc = Conflict("transaction condition failed")
        exc.cancellation_reasons = [{"Code": "ThrottlingError"}, {"Code": "None"}]
        raise exc

    monkeypatch.setattr(app.storage, "_transact_raw", throttled)
    with pytest.raises(BackendUnavailable):
        _reap(app)
    import time
    time.sleep(0.5)  # past the 0.36 s TTL below
    res = app.test_cli_runner().invoke(args=["reap-agent-runs", "demo", "--ttl-hours", "0.0001"])
    assert res.exit_code != 0 and "FAILED" in res.output
