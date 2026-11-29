"""SPRINT-8: the ``?sprint=`` filter on the task and epic lists and
``GET /sprints/{key}/items``, on both backends (``SPRINTS_DEEPDIVE.md`` §4.5,
§5.1, §5.2). On DynamoDB a sprint filter reads the sprint's base-table
pointers (ConsistentRead) and batch-gets only those task items.
"""
from __future__ import annotations

import pytest

from app.storage import keys as K
from app.storage.errors import InvalidInput

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _plan(app, *keys):
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    for k in keys:
        _call(app, "create_sprint", SLUG, {
            "key": k, "name": f"Sprint {k}", "start_date": "2027-01-04",
            "end_date": "2027-01-15", "milestone": "M1"})


def _titles(r):
    assert r.status_code == 200, r.get_json()
    return [t["title"] for t in r.get_json()]


@pytest.fixture
def board(app, client, project):
    _plan(app, "S1", "S10", "S2")
    made = {}
    for title, sprint, status in (("a", "S1", "todo"), ("b", "S1", "done"), ("c", "S10", "todo"),
                                  ("d", None, "todo"), ("e", "backlog", "todo")):
        body = {"title": title, "status": status}
        if sprint:
            body["sprint"] = sprint
        r = client.post(f"{API}/tasks", json=body)
        assert r.status_code == 201, r.get_json()
        made[title] = r.get_json()
    return made


def test_task_list_sprint_filter(app, client, board):
    assert _titles(client.get(f"{API}/tasks?sprint=S1")) == ["a", "b"]
    assert _titles(client.get(f"{API}/tasks?sprint=S10")) == ["c"]     # S1 never matches S10
    assert _titles(client.get(f"{API}/tasks?sprint=none")) == ["d"]
    assert _titles(client.get(f"{API}/tasks?sprint=backlog")) == ["e"]
    assert _titles(client.get(f"{API}/tasks?sprint=S1&status=done")) == ["b"]
    assert _titles(client.get(f"{API}/tasks?sprint=S2")) == []
    sid = _call(app, "get_sprint", SLUG, "S1").public_id
    assert _titles(client.get(f"{API}/tasks?sprint={sid}")) == ["a", "b"]
    r = client.get(f"{API}/tasks?sprint=S1&limit=1")
    assert _titles(r) == ["a"] and r.headers["X-Has-More"] == "true"
    assert r.headers["X-Total-Count"] == "2" and "sprint=S1" in r.headers["Link"]
    assert _titles(client.get(f"{API}/tasks?sprint=S1&limit=1&offset=1")) == ["b"]
    rows = client.get(f"{API}/tasks?sprint=S1").get_json()
    assert "notes" not in rows[0] and rows[0]["sprint"] == "S1"


def test_active_filter(app, client, board):
    assert _titles(client.get(f"{API}/tasks?sprint=active")) == []   # none active
    _call(app, "start_sprint", SLUG, "S1")
    assert _titles(client.get(f"{API}/tasks?sprint=active")) == ["a", "b"]


def test_filter_errors(app, client, board):
    assert client.get(f"{API}/tasks?sprint=nope").status_code == 404
    assert client.get(f"{API}/tasks?sprint=a%23b").status_code == 422
    assert client.get(f"{API}/tasks?sprint=").status_code == 422


def test_filter_follows_moves_and_ignores_stale_pointers(app, client, board):
    a = board["a"]["public_id"]
    client.patch(f"{API}/tasks/{a}", json={"sprint": "S2"})
    assert _titles(client.get(f"{API}/tasks?sprint=S1")) == ["b"]
    assert _titles(client.get(f"{API}/tasks?sprint=S2")) == ["a"]
    client.delete(f"{API}/tasks/{board['b']['public_id']}")
    assert _titles(client.get(f"{API}/tasks?sprint=S1")) == []
    if app._backend == "dynamodb":
        # A stale pointer (drift, L7) never makes a task a member.
        app._dynamo_table.put_item(Item={
            "PK": K.pk(SLUG), "SK": K.sprint_item_sk("S1", "task", a), "type": "sprint_item",
            "project_public_id": _call(app, "get_project", SLUG).public_id,
            "entity_type": "task", "entity_pubid": a, "sprint_key": "S1"})
        assert _titles(client.get(f"{API}/tasks?sprint=S1")) == []


def test_reserved_keys(app, project):
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    for k in ("none", "active", "None", "ACTIVE", "backlog"):
        with pytest.raises(InvalidInput):
            _call(app, "create_sprint", SLUG, {"key": k, "name": "x", "milestone": "M1",
                                               "start_date": "2027-01-04",
                                               "end_date": "2027-01-15"})


def test_epic_list_sprint_filter(app, client, board):
    client.post(f"{API}/epics", json={"key": "E1", "title": "e1", "sprints": ["S1", "S2"]})
    client.post(f"{API}/epics", json={"key": "E2", "title": "e2", "sprints": ["S10"]})
    client.post(f"{API}/epics", json={"key": "E3", "title": "e3"})
    keys = lambda r: [e["key"] for e in r.get_json()]
    assert keys(client.get(f"{API}/epics?sprint=S1")) == ["E1"]
    assert keys(client.get(f"{API}/epics?sprint=S10")) == ["E2"]
    assert keys(client.get(f"{API}/epics")) == ["E1", "E2", "E3"]
    assert client.get(f"{API}/epics?sprint=nope").status_code == 404


def test_sprint_items(app, client, board):
    r = client.get(f"{API}/sprints/S1/items")
    assert _titles(r) == ["a", "b"] and r.headers["X-Total-Count"] == "2"
    assert _titles(client.get(f"{API}/sprints/S1/items?status=todo")) == ["a"]
    r = client.get(f"{API}/sprints/S1/items?limit=1")
    assert _titles(r) == ["a"] and r.headers["X-Has-More"] == "true" and "kind=task" in r.headers["Link"]
    assert _titles(client.get(f"{API}/sprints/backlog/items")) == ["e"]
    client.post(f"{API}/epics", json={"key": "E1", "title": "e1", "sprints": ["S1"]})
    r = client.get(f"{API}/sprints/S1/items?kind=epic")
    assert r.status_code == 200 and [e["key"] for e in r.get_json()] == ["E1"]
    assert r.get_json()[0]["sprints"] == ["S1"]
    assert client.get(f"{API}/sprints/S1/items?kind=epic&status=todo").status_code == 422
    assert client.get(f"{API}/sprints/nope/items").status_code == 404
    sid = _call(app, "get_sprint", SLUG, "S10").public_id
    assert _titles(client.get(f"{API}/sprints/{sid}/items")) == ["c"]


def test_dynamo_sprint_filter_never_reads_the_task_collection(app, client, board):
    """§4.5: on DynamoDB a sprint filter is pointers + BatchGetItem, never the
    whole TASK# Query. Counted on a PRIVATE adapter (the shared one is never
    patched)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB read shape")
    reader = type(app.storage)(table=app.storage.table_name)
    seen = []
    real = reader._query

    def flat(c):
        if hasattr(c, "get_expression"):
            return " ".join(flat(v) for v in c.get_expression()["values"])
        return str(getattr(c, "name", c))

    def spy(**kw):
        seen.append(flat(kw.get("KeyConditionExpression")))
        return real(**kw)
    reader._query = spy
    with app.app_context():
        page = reader.list_tasks_page(SLUG, {"sprint": "S1", "limit": 10, "offset": 0})
    assert [t.title for t in page.items] == ["a", "b"]
    assert not any("TASK#" in s for s in seen), seen
    assert any("SPITEM#S1#T#" in s for s in seen), seen


def test_client_cannot_filter_on_sprint(app):
    from werkzeug.exceptions import HTTPException

    from app import helpers
    assert "sprint" in helpers.CLIENT_DENIED_TASK_FILTERS
    with app.test_request_context():
        with pytest.raises(HTTPException) as ei:
            helpers.reject_client_task_filters("11111111-1111-4111-8111-111111111111",
                                               {"sprint": "S1"})
    assert ei.value.code == 422
    assert not any(ep.startswith("sprints.") for ep, _m in helpers.CLIENT_ALLOWED_ENDPOINTS)


# --------------------------------------------------------------------------- #
# gate fixes
# --------------------------------------------------------------------------- #
def test_epic_filters_are_read_after_write_and_take_keywords(app, client, board):
    """data-reviewer P1/P2-3: strongly consistent on both; `none`/`active` as
    on the task list."""
    client.post(f"{API}/epics", json={"key": "E1", "title": "e1"})
    client.post(f"{API}/epics", json={"key": "E2", "title": "e2"})
    assert client.post(f"{API}/epics/E1/sprints", json={"sprint": "S1"}).status_code == 200
    keys = lambda r: [e["key"] for e in r.get_json()]
    assert keys(client.get(f"{API}/sprints/S1/items?kind=epic")) == ["E1"]
    assert keys(client.get(f"{API}/epics?sprint=S1")) == ["E1"]
    assert keys(client.get(f"{API}/epics?sprint=none")) == ["E2"]
    assert keys(client.get(f"{API}/epics?sprint=active")) == []
    _call(app, "start_sprint", SLUG, "S1")
    assert keys(client.get(f"{API}/epics?sprint=active")) == ["E1"]


def test_legacy_keyword_keyed_sprint_lists_its_own_items(app, client, project, monkeypatch):
    """data-reviewer P2-1 / reliability F1: /items resolves by public_id, so a
    sprint keyed `none` (created before the keys were reserved) is not read as
    the keyword."""
    from app.storage import sprints as SPmod
    monkeypatch.setattr(SPmod, "RESERVED_KEYS", ("backlog",))
    _plan(app, "none")
    client.post(f"{API}/tasks", json={"title": "member", "sprint": _call(
        app, "get_sprint", SLUG, "none").public_id})
    client.post(f"{API}/tasks", json={"title": "loose"})
    assert _titles(client.get(f"{API}/sprints/none/items")) == ["member"]


def test_another_projects_sprint_is_404(app, client, board):
    assert client.post("/api/v1/projects", json={"slug": "other", "name": "o"}).status_code == 201
    _call(app, "create_milestone", "other", {"key": "MB", "title": "MB"})
    b = _call(app, "create_sprint", "other", {
        "key": "SB", "name": "SB", "start_date": "2027-01-04", "end_date": "2027-01-15",
        "milestone": "MB"})
    for ref in ("SB", b.public_id):
        assert client.get(f"{API}/tasks?sprint={ref}").status_code == 404
        assert client.get(f"{API}/epics?sprint={ref}").status_code == 404
        assert client.get(f"{API}/sprints/{ref}/items").status_code == 404


class _Throttled:
    """A boto3 resource stand-in whose batch_get_item returns everything as
    UnprocessedKeys ``times`` times, then delegates."""

    def __init__(self, real, times):
        self.real, self.times, self.calls = real, times, 0

    def batch_get_item(self, RequestItems):
        self.calls += 1
        if self.times:
            self.times -= 1
            (table, spec), = RequestItems.items()
            return {"Responses": {table: []}, "UnprocessedKeys": {table: spec}}
        return self.real.batch_get_item(RequestItems=RequestItems)

    def __getattr__(self, name):
        return getattr(self.real, name)


def test_dynamo_large_sprint_chunks_and_retries(app, project):
    """reliability/data P2-5: >100 members (two BatchGetItem chunks), an
    UnprocessedKeys retry that clears, and a 503 once throttling outlasts the
    sleep budget. A PRIVATE adapter only."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB BatchGetItem")
    from app.storage.errors import BackendUnavailable
    _plan(app, "S1")
    for i in range(130):
        _call(app, "create_task", SLUG, {"title": f"t{i:03d}", "sprint": "S1"})
    reader = type(app.storage)(table=app.storage.table_name)
    reader._resource = _Throttled(reader._resource, 2)
    with app.app_context():
        page = reader.list_tasks_page(SLUG, {"sprint": "S1", "limit": 1000, "offset": 0})
    assert page.total == 130 and reader._resource.calls == 4  # 2 throttled + 2 chunks
    reader._resource = _Throttled(reader._resource.real, 10 ** 6)
    reader._SPRINT_BATCH_SLEEP_BUDGET_S = 0.05
    with app.app_context():
        with pytest.raises(BackendUnavailable):
            reader.list_tasks_page(SLUG, {"sprint": "S1", "limit": 10, "offset": 0})


# --------------------------------------------------------------------------- #
# b06e26b7: GET /sprints?state= takes a comma-separated list, so the current
# sprint (the iteration in `active` OR `closing`) is ONE query on both backends.
# --------------------------------------------------------------------------- #
@pytest.fixture
def states_board(app, client, project):
    """S1 closed, S2 cancelled, S3 closing (a partial close), S4 planned, plus
    the backlog sprint (always active)."""
    _plan(app, "S1", "S2", "S3", "S4")
    assert client.post(f"{API}/sprints", json={"kind": "backlog"}).status_code == 200
    assert client.post(f"{API}/sprints/S1/start").status_code == 200
    assert client.post(f"{API}/sprints/S1/close", json={}).status_code == 200
    assert client.post(f"{API}/sprints/S2/cancel").status_code == 200
    assert client.post(f"{API}/sprints/S3/start").status_code == 200
    for i in range(25):
        r = client.post(f"{API}/tasks", json={"title": f"t{i:02}", "sprint": "S3"})
        assert r.status_code == 201, r.get_json()
    first = _call(app, "close_sprint", SLUG, "S3", "S4", max_chunks=1)
    assert (first.complete, first.sprint.state) == (False, "closing")


def _sprint_keys(client, query):
    r = client.get(f"{API}/sprints?{query}")
    assert r.status_code == 200, r.get_json()
    return [s["key"] for s in r.get_json()]


def test_sprint_state_filter_takes_a_list(client, states_board):
    current = _sprint_keys(client, "state=active,closing&kind=iteration")
    assert current == ["S3"]                                    # the current sprint, while closing
    assert _sprint_keys(client, "state=closing,active&kind=iteration") == current
    assert _sprint_keys(client, "state=active,closing") == ["backlog", "S3"]
    # Single values are unchanged.
    assert _sprint_keys(client, "state=active") == ["backlog"]
    assert _sprint_keys(client, "state=closing") == ["S3"]
    assert _sprint_keys(client, "state=active&kind=iteration") == []
    # Order is the list order (backlog first, then start_date, key), never the
    # order the states were named in; a repeat is ignored.
    assert _sprint_keys(client, "state=planned,closed,cancelled") == ["S1", "S2", "S4"]
    assert _sprint_keys(client, "state=cancelled,planned,closed") == ["S1", "S2", "S4"]
    assert _sprint_keys(client, "state=closing,closing") == ["S3"]
    every = "state=planned,active,closing,closed,cancelled"
    assert _sprint_keys(client, every) == _sprint_keys(client, "") == [
        "backlog", "S1", "S2", "S3", "S4"]
    r = client.get(f"{API}/sprints?state=active,closing&kind=iteration&limit=1")
    assert [s["key"] for s in r.get_json()] == ["S3"] and r.headers["X-Has-More"] == "false"


def test_sprint_state_list_finds_the_active_sprint_too(app, client, project):
    _plan(app, "S1")
    assert _sprint_keys(client, "state=active,closing&kind=iteration") == []
    assert client.post(f"{API}/sprints/S1/start").status_code == 200
    assert _sprint_keys(client, "state=active,closing&kind=iteration") == ["S1"]
    assert client.post(f"{API}/sprints/S1/close", json={}).status_code == 200
    assert _sprint_keys(client, "state=active,closing&kind=iteration") == []


@pytest.mark.parametrize("bad", [
    "", ",", "active,", ",active", "active,,closing", "active,done", "done",
    "active, closing", "ACTIVE", "active;closing",
    "planned,active,closing,closed,cancelled,active",          # more than five items
])
def test_sprint_state_list_rejects_bad_values(client, project, bad):
    r = client.get(f"{API}/sprints", query_string={"state": bad})
    assert r.status_code == 422, (bad, r.get_json())


def test_sprint_state_list_in_storage(app, states_board):
    def keys(state):
        return [s.key for s in _call(app, "list_sprints", SLUG, state=state)]

    assert keys("active,closing") == keys(("closing", "active")) == ["backlog", "S3"]
    assert keys("closing") == ["S3"]
    for bad in ("", "active,", "active,done", ("active", "x"), (),
                ("planned", "active", "closing", "closed", "cancelled", "active")):
        with pytest.raises(InvalidInput):
            keys(bad)
