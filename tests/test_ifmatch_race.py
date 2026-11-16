"""BOARDS-PRE-1: If-Match is an ATOMIC precondition on both backends.

N racers all send the SAME ``If-Match`` for a guarded task mutation. Exactly one
may succeed; every other racer must get 412 (``VersionConflict``), and the task's
version must rise by exactly one. Before BOARDS-PRE-1 the Postgres adapter read
the row without a lock and compared versions in Python, so several racers could
pass the compare and the later writes silently overwrote the earlier ones (a
lost update). DynamoDB already used a version-guarded conditional write.

Driven through the HTTP API so the SAME test runs on Postgres and DynamoDB Local
(the ``app`` fixture is backend-parametrised). A ``threading.Barrier`` releases
all racers together so their read phases genuinely overlap.
"""
from __future__ import annotations

import threading

import pytest

BASE = "/api/v1/projects/demo/tasks"
N = 8


def _race(app, fire):
    """Run ``fire(client, idx)`` in N threads released by one barrier and
    return ``[(idx, status_code, json)]``."""
    barrier = threading.Barrier(N)
    results: list[tuple[int, int, dict | None]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(idx):
        c = app.test_client()
        try:
            barrier.wait(timeout=30)
            r = fire(c, idx)
            with lock:
                results.append((idx, r.status_code, r.get_json(silent=True)))
        except BaseException as exc:  # surface thread failures in the main thread
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a racer hung (lock wait?)"
    assert not errors, errors
    assert len(results) == N
    return results


def _new_task(client, key="RACE-1"):
    r = client.post(BASE, json={"title": "orig", "key": key})
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    assert body["version"] == 1
    return body


def _split(results):
    wins = [r for r in results if r[1] == 200]
    losses = [r for r in results if r[1] != 200]
    return wins, losses


def test_concurrent_patch_same_if_match_single_winner(app, client, project):
    """N PATCHes with the same If-Match -> exactly one 200, N-1 x 412, v+1, and
    the stored title is the WINNER's (nothing silently overwrote it)."""
    _new_task(client)

    results = _race(app, lambda c, i: c.patch(
        f"{BASE}/RACE-1", json={"title": f"racer-{i}"},
        headers={"If-Match": '"v1"'}))

    wins, losses = _split(results)
    assert len(wins) == 1, results
    assert [code for _, code, _ in losses] == [412] * (N - 1), results
    winner_idx, _, winner_body = wins[0]
    assert winner_body["version"] == 2

    final = client.get(f"{BASE}/RACE-1")
    assert final.get_json()["version"] == 2
    assert final.get_json()["title"] == f"racer-{winner_idx}"
    assert final.headers["ETag"] == '"v2"'


def test_concurrent_status_same_if_match_single_winner(app, client, project):
    """Same guarantee for POST /status (the other If-Match-guarded write)."""
    _new_task(client)

    results = _race(app, lambda c, i: c.post(
        f"{BASE}/RACE-1/status", json={"status": "blocked", "note": f"racer-{i}"},
        headers={"If-Match": '"v1"'}))

    wins, losses = _split(results)
    assert len(wins) == 1, results
    assert [code for _, code, _ in losses] == [412] * (N - 1), results
    winner_idx = wins[0][0]

    final = client.get(f"{BASE}/RACE-1").get_json()
    assert final["version"] == 2
    assert final["status"] == "blocked"
    assert final["status_note"] == f"racer-{winner_idx}"


def test_concurrent_mixed_patch_and_status_single_winner(app, client, project):
    """PATCH and POST /status racing on the SAME If-Match also serialize: the
    guard is per task row, not per endpoint."""
    _new_task(client)

    def fire(c, i):
        if i % 2:
            return c.patch(f"{BASE}/RACE-1", json={"title": f"racer-{i}"},
                           headers={"If-Match": '"v1"'})
        return c.post(f"{BASE}/RACE-1/status", json={"status": "deferred"},
                      headers={"If-Match": '"v1"'})

    results = _race(app, fire)
    wins, losses = _split(results)
    assert len(wins) == 1, results
    assert [code for _, code, _ in losses] == [412] * (N - 1), results
    assert client.get(f"{BASE}/RACE-1").get_json()["version"] == 2


def test_concurrent_complete_same_if_match_single_winner(app, client, project):
    """POST /complete honours If-Match too: one 200, the rest 412, v+1, and the
    losers recorded nothing (exactly one commit ref)."""
    _new_task(client)

    results = _race(app, lambda c, i: c.post(
        f"{BASE}/RACE-1/complete",
        json={"commit_sha": f"{i:040x}", "test_summary": f"racer-{i}"},
        headers={"If-Match": '"v1"'}))

    wins, losses = _split(results)
    # Single-winner + no lost update: asserted UNCONDITIONALLY on both backends.
    assert len(wins) == 1, results
    winner_idx = wins[0][0]
    final = client.get(f"{BASE}/RACE-1").get_json()
    assert final["version"] == 2
    assert final["status"] == "done"
    assert [cm["sha"] for cm in final["commits"]] == [f"{winner_idx:040x}"]

    codes = [code for _, code, _ in losses]
    if app._backend == "dynamodb" and 409 in codes:
        # Known parity bug BOARDS-PRE-7 (a2a05b89-1a15-44c7-9ef9-35b236664cff):
        # DynamoDB's complete_task classifies a failed conditional Put from a
        # fresh re-read that sees ``done`` and returns 409 already_complete,
        # never checking that the version moved. A loser whose consistent read
        # lands AFTER the winner's write still gets 412 from the pre-check, so
        # a MIX of 412 and 409 is a legitimate timing outcome. Excuse ONLY
        # 412 or 409/already_complete; anything else still fails. Once
        # BOARDS-PRE-7 lands no 409 appears, this branch is skipped and the
        # plain assert below governs; delete this block in that task.
        assert all(c == 412 or (c == 409 and b and b.get("code") == "already_complete")
                   for _, c, b in losses), results
        pytest.xfail("BOARDS-PRE-7: DynamoDB complete loser 409 vs Postgres 412")
    assert codes == [412] * (N - 1), results


def test_sequential_if_match_chain_under_race(app, client, project):
    """Round after round, racers on the CURRENT version: each round has exactly
    one winner and the version advances by exactly one per round (no double
    bump, no skipped version)."""
    _new_task(client)
    for rnd in range(3):
        v = 1 + rnd
        results = _race(app, lambda c, i, v=v: c.patch(
            f"{BASE}/RACE-1", json={"title": f"r{rnd}-{i}"},
            headers={"If-Match": f'"v{v}"'}))
        wins, losses = _split(results)
        assert len(wins) == 1, (rnd, results)
        assert [code for _, code, _ in losses] == [412] * (N - 1), (rnd, results)
        assert client.get(f"{BASE}/RACE-1").get_json()["version"] == v + 1


def test_concurrent_release_no_lost_version_bump(app, client, project):
    """These racers send no If-Match (``release`` honours one since BOARDS-PRE-6,
    but it is optional), yet each success is a mutation and must
    bump ``version`` exactly once: no two successes may share a version, and the
    final version is 1 + successes. Before BOARDS-PRE-1 the Postgres ORM wrote a
    literal ``version = <read>+1``, so overlapping releases collapsed into one
    bump (a lost update)."""
    _new_task(client)

    results = _race(app, lambda c, i: c.post(
        f"{BASE}/RACE-1/release", json={"reset_to": "todo"}))

    wins = [b for _, code, b in results if code == 200]
    # No lost bump: asserted UNCONDITIONALLY on both backends.
    assert wins, results
    assert sorted(b["version"] for b in wins) == list(range(2, len(wins) + 2))
    assert client.get(f"{BASE}/RACE-1").get_json()["version"] == 1 + len(wins)

    codes = [code for _, code, _ in results]
    if app._backend == "dynamodb" and 412 in codes:
        # Known parity bug BOARDS-PRE-8 (d284282a-d05c-4ad2-8a3b-de5fe4a55959): DynamoDB's release_task
        # writes through a version-guarded Put on the version it just read, so
        # racers that lose surface 412 to a caller who sent NO If-Match.
        # Postgres serializes on the row lock and every release succeeds.
        # Excuse ONLY 200/412; delete this block when that task lands.
        assert set(codes) <= {200, 412}, results
        pytest.xfail("BOARDS-PRE-8: DynamoDB release 412s without If-Match")
    assert codes == [200] * N, results


def test_if_match_without_race_still_412s_stale(client, project):
    """Sanity: the lock path keeps the plain stale-If-Match 412 and the
    missing-If-Match (unconditional) behaviour."""
    _new_task(client)
    assert client.patch(f"{BASE}/RACE-1", json={"title": "a"},
                        headers={"If-Match": '"v1"'}).status_code == 200
    assert client.patch(f"{BASE}/RACE-1", json={"title": "b"},
                        headers={"If-Match": '"v1"'}).status_code == 412
    r = client.patch(f"{BASE}/RACE-1", json={"title": "c"})
    assert r.status_code == 200 and r.get_json()["version"] == 3
    assert client.patch(f"{BASE}/NOPE-9", json={"title": "x"},
                        headers={"If-Match": '"v1"'}).status_code == 404
