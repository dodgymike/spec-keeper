"""Cross-backend concurrency/parity suite for advisory resource leases (LOCK-5,
SLS-8 enforcement -- the merge gate for epic ``LOCK``).

Driven THROUGH THE HTTP API ONLY (unlike ``tests/test_locks_storage.py``, which
calls ``current_app.storage.*`` directly, and ``tests/test_locks_api.py``, whose
multi-threaded matrix this task supersedes), so the parametrised ``app`` fixture
(``tests/conftest.py``) runs every case against BOTH the Postgres and the
DynamoDB adapters -- exactly the pattern ``tests/test_parity.py`` uses for
``claim-next`` and reservations.

Contract: ``AGENT_MUTEX_DEEPDIVE.md`` section 4.8's numbered list of eight
required cases, plus a ``postgres_only`` pure-ORM concurrency proof mirroring
``tests/test_claim.py``.

Proof command:
``TEST_BACKENDS=postgres,dynamodb DYNAMODB_ENDPOINT_URL=<url> pytest -q tests/test_locks_parity.py``
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

import pytest
import sqlalchemy as sa

from app.extensions import db
from app.models import Project, ResourceLock
from app.storage.errors import LockHeld

BASE = "/api/v1/projects/demo"
LOCKS = f"{BASE}/locks"


def _parse_dt(value: str) -> datetime:
    """Parse a LockOut ISO-8601 timestamp, tolerating a trailing 'Z' (which
    ``datetime.fromisoformat`` only accepts unmodified on Python >= 3.11)."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# --------------------------------------------------------------------------- #
# 1. Single winner across N racing threads -- THE headline guarantee.
# --------------------------------------------------------------------------- #
def test_single_winner_acquire_across_threads(app, client, project):
    """N=8 threads race to acquire the SAME resource, through the HTTP API.

    A ``threading.Barrier`` forces genuine overlap: every thread blocks at
    ``start.wait()`` until all N have reached it, so all N ``POST`` calls are
    released in the same instant rather than trickling in one at a time (which
    would let a non-atomic read-then-write implementation pass vacuously). Each
    thread also opens its OWN ``app.test_client()`` (a shared client is not
    thread-safe), so the race is real HTTP-request concurrency, not just
    concurrent Python calls into one shared object.

    Exactly one 201 survives; the other seven get 409 ``lock_held``, and their
    bodies all name the SAME holder and fence as the winner -- the assertion a
    racy "check-then-insert" implementation would fail (it would let more than
    one thread observe "free" and win, or report inconsistent holders)."""
    n = 8
    resource = "race-resource"
    start = threading.Barrier(n)
    results: list[tuple[int, dict]] = []
    guard = threading.Lock()

    def worker(idx):
        c = app.test_client()
        start.wait(timeout=10)  # release all N requests at once
        resp = c.post(LOCKS, json={"resource": resource, "holder": f"agent-{idx}",
                                    "ttl_seconds": 600})
        with guard:
            results.append((resp.status_code, resp.get_json()))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == n
    statuses = sorted(status for status, _ in results)
    assert statuses == [201] + [409] * (n - 1), statuses

    winners = [body for status, body in results if status == 201]
    losers = [body for status, body in results if status == 409]
    assert len(winners) == 1, winners
    winner = winners[0]
    assert winner["resource"] == resource

    # Every loser's 409 body names the SAME holder + fence as the one winner.
    assert {loser["holder"] for loser in losers} == {winner["holder"]}
    assert {loser["fence"] for loser in losers} == {winner["fence"]}
    assert all(loser["code"] == "lock_held" for loser in losers)

    # The server agrees with itself afterwards: exactly the winner holds it.
    held = client.get(f"{LOCKS}/{resource}").get_json()
    assert held["holder"] == winner["holder"]
    assert held["fence"] == winner["fence"]


# --------------------------------------------------------------------------- #
# 2. Expired lease is stealable, with a strictly greater fence.
# --------------------------------------------------------------------------- #
def test_expired_lock_is_stealable(client, project):
    first = client.post(LOCKS, json={"resource": "expire-me", "holder": "a",
                                      "ttl_seconds": 1}).get_json()
    time.sleep(1.2)

    stolen = client.post(LOCKS, json={"resource": "expire-me", "holder": "b",
                                       "ttl_seconds": 60})
    assert stolen.status_code == 201
    body = stolen.get_json()
    assert body["holder"] == "b"
    assert body["fence"] > first["fence"]


# --------------------------------------------------------------------------- #
# 3. Renew: extends for the holder, rejects everyone/everything else.
# --------------------------------------------------------------------------- #
def test_renew_extends_and_rejects_non_holder(client, project):
    d = client.post(LOCKS, json={"resource": "renew-me", "holder": "a",
                                  "ttl_seconds": 60}).get_json()

    ok = client.post(f"{LOCKS}/renew-me/renew",
                      json={"fence": d["fence"], "holder": "a", "ttl_seconds": 600})
    assert ok.status_code == 200
    ok_body = ok.get_json()
    assert ok_body["fence"] == d["fence"]
    assert ok_body["expires_at"] > d["expires_at"]

    wrong_holder = client.post(f"{LOCKS}/renew-me/renew",
                                json={"fence": d["fence"], "holder": "impostor"})
    assert wrong_holder.status_code == 409
    assert wrong_holder.get_json()["code"] == "lock_not_held"

    stale_fence = client.post(f"{LOCKS}/renew-me/renew",
                               json={"fence": d["fence"] + 1, "holder": "a"})
    assert stale_fence.status_code == 409
    assert stale_fence.get_json()["code"] == "lock_not_held"

    # An EXPIRED lease's renew must NEVER resurrect it -- a paused holder must
    # not reclaim a resource someone else already took.
    expiring = client.post(LOCKS, json={"resource": "renew-expire", "holder": "a",
                                         "ttl_seconds": 1}).get_json()
    time.sleep(1.2)
    resurrect = client.post(f"{LOCKS}/renew-expire/renew",
                             json={"fence": expiring["fence"], "holder": "a"})
    assert resurrect.status_code == 409
    assert resurrect.get_json()["code"] == "lock_not_held"
    still = client.get(f"{LOCKS}/renew-expire").get_json()
    assert still["state"] == "expired"


# --------------------------------------------------------------------------- #
# 4. Release: idempotent for the holder, refused (and inert) for anyone else.
# --------------------------------------------------------------------------- #
def test_release_is_idempotent_and_holder_scoped(client, project):
    d = client.post(LOCKS, json={"resource": "release-me", "holder": "a",
                                  "ttl_seconds": 60}).get_json()
    first = client.post(f"{LOCKS}/release-me/release",
                         json={"fence": d["fence"], "holder": "a"})
    assert first.status_code == 204
    second = client.post(f"{LOCKS}/release-me/release",
                          json={"fence": d["fence"], "holder": "a"})
    assert second.status_code == 204

    d2 = client.post(LOCKS, json={"resource": "release-scoped", "holder": "a",
                                   "ttl_seconds": 60}).get_json()
    non_holder = client.post(f"{LOCKS}/release-scoped/release",
                              json={"fence": d2["fence"], "holder": "impostor"})
    assert non_holder.status_code == 409
    assert non_holder.get_json()["code"] == "lock_not_held"

    # The lease is STILL held afterwards -- the release must have been a
    # no-op, not merely rejected-but-half-applied.
    still = client.get(f"{LOCKS}/release-scoped").get_json()
    assert still["holder"] == "a"
    assert still["state"] == "active"
    assert still["fence"] == d2["fence"]


# --------------------------------------------------------------------------- #
# 5. Fence is strictly monotonic across sequential acquire/release cycles.
# --------------------------------------------------------------------------- #
def test_fence_is_strictly_monotonic(client, project):
    k = 10
    fences: list[int] = []
    for i in range(k):
        d = client.post(LOCKS, json={"resource": "fence-cycle",
                                      "holder": f"agent-{i}",
                                      "ttl_seconds": 60}).get_json()
        fences.append(d["fence"])
        released = client.post(f"{LOCKS}/fence-cycle/release",
                                json={"fence": d["fence"], "holder": f"agent-{i}"})
        assert released.status_code == 204

    assert len(fences) == k
    assert all(fences[i] < fences[i + 1] for i in range(k - 1)), fences


# --------------------------------------------------------------------------- #
# 6. Re-acquire by the same holder before expiry is idempotent (200, same
#    fence).
# --------------------------------------------------------------------------- #
def test_reacquire_by_same_holder_is_idempotent(client, project):
    first = client.post(LOCKS, json={"resource": "reacquire-me", "holder": "a",
                                      "ttl_seconds": 60}).get_json()
    second = client.post(LOCKS, json={"resource": "reacquire-me", "holder": "a",
                                       "ttl_seconds": 300})
    assert second.status_code == 200
    body = second.get_json()
    assert body["fence"] == first["fence"]
    assert body["expires_at"] > first["expires_at"]


# --------------------------------------------------------------------------- #
# 7. Force-break requires the platform admin group; the broken holder's
#    subsequent renew is refused.
# --------------------------------------------------------------------------- #
def test_force_break_requires_admin(app, client, project, monkeypatch):
    """Simulated without real Cognito, mirroring
    ``test_locks_api.test_body_holder_cannot_win_over_the_verified_identity``:
    set ``COGNITO_ISSUER`` so the admin gate is live, bypass the
    token-parsing gate itself (``require_project_perm``), and control
    ``caller_is_global_admin()`` directly."""
    import app.blueprints.locks as locks_mod

    d = client.post(LOCKS, json={"resource": "break-me", "holder": "wedged",
                                  "ttl_seconds": 3600}).get_json()

    monkeypatch.setitem(app.config, "COGNITO_ISSUER", "https://fake-issuer.example.com")
    monkeypatch.setattr(locks_mod, "require_project_perm", lambda slug, perm: None)

    monkeypatch.setattr(locks_mod, "caller_is_global_admin", lambda: False)
    non_admin = client.delete(f"{LOCKS}/break-me")
    assert non_admin.status_code == 403

    monkeypatch.setattr(locks_mod, "caller_is_global_admin", lambda: True)
    admin_ok = client.delete(f"{LOCKS}/break-me")
    assert admin_ok.status_code == 204

    # Restore the no-verified-identity mode (COGNITO_ISSUER off) so the final
    # renew's ``holder`` is read from the body again, rather than 401ing for
    # want of a verified identity -- that is a separate, already-covered
    # concern (test_omitting_holder_with_auth_disabled_is_422 and friends in
    # test_locks_api.py); this assertion is about the BROKEN lease, not auth.
    monkeypatch.setitem(app.config, "COGNITO_ISSUER", None)
    renew = client.post(f"{LOCKS}/break-me/renew",
                         json={"fence": d["fence"], "holder": "wedged"})
    assert renew.status_code == 409
    assert renew.get_json()["code"] == "lock_not_held"


# --------------------------------------------------------------------------- #
# 8. Response shape is identical across backends (the house parity test).
# --------------------------------------------------------------------------- #
def test_lock_response_shape_identical_across_backends(client, project):
    resp = client.post(LOCKS, json={"resource": "shape-check", "holder": "a",
                                     "ttl_seconds": 300, "note": "why"})
    assert resp.status_code == 201
    body = resp.get_json()

    assert set(body.keys()) == {
        "resource", "holder", "fence", "state", "acquired_at", "expires_at",
        "ttl_seconds", "released_at", "note",
    }
    assert isinstance(body["resource"], str)
    assert isinstance(body["holder"], str)
    assert isinstance(body["fence"], int)
    assert isinstance(body["state"], str) and body["state"] == "active"
    assert isinstance(body["ttl_seconds"], int) and body["ttl_seconds"] == 300
    assert body["note"] == "why"
    assert body["released_at"] is None
    # Timestamps: both backends serialise the SAME instant as an
    # offset-aware ISO-8601 string (models.py docstring on ResourceLock).
    acquired = _parse_dt(body["acquired_at"])
    expires = _parse_dt(body["expires_at"])
    assert acquired.tzinfo is not None
    assert expires.tzinfo is not None
    assert expires > acquired


# --------------------------------------------------------------------------- #
# Regression lockdown -- the two bugs the LOCK-4 reviewer found.
# --------------------------------------------------------------------------- #
def test_leading_slash_resource_is_rejected_not_redirected(client, project):
    """A leading '/' must be rejected at the door (422), never accepted and
    308-redirected to a DIFFERENT key -- which would leave a permanently
    unreleasable lease (the caller's fence would refer to a resource string
    it can never again address)."""
    resp = client.post(LOCKS, json={"resource": "/abs/path", "holder": "a"})
    assert resp.status_code == 422
    assert resp.status_code not in (301, 302, 307, 308)
    # Nothing was silently created under any variant of the name.
    listed = {lock["resource"]
              for lock in client.get(f"{LOCKS}?include_expired=1").get_json()}
    assert "abs/path" not in listed
    assert "/abs/path" not in listed


def test_idempotency_key_reused_across_resources_acquires_both_not_one_replay(client, project):
    """One ``Idempotency-Key`` reused across two DIFFERENT resources must
    acquire BOTH (the key is scoped to (holder, resource)), never replay the
    first lease's 201 for the second -- an agent that believed the replay
    would walk away thinking it held a lease it never acquired."""
    hdr = {"Idempotency-Key": "reuse-across-resources"}
    first = client.post(LOCKS, json={"resource": "dup-a", "holder": "a"}, headers=hdr)
    second = client.post(LOCKS, json={"resource": "dup-b", "holder": "a"}, headers=hdr)

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.get_json()["resource"] == "dup-a"
    assert second.get_json()["resource"] == "dup-b"
    assert second.get_json()["fence"] != first.get_json()["fence"]

    resources = {lock["resource"] for lock in client.get(LOCKS).get_json()}
    assert resources == {"dup-a", "dup-b"}


# --------------------------------------------------------------------------- #
# Postgres-only pure-ORM concurrency proof, mirroring test_claim.py.
# --------------------------------------------------------------------------- #
@pytest.mark.postgres_only
def test_concurrent_acquire_never_collides_pure_orm(app, project):
    """The lowest-level proof, Postgres-specific: reaches past the storage
    port into ``db.session`` / the ``ResourceLock`` model directly (not
    ``current_app.storage``, and not HTTP), mirroring how
    ``test_claim.py::test_concurrent_claims_never_collide`` drives
    ``claim_next_task``/``db.session`` directly rather than going through the
    HTTP API. N threads race the SAME resource with a barrier forcing
    genuine overlap; exactly one wins, and the persisted row (read straight
    off ``resource_locks`` via the ORM) agrees with the winner."""
    n = 8
    resource = "pure-orm-race"
    start = threading.Barrier(n)
    winners: list[int] = []
    losers: list[int] = []
    guard = threading.Lock()

    with app.app_context():
        project_id = db.session.execute(
            sa.select(Project).where(Project.slug == "demo")
        ).scalar_one().id

    def worker(idx):
        start.wait(timeout=10)
        with app.app_context():
            try:
                dto = app.storage.acquire_lock(
                    "demo", resource, holder=f"orm-agent-{idx}",
                    ttl_seconds=600).result
                with guard:
                    winners.append(dto.fence)
            except LockHeld:
                with guard:
                    losers.append(idx)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(winners) == 1, winners
    assert len(losers) == n - 1

    with app.app_context():
        row = db.session.execute(
            sa.select(ResourceLock)
            .where(ResourceLock.project_id == project_id)
            .where(ResourceLock.resource == resource)
        ).scalar_one()
        assert row.fence == winners[0]
        assert row.state == "active"
