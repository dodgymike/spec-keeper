"""BOARDS-PRE-7: a /complete that loses a race with the same If-Match gets 412 on
both backends, deterministically.

The racing test in ``test_ifmatch_race.py`` relies on thread timing; this one
forces the interleaving: the loser reads the task at v1 (so the pre-check
passes), then the winner completes it, then the loser's guarded write fails.
DynamoDB used to classify that failure from the fresh ``done`` and return 409
``already_complete``; it now checks If-Match first, as Postgres does.
"""
from __future__ import annotations

import threading

BASE = "/api/v1/projects/demo/tasks"


def _in_thread(app, fn):
    """Run ``fn(client)`` in another thread (its own app context / session) and
    re-raise any failure here, so a broken interleaving fails loudly."""
    errors = []

    def run():
        try:
            fn(app.test_client())
        except BaseException as exc:  # surface in the main thread
            errors.append(exc)
    t = threading.Thread(target=run)
    t.start()
    t.join(timeout=30)
    assert not t.is_alive(), "the interleaved write hung"
    assert not errors, errors


def _loser_complete(app, client, monkeypatch, key, interleave, agent=None):
    """POST /complete with If-Match v<current> where ``interleave`` runs AFTER
    the loser's read and BEFORE its write (DynamoDB: hooked on the first
    ``_get_task_base``; Postgres: the row lock makes that collapse to "before",
    so it just runs first)."""
    v = client.get(f"{BASE}/{key}").get_json()["version"]
    if app.config["STORAGE_BACKEND"] == "dynamodb":
        storage = app.storage
        orig = storage._get_task_base
        fired = {"done": False}

        def wrapped(slug, ident, **kw):
            out = orig(slug, ident, **kw)
            if not fired["done"]:
                fired["done"] = True
                _in_thread(app, interleave)
            return out
        monkeypatch.setitem(vars(storage), "_get_task_base", wrapped)
    else:
        _in_thread(app, interleave)
    body = {"commit_sha": "b" * 40}
    if agent:
        body["agent"] = agent
    r = client.post(f"{BASE}/{key}/complete", json=body,
                    headers={"If-Match": f'"v{v}"'})
    monkeypatch.undo()
    return r


def test_complete_loser_after_read_is_412_not_409(app, client, project, monkeypatch):
    assert client.post(BASE, json={"title": "t", "key": "C-1"}).status_code == 201

    def winner(c):
        r = c.post(f"{BASE}/C-1/complete", json={"commit_sha": "a" * 40},
                   headers={"If-Match": '"v1"'})
        assert r.status_code == 200, r.get_json()

    r = _loser_complete(app, client, monkeypatch, "C-1", winner)
    assert r.status_code == 412, r.get_json()
    final = client.get(f"{BASE}/C-1").get_json()
    assert final["status"] == "done" and final["version"] == 2
    assert [c["sha"] for c in final["commits"]] == ["a" * 40]


def test_complete_loser_to_release_and_reclaim_is_412_not_lease_not_held(
        app, client, project, monkeypatch):
    """The other outcome BOARDS-PRE-7 changes on DynamoDB: alice completes with
    a current If-Match while her task is released and re-claimed by bob. It
    used to be 409 lease_not_held there; it is 412 on both backends (Postgres
    checks If-Match first under the row lock)."""
    assert client.post(BASE, json={"title": "t", "key": "C-3"}).status_code == 201
    assert client.post(f"{BASE}/claim-next", json={"agent": "alice"}).status_code == 200

    def release_and_reclaim(c):
        assert c.post(f"{BASE}/C-3/release", json={"agent": "alice"}).status_code == 200
        r = c.post(f"{BASE}/claim-next", json={"agent": "bob"})
        assert r.status_code == 200 and r.get_json()["owner"] == "bob", r.get_json()

    r = _loser_complete(app, client, monkeypatch, "C-3", release_and_reclaim,
                        agent="alice")
    assert r.status_code == 412, r.get_json()
    final = client.get(f"{BASE}/C-3").get_json()
    assert final["owner"] == "bob" and final["status"] == "in_progress"
    assert final["commits"] == []


def test_complete_without_if_match_on_done_task_is_still_409(app, client, project):
    """No If-Match: re-completing a finished task stays 409 already_complete."""
    assert client.post(BASE, json={"title": "t", "key": "C-2"}).status_code == 201
    assert client.post(f"{BASE}/C-2/complete", json={"commit_sha": "a" * 40}).status_code == 200
    r = client.post(f"{BASE}/C-2/complete", json={"commit_sha": "b" * 40})
    assert r.status_code == 409 and r.get_json()["code"] == "already_complete"
