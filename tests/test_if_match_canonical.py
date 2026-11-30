"""If-Match is compared as an INTEGER on task routes, on both backends:
``"v03"`` == ``"v3"``. Stale / junk / absurdly long tokens stay the same 412.
(Backend-parametrised through the ``app`` fixture.)"""
from __future__ import annotations

import pytest

from app.storage.errors import version_token_matches

BASE = "/api/v1/projects/demo/tasks"
API = "/api/v1/projects/demo"


# --- pure helper ------------------------------------------------------------
@pytest.mark.parametrize("current,token,ok", [
    (3, "3", True), (3, "03", True), (3, "0003", True), (3, "4", False),
    (3, "30", False), (0, "0", True), (0, "000", True), (10, "010", True),
    (3, "", False), (3, "*", False), (3, "vx", False), (3, " 3", False),
    (3, "+3", False), (3, "3_0", False), (3, "3\n", False),
    (3, "³", False), (3, "٣", False), (3, "0" * 5000 + "3", True),
    (3, "9" * 5000, False),
])
def test_if_match_canonical_helper(current, token, ok):
    assert version_token_matches(current, token) is ok


# --- routes -------------------------------------------------------------------
def _at_version(client, key, n=3):
    assert client.post(BASE, json={"title": key, "key": key}).status_code == 201
    while client.get(f"{BASE}/{key}").get_json()["version"] < n:
        assert client.patch(f"{BASE}/{key}", json={"description": "x"}).status_code == 200
    t = client.get(f"{BASE}/{key}").get_json()
    assert t["version"] == n
    return t


def _claim(client, key):
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["key"] == key
    return r.get_json()


def _h(v):
    return {"If-Match": v}


def _padded(version):
    return [f'"v0{version}"', f'W/"v0{version}"', f'"00{version}"', f"v0{version}",
            f"0{version}"]


def _send(client, route, key, header):
    p = f"{BASE}/{key}"
    if route == "patch":
        return client.patch(p, json={"description": "y"}, headers=_h(header))
    if route == "status":
        return client.post(f"{p}/status", json={"status": "in_progress"}, headers=_h(header))
    if route == "complete":
        return client.post(f"{p}/complete", json={"agent": "alice"}, headers=_h(header))
    if route == "release":
        return client.post(f"{p}/release", json={"agent": "alice"}, headers=_h(header))
    if route == "reopen":
        return client.post(f"{p}/status", json={"status": "todo", "reopen": True},
                           headers=_h(header))
    raise AssertionError(route)


def _prep(client, route, key):
    if route in ("complete", "release"):
        client.post(BASE, json={"title": key, "key": key})
        t = _claim(client, key)
        return t
    if route == "reopen":
        t = _at_version(client, key, 1)
        r = client.post(f"{BASE}/{key}/complete", json={})
        assert r.status_code == 200, r.get_json()
        return client.get(f"{BASE}/{key}").get_json()
    return _at_version(client, key, 3)


ROUTES = ["patch", "status", "complete", "release", "reopen"]


@pytest.mark.parametrize("route", ROUTES)
def test_if_match_canonical_padded_token_matches(app, client, project, route):
    for i, hdr in enumerate(_padded("{v}")):
        key = f"IMC-{route[:3].upper()}-{i}"
        t = _prep(client, route, key)
        r = _send(client, route, key, hdr.replace("{v}", str(t["version"])))
        assert r.status_code == 200, (hdr, r.get_json())
        assert client.get(f"{BASE}/{key}").get_json()["version"] == t["version"] + 1
        assert client.delete(f"{BASE}/{key}").status_code == 204  # keep claim-next unambiguous


@pytest.mark.parametrize("route", ROUTES)
def test_if_match_canonical_stale_and_junk_still_412(app, client, project, route):
    t = _prep(client, route, f"IMS-{route[:3].upper()}")
    key = f"IMS-{route[:3].upper()}"
    v = t["version"]
    bad = [f'"v0{v - 1}"', f'"v{v + 1}"', '"vx"', "*", '"v+%d"' % v, "9" * 5000,
           "0" * 5000 + "9", '"v ³"']
    for hdr in bad:
        r = _send(client, route, key, hdr)
        assert r.status_code == 412, (hdr[:20], r.status_code, r.get_json())
    r = _send(client, route, key, f'"v0{v - 1}"')
    assert f"Version conflict: task is at v{v}, you sent If-Match" in r.get_json()["message"]
    assert client.get(f"{BASE}/{key}").get_json()["version"] == v


def test_if_match_canonical_sprint_policy_enforced_patch(app, client, project):
    from tests.test_sprint_policy import _plan
    _plan(app, "S1")
    assert client.patch(API, json={"sprint_policy": "enforced"}).status_code == 200
    key = "IMP-1"
    assert client.post(BASE, json={"title": key, "key": key, "sprint": "S1"}).status_code == 201
    while client.get(f"{BASE}/{key}").get_json()["version"] < 3:
        assert client.patch(f"{BASE}/{key}", json={"description": "x"}).status_code == 200
    stale = client.patch(f"{BASE}/{key}", json={"description": "z"}, headers=_h('"v02"'))
    assert stale.status_code == 412, stale.get_json()
    assert "Version conflict: task is at v3, you sent If-Match" in stale.get_json()["message"]
    ok = client.patch(f"{BASE}/{key}", json={"description": "z"}, headers=_h('"v03"'))
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["version"] == 4


# --- DynamoDB complete: the re-read after a lost guard (dynamo.py _complete) --
def _lose_first_transact(app, monkeypatch):
    from app.storage.errors import Conflict
    st, orig, calls = app.storage, app.storage._transact, {"n": 0}

    def fake(puts, raw=()):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Conflict("simulated lost guard")
        return orig(puts, raw=raw)

    monkeypatch.setattr(st, "_transact", fake)
    return calls


@pytest.mark.parametrize("padded,status", [(True, 200), (False, 412)])
def test_if_match_canonical_dynamo_complete_reread(app, client, project, monkeypatch,
                                                   padded, status):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: the post-cancellation re-read has no Postgres twin.")
    key = "IMR-1"
    assert client.post(BASE, json={"title": key, "key": key}).status_code == 201
    v = _claim(client, key)["version"]
    calls = _lose_first_transact(app, monkeypatch)
    hdr = f'"v0{v}"' if padded else f'"v0{v - 1}"'
    r = client.post(f"{BASE}/{key}/complete", json={"agent": "alice"}, headers=_h(hdr))
    assert r.status_code == status, r.get_json()
    if padded:
        assert calls["n"] >= 2  # the guard was lost once, re-read, and retried
    else:
        assert f"Version conflict: task is at v{v}, you sent If-Match" in r.get_json()["message"]


# --- claim-by-id (9e44bf07): claim_task runs _check_version, so it is numeric too --
def test_if_match_canonical_claim_by_id_padded_token_claims(app, client, project):
    for i, hdr in enumerate(_padded("3")):
        key = f"IMC-CLM-{i}"
        _at_version(client, key, 3)
        r = client.post(f"{BASE}/{key}/claim", json={"agent": "alice"}, headers=_h(hdr))
        assert r.status_code == 200, (hdr, r.get_json())
        body = r.get_json()
        assert body["owner"] == "alice" and body["status"] == "in_progress"
        assert body["version"] == 4


def test_if_match_canonical_claim_by_id_stale_and_junk_still_412(app, client, project):
    key = "IMS-CLM"
    _at_version(client, key, 3)
    for hdr in ['"v02"', '"v4"', '"v04"', '"vx"', "*", "9" * 5000, "0" * 5000 + "9"]:
        r = client.post(f"{BASE}/{key}/claim", json={"agent": "alice"}, headers=_h(hdr))
        assert r.status_code == 412, (hdr[:20], r.status_code, r.get_json())
    r = client.post(f"{BASE}/{key}/claim", json={"agent": "alice"}, headers=_h('"v02"'))
    assert "Version conflict: task is at v3, you sent If-Match" in r.get_json()["message"]
    t = client.get(f"{BASE}/{key}").get_json()
    assert t["version"] == 3 and t["owner"] is None and t["status"] == "todo"


def test_if_match_canonical_claim_by_id_reclaim_expired_padded(app, client, project):
    import time
    key = "IMC-RCL"
    assert client.post(BASE, json={"title": key, "key": key}).status_code == 201
    r = client.post(f"{BASE}/{key}/claim", json={"agent": "alice", "lease_ttl": 1})
    assert r.status_code == 200, r.get_json()
    v = r.get_json()["version"]
    time.sleep(1.5)
    bad = client.post(f"{BASE}/{key}/claim", json={"agent": "bob"}, headers=_h(f'"v0{v - 1}"'))
    assert bad.status_code == 412, bad.get_json()
    ok = client.post(f"{BASE}/{key}/claim", json={"agent": "bob"}, headers=_h(f'"v0{v}"'))
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["owner"] == "bob" and ok.get_json()["version"] > v
