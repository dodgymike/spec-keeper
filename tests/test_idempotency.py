"""Idempotency-Key support (HARDEN-3): retries replay, they don't re-execute."""
from __future__ import annotations

from app.idempotency import MAX_IDEMPOTENCY_KEY_BYTES

BASE = "/api/v1/projects/demo"

#: The exact 422 body ``idempotency_key_from_request`` aborts with — pinned so a
#: regression that changes the message/code is caught, not just the status.
_LENGTH_BOUND_ERROR_BODY = {
    "code": 422,
    "status": "Unprocessable Entity",
    "message": f"Idempotency-Key must be at most {MAX_IDEMPOTENCY_KEY_BYTES} bytes.",
}


def test_reserve_idempotent(client, project):
    """A repeated POST with the same Idempotency-Key returns the original value
    instead of allocating a new number; omitting the header still increments."""
    hdr = {"Idempotency-Key": "k1"}
    body = {"namespace": "migration"}

    first = client.post(f"{BASE}/reservations", json=body, headers=hdr)
    assert first.status_code == 201
    assert first.get_json()["value"] == 1

    # Same key + body: replayed, NOT a new reservation.
    second = client.post(f"{BASE}/reservations", json=body, headers=hdr)
    assert second.get_json()["value"] == 1

    # No header: the normal path still increments.
    third = client.post(f"{BASE}/reservations", json=body)
    assert third.get_json()["value"] == 2


def test_claim_idempotent(client, project):
    """Retrying claim-next with the same key returns the SAME task and does not
    consume a second one; a keyless claim then gets the other task."""
    tasks = f"{BASE}/tasks"
    client.post(tasks, json={"title": "a1", "key": "A-1", "position": 0})
    client.post(tasks, json={"title": "a2", "key": "A-2", "position": 1})

    hdr = {"Idempotency-Key": "c1"}
    first = client.post(f"{tasks}/claim-next", json={"agent": "alice"}, headers=hdr)
    assert first.status_code == 200
    first_key = first.get_json()["key"]

    # Same key: replays the SAME task, does not consume a second.
    second = client.post(f"{tasks}/claim-next", json={"agent": "alice"}, headers=hdr)
    assert second.get_json()["key"] == first_key

    # A keyless claim by another agent gets the OTHER task — proving the
    # idempotent retries only consumed one.
    third = client.post(f"{tasks}/claim-next", json={"agent": "bob"})
    assert third.status_code == 200
    assert third.get_json()["key"] != first_key
    assert {first_key, third.get_json()["key"]} == {"A-1", "A-2"}


# --------------------------------------------------------------------------- #
# Central length bound (task 74ce0f4d): ``idempotency_key_from_request`` in
# ``app/idempotency.py`` rejects an over-long ``Idempotency-Key`` with a 422
# BEFORE the key ever reaches storage, on every guarded route. Left unchecked,
# the two backends diverge at different byte thresholds (see that function's
# docstring for the measured numbers on ``claim-next``/``reservations``): on
# Postgres an over-long key sails past the ``sa.Text`` column and actually
# PERFORMS the claim/reservation, only 500ing later against the
# ``uq_idempotency`` btree limit (~2704 bytes, and compressible), while on
# DynamoDB it 503s against the 1024-byte sort-key cap on
# ``IDEM#<endpoint>#<key>`` -- at a DIFFERENT threshold per endpoint, because
# the endpoint label is baked into that same key. A 422 up front, from ONE
# constant, makes both backends behave identically and fail closed: nothing is
# claimed or reserved. These tests import the constant from ``app.idempotency``
# (not from ``app.blueprints.locks``, which now only re-exports it) so a
# regression that moves the check back out of the shared module is caught.
# --------------------------------------------------------------------------- #


def test_claim_next_length_bound_rejects_over_long_key_and_claims_nothing(client, project):
    """A 256-byte ``Idempotency-Key`` on claim-next is refused with the shared
    422 body, on whichever backend ``client``/``project`` are parametrised to,
    and — critically — fails CLOSED: no task is consumed by the rejected call,
    so the same task is still claimable afterwards."""
    tasks = f"{BASE}/tasks"
    client.post(tasks, json={"title": "only task", "key": "B-1", "position": 0})

    over_long = "k" * (MAX_IDEMPOTENCY_KEY_BYTES + 1)
    resp = client.post(
        f"{tasks}/claim-next", json={"agent": "alice"},
        headers={"Idempotency-Key": over_long},
    )
    assert resp.status_code == 422
    assert resp.get_json() == _LENGTH_BOUND_ERROR_BODY

    # Fail-closed: nothing was claimed by the rejected request, so the task is
    # still there for a normal (unguarded) claim to pick up.
    follow_up = client.post(f"{tasks}/claim-next", json={"agent": "bob"})
    assert follow_up.status_code == 200
    assert follow_up.get_json()["key"] == "B-1"


def test_reservations_length_bound_rejects_over_long_key_and_burns_no_number(client, project):
    """Same bound, same body, on ``POST /reservations`` — and the counter must
    NOT have advanced: a follow-up reservation in the same namespace still
    gets value 1, proving the rejected call performed no upsert."""
    over_long = "k" * (MAX_IDEMPOTENCY_KEY_BYTES + 1)
    resp = client.post(
        f"{BASE}/reservations", json={"namespace": "migration"},
        headers={"Idempotency-Key": over_long},
    )
    assert resp.status_code == 422
    assert resp.get_json() == _LENGTH_BOUND_ERROR_BODY

    # Fail-closed: the counter did not advance.
    follow_up = client.post(f"{BASE}/reservations", json={"namespace": "migration"})
    assert follow_up.status_code == 201
    assert follow_up.get_json()["value"] == 1


def test_claim_next_length_bound_accepts_the_boundary_value(client, project):
    """Off-by-one guard: exactly ``MAX_IDEMPOTENCY_KEY_BYTES`` bytes (255) is
    still ACCEPTED on claim-next — the bound must be `>`, not `>=`."""
    tasks = f"{BASE}/tasks"
    client.post(tasks, json={"title": "t", "key": "C-1", "position": 0})

    boundary = "k" * MAX_IDEMPOTENCY_KEY_BYTES
    resp = client.post(
        f"{tasks}/claim-next", json={"agent": "alice"},
        headers={"Idempotency-Key": boundary},
    )
    assert resp.status_code == 200
    assert resp.get_json()["key"] == "C-1"


def test_reservations_length_bound_accepts_the_boundary_value(client, project):
    """Off-by-one guard: exactly 255 bytes is still ACCEPTED on reservations."""
    boundary = "k" * MAX_IDEMPOTENCY_KEY_BYTES
    resp = client.post(
        f"{BASE}/reservations", json={"namespace": "migration"},
        headers={"Idempotency-Key": boundary},
    )
    assert resp.status_code == 201
    assert resp.get_json()["value"] == 1


def test_length_bound_is_measured_in_bytes_not_characters(client, project):
    """A multi-byte key must be measured in UTF-8 BYTES, not characters.

    128 characters of the 4-byte emoji U+1F600 is 512 bytes and is refused,
    while a short multi-byte key well under the cap is accepted — so the check
    cannot be ``len(key)`` (character count), which would wave the 512-byte key
    through as "128".

    Scope note, so this asserts no more than it proves: the test client injects
    an already-decoded ``str`` into the WSGI environ, whereas a real request
    arrives as bytes that PEP 3333 has latin-1-decode into one char per WIRE
    byte — so on the wire those emoji reach the check as 512 chars measuring
    ~1024 bytes, still refused, but not by this exact arithmetic. What this
    pins is the FUNCTION's semantics on an already-decoded string. The
    ``\\u00ff`` case below is the wire-reachable one: latin-1-representable, so
    the test client and a real socket agree on it."""
    emoji_key = "\U0001F600" * 128
    assert len(emoji_key) == 128
    assert len(emoji_key.encode("utf-8")) == 512

    resp = client.post(
        f"{BASE}/reservations", json={"namespace": "migration"},
        headers={"Idempotency-Key": emoji_key},
    )
    assert resp.status_code == 422
    assert resp.get_json() == _LENGTH_BOUND_ERROR_BODY
    # Fail-closed here too.
    follow_up = client.post(f"{BASE}/reservations", json={"namespace": "migration"})
    assert follow_up.get_json()["value"] == 1

    # A short multi-byte key (well under the cap) is accepted normally.
    short_multibyte_key = "\U0001F600" * 10  # 40 bytes
    assert len(short_multibyte_key.encode("utf-8")) < MAX_IDEMPOTENCY_KEY_BYTES
    ok = client.post(
        f"{BASE}/reservations", json={"namespace": "other"},
        headers={"Idempotency-Key": short_multibyte_key},
    )
    assert ok.status_code == 201
    assert ok.get_json()["value"] == 1
