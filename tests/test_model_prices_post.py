"""7e71f6fa: ``POST /projects/{slug}/model-prices``, the audited, billing-only
write of the GLOBAL model price table.

* Gate: billing on the URL's project (``write``; else the missing-project 404,
  byte-identical), THEN a global admin who is a billing grantor (else a fixed
  403, before the body is parsed).
* Insert-only, effective-dated, 1-25 rows; EVERY row validated before any is
  written; rows + one audit entry each + the Idempotency-Key record commit
  all-or-nothing, under the URL's project.
* A replay body carries no amount or currency (b25d80dc); a key is scoped to
  the caller; of N concurrent same-key posts exactly one writes.

Runs on every backend in ``TEST_BACKENDS``.
"""
from __future__ import annotations

import json
import re
import threading
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import helpers, schemas
from app.blueprints import model_prices as mp_bp
from app.storage import audit as AU
from app.storage import model_prices as MP
from app.storage.errors import InvalidInput, NotFound
from tests.test_membership_roles import (
    ADMIN, G_ADMIN, G_HUMAN, G_READ, G_WRITE, GRANTOR, KID, _BACKENDS, _build, _tok,
)

PA = str(uuid.uuid4())          # price admin: global admin + grantor + manager on the project
ADMIN_MGR = str(uuid.uuid4())   # global admin (human) + manager on the project, NOT a grantor
MGR = str(uuid.uuid4())         # manager (billing), not an admin
STAFF = str(uuid.uuid4())       # staff, no billing
MONEY_KEYS = ("currency", "per_mtok_minor", "per_request_minor")


def _cls(n):
    return f"test-model-{n}|normal|standard|base"


def _row(n, **kw):
    return {"price_class": _cls(n), "currency": "USD", "per_mtok_minor": {"input": 100 + n},
            "effective_from": "2026-11-01T00:00:00Z", **kw}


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
        "pa": _tok(rsa_key, PA, [G_ADMIN, G_HUMAN]),
        "pa_agent": _tok(rsa_key, PA, [G_ADMIN]),            # PA's sub without the human marker
        "admin_mgr": _tok(rsa_key, ADMIN_MGR, [G_ADMIN, G_HUMAN]),
        "mgr": _tok(rsa_key, MGR, [G_WRITE, G_HUMAN]),
        "staff": _tok(rsa_key, STAFF, [G_WRITE, G_HUMAN]),
        "admin": _tok(rsa_key, ADMIN, [G_ADMIN]),
        "client": _tok(rsa_key, str(uuid.uuid4()), [G_READ, "spec-clients"]),
    }


@pytest.fixture(params=_BACKENDS)
def env(request, h):
    app = _build(request.param, enforced=True)
    # PA must be a grantor AND a canonical uuid (audit actors are). This app's own config only.
    app.config["BILLING_GRANTOR_SUBS"] = frozenset({GRANTOR, PA})
    c = app.test_client()
    slug = f"mpp-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": slug, "name": "P"},
                  headers=h["grantor"]).status_code == 201
    for sub, role in ((PA, "manager"), (ADMIN_MGR, "manager"), (MGR, "manager"), (STAFF, "staff")):
        r = c.post(f"/api/v1/projects/{slug}/members", json={"principal_sub": sub, "role": role},
                   headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    yield app, c, slug
    app._teardown()


def _url(slug):
    return f"/api/v1/projects/{slug}/model-prices"


def _ours(app):
    with app.app_context():
        return [r for r in app.storage.list_model_prices() if r.price_class.startswith("test-model-")]


def _audit(app, slug, pid):
    with app.app_context():
        return app.storage.list_audit_entries(project=slug, entity_type="model_price", entity_id=pid)


# ------------------------------------------------------------------ the write
def test_a_price_admin_adds_rows_each_with_one_audit_entry(env, h):
    app, c, slug = env
    r = c.post(_url(slug), json={"prices": [_row(1), _row(2, per_request_minor={"web_search": 1000})]},
               headers=h["pa"])
    assert r.status_code == 201, r.get_json()
    rows = r.get_json()["prices"]
    assert [x["price_class"] for x in rows] == [_cls(1), _cls(2)]          # input order
    assert rows[0]["per_mtok_minor"] == {"input": 101} and rows[0]["currency"] == "USD"
    assert rows[1]["per_request_minor"] == {"web_search": 1000}
    assert all(x["created_by"] == PA for x in rows)
    stored = {x.public_id for x in _ours(app)}
    assert stored == {x["public_id"] for x in rows}
    listed = c.get(_url(slug), headers=h["mgr"]).get_json()
    assert {x["public_id"] for x in listed} >= stored
    for x in rows:
        (entry,) = _audit(app, slug, x["public_id"])
        assert entry.action == "create" and entry.actor_sub == PA
        assert entry.after["price_class"] == x["price_class"]
        assert entry.after["per_mtok_minor"] == x["per_mtok_minor"]
        assert entry.after["effective_from"] == "2026-11-01T00:00:00.000000Z"
    # the new price is the one in force (pricing reads it)
    with app.app_context():
        from datetime import datetime, timezone
        at = datetime(2026, 11, 2, tzinfo=timezone.utc)
        assert app.storage.model_price_at(_cls(1), at).public_id == rows[0]["public_id"]


# ------------------------------------------------------------------ the gate
def test_only_a_global_admin_grantor_with_billing_may_write(env, h):
    app, c, slug = env
    body = {"prices": [_row(3)]}
    nf = {"message": f"Project '{slug}' not found."}
    for who in ("staff", "admin", "pa_agent"):
        r = c.post(_url(slug), json=body, headers=h[who])
        assert r.status_code == 404, (who, r.get_json())
        assert r.get_json()["message"] == nf["message"], who
    assert c.post(_url(slug), json=body, headers=h["client"]).status_code == 404
    assert c.post(_url(slug), json=body).status_code == 401
    for who in ("mgr", "admin_mgr"):        # billing, but not the global price authority
        r = c.post(_url(slug), json=body, headers=h[who])
        assert r.status_code == 403, (who, r.get_json())
        assert r.get_json()["message"] == mp_bp.WRITE_FORBIDDEN
    # the 403 comes before the body is parsed: a malformed body still answers 403
    assert c.post(_url(slug), json={"nope": 1}, headers=h["mgr"]).status_code == 403
    # a grantor+admin WITHOUT billing on this project gets the missing-project 404
    other = f"mpp-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": other, "name": "Q"},
                  headers=h["grantor"]).status_code == 201
    assert c.post(_url(other), json=body, headers=h["pa"]).status_code == 404
    assert _ours(app) == []


def test_empty_grantor_list_means_nobody_can_write(env, h):
    app, c, slug = env
    app.config["BILLING_GRANTOR_SUBS"] = frozenset()
    assert c.post(_url(slug), json={"prices": [_row(4)]}, headers=h["pa"]).status_code == 403
    assert _ours(app) == []


# ------------------------------------------------------------------ validate all first
@pytest.mark.parametrize("bad", [
    {"per_mtok_minor": {}},                                   # storage rule: no amount at all
    {"effective_from": "1999-12-31T00:00:00Z"},               # storage rule: year range
    {"per_mtok_minor": {"thinking": 5}},                      # schema: unknown amount key
    {"per_mtok_minor": {"input": 1.5}},                       # schema: not an integer
    {"per_mtok_minor": {"input": 10 ** 9 + 1}},               # out of range
    {"currency": "usd"},
    {"price_class": "no-pipes"},
    {"surprise": True},                                       # unknown key
    {"effective_from": "2026-11-01T00:00:00"},                # naive
])
def test_one_bad_row_writes_nothing(env, h, bad):
    app, c, slug = env
    r = c.post(_url(slug), json={"prices": [_row(5), _row(6, **bad)]}, headers=h["pa"])
    assert r.status_code == 422, (bad, r.get_json())
    assert _ours(app) == []   # no row, so no audit entry can exist for one (entries are per row id)


@pytest.mark.parametrize("prices", [[], [_row(i) for i in range(MP.MAX_BATCH + 1)], None, {}])
def test_the_batch_is_1_to_25_rows(env, h, prices):
    app, c, slug = env
    assert c.post(_url(slug), json={"prices": prices}, headers=h["pa"]).status_code == 422
    assert _ours(app) == []


def test_a_full_batch_of_25_commits(env, h):
    """2n+2 = 52 DynamoDB actions with a key: inside the 100-action cap."""
    app, c, slug = env
    r = c.post(_url(slug), json={"prices": [_row(i) for i in range(MP.MAX_BATCH)]},
               headers={**h["pa"], "Idempotency-Key": "full-" + uuid.uuid4().hex})
    assert r.status_code == 201, r.get_json()
    assert len(_ours(app)) == MP.MAX_BATCH


# ------------------------------------------------------------------ idempotency
def test_a_replay_answers_201_without_money_and_writes_nothing(env, h):
    app, c, slug = env
    hdr = {**h["pa"], "Idempotency-Key": "k-" + uuid.uuid4().hex}
    first = c.post(_url(slug), json={"prices": [_row(7), _row(8)]}, headers=hdr)
    assert first.status_code == 201
    again = c.post(_url(slug), json={"prices": [_row(9)]}, headers=hdr)  # body not compared
    assert again.status_code == 201
    body = again.get_json()["prices"]
    assert [x["public_id"] for x in body] == [x["public_id"] for x in first.get_json()["prices"]]
    for x in body:
        assert not set(MONEY_KEYS) & set(x), x           # b25d80dc
        assert x["price_class"] in (_cls(7), _cls(8))
    assert len(_ours(app)) == 2
    for x in body:
        assert len(_audit(app, slug, x["public_id"])) == 1


def test_a_key_is_scoped_to_the_caller(env, h):
    app, c, slug = env
    app.config["BILLING_GRANTOR_SUBS"] = frozenset({GRANTOR, PA, ADMIN_MGR})
    key = "shared-" + uuid.uuid4().hex
    a = c.post(_url(slug), json={"prices": [_row(10)]}, headers={**h["pa"], "Idempotency-Key": key})
    b = c.post(_url(slug), json={"prices": [_row(11)]},
               headers={**h["admin_mgr"], "Idempotency-Key": key})
    assert (a.status_code, b.status_code) == (201, 201)
    assert a.get_json()["prices"][0]["public_id"] != b.get_json()["prices"][0]["public_id"]
    assert len(_ours(app)) == 2


def test_concurrent_same_key_posts_write_exactly_once(env, h):
    app, _c, slug = env
    hdr = {**h["pa"], "Idempotency-Key": "race-" + uuid.uuid4().hex}
    n = 4
    barrier, out = threading.Barrier(n), []

    def go():
        cl = app.test_client()
        barrier.wait()
        r = cl.post(_url(slug), json={"prices": [_row(12), _row(13)]}, headers=hdr)
        out.append((r.status_code, [x["public_id"] for x in r.get_json()["prices"]]))

    ts = [threading.Thread(target=go) for _ in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert [s for s, _ in out] == [201] * n, out
    assert len({tuple(ids) for _, ids in out}) == 1, out    # every answer is the one write
    assert len(_ours(app)) == 2


# ------------------------------------------------------------------ storage contract (both adapters)
def test_storage_refuses_an_unverified_actor_and_a_missing_project(env):
    app, _c, slug = env
    with app.app_context():
        for actor in (None, "", "not-a-uuid"):
            with pytest.raises(InvalidInput):
                app.storage.create_model_prices([_row(14)], actor_sub=actor, slug=slug)
        with pytest.raises(NotFound):
            app.storage.create_model_prices([_row(14)], actor_sub=PA, slug="nope-" + uuid.uuid4().hex[:6])
        with pytest.raises(InvalidInput, match=r"prices\[1\]"):
            app.storage.create_model_prices([_row(14), {"price_class": _cls(15)}], actor_sub=PA,
                                            slug=slug)
    assert _ours(app) == []


def test_schema_mirrors_the_storage_rules():
    assert schemas._PRICE_TOKEN_KEYS == MP.TOKEN_KEYS
    assert set(schemas._PRICE_REQUEST_KEYS) == set(MP.REQUEST_KEYS)
    assert schemas._MAX_PRICE_MINOR == MP.MAX_PRICE_MINOR
    assert schemas.MODEL_PRICES_MAX_BATCH == MP.MAX_BATCH
    # META check + n rows + idempotency record (1 Put + up to 9 overflow parts) + n audit Puts fit in 100
    assert 2 * MP.MAX_BATCH + 11 <= 100


def test_open_local_mode_cannot_write_without_a_verified_actor(client, project):
    r = client.post(f"/api/v1/projects/{project}/model-prices", json={"prices": [_row(16)]})
    assert r.status_code == 422 and "actor" in r.get_json()["message"]


# ------------------------------------------------------------------ the audit cannot be erased by a project billing holder
def test_a_project_holding_price_audit_is_deleted_only_by_the_price_authority(env, h):
    """Data/reliability/security gates: the audit of a GLOBAL change must outlive a project-level billing holder."""
    app, c, slug = env
    assert c.post(_url(slug), json={"prices": [_row(17)]}, headers=h["pa"]).status_code == 201
    r = c.delete(f"/api/v1/projects/{slug}", headers=h["admin_mgr"])   # admin + billing, not the price authority
    assert r.status_code == 403 and r.get_json()["message"] == MP.PRICE_AUDIT_DELETE_MSG, r.get_json()
    r = c.delete(f"/api/v1/projects/{slug}", headers=h["grantor"])     # admin + grantor, but no billing here
    assert r.status_code == 403 and r.get_json()["message"] == AU.AUDITED_PROJECT_DELETE_MSG, r.get_json()
    assert c.get(f"/api/v1/projects/{slug}", headers=h["pa"]).status_code == 200   # kept
    (pid,) = [x.public_id for x in _ours(app)]
    assert len(_audit(app, slug, pid)) == 1
    assert c.delete(f"/api/v1/projects/{slug}", headers=h["pa"]).status_code == 204
    assert [x.public_id for x in _ours(app)] == [pid]        # the global price itself survives


def test_storage_delete_refuses_price_audit_without_the_flag(env, h):
    app, c, slug = env
    assert c.post(_url(slug), json={"prices": [_row(18)]}, headers=h["pa"]).status_code == 201
    from app.storage.errors import NotPermitted
    with app.app_context():
        with pytest.raises(NotPermitted, match="global model price"):
            app.storage.delete_project(slug, allow_audit_erasure=True)
        app.storage.delete_project(slug, allow_audit_erasure=True, allow_price_audit_erasure=True)


def test_a_project_without_price_audit_needs_no_price_flag(env, h):
    """No model_price entry: the c3cd9384 rule alone applies, so the price flag is not needed."""
    app, c, slug = env
    with app.app_context():
        app.storage.delete_project(slug, allow_audit_erasure=True)   # no price audit, no flag needed


def test_two_rows_of_one_class_and_time_in_one_batch_are_refused(env, h):
    app, c, slug = env
    r = c.post(_url(slug), json={"prices": [_row(19), _row(19, per_mtok_minor={"input": 1})]},
               headers=h["pa"])
    assert r.status_code == 422 and "duplicates prices[0]" in r.get_json()["message"]
    assert _ours(app) == []


def test_a_grantor_with_billing_who_is_not_a_global_admin_gets_403(env, h):
    """Security gate P2-2: both halves of the global gate are required."""
    app, c, slug = env
    app.config["BILLING_GRANTOR_SUBS"] = frozenset({GRANTOR, PA, MGR})   # MGR: grantor + manager, spec-writers
    r = c.post(_url(slug), json={"prices": [_row(20)]}, headers=h["mgr"])
    assert r.status_code == 403
    assert _ours(app) == []


@pytest.mark.parametrize("backend", _BACKENDS)
def test_api_keys_mode_cannot_write_prices(backend):
    app = _build(backend, enforced=False, cognito=False, api_keys=["k1"])
    try:
        c = app.test_client()
        auth = {"Authorization": "Bearer k1"}
        assert c.post("/api/v1/projects", json={"slug": "ak", "name": "A"}, headers=auth).status_code == 201
        r = c.post(_url("ak"), json={"prices": [_row(21)]}, headers=auth)
        assert r.status_code == 404 and r.get_json()["message"] == "Project 'ak' not found."
        assert _ours(app) == []
    finally:
        app._teardown()


def test_the_migration_that_last_rewrites_the_entity_check_matches_the_models():
    """Reviewer follow-up: tests build Postgres with create_all, so a migration carrying a stale copy of the
    entity-type list would pass the suite and still 500 audited writes on a migrated database. The newest
    migration (on the single head's chain) that rewrites ck_audit_log_entity_type must carry exactly
    models.AUDIT_ENTITY_TYPES."""
    import importlib.util
    from pathlib import Path
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from app.models import AUDIT_ENTITY_TYPES
    root = Path(__file__).resolve().parent.parent
    script = ScriptDirectory.from_config(Config(str(root / "alembic.ini")))
    (head,) = script.get_heads()
    for rev in script.walk_revisions("base", head):          # newest first
        src = Path(rev.path).read_text()
        if "ck_audit_log_entity_type" in src:
            # data-reviewer P3: ANY migration touching the CHECK counts, and it must declare its list as _NEW,
            # so a rewrite under another name cannot make this test check an older one instead.
            spec = importlib.util.spec_from_file_location("m_" + rev.revision, rev.path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            assert hasattr(mod, "_NEW"), f"{rev.revision} rewrites ck_audit_log_entity_type without a _NEW tuple"
            assert tuple(mod._NEW) == tuple(AUDIT_ENTITY_TYPES), rev.revision
            return
    pytest.fail("no migration rewrites ck_audit_log_entity_type")


# ------------------------------------------------------------------ mutation-gate additions (test-engineer)
def _break_second_audit(app):
    """Make the SECOND audit write of a batch fail on either backend. Postgres: the audit add raises
    (after the rows are staged); DynamoDB: that audit Put's condition can never hold, so the whole
    TransactWriteItems cancels. A one-row-at-a-time, or rows-before-audit, implementation leaves
    rows (and a key record) behind; the real all-or-nothing batch leaves nothing."""
    st, n = app.storage, {"i": 0}
    if hasattr(st, "_audit_put"):
        orig = st._audit_put

        def wrapped(*a, **k):
            act = orig(*a, **k)
            n["i"] += 1
            if n["i"] == 2:
                act["Put"]["ConditionExpression"] = "attribute_exists(PK)"
            return act
        st._audit_put = wrapped
    else:
        orig = st._audit_add

        def wrapped(*a, **k):
            n["i"] += 1
            if n["i"] == 2:
                raise RuntimeError("injected audit failure")
            return orig(*a, **k)
        st._audit_add = wrapped
    return n


def test_a_failing_audit_entry_leaves_no_rows_no_audit_and_no_key_record(env, h):
    app, c, slug = env
    key = "audfail-" + uuid.uuid4().hex
    ser = mp_bp.withhold_money(mp_bp._dump)
    n = _break_second_audit(app)
    with app.app_context():
        with pytest.raises(Exception):
            app.storage.create_model_prices([_row(30), _row(31), _row(32)], actor_sub=PA, slug=slug,
                                            idempotency_key=key, serialize=ser)
    assert n["i"] >= 2, "the injected failure never ran"
    assert _ours(app) == []
    # no key record survived either: the same key now WRITES (a stored replay would write nothing)
    del app.storage.__dict__[next(k for k in ("_audit_put", "_audit_add") if k in app.storage.__dict__)]
    r = c.post(_url(slug), json={"prices": [_row(30), _row(31)]}, headers={**h["pa"], "Idempotency-Key": key})
    assert r.status_code == 201, r.get_json()
    assert all("per_mtok_minor" in x for x in r.get_json()["prices"])     # a live write, not a replay
    assert len(_ours(app)) == 2
    for x in r.get_json()["prices"]:
        assert len(_audit(app, slug, x["public_id"])) == 1


def test_a_post_without_a_key_failing_midway_leaves_nothing(env, h):
    app, _c, slug = env
    _break_second_audit(app)
    with app.app_context():
        with pytest.raises(Exception):
            app.storage.create_model_prices([_row(33), _row(34)], actor_sub=PA, slug=slug)
    assert _ours(app) == []


def test_a_lost_idempotency_race_replays_instead_of_failing(env, h, monkeypatch):
    """Deterministic version of the same-key race: the pre-lookup misses an existing record, so the
    write itself loses on the key record and must classify that loss (not mistake it for an audit /
    META failure) and answer the stored replay."""
    app, c, slug = env
    hdr = {**h["pa"], "Idempotency-Key": "lost-" + uuid.uuid4().hex}
    first = c.post(_url(slug), json={"prices": [_row(35), _row(36)]}, headers=hdr)
    assert first.status_code == 201
    st = app.storage
    if hasattr(st, "_lookup_idem"):
        target, name = st, "_lookup_idem"
    else:
        from app.storage import postgres as pgmod
        target, name = pgmod, "lookup_idempotent"
    orig, calls = getattr(target, name), {"n": 0}

    def miss_once(*a, **k):
        calls["n"] += 1
        return None if calls["n"] == 1 else orig(*a, **k)
    monkeypatch.setattr(target, name, miss_once)
    again = c.post(_url(slug), json={"prices": [_row(37), _row(38)]}, headers=hdr)
    assert again.status_code == 201, again.get_json()
    ids = [x["public_id"] for x in again.get_json()["prices"]]
    assert ids == [x["public_id"] for x in first.get_json()["prices"]]
    assert not any(set(MONEY_KEYS) & set(x) for x in again.get_json()["prices"])
    assert len(_ours(app)) == 2


def test_a_replay_through_storage_with_the_http_serializer_withholds_money(env, h):
    """The stored key record itself (not just the HTTP answer) carries no amount or currency."""
    app, c, slug = env
    hdr = {**h["pa"], "Idempotency-Key": "stored-" + uuid.uuid4().hex}
    assert c.post(_url(slug), json={"prices": [_row(39)]}, headers=hdr).status_code == 201
    with app.app_context():
        out = app.storage.create_model_prices(
            [_row(39)], actor_sub=PA, slug=slug, idempotency_key=hdr["Idempotency-Key"],
            serialize=mp_bp.withhold_money(mp_bp._dump))
    assert out.replay_body is not None
    assert out.replay_body["prices"], out.replay_body
    keys, leaves = _walk(out.replay_body)
    # 5d24bbf7: check the money fields structurally, at any depth, not by substring over a body that
    # also carries random UUIDs (a "100" inside a public_id made the old substring check flaky).
    assert not set(MONEY_KEYS) & keys, out.replay_body
    # ... and the amount (139) and currency must not survive under some other key name either: as a
    # number of any type, inside a string, or as a key. "USD" is safe as a substring (a uuid4 is hex
    # and no fixture string holds a U or S); 139 only as a whole number, never inside a hex run.
    assert 100 + 39 not in {v for v in leaves if isinstance(v, (int, float)) and not isinstance(v, bool)}, \
        out.replay_body
    blob = json.dumps(out.replay_body, default=str)
    assert "USD" not in blob, out.replay_body
    assert not re.search(r"(?<![0-9A-Fa-f])139(?:\.0+)?(?![0-9A-Fa-f])", blob), out.replay_body


def _walk(obj, keys=None, leaves=None):
    """Every dict key and every scalar leaf anywhere in a JSON-shaped value, JSON strings decoded."""
    keys = set() if keys is None else keys
    leaves = [] if leaves is None else leaves
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(k)
            _walk(v, keys, leaves)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _walk(v, keys, leaves)
    elif isinstance(obj, str) and obj[:1] in ("{", "["):
        try:
            inner = json.loads(obj)            # money hidden in a JSON-encoded string is still money
        except ValueError:
            leaves.append(obj)
        else:
            _walk(inner, keys, leaves)
    else:
        leaves.append(obj)
    return keys, leaves


def test_delete_fence_in_storage_applies_with_audit_flag_alone(env, h):
    """allow_audit_erasure alone (a plain billing holder) must NOT erase price audit, over HTTP either."""
    app, c, slug = env
    assert c.post(_url(slug), json={"prices": [_row(41)]}, headers=h["pa"]).status_code == 201
    r = c.delete(f"/api/v1/projects/{slug}", headers=h["admin_mgr"])
    assert r.status_code == 403 and r.get_json()["message"] == MP.PRICE_AUDIT_DELETE_MSG
    with app.app_context():
        with pytest.raises(Exception, match="global model price"):
            app.storage.delete_project(slug, allow_audit_erasure=True, allow_price_audit_erasure=False)
    assert c.get(f"/api/v1/projects/{slug}", headers=h["pa"]).status_code == 200


def test_dynamodb_price_audit_landing_after_a_taken_back_marker_still_refuses(env, h, monkeypatch):
    """Reliability re-verify (7e71f6fa): a concurrent refused delete takes the marker back before this delete has
    begun, a price batch lands in that gap, and this delete re-marks. It must still refuse (the re-check runs on
    every sweep until deleting has begun) and keep the entry. Patched on THIS test's own app instance only."""
    app, c, slug = env
    if app.config.get("STORAGE_BACKEND") != "dynamodb":
        pytest.skip("the marker race is DynamoDB-only; Postgres deletes in one transaction under FOR UPDATE")
    from app.storage.errors import NotPermitted
    st = app.storage
    real, fired = st._begin_deleting, []

    def racing(slug_, pid, partial):
        if not fired:
            fired.append(1)
            st._unmark_project_deleting(slug_, partial)            # the other, refused delete's take-back
            st.create_model_prices([_row(22)], actor_sub=PA, slug=slug_)   # lands while unmarked
            return "unmarked"
        return real(slug_, pid, partial)

    monkeypatch.setattr(st, "_begin_deleting", racing)
    with app.app_context():
        with pytest.raises(NotPermitted, match="global model price"):
            st.delete_project(slug, allow_audit_erasure=True)
    assert fired == [1]
    (row,) = _ours(app)
    assert len(_audit(app, slug, row.public_id)) == 1
    assert c.get(f"/api/v1/projects/{slug}", headers=h["pa"]).status_code == 200   # kept, takes writes again


def test_the_dynamodb_price_audit_prefix_is_the_key_layers():
    from app.storage import dynamo, keys
    assert dynamo._PRICE_AUDIT_PREFIX == keys.audit_prefix() + MP.AUDIT_ENTITY + "#"


def test_dynamodb_audit_rank_backstop_refuses_even_if_the_up_front_check_misses(env, h, monkeypatch):
    """Defence in depth (test-engineer): with the up-front price-audit check blinded, the page-level
    backstop at the audit rank must still stop the delete before the entry is erased."""
    app, c, slug = env
    if app.config.get("STORAGE_BACKEND") != "dynamodb":
        pytest.skip("DynamoDB's sweep-based delete only")
    from app.storage.errors import NotPermitted
    assert c.post(_url(slug), json={"prices": [_row(23)]}, headers=h["pa"]).status_code == 201
    (row,) = _ours(app)
    monkeypatch.setattr(app.storage, "_has_price_audit_entries", lambda pk: False)
    with app.app_context():
        with pytest.raises(NotPermitted, match="global model price"):
            app.storage.delete_project(slug, allow_audit_erasure=True)
    assert len(_audit(app, slug, row.public_id)) == 1


def test_a_refused_delete_destroys_nothing_else_in_the_project(env, h):
    """The refusal must come BEFORE any child is deleted (Postgres rolls back; DynamoDB must check up front,
    not only at the audit-rank backstop, which runs after tasks/epics are already gone)."""
    app, c, slug = env
    t = c.post(f"/api/v1/projects/{slug}/tasks", json={"title": "survivor"}, headers=h["pa"])
    assert t.status_code == 201, t.get_json()
    tid = t.get_json()["public_id"]
    assert c.post(_url(slug), json={"prices": [_row(24)]}, headers=h["pa"]).status_code == 201
    r = c.delete(f"/api/v1/projects/{slug}", headers=h["admin_mgr"])
    assert r.status_code == 403 and r.get_json()["message"] == MP.PRICE_AUDIT_DELETE_MSG
    assert c.get(f"/api/v1/projects/{slug}/tasks/{tid}", headers=h["pa"]).status_code == 200
    assert len(c.get(f"/api/v1/projects/{slug}/tasks", headers=h["pa"]).get_json()) == 1
