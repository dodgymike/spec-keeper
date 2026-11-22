"""ACCESS-6: client-scoped reads, on every backend in ``TEST_BACKENDS``.

A client-role caller (``spec-clients``) on an attached project sees ONLY the
tasks and epics whose EFFECTIVE client (task ?? epic ?? project) is its own,
decided in the storage adapter before pagination (``client_scope=``), never as
a blueprint post-filter and never from the reader's ``?client=`` filter:

* task list (``q``, ``epic``, ``client`` included), task detail, task notes,
  status history, relations (the OTHER end too), epic list/detail/notes;
* anything out of scope answers byte-identically to a random id (no oracle);
* a visible task under an out-of-scope epic appears ungrouped;
* a task overridden to client B vanishes for A and appears for B;
* every route on the deep-dive §6.3 deny list stays the unknown-URL 404.

None of these routes is on ``helpers.CLIENT_ALLOWED_ENDPOINTS`` yet (H3: clients
see nothing until ACCESS-7's redacted serializers and PORTAL-2's routes land),
so the HTTP tests allow-list them for the test only, the way PORTAL-2 will.
"""
from __future__ import annotations

import json
import uuid

import pytest
from flask import g

from app import helpers
from app.storage.errors import NotFound
from tests.test_membership_roles import (  # noqa: F401  (fixtures)
    G_ADMIN, G_HUMAN, G_WRITE, GRANTOR, _BACKENDS, _build, _patch_jwks, _tok,
    jwks, rsa_key,
)

G_CLIENT = helpers.CLIENT_GROUP
SUB_A, SUB_B, SUB_NONE, WRITER = (str(uuid.uuid4()) for _ in range(4))

#: The scoped read routes, allow-listed for these tests only.
SCOPED = frozenset({
    ("tasks.TasksCollection", "GET"), ("tasks.TaskItem", "GET"),
    ("tasks.TaskNotes", "GET"), ("tasks.TaskRelations", "GET"),
    ("tasks.TaskStatusHistory", "GET"), ("epics.EpicsCollection", "GET"),
    ("epics.EpicItem", "GET"), ("epics.EpicNotes", "GET"),
})


@pytest.fixture(scope="module", params=_BACKENDS)
def japp(request):
    a = _build(request.param, enforced=True)
    yield a
    a._teardown()


@pytest.fixture
def toks(rsa_key):
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        "writer": _tok(rsa_key, WRITER, [G_WRITE, G_HUMAN]),
        "a": _tok(rsa_key, SUB_A, [G_CLIENT, G_HUMAN]),
        "b": _tok(rsa_key, SUB_B, [G_CLIENT, G_HUMAN]),
        # Misconfigured: client A's user ALSO carries the admin group.
        "a_admin": _tok(rsa_key, SUB_A, [G_CLIENT, G_ADMIN, G_WRITE, G_HUMAN]),
    }


@pytest.fixture
def allow(monkeypatch):
    monkeypatch.setattr(helpers, "CLIENT_ALLOWED_ENDPOINTS",
                        helpers.CLIENT_ALLOWED_ENDPOINTS | SCOPED)


def _world(c, japp, toks):
    """Project P (client A) with clients A and B attached:

    ========  ==========  ===============  =========
    key       epic        own override     effective
    ========  ==========  ===============  =========
    A-1       -           -                A
    A-2       EA          -                A   ("needle")
    A-3       EB          A                A   (epic hidden from A)
    B-1       EB          -                B
    B-2       EA          B                B   ("needle")
    B-3       -           B                B
    ========  ==========  ===============  =========
    """
    slug = f"cs-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": slug, "name": "P"},
                  headers=toks["grantor"]).status_code == 201
    assert c.post(f"/api/v1/projects/{slug}/members",
                  json={"principal_sub": WRITER, "role": "writer"},
                  headers=toks["grantor"]).status_code == 201
    s = japp.storage
    with japp.app_context():
        a = s.create_client({"name": f"A-{slug}", "currency": "EUR"}).public_id
        b = s.create_client({"name": f"B-{slug}", "currency": "EUR"}).public_id
        for cid in (a, b):
            s.attach_client(slug, cid)
        s.update_project(slug, {"client_id": a})
        s.create_epic(slug, {"key": "EA", "title": "Epic A"})
        s.create_epic(slug, {"key": "EB", "title": "Epic B", "client_id": b})
        spec = [("A-1", None, None, "plain"), ("A-2", "EA", None, "a needle"),
                ("A-3", "EB", a, "under B's epic"), ("B-1", "EB", None, "b one"),
                ("B-2", "EA", b, "b needle"), ("B-3", None, b, "b three")]
        ids = {}
        for key, epic, own, title in spec:
            data = {"key": key, "title": title}
            if epic:
                data["epic_key"] = epic
            if own:
                data["client_id"] = own
            ids[key] = s.create_task(slug, data).public_id
        for src, dst, kind in (("A-1", "A-2", "blocks"), ("A-1", "B-1", "blocks"),
                               ("B-3", "A-1", "relates"), ("B-1", "B-2", "relates")):
            s.add_relation(slug, src, dst, kind)
        # ACCESS-7: a client sees client-visible notes only; each entity also
        # carries an internal note that must never reach a client.
        for key in ("A-1", "B-1"):
            s.append_task_note(slug, key, {"body": f"note on {key}", "author": "x",
                                           "visibility": "client"})
            s.append_task_note(slug, key, {"body": f"internal on {key}", "author": "x"})
        for key in ("EA", "EB"):
            s.append_epic_note(slug, key, {"body": f"note on {key}", "author": "x",
                                           "visibility": "client"})
            s.append_epic_note(slug, key, {"body": f"internal on {key}", "author": "x"})
        for key in ("A-1", "A-3", "B-1"):
            s.set_status(slug, key, "blocked", None, False, None)
        s.add_client_member(a, SUB_A)
        s.add_client_member(b, SUB_B)
    return slug, a, b, ids


@pytest.fixture
def world(japp, toks):
    c = japp.test_client()
    slug, a, b, ids = _world(c, japp, toks)
    yield c, slug, a, b, ids
    with japp.app_context():
        for sub, cid in ((SUB_A, a), (SUB_B, b)):
            japp.storage.remove_client_member(cid, sub)


#: ACCESS-7: a client's task rows carry no ``key`` (ClientTaskOut), so the
#: tests name a client row by its title (unique in ``_world``).
_KEY_BY_TITLE = {"plain": "A-1", "a needle": "A-2", "under B's epic": "A-3",
                 "b one": "B-1", "b needle": "B-2", "b three": "B-3"}


def _key(t):
    return t["key"] if "key" in t else _KEY_BY_TITLE[t["title"]]


def _keys(resp):
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return sorted(_key(t) for t in resp.get_json())


def _unknown(c, headers):
    r = c.get(f"/api/v1/no-such-route-{uuid.uuid4().hex}", headers=headers)
    assert r.status_code == 404
    return r.get_data()


# --------------------------------------------------------------------------- #
# lists: confined before pagination
# --------------------------------------------------------------------------- #
def test_task_list_is_confined_to_the_effective_client(world, toks, allow):
    c, slug, a, b, _ = world
    url = f"/api/v1/projects/{slug}/tasks"
    assert _keys(c.get(url, headers=toks["a"])) == ["A-1", "A-2", "A-3"]
    assert _keys(c.get(url, headers=toks["b"])) == ["B-1", "B-2", "B-3"]
    # The misconfigured admin-carrying client token is confined the same way.
    assert _keys(c.get(url, headers=toks["a_admin"])) == ["A-1", "A-2", "A-3"]
    # Staff are unaffected.
    assert len(_keys(c.get(url, headers=toks["writer"]))) == 6


def test_task_list_filters_narrow_the_scope_and_never_widen_it(world, toks, allow):
    c, slug, a, b, _ = world
    url = f"/api/v1/projects/{slug}/tasks"
    assert _keys(c.get(url, query_string={"q": "needle"}, headers=toks["a"])) == ["A-2"]
    assert _keys(c.get(url, query_string={"q": "needle"}, headers=toks["b"])) == ["B-2"]
    # ?client= naming ANOTHER client is never confinement: it narrows to nothing.
    assert _keys(c.get(url, query_string={"client": b}, headers=toks["a"])) == []
    assert _keys(c.get(url, query_string={"client": a}, headers=toks["a"])) == [
        "A-1", "A-2", "A-3"]
    assert _keys(c.get(url, query_string={"status": "blocked"}, headers=toks["a"])) == [
        "A-1", "A-3"]
    assert _keys(c.get(url, query_string={"epic": "EA"}, headers=toks["a"])) == ["A-2"]
    # B's epic is not A's: filtering by it is the missing-epic 404, byte for byte.
    out = c.get(url, query_string={"epic": "EB"}, headers=toks["a"])
    ghost = c.get(url, query_string={"epic": "EZ"}, headers=toks["a"])
    assert out.status_code == ghost.status_code == 404
    assert out.get_data(as_text=True) == ghost.get_data(as_text=True).replace("EZ", "EB")


def test_total_count_and_paging_describe_the_scoped_set(world, toks, allow):
    """Filtered before pagination: X-Total-Count / X-Has-More / Link never
    count another client's rows."""
    c, slug, *_ = world
    url = f"/api/v1/projects/{slug}/tasks"
    r = c.get(url, query_string={"limit": 2}, headers=toks["a"])
    assert r.headers["X-Total-Count"] == "3" and r.headers["X-Has-More"] == "true"
    assert len(r.get_json()) == 2
    r2 = c.get(url, query_string={"limit": 2, "offset": 2}, headers=toks["a"])
    assert r2.headers["X-Total-Count"] == "3" and r2.headers["X-Has-More"] == "false"
    assert len(r2.get_json()) == 1
    w = c.get(url, query_string={"limit": 2}, headers=toks["writer"])
    assert w.headers["X-Total-Count"] == "6"


def test_a_task_under_an_out_of_scope_epic_appears_ungrouped(world, toks, allow):
    c, slug, _, _, ids = world
    rows = {_key(t): t for t in c.get(f"/api/v1/projects/{slug}/tasks",
                                       headers=toks["a"]).get_json()}
    assert rows["A-3"]["epic_key"] is None and rows["A-2"]["epic_key"] == "EA"
    one = c.get(f"/api/v1/projects/{slug}/tasks/{ids['A-3']}", headers=toks["a"]).get_json()
    assert one["epic_key"] is None
    hist = c.get(f"/api/v1/projects/{slug}/tasks/{ids['A-3']}/status-history",
                 headers=toks["a"]).get_json()
    assert hist and all(iv["epic_key"] is None for iv in hist)
    # Staff still see the grouping.
    staff = c.get(f"/api/v1/projects/{slug}/tasks/A-3", headers=toks["writer"]).get_json()
    assert staff["epic_key"] == "EB"


def test_epics_are_confined_to_the_effective_client(world, toks, allow):
    c, slug, *_ = world
    base = f"/api/v1/projects/{slug}/epics"
    assert [e["key"] for e in c.get(base, headers=toks["a"]).get_json()] == ["EA"]
    assert [e["key"] for e in c.get(base, headers=toks["b"]).get_json()] == ["EB"]
    assert c.get(f"{base}/EA", headers=toks["a"]).status_code == 200
    notes = c.get(f"{base}/EA/notes", headers=toks["a"]).get_json()
    assert [n["body"] for n in notes] == ["note on EA"]


def test_relations_hide_an_edge_whose_other_end_is_out_of_scope(world, toks, allow):
    c, slug, _, _, ids = world
    rel = c.get(f"/api/v1/projects/{slug}/tasks/{ids['A-1']}/relations", headers=toks["a"])
    assert rel.status_code == 200
    # 21c38083: a client is given the other end by public id, never its key.
    assert [(e["direction"], e["task_id"]) for e in rel.get_json()] == [
        ("outgoing", ids["A-2"])]
    staff = c.get(f"/api/v1/projects/{slug}/tasks/A-1/relations", headers=toks["writer"])
    assert len(staff.get_json()) == 3


def test_notes_and_history_of_an_in_scope_task(world, toks, allow):
    c, slug, _, _, ids = world
    a1 = ids["A-1"]
    notes = c.get(f"/api/v1/projects/{slug}/tasks/{a1}/notes", headers=toks["a"]).get_json()
    assert [n["body"] for n in notes] == ["note on A-1"]
    hist = c.get(f"/api/v1/projects/{slug}/tasks/{a1}/status-history", headers=toks["a"])
    assert hist.status_code == 200 and len(hist.get_json()) == 1


# --------------------------------------------------------------------------- #
# no existence oracle: out of scope == random id, byte for byte
# --------------------------------------------------------------------------- #
_PER_TASK = ("", "/notes", "/relations", "/status-history")


@pytest.mark.parametrize("suffix", _PER_TASK)
@pytest.mark.parametrize("who", ["a", "a_admin"])
def test_out_of_scope_task_is_byte_identical_to_a_random_id(world, toks, allow, suffix, who):
    c, slug, _, _, ids = world
    for out_ident, ghost in ((ids["B-1"], str(uuid.uuid4())), ("B-1", "Z-9")):
        assert len(out_ident) == len(ghost)
        r_out = c.get(f"/api/v1/projects/{slug}/tasks/{out_ident}{suffix}", headers=toks[who])
        r_ghost = c.get(f"/api/v1/projects/{slug}/tasks/{ghost}{suffix}", headers=toks[who])
        assert r_out.status_code == r_ghost.status_code == 404, r_out.get_data(as_text=True)
        assert r_out.get_data() == r_ghost.get_data().replace(
            ghost.encode(), out_ident.encode())
        assert sorted(r_out.headers.items()) == sorted(r_ghost.headers.items())
        # ...and the very same public id IS there for its own client (a key
        # is never a client ident, ACCESS-7: 404 for its own client too).
        own = c.get(f"/api/v1/projects/{slug}/tasks/{out_ident}{suffix}", headers=toks["b"])
        assert own.status_code == (200 if out_ident == ids["B-1"] else 404)


@pytest.mark.parametrize("suffix", ["", "/notes"])
def test_out_of_scope_epic_is_byte_identical_to_a_random_key(world, toks, allow, suffix):
    c, slug, *_ = world
    r_out = c.get(f"/api/v1/projects/{slug}/epics/EB{suffix}", headers=toks["a"])
    r_ghost = c.get(f"/api/v1/projects/{slug}/epics/EZ{suffix}", headers=toks["a"])
    assert r_out.status_code == r_ghost.status_code == 404
    assert r_out.get_data() == r_ghost.get_data().replace(b"EZ", b"EB")
    assert sorted(r_out.headers.items()) == sorted(r_ghost.headers.items())
    assert c.get(f"/api/v1/projects/{slug}/epics/EB{suffix}",
                 headers=toks["b"]).status_code == 200


def test_unlinked_client_sees_nothing(world, toks, allow, rsa_key):
    """A client-group token with no client_members link gets the missing-project
    404 on every scoped read (ACCESS-5 gate), never an unconfined read."""
    c, slug, *_ = world
    none = _tok(rsa_key, SUB_NONE, [G_CLIENT, G_HUMAN])
    for path in ("tasks", "tasks/A-1", "epics", "epics/EA"):
        assert c.get(f"/api/v1/projects/{slug}/{path}", headers=none).status_code == 404


# --------------------------------------------------------------------------- #
# the override moves the task between clients
# --------------------------------------------------------------------------- #
def test_task_overridden_to_b_vanishes_for_a_and_appears_for_b(world, toks, allow, japp):
    c, slug, a, b, ids = world
    url = f"/api/v1/projects/{slug}/tasks/{ids['A-1']}"
    assert c.get(url, headers=toks["a"]).status_code == 200
    assert c.get(url, headers=toks["b"]).status_code == 404
    with japp.app_context():
        japp.storage.update_task(slug, "A-1", {"client_id": b}, None)
    assert c.get(url, headers=toks["a"]).status_code == 404
    assert c.get(url, headers=toks["b"]).status_code == 200
    lst = f"/api/v1/projects/{slug}/tasks"
    assert "A-1" not in _keys(c.get(lst, headers=toks["a"]))
    assert "A-1" in _keys(c.get(lst, headers=toks["b"]))
    # The relation A-1 -> A-2 now crosses clients: neither side lists it.
    rel = c.get(f"/api/v1/projects/{slug}/tasks/{ids['A-2']}/relations", headers=toks["a"])
    assert rel.get_json() == []


# --------------------------------------------------------------------------- #
# deny list (BOARDS_DEEPDIVE §6.3) and the fail-closed scope helper
# --------------------------------------------------------------------------- #
_DENIED = ("/events", "/notes", "/changes", "/changes/head", "/export", "/chain-runs",
           "/decisions", "/agents", "/reservations", "/counters", "/locks",
           "/jira-config")


def test_deny_list_stays_the_unknown_url_404(world, toks, allow):
    c, slug, *_ = world
    want = _unknown(c, toks["a"])
    paths = ["/api/v1/projects/heads"] + [f"/api/v1/projects/{slug}{p}" for p in _DENIED]
    for p in paths:
        r = c.get(p, headers=toks["a"])
        assert r.status_code == 404 and r.get_data() == want, (p, r.status_code)
    # Each denied path is a real route, and off even the test allow-list.
    denied = {"/api/v1/projects/heads"} | {f"/api/v1/projects/<slug>{p}" for p in _DENIED}
    found = {rule.rule: rule.endpoint for rule in c.application.url_map.iter_rules()
             if rule.rule in denied}
    assert set(found) == denied
    for endpoint in found.values():
        assert (endpoint, "GET") not in helpers.CLIENT_ALLOWED_ENDPOINTS


def test_no_scoped_read_route_is_allow_listed_in_production():
    """H3 / ACCESS-5: these routes join the real allow-list only with ACCESS-7's
    redacted serializers and PORTAL-2."""
    assert not (SCOPED & helpers.CLIENT_ALLOWED_ENDPOINTS)


def test_client_read_scope_fails_closed(japp):
    from flask import request
    key = helpers._CLIENT_SCOPE_ENV
    cid = str(uuid.uuid4())
    with japp.app_context():                            # one OUTER app context
        with japp.test_request_context("/"):
            g.cognito_claims = {"sub": SUB_A, "cognito:groups": [G_CLIENT]}
            with pytest.raises(NotFound):
                helpers.client_read_scope("p")          # the gate never ran
            request.environ[key] = {"other": str(uuid.uuid4())}
            with pytest.raises(NotFound):
                helpers.client_read_scope("p")          # ran for another project
            request.environ[key] = {"p": None}
            with pytest.raises(NotFound):
                helpers.client_read_scope("p")
            request.environ[key] = {"p": cid, "q": "x"}
            assert helpers.client_read_scope("p") == cid
            assert helpers.client_read_scope("q") == "x"  # one entry per slug
            g.cognito_claims = {"sub": WRITER, "cognito:groups": [G_WRITE]}
            assert helpers.client_read_scope("p") is None  # staff: unconfined
        # A later request in the same outer context inherits nothing.
        with japp.test_request_context("/"):
            g.cognito_claims = {"sub": SUB_A, "cognito:groups": [G_CLIENT]}
            with pytest.raises(NotFound):
                helpers.client_read_scope("p")


# --------------------------------------------------------------------------- #
# storage contract, both adapters
# --------------------------------------------------------------------------- #
def test_storage_scope_contract(world, japp):
    _, slug, a, b, ids = world
    s = japp.storage
    flt = {"offset": 0, "limit": 100}
    with japp.app_context():
        page = s.list_tasks_page(slug, flt, client_scope=a)
        assert sorted(t.key for t in page.items) == ["A-1", "A-2", "A-3"] and page.total == 3
        assert sorted(t.key for t in s.list_tasks(slug, flt, client_scope=b)) == [
            "B-1", "B-2", "B-3"]
        assert s.list_tasks_page(slug, {**flt, "client": b}, client_scope=a).total == 0
        assert len(s.list_tasks_page(slug, flt).items) == 6           # unscoped
        nobody = str(uuid.uuid4())                                    # no such client
        assert s.list_tasks_page(slug, flt, client_scope=nobody).total == 0
        assert s.list_epics(slug, client_scope=nobody) == []
        for ident in ("B-1", ids["B-1"]):
            with pytest.raises(NotFound) as e:
                s.get_task(slug, ident, client_scope=a)
            assert str(e.value) == f"Task '{ident}' not found."
            for fn in (s.list_task_notes, s.list_relations):
                with pytest.raises(NotFound) as e:
                    fn(slug, ident, client_scope=a)
                assert str(e.value) == f"Task '{ident}' not found."
        with pytest.raises(NotFound) as e:
            s.get_epic(slug, "EB", client_scope=a)
        assert str(e.value) == "Epic 'EB' not found."
        with pytest.raises(NotFound):
            s.list_epic_notes(slug, "EB", client_scope=a)
        # Status history confines by the task itself, not only via get_task.
        for pubid in (ids["B-1"], str(uuid.uuid4())):
            with pytest.raises(NotFound) as e:
                s.list_task_status_intervals(slug, pubid, client_scope=a)
            assert str(e.value) == f"Task '{pubid}' not found."
        assert s.list_task_status_intervals(slug, ids["B-1"], client_scope=b)
        assert s.get_task(slug, "A-3", client_scope=a).epic_key is None
        assert s.get_task(slug, "A-3").epic_key == "EB"
        ivs = s.list_task_status_intervals(slug, ids["A-3"], client_scope=a)
        assert ivs and all(iv.epic_key is None for iv in ivs)
        assert all(iv.epic_key == "EB"
                   for iv in s.list_task_status_intervals(slug, ids["A-3"]))
        assert json.dumps(sorted(e.key for e in s.list_epics(slug))) == '["EA", "EB"]'
