"""b25d80dc: an idempotency replay never carries a money-marked field.

A stored idempotency body is replayed VERBATIM (``jsonify``), not re-dumped, to
every later request with the same ``Idempotency-Key``: on ``claim-next`` and
``reservations`` that is any caller in the project, and on every route it may be
the original caller after their billing was revoked. So the body is stored with
money withheld for everyone (``app.idempotency.withhold_money``), and the
per-caller strip (``schemas.BillingGatedSchema``) keeps governing the fresh
response only.

No replayed schema carries a ``money_field`` yet (BILLING-2/3 will add some), so
each test swaps the route's schema for a gated subclass with one marked field,
``rate_cents``, at the module attribute the view reads at call time. The control
test removes the wrapper and shows the same replay DOES leak, so the guard test
cannot pass vacuously. Runs on every backend in ``TEST_BACKENDS``.
"""
from __future__ import annotations

import ast
import pathlib
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from marshmallow import fields

from app import helpers, schemas
from app.blueprints import locks as locks_bp
from app.blueprints import reservations as reservations_bp
from app.blueprints import tasks as tasks_bp
from app.blueprints import timers as timers_bp
from tests.test_membership_roles import (
    G_ADMIN, G_HUMAN, G_WRITE, GRANTOR, KID, _BACKENDS, _build, _tok,
)

MONEY_KEY = "rate_cents"
# Canonical uuid subs: the own-time (timer) guard admits nothing else.
BILLING_SUB, PLAIN_SUB = str(uuid.uuid4()), str(uuid.uuid4())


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
        # Human, staff membership WITH billing: sees money.
        "billing": _tok(rsa_key, BILLING_SUB, [G_WRITE, G_HUMAN]),
        # Human, writer membership, no billing: must never see money.
        "plain": _tok(rsa_key, PLAIN_SUB, [G_WRITE, G_HUMAN]),
    }


@pytest.fixture(params=_BACKENDS)
def money_app(request):
    a = _build(request.param)
    yield a
    a._teardown()


def _gated(base):
    """``base`` plus one marked money field, on an intact ``BillingGatedSchema``."""
    return type(f"_Money{base.__name__}", (schemas.BillingGatedSchema, base), {
        MONEY_KEY: schemas.money_field(fields.Function(lambda _o: 4200, dump_only=True)),
    })


@pytest.fixture
def money_schemas(monkeypatch):
    monkeypatch.setattr(tasks_bp, "TaskOut", _gated(schemas.TaskOut))
    monkeypatch.setattr(reservations_bp, "ReservationOut", _gated(schemas.ReservationOut))
    monkeypatch.setattr(locks_bp, "LockOut", _gated(schemas.LockOut))
    monkeypatch.setattr(timers_bp, "TimeEntryOut", _gated(schemas.TimeEntryOut))


def _setup(c, h):
    """A project where BILLING_SUB is staff WITH billing, PLAIN_SUB staff without."""
    slug = f"idm-{uuid.uuid4().hex[:8]}"
    r = c.post("/api/v1/projects", json={"slug": slug, "name": "P"}, headers=h["grantor"])
    assert r.status_code == 201, r.get_json()
    for sub, billing in ((BILLING_SUB, True), (PLAIN_SUB, False)):
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": "staff", "billing": billing},
                   headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    return slug


def _task(c, h, slug):
    r = c.post(f"/api/v1/projects/{slug}/tasks", json={"title": "t"}, headers=h["grantor"])
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


def _claim(c, hdr, slug, key, agent):
    return c.post(f"/api/v1/projects/{slug}/tasks/claim-next", json={"agent": agent},
                  headers={**hdr, "Idempotency-Key": key})


def _reserve(c, hdr, slug, key):
    return c.post(f"/api/v1/projects/{slug}/reservations", json={"namespace": "mig"},
                  headers={**hdr, "Idempotency-Key": key})


def test_money_marker_dumps_for_billing_caller_only(money_app, h, money_schemas):
    """Precondition: the swapped-in schema really carries money to a billing
    caller and strips it for the other, so the tests below are not vacuous."""
    gated = _gated(schemas.ReservationOut)
    row = {"namespace": "mig", "value": 1}
    with money_app.test_client() as c:
        slug = _setup(c, h)
    for who, sees in (("billing", True), ("plain", False)):
        with money_app.test_request_context(f"/api/v1/projects/{slug}/reservations",
                                            headers=h[who]):
            helpers.require_api_key(required="read")  # verifies the token
            assert (MONEY_KEY in gated().dump(row)) is sees
            with helpers.money_withheld():
                assert MONEY_KEY not in gated().dump(row)
            assert (MONEY_KEY in gated().dump(row)) is sees  # restored on exit


def test_claim_next_replay_to_another_caller_carries_no_money(money_app, h, money_schemas):
    with money_app.test_client() as c:
        slug = _setup(c, h)
        pubid = _task(c, h, slug)
        key = f"k-{uuid.uuid4().hex}"
        first = _claim(c, h["billing"], slug, key, "alice")
        assert first.status_code == 200, first.get_json()
        # A different caller, without billing, sends the same key: today that
        # replays the first caller's body (44ded2dc keeps that semantic).
        other = _claim(c, h["plain"], slug, key, "bob")
        assert other.status_code == 200, other.get_json()
        assert other.get_json()["public_id"] == pubid
        assert MONEY_KEY not in other.get_json()
        # The original caller's own replay is withheld too: the stored body is
        # one body for everyone. GET the task for its money fields.
        mine = _claim(c, h["billing"], slug, key, "alice")
        assert mine.get_json()["public_id"] == pubid
        assert MONEY_KEY not in mine.get_json()


def test_reservation_replay_to_another_caller_carries_no_money(money_app, h, money_schemas):
    with money_app.test_client() as c:
        slug = _setup(c, h)
        key = f"k-{uuid.uuid4().hex}"
        first = _reserve(c, h["billing"], slug, key)
        assert first.status_code == 201, first.get_json()
        for who in ("plain", "billing"):
            again = _reserve(c, h[who], slug, key)
            assert again.status_code == 201, again.get_json()
            assert again.get_json()["value"] == first.get_json()["value"]
            assert MONEY_KEY not in again.get_json()


def test_lock_and_timer_replays_carry_no_money(money_app, h, money_schemas):
    """Locks and timers are already scoped to the caller; their replay can still
    outlive the caller's billing, so it is withheld as well."""
    with money_app.test_client() as c:
        slug = _setup(c, h)
        pubid = _task(c, h, slug)
        key = f"k-{uuid.uuid4().hex}"
        url = f"/api/v1/projects/{slug}/locks"
        hdr = {**h["billing"], "Idempotency-Key": key}
        first = c.post(url, json={"resource": "deploy:x"}, headers=hdr)
        assert first.status_code == 201, first.get_json()
        again = c.post(url, json={"resource": "deploy:x"}, headers=hdr)
        assert again.status_code == 201, again.get_json()
        assert again.get_json()["fence"] == first.get_json()["fence"]
        assert MONEY_KEY not in again.get_json()

        turl = f"/api/v1/projects/{slug}/tasks/{pubid}/timer"
        tkey = {**h["billing"], "Idempotency-Key": f"t-{uuid.uuid4().hex}"}
        first = c.post(turl, json={}, headers=tkey)
        assert first.status_code == 201, first.get_json()
        again = c.post(turl, json={}, headers=tkey)
        assert again.status_code == 201, again.get_json()
        assert again.get_json()["id"] == first.get_json()["id"]
        assert MONEY_KEY not in again.get_json()


def test_control_without_the_wrapper_the_replay_leaks(money_app, h, money_schemas, monkeypatch):
    """Non-vacuity: with ``withhold_money`` removed from claim-next, the SAME
    two-caller replay hands the billing caller's money to the other caller."""
    monkeypatch.setattr(tasks_bp, "withhold_money", lambda f: f)
    with money_app.test_client() as c:
        slug = _setup(c, h)
        _task(c, h, slug)
        key = f"k-{uuid.uuid4().hex}"
        assert _claim(c, h["billing"], slug, key, "alice").status_code == 200
        leaked = _claim(c, h["plain"], slug, key, "bob").get_json()
        assert leaked[MONEY_KEY] == 4200


def test_every_stored_serializer_withholds_money():
    """Structural: every ``serialize=`` an app view hands to storage is wrapped
    in ``withhold_money``, so a new idempotency-guarded route cannot forget it.
    Only ``app/storage`` may pass the callable it was handed on
    (``serialize=serialize``); everywhere else it must be ``withhold_money(...)``.
    The storage methods take ``serialize`` keyword-only, so it cannot go
    positionally."""
    root = pathlib.Path(__file__).resolve().parent.parent / "app"
    wrapped, bad = 0, []
    for path in sorted(root.rglob("*.py")):
        in_storage = path.relative_to(root).parts[0] == "storage"
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                # ``**{"serialize": ...}`` hides the keyword from the walk below.
                if (kw.arg is None and isinstance(kw.value, ast.Dict)
                        and any(isinstance(k, ast.Constant) and k.value == "serialize"
                                for k in kw.value.keys)):
                    bad.append(f"{path.relative_to(root.parent)}:{node.lineno} (**)")
                if kw.arg != "serialize":
                    continue
                v = kw.value
                if in_storage and isinstance(v, ast.Name) and v.id == "serialize":
                    continue  # an adapter passing on the callable it was handed
                if (isinstance(v, ast.Call) and isinstance(v.func, ast.Name)
                        and v.func.id == "withhold_money"):
                    wrapped += 1
                    continue
                bad.append(f"{path.relative_to(root.parent)}:{node.lineno}")
    assert bad == [], ("Wrap every idempotency serialize= in "
                       f"app.idempotency.withhold_money (b25d80dc): {bad}")
    assert wrapped >= 4  # claim-next, reservations, locks, timers
