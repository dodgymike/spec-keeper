"""Unit tests for the Cognito PreSignUp invite-burn trigger (HA-2).

The handler lives in the terraform Lambda source dir
(``infra/terraform/presignup_lambda/handler.py``) and is fully self-contained
(no ``common`` package). We drive it with an in-memory fake DynamoDB client that
evaluates the SAME conditional-write semantics the real table enforces, so the
burn (valid / already-used / expired / email-mismatch) is genuinely exercised —
not merely stubbed.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import os
import re
import time

import pytest
from botocore.exceptions import ClientError

# --- import the standalone Lambda handler by path -------------------------- #
_HANDLER_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "infra", "terraform", "presignup_lambda", "handler.py",
)
_spec = importlib.util.spec_from_file_location("presignup_handler", _HANDLER_PATH)
handler_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(handler_mod)


def _sha(v: str) -> str:
    return hashlib.sha256(v.encode("utf-8")).hexdigest()


# Obviously-fake test pepper (>= 32 chars). Not a secret.
PEPPER = "test-only-invite-pepper-not-a-secret-000"


def _h1(email: str, pepper: str = PEPPER) -> str:
    """Independent re-implementation of the ``h1:`` binding (spec, not import)."""
    norm = email.strip().lower().encode("utf-8")
    return "h1:" + hmac.new(pepper.encode("utf-8"), norm, hashlib.sha256).hexdigest()


class FakeDynamo:
    """Minimal in-memory DynamoDB client for the burn UpdateItem.

    Evaluates exactly the handler's ConditionExpression:
        attribute_exists(code_hash) AND status = :active AND expires_at > :now
        AND (attribute_not_exists(email_binding)
             OR email_binding = :eb OR email_binding = :eb_legacy)
    Items are stored in DynamoDB attribute-value form keyed by code_hash. Like
    real DynamoDB it rejects an ExpressionAttributeValues key that neither
    expression references (ValidationException), and it applies only the SET
    clauses the UpdateExpression actually names.
    """

    def __init__(self):
        self.store: dict[str, dict] = {}

    def seed(self, code_hash, status="active", expires_in=3600, email_binding=None):
        item = {
            "code_hash": {"S": code_hash},
            "status": {"S": status},
            "expires_at": {"N": str(int(time.time()) + expires_in)},
        }
        if email_binding is not None:
            item["email_binding"] = {"S": email_binding}
        self.store[code_hash] = item

    def update_item(self, *, TableName, Key, UpdateExpression, ConditionExpression,
                    ExpressionAttributeNames, ExpressionAttributeValues):
        self.last_call = {
            "UpdateExpression": UpdateExpression,
            "ConditionExpression": ConditionExpression,
            "ExpressionAttributeValues": ExpressionAttributeValues,
        }
        vals = ExpressionAttributeValues
        referenced = set(re.findall(r":\w+", UpdateExpression + " " + ConditionExpression))
        unused = set(vals) - referenced
        names_used = set(re.findall(r"#\w+", UpdateExpression + " " + ConditionExpression))
        unused |= set(ExpressionAttributeNames) - names_used
        undefined = referenced - set(vals)
        if unused or undefined:
            raise ClientError(
                {"Error": {"Code": "ValidationException",
                           "Message": f"unused {sorted(unused)} undefined {sorted(undefined)}"}},
                "UpdateItem",
            )
        code_hash = Key["code_hash"]["S"]
        item = self.store.get(code_hash)
        accepted = {vals[":eb"]["S"], vals[":eb_legacy"]["S"]}
        ok = (
            item is not None
            and item.get("status", {}).get("S") == vals[":active"]["S"]
            and int(item.get("expires_at", {}).get("N", "0")) > int(vals[":now"]["N"])
            and (
                "email_binding" not in item
                or item["email_binding"]["S"] in accepted
            )
        )
        if not ok:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException",
                           "Message": "The conditional request failed"}},
                "UpdateItem",
            )
        # Apply each `attr = :val` / `#name = :val` SET clause literally.
        names = ExpressionAttributeNames
        for lhs, rhs in re.findall(r"([#\w]+)\s*=\s*(:\w+)", UpdateExpression):
            item[names.get(lhs, lhs)] = vals[rhs]
        return {}


@pytest.fixture
def fake(monkeypatch):
    f = FakeDynamo()
    monkeypatch.setenv("INVITES_TABLE", "spec-server-invites")
    monkeypatch.setenv("INVITE_PEPPER", PEPPER)
    monkeypatch.setattr(handler_mod, "_client", f)
    return f


def _event(code, email="alice@example.com"):
    return {
        "userName": email,
        "request": {
            "userAttributes": {"email": email, "sub": "sub-123"},
            "clientMetadata": {"invite_code": code},
        },
        "response": {"autoConfirmUser": False, "autoVerifyEmail": False},
    }


def test_valid_burn_confirms_and_marks_used(fake):
    code = "good-code"
    fake.seed(_sha(code))
    out = handler_mod.handler(_event(code))
    assert out["response"]["autoConfirmUser"] is True
    assert out["response"]["autoVerifyEmail"] is True
    # The code was consumed atomically: active -> used.
    assert fake.store[_sha(code)]["status"]["S"] == "used"


def test_already_used_raises(fake):
    code = "spent-code"
    fake.seed(_sha(code), status="used")
    with pytest.raises(Exception) as exc:
        handler_mod.handler(_event(code))
    assert "invite" in str(exc.value).lower()


def test_expired_raises(fake):
    code = "old-code"
    fake.seed(_sha(code), expires_in=-10)  # already expired
    with pytest.raises(Exception):
        handler_mod.handler(_event(code))


def test_email_mismatch_raises(fake):
    code = "bound-code"
    fake.seed(_sha(code), email_binding=_sha("owner@example.com"))
    with pytest.raises(Exception):
        handler_mod.handler(_event(code, email="intruder@example.com"))
    # Bound invite survives a wrong-email attempt (not burned).
    assert fake.store[_sha(code)]["status"]["S"] == "active"


def test_email_bound_match_burns(fake):
    code = "bound-ok"
    fake.seed(_sha(code), email_binding=_sha("owner@example.com"))
    out = handler_mod.handler(_event(code, email="Owner@Example.com"))  # case-normalized
    assert out["response"]["autoConfirmUser"] is True
    assert fake.store[_sha(code)]["status"]["S"] == "used"


def test_missing_code_raises(fake):
    ev = _event("x")
    ev["request"]["clientMetadata"] = {}
    with pytest.raises(Exception):
        handler_mod.handler(ev)


def test_unknown_code_raises(fake):
    # Nothing seeded for this hash.
    with pytest.raises(Exception):
        handler_mod.handler(_event("never-issued"))


# --------------------------------------------------------------------------- #
# ACCESS-3 — peppered email binding, legacy acceptance, used_email_hash dropped
# --------------------------------------------------------------------------- #
def test_peppered_binding_match_burns(fake):
    code = "bound-h1"
    fake.seed(_sha(code), email_binding=_h1("owner@example.com"))
    out = handler_mod.handler(_event(code, email=" Owner@Example.com "))
    assert out["response"]["autoConfirmUser"] is True
    assert fake.store[_sha(code)]["status"]["S"] == "used"


def test_peppered_binding_wrong_email_rejects(fake):
    code = "bound-h1-wrong"
    fake.seed(_sha(code), email_binding=_h1("owner@example.com"))
    with pytest.raises(Exception) as exc:
        handler_mod.handler(_event(code, email="intruder@example.com"))
    assert "invalid or has expired" in str(exc.value)
    assert fake.store[_sha(code)]["status"]["S"] == "active"


def test_binding_under_a_different_pepper_rejects(fake):
    # A pepper divergence between minter and verifier is a lockout, not a bypass.
    code = "bound-other-pepper"
    fake.seed(_sha(code), email_binding=_h1("owner@example.com", pepper="x" * 40))
    with pytest.raises(Exception):
        handler_mod.handler(_event(code, email="owner@example.com"))
    assert fake.store[_sha(code)]["status"]["S"] == "active"


def test_legacy_unpeppered_binding_still_redeems(fake):
    # Rows minted BEFORE ACCESS-3 deployed carry a bare sha256 binding; they must
    # keep working until their own expires_at (no lockout on cutover).
    code = "legacy-bound"
    fake.seed(_sha(code), email_binding=_sha("owner@example.com"))
    out = handler_mod.handler(_event(code, email="Owner@Example.com"))
    assert out["response"]["autoConfirmUser"] is True
    assert fake.store[_sha(code)]["status"]["S"] == "used"


def test_legacy_binding_wrong_email_rejects(fake):
    code = "legacy-bound-wrong"
    fake.seed(_sha(code), email_binding=_sha("owner@example.com"))
    with pytest.raises(Exception):
        handler_mod.handler(_event(code, email="intruder@example.com"))
    assert fake.store[_sha(code)]["status"]["S"] == "active"


def test_expired_legacy_binding_rejects(fake):
    # The legacy path is bounded by expires_at IN the condition, not by TTL sweep.
    code = "legacy-expired"
    fake.seed(_sha(code), expires_in=-10, email_binding=_sha("owner@example.com"))
    with pytest.raises(Exception):
        handler_mod.handler(_event(code, email="owner@example.com"))


def test_binding_formats_are_disjoint():
    # The legacy clause can never match a new row: h1 values are prefixed,
    # legacy values are bare 64-hex.
    new = handler_mod._email_binding("owner@example.com", PEPPER)
    old = handler_mod._legacy_email_binding("owner@example.com")
    assert new.startswith("h1:") and len(new) == 3 + 64
    assert re.fullmatch(r"[0-9a-f]{64}", old)
    assert new != old and not old.startswith("h1:")


def test_burn_writes_no_email_hash(fake):
    code = "no-used-hash"
    fake.seed(_sha(code), email_binding=_h1("alice@example.com"))
    handler_mod.handler(_event(code))
    item = fake.store[_sha(code)]
    assert "used_email_hash" not in item
    assert "used_email_hash" not in fake.last_call["UpdateExpression"]
    assert set(item) == {"code_hash", "status", "expires_at", "email_binding", "used_at"}


@pytest.mark.parametrize("pepper", [None, "", "too-short"])
def test_missing_or_short_pepper_fails_closed(fake, monkeypatch, caplog, pepper):
    if pepper is None:
        monkeypatch.delenv("INVITE_PEPPER", raising=False)
    else:
        monkeypatch.setenv("INVITE_PEPPER", pepper)
    code = "open-code"
    fake.seed(_sha(code))  # even an OPEN invite: misconfig must be loud, not partial
    with caplog.at_level("ERROR"):
        with pytest.raises(Exception) as exc:
            handler_mod.handler(_event(code))
    # The infra-fault message, NOT the generic invite rejection.
    assert "could not be processed" in str(exc.value)
    assert fake.store[_sha(code)]["status"]["S"] == "active"  # nothing burned
    assert '"presignup_event":"pepper_missing"' in caplog.text  # alarmable line
    if pepper:
        assert pepper not in caplog.text  # the value is never logged


def test_pepper_value_never_logged_on_reject(fake, caplog):
    code = "bound-log"
    fake.seed(_sha(code), email_binding=_h1("owner@example.com"))
    with caplog.at_level("DEBUG"):
        with pytest.raises(Exception):
            handler_mod.handler(_event(code, email="intruder@example.com"))
    assert PEPPER not in caplog.text
    assert "intruder@example.com" not in caplog.text


# --------------------------------------------------------------------------- #
# Parity: the API Lambda MINTS the binding, this Lambda VERIFIES it. Two vendored
# copies — this is the only mechanical defence against a silent divergence.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("email", [
    "owner@example.com", "  Owner@Example.COM ", "a+tag@sub.example.co.uk", "",
    "ünïcødé@example.com",
])
@pytest.mark.parametrize("pepper", [PEPPER, "Z" * 48])
def test_mint_and_verify_bindings_agree(email, pepper):
    from app.blueprints import admin as admin_bp

    minted = admin_bp._email_binding(email, pepper)
    assert minted == handler_mod._email_binding(email, pepper)
    assert minted == _h1(email, pepper)


def test_mint_and_verify_constants_agree():
    from app.blueprints import admin as admin_bp

    assert admin_bp.EMAIL_BINDING_PREFIX == handler_mod.EMAIL_BINDING_PREFIX
    assert admin_bp.INVITE_PEPPER_MIN_LEN == handler_mod.INVITE_PEPPER_MIN_LEN
    assert admin_bp._norm_email(" A@B.c ") == handler_mod._norm_email(" A@B.c ")
