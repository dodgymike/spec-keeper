"""d0aacd6f: PATCH a task's ``tags`` (TaskPatch.tags), on both backends.

Semantics: REPLACE the tag set (as import does), de-duplicated order-preserving;
``[]`` clears; omitted keeps. Validated like create (a list of strings). Every
tags PATCH bumps ``version`` and honours ``If-Match`` (412). The ``?tag=``
list filter sees the new set at once.
"""
from __future__ import annotations

import threading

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

    threads = [threading.Thread(target=run, args=(f,)) for f in fns]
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
    assert sorted(got["tags"]) == ["b", "c"]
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
    # A paged listing reports the filtered total.
    r = client.get(f"{BASE}?tag=new&limit=1")
    assert r.status_code == 200
    assert len(r.get_json()) == 1


def test_patch_tags_empty_clears_and_omitted_keeps(client, project):
    _mk(client, "TC-1", tags=["x", "y"])
    r = client.patch(f"{BASE}/TC-1", json={"title": "renamed"})
    assert r.status_code == 200, r.get_json()
    assert sorted(r.get_json()["tags"]) == ["x", "y"]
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
