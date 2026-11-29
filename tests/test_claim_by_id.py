"""9e44bf07: ``POST /projects/{slug}/tasks/{ident}/claim`` — claim ONE named task.

Every test goes through the HTTP API, so the parametrised ``app`` fixture runs it
on BOTH backends (backend parity is a hard rule). The race tests are the proof
that the route has claim-next's atomicity: N concurrent claimers of one id give
exactly one winner.
"""
from __future__ import annotations

import threading
import time

import pytest

BASE = "/api/v1/projects/demo/tasks"
N_RACERS = 8


def _race(app, url, bodies, headers=None):
    """Fire one POST per body at ``url`` from its own thread and test client,
    released together by a barrier. Returns ``[(status, json), ...]``."""
    barrier = threading.Barrier(len(bodies))
    results, lock = [], threading.Lock()

    def worker(body):
        c = app.test_client()
        barrier.wait()
        resp = c.post(url, json=body, headers=headers or {})
        with lock:
            results.append((resp.status_code, resp.get_json(silent=True)))

    threads = [threading.Thread(target=worker, args=(b,)) for b in bodies]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _assert_one_winner(results, expect_loser_status=409, loser_code="task_held"):
    winners = [body for status, body in results if status == 200]
    losers = [(status, body) for status, body in results if status != 200]
    assert len(winners) == 1, results
    for status, body in losers:
        assert status == expect_loser_status, results
        if loser_code is not None:
            assert body["code"] == loser_code, results
    return winners[0]


def test_claim_by_id_is_atomic_under_race(app, client, project):
    """N agents claim the SAME todo task at once: exactly one 200, N-1 409
    ``task_held``, and the stored task is the winner's claim (one version
    bump, one owner, a lease)."""
    client.post(BASE, json={"title": "t", "key": "RACE-1"})
    results = _race(app, f"{BASE}/RACE-1/claim",
                    [{"agent": f"agent-{i}"} for i in range(N_RACERS)])
    won = _assert_one_winner(results)
    stored = client.get(f"{BASE}/RACE-1").get_json()
    assert stored["owner"] == won["owner"]
    assert stored["status"] == "in_progress"
    assert stored["version"] == 2           # exactly one claim landed
    assert stored["lease_expires_at"] is not None


def test_claim_by_id_reclaim_race_has_one_winner(app, client, project):
    """The reclaim path races the same way: N agents on one EXPIRED lease."""
    client.post(BASE, json={"title": "t", "key": "RACE-2"})
    first = client.post(f"{BASE}/RACE-2/claim",
                        json={"agent": "alice", "lease_ttl": 1})
    assert first.status_code == 200
    time.sleep(1.5)  # let alice's lease expire
    results = _race(app, f"{BASE}/RACE-2/claim",
                    [{"agent": f"agent-{i}"} for i in range(N_RACERS)])
    won = _assert_one_winner(results)
    assert won["owner"].startswith("agent-")
    assert client.get(f"{BASE}/RACE-2").get_json()["version"] == 3


def test_claim_by_id_if_match_race_losers_get_412(app, client, project):
    """Every racer sends the same, initially-current If-Match: the winner's
    version bump makes it stale for everyone else, so they 412."""
    client.post(BASE, json={"title": "t", "key": "RACE-3"})
    results = _race(app, f"{BASE}/RACE-3/claim",
                    [{"agent": f"agent-{i}"} for i in range(N_RACERS)],
                    headers={"If-Match": '"v1"'})
    _assert_one_winner(results, expect_loser_status=412, loser_code=None)


def test_claim_by_id_stamps_owner_lease_and_etag(client, project):
    created = client.post(BASE, json={"title": "t", "key": "C-1"}).get_json()
    resp = client.post(f"{BASE}/C-1/claim", json={"agent": "alice"})
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["status"] == "in_progress"
    assert body["owner"] == "alice"
    assert body["lease_expires_at"] is not None
    assert body["version"] == created["version"] + 1
    assert resp.headers["ETag"] == f'"v{body["version"]}"'
    # The lease is a real one: renew accepts it, and the owner can complete.
    assert client.post(f"{BASE}/C-1/renew",
                       json={"agent": "alice"}).status_code == 200
    done = client.post(f"{BASE}/C-1/complete", json={"agent": "alice"})
    assert done.status_code == 200, done.get_json()


def test_claim_by_public_id(client, project):
    created = client.post(BASE, json={"title": "t"}).get_json()
    resp = client.post(f"{BASE}/{created['public_id']}/claim",
                       json={"agent": "alice"})
    assert resp.status_code == 200
    assert resp.get_json()["public_id"] == created["public_id"]


def test_claim_by_id_unknown_task_is_404(client, project):
    resp = client.post(f"{BASE}/NOPE-1/claim", json={"agent": "alice"})
    assert resp.status_code == 404


def test_claim_by_id_task_in_another_project_is_404(client, project):
    assert client.post("/api/v1/projects",
                       json={"slug": "other", "name": "Other"}).status_code == 201
    foreign = client.post("/api/v1/projects/other/tasks",
                          json={"title": "t", "key": "F-1"}).get_json()
    resp = client.post(f"{BASE}/{foreign['public_id']}/claim",
                       json={"agent": "alice"})
    assert resp.status_code == 404
    # ...and nothing happened to it.
    still = client.get("/api/v1/projects/other/tasks/F-1").get_json()
    assert still["status"] == "todo" and still["owner"] is None


def test_claim_by_id_stale_if_match_is_412(client, project):
    client.post(BASE, json={"title": "t", "key": "IM-1"})
    client.patch(f"{BASE}/IM-1", json={"title": "t2"})          # now v2
    stale = client.post(f"{BASE}/IM-1/claim", json={"agent": "alice"},
                        headers={"If-Match": '"v1"'})
    assert stale.status_code == 412
    assert client.get(f"{BASE}/IM-1").get_json()["status"] == "todo"
    fresh = client.post(f"{BASE}/IM-1/claim", json={"agent": "alice"},
                        headers={"If-Match": '"v2"'})
    assert fresh.status_code == 200


def test_claim_by_id_held_by_another_is_409_task_held(client, project):
    client.post(BASE, json={"title": "t", "key": "H-1"})
    assert client.post(f"{BASE}/H-1/claim",
                       json={"agent": "alice"}).status_code == 200
    resp = client.post(f"{BASE}/H-1/claim", json={"agent": "bob"})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "task_held"
    assert "'alice'" in body["message"]
    assert client.get(f"{BASE}/H-1").get_json()["owner"] == "alice"


def test_claim_by_id_held_by_self_is_409_task_held(client, project):
    client.post(BASE, json={"title": "t", "key": "H-2"})
    first = client.post(f"{BASE}/H-2/claim", json={"agent": "alice"}).get_json()
    again = client.post(f"{BASE}/H-2/claim", json={"agent": "alice"})
    assert again.status_code == 409
    assert again.get_json()["code"] == "task_held"
    assert client.get(f"{BASE}/H-2").get_json()["version"] == first["version"]


def test_claim_by_id_patch_claimed_task_without_lease_is_held(client, project):
    """The interim PATCH claim leaves no lease, so claim-next never reclaims
    it — and neither does claim-by-id."""
    client.post(BASE, json={"title": "t", "key": "H-3"})
    client.patch(f"{BASE}/H-3", json={"owner": "alice", "status": "in_progress"})
    resp = client.post(f"{BASE}/H-3/claim", json={"agent": "bob"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "task_held"


def test_claim_by_id_todo_owned_by_another_is_held(client, project):
    client.post(BASE, json={"title": "t", "key": "H-4"})
    client.patch(f"{BASE}/H-4", json={"owner": "alice"})
    resp = client.post(f"{BASE}/H-4/claim", json={"agent": "bob"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "task_held"
    # ...but its owner may claim it, exactly as claim-next would hand it back.
    assert client.post(f"{BASE}/H-4/claim",
                       json={"agent": "alice"}).status_code == 200


@pytest.mark.parametrize("status", ["blocked", "deferred", "done", "cancelled"])
def test_claim_by_id_not_todo_is_409_not_claimable(client, project, status):
    client.post(BASE, json={"title": "t", "key": "NC-1"})
    client.post(f"{BASE}/NC-1/status", json={"status": status})
    before = client.get(f"{BASE}/NC-1").get_json()
    resp = client.post(f"{BASE}/NC-1/claim", json={"agent": "alice"})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "not_claimable"
    assert f"'{status}'" in body["message"]
    after = client.get(f"{BASE}/NC-1").get_json()
    assert after["version"] == before["version"]


def test_claim_by_id_expired_lease_is_reclaimable_by_another(client, project):
    """Mirrors claim-next's reclaim: an expired lease is stealable by anyone."""
    client.post(BASE, json={"title": "t", "key": "EX-1"})
    client.post(f"{BASE}/EX-1/claim", json={"agent": "alice", "lease_ttl": 1})
    time.sleep(1.5)
    resp = client.post(f"{BASE}/EX-1/claim", json={"agent": "bob"})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["owner"] == "bob"
    # alice's late heartbeat must not revive her lease.
    assert client.post(f"{BASE}/EX-1/renew",
                       json={"agent": "alice"}).status_code == 409


def test_claim_by_id_lease_ttl_is_clamped(app, client, project):
    from datetime import datetime, timezone
    client.post(BASE, json={"title": "t", "key": "TTL-1"})
    resp = client.post(f"{BASE}/TTL-1/claim",
                       json={"agent": "alice", "lease_ttl": 10**9})
    assert resp.status_code == 200
    exp = datetime.fromisoformat(resp.get_json()["lease_expires_at"])
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    left = (exp - datetime.now(timezone.utc)).total_seconds()
    assert left <= int(app.config["LEASE_MAX_TTL"]) + 5


@pytest.mark.parametrize("body", [{}, {"agent": ""}, {"agent": "a", "lease_ttl": 0}])
def test_claim_by_id_validates_body(client, project, body):
    client.post(BASE, json={"title": "t", "key": "V-1"})
    assert client.post(f"{BASE}/V-1/claim", json=body).status_code == 422


def test_claim_by_id_is_in_openapi(client):
    spec = client.get("/openapi.json").get_json()
    op = spec["paths"]["/api/v1/projects/{slug}/tasks/{ident}/claim"]["post"]
    assert {"200", "409", "503"} <= set(op["responses"])
    body = op["requestBody"]["content"]["application/json"]["schema"]
    assert body["$ref"].endswith("/TaskClaimIn")
