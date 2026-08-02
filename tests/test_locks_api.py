"""HTTP endpoint tests for the advisory resource-lease surface (LOCK-4).

These drive the Flask test client directly (unlike ``test_locks_storage.py``,
which calls ``current_app.storage.*``) and run against BOTH backends via the
parametrised ``app``/``client``/``project`` fixtures. The multi-threaded
no-collision matrix is a separate task (LOCK-5) and is deliberately NOT here.

Contract: ``AGENT_MUTEX_DEEPDIVE.md`` sections 4.1 (fail-fast, never 412), 4.3
(idempotent re-acquire), 4.5 (TTL default/clamp), 4.9 (holder derivation).
"""
from __future__ import annotations

import time

import pytest

BASE = "/api/v1/projects/demo"
LOCKS = f"{BASE}/locks"


# --------------------------------------------------------------------------- #
# Acquire
# --------------------------------------------------------------------------- #
def test_acquire_returns_201_with_the_documented_shape(client, project):
    resp = client.post(LOCKS, json={
        "resource": "deploy:prod", "holder": "agent-a", "ttl_seconds": 300,
        "note": "wave 1",
    })
    assert resp.status_code == 201
    body = resp.get_json()
    assert set(body.keys()) == {
        "resource", "holder", "fence", "acquired_at", "expires_at",
        "ttl_seconds", "state", "note", "released_at",
    }
    assert "is_new" not in body
    assert body["resource"] == "deploy:prod"
    assert body["holder"] == "agent-a"
    assert body["state"] == "active"
    assert body["ttl_seconds"] == 300
    assert body["note"] == "wave 1"
    assert body["released_at"] is None
    assert body["fence"] >= 1


def test_reacquire_by_same_holder_is_200_with_the_same_fence(client, project):
    first = client.post(LOCKS, json={"resource": "deploy:prod", "holder": "a",
                                      "ttl_seconds": 60}).get_json()
    again = client.post(LOCKS, json={"resource": "deploy:prod", "holder": "a",
                                      "ttl_seconds": 300})
    assert again.status_code == 200
    body = again.get_json()
    assert body["fence"] == first["fence"]
    assert body["expires_at"] > first["expires_at"]


def test_held_by_another_holder_is_409_lock_held_with_retry_after(client, project):
    first = client.post(LOCKS, json={"resource": "deploy:prod", "holder": "a",
                                      "ttl_seconds": 300}).get_json()
    resp = client.post(LOCKS, json={"resource": "deploy:prod", "holder": "b",
                                     "ttl_seconds": 300})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "lock_held"
    assert isinstance(body["code"], str)
    assert body["resource"] == "deploy:prod"
    assert body["holder"] == "a"
    assert body["fence"] == first["fence"]
    assert body["expires_at"] is not None
    retry_after = resp.headers.get("Retry-After")
    assert retry_after is not None
    assert int(retry_after) >= 5


def test_no_lease_conflict_ever_returns_412(client, project):
    """412 stays reserved for If-Match optimistic locking on tasks; lease
    conflicts are always 409, never 412 (AGENT_MUTEX_DEEPDIVE.md section 4.1)."""
    client.post(LOCKS, json={"resource": "r", "holder": "a", "ttl_seconds": 300})
    held = client.post(LOCKS, json={"resource": "r", "holder": "b", "ttl_seconds": 300})
    assert held.status_code != 412
    renew_bad = client.post(f"{LOCKS}/r/renew", json={"fence": 999999, "holder": "a"})
    assert renew_bad.status_code != 412
    assert held.status_code == 409
    assert renew_bad.status_code == 409


def test_acquiring_an_expired_lease_succeeds_with_a_greater_fence(client, project):
    first = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                      "ttl_seconds": 1}).get_json()
    time.sleep(1.2)
    stolen = client.post(LOCKS, json={"resource": "r", "holder": "b",
                                       "ttl_seconds": 60})
    assert stolen.status_code == 201
    body = stolen.get_json()
    assert body["holder"] == "b"
    assert body["fence"] > first["fence"]


def test_ttl_omitted_defaults_and_over_cap_is_clamped(client, project):
    default = client.post(LOCKS, json={"resource": "r1", "holder": "a"}).get_json()
    assert default["ttl_seconds"] == 900

    clamped = client.post(LOCKS, json={"resource": "r2", "holder": "a",
                                        "ttl_seconds": 99999})
    assert clamped.status_code == 201
    assert clamped.get_json()["ttl_seconds"] == 3600


# --------------------------------------------------------------------------- #
# List / get
# --------------------------------------------------------------------------- #
def test_list_defaults_to_live_only_and_include_expired_and_holder_filter(client, project):
    client.post(LOCKS, json={"resource": "r-live", "holder": "alice", "ttl_seconds": 600})
    client.post(LOCKS, json={"resource": "r-dead", "holder": "bob", "ttl_seconds": 1})
    time.sleep(1.2)

    live_only = client.get(LOCKS).get_json()
    assert [d["resource"] for d in live_only] == ["r-live"]

    everything = client.get(f"{LOCKS}?include_expired=1").get_json()
    by_resource = {d["resource"]: d["state"] for d in everything}
    assert by_resource == {"r-live": "active", "r-dead": "expired"}

    by_holder = client.get(f"{LOCKS}?holder=alice").get_json()
    assert [d["resource"] for d in by_holder] == ["r-live"]


def test_get_one_lease_and_404_for_never_leased(client, project):
    client.post(LOCKS, json={"resource": "r", "holder": "a", "ttl_seconds": 60})
    got = client.get(f"{LOCKS}/r")
    assert got.status_code == 200
    assert got.get_json()["holder"] == "a"

    missing = client.get(f"{LOCKS}/never-leased")
    assert missing.status_code == 404


# --------------------------------------------------------------------------- #
# Renew
# --------------------------------------------------------------------------- #
def test_renew_extends_expiry(client, project):
    d = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                  "ttl_seconds": 60}).get_json()
    renewed = client.post(f"{LOCKS}/r/renew", json={"fence": d["fence"], "holder": "a",
                                                      "ttl_seconds": 600})
    assert renewed.status_code == 200
    body = renewed.get_json()
    assert body["expires_at"] > d["expires_at"]
    assert body["fence"] == d["fence"]


def test_renew_409_lock_not_held_for_wrong_holder(client, project):
    d = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                  "ttl_seconds": 60}).get_json()
    resp = client.post(f"{LOCKS}/r/renew", json={"fence": d["fence"], "holder": "impostor"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lock_not_held"


def test_renew_409_lock_not_held_for_stale_fence(client, project):
    d = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                  "ttl_seconds": 60}).get_json()
    resp = client.post(f"{LOCKS}/r/renew", json={"fence": d["fence"] + 1, "holder": "a"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lock_not_held"


def test_renew_never_resurrects_an_expired_lease(client, project):
    d = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                  "ttl_seconds": 1}).get_json()
    time.sleep(1.2)
    resp = client.post(f"{LOCKS}/r/renew", json={"fence": d["fence"], "holder": "a"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lock_not_held"
    # Still expired/stealable afterwards -- renew must not have resurrected it.
    still = client.get(f"{LOCKS}/r").get_json()
    assert still["state"] == "expired"
    stolen = client.post(LOCKS, json={"resource": "r", "holder": "b", "ttl_seconds": 60})
    assert stolen.status_code == 201


# --------------------------------------------------------------------------- #
# Release
# --------------------------------------------------------------------------- #
def test_release_204_when_active_and_204_again_when_already_released(client, project):
    d = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                  "ttl_seconds": 60}).get_json()
    first = client.post(f"{LOCKS}/r/release", json={"fence": d["fence"], "holder": "a"})
    assert first.status_code == 204
    second = client.post(f"{LOCKS}/r/release", json={"fence": d["fence"], "holder": "a"})
    assert second.status_code == 204


def test_release_409_lock_not_held_by_someone_else_and_lease_survives(client, project):
    d = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                  "ttl_seconds": 60}).get_json()
    resp = client.post(f"{LOCKS}/r/release", json={"fence": d["fence"], "holder": "impostor"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lock_not_held"
    still = client.get(f"{LOCKS}/r").get_json()
    assert still["holder"] == "a"
    assert still["state"] == "active"
    assert still["fence"] == d["fence"]


# --------------------------------------------------------------------------- #
# Force-break
# --------------------------------------------------------------------------- #
def test_force_break_204_frees_the_resource_and_emits_a_lock_broken_event(client, project):
    d = client.post(LOCKS, json={"resource": "r", "holder": "wedged",
                                  "ttl_seconds": 3600}).get_json()
    resp = client.delete(f"{LOCKS}/r")
    assert resp.status_code == 204

    events = client.get(f"{BASE}/events").get_json()
    broken = [e for e in events if e["event_type"] == "lock_broken"]
    assert len(broken) == 1
    payload = broken[0]["payload"]
    assert payload["previous_holder"] == "wedged"
    assert payload["fence"] == d["fence"]

    # The old holder's renew is refused after a force-break.
    renew = client.post(f"{LOCKS}/r/renew", json={"fence": d["fence"], "holder": "wedged"})
    assert renew.status_code == 409
    assert renew.get_json()["code"] == "lock_not_held"


def test_force_break_404_when_no_lease_exists(client, project):
    resp = client.delete(f"{LOCKS}/never-leased")
    assert resp.status_code == 404


# --------------------------------------------------------------------------- #
# Resource names with slashes/colons round-trip through <path:resource>
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("resource", [
    "worktree:/tmp/a/b",
    "path:app/blueprints/tasks.py",
])
def test_slashy_resource_names_round_trip(client, project, resource):
    acquired = client.post(LOCKS, json={"resource": resource, "holder": "a",
                                         "ttl_seconds": 60})
    assert acquired.status_code == 201
    fence = acquired.get_json()["fence"]
    assert acquired.get_json()["resource"] == resource

    got = client.get(f"{LOCKS}/{resource}")
    assert got.status_code == 200
    assert got.get_json()["resource"] == resource

    renewed = client.post(f"{LOCKS}/{resource}/renew",
                          json={"fence": fence, "holder": "a", "ttl_seconds": 120})
    assert renewed.status_code == 200
    assert renewed.get_json()["resource"] == resource

    released = client.post(f"{LOCKS}/{resource}/release",
                           json={"fence": fence, "holder": "a"})
    assert released.status_code == 204


# --------------------------------------------------------------------------- #
# Holder derivation -- the security-critical part (section 4.9)
# --------------------------------------------------------------------------- #
def test_omitting_holder_with_auth_disabled_is_422(client, project):
    resp = client.post(LOCKS, json={"resource": "r", "ttl_seconds": 60})
    assert resp.status_code == 422


def test_body_holder_cannot_win_over_the_verified_identity(app, client, project, monkeypatch):
    """When Cognito auth IS configured, the body's ``holder`` must be IGNORED
    entirely -- the lease holder is derived from the verified token. Simulated
    without real Cognito: monkeypatch the verified identity + bypass the auth
    gate for this one call, set COGNITO_ISSUER (restored automatically via
    monkeypatch), and prove a body-supplied holder ("agent-bob") does not win
    over the verified one ("agent-alice")."""
    import app.blueprints.locks as locks_mod

    monkeypatch.setitem(app.config, "COGNITO_ISSUER", "https://fake-issuer.example.com")
    monkeypatch.setattr(locks_mod, "require_project_perm", lambda slug, perm: None)
    monkeypatch.setattr(
        locks_mod, "current_identity",
        lambda: {"sub": "s-1", "username": "agent-alice"},
    )

    resp = client.post(LOCKS, json={"resource": "r", "holder": "agent-bob",
                                     "ttl_seconds": 60})
    assert resp.status_code == 201
    assert resp.get_json()["holder"] == "agent-alice"


# --------------------------------------------------------------------------- #
# Idempotency-Key replay
# --------------------------------------------------------------------------- #
def test_idempotency_key_replay_returns_the_identical_body_and_status(client, project):
    hdr = {"Idempotency-Key": "lock-k1"}
    body = {"resource": "r", "holder": "a", "ttl_seconds": 300}

    first = client.post(LOCKS, json=body, headers=hdr)
    assert first.status_code == 201

    second = client.post(LOCKS, json=body, headers=hdr)
    assert second.status_code == first.status_code
    assert second.get_json() == first.get_json()


# --------------------------------------------------------------------------- #
# OpenAPI surface
# --------------------------------------------------------------------------- #
def test_lock_paths_are_documented_in_openapi(client, project):
    spec = client.get("/openapi.json").get_json()
    paths = spec["paths"]

    collection = "/api/v1/projects/{slug}/locks"
    item = "/api/v1/projects/{slug}/locks/{resource}"
    renew = "/api/v1/projects/{slug}/locks/{resource}/renew"
    release = "/api/v1/projects/{slug}/locks/{resource}/release"

    for path in (collection, item, renew, release):
        assert path in paths, f"missing {path} in openapi.json"

    acquire_responses = paths[collection]["post"]["responses"]
    assert "201" in acquire_responses
    assert "409" in acquire_responses
    # The back-off contract has to be READABLE from the spec: agents derive their
    # retry behaviour from /openapi.json, not from prose.
    assert "Retry-After" in acquire_responses["409"]["headers"]


# --------------------------------------------------------------------------- #
# Resource-name validation (reviewer findings on LOCK-4)
#
# Four of the six routes carry `resource` as a <path:resource> URL segment, so a
# name that does not survive URL parsing would let a caller acquire a lease it can
# then never renew or release. These names are rejected at the door instead.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("bad,why", [
    ("/abs/path", "leading slash -> werkzeug 308-redirects to a DIFFERENT key"),
    ("a b", "whitespace is ambiguous in a URL"),
    ("a?b", "'?' starts a query string and truncates the name"),
    ("a#b", "'#' starts a fragment and truncates the name"),
    ("a\x00b", "NUL: psycopg error (500) on PG, stored happily on DynamoDB"),
    ("é" * 600, "500 chars but >1019 UTF-8 bytes: breaches the DynamoDB "
                     "sort-key limit (503) while PG accepts it"),
])
def test_unaddressable_resource_names_are_rejected(client, project, bad, why):
    resp = client.post(LOCKS, json={"resource": bad, "holder": "a"})
    assert resp.status_code == 422, why


@pytest.mark.parametrize("good", [
    "deploy:prod",
    "worktree:/tmp/a/b",
    "path:app/blueprints/tasks.py",
    "a/renew",  # a resource that LOOKS like the renew sub-route still works
])
def test_legitimate_resource_names_are_accepted(client, project, good):
    assert client.post(LOCKS, json={"resource": good, "holder": "a"}).status_code == 201


def test_path_segment_is_validated_on_the_other_routes_too(client, project):
    """The body is not the only entry point for a resource name.

    Validating only ``LockAcquireIn`` would leave GET/renew/release/force-break
    passing unbounded, unvalidated text to the adapters — where an over-long name
    is a DynamoDB 503 but merely a no-match row on Postgres."""
    assert client.get(f"{LOCKS}/a b").status_code == 422
    assert client.post(f"{LOCKS}/a b/renew",
                       json={"fence": 1, "holder": "a"}).status_code == 422
    assert client.post(f"{LOCKS}/a b/release",
                       json={"fence": 1, "holder": "a"}).status_code == 422


def test_absurd_fence_is_422_not_a_500(client, project):
    """A 40-digit fence exceeds DynamoDB's 38 digits of numeric precision and
    would raise inside boto3's serializer — caught by neither ClientError nor
    BotoCoreError — giving a 500 there and a 409 on Postgres. Bounded instead."""
    client.post(LOCKS, json={"resource": "r", "holder": "a"})
    resp = client.post(f"{LOCKS}/r/renew", json={"fence": 10 ** 40, "holder": "a"})
    assert resp.status_code == 422


def test_oversize_note_is_rejected_rather_than_split_by_backend(client, project):
    """An unbounded note is a 201 on Postgres ``Text`` and a 503 past DynamoDB's
    400 KB item limit — a parity divergence created by a missing validator."""
    resp = client.post(LOCKS, json={"resource": "r", "holder": "a",
                                     "note": "z" * 20000})
    assert resp.status_code == 422


# --------------------------------------------------------------------------- #
# Retry-After is attached to lock_held ONLY
# --------------------------------------------------------------------------- #
def test_retry_after_is_absent_on_lock_not_held(client, project):
    """``lock_held`` is retryable — wait for the lease to expire. ``lock_not_held``
    is NOT: the caller is not the holder, so it must stop touching the resource,
    and a Retry-After would invite a loop that can never succeed."""
    client.post(LOCKS, json={"resource": "r", "holder": "a", "ttl_seconds": 300})

    held = client.post(LOCKS, json={"resource": "r", "holder": "b"})
    assert held.status_code == 409
    assert held.get_json()["code"] == "lock_held"
    assert int(held.headers["Retry-After"]) >= 5

    not_held = client.post(f"{LOCKS}/r/renew", json={"fence": 999, "holder": "b"})
    assert not_held.status_code == 409
    assert not_held.get_json()["code"] == "lock_not_held"
    assert "Retry-After" not in not_held.headers
    # ...and it carries no holder/expiry/fence disclosure, unlike lock_held.
    assert set(not_held.get_json()) == {"code", "status", "message", "resource"}


# --------------------------------------------------------------------------- #
# Idempotency-Key must not break mutual exclusion
# --------------------------------------------------------------------------- #
def test_one_idempotency_key_reused_for_two_resources_acquires_both(client, project):
    """THE replay trap for a mutex (security P1 on LOCK-4).

    The stored replay is keyed on (project, endpoint, key). If the key were not
    also bound to the resource, an agent reusing one Idempotency-Key across two
    resources would get the FIRST lease's 201 replayed and walk away believing it
    held a lease on the second resource that it never acquired — exactly the
    failure this primitive exists to prevent."""
    hdr = {"Idempotency-Key": "one-key"}

    first = client.post(LOCKS, json={"resource": "res-1", "holder": "a"}, headers=hdr)
    second = client.post(LOCKS, json={"resource": "res-2", "holder": "a"}, headers=hdr)

    assert first.status_code == 201 and second.status_code == 201
    assert first.get_json()["resource"] == "res-1"
    assert second.get_json()["resource"] == "res-2"
    assert second.get_json()["fence"] != first.get_json()["fence"]
    # Both really exist (a replay would have created only one).
    assert {lock["resource"] for lock in client.get(LOCKS).get_json()} == {"res-1", "res-2"}


def test_a_second_holder_reusing_a_key_is_not_handed_a_foreign_lease(client, project):
    """Binding the key to the holder too: agent B reusing A's key must lose the
    race normally (409 lock_held), never be replayed A's 201 with A's fence."""
    hdr = {"Idempotency-Key": "shared-key"}
    client.post(LOCKS, json={"resource": "r", "holder": "a", "ttl_seconds": 300},
                headers=hdr)

    resp = client.post(LOCKS, json={"resource": "r", "holder": "b", "ttl_seconds": 300},
                       headers=hdr)
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lock_held"
    assert resp.get_json()["holder"] == "a"


def test_an_over_long_idempotency_key_is_refused_before_any_lease_is_taken(client, project):
    """An unstorable key must be rejected UP FRONT, identically on both backends.

    Left unchecked the two DIVERGE: on DynamoDB a key over 941 bytes blows the
    1024-byte sort-key cap on ``IDEM#<endpoint>#<key>`` and 503s at the replay
    lookup (fail-closed, before the lock write), while on Postgres the same
    request sails past the ``sa.Text`` lookup and GRANTS THE LEASE, only failing
    later against the ``uq_idempotency`` btree limit (~2704 bytes). Between those
    thresholds one backend refuses and the other succeeds -- a parity split. A
    422 up front makes both behave the same."""
    from app.blueprints.locks import MAX_IDEMPOTENCY_KEY_BYTES

    resp = client.post(
        LOCKS, json={"resource": "r", "holder": "a"},
        headers={"Idempotency-Key": "k" * (MAX_IDEMPOTENCY_KEY_BYTES + 1)},
    )
    assert resp.status_code == 422
    # ...and critically, NO lease was taken.
    assert client.get(LOCKS).get_json() == []

    # The boundary value itself is still accepted.
    ok = client.post(
        LOCKS, json={"resource": "r", "holder": "a"},
        headers={"Idempotency-Key": "k" * MAX_IDEMPOTENCY_KEY_BYTES},
    )
    assert ok.status_code == 201
