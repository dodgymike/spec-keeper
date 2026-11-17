"""HTTP endpoint tests for the task-lease heartbeat (LOCK-10):
``POST /api/v1/projects/{slug}/tasks/{ident}/renew``.

Runs against BOTH backends via the parametrised ``app``/``client``/``project``
fixtures (adapter parity is a hard rule) — nothing here needs ``db.session``,
so nothing is marked ``postgres_only``.

The single most important behaviour: an EXPIRED lease is never revived by a
renew. ``test_renew_never_revives_an_expired_lease`` is the regression proof;
``test_a_live_renewed_lease_is_not_reclaimable`` is its positive counterpart —
the actual bug LOCK-10 fixes (a live heartbeat must stop ``claim-next`` from
stealing the task back).
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

BASE = "/api/v1/projects/demo/tasks"
CHANGES_HEAD = "/api/v1/projects/demo/changes/head"


def _make_task(client, key="R-1", **kw):
    body = {"title": "do a thing", "key": key, **kw}
    resp = client.post(BASE, json=body)
    assert resp.status_code == 201, resp.get_json()
    return resp


def _as_utc(iso: str) -> datetime:
    """Normalise a timestamp string for comparison.

    Postgres serialises ``lease_expires_at``/``updated_at`` NAIVE-UTC when
    re-read from the ``TIMESTAMP WITHOUT TIME ZONE`` column but AWARE-UTC when
    it comes straight off a freshly-built DTO in the same request (e.g.
    ``claim-next``'s response); DynamoDB always serialises with a ``+00:00``
    offset. None of this is something to fix here (a pre-existing formatting
    divergence) — force everything to aware-UTC before comparing.
    """
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def test_renew_extends_the_lease(client, project):
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next",
                          json={"agent": "alice", "lease_ttl": 2})
    assert claimed.status_code == 200
    before = _as_utc(claimed.get_json()["lease_expires_at"])

    renewed = client.post(f"{BASE}/R-1/renew",
                          json={"agent": "alice", "lease_ttl": 600})
    assert renewed.status_code == 200
    after = _as_utc(renewed.get_json()["lease_expires_at"])
    assert after > before


def test_renew_does_not_bump_version_or_change_the_etag(client, project):
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next",
                          json={"agent": "alice", "lease_ttl": 600})
    assert claimed.status_code == 200
    before_body = claimed.get_json()
    before_version = before_body["version"]
    before_updated_at = before_body["updated_at"]
    before_etag = claimed.headers["ETag"]

    renewed = client.post(f"{BASE}/R-1/renew",
                          json={"agent": "alice", "lease_ttl": 600})
    assert renewed.status_code == 200
    body = renewed.get_json()
    assert body["version"] == before_version
    # Compare via ``_as_utc``, not raw string equality: on Postgres the
    # freshly-computed claim-next DTO carries an aware Python datetime while a
    # value re-read from the TIMESTAMP WITHOUT TIME ZONE column comes back
    # naive, so the two responses' ISO strings differ in trailing offset even
    # though they name the same instant.
    assert _as_utc(body["updated_at"]) == _as_utc(before_updated_at)
    assert renewed.headers["ETag"] == before_etag


def test_a_non_owner_cannot_renew(client, project):
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200
    before = _as_utc(claimed.get_json()["lease_expires_at"])

    resp = client.post(f"{BASE}/R-1/renew", json={"agent": "bob"})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "lease_not_held"
    assert body["resource"] == "task:R-1"

    still = client.get(f"{BASE}/R-1").get_json()
    assert _as_utc(still["lease_expires_at"]) == before  # not extended


def test_renew_never_revives_an_expired_lease(client, project):
    """The regression proof for the whole task: a 409-on-expired must NOT
    resurrect the lease, and the task must still be reclaimable by a
    different agent afterwards."""
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next",
                          json={"agent": "alice", "lease_ttl": 1})
    assert claimed.status_code == 200
    time.sleep(1.5)  # let the lease expire

    resp = client.post(f"{BASE}/R-1/renew", json={"agent": "alice"})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "lease_not_held"
    assert "expired" in body["message"].lower()

    # The renew must not have resurrected the lease -- bob can still claim it.
    reclaimed = client.post(f"{BASE}/claim-next", json={"agent": "bob"})
    assert reclaimed.status_code == 200
    assert reclaimed.get_json()["owner"] == "bob"


def test_a_live_renewed_lease_is_not_reclaimable(client, project):
    """The positive counterpart -- and the actual bug LOCK-10 fixes: a live
    heartbeat BEFORE expiry must stop claim-next from stealing the task."""
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next",
                          json={"agent": "alice", "lease_ttl": 1})
    assert claimed.status_code == 200

    renewed = client.post(f"{BASE}/R-1/renew",
                          json={"agent": "alice", "lease_ttl": 600})
    assert renewed.status_code == 200

    time.sleep(1.5)  # past the ORIGINAL ttl, well within the renewed one

    stolen = client.post(f"{BASE}/claim-next", json={"agent": "bob"})
    assert stolen.status_code == 204


def test_an_unclaimed_task_cannot_be_renewed(client, project):
    """A never-claimed task has ``owner is None``, so the CALLER'S asserted
    agent can never equal it -- ``for_task`` diagnoses this as the
    owner-mismatch branch ("not held by"), not the "no active lease" branch
    (that text is reserved for the owner-matches-but-lease-is-None case, e.g.
    a task claimed by PATCH owner -- see the next test). Both are still 409
    ``lease_not_held``, which is the actual contract."""
    _make_task(client, key="R-1")
    resp = client.post(f"{BASE}/R-1/renew", json={"agent": "alice"})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "lease_not_held"
    assert body["resource"] == "task:R-1"


def test_a_task_claimed_by_patch_owner_has_no_lease_and_cannot_be_renewed(client, project):
    _make_task(client, key="R-1")
    patched = client.patch(f"{BASE}/R-1", json={"owner": "alice"})
    assert patched.status_code == 200
    assert patched.get_json()["owner"] == "alice"

    resp = client.post(f"{BASE}/R-1/renew", json={"agent": "alice"})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "lease_not_held"
    assert "no active lease" in body["message"].lower()


def test_renew_after_complete_is_409(client, project):
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200
    # The completion guard (see test_task_complete_guard.py) now requires the
    # asserted owner to match the task's LIVE lease -- "alice" is still that
    # owner here, so this is the correct call for what this test is actually
    # about (the renew-after-complete 409), not a workaround.
    completed = client.post(f"{BASE}/R-1/complete",
                            json={"commit_sha": "abc123", "agent": "alice"})
    assert completed.status_code == 200

    resp = client.post(f"{BASE}/R-1/renew", json={"agent": "alice"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lease_not_held"


def test_renew_on_an_unknown_task_is_404(client, project):
    resp = client.post(f"{BASE}/nope/renew", json={"agent": "alice"})
    assert resp.status_code == 404


def test_renew_with_no_agent_and_no_verified_identity_is_422(client, project):
    _make_task(client, key="R-1")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = client.post(f"{BASE}/R-1/renew", json={})
    assert resp.status_code == 422


def test_lease_ttl_must_be_positive(client, project):
    _make_task(client, key="R-1")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = client.post(f"{BASE}/R-1/renew", json={"agent": "alice", "lease_ttl": 0})
    assert resp.status_code == 422


def test_no_collision_between_expired_renew_and_reclaim(app, project):
    """With an EXPIRED lease, racing the owner's renew against bob's
    claim-next must never let both "win": renew must not resurrect the
    lease while claim-next simultaneously hands it to bob."""
    c0 = app.test_client()
    c0.post(f"{BASE}", json={"title": "t", "key": "R-1"})
    claimed = c0.post(f"{BASE}/claim-next", json={"agent": "alice", "lease_ttl": 1})
    assert claimed.status_code == 200
    time.sleep(1.5)  # let the lease expire before racing

    results = {}
    lock = threading.Lock()

    def renew_worker():
        c = app.test_client()
        r = c.post(f"{BASE}/R-1/renew", json={"agent": "alice"})
        with lock:
            results["renew"] = r.status_code

    def claim_worker():
        c = app.test_client()
        r = c.post(f"{BASE}/claim-next", json={"agent": "bob"})
        with lock:
            results["claim"] = (r.status_code,
                                r.get_json().get("owner") if r.status_code == 200 else None)

    t1 = threading.Thread(target=renew_worker)
    t2 = threading.Thread(target=claim_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # renew must never succeed on an expired lease, regardless of the race.
    assert results["renew"] == 409, results
    # bob's claim is either an outright win (200) or nothing left (204) if some
    # other request already reclaimed it -- but never a "both won" scenario,
    # which would show up as renew==200.
    assert results["claim"][0] in (200, 204), results
    if results["claim"][0] == 200:
        assert results["claim"][1] == "bob", results


def test_no_collision_between_live_renew_and_reclaim_near_boundary(app, project):
    """Race a still-LIVE-but-nearly-expired lease's renew against a rival
    claim-next -- unlike the expired-lease race above (which forces
    ``renew == 409`` and so can never fail for the interesting reason), the
    lease here is still live when the race starts, so ``renew == 200`` is a
    real, legal possibility. Both individual outcomes are legal (the renew
    wins, or the lease crosses its boundary mid-race and bob wins instead) --
    the ONLY thing that must never happen is BOTH: a live renew (200) at the
    same time bob's claim-next also reports owning the task, which would mean
    two agents simultaneously believe they hold the same lease."""
    c0 = app.test_client()
    c0.post(f"{BASE}", json={"title": "t", "key": "R-1"})
    claimed = c0.post(f"{BASE}/claim-next", json={"agent": "alice", "lease_ttl": 2})
    assert claimed.status_code == 200
    time.sleep(1.8)  # just under the 2s ttl -- still live, close to expiry

    results = {}
    lock = threading.Lock()

    def renew_worker():
        c = app.test_client()
        r = c.post(f"{BASE}/R-1/renew", json={"agent": "alice"})
        with lock:
            results["renew"] = r.status_code

    def claim_worker():
        c = app.test_client()
        r = c.post(f"{BASE}/claim-next", json={"agent": "bob"})
        with lock:
            results["claim"] = (r.status_code,
                                r.get_json().get("owner") if r.status_code == 200 else None)

    t1 = threading.Thread(target=renew_worker)
    t2 = threading.Thread(target=claim_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    both_won = (results.get("renew") == 200
               and results.get("claim", (None, None))[0] == 200
               and results.get("claim", (None, None))[1] == "bob")
    assert not both_won, results


def test_oversize_lease_ttl_is_clamped_not_a_500(client, project, app):
    """``lease_ttl: 10**12`` used to raise ``OverflowError`` -> an unhandled 500
    on both backends (``datetime.now() + timedelta(seconds=10**12)`` overflows
    ``datetime.max``); it must now come back 200, clamped to ``LEASE_MAX_TTL``.
    A merely-large value (``10**11``, which does NOT itself overflow -- it lands
    around the year 5195) must be clamped identically, proving this is a real
    cap and not just an overflow guard."""
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200
    max_ttl = app.config["LEASE_MAX_TTL"]
    slack = timedelta(seconds=5)

    for huge in (10**12, 10**11):
        resp = client.post(f"{BASE}/R-1/renew",
                           json={"agent": "alice", "lease_ttl": huge})
        assert resp.status_code == 200, resp.get_json()
        expires = _as_utc(resp.get_json()["lease_expires_at"])
        cap = datetime.now(timezone.utc) + timedelta(seconds=max_ttl) + slack
        assert expires <= cap, (huge, expires, cap)


def test_renew_lease_expires_at_is_offset_aware_on_the_wire(client, project):
    """Wire-format parity: on BOTH backends ``lease_expires_at`` must come back
    an offset-aware ISO-8601 timestamp -- deliberately NOT routed through
    ``_as_utc`` here, which would mask exactly the naive-vs-aware divergence
    this proves is fixed. A real heartbeat client's naive arithmetic
    (``fromisoformat(...) - datetime.now(timezone.utc)``) must not raise."""
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200

    renewed = client.post(f"{BASE}/R-1/renew",
                          json={"agent": "alice", "lease_ttl": 600})
    assert renewed.status_code == 200
    body = renewed.get_json()
    dt = datetime.fromisoformat(body["lease_expires_at"])
    assert dt.tzinfo is not None
    assert (dt - datetime.now(timezone.utc)).total_seconds() > 0


def test_renew_writes_no_change_log_entry(client, project):
    """A renew is a D2-style carve-out: it must not perturb the UI delta feed.
    Reads the delta cursor (``GET .../changes/head``) before and after a
    successful renew and asserts it is unchanged on both backends -- the one
    thing pinning that carve-out and catching an adapter that starts emitting
    a change entry on heartbeat."""
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next",
                          json={"agent": "alice", "lease_ttl": 600})
    assert claimed.status_code == 200
    before = client.get(CHANGES_HEAD).get_json()["cursor"]

    renewed = client.post(f"{BASE}/R-1/renew",
                          json={"agent": "alice", "lease_ttl": 600})
    assert renewed.status_code == 200

    after = client.get(CHANGES_HEAD).get_json()["cursor"]
    assert after == before


def test_lease_not_held_409_carries_no_retry_after(client, project):
    """A lost task lease is not retryable (re-claim via ``claim-next`` instead),
    so ``lease_not_held`` must NOT carry a ``Retry-After`` header -- unlike
    ``lock_held`` (the resource-lease conflict), where retrying IS the correct
    response. ``app/__init__.py::_lock_conflict`` attaches it to ``lock_held``
    only; this is the explicit contract assertion for the other branch."""
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200

    resp = client.post(f"{BASE}/R-1/renew", json={"agent": "bob"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lease_not_held"
    assert "Retry-After" not in resp.headers


@pytest.mark.parametrize("terminal_status", ["done", "cancelled", "superseded"])
def test_renew_after_status_set_terminal_is_409(client, project, terminal_status):
    """Pins the LOCK-10 fix itself: unlike ``test_renew_after_complete_is_409``
    (which goes through ``/complete``, and which already clears the lease),
    this goes through ``POST /status`` -- which does NOT clear owner/lease --
    so before the fix this renew returned 200 and kept extending a lease on a
    task that had already finished. Also asserts the lease was not moved by the
    rejected renew (unlike a bare 409-code check, this catches a guard that
    raises AFTER already writing)."""
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next",
                          json={"agent": "alice", "lease_ttl": 600})
    assert claimed.status_code == 200
    before_expiry = _as_utc(claimed.get_json()["lease_expires_at"])

    # ``POST /status`` accepts any STATUS_VALUES value directly (including
    # ``superseded``) with no extra fields -- the two-sided "relation +
    # destination-task flip" version is a SEPARATE code path
    # (``POST /relations`` kind=supersedes, see test_supersede_relation in
    # test_tasks_api.py); this is deliberately the plain single-task path so
    # all three terminal statuses are exercised identically here.
    set_status = client.post(f"{BASE}/R-1/status",
                             json={"agent": "alice", "status": terminal_status})
    assert set_status.status_code == 200, set_status.get_json()
    assert set_status.get_json()["status"] == terminal_status

    resp = client.post(f"{BASE}/R-1/renew", json={"agent": "alice"})
    assert resp.status_code == 409, resp.get_json()
    body = resp.get_json()
    assert body["code"] == "lease_not_held"
    assert terminal_status in body["message"]
    assert "cannot be renewed" in body["message"].lower()

    still = client.get(f"{BASE}/R-1").get_json()
    assert _as_utc(still["lease_expires_at"]) == before_expiry  # not extended


@pytest.mark.parametrize("parkable_status", ["blocked", "deferred"])
def test_renew_still_works_after_status_set_parked(client, project, parkable_status):
    """The deliberate counterpart to the terminal-status test above: ``blocked``
    and ``deferred`` are explicitly NOT in ``TERMINAL_STATUSES`` (an agent may
    still hold and heartbeat a task it has parked), so renew must keep
    returning 200 with an EXTENDED ``lease_expires_at`` after either transition.
    If this regresses to 409, someone widened ``TERMINAL_STATUSES`` too far."""
    _make_task(client, key="R-1")
    claimed = client.post(f"{BASE}/claim-next",
                          json={"agent": "alice", "lease_ttl": 600})
    assert claimed.status_code == 200
    before_expiry = _as_utc(claimed.get_json()["lease_expires_at"])

    set_status = client.post(f"{BASE}/R-1/status",
                             json={"agent": "alice", "status": parkable_status})
    assert set_status.status_code == 200, set_status.get_json()
    assert set_status.get_json()["status"] == parkable_status

    renewed = client.post(f"{BASE}/R-1/renew",
                          json={"agent": "alice", "lease_ttl": 600})
    assert renewed.status_code == 200, renewed.get_json()
    after_expiry = _as_utc(renewed.get_json()["lease_expires_at"])
    assert after_expiry > before_expiry


@pytest.mark.postgres_only
def test_renew_mirrors_the_active_lease_history_row(app, project):
    """The ``leases`` history row must stay in step with ``tasks.lease_expires_at``
    -- nothing else covers this write. After a successful renew: (a) the active
    ``Lease`` row's ``expires_at`` equals the task's ``lease_expires_at``, and
    (b) there is still exactly ONE ``state='active'`` lease for the task (the
    ``uq_one_active_lease`` partial-unique invariant is not violated)."""
    import sqlalchemy as sa

    from app.extensions import db
    from app.models import Lease, LeaseState, Task

    c = app.test_client()
    c.post(f"{BASE}", json={"title": "t", "key": "R-1"})
    claimed = c.post(f"{BASE}/claim-next",
                     json={"agent": "alice", "lease_ttl": 600})
    assert claimed.status_code == 200

    renewed = c.post(f"{BASE}/R-1/renew",
                     json={"agent": "alice", "lease_ttl": 1200})
    assert renewed.status_code == 200

    with app.app_context():
        task = db.session.execute(
            sa.select(Task).where(Task.key == "R-1")
        ).scalar_one()
        active_leases = db.session.execute(
            sa.select(Lease).where(Lease.task_id == task.id,
                                   Lease.state == LeaseState.active)
        ).scalars().all()
        assert len(active_leases) == 1, active_leases
        assert active_leases[0].expires_at == task.lease_expires_at
