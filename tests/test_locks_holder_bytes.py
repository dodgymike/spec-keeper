"""Byte-length bound on the resource-lease ``holder`` (mirrors
``_lock_resource_byte_length`` for ``resource``).

``LOCK_HOLDER_MAX_LEN`` (200) counts CHARACTERS; a multi-byte holder can
therefore be up to 800 UTF-8 bytes, unless also byte-bounded. ``holder`` is a
plain non-key attribute on both backends -- there is no DynamoDB sort-key (or
Postgres index-entry) limit forcing a byte cap the way there is for
``resource`` (``LOCK_RESOURCE_MAX_BYTES``). ``LOCK_HOLDER_MAX_BYTES`` (512) is
instead a POLICY bound / defence-in-depth, fixed at 4x Cognito's 128-character
username maximum so no valid Cognito principal can ever trip it -- in
practice it can only reject a body-supplied holder (dev-only / shared-API-key
mode).

This file proves ``LOCK_HOLDER_MAX_BYTES`` fires on the body field
(acquire/renew/release) AND on the server-derived verified-identity path
(``_holder_for_mutation``, both verbs, not just acquire), that the verified
path's 422 never forwards to the storage adapter and uses different wording
from the body path, that force-break deliberately bypasses the bound as its
documented escape hatch for a pre-existing over-bound stored holder, and that
there is no regression for ordinary ASCII holders. Runs against BOTH backends
via the parametrised ``app``/``client``/``project`` fixtures (``CLAUDE.md``
"Backend parity") -- validation happens before any adapter call, but the
parametrisation is kept per the house style rather than opted out of.
"""
from __future__ import annotations

import pytest
from marshmallow import ValidationError

from app.schemas import (
    LOCK_HOLDER_MAX_BYTES,
    _lock_holder_byte_length,
    validate_lock_holder,
)

BASE = "/api/v1/projects/demo"
LOCKS = f"{BASE}/locks"

# 172 chars / 512 bytes -- exactly at the byte boundary, and well under the
# 200-char cap. Must PASS.
HOLDER_AT_BOUNDARY = "漢" * 170 + "ab"
assert len(HOLDER_AT_BOUNDARY) == 172
assert len(HOLDER_AT_BOUNDARY.encode("utf-8")) == 512

# 173 chars / 513 bytes -- one byte over the boundary above, same construction
# plus one more ASCII byte. Must FAIL. Kept as an exact off-by-one so the
# vector cannot silently drift out from under the assertion.
HOLDER_ONE_BYTE_OVER_BOUNDARY = "漢" * 170 + "abc"
assert len(HOLDER_ONE_BYTE_OVER_BOUNDARY) == 173
assert len(HOLDER_ONE_BYTE_OVER_BOUNDARY.encode("utf-8")) == 513

# 180 chars / 540 bytes -- over the byte budget despite far fewer than 200
# chars, so LOCK_HOLDER_MAX_LEN (a character-count validator) alone would
# never catch it: proves it is the BYTE validator firing. Must FAIL.
HOLDER_OVER_BUDGET_UNDER_CHAR_CAP = "漢" * 180
assert len(HOLDER_OVER_BUDGET_UNDER_CHAR_CAP) <= 200
assert len(HOLDER_OVER_BUDGET_UNDER_CHAR_CAP.encode("utf-8")) > LOCK_HOLDER_MAX_BYTES

def test_holder_byte_cap_is_a_512_byte_policy_bound_four_x_cognito_username_max():
    """512 is a literal POLICY choice (4x Cognito's 128-char username max),
    not derived from ``LOCK_RESOURCE_MAX_BYTES`` (1019) -- ``resource`` and
    ``holder`` are bounded for unrelated reasons (a real DynamoDB sort-key
    split vs. defence-in-depth on a non-key attribute), so this test must not
    assert any relationship between the two constants."""
    assert LOCK_HOLDER_MAX_BYTES == 512


# --------------------------------------------------------------------------- #
# Direct unit coverage of the validator
# --------------------------------------------------------------------------- #
def test_lock_holder_byte_length_validator_message():
    with pytest.raises(ValidationError) as exc:
        _lock_holder_byte_length(HOLDER_ONE_BYTE_OVER_BOUNDARY)
    assert exc.value.messages == [
        "Holder must be at most 512 bytes when UTF-8 encoded."
    ]


def test_lock_holder_byte_length_validator_accepts_the_boundary():
    assert _lock_holder_byte_length(HOLDER_AT_BOUNDARY) is None


def test_lock_holder_byte_length_validator_rejects_the_exact_off_by_one():
    with pytest.raises(ValidationError):
        _lock_holder_byte_length(HOLDER_ONE_BYTE_OVER_BOUNDARY)


def test_validate_lock_holder_rejects_over_budget_multibyte_holder():
    """Proves the BYTE validator, not ``LOCK_HOLDER_MAX_LEN`` (a character
    count), is what fires: the vector is under the 200-char cap but over the
    512-byte one."""
    with pytest.raises(ValidationError):
        validate_lock_holder(HOLDER_OVER_BUDGET_UNDER_CHAR_CAP)


def test_validate_lock_holder_accepts_boundary_and_ascii():
    assert validate_lock_holder(HOLDER_AT_BOUNDARY) == HOLDER_AT_BOUNDARY
    assert validate_lock_holder("h" * 200) == "h" * 200


# --------------------------------------------------------------------------- #
# HTTP body field: acquire
# --------------------------------------------------------------------------- #
def test_acquire_rejects_a_holder_over_the_byte_budget(client, project):
    resp = client.post(LOCKS, json={"resource": "r",
                                     "holder": HOLDER_OVER_BUDGET_UNDER_CHAR_CAP,
                                     "ttl_seconds": 60})
    assert resp.status_code == 422


def test_acquire_rejects_a_holder_exactly_one_byte_over_the_boundary(client, project):
    resp = client.post(LOCKS, json={"resource": "r",
                                     "holder": HOLDER_ONE_BYTE_OVER_BOUNDARY,
                                     "ttl_seconds": 60})
    assert resp.status_code == 422


def test_acquire_accepts_a_holder_at_the_byte_boundary(client, project):
    resp = client.post(LOCKS, json={"resource": "r", "holder": HOLDER_AT_BOUNDARY,
                                     "ttl_seconds": 60})
    assert resp.status_code == 201
    assert resp.get_json()["holder"] == HOLDER_AT_BOUNDARY


def test_acquire_accepts_the_existing_200_char_ascii_holder_no_regression(client, project):
    """The exact holder used elsewhere in the suite
    (``tests/test_locks_storage.py`` -- ``"h" * LOCK_HOLDER_MAX_LEN``) must
    still succeed: 200 ASCII chars is 200 bytes, well under the 512-byte
    cap."""
    holder = "h" * 200
    resp = client.post(LOCKS, json={"resource": "r", "holder": holder,
                                     "ttl_seconds": 60})
    assert resp.status_code == 201
    assert resp.get_json()["holder"] == holder


# --------------------------------------------------------------------------- #
# HTTP body field: renew / release
# --------------------------------------------------------------------------- #
def test_renew_rejects_a_holder_over_the_byte_budget(client, project):
    acquired = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                        "ttl_seconds": 60}).get_json()
    resp = client.post(f"{LOCKS}/r/renew",
                       json={"fence": acquired["fence"],
                             "holder": HOLDER_OVER_BUDGET_UNDER_CHAR_CAP,
                             "ttl_seconds": 120})
    assert resp.status_code == 422


def test_release_rejects_a_holder_over_the_byte_budget(client, project):
    acquired = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                        "ttl_seconds": 60}).get_json()
    resp = client.post(f"{LOCKS}/r/release",
                       json={"fence": acquired["fence"],
                             "holder": HOLDER_OVER_BUDGET_UNDER_CHAR_CAP})
    assert resp.status_code == 422


# --------------------------------------------------------------------------- #
# Server-derived identity path -- _holder_for_mutation's verified branch.
#
# Simulated the same way test_locks_api.py::
# test_body_holder_cannot_win_over_the_verified_identity does: monkeypatch
# ``current_identity`` on the blueprint module, bypass the auth gate for this
# one call, and set COGNITO_ISSUER so the verified branch is live.
#
# The verified branch never looks at the request body at all (see
# ``_holder_for_mutation``), so the JSON bodies below omit ``holder``
# entirely -- proving the rejected value really came from the monkeypatched
# identity, not a body fallback.
# --------------------------------------------------------------------------- #
def _patch_verified_identity(app, monkeypatch, username):
    import app.blueprints.locks as locks_mod

    monkeypatch.setitem(app.config, "COGNITO_ISSUER", "https://fake-issuer.example.com")
    monkeypatch.setattr(locks_mod, "require_project_perm", lambda slug, perm: None)
    monkeypatch.setattr(
        locks_mod, "current_identity",
        lambda: {"sub": "s-1", "username": username},
    )


def test_verified_identity_over_the_byte_budget_is_422_not_forwarded(app, client, project,
                                                                       monkeypatch):
    _patch_verified_identity(app, monkeypatch, HOLDER_OVER_BUDGET_UNDER_CHAR_CAP)

    resp = client.post(LOCKS, json={"resource": "r", "ttl_seconds": 60})
    assert resp.status_code == 422
    body = resp.get_json()
    assert body["message"].startswith(
        "Verified caller identity is not a usable lease holder: "
    )
    # Distinguishes this from the body-path 422 (``"Invalid holder: ..."``,
    # exercised by test_acquire_rejects_a_holder_over_the_byte_budget above).
    assert "Invalid holder:" not in body["message"]

    # The rejected acquire must never have reached the adapter: no lease
    # exists for the resource afterwards.
    assert client.get(LOCKS).get_json() == []


def test_verified_identity_at_the_byte_boundary_is_accepted(app, client, project, monkeypatch):
    _patch_verified_identity(app, monkeypatch, HOLDER_AT_BOUNDARY)

    resp = client.post(LOCKS, json={"resource": "r", "ttl_seconds": 60})
    assert resp.status_code == 201
    assert resp.get_json()["holder"] == HOLDER_AT_BOUNDARY


def test_verified_identity_over_budget_on_renew_is_422_not_forwarded(app, client, project,
                                                                       monkeypatch):
    """Only acquire was covered before; renew and release go through
    ``_holder_for_mutation`` too and must reject the same way. Acquire a
    legitimate lease first (body path, auth still disabled for that one
    call), THEN switch on the verified identity with an over-budget username
    for the renew itself."""
    acquired = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                        "ttl_seconds": 60}).get_json()

    _patch_verified_identity(app, monkeypatch, HOLDER_OVER_BUDGET_UNDER_CHAR_CAP)
    resp = client.post(f"{LOCKS}/r/renew", json={"fence": acquired["fence"],
                                                  "ttl_seconds": 120})
    assert resp.status_code == 422
    assert resp.get_json()["message"].startswith(
        "Verified caller identity is not a usable lease holder: "
    )

    # The renew must never have reached the adapter: the original lease is
    # untouched (still held by "a", same fence, same original TTL window --
    # i.e. no expires_at bump from the rejected renew's ttl_seconds=120).
    still = client.get(f"{LOCKS}/r").get_json()
    assert still["holder"] == "a"
    assert still["fence"] == acquired["fence"]
    assert still["expires_at"] == acquired["expires_at"]


def test_verified_identity_over_budget_on_release_is_422_not_forwarded(app, client, project,
                                                                         monkeypatch):
    acquired = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                        "ttl_seconds": 60}).get_json()

    _patch_verified_identity(app, monkeypatch, HOLDER_OVER_BUDGET_UNDER_CHAR_CAP)
    resp = client.post(f"{LOCKS}/r/release", json={"fence": acquired["fence"]})
    assert resp.status_code == 422
    assert resp.get_json()["message"].startswith(
        "Verified caller identity is not a usable lease holder: "
    )

    # The release must never have reached the adapter: the lease is still
    # live and held by the original holder.
    still = client.get(f"{LOCKS}/r").get_json()
    assert still["holder"] == "a"
    assert still["state"] == "active"


# --------------------------------------------------------------------------- #
# Force-break escape hatch: a lease whose STORED holder is over the CURRENT
# byte bound (e.g. acquired before the bound existed, or under a
# since-lowered cap) must still be force-breakable, and the resource must be
# re-acquirable afterwards. ``LockItem.delete`` deliberately reads
# ``_verified_holder()``/``"local-admin"`` for ``broken_by`` and never routes
# the LEASE'S OWN stored holder through ``validate_lock_holder`` -- so this
# writes the over-budget holder straight through the storage port (bypassing
# the blueprint's schema validation entirely, exactly as a pre-existing
# legacy row would have gotten there), then proves DELETE still works.
# --------------------------------------------------------------------------- #
def test_force_break_recovers_a_lease_whose_stored_holder_is_over_the_current_bound(
    app, client, project,
):
    over_bound_holder = "h" * (LOCK_HOLDER_MAX_BYTES + 100)
    assert len(over_bound_holder.encode("utf-8")) > LOCK_HOLDER_MAX_BYTES

    with app.app_context():
        app.storage.acquire_lock(
            "demo", "escape-hatch-r", holder=over_bound_holder, ttl_seconds=3600,
        )

    # The over-budget holder really did land in storage, unvalidated.
    stored = client.get(f"{LOCKS}/escape-hatch-r").get_json()
    assert stored["holder"] == over_bound_holder

    resp = client.delete(f"{LOCKS}/escape-hatch-r")
    assert resp.status_code == 204

    reacquired = client.post(LOCKS, json={"resource": "escape-hatch-r", "holder": "b",
                                          "ttl_seconds": 60})
    assert reacquired.status_code == 201
    assert reacquired.get_json()["holder"] == "b"
