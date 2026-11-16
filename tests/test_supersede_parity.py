"""BOARDS-PRE-4 / STATUSLOG-6: ``supersedes`` has identical destination effects
on both backends.

Before this, DynamoDB cleared the destination's owner/lease and bumped its
version while Postgres only set ``status``/``superseded_by``: no version bump,
no row lock, no change entry for the destination. Now both backends flip the
destination to ``superseded``, clear its ``owner``/``lease_expires_at``, bump
its ``version`` once, and record ONE destination change entry in the same
transaction as the edge. Re-adding an existing supersedes edge is a destination
no-op on both. Every test runs on both backends (the ``app`` fixture is
backend-parametrised).
"""
from __future__ import annotations

import threading

BASE = "/api/v1/projects/demo/tasks"


def _mk(client, key):
    r = client.post(BASE, json={"title": key, "key": key})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _changes(app, since=0):
    with app.app_context():
        return app.storage.list_changes("demo", since, 1000)


def _head(app):
    with app.app_context():
        return app.storage.changes_head("demo")


def _supersede(client, src, dst):
    return client.post(f"{BASE}/{src}/relations",
                       json={"target": dst, "kind": "supersedes"})


def test_supersede_claimed_destination_clears_owner_lease_and_bumps_version(
        app, client, project):
    _mk(client, "OLD-1")
    # Claim BEFORE creating the superseder: with equal priority/position the
    # DynamoDB candidate order is broken by the random public_id, so a second
    # todo task would make which one alice gets nondeterministic.
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200, claimed.get_json()
    assert claimed.get_json()["key"] == "OLD-1"
    new = _mk(client, "NEW-1")
    before = client.get(f"{BASE}/OLD-1").get_json()
    assert before["owner"] == "alice" and before["lease_expires_at"] is not None
    head = _head(app)

    r = _supersede(client, "NEW-1", "OLD-1")
    assert r.status_code == 201, r.get_json()

    old = client.get(f"{BASE}/OLD-1")
    body = old.get_json()
    assert body["status"] == "superseded"
    assert body["owner"] is None
    assert body["lease_expires_at"] is None
    assert body["version"] == before["version"] + 1
    assert body["updated_at"] > before["updated_at"]
    assert old.headers["ETag"] == f'"v{before["version"] + 1}"'
    # The source task is untouched (no version bump on the subject).
    assert client.get(f"{BASE}/NEW-1").get_json()["version"] == new["version"]

    # Exactly two change entries, gap-free: source upsert then destination
    # upsert, the destination's carrying its bumped version and new state.
    new_changes = _changes(app, since=head)
    assert [(c.seq, c.entity_pubid, c.op) for c in new_changes] == [
        (head + 1, new["public_id"], "upsert"),
        (head + 2, body["public_id"], "upsert"),
    ]
    dst_change = new_changes[1]
    assert dst_change.version == body["version"]
    assert dst_change.snapshot["status"] == "superseded"
    assert dst_change.snapshot["owner"] is None

    # The superseded task's lease is gone: the former owner cannot heartbeat it,
    # and "my specs" no longer lists it under alice.
    renew = client.post(f"{BASE}/OLD-1/renew", json={"agent": "alice"})
    assert renew.status_code == 409, renew.get_json()
    assert renew.get_json()["code"] == "lease_not_held"
    mine = client.get(f"{BASE}?owner=alice").get_json()
    assert [t["key"] for t in mine] == []


def test_readding_existing_supersede_edge_is_destination_noop(app, client, project):
    _mk(client, "OLD-2")
    new = _mk(client, "NEW-2")
    assert _supersede(client, "NEW-2", "OLD-2").status_code == 201
    after_first = client.get(f"{BASE}/OLD-2").get_json()
    rel_first = client.get(f"{BASE}/OLD-2/relations").get_json()
    head = _head(app)

    assert _supersede(client, "NEW-2", "OLD-2").status_code == 201
    after_second = client.get(f"{BASE}/OLD-2").get_json()
    assert after_second["version"] == after_first["version"]
    assert after_second["updated_at"] == after_first["updated_at"]
    # The existing edge is not rewritten: its created_at is the original.
    assert client.get(f"{BASE}/OLD-2/relations").get_json() == rel_first
    # Only the subject (source) change is recorded for the duplicate edge.
    assert [(c.entity_pubid, c.op) for c in _changes(app, since=head)] == [
        (new["public_id"], "upsert")]


def test_status_change_after_supersede_bumps_from_new_version(app, client, project):
    """STATUSLOG-6: a later transition of a superseded task starts from the
    bumped version on both backends (and If-Match against it is honoured)."""
    _mk(client, "OLD-3")
    _mk(client, "NEW-3")
    assert _supersede(client, "NEW-3", "OLD-3").status_code == 201
    v = client.get(f"{BASE}/OLD-3").get_json()["version"]
    assert v == 2

    stale = client.post(f"{BASE}/OLD-3/status", json={"status": "todo"},
                        headers={"If-Match": '"v1"'})
    assert stale.status_code == 412, stale.get_json()
    ok = client.post(f"{BASE}/OLD-3/status", json={"status": "todo"},
                     headers={"If-Match": f'"v{v}"'})
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["version"] == v + 1
    assert ok.get_json()["status"] == "todo"


def test_concurrent_supersede_and_patch_both_land(app, client, project):
    """The supersede path has no If-Match, so a concurrent PATCH on the
    destination must not fail it: Postgres serialises on the row lock,
    DynamoDB re-reads and retries its version-guarded flip. Both writes land
    and the version rises by exactly two."""
    _mk(client, "OLD-4")
    _mk(client, "NEW-4")
    barrier = threading.Barrier(2)
    out = {}

    def sup():
        c = app.test_client()
        barrier.wait(timeout=30)
        out["sup"] = _supersede(c, "NEW-4", "OLD-4").status_code

    def patch():
        c = app.test_client()
        barrier.wait(timeout=30)
        out["patch"] = c.patch(f"{BASE}/OLD-4", json={"title": "edited"}).status_code

    threads = [threading.Thread(target=sup), threading.Thread(target=patch)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert out["sup"] == 201, out
    if out["patch"] == 412:
        # Known, pre-existing DynamoDB gap (BOARDS-PRE-8, d284282a): a PATCH
        # with NO If-Match that loses its version guard 412s instead of
        # retrying. It is not this task's subject (the supersede side must
        # never fail), so tolerate it here and let PRE-8 tighten the
        # assertion. Postgres serialises on the row lock and never 412s.
        assert app.config["STORAGE_BACKEND"] == "dynamodb", out
        out["patch"] = client.patch(f"{BASE}/OLD-4",
                                    json={"title": "edited"}).status_code
    assert out["patch"] == 200, out
    body = client.get(f"{BASE}/OLD-4").get_json()
    assert body["version"] == 3
    assert body["status"] == "superseded"
    assert body["title"] == "edited"


def test_concurrent_duplicate_supersede_flips_destination_once(app, client, project):
    """N racers add the SAME supersedes edge: every call succeeds, and the
    destination is flipped (and version-bumped) exactly once on both backends."""
    _mk(client, "OLD-5")
    _mk(client, "NEW-5")
    n = 6
    barrier = threading.Barrier(n)
    codes, lock = [], threading.Lock()

    def worker():
        c = app.test_client()
        barrier.wait(timeout=30)
        code = _supersede(c, "NEW-5", "OLD-5").status_code
        with lock:
            codes.append(code)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert codes == [201] * n, codes
    body = client.get(f"{BASE}/OLD-5").get_json()
    assert body["version"] == 2
    assert body["status"] == "superseded"
    rels = client.get(f"{BASE}/OLD-5/relations").get_json()
    assert len(rels) == 1


def test_mutual_supersede_race_never_deadlocks(app, client, project):
    """A supersedes B racing B supersedes A: both calls succeed on both
    backends. A plain FOR UPDATE on the Postgres destination deadlocked here
    against the other transaction's foreign-key KEY SHARE on its source (a 500
    on Postgres, 201 on DynamoDB). Repeated so the window is genuinely hit."""
    for i in range(10):
        a, b = f"MA-{i}", f"MB-{i}"
        _mk(client, a)
        _mk(client, b)
        barrier = threading.Barrier(2)
        codes, lock = [], threading.Lock()

        def worker(src, dst):
            c = app.test_client()
            barrier.wait(timeout=30)
            code = _supersede(c, src, dst).status_code
            with lock:
                codes.append(code)

        threads = [threading.Thread(target=worker, args=(a, b)),
                   threading.Thread(target=worker, args=(b, a))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in threads), "a racer hung"
        assert codes == [201, 201], (i, codes)
        for key in (a, b):
            body = client.get(f"{BASE}/{key}").get_json()
            assert body["status"] == "superseded"
            assert body["version"] == 2


def test_readding_existing_relates_edge_keeps_created_at(app, client, project):
    """Any kind: a re-POST of an existing edge keeps its created_at on both
    backends (DynamoDB used to rewrite the edge items with a fresh timestamp)."""
    _mk(client, "R-1")
    _mk(client, "R-2")
    body = {"target": "R-2", "kind": "relates"}
    assert client.post(f"{BASE}/R-1/relations", json=body).status_code == 201
    first = client.get(f"{BASE}/R-1/relations").get_json()
    assert client.post(f"{BASE}/R-1/relations", json=body).status_code == 201
    assert client.get(f"{BASE}/R-1/relations").get_json() == first
