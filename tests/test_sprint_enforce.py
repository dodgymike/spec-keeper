"""SPRINT-14: the ``enforced`` sprint policy (``SPRINTS_DEEPDIVE.md`` §7.2-7.4,
H-S7 = A), on both backends.

Under ``enforced``, POST/PATCH of a task and POST/PATCH of an epic that would
leave an open item in no open sprint is refused with 422 ``sprint_required``
BEFORE anything is written. Lifecycle routes (claim-next, complete, release,
/status) and imports are exempt. An unreadable epic state fails closed (503).
"""
from __future__ import annotations

import pytest

from app.storage.epic_markers import EpicStateUnknown
from app.storage.errors import BackendUnavailable
from tests.test_sprint_policy import _call, _plan  # noqa: F401

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
TASKS = f"{API}/tasks"
EPICS = f"{API}/epics"
HEADER = "X-Spec-Advisory"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _task(client, key, **kw):
    r = client.post(TASKS, json={"title": key, "key": key, **kw})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _epic(client, key, **kw):
    r = client.post(EPICS, json={"key": key, "title": key, **kw})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _get(client, key):
    return client.get(f"{TASKS}/{key}").get_json()


def _policy(client, value):
    r = client.patch(API, json={"sprint_policy": value})
    assert r.status_code == 200, r.get_json()


def _task_count(client):
    return len(client.get(f"{TASKS}?limit=500").get_json())


def _epic_count(client):
    return len(client.get(f"{EPICS}?limit=500").get_json())


def _required(r):
    assert r.status_code == 422, (r.status_code, r.get_json())
    body = r.get_json()
    assert body["code"] == "sprint_required"
    assert body["status"] == "Unprocessable Entity"
    assert body["field"] == "sprint"
    assert body["message"]
    return body


def _close(app, key, to="backlog"):
    _call(app, "start_sprint", SLUG, key)
    # Setup only: closing into the backlog leaves the milestone, so it needs the
    # a7044f66 confirmation (the cross-milestone guard is tested elsewhere).
    _call(app, "close_sprint", SLUG, key, carry_over_to=to,
          confirm_cross_milestone=True)


def _reopen_in_closed(app, client, key, sprint="S1"):
    """An open task whose only sprint is closed (§5.3's reopened task). Built
    through the exempt /status route, so it works under ``enforced``."""
    _task(client, key, sprint=sprint, status="done")
    _close(app, sprint)
    r = client.post(f"{TASKS}/{key}/status", json={"status": "todo", "reopen": True})
    assert r.status_code == 200, r.get_json()
    t = _get(client, key)
    assert t["sprint"] == sprint and t["status"] == "todo"
    return t


@pytest.fixture
def enforced(app, client, project):
    _plan(app, "S1", "S2")
    _policy(client, "enforced")
    return client


class _Proxy:
    """A wrapper (never a patch of the shared backend) that counts calls and
    can make chosen methods raise."""

    def __init__(self, be, raises=None):
        self._be, self._raises, self.calls = be, raises or {}, {}
        self.kwargs = {}  # name -> [kwargs of each call]

    def __getattr__(self, name):
        attr = getattr(self._be, name)
        if not callable(attr):
            return attr

        def call(*a, **kw):
            self.calls[name] = self.calls.get(name, 0) + 1
            self.kwargs.setdefault(name, []).append(kw)
            if name in self._raises:
                raise self._raises[name]
            return attr(*a, **kw)
        return call


@pytest.fixture
def proxy(app):
    original = app.storage
    made = []

    def make(**raises):
        p = _Proxy(original, raises)
        app.storage = p
        made.append(p)
        return p
    try:
        yield make
    finally:
        app.storage = original


# --------------------------------------------------------------------------- #
# refused (422, nothing written)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("extra", [{}, {"sprint": None}])
def test_task_create_without_sprint_refused(enforced, extra):
    _required(enforced.post(TASKS, json={"title": "t", "key": "T-1", **extra}))
    assert _task_count(enforced) == 0
    assert enforced.get(f"{TASKS}/T-1").status_code == 404


def test_task_patch_clearing_sprint_refused(enforced):
    t = _task(enforced, "T-1", sprint="S1")
    _required(enforced.patch(f"{TASKS}/T-1", json={"sprint": None}))
    after = _get(enforced, "T-1")
    assert (after["sprint"], after["version"]) == ("S1", t["version"])


def test_task_patch_not_touching_sprint_in_closed_sprint_refused(app, enforced):
    t = _reopen_in_closed(app, enforced, "T-1")
    _required(enforced.patch(f"{TASKS}/T-1", json={"title": "changed"}))
    after = _get(enforced, "T-1")
    assert (after["title"], after["version"]) == ("T-1", t["version"])


def test_task_patch_in_cancelled_sprint_refused(app, enforced):
    _task(enforced, "T-1", sprint="S2")
    # a task in a cancelled sprint: cancel moves open work, so reopen after.
    _task(enforced, "T-2", sprint="S2", status="done")
    _call(app, "cancel_sprint", SLUG, "S2", carry_over_to="backlog")
    assert enforced.post(f"{TASKS}/T-2/status",
                         json={"status": "todo", "reopen": True}).status_code == 200
    t = _get(enforced, "T-2")
    assert t["sprint"] == "S2"
    _required(enforced.patch(f"{TASKS}/T-2", json={"title": "changed"}))
    assert _get(enforced, "T-2")["version"] == t["version"]


@pytest.mark.parametrize("by", ["key", "public_id"])
def test_task_patch_resending_closed_sprint_refused(app, enforced, by):
    t = _reopen_in_closed(app, enforced, "T-1")
    ref = "S1" if by == "key" else enforced.get(f"{API}/sprints/S1").get_json()["public_id"]
    _required(enforced.patch(f"{TASKS}/T-1", json={"sprint": ref}))
    assert _get(enforced, "T-1")["version"] == t["version"]


def test_epic_create_without_sprints_refused(enforced):
    for extra in ({}, {"sprints": []}):
        _required(enforced.post(EPICS, json={"key": "E-1", "title": "E", **extra}))
    assert _epic_count(enforced) == 0
    assert enforced.get(f"{EPICS}/E-1").status_code == 404


def test_epic_patch_in_no_open_sprint_refused_empty_epic(enforced):
    _epic(enforced, "E-1", sprints=["S1"])
    assert enforced.delete(f"{EPICS}/E-1/sprints/S1").status_code == 200
    _required(enforced.patch(f"{EPICS}/E-1", json={"title": "new"}))
    assert enforced.get(f"{EPICS}/E-1").get_json()["title"] == "E-1"


def test_epic_patch_with_open_task_in_closed_sprint_refused(app, enforced):
    _epic(enforced, "E-1", sprints=["S1"])
    _task(enforced, "T-1", epic_key="E-1", sprint="S1", status="done")
    _close(app, "S1")
    # Reopen: the epic now has an open task; close carried the epic to backlog,
    # so take it out again, leaving only the closed S1.
    assert enforced.post(f"{TASKS}/T-1/status",
                         json={"status": "todo", "reopen": True}).status_code == 200
    for s in enforced.get(f"{EPICS}/E-1").get_json()["sprints"]:
        if s != "S1":
            enforced.delete(f"{EPICS}/E-1/sprints/{s}")
    assert enforced.get(f"{EPICS}/E-1").get_json()["sprints"] == ["S1"]
    _required(enforced.patch(f"{EPICS}/E-1", json={"title": "new"}))
    assert enforced.get(f"{EPICS}/E-1").get_json()["title"] == "E-1"


# --------------------------------------------------------------------------- #
# allowed
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("sprint", ["backlog", "S1"])
def test_task_create_with_open_sprint_allowed(enforced, sprint):
    r = enforced.post(TASKS, json={"title": "t", "key": "T-1", "sprint": sprint})
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["sprint"] == sprint
    assert "advisories" not in r.get_json() and HEADER not in r.headers


def test_task_create_terminal_without_sprint_allowed(enforced):
    r = enforced.post(TASKS, json={"title": "t", "key": "T-1", "status": "done"})
    assert r.status_code == 201, r.get_json()


def test_task_patch_terminal_while_clearing_sprint_allowed(enforced):
    _task(enforced, "T-1", sprint="S1")
    r = enforced.patch(f"{TASKS}/T-1", json={"status": "done", "sprint": None})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["status"] == "done"


def test_task_patch_moving_out_of_closed_sprint_allowed(app, enforced):
    _reopen_in_closed(app, enforced, "T-1")
    r = enforced.patch(f"{TASKS}/T-1", json={"sprint": "S2"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["sprint"] == "S2"


def test_task_patch_other_fields_in_open_sprint_allowed(enforced):
    _task(enforced, "T-1", sprint="S1")
    r = enforced.patch(f"{TASKS}/T-1", json={"title": "x"})
    assert r.status_code == 200, r.get_json()


def test_epic_create_with_sprint_allowed(enforced):
    r = enforced.post(EPICS, json={"key": "E-1", "title": "E", "sprints": ["backlog"]})
    assert r.status_code == 201, r.get_json()
    assert enforced.patch(f"{EPICS}/E-1", json={"title": "again"}).status_code == 200


def test_closed_epic_patch_allowed_without_open_sprint(enforced):
    _epic(enforced, "E-1", sprints=["S1"])
    _task(enforced, "T-1", epic_key="E-1", sprint="S1", status="done")
    assert enforced.delete(f"{EPICS}/E-1/sprints/S1").status_code == 200
    r = enforced.patch(f"{EPICS}/E-1", json={"title": "renamed"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["title"] == "renamed"


# --------------------------------------------------------------------------- #
# the write's own errors win for a named sprint
# --------------------------------------------------------------------------- #
def test_named_closed_sprint_on_create_is_the_writes_409(app, enforced):
    _close(app, "S1")
    r = enforced.post(TASKS, json={"title": "t", "key": "T-1", "sprint": "S1"})
    assert r.status_code == 409, r.get_json()
    assert r.get_json()["code"] == "sprint_not_open"
    assert _task_count(enforced) == 0


def test_epic_create_naming_closed_sprint_is_the_writes_409(app, enforced):
    _close(app, "S1")
    before = len(enforced.get(EPICS).get_json())
    r = enforced.post(EPICS, json={"key": "E-C", "title": "e", "sprints": ["S1"]})
    assert r.status_code == 409, r.get_json()
    assert r.get_json()["code"] == "sprint_not_open"
    assert len(enforced.get(EPICS).get_json()) == before


def test_unknown_sprint_on_create_is_404(enforced):
    r = enforced.post(TASKS, json={"title": "t", "key": "T-1", "sprint": "NOPE"})
    assert r.status_code == 404, r.get_json()
    assert _task_count(enforced) == 0


# --------------------------------------------------------------------------- #
# exempt (H-S7)
# --------------------------------------------------------------------------- #
def test_claim_complete_release_status_exempt(app, enforced):
    _reopen_in_closed(app, enforced, "T-1")
    r = enforced.post(f"{TASKS}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["key"] == "T-1"
    r = enforced.post(f"{TASKS}/T-1/release", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    r = enforced.post(f"{TASKS}/T-1/status", json={"status": "blocked"})
    assert r.status_code == 200, r.get_json()
    r = enforced.post(f"{TASKS}/T-1/status", json={"status": "todo"})
    assert r.status_code == 200, r.get_json()
    r = enforced.post(f"{TASKS}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    r = enforced.post(f"{TASKS}/T-1/complete", json={"agent": "alice"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["status"] == "done"


def test_import_exempt(enforced):
    doc = enforced.get(f"{API}/export?format=json").get_json()
    doc["tasks"] = [{"title": "imported", "status": "todo", "key": "T-IMP"}]
    r = enforced.post(f"{API}/import", json=doc)
    assert r.status_code in (200, 201), r.get_json()   # never a partial 207
    assert enforced.get(f"{TASKS}/T-IMP").status_code == 200


# --------------------------------------------------------------------------- #
# fail closed (503) under enforced; lenient under advisory
# --------------------------------------------------------------------------- #
def test_epic_state_unknown_is_503_under_enforced_and_nothing_written(app, enforced, proxy):
    _epic(enforced, "E-1", sprints=["S1"])
    assert enforced.delete(f"{EPICS}/E-1/sprints/S1").status_code == 200
    proxy(epic_open_state=EpicStateUnknown("unknown"))
    r = enforced.patch(f"{EPICS}/E-1", json={"title": "new"})
    assert r.status_code == 503, (r.status_code, r.get_json())
    app.storage = app.storage._be  # real backend again for the read
    assert enforced.get(f"{EPICS}/E-1").get_json()["title"] == "E-1"


def test_epic_state_unknown_is_swallowed_under_advisory(app, client, project, proxy):
    _plan(app, "S1")
    _epic(client, "E-1", sprints=["S1"])
    client.delete(f"{EPICS}/E-1/sprints/S1")
    _policy(client, "advisory")
    proxy(epic_open_state=EpicStateUnknown("unknown"))
    r = client.patch(f"{EPICS}/E-1", json={"title": "new"})
    assert r.status_code == 200, r.get_json()
    assert "advisories" not in r.get_json() and HEADER not in r.headers
    app.storage = app.storage._be
    assert client.get(f"{EPICS}/E-1").get_json()["title"] == "new"


# --------------------------------------------------------------------------- #
# gate round 1: 412 before 422, 503 fail-closed, strong reads, epic recipe
# --------------------------------------------------------------------------- #
def _stale_task(client, key="T-1"):
    """A task in S1 at v2 (so ``"v1"`` is stale) -> (current version int)."""
    _task(client, key, sprint="S1")
    assert client.patch(f"{TASKS}/{key}", json={"title": "bumped"}).status_code == 200
    v = _get(client, key)["version"]
    assert v >= 2
    return v


def test_stale_if_match_is_412_before_sprint_required(enforced):
    v = _stale_task(enforced)
    r = enforced.patch(f"{TASKS}/T-1", json={"sprint": None},
                       headers={"If-Match": f'"v{v - 1}"'})
    assert r.status_code == 412, (r.status_code, r.get_json())
    after = _get(enforced, "T-1")
    assert (after["sprint"], after["version"]) == ("S1", v)


def test_current_if_match_with_sprint_required_case_is_422(enforced):
    v = _stale_task(enforced)
    r = enforced.patch(f"{TASKS}/T-1", json={"sprint": None},
                       headers={"If-Match": f'"v{v}"'})
    _required(r)
    after = _get(enforced, "T-1")
    assert (after["sprint"], after["version"]) == ("S1", v)


def test_sprint_read_unavailable_is_503_and_nothing_written(app, enforced, proxy):
    t = _task(enforced, "T-1", sprint="S1")
    proxy(get_sprint=BackendUnavailable("secret-host boom"))
    r = enforced.patch(f"{TASKS}/T-1", json={"title": "changed"})
    assert r.status_code == 503, (r.status_code, r.get_json())
    body = r.get_json()
    assert body["message"] == "Backend temporarily unavailable."
    assert "secret-host" not in r.get_data(as_text=True)
    app.storage = app.storage._be  # real backend again for the read
    after = _get(enforced, "T-1")
    assert (after["title"], after["version"]) == ("T-1", t["version"])


def test_enforced_pre_write_reads_are_consistent(enforced, proxy):
    _task(enforced, "T-1", sprint="S1")
    _epic(enforced, "E-1", sprints=["S1"])
    p = proxy()
    assert enforced.patch(f"{TASKS}/T-1", json={"title": "x"}).status_code == 200
    for name in ("get_project", "get_task"):
        assert p.kwargs[name] and p.kwargs[name][0].get("consistent") is True, name
    p.kwargs.clear()
    assert enforced.patch(f"{EPICS}/E-1", json={"title": "x"}).status_code == 200
    for name in ("get_project", "get_epic"):
        assert p.kwargs[name] and p.kwargs[name][0].get("consistent") is True, name


def test_epic_patch_refused_then_add_to_sprint_then_resend_succeeds(enforced):
    _epic(enforced, "E-1", sprints=["S1"])
    assert enforced.delete(f"{EPICS}/E-1/sprints/S1").status_code == 200
    _required(enforced.patch(f"{EPICS}/E-1", json={"title": "new"}))
    r = enforced.post(f"{EPICS}/E-1/sprints", json={"sprint": "backlog"})
    assert r.status_code in (200, 201), r.get_json()
    r = enforced.patch(f"{EPICS}/E-1", json={"title": "new"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["title"] == "new"


# --------------------------------------------------------------------------- #
# advisory and off are unchanged
# --------------------------------------------------------------------------- #
def test_advisory_still_warns_and_reads_project_once(app, client, project, proxy):
    _policy(client, "advisory")
    p = proxy()
    r = client.post(TASKS, json={"title": "t", "key": "T-1"})
    assert r.status_code == 201, r.get_json()
    assert [a["code"] for a in r.get_json()["advisories"]] == ["sprint_missing"]
    assert r.headers.get(HEADER) == "sprint_missing"
    assert p.calls.get("get_project") == 1
    p.calls.clear()
    r = client.patch(f"{TASKS}/T-1", json={"title": "u"})
    assert [a["code"] for a in r.get_json()["advisories"]] == ["sprint_missing"]
    assert p.calls.get("get_project") == 1
    p.calls.clear()
    r = client.post(EPICS, json={"key": "E-1", "title": "E"})
    assert [a["code"] for a in r.get_json()["advisories"]] == ["sprint_missing"]
    assert p.calls.get("get_project") == 1


def test_enforced_reads_project_once_and_gives_no_advisory(app, enforced, proxy):
    p = proxy()
    r = enforced.post(TASKS, json={"title": "t", "key": "T-1", "sprint": "S1"})
    assert r.status_code == 201, r.get_json()
    assert "advisories" not in r.get_json() and HEADER not in r.headers
    assert p.calls.get("get_project") == 1


def test_off_changes_nothing(client, project):
    assert client.post(TASKS, json={"title": "t", "key": "T-1"}).status_code == 201
    assert client.patch(f"{TASKS}/T-1", json={"sprint": None}).status_code == 200
    assert client.post(EPICS, json={"key": "E-1", "title": "E"}).status_code == 201
    assert client.patch(f"{EPICS}/E-1", json={"title": "x"}).status_code == 200
    _policy(client, "off")
    r = client.post(TASKS, json={"title": "t2", "key": "T-2"})
    assert r.status_code == 201 and "advisories" not in r.get_json()


# --------------------------------------------------------------------------- #
# OpenAPI
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("path,method", [
    ("/api/v1/projects/{slug}/tasks", "post"),
    ("/api/v1/projects/{slug}/tasks/{ident}", "patch"),
    ("/api/v1/projects/{slug}/epics", "post"),
    ("/api/v1/projects/{slug}/epics/{key}", "patch"),
])
def test_openapi_documents_sprint_required(client, path, method):
    spec = client.get("/openapi.json").get_json()
    resp = spec["paths"][path][method]["responses"]
    assert "422" in resp
    assert "sprint_required" in resp["422"]["description"]
