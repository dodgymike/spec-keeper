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
    assert len(results) == N_RACERS, results      # no worker died silently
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
    assert body["owner"] == "alice"
    assert client.get(f"{BASE}/H-1").get_json()["owner"] == "alice"


def test_claim_by_id_held_by_self_is_409_task_held(client, project):
    client.post(BASE, json={"title": "t", "key": "H-2"})
    first = client.post(f"{BASE}/H-2/claim", json={"agent": "alice"}).get_json()
    again = client.post(f"{BASE}/H-2/claim", json={"agent": "alice"})
    assert again.status_code == 409
    assert again.get_json()["code"] == "task_held"
    assert again.get_json()["owner"] == "alice"   # "your claim landed"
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


@pytest.mark.parametrize("status", ["blocked", "deferred", "done", "cancelled",
                                    "superseded"])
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


def test_claim_by_id_in_progress_without_owner_is_not_claimable(client, project):
    """in_progress with NO owner (status set directly) is neither todo nor an
    expired lease: refused as not_claimable."""
    client.post(BASE, json={"title": "t", "key": "NC-2"})
    assert client.post(f"{BASE}/NC-2/status",
                       json={"status": "in_progress"}).status_code == 200
    before = client.get(f"{BASE}/NC-2").get_json()
    assert before["owner"] is None
    resp = client.post(f"{BASE}/NC-2/claim", json={"agent": "alice"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "not_claimable"
    assert client.get(f"{BASE}/NC-2").get_json()["version"] == before["version"]


def _hist_events(app, pubid, key):
    with app.app_context():
        ivs = app.storage.list_task_status_intervals("demo", pubid)
        evs = app.storage.list_events("demo", {"event_type": "claimed",
                                               "task": key,
                                               "offset": 0, "limit": 50})
    return ivs, evs


def test_claim_by_id_writes_interval_and_claimed_event(app, client, project):
    """Same side effects as claim-next: one todo->in_progress 'claim' interval
    and one 'claimed' event linked to the task."""
    t = client.post(BASE, json={"title": "t", "key": "EV-1"}).get_json()
    assert client.post(f"{BASE}/EV-1/claim",
                       json={"agent": "alice"}).status_code == 200
    (iv,), evs = _hist_events(app, t["public_id"], "EV-1")
    assert iv.source == "claim" and iv.actor_label == "alice"
    assert (iv.status.value, iv.to_status.value) == ("todo", "in_progress")
    assert iv.task_version == t["version"]
    assert [e.task_pubid for e in evs] == [t["public_id"]]


def test_claim_by_id_refused_claim_writes_no_event_or_interval(app, client, project):
    t = client.post(BASE, json={"title": "t", "key": "EV-2"}).get_json()
    client.post(f"{BASE}/EV-2/claim", json={"agent": "alice"})
    assert client.post(f"{BASE}/EV-2/claim",
                       json={"agent": "bob"}).status_code == 409
    ivs, evs = _hist_events(app, t["public_id"], "EV-2")
    assert len(ivs) == 1 and len(evs) == 1


def test_claim_by_id_reclaim_keeps_in_progress_and_writes_no_interval(
        app, client, project):
    t = client.post(BASE, json={"title": "t", "key": "EV-3"}).get_json()
    client.post(f"{BASE}/EV-3/claim", json={"agent": "alice", "lease_ttl": 1})
    time.sleep(1.6)
    assert client.post(f"{BASE}/EV-3/claim",
                       json={"agent": "bob"}).status_code == 200
    ivs, _ = _hist_events(app, t["public_id"], "EV-3")
    assert [i.source for i in ivs] == ["claim"]


def test_claim_by_id_oversize_agent_is_422(client, project):
    client.post(BASE, json={"title": "t", "key": "V-2"})
    assert client.post(f"{BASE}/V-2/claim",
                       json={"agent": "x" * 201}).status_code == 422
    assert client.get(f"{BASE}/V-2").get_json()["owner"] is None


@pytest.mark.parametrize("body", [{}, {"agent": ""}, {"agent": "a", "lease_ttl": 0}])
def test_claim_by_id_validates_body(client, project, body):
    client.post(BASE, json={"title": "t", "key": "V-1"})
    assert client.post(f"{BASE}/V-1/claim", json=body).status_code == 422
    assert client.get(f"{BASE}/V-1").get_json()["owner"] is None   # nothing written


def test_claim_by_id_is_in_openapi(client):
    spec = client.get("/openapi.json").get_json()
    op = spec["paths"]["/api/v1/projects/{slug}/tasks/{ident}/claim"]["post"]
    assert {"200", "409", "503"} <= set(op["responses"])
    body = op["requestBody"]["content"]["application/json"]["schema"]
    assert body["$ref"].endswith("/TaskClaimIn")


def test_claim_by_id_dynamo_loser_retries_when_task_is_claimable_again(
        app, client, project, monkeypatch):
    """data-reviewer P1 on 8b06cb2: the task moves between DynamoDB's read
    and its conditional write (an expired holder releases it back to todo),
    so the reclaim attempt loses. Postgres re-reads under its row lock and
    claims the now-todo task; DynamoDB must do the same (200), not 409."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB interleaving; Postgres serialises on the row lock")
    client.post(BASE, json={"title": "t", "key": "MV-1"})
    client.post(f"{BASE}/MV-1/claim", json={"agent": "alice", "lease_ttl": 1})
    time.sleep(1.5)  # alice's lease expires: the reclaim branch is chosen
    storage = app.storage
    original = storage._try_claim_partition
    calls = []

    def interleave(*args, **kwargs):
        if not calls:
            # Out of band, before the first write: alice releases it.
            storage.release_task("demo", "MV-1", "todo")
        calls.append(kwargs.get("status"))
        return original(*args, **kwargs)

    monkeypatch.setattr(storage, "_try_claim_partition", interleave)
    resp = client.post(f"{BASE}/MV-1/claim", json={"agent": "bob"})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["owner"] == "bob"
    assert calls == ["in_progress", "todo"]   # lost the reclaim, won as todo


def test_claim_by_id_owner_listing_follows_claim_and_reclaim(client, project):
    """data-reviewer P2-2: ``?owner=`` (DynamoDB GSI2) moves with the claim."""
    client.post(BASE, json={"title": "t", "key": "OW-1"})
    client.post(f"{BASE}/OW-1/claim", json={"agent": "alice", "lease_ttl": 1})

    def keys(owner):
        return [t["key"] for t in client.get(f"{BASE}?owner={owner}").get_json()]

    assert keys("alice") == ["OW-1"]
    time.sleep(1.5)
    assert client.post(f"{BASE}/OW-1/claim",
                       json={"agent": "bob"}).status_code == 200
    assert keys("bob") == ["OW-1"]
    assert keys("alice") == []


def test_claim_by_id_dynamo_transient_after_lost_race_is_409_not_503(
        app, client, project, monkeypatch):
    """reliability-reviewer P2-1 on 8b06cb2: the last attempt is cancelled
    transiently because the WINNER's transaction was in flight. The loser
    must classify what is there (409 task_held, as Postgres answers), not
    report a 503."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB transaction-cancellation path")
    client.post(BASE, json={"title": "t", "key": "TR-1"})
    storage = app.storage
    original = storage._try_claim_partition

    def winner_then_transient(*args, **kwargs):
        # The winner commits through the real write path...
        won = original(*args, **{**kwargs, "agent": "alice"})
        assert won is not None
        # ...and the loser's attempts end on a TransactionConflict.
        kwargs["transient"].append([{"Code": "TransactionConflict"}])
        return None

    monkeypatch.setattr(storage, "_try_claim_partition", winner_then_transient)
    resp = client.post(f"{BASE}/TR-1/claim", json={"agent": "bob"})
    assert resp.status_code == 409, resp.get_json()
    assert resp.get_json()["code"] == "task_held"
    assert resp.get_json()["owner"] == "alice"


def test_claim_by_id_dynamo_exhausted_passes_never_report_you_as_owner(
        app, client, project, monkeypatch):
    """reviewer P1 on a01662a: every pass loses its write on a task that is
    still claimable — here the caller re-claiming its OWN expired lease. The
    409 must not carry ``owner == agent`` (documented as "your claim
    landed"): it is null, and the task is untouched."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB exhausted-passes path")
    client.post(BASE, json={"title": "t", "key": "EXH-1"})
    client.post(f"{BASE}/EXH-1/claim", json={"agent": "alice", "lease_ttl": 1})
    time.sleep(1.5)
    before = client.get(f"{BASE}/EXH-1").get_json()
    storage = app.storage
    calls = []

    def always_lose(*args, **kwargs):
        calls.append(1)
        return None   # lost the condition, no transient cause

    monkeypatch.setattr(storage, "_try_claim_partition", always_lose)
    resp = client.post(f"{BASE}/EXH-1/claim", json={"agent": "alice"})
    assert resp.status_code == 409, resp.get_json()
    body = resp.get_json()
    assert body["code"] == "task_held"
    assert body["owner"] is None
    assert len(calls) == 3
    assert client.get(f"{BASE}/EXH-1").get_json()["version"] == before["version"]


def test_claim_by_id_concurrent_bump_with_if_match_is_412(
        app, client, project, monkeypatch):
    """reliability P3 test gap: If-Match sent, a version bump lands between
    the read and the write. The answer is 412 and the task is not claimed
    (never re-pinned to the new version). On Postgres the bump cannot land
    inside the row lock, so the hook runs only on DynamoDB."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB read-then-conditional-write window")
    client.post(BASE, json={"title": "t", "key": "BMP-1"})
    storage = app.storage
    original = storage._try_claim_partition
    bumped = []

    def bump_then_write(*args, **kwargs):
        if not bumped:
            bumped.append(1)
            storage.update_task("demo", "BMP-1", {"title": "moved"}, None)
        return original(*args, **kwargs)

    monkeypatch.setattr(storage, "_try_claim_partition", bump_then_write)
    resp = client.post(f"{BASE}/BMP-1/claim", json={"agent": "bob"},
                       headers={"If-Match": '"v1"'})
    assert resp.status_code == 412, resp.get_json()
    after = client.get(f"{BASE}/BMP-1").get_json()
    assert after["owner"] is None and after["status"] == "todo"
    assert after["title"] == "moved"


def test_claim_by_id_writes_one_change_entry_with_post_claim_state(client, project):
    """data-reviewer P2-2: the UI delta feed gets the claim, at its version."""
    created = client.post(BASE, json={"title": "t", "key": "CH-1"}).get_json()
    won = client.post(f"{BASE}/CH-1/claim", json={"agent": "alice"}).get_json()
    client.post(f"{BASE}/CH-1/claim", json={"agent": "bob"})      # refused: no entry
    rows = client.get("/api/v1/projects/demo/changes").get_json()
    items = rows["changes"] if isinstance(rows, dict) else rows
    mine = [c for c in items if c.get("entity_type") == "task"
            and c.get("entity_pubid") == created["public_id"]]
    claims = [c for c in mine if (c.get("snapshot") or {}).get("owner") == "alice"]
    assert len(claims) == 1, mine
    assert claims[0]["snapshot"]["status"] == "in_progress"
    assert claims[0]["version"] == won["version"]


@pytest.mark.postgres_only
def test_claim_by_id_reclaim_leaves_one_active_lease_row(app, client, project):
    """data-reviewer P2-2: stamp_claim retires the expired lease row first."""
    from app.extensions import db
    from app.models import Lease, LeaseState, Task
    client.post(BASE, json={"title": "t", "key": "LR-1"})
    client.post(f"{BASE}/LR-1/claim", json={"agent": "alice", "lease_ttl": 1})
    time.sleep(1.5)
    assert client.post(f"{BASE}/LR-1/claim",
                       json={"agent": "bob"}).status_code == 200
    with app.app_context():
        tid = db.session.execute(
            db.select(Task.id).where(Task.key == "LR-1")).scalar_one()
        rows = db.session.execute(
            db.select(Lease.agent, Lease.state).where(Lease.task_id == tid)
        ).all()
    assert sorted((a, s) for a, s in rows) == [
        ("alice", LeaseState.expired), ("bob", LeaseState.active)]


def test_claim_by_id_dynamo_explicit_null_owner_is_unowned(app, client, project):
    """data-reviewer P2-1: an owner stored as an explicit NULL is unowned on
    DynamoDB too, as ``owner IS NULL`` is on Postgres."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB attribute-type case")
    from app.storage import keys as K
    created = client.post(BASE, json={"title": "t", "key": "NUL-1"}).get_json()
    app._dynamo_table.update_item(
        Key={"PK": K.pk("demo"), "SK": K.task_sk(created["public_id"])},
        UpdateExpression="SET #o = :n", ExpressionAttributeNames={"#o": "owner"},
        ExpressionAttributeValues={":n": None})
    resp = client.post(f"{BASE}/NUL-1/claim", json={"agent": "alice"})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["owner"] == "alice"
