"""PORTAL-2: the client portal API (``/api/v1/portal``), on every backend in
``TEST_BACKENDS``.

The world is ``tests/test_client_scoping._world``: project P (client A) with
clients A and B attached; A's effective tasks A-1..A-3, B's B-1..B-3; epic EA
inherits A, epic EB is B's.

* client tokens only: staff, admins and agents get the unknown-URL 404
  (the full walk is ``tests/test_money_isolation.py``);
* the projects list is slugless, re-checks every attachment, and an empty
  list is a 200;
* every read is the client allow-list, confined to the caller's client, and
  anything out of scope is byte-identical to something that does not exist;
* the board takes ``status``/``epic``/``q``/``limit``/``offset``, pages in
  headers, and 422s ``owner``/``priority``/``tag``;
* status history starts when the task became the client's (2a1e9051);
* a comment is always client-visible and authored by the verified caller,
  never the body (L8); an approval is a ``client_approval`` event with the
  verified ``agent_sub`` and changes no task field (H11);
* a client request that calls a raw note or event write is refused before
  anything is written; the client writes re-check the scope inside the write.
"""
from __future__ import annotations

import json
import uuid

import pytest

from app import helpers, scoped_reads as SR
from app.storage.errors import NotFound
from tests.test_client_scoping import (  # noqa: F401  (fixtures)
    G_CLIENT, G_HUMAN, SUB_A, SUB_B, SUB_NONE, _BACKENDS, _build, _patch_jwks, _tok,
    _unknown, _world, jwks, rsa_key, toks,
)

#: The portal read endpoints (``SR.SCOPE_TESTED_ENDPOINTS`` must hold them).
PORTAL_READS = frozenset({
    ("portal.PortalProjects", "GET"), ("portal.PortalProject", "GET"),
    ("portal.PortalTasks", "GET"), ("portal.PortalEpics", "GET"),
    ("portal.PortalTask", "GET"), ("portal.PortalTaskRelations", "GET"),
    ("portal.PortalTaskStatusHistory", "GET"), ("portal.PortalTaskApprovals", "GET"),
    ("portal.PortalBilling", "GET"),  # PORTAL-3, tests/test_portal_billing.py
})
PROBES = frozenset({("probe_rawnote", "POST"), ("probe_rawevent", "POST"),
                    ("probe_getwrite", "GET")})
P = "/api/v1/portal/projects"


@pytest.fixture(scope="module", params=_BACKENDS)
def japp(request):
    a = _build(request.param, enforced=True)
    from flask import current_app, jsonify, request as rq

    def rawnote(slug, task_id):  # a scoped read, then the write WITHOUT the facade
        reads = SR.portal_reads(slug)
        t = reads.get_task(task_id)
        current_app.storage.append_task_note(slug, t.public_id,
                                             {"body": "raw", "visibility": "client"})
        return jsonify(["written"])

    def rawevent(slug, task_id):  # a scoped read, then a forged approval event
        reads = SR.portal_reads(slug)
        t = reads.get_task(task_id)
        current_app.storage.create_event(slug, {"event_type": "client_approval",
                                                "task_key": t.public_id,
                                                "payload": {"decision": "approve"}})
        return jsonify(["written"])

    a.add_url_rule("/api/v1/probe-portal/<slug>/<task_id>/rawnote", "probe_rawnote",
                   rawnote, methods=["POST"])
    a.add_url_rule("/api/v1/probe-portal/<slug>/<task_id>/rawevent", "probe_rawevent",
                   rawevent, methods=["POST"])

    def getwrite(slug, task_id):  # a READ route making a correctly scoped client write
        return jsonify(SR.portal_reads(slug).client_comment(task_id, "from a GET").body)

    a.add_url_rule("/api/v1/probe-portal/<slug>/<task_id>/getwrite", "probe_getwrite",
                   getwrite, methods=["GET"])
    yield a
    a._teardown()


@pytest.fixture
def world(japp, toks):
    c = japp.test_client()
    slug, a, b, ids = _world(c, japp, toks)
    yield c, slug, a, b, ids
    with japp.app_context():
        for sub, cid in ((SUB_A, a), (SUB_B, b)):
            japp.storage.remove_client_member(cid, sub)


@pytest.fixture
def none_tok(rsa_key):
    return _tok(rsa_key, SUB_NONE, [G_CLIENT, G_HUMAN])


def _titles(r):
    assert r.status_code == 200, r.get_data(as_text=True)
    return sorted(t["title"] for t in r.get_json())


def _same_404(r1, r2, a="", b=""):
    assert r1.status_code == r2.status_code == 404, (r1.status_code, r2.status_code)
    assert r1.get_data(as_text=True).replace(a, b) == r2.get_data(as_text=True)


# --------------------------------------------------------------------------- #
# who may call
# --------------------------------------------------------------------------- #
def test_non_client_tokens_get_the_unknown_url_404(world, toks):
    c, slug, _a, _b, ids = world
    for who in ("grantor", "writer"):
        want = _unknown(c, toks[who])
        for url in (P, f"{P}/{slug}", f"{P}/{slug}/tasks", f"{P}/{slug}/tasks/{ids['A-1']}"):
            r = c.get(url, headers=toks[who])
            assert r.status_code == 404 and r.get_data() == want, (who, url)
        r = c.post(f"{P}/{slug}/tasks/{ids['A-1']}/comments", json={"body": "hi"},
                   headers=toks[who])
        assert r.status_code == 404 and r.get_data() == want
    assert c.get(P).status_code == 401


# --------------------------------------------------------------------------- #
# projects
# --------------------------------------------------------------------------- #
def test_projects_list_is_the_clients_attached_projects(world, toks, none_tok, japp):
    c, slug, a, b, _ = world
    r = c.get(P, headers=toks["a"])
    assert r.status_code == 200, r.get_data(as_text=True)
    mine = [p for p in r.get_json() if p["slug"] == slug]
    assert mine == [{"slug": slug, "name": "P", "description": None}]
    # Unlinked client user: an empty list is a 200, not the backstop's 404.
    r = c.get(P, headers=none_tok)
    assert r.status_code == 200 and r.get_json() == []
    # A project the client is not attached to never appears.
    other = f"po-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": other, "name": "O"},
                  headers=toks["grantor"]).status_code == 201
    assert other not in [p["slug"] for p in c.get(P, headers=toks["a"]).get_json()]


def test_projects_list_drops_an_archived_client(world, toks, japp):
    c, slug, a, b, _ = world
    with japp.app_context():
        japp.storage.archive_client(b)
    r = c.get(P, headers=toks["b"])
    assert r.status_code == 200 and r.get_json() == []
    _same_404(c.get(f"{P}/{slug}", headers=toks["b"]),
              c.get(f"{P}/ghost-{slug}", headers=toks["b"]), slug, f"ghost-{slug}")


def test_project_detail_and_no_oracle(world, toks):
    c, slug, *_ = world
    r = c.get(f"{P}/{slug}", headers=toks["a"])
    assert r.status_code == 200 and r.get_json() == {"slug": slug, "name": "P",
                                                     "description": None}
    other = f"po-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": other, "name": "O"},
                  headers=toks["grantor"]).status_code == 201
    ghost = f"gh-{uuid.uuid4().hex[:8]}"
    _same_404(c.get(f"{P}/{other}", headers=toks["a"]),
              c.get(f"{P}/{ghost}", headers=toks["a"]), other, ghost)


# --------------------------------------------------------------------------- #
# the board
# --------------------------------------------------------------------------- #
def test_board_is_confined_and_allow_listed(world, toks):
    c, slug, *_ = world
    r = c.get(f"{P}/{slug}/tasks", headers=toks["a"])
    assert _titles(r) == ["a needle", "plain", "under B's epic"]
    keys = {k for row in r.get_json() for k in row}
    assert keys <= {"public_id", "epic_key", "title", "description", "status",
                    "status_entered_at", "created_at", "updated_at", "completed_at"}
    assert _titles(c.get(f"{P}/{slug}/tasks", headers=toks["b"])) == [
        "b needle", "b one", "b three"]
    # The misconfigured client token that also carries admin is still confined.
    assert _titles(c.get(f"{P}/{slug}/tasks", headers=toks["a_admin"])) == [
        "a needle", "plain", "under B's epic"]


def test_client_task_views_carry_no_durations_and_no_pre_hand_over_creation(
        world, toks, japp):
    """Human decision 2026-11-21 "clip both": no ``status_seconds`` on any client
    task view, and ``created_at`` never earlier than the hand-over."""
    c, slug, a, _b, ids = world
    with japp.app_context():
        t = japp.storage.get_task(slug, "B-3")
        japp.storage.update_task(slug, "B-3", {"client_id": a}, str(t.version))
        handed = japp.storage.get_task(slug, "B-3")
    board = c.get(f"{P}/{slug}/tasks", headers=toks["a"]).get_json()
    detail = c.get(f"{P}/{slug}/tasks/{ids['B-3']}", headers=toks["a"]).get_json()
    for row in board + [detail]:
        assert "status_seconds" not in row
    (row,) = [r for r in board if r["public_id"] == ids["B-3"]]
    assert row["created_at"] == detail["created_at"]
    from datetime import datetime, timezone

    def dt(v):
        d = datetime.fromisoformat(v) if isinstance(v, str) else v
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    assert dt(detail["created_at"]) > dt(t.created_at)  # raised to the hand-over
    assert dt(handed.created_at) == dt(t.created_at)    # staff still see creation


def test_board_filters_and_paging(world, toks):
    c, slug, *_ = world
    url = f"{P}/{slug}/tasks"
    assert _titles(c.get(url, query_string={"q": "needle"}, headers=toks["a"])) == ["a needle"]
    assert _titles(c.get(url, query_string={"status": "blocked"}, headers=toks["a"])) == [
        "plain", "under B's epic"]
    assert _titles(c.get(url, query_string={"epic": "EA"}, headers=toks["a"])) == ["a needle"]
    _same_404(c.get(url, query_string={"epic": "EB"}, headers=toks["a"]),
              c.get(url, query_string={"epic": "EZ"}, headers=toks["a"]), "EB", "EZ")
    r = c.get(url, query_string={"limit": 2}, headers=toks["a"])
    assert r.status_code == 200 and len(r.get_json()) == 2
    assert r.headers["X-Has-More"] == "true" and r.headers["X-Total-Count"] == "3"
    assert "offset=2" in r.headers["Link"]
    assert c.get(url, query_string={"offset": 2 ** 63}, headers=toks["a"]).status_code == 422
    for bad in ("owner", "priority", "tag"):
        r = c.get(url, query_string={bad: "x"}, headers=toks["a"])
        assert r.status_code == 422, bad
        assert r.get_json()["errors"]["query"] == {bad: ["Unknown field."]}
    # There is no client filter: naming another client changes nothing.
    assert len(c.get(url, query_string={"client": str(uuid.uuid4())},
                     headers=toks["a"]).get_json()) == 3


def test_epics_are_the_clients_only(world, toks):
    c, slug, *_ = world
    r = c.get(f"{P}/{slug}/epics", headers=toks["a"])
    assert r.status_code == 200
    assert [e["key"] for e in r.get_json()] == ["EA"]
    assert {k for e in r.get_json() for k in e} <= {"public_id", "key", "title", "description"}
    assert [e["key"] for e in c.get(f"{P}/{slug}/epics", headers=toks["b"]).get_json()] == ["EB"]


# --------------------------------------------------------------------------- #
# one task
# --------------------------------------------------------------------------- #
def test_task_detail_client_notes_only_and_no_oracle(world, toks):
    c, slug, _a, _b, ids = world
    r = c.get(f"{P}/{slug}/tasks/{ids['A-1']}", headers=toks["a"])
    assert r.status_code == 200
    body = r.get_json()
    assert [n["body"] for n in body["notes"]] == ["note on A-1"]
    assert "key" not in body and "owner" not in body and "version" not in body
    ghost = str(uuid.uuid4())
    for other in (ids["B-1"], "A-1"):  # another client's task; a key
        _same_404(c.get(f"{P}/{slug}/tasks/{other}", headers=toks["a"]),
                  c.get(f"{P}/{slug}/tasks/{ghost}", headers=toks["a"]), other, ghost)
    assert "ETag" not in r.headers


def test_relations_name_the_other_end_by_public_id(world, toks):
    c, slug, _a, _b, ids = world
    r = c.get(f"{P}/{slug}/tasks/{ids['A-1']}/relations", headers=toks["a"])
    assert r.status_code == 200
    assert [(e["direction"], e["kind"], e["task_id"], e["title"]) for e in r.get_json()] == [
        ("outgoing", "blocks", ids["A-2"], "a needle")]
    assert {k for e in r.get_json() for k in e} == {"direction", "kind", "task_id",
                                                    "created_at", "title"}


def test_status_history_is_the_client_allow_list(world, toks):
    c, slug, _a, _b, ids = world
    r = c.get(f"{P}/{slug}/tasks/{ids['A-1']}/status-history", headers=toks["a"])
    assert r.status_code == 200, r.get_data(as_text=True)
    rows = r.get_json()
    assert [(iv["status"], iv["to_status"]) for iv in rows] == [("todo", "blocked")]
    assert not {"actor_sub", "actor_label"} & {k for iv in rows for k in iv}
    assert r.headers["X-Has-More"] == "false"
    assert c.get(f"{P}/{slug}/tasks/{ids['A-1']}/status-history",
                 query_string={"offset": 100_001}, headers=toks["a"]).status_code == 422
    ghost = str(uuid.uuid4())
    _same_404(c.get(f"{P}/{slug}/tasks/{ids['B-1']}/status-history", headers=toks["a"]),
              c.get(f"{P}/{slug}/tasks/{ghost}/status-history", headers=toks["a"]),
              ids["B-1"], ghost)


def test_status_history_starts_when_the_task_became_the_clients(world, toks, japp):
    """2a1e9051: B-3 was B's (todo -> blocked under B); handed to A, A sees only
    what happened after the hand-over."""
    c, slug, a, _b, ids = world
    with japp.app_context():
        s = japp.storage
        s.set_status(slug, "B-3", "blocked", None, False, None)
        t = s.get_task(slug, "B-3")
        s.update_task(slug, "B-3", {"client_id": a}, str(t.version))
    url = f"{P}/{slug}/tasks/{ids['B-3']}/status-history"
    r = c.get(url, headers=toks["a"])
    assert r.status_code == 200 and r.get_json() == []
    with japp.app_context():
        japp.storage.set_status(slug, "B-3", "in_progress", None, False, None)
    rows = c.get(url, headers=toks["a"]).get_json()
    assert [(iv["status"], iv["to_status"]) for iv in rows] == [("blocked", "in_progress")]
    # Staff still see the whole history.
    staff = c.get(f"/api/v1/projects/{slug}/tasks/B-3/status-history",
                  headers=toks["writer"]).get_json()
    assert len(staff) == 2
    # The straddling interval starts at the hand-over, not when it began.
    assert rows[0]["entered_at"] > staff[1]["entered_at"]


# --------------------------------------------------------------------------- #
# comments
# --------------------------------------------------------------------------- #
def test_comment_is_client_visible_and_verified(world, toks, japp):
    c, slug, _a, _b, ids = world
    url = f"{P}/{slug}/tasks/{ids['A-1']}/comments"
    r = c.post(url, json={"body": "looks good"}, headers=toks["a"])
    assert r.status_code == 201, r.get_data(as_text=True)
    assert set(r.get_json()) == {"body", "created_at", "from_you"} and r.get_json()["from_you"] is True
    with japp.app_context():
        notes = japp.storage.list_task_notes(slug, "A-1")
    mine = [n for n in notes if n.body == "looks good"]
    assert len(mine) == 1
    assert mine[0].author == SUB_A and mine[0].author_label is None
    assert mine[0].visibility == "client"
    # The client (and its colleagues) see it; B does not.
    bodies = [n["body"] for n in c.get(f"{P}/{slug}/tasks/{ids['A-1']}",
                                       headers=toks["a"]).get_json()["notes"]]
    assert "looks good" in bodies


def test_comment_author_is_the_verified_username(world, japp, rsa_key):
    """L8: the stored author is the token's ``username`` when it has one."""
    import time
    import jwt
    from tests.test_membership_roles import AUDIENCE, ISSUER, KID
    c, slug, _a, _b, ids = world
    now = int(time.time())
    t = jwt.encode({"iss": ISSUER, "sub": SUB_A, "username": "client-a-user",
                    "client_id": AUDIENCE, "aud": AUDIENCE, "token_use": "access",
                    "iat": now, "nbf": now - 1, "exp": now + 3600,
                    "cognito:groups": [G_CLIENT, G_HUMAN]},
                   rsa_key, algorithm="RS256", headers={"kid": KID})
    r = c.post(f"{P}/{slug}/tasks/{ids['A-1']}/comments", json={"body": "by name"},
               headers={"Authorization": f"Bearer {t}"})
    assert r.status_code == 201, r.get_data(as_text=True)
    with japp.app_context():
        (n,) = [n for n in japp.storage.list_task_notes(slug, "A-1") if n.body == "by name"]
    assert n.author == "client-a-user" and n.author_label is None


def test_comment_takes_no_author_or_visibility_from_the_body(world, toks):
    c, slug, _a, _b, ids = world
    url = f"{P}/{slug}/tasks/{ids['A-1']}/comments"
    for extra in ({"author": "studio-lead"}, {"visibility": "internal"},
                  {"author_label": "x"}):
        r = c.post(url, json={"body": "x", **extra}, headers=toks["a"])
        assert r.status_code == 422, extra
    assert c.post(url, json={"body": ""}, headers=toks["a"]).status_code == 422
    assert c.post(url, json={}, headers=toks["a"]).status_code == 422


def test_a_hand_over_hides_the_previous_clients_notes(world, toks, japp):
    """Security P1 (gate round 1): B's portal comment and a client note the
    studio wrote to B stay with B after the task is handed to A."""
    c, slug, a, _b, ids = world
    url = f"{P}/{slug}/tasks/{ids['B-3']}"
    assert c.post(f"{url}/comments", json={"body": "B-SECRET budget"},
                  headers=toks["b"]).status_code == 201
    with japp.app_context():
        s = japp.storage
        s.append_task_note(slug, "B-3", {"body": "Dear B", "author": "x",
                                         "visibility": "client"})
        t = s.get_task(slug, "B-3")
        s.update_task(slug, "B-3", {"client_id": a}, str(t.version))
        s.append_task_note(slug, "B-3", {"body": "Dear A", "author": "x",
                                         "visibility": "client"})
    body = c.get(url, headers=toks["a"]).get_json()
    assert [n["body"] for n in body["notes"]] == ["Dear A"]
    assert "B-SECRET" not in c.get(url, headers=toks["a"]).get_data(as_text=True)


def test_losing_access_mid_session_makes_the_writes_a_404(world, toks, japp):
    """A client archived after its page loaded gets the 404, never a 403."""
    c, slug, _a, b, ids = world
    with japp.app_context():
        japp.storage.archive_client(b)
    ghost = f"gh-{uuid.uuid4().hex[:8]}"
    for path, body in (("comments", {"body": "x"}), ("approvals", {"decision": "approve"})):
        r = c.post(f"{P}/{slug}/tasks/{ids['B-1']}/{path}", json=body, headers=toks["b"])
        g = c.post(f"{P}/{ghost}/tasks/{ids['B-1']}/{path}", json=body, headers=toks["b"])
        _same_404(r, g, slug, ghost)


def test_comment_on_another_clients_task_is_a_missing_task(world, toks, japp):
    c, slug, _a, _b, ids = world
    ghost = str(uuid.uuid4())
    _same_404(c.post(f"{P}/{slug}/tasks/{ids['B-1']}/comments", json={"body": "x"},
                     headers=toks["a"]),
              c.post(f"{P}/{slug}/tasks/{ghost}/comments", json={"body": "x"},
                     headers=toks["a"]), ids["B-1"], ghost)
    with japp.app_context():
        assert not [n for n in japp.storage.list_task_notes(slug, "B-1") if n.body == "x"]


# --------------------------------------------------------------------------- #
# approvals
# --------------------------------------------------------------------------- #
def test_approval_is_an_event_with_the_verified_sub(world, toks, japp):
    c, slug, _a, _b, ids = world
    with japp.app_context():
        before = japp.storage.get_task(slug, "A-2")
    url = f"{P}/{slug}/tasks/{ids['A-2']}/approvals"
    r = c.post(url, json={"decision": "request_changes", "comment": "bigger logo"},
               headers=toks["a"])
    assert r.status_code == 201, r.get_data(as_text=True)
    out = r.get_json()
    assert out["task_id"] == ids["A-2"] and out["decision"] == "request_changes"
    assert out["comment"] == "bigger logo" and out["created_at"]
    assert c.post(url, json={"decision": "approve"}, headers=toks["a"]).status_code == 201
    with japp.app_context():
        after = japp.storage.get_task(slug, "A-2")
        evs = [e for e in japp.storage.list_events(
            slug, {"event_type": SR.CLIENT_APPROVAL_EVENT, "offset": 0, "limit": 50})]
    assert (after.status, after.version) == (before.status, before.version)
    assert sorted(e.payload["decision"] for e in evs) == ["approve", "request_changes"]
    assert {e.agent_sub for e in evs} == {SUB_A} and {e.agent for e in evs} == {None}
    assert {e.task_pubid for e in evs} == {ids["A-2"]}
    assert {e.payload["client_id"] for e in evs} == {_a}


def test_past_sign_offs_are_readable_and_stay_with_the_client(world, toks, japp, rsa_key):
    c, slug, a, b, ids = world
    url = f"{P}/{slug}/tasks/{ids['A-2']}/approvals"
    assert c.get(url, headers=toks["a"]).get_json() == []
    assert c.post(url, json={"decision": "request_changes", "comment": "logo"},
                  headers=toks["a"]).status_code == 201
    assert c.post(url, json={"decision": "approve"}, headers=toks["a"]).status_code == 201
    r = c.get(url, headers=toks["a"])
    assert r.status_code == 200, r.get_data(as_text=True)
    rows = r.get_json()
    assert [x["decision"] for x in rows] == ["approve", "request_changes"]  # newest first
    assert all(x["from_you"] is True and x["task_id"] == ids["A-2"] for x in rows)
    assert set(rows[0]) == {"id", "task_id", "decision", "comment", "created_at", "from_you"}
    assert r.headers["X-Has-More"] == "false"
    page = c.get(url, query_string={"limit": 1}, headers=toks["a"])
    assert [x["decision"] for x in page.get_json()] == ["approve"]
    assert page.headers["X-Has-More"] == "true" and "offset=1" in page.headers["Link"]
    # A colleague at the same client sees them, not as theirs, and not who.
    colleague = str(uuid.uuid4())
    with japp.app_context():
        japp.storage.add_client_member(a, colleague)
    try:
        mate = c.get(url, headers=_tok(rsa_key, colleague, [G_CLIENT, G_HUMAN])).get_json()
        assert [x["from_you"] for x in mate] == [False, False]
    finally:
        with japp.app_context():
            japp.storage.remove_client_member(a, colleague)
    # Handed to client B: B sees none of A's sign-offs.
    with japp.app_context():
        t = japp.storage.get_task(slug, "A-2")
        japp.storage.update_task(slug, "A-2", {"client_id": b}, str(t.version))
    assert c.get(url, headers=toks["b"]).get_json() == []
    ghost = str(uuid.uuid4())
    _same_404(c.get(url, headers=toks["a"]),
              c.get(f"{P}/{slug}/tasks/{ghost}/approvals", headers=toks["a"]), ids["A-2"], ghost)


def test_approval_validation_and_no_oracle(world, toks):
    c, slug, _a, _b, ids = world
    url = f"{P}/{slug}/tasks/{ids['A-2']}/approvals"
    for body in ({"decision": "reject"}, {}, {"decision": "approve", "agent": "x"}):
        assert c.post(url, json=body, headers=toks["a"]).status_code == 422, body
    ghost = str(uuid.uuid4())
    _same_404(c.post(f"{P}/{slug}/tasks/{ids['B-2']}/approvals", json={"decision": "approve"},
                     headers=toks["a"]),
              c.post(f"{P}/{slug}/tasks/{ghost}/approvals", json={"decision": "approve"},
                     headers=toks["a"]), ids["B-2"], ghost)


# --------------------------------------------------------------------------- #
# the guard refuses a write the facade did not make
# --------------------------------------------------------------------------- #
@pytest.fixture
def allow_probes(monkeypatch):
    monkeypatch.setattr(helpers, "CLIENT_ALLOWED_ENDPOINTS",
                        helpers.CLIENT_ALLOWED_ENDPOINTS | PROBES)


def test_a_raw_client_write_is_refused_before_it_is_written(
        world, toks, japp, allow_probes):
    c, slug, _a, _b, ids = world
    base = f"/api/v1/probe-portal/{slug}/{ids['A-1']}"
    assert c.post(f"{base}/rawnote", headers=toks["a"]).status_code == 404
    assert c.post(f"{base}/rawevent", headers=toks["a"]).status_code == 404
    with japp.app_context():
        bodies = [n.body for n in japp.storage.list_task_notes(slug, "A-1")]
        evs = japp.storage.list_events(slug, {"event_type": "client_approval",
                                              "offset": 0, "limit": 50})
    assert "raw" not in bodies and evs == []


def test_a_client_write_from_a_read_route_is_refused(world, toks, japp, allow_probes):
    """Architecture round 2 N1: client writes only from CLIENT_WRITE_ENDPOINTS."""
    c, slug, _a, _b, ids = world
    r = c.get(f"/api/v1/probe-portal/{slug}/{ids['A-1']}/getwrite", headers=toks["a"])
    assert r.status_code == 404
    with japp.app_context():
        assert "from a GET" not in [n.body for n in japp.storage.list_task_notes(slug, "A-1")]


def test_the_events_endpoint_refuses_reserved_client_types(world, toks):
    """Architecture P1-1: a writer cannot forge a client sign-off."""
    c, slug, _a, _b, ids = world
    for et in ("client_approval", "client_anything", "Client_approval", " client_x",
               "CLIENT_APPROVAL"):
        r = c.post(f"/api/v1/projects/{slug}/events",
                   json={"event_type": et, "task_key": "A-1"}, headers=toks["writer"])
        assert r.status_code == 422, (et, r.status_code)
    assert c.post(f"/api/v1/projects/{slug}/events", json={"event_type": "note"},
                  headers=toks["writer"]).status_code == 201


def test_the_portal_is_a_404_without_cognito(japp, monkeypatch):
    """Open mode and API_KEYS mode have no client principals (security P3-4)."""
    c = japp.test_client()
    monkeypatch.setitem(japp.config, "COGNITO_ISSUER", None)
    for keys, hdr in (([], {}), (["k1"], {"Authorization": "Bearer k1"})):
        monkeypatch.setitem(japp.config, "API_KEYS", keys)
        want = c.get(f"/api/v1/no-such-{uuid.uuid4().hex}", headers=hdr)
        for url in (P, f"{P}/x/tasks"):
            r = c.get(url, headers=hdr)
            assert r.status_code == want.status_code == 404, (keys, url)
            assert r.get_data() == want.get_data()


def test_portal_endpoints_are_the_registry():
    assert helpers.PORTAL_CLIENT_ENDPOINTS == PORTAL_READS | SR.CLIENT_WRITE_ENDPOINTS
    assert PORTAL_READS <= SR.SCOPE_TESTED_ENDPOINTS
    assert SR.CLIENT_PROJECT_LIST_ENDPOINTS == {("portal.PortalProjects", "GET")}
    assert not (SR.CLIENT_PROJECT_LIST_ENDPOINTS & SR.CLIENT_UNSCOPED_ENDPOINTS)
