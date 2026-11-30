"""d0aacd6f: PATCH a task's ``tags`` (TaskPatch.tags), on both backends.

Semantics: REPLACE the tag set (as import does), de-duplicated and stored SORTED
on both backends (create and import too), so every read returns one order;
``[]`` clears; omitted keeps. Validated like create (a list of strings). Every
tags PATCH bumps ``version`` and honours ``If-Match`` (412). The ``?tag=``
list filter sees the new set (DynamoDB Local is consistent; the deployed
DynamoDB list read is eventually consistent).
"""
from __future__ import annotations

import threading

import pytest

BASE = "/api/v1/projects/demo/tasks"


def _mk(client, key, tags=None):
    body = {"title": key, "key": key}
    if tags is not None:
        body["tags"] = tags
    r = client.post(BASE, json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _keys(client, query):
    r = client.get(f"{BASE}?{query}")
    assert r.status_code == 200, r.get_json()
    return sorted(t["key"] for t in r.get_json())


def _race(app, fns):
    barrier = threading.Barrier(len(fns))
    out, errors, lock = [], [], threading.Lock()

    def run(fn):
        c = app.test_client()
        try:
            barrier.wait(timeout=30)
            r = fn(c)
            with lock:
                out.append(r.status_code)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=run, args=(f,), daemon=True) for f in fns]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a racer hung"
    assert not errors, errors
    return out


def test_patch_tags_replaces_dedups_and_bumps_version(client, project):
    t = _mk(client, "TG-1", tags=["a", "b"])
    assert t["version"] == 1
    r = client.patch(f"{BASE}/TG-1", json={"tags": ["b", "c", "c", "b"]},
                     headers={"If-Match": '"v1"'})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["tags"] == ["b", "c"]
    assert body["version"] == 2
    assert r.headers["ETag"] == '"v2"'
    got = client.get(f"{BASE}/TG-1").get_json()
    assert got["tags"] == ["b", "c"]
    assert got["version"] == 2


def test_patch_tags_then_tag_filtered_listing(client, project):
    _mk(client, "TF-1", tags=["old"])
    _mk(client, "TF-2", tags=["old", "keep"])
    _mk(client, "TF-3")
    assert _keys(client, "tag=old") == ["TF-1", "TF-2"]
    r = client.patch(f"{BASE}/TF-1", json={"tags": ["new"]},
                     headers={"If-Match": '"v1"'})
    assert r.status_code == 200, r.get_json()
    r = client.patch(f"{BASE}/TF-3", json={"tags": ["new", "keep"]})
    assert r.status_code == 200, r.get_json()
    assert _keys(client, "tag=old") == ["TF-2"]
    assert _keys(client, "tag=new") == ["TF-1", "TF-3"]
    assert _keys(client, "tag=keep") == ["TF-2", "TF-3"]
    # ANDed with another filter (on DynamoDB, a GSI-served listing).
    assert _keys(client, "tag=new&status=todo") == ["TF-1", "TF-3"]
    # A paged listing returns one page of the filtered set.
    r = client.get(f"{BASE}?tag=new&limit=1")
    assert r.status_code == 200
    assert len(r.get_json()) == 1


def test_patch_tags_empty_clears_and_omitted_keeps(client, project):
    _mk(client, "TC-1", tags=["x", "y"])
    r = client.patch(f"{BASE}/TC-1", json={"title": "renamed"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["tags"] == ["x", "y"]
    assert _keys(client, "tag=x") == ["TC-1"]
    r = client.patch(f"{BASE}/TC-1", json={"tags": []},
                     headers={"If-Match": '"v2"'})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["tags"] == []
    assert r.get_json()["version"] == 3
    assert client.get(f"{BASE}/TC-1").get_json()["tags"] == []
    assert _keys(client, "tag=x") == []


def test_patch_tags_stale_if_match_412_writes_nothing(client, project):
    _mk(client, "TS-1", tags=["a"])
    r = client.patch(f"{BASE}/TS-1", json={"tags": ["z"]},
                     headers={"If-Match": '"v9"'})
    assert r.status_code == 412
    got = client.get(f"{BASE}/TS-1").get_json()
    assert got["tags"] == ["a"] and got["version"] == 1
    assert _keys(client, "tag=z") == []


def test_patch_tags_validated_like_create(client, project):
    _mk(client, "TV-1", tags=["a"])
    for bad in (None, "a", [1], [{"k": "v"}], ["ok", None]):
        r = client.patch(f"{BASE}/TV-1", json={"tags": bad})
        assert r.status_code == 422, (bad, r.get_json())
        c = client.post(BASE, json={"title": "t", "tags": bad})
        assert c.status_code == 422, (bad, c.get_json())
    got = client.get(f"{BASE}/TV-1").get_json()
    assert got["tags"] == ["a"] and got["version"] == 1


def test_patch_tags_concurrent_same_if_match_one_wins(app, client, project):
    _mk(client, "TR-1", tags=["a"])
    codes = _race(app, [
        lambda c: c.patch(f"{BASE}/TR-1", json={"tags": ["p"]},
                          headers={"If-Match": '"v1"'}),
        lambda c: c.patch(f"{BASE}/TR-1", json={"tags": ["q"]},
                          headers={"If-Match": '"v1"'}),
    ])
    assert sorted(codes) == [200, 412], codes
    got = client.get(f"{BASE}/TR-1").get_json()
    assert got["version"] == 2
    assert got["tags"] in (["p"], ["q"])


def test_patch_tags_concurrent_new_tags_never_5xx(app, client, project):
    """Several PATCHes on DIFFERENT tasks introduce the same NEW tags at once,
    in opposite orders: every one succeeds (Postgres: no unique-key 500, no
    deadlock), and the filter lists every task under each tag."""
    for i in range(6):
        _mk(client, f"TN-{i}")
    for rnd in range(5):
        a, b = f"n{rnd}a", f"n{rnd}b"
        fns = [
            (lambda c, i=i, tags=([a, b] if i % 2 else [b, a]):
             c.patch(f"{BASE}/TN-{i}", json={"tags": tags}))
            for i in range(6)
        ]
        codes = _race(app, fns)
        assert codes == [200] * 6, codes
        want = [f"TN-{i}" for i in range(6)]
        assert _keys(client, f"tag={a}") == want
        assert _keys(client, f"tag={b}") == want


# ---- proposed additions (test-engineer gate) ------------------------------
CHANGES = "/api/v1/projects/demo/changes"


def test_patch_tags_change_feed_snapshot_carries_new_tags(client, project):
    _mk(client, "CF-1", tags=["a"])
    head = client.get(f"{CHANGES}/head").get_json()["cursor"]
    r = client.patch(f"{BASE}/CF-1", json={"tags": ["x", "y"]})
    assert r.status_code == 200, r.get_json()
    ch = [c for c in client.get(f"{CHANGES}?since={head}").get_json()["changes"]
          if c["entity_type"] == "task" and c["op"] == "upsert"]
    assert ch, "tags PATCH emitted no change-feed entry"
    assert sorted(ch[-1]["snapshot"]["tags"]) == ["x", "y"]
    assert ch[-1]["version"] == 2


def test_patch_tags_on_held_task_is_lease_guarded(client, project):
    _mk(client, "OG-1", tags=["a"])
    c = client.post(f"{BASE}/claim-next", json={"agent": "alice", "lease_ttl": 600})
    assert c.status_code == 200, c.get_json()
    r = client.patch(f"{BASE}/OG-1", json={"tags": ["z"], "agent": "bob"})
    assert r.status_code == 409, r.get_json()
    assert r.get_json().get("code") == "lease_not_held", r.get_json()
    assert client.get(f"{BASE}/OG-1").get_json()["tags"] == ["a"]
    r = client.patch(f"{BASE}/OG-1", json={"tags": ["z"], "agent": "alice"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["tags"] == ["z"]


def test_patch_tags_owner_and_status_gsi_listing(client, project):
    _mk(client, "GS-1", tags=["a"])
    _mk(client, "GS-2", tags=["a"])
    assert client.post(f"{BASE}/claim-next",
                       json={"agent": "alice", "lease_ttl": 600}).status_code == 200
    owned = client.get(f"{BASE}?owner=alice").get_json()
    assert len(owned) == 1
    k = owned[0]["key"]
    r = client.patch(f"{BASE}/{k}", json={"tags": ["b"], "agent": "alice"})
    assert r.status_code == 200, r.get_json()
    assert _keys(client, "owner=alice&tag=b") == [k]
    assert _keys(client, "owner=alice&tag=a") == []
    assert _keys(client, "status=in_progress&tag=b") == [k]


def test_patch_tags_export_and_total_count(client, project):
    _mk(client, "EX-1", tags=["a"])
    _mk(client, "EX-2", tags=["a"])
    _mk(client, "EX-3")
    for k in ("EX-1", "EX-3"):
        assert client.patch(f"{BASE}/{k}", json={"tags": ["n", "m"]}).status_code == 200
    doc = client.get("/api/v1/projects/demo/export?format=json").get_json()
    by = {t["key"]: t for t in doc["tasks"] if t.get("key")}
    assert sorted(by["EX-1"]["tags"]) == ["m", "n"]
    assert by["EX-2"]["tags"] == ["a"]
    r = client.get(f"{BASE}?tag=n&limit=1")
    assert len(r.get_json()) == 1
    assert r.headers.get("X-Total-Count") == "2", dict(r.headers)


def test_patch_tags_order_is_sorted_on_every_read_both_backends(app, client, project):
    """data-reviewer P1 (d0aacd6f): one order on both backends. A reorder-only
    PATCH, the PATCH response, GET, the list, the change-feed snapshot and
    export all show the tags sorted; create de-dups and sorts too."""
    t = _mk(client, "TO-1", tags=["b", "a", "b"])
    assert t["tags"] == ["a", "b"]
    assert client.get(f"{BASE}/TO-1").get_json()["tags"] == ["a", "b"]
    r = client.patch(f"{BASE}/TO-1", json={"tags": ["z", "b", "m"]},
                     headers={"If-Match": '"v1"'})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["tags"] == ["b", "m", "z"]
    assert client.get(f"{BASE}/TO-1").get_json()["tags"] == ["b", "m", "z"]
    rows = client.get(f"{BASE}?tag=m").get_json()
    assert [x["tags"] for x in rows] == [["b", "m", "z"]]
    with app.app_context():
        snaps = [c.snapshot for c in app.storage.list_changes("demo", 0, 10000)
                 if c.entity_pubid == t["public_id"] and c.op == "upsert"]
    assert snaps[-1]["tags"] == ["b", "m", "z"]
    # A reorder-only PATCH reads back the same, sorted, set.
    r = client.patch(f"{BASE}/TO-1", json={"tags": ["z", "m", "b"]})
    assert r.status_code == 200 and r.get_json()["tags"] == ["b", "m", "z"]
    assert client.get(f"{BASE}/TO-1").get_json()["tags"] == ["b", "m", "z"]
    doc = client.get("/api/v1/projects/demo/export?format=json").get_json()
    [exp] = [x for x in doc["tasks"] if x.get("key") == "TO-1"]
    assert exp["tags"] == ["b", "m", "z"]


def test_create_and_patch_racing_on_new_tags_never_5xx(app, client, project):
    """reliability-reviewer P2-1 (d0aacd6f): a PATCH and a create introducing
    the same new tags in opposite orders take their tag locks in one (sorted)
    order on Postgres, so neither deadlocks into a 503."""
    for i in range(4):
        _mk(client, f"TX-{i}")
    for rnd in range(8):
        a, b = f"x{rnd}a", f"x{rnd}b"
        fns = [(lambda c, i=i: c.patch(f"{BASE}/TX-{i}", json={"tags": [a, b]}))
               for i in range(4)]
        fns += [(lambda c, i=i: c.post(BASE, json={"title": f"n{rnd}-{i}",
                                                   "tags": [b, a]}))
                for i in range(4)]
        codes = _race(app, fns)
        assert sorted(codes) == [200] * 4 + [201] * 4, codes


def test_import_tags_are_deduped_and_sorted_both_backends(client, project):
    """test-engineer M5 (d0aacd6f): the JSON import (an export document) stores
    tags de-duplicated and sorted, on update and on create, as create and PATCH
    do. (The Markdown parser yields no free-form tags, so it carries none.)"""
    _mk(client, "IM-1", tags=["a"])
    doc = client.get("/api/v1/projects/demo/export?format=json").get_json()
    [t] = [x for x in doc["tasks"] if x.get("key") == "IM-1"]
    t["tags"] = ["yy", "b", "a", "b"]
    fresh = {k: v for k, v in t.items() if k != "public_id"}
    fresh.update(key="IM-2", title="imported new", tags=["q", "p", "q"])
    doc["tasks"].append(fresh)
    r = client.post("/api/v1/projects/demo/import", json=doc)
    assert r.status_code == 200, r.get_json()
    assert client.get(f"{BASE}/IM-1").get_json()["tags"] == ["a", "b", "yy"]
    assert client.get(f"{BASE}/IM-2").get_json()["tags"] == ["p", "q"]


def test_dynamodb_legacy_unsorted_item_reads_sorted(app, client, project):
    """data-reviewer round-2 P1 (d0aacd6f): an item written before this change
    holds its tags in caller order; every DynamoDB read (GET, list, export,
    SPEC.md) returns them sorted, as Postgres does via ``order_by``."""
    if app._backend != "dynamodb":
        pytest.skip("seeds a raw DynamoDB item; Postgres cannot hold an unsorted read")
    from app.storage import keys as K
    t = _mk(client, "LG-1", tags=["a", "b"])
    app._dynamo_table.update_item(
        Key={"PK": K.pk("demo"), "SK": K.task_sk(t["public_id"])},
        UpdateExpression="SET tags = :t",
        ExpressionAttributeValues={":t": ["zz", "b", "a"]})
    assert client.get(f"{BASE}/LG-1").get_json()["tags"] == ["a", "b", "zz"]
    assert [x["tags"] for x in client.get(f"{BASE}?tag=zz").get_json()] == [["a", "b", "zz"]]
    doc = client.get("/api/v1/projects/demo/export?format=json").get_json()
    [exp] = [x for x in doc["tasks"] if x.get("key") == "LG-1"]
    assert exp["tags"] == ["a", "b", "zz"]
    md = client.get("/api/v1/projects/demo/export").get_data(as_text=True)
    assert "a, b, zz" in md
