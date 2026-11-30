"""TIME-4: the timer and time-entry routes (``app/blueprints/timers.py``).

Who may do what, on both backends (``TEST_BACKENDS``):

* a HUMAN member (``spec-humans`` + a membership) starts, stops, reads, books,
  edits and deletes their OWN time without billing (human decision 2026-11-16);
* anyone else's entries need billing on the project: a member without it sees
  only their own, naming another person is the missing-project 404, and another
  person's entry id answers exactly like a missing one;
* agents (no ``spec-humans``), global admins without a membership and human
  non-members get the missing-project 404 on every project route; ``/me/timer``
  is the caller's own running timer and answers an agent 403;
* ``API_KEYS`` callers carry no person: 401;
* the caller can never name the principal or the ``source``.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import helpers
from tests.test_membership_roles import (
    G_ADMIN, G_READ, G_WRITE, GRANTOR, KID, _BACKENDS, _build, _tok,
)

G_HUMAN = "spec-humans"
STAFF, STAFF2, MANAGER, READER, AGENT, OUTSIDER = (str(uuid.uuid4()) for _ in range(6))


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _patch_jwks(monkeypatch, rsa_key):
    algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    k = algo.to_jwk(rsa_key.public_key(), as_dict=True)
    k.update({"kid": KID, "use": "sig", "alg": "RS256"})
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: {"keys": [k]})
    helpers._reset_jwks_cache()
    yield
    helpers._reset_jwks_cache()


@pytest.fixture
def h(rsa_key):
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        "staff": _tok(rsa_key, STAFF, [G_WRITE, G_HUMAN]),
        "staff2": _tok(rsa_key, STAFF2, [G_WRITE, G_HUMAN]),
        "manager": _tok(rsa_key, MANAGER, [G_WRITE, G_HUMAN]),
        # Role reader, writer GROUP: the membership role is what refuses a start.
        "reader": _tok(rsa_key, READER, [G_WRITE, G_HUMAN]),
        # An admin agent: global admin + admin membership, NOT human.
        "agent": _tok(rsa_key, AGENT, [G_ADMIN]),
        # The staff member's own membership, signed in without the human marker.
        "staff_agent": _tok(rsa_key, STAFF, [G_WRITE]),
        "outsider": _tok(rsa_key, OUTSIDER, [G_WRITE, G_HUMAN]),
        # A human global admin with no membership.
        "human_admin": _tok(rsa_key, str(uuid.uuid4()), [G_ADMIN, G_HUMAN]),
    }


@pytest.fixture(params=_BACKENDS)
def tapp(request):
    # Not named ``app``: conftest's autouse cleaner would take it for the session app.
    a = _build(request.param, enforced=True)
    yield a
    a._teardown()


@pytest.fixture
def c(tapp):
    return tapp.test_client()


def _project(c, h):
    slug = f"time-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": slug, "name": "T"},
                  headers=h["grantor"]).status_code == 201
    for sub, role in ((STAFF, "staff"), (STAFF2, "staff"), (MANAGER, "manager"),
                      (READER, "reader"), (AGENT, "admin")):
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": role}, headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    return slug


def _task(c, h, slug, title="t"):
    r = c.post(f"/api/v1/projects/{slug}/tasks", json={"title": title}, headers=h["manager"])
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


@pytest.fixture
def slug(c, h):
    return _project(c, h)


def _start(c, h, slug, task, who="staff", **body):
    return c.post(f"/api/v1/projects/{slug}/tasks/{task}/timer", json=body, headers=h[who])


def _manual(c, h, slug, task, who="staff", hours_ago=3, minutes=30):
    s = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    r = c.post(f"/api/v1/projects/{slug}/time-entries", headers=h[who], json={
        "task_id": task, "started_at": s.isoformat(),
        "ended_at": (s + timedelta(minutes=minutes)).isoformat(), "note": "n"})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _missing_project(c, h, slug):
    ghost = "ghost-" + uuid.uuid4().hex[:8]
    r = c.get(f"/api/v1/projects/{ghost}/tasks", headers=h["grantor"])
    assert r.status_code == 404
    return r.get_data().replace(ghost.encode(), slug.encode())


# --------------------------------------------------------------------------- #
# start / stop / my timer
# --------------------------------------------------------------------------- #
def test_staff_start_is_idempotent_per_task_and_shows_in_my_timer(c, h, slug):
    task = _task(c, h, slug)
    r = _start(c, h, slug, task)
    assert r.status_code == 201, r.get_json()
    e = r.get_json()
    assert e["principal_sub"] == STAFF and e["ended_at"] is None and e["source"] == "manual"
    assert e["task_id"] == task and e["project"] == slug and e["locked"] is False
    assert r.headers["ETag"] == f'"v{e["version"]}"'
    again = _start(c, h, slug, task)
    assert again.status_code == 200 and again.get_json()["id"] == e["id"]
    mine = c.get("/api/v1/me/timer", headers=h["staff"])
    assert mine.status_code == 200 and mine.get_json()["running"]["id"] == e["id"]
    assert c.get("/api/v1/me/timer", headers=h["staff2"]).get_json() == {"running": None}


def test_start_elsewhere_is_409_with_my_entry_then_switch(c, h, slug):
    t1, t2 = _task(c, h, slug), _task(c, h, slug)
    first = _start(c, h, slug, t1).get_json()
    r = _start(c, h, slug, t2)
    assert r.status_code == 409
    body = r.get_json()
    assert body["code"] == "timer_running" and body["entry"]["id"] == first["id"]
    r = _start(c, h, slug, t2, switch=True)
    assert r.status_code == 201 and r.get_json()["task_id"] == t2
    old = c.get(f"/api/v1/projects/{slug}/time-entries/{first['id']}", headers=h["staff"])
    assert old.get_json()["ended_at"] is not None


def test_start_honours_idempotency_key(c, h, slug):
    t1, t2 = _task(c, h, slug), _task(c, h, slug)
    hk = {**h["staff"], "Idempotency-Key": "k-1"}
    a = c.post(f"/api/v1/projects/{slug}/tasks/{t1}/timer", json={}, headers=hk)
    b = c.post(f"/api/v1/projects/{slug}/tasks/{t1}/timer", json={}, headers=hk)
    assert a.status_code == b.status_code == 201
    assert a.get_json()["id"] == b.get_json()["id"]
    assert b.headers["ETag"] == a.headers["ETag"]  # the replay carries it too
    # The key is scoped by person and task: another task is a real start (409).
    assert c.post(f"/api/v1/projects/{slug}/tasks/{t2}/timer", json={},
                  headers=hk).status_code == 409
    # Another person sending the same key gets their OWN entry, never a replay.
    other = c.post(f"/api/v1/projects/{slug}/tasks/{t1}/timer", json={},
                   headers={**h["staff2"], "Idempotency-Key": "k-1"})
    assert other.status_code == 201
    assert other.get_json()["principal_sub"] == STAFF2
    assert other.get_json()["id"] != a.get_json()["id"]


def test_stop_is_own_only_and_idempotent(c, h, slug):
    task = _task(c, h, slug)
    e = _start(c, h, slug, task).get_json()
    url = f"/api/v1/projects/{slug}/time-entries/{e['id']}/stop"
    missing = c.post(f"/api/v1/projects/{slug}/time-entries/{uuid.uuid4()}/stop",
                     headers=h["staff2"])
    for who in ("staff2", "manager"):  # billing does not let you stop another's timer
        r = c.post(url, headers=h[who])
        assert r.status_code == 404 and r.get_data() == missing.get_data(), who
    r1 = c.post(url, headers=h["staff"])
    assert r1.status_code == 200 and r1.get_json()["ended_at"] is not None
    r2 = c.post(url, headers=h["staff"])
    assert r2.status_code == 200 and r2.get_json()["ended_at"] == r1.get_json()["ended_at"]
    assert c.get("/api/v1/me/timer", headers=h["staff"]).get_json() == {"running": None}


def test_body_cannot_name_the_person_or_source(c, h, slug):
    task = _task(c, h, slug)
    for body in ({"principal_sub": STAFF2}, {"source": "auto"}, {"actor_kind": "human"}):
        assert _start(c, h, slug, task, **body).status_code == 422, body
    for extra in ({"principal_sub": STAFF2}, {"source": "auto"}, {"project": "x"}):
        s = datetime.now(timezone.utc) - timedelta(hours=2)
        r = c.post(f"/api/v1/projects/{slug}/time-entries", headers=h["staff"], json={
            "task_id": task, "started_at": s.isoformat(),
            "ended_at": (s + timedelta(minutes=5)).isoformat(), **extra})
        assert r.status_code == 422, extra


# --------------------------------------------------------------------------- #
# who is refused
# --------------------------------------------------------------------------- #
def test_agents_admins_and_outsiders_get_the_missing_project_404(c, h, slug):
    task = _task(c, h, slug)
    entry = _manual(c, h, slug, task)
    want = _missing_project(c, h, slug)
    routes = [
        ("post", f"/api/v1/projects/{slug}/tasks/{task}/timer", {}),
        ("post", f"/api/v1/projects/{slug}/time-entries/{entry['id']}/stop", None),
        ("get", f"/api/v1/projects/{slug}/time-entries", None),
        ("post", f"/api/v1/projects/{slug}/time-entries", {"task_id": task}),
        ("get", f"/api/v1/projects/{slug}/time-entries/{entry['id']}", None),
        ("patch", f"/api/v1/projects/{slug}/time-entries/{entry['id']}", {"note": "x"}),
        ("delete", f"/api/v1/projects/{slug}/time-entries/{entry['id']}", None),
    ]
    for who in ("agent", "staff_agent", "outsider", "human_admin"):
        for method, url, body in routes:
            r = getattr(c, method)(url, json=body, headers=h[who])
            assert r.status_code == 404, (who, method, url, r.get_json())
            assert r.get_data() == want, (who, method, url)
    # Nothing was written or changed by any of them.
    assert c.get(f"/api/v1/projects/{slug}/time-entries/{entry['id']}",
                 headers=h["staff"]).get_json()["version"] == entry["version"]


def test_my_timer_refuses_agents_and_needs_a_token(c, h):
    assert c.get("/api/v1/me/timer").status_code == 401
    assert c.post("/api/v1/me/timer/stop").status_code == 401
    for who in ("agent", "staff_agent"):
        r = c.get("/api/v1/me/timer", headers=h[who])
        assert r.status_code == 403 and b"running" not in r.get_data(), who


def test_reader_member_reads_own_but_cannot_start(c, h, slug):
    task = _task(c, h, slug)
    assert _start(c, h, slug, task, who="reader").status_code == 404
    r = c.get(f"/api/v1/projects/{slug}/time-entries", headers=h["reader"])
    assert r.status_code == 200 and r.get_json() == []


@pytest.mark.parametrize("backend", _BACKENDS)
def test_open_mode_has_no_person(backend):
    app = _build(backend, enforced=False, cognito=False)
    try:
        c = app.test_client()
        assert c.post("/api/v1/projects", json={"slug": "to", "name": "T"}).status_code == 201
        t = c.post("/api/v1/projects/to/tasks", json={"title": "t"}).get_json()["public_id"]
        assert c.post(f"/api/v1/projects/to/tasks/{t}/timer", json={}).status_code == 401
        assert c.get("/api/v1/projects/to/time-entries").status_code == 401
        assert c.get("/api/v1/me/timer").status_code == 401
        assert c.post("/api/v1/me/timer/stop").status_code == 401
    finally:
        app._teardown()


def test_guard_fails_closed_when_membership_cannot_be_read(tapp, c, h, slug, monkeypatch):
    from app.storage.errors import BackendUnavailable
    task = _task(c, h, slug)

    def boom(*a, **kw):
        raise BackendUnavailable("down")
    monkeypatch.setattr(tapp.storage, "get_membership", boom)
    assert _start(c, h, slug, task).status_code == 503
    assert c.get(f"/api/v1/projects/{slug}/time-entries", headers=h["staff"]).status_code == 503


@pytest.mark.parametrize("backend", _BACKENDS)
def test_api_keys_mode_has_no_person(backend):
    app = _build(backend, enforced=False, cognito=False, api_keys=["k1"])
    try:
        c = app.test_client()
        hk = {"Authorization": "Bearer k1"}
        assert c.post("/api/v1/projects", json={"slug": "tk", "name": "T"},
                      headers=hk).status_code == 201
        t = c.post("/api/v1/projects/tk/tasks", json={"title": "t"},
                   headers=hk).get_json()["public_id"]
        assert c.post(f"/api/v1/projects/tk/tasks/{t}/timer", json={},
                      headers=hk).status_code == 401
        assert c.get("/api/v1/projects/tk/time-entries", headers=hk).status_code == 401
        assert c.get("/api/v1/me/timer", headers=hk).status_code == 401
        assert c.post("/api/v1/me/timer/stop", headers=hk).status_code == 401
    finally:
        app._teardown()


# --------------------------------------------------------------------------- #
# lists
# --------------------------------------------------------------------------- #
def test_staff_list_is_own_only_and_billing_sees_everyone(c, h, slug):
    task = _task(c, h, slug)
    mine = _manual(c, h, slug, task, "staff")
    theirs = _manual(c, h, slug, task, "staff2", hours_ago=4)
    url = f"/api/v1/projects/{slug}/time-entries"
    assert [e["id"] for e in c.get(url, headers=h["staff"]).get_json()] == [mine["id"]]
    assert [e["id"] for e in c.get(f"{url}?task_id={task}",
                                   headers=h["staff"]).get_json()] == [mine["id"]]
    # Naming anyone else without billing: the missing-project 404.
    r = c.get(f"{url}?principal_sub={STAFF2}", headers=h["staff"])
    assert r.status_code == 404 and r.get_data() == _missing_project(c, h, slug)
    assert c.get(f"{url}?principal_sub={STAFF}", headers=h["staff"]).status_code == 200
    every = c.get(url, headers=h["manager"])
    assert every.headers["X-Total-Count"] == "2"
    assert [e["id"] for e in every.get_json()] == [theirs["id"], mine["id"]]
    one = c.get(f"{url}?principal_sub={STAFF2}", headers=h["manager"]).get_json()
    assert [e["id"] for e in one] == [theirs["id"]]
    by_task = c.get(f"{url}?task_id={task}", headers=h["manager"]).get_json()
    assert {e["id"] for e in by_task} == {mine["id"], theirs["id"]}


def test_list_range_is_bounded_and_paginated(c, h, slug):
    task = _task(c, h, slug)
    ids = [_manual(c, h, slug, task, hours_ago=10 - i, minutes=5)["id"] for i in range(3)]
    url = f"/api/v1/projects/{slug}/time-entries"
    now = datetime.now(timezone.utc)
    too_long = {"start": (now - timedelta(days=400)).isoformat(), "end": now.isoformat()}
    assert c.get(url, query_string=too_long, headers=h["staff"]).status_code == 422
    backwards = {"start": now.isoformat(), "end": (now - timedelta(days=1)).isoformat()}
    assert c.get(url, query_string=backwards, headers=h["staff"]).status_code == 422
    naive = {"start": "2026-01-01T00:00:00"}
    assert c.get(url, query_string=naive, headers=h["staff"]).status_code == 422
    p1 = c.get(f"{url}?limit=2", headers=h["staff"])
    assert [e["id"] for e in p1.get_json()] == ids[:2]
    assert p1.headers["X-Has-More"] == "true"
    # Follow Link verbatim (clients never compute the offset).
    nxt = p1.headers["Link"].split(">")[0].lstrip("<")
    p2 = c.get(nxt, headers=h["staff"])
    assert p2.status_code == 200, p2.get_json()
    assert [e["id"] for e in p2.get_json()] == ids[2:] and p2.headers["X-Has-More"] == "false"


def test_same_start_time_orders_by_id_on_both_lists(c, h, slug):
    task = _task(c, h, slug)
    s = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=5)
    url = f"/api/v1/projects/{slug}/time-entries"
    ids = []
    for _ in range(3):
        r = c.post(url, headers=h["staff"], json={
            "task_id": task, "started_at": s.isoformat(),
            "ended_at": (s + timedelta(minutes=1)).isoformat()})
        assert r.status_code == 201
        ids.append(r.get_json()["id"])
    assert [e["id"] for e in c.get(url, headers=h["staff"]).get_json()] == sorted(ids)
    assert [e["id"] for e in c.get(f"{url}?task_id={task}",
                                   headers=h["staff"]).get_json()] == sorted(ids)


def test_deleted_tasks_entries_stay_listable_by_uuid(c, h, slug):
    task = _task(c, h, slug)
    e = _manual(c, h, slug, task)
    assert c.delete(f"/api/v1/projects/{slug}/tasks/{task}",
                    headers=h["manager"]).status_code in (200, 204)
    rows = c.get(f"/api/v1/projects/{slug}/time-entries?task_id={task}",
                 headers=h["staff"]).get_json()
    assert [r["id"] for r in rows] == [e["id"]]


def test_principal_filter_is_validated_on_both_list_paths(c, h, slug):
    task = _task(c, h, slug)
    url = f"/api/v1/projects/{slug}/time-entries"
    for q in ("principal_sub=a%23b", f"principal_sub=a%23b&task_id={task}"):
        assert c.get(f"{url}?{q}", headers=h["manager"]).status_code == 422, q


# --------------------------------------------------------------------------- #
# one entry: owner, or billing
# --------------------------------------------------------------------------- #
def test_entry_get_patch_delete_owner_or_billing(c, h, slug):
    task = _task(c, h, slug)
    e = _manual(c, h, slug, task)
    url = f"/api/v1/projects/{slug}/time-entries/{e['id']}"
    missing_url = f"/api/v1/projects/{slug}/time-entries/{uuid.uuid4()}"
    missing = c.get(missing_url, headers=h["staff2"])
    assert missing.status_code == 404
    for method in ("get", "patch", "delete"):
        r = getattr(c, method)(url, json={"note": "x"} if method == "patch" else None,
                               headers=h["staff2"])
        assert r.status_code == 404 and r.get_data() == missing.get_data(), method
    got = c.get(url, headers=h["staff"])
    assert got.status_code == 200 and got.headers["ETag"] == f'"v{e["version"]}"'
    # Stale If-Match: 412, nothing written.
    r = c.patch(url, json={"note": "y"}, headers={**h["staff"], "If-Match": '"v999"'})
    assert r.status_code == 412
    r = c.patch(url, json={"note": "mine"}, headers={**h["staff"], "If-Match": f'"v{e["version"]}"'})
    assert r.status_code == 200 and r.get_json()["note"] == "mine"
    v = r.get_json()["version"]
    assert v > e["version"]
    # An edit can never re-open a finished entry.
    assert c.patch(url, json={"ended_at": None}, headers=h["staff"]).status_code == 409
    # Billing edits another person's entry.
    r = c.patch(url, json={"note": "by manager"}, headers=h["manager"])
    assert r.status_code == 200 and r.get_json()["principal_sub"] == STAFF
    assert c.delete(url, headers={**h["manager"], "If-Match": '"v1"'}).status_code == 412
    assert c.delete(url, headers=h["manager"]).status_code == 204
    assert c.get(url, headers=h["staff"]).status_code == 404


def test_entry_if_match_accepts_weak_etag(c, h, slug):
    """A proxy-weakened ``W/"v<n>"`` echoed back matches; ``W/`` is case-sensitive."""
    task = _task(c, h, slug)
    e = _manual(c, h, slug, task)
    url = f"/api/v1/projects/{slug}/time-entries/{e['id']}"
    v = e["version"]
    r = c.patch(url, json={"note": "stale"}, headers={**h["staff"], "If-Match": 'W/"v999"'})
    assert r.status_code == 412
    r = c.patch(url, json={"note": "lower"}, headers={**h["staff"], "If-Match": f'w/"v{v}"'})
    assert r.status_code == 412
    assert c.get(url, headers=h["staff"]).get_json()["version"] == v
    r = c.patch(url, json={"note": "weak"}, headers={**h["staff"], "If-Match": f'W/"v{v}"'})
    assert r.status_code == 200 and r.get_json()["note"] == "weak"
    v = r.get_json()["version"]
    assert c.delete(url, headers={**h["staff"], "If-Match": 'W/"v999"'}).status_code == 412
    assert c.delete(url, headers={**h["staff"], "If-Match": f'w/"v{v}"'}).status_code == 412
    assert c.get(url, headers=h["staff"]).status_code == 200
    assert c.delete(url, headers={**h["staff"], "If-Match": f'W/"v{v}"'}).status_code == 204
    assert c.get(url, headers=h["staff"]).status_code == 404


def test_entry_if_match_forms_pinned(c, h, slug):
    """Pin the accepted/rejected If-Match spellings (strong forms unchanged)."""
    task = _task(c, h, slug)
    e = _manual(c, h, slug, task)
    url = f"/api/v1/projects/{slug}/time-entries/{e['id']}"
    v = e["version"]
    for bad in ('W/W/"v1"', "*", '"vabc"'):
        r = c.patch(url, json={"note": "x"}, headers={**h["staff"], "If-Match": bad})
        assert r.status_code == 412, bad
        assert "If-Match does not match the current version." in r.get_data(as_text=True), bad
    # Strong, bare, unprefixed, weak-unquoted and whitespace-padded forms all match.
    for form in ('"v{n}"', "v{n}", '"{n}"', "W/v{n}", ' W/"v{n}" '):
        r = c.patch(url, json={"note": f"n{v}"}, headers={**h["staff"], "If-Match": form.format(n=v)})
        assert r.status_code == 200, form
        v = r.get_json()["version"]


def test_manual_entry_rules(c, h, slug):
    task = _task(c, h, slug)
    e = _manual(c, h, slug, task)
    assert e["source"] == "edit" and e["principal_sub"] == STAFF and e["ended_at"]
    now = datetime.now(timezone.utc)
    url = f"/api/v1/projects/{slug}/time-entries"
    for s, en in ((now - timedelta(hours=1), now - timedelta(hours=2)),   # ends before start
                  (now, now + timedelta(hours=1)),                          # future
                  (now - timedelta(days=7, seconds=1), now)):               # > 7 days
        r = c.post(url, headers=h["staff"], json={
            "task_id": task, "started_at": s.isoformat(), "ended_at": en.isoformat()})
        assert r.status_code == 422, r.get_json()
    r = c.post(url, headers=h["staff"], json={
        "task_id": str(uuid.uuid4()), "started_at": (now - timedelta(hours=1)).isoformat(),
        "ended_at": now.isoformat()})
    assert r.status_code == 404


def test_deleting_my_running_entry_frees_my_timer(c, h, slug):
    task = _task(c, h, slug)
    e = _start(c, h, slug, task).get_json()
    assert c.delete(f"/api/v1/projects/{slug}/time-entries/{e['id']}",
                    headers=h["staff"]).status_code == 204
    assert c.get("/api/v1/me/timer", headers=h["staff"]).get_json() == {"running": None}
    assert _start(c, h, slug, task).status_code == 201


def test_removing_a_member_stops_their_timer_and_hides_the_project(c, h, slug):
    """cfd836f3 (human decision 2026-11-19): removal stops the person's running
    timer on that project in the same transaction; afterwards they see nothing
    of the project, ``/me/timer`` included. A billing holder still sees the
    closed entry."""
    task = _task(c, h, slug)
    e = _start(c, h, slug, task).get_json()
    assert c.delete(f"/api/v1/projects/{slug}/members/{STAFF}",
                    headers=h["grantor"]).status_code in (200, 204)
    assert c.get("/api/v1/me/timer", headers=h["staff"]).get_json() == {"running": None}
    assert c.post("/api/v1/me/timer/stop", headers=h["staff"]).get_json() == {"stopped": None}
    assert c.get(f"/api/v1/projects/{slug}/time-entries",
                 headers=h["staff"]).status_code == 404
    closed = c.get(f"/api/v1/projects/{slug}/time-entries/{e['id']}", headers=h["manager"])
    assert closed.status_code == 200 and closed.get_json()["ended_at"] is not None


def test_a_manager_removal_stops_the_timer_too(c, h, slug):
    task = _task(c, h, slug)
    e = _start(c, h, slug, task).get_json()
    assert c.delete(f"/api/v1/projects/{slug}/members/{STAFF}",
                    headers=h["manager"]).status_code == 204
    assert c.get("/api/v1/me/timer", headers=h["staff"]).get_json() == {"running": None}
    got = c.get(f"/api/v1/projects/{slug}/time-entries/{e['id']}", headers=h["manager"])
    assert got.get_json()["ended_at"] is not None


def test_a_removed_person_cannot_start_again(c, h, slug):
    task = _task(c, h, slug)
    assert c.delete(f"/api/v1/projects/{slug}/members/{STAFF}",
                    headers=h["grantor"]).status_code == 204
    r = _start(c, h, slug, task)
    assert r.status_code == 404
    assert r.get_data() == _missing_project(c, h, slug)


def test_start_refuses_when_the_membership_goes_after_the_guard(tapp, c, h, slug,
                                                                 monkeypatch):
    """The route's start is member-checked IN the write (``require_member``):
    a removal landing between the guard's read and the start is a 404, and no
    timer runs."""
    task = _task(c, h, slug)
    real = tapp.storage.start_timer

    def start_after_removal(*a, **kw):
        assert kw.get("require_member") is True
        tapp.storage.remove_member(slug, STAFF)
        return real(*a, **kw)

    monkeypatch.setattr(tapp.storage, "start_timer", start_after_removal)
    assert _start(c, h, slug, task).status_code == 404
    monkeypatch.undo()
    with tapp.app_context():
        assert tapp.storage.get_running_timer(STAFF) is None


def test_a_timer_in_a_left_project_is_hidden_but_stoppable(tapp, c, h, slug):
    """A running entry in a project the caller is not a member of (one that
    slipped past the removal) shows nothing of that project: ``/me/timer``,
    the 409 and ``/me/timer/stop`` all say ``hidden`` and nothing else."""
    task = _task(c, h, slug)
    with tapp.app_context():   # storage allows a non-member's timer; the route never does
        hidden = tapp.storage.start_timer(slug, task, principal_sub=OUTSIDER,
                                          actor_kind="human").result
    mine = c.get("/api/v1/me/timer", headers=h["outsider"])
    assert mine.status_code == 200 and mine.get_json() == {"running": None, "hidden": True}
    other = _project(c, h)
    assert c.post(f"/api/v1/projects/{other}/members", headers=h["grantor"],
                  json={"principal_sub": OUTSIDER, "role": "staff"}).status_code == 201
    t2 = _task(c, h, other)
    r = _start(c, h, other, t2, who="outsider")
    assert r.status_code == 409
    body = r.get_json()
    assert body["code"] == "timer_running" and body["hidden"] is True and "entry" not in body
    for leak in (slug.encode(), task.encode(), hidden.public_id.encode()):
        for resp in (mine, r):
            assert leak not in resp.get_data()
    stop = c.post("/api/v1/me/timer/stop", headers=h["outsider"])
    assert stop.status_code == 200 and stop.get_json() == {"stopped": None, "hidden": True}
    with tapp.app_context():
        assert tapp.storage.get_time_entry(slug, hidden.public_id).ended_at is not None
    assert c.get("/api/v1/me/timer", headers=h["outsider"]).get_json() == {"running": None}
    assert _start(c, h, other, t2, who="outsider").status_code == 201


def test_a_global_admins_auto_timer_outside_their_memberships_stays_visible(
        rsa_key, tapp, c, h, slug):
    """Before aa9c96e0, TIME-5 started a timer for a human global admin who
    moved a task in a project they are not a member of (they read every
    project); such a timer may still be running. ``hidden`` is "cannot see the
    project", not "not a member": it stays visible to them."""
    admin_sub = str(uuid.uuid4())
    admin = _tok(rsa_key, admin_sub, [G_ADMIN, G_HUMAN])
    task = _task(c, h, slug)
    with tapp.app_context():   # what TIME-5's auto-start writes for them
        e = tapp.storage.start_timer(slug, task, principal_sub=admin_sub,
                                     actor_kind="human", source="auto").result
    mine = c.get("/api/v1/me/timer", headers=admin).get_json()
    assert "hidden" not in mine and mine["running"]["id"] == e.public_id
    r = c.post("/api/v1/me/timer/stop", headers=admin).get_json()
    assert "hidden" not in r and r["stopped"]["id"] == e.public_id


def test_timer_running_409_fails_closed_when_visibility_cannot_be_read(
        tapp, c, h, slug, monkeypatch):
    """A storage error inside the 409 handler cannot reach the 503 handler:
    it degrades to ``hidden`` (never the entry, never a 500)."""
    from app.storage.errors import BackendUnavailable
    t1, t2 = _task(c, h, slug), _task(c, h, slug)
    assert _start(c, h, slug, t1).status_code == 201

    def boom(slug_):
        raise BackendUnavailable("x")

    monkeypatch.setattr(helpers, "caller_can_see_project", boom)
    r = _start(c, h, slug, t2)
    assert r.status_code == 409
    body = r.get_json()
    assert body["code"] == "timer_running" and body["hidden"] is True and "entry" not in body


def test_the_hidden_stop_never_names_a_project_that_vanished(tapp, c, h, slug,
                                                            monkeypatch):
    """The project (or entry) goes between the read and the stop: the storage
    404 names the slug, so the hidden branch swallows it (security P2)."""
    from app.storage.errors import NotFound
    task = _task(c, h, slug)
    with tapp.app_context():
        tapp.storage.start_timer(slug, task, principal_sub=OUTSIDER, actor_kind="human")

    def vanished(*a, **kw):
        raise NotFound(f"Project '{slug}' not found.")

    monkeypatch.setattr(tapp.storage, "stop_timer", vanished)
    r = c.post("/api/v1/me/timer/stop", headers=h["outsider"])
    assert r.status_code == 200 and r.get_json() == {"stopped": None, "hidden": True}
    assert slug.encode() not in r.get_data()


def test_a_member_only_movers_auto_start_loses_to_a_removal_end_to_end(
        tapp, c, h, slug, monkeypatch):
    """Real JWT, isolation ON, nothing about the predicate patched: a staff
    member's move into in_progress starts their timer; when their removal
    lands inside the move, the move commits and no timer starts (reliability
    and reviewer P3: the real in-transaction membership check)."""
    import threading
    import time
    task = _task(c, h, slug)
    r = c.post(f"/api/v1/projects/{slug}/tasks/{task}/status",
               json={"status": "in_progress"}, headers=h["staff"])
    assert r.status_code == 200, r.get_json()
    run = c.get("/api/v1/me/timer", headers=h["staff"]).get_json()["running"]
    assert run["task_id"] == task and run["source"] == "auto"
    assert c.post(f"/api/v1/projects/{slug}/tasks/{task}/status",
                  json={"status": "todo"}, headers=h["staff"]).status_code == 200
    storage = tapp.storage
    if tapp._backend == "dynamodb":
        real = storage._timer_status_actions

        def remove_first(*a, **kw):
            monkeypatch.setattr(storage, "_timer_status_actions", real)
            storage.remove_member(slug, STAFF)
            return real(*a, **kw)

        monkeypatch.setattr(storage, "_timer_status_actions", remove_first)
        r = c.post(f"/api/v1/projects/{slug}/tasks/{task}/status",
                   json={"status": "in_progress"}, headers=h["staff"])
    else:
        import sqlalchemy as sa

        from app.extensions import db
        from app.models import Project, ProjectMember
        from tests.test_member_removal_timer import _hold_until_a_lock_waiter
        deleted, waited = threading.Event(), []

        def remove_slowly():
            with tapp.app_context():
                pid = db.session.execute(
                    sa.select(Project.id).where(Project.slug == slug)).scalar_one()
                db.session.execute(sa.delete(ProjectMember).where(
                    ProjectMember.project_id == pid,
                    ProjectMember.principal_sub == STAFF))
                deleted.set()
                waited.append(_hold_until_a_lock_waiter())   # the move is blocked on us
                db.session.commit()

        t = threading.Thread(target=remove_slowly)
        t.start()
        assert deleted.wait(10)
        r = c.post(f"/api/v1/projects/{slug}/tasks/{task}/status",
                   json={"status": "in_progress"}, headers=h["staff"])
        t.join(10)
        assert waited == [True]   # the move really waited on the lock
    assert r.status_code == 200, r.get_json()
    with tapp.app_context():
        assert storage.get_membership(slug, STAFF) is None
        assert storage.get_running_timer(STAFF) is None


def test_a_spec_readers_person_can_stop_but_not_start(rsa_key, c, h, slug):
    """A global move to ``spec-readers`` must not leave a timer the person
    cannot stop: ``POST /me/timer/stop`` needs only ``read``; nothing else
    that writes does."""
    task = _task(c, h, slug)
    e = _start(c, h, slug, task).get_json()
    demoted = _tok(rsa_key, STAFF, [G_READ, G_HUMAN])
    assert c.get("/api/v1/me/timer", headers=demoted).get_json()["running"]["id"] == e["id"]
    assert _start(c, h, slug, task, who="staff").status_code == 200   # still running
    assert c.post(f"/api/v1/projects/{slug}/tasks/{task}/timer", json={},
                  headers=demoted).status_code == 403
    assert c.post(f"/api/v1/projects/{slug}/time-entries/{e['id']}/stop",
                  headers=demoted).status_code == 403
    r = c.post("/api/v1/me/timer/stop", headers=demoted)
    assert r.status_code == 200 and r.get_json()["stopped"]["id"] == e["id"]
    assert r.get_json()["stopped"]["ended_at"] is not None
    # Still a person only: a reader-group token without the human marker is 403.
    agent_reader = _tok(rsa_key, STAFF, [G_READ])
    assert c.post("/api/v1/me/timer/stop", headers=agent_reader).status_code == 403


def test_me_timer_stop_touches_only_my_timer(c, h, slug):
    t1, t2 = _task(c, h, slug), _task(c, h, slug)
    mine = _start(c, h, slug, t1).get_json()
    theirs = _start(c, h, slug, t2, who="staff2").get_json()
    # A billing manager stopping "their" timer stops nothing of anyone else's.
    assert c.post("/api/v1/me/timer/stop", headers=h["manager"]).get_json() == {"stopped": None}
    assert c.post("/api/v1/me/timer/stop", headers=h["staff"]).get_json()["stopped"]["id"] == mine["id"]
    assert c.get("/api/v1/me/timer", headers=h["staff2"]).get_json()["running"]["id"] == theirs["id"]
    for who in ("agent", "staff_agent"):
        r = c.post("/api/v1/me/timer/stop", headers=h[who])
        assert r.status_code == 403 and b"stopped" not in r.get_data()


# --------------------------------------------------------------------------- #
# aa9c96e0 (human decision 2026-11-19): automatic timers start ONLY for members
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("who,enforced", [("human_admin", True),   # global admin
                                          ("human_admin", False),
                                          ("outsider", False)])    # isolation off
def test_a_non_member_mover_moves_the_task_but_starts_no_timer(tapp, c, h, slug,
                                                               who, enforced):
    """Real JWT, nothing patched: a verified human who is not a member of the
    project -- a global ``spec-admins`` person, or anyone while isolation is
    off -- may move a task into ``in_progress`` (200), but no timer starts.
    A member's move on the same task still starts theirs."""
    task = _task(c, h, slug)
    old = tapp.config["PROJECT_ISOLATION_ENFORCED"]
    tapp.config["PROJECT_ISOLATION_ENFORCED"] = enforced
    try:
        r = c.post(f"/api/v1/projects/{slug}/tasks/{task}/status",
                   json={"status": "in_progress"}, headers=h[who])
        assert r.status_code == 200, r.get_json()
        assert r.get_json()["status"] == "in_progress"
        assert c.get("/api/v1/me/timer", headers=h[who]).get_json() == {"running": None}
        with tapp.app_context():
            assert tapp.storage.list_task_time_entries(slug, task) == []
    finally:
        tapp.config["PROJECT_ISOLATION_ENFORCED"] = old
    assert c.post(f"/api/v1/projects/{slug}/tasks/{task}/status",
                  json={"status": "todo"}, headers=h["staff"]).status_code == 200
    assert c.post(f"/api/v1/projects/{slug}/tasks/{task}/status",
                  json={"status": "in_progress"}, headers=h["staff"]).status_code == 200
    run = c.get("/api/v1/me/timer", headers=h["staff"]).get_json()["running"]
    assert run["task_id"] == task and run["source"] == "auto"
