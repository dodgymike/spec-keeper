"""SPRINT-15: sprints and milestones in the change feed, the full-fidelity
export/import, ``copy_backend`` and the DynamoDB pointer reconcile
(``SPRINTS_DEEPDIVE.md`` §6, §7.3, L7; ``app/storage/sprint_port.py``), on both
backends.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import uuid

import pytest

from tests.test_sprint_policy import cog  # noqa: F401 (fixture)
from tests.test_membership_roles import _patch_jwks, jwks, rsa_key  # noqa: F401 (fixtures)

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _sprint(app, slug, key, milestone):
    _call(app, "create_sprint", slug, {"key": key, "name": f"Sprint {key}",
                                       "start_date": "2027-01-04", "end_date": "2027-01-15",
                                       "milestone": milestone})


def _seed(app, slug=SLUG):
    """M0 (closed) <- S0 (closed, holds a done task); M1 (open) <- S1 (active),
    S2 (planned). T-1 in S1, T-2 unscheduled, T-3 in backlog; epic E in S1+S2."""
    _call(app, "create_milestone", slug, {"key": "M0", "title": "Old"})
    _call(app, "create_milestone", slug, {"key": "M1", "title": "Now",
                                          "due_date": "2027-03-01"})
    for k, m in (("S0", "M0"), ("S1", "M1"), ("S2", "M1")):
        _sprint(app, slug, k, m)
    _call(app, "start_sprint", slug, "S0")
    _call(app, "create_task", slug, {"key": "T-0", "title": "old work", "status": "done",
                                     "sprint": "S0"})
    _call(app, "close_sprint", slug, "S0", "backlog", confirm_cross_milestone=True)
    _call(app, "update_milestone", slug, "M0", {"state": "closed"})
    _call(app, "start_sprint", slug, "S1")
    _call(app, "create_epic", slug, {"key": "E", "title": "Epic", "sprints": ["S1", "S2"]})
    _call(app, "create_task", slug, {"key": "T-1", "title": "now", "sprint": "S1",
                                     "epic_key": "E"})
    _call(app, "create_task", slug, {"key": "T-2", "title": "unscheduled"})
    _call(app, "create_task", slug, {"key": "T-3", "title": "later", "sprint": "backlog"})


def _export(client, api=API):
    r = client.get(f"{api}/export?format=json")
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    return r.get_json()


def _strip(rows):
    return sorted(({k: v for k, v in r.items() if k != "public_id"} for r in rows),
                  key=lambda r: r["key"])


# --------------------------------------------------------------------------- #
# change feed
# --------------------------------------------------------------------------- #
def test_milestone_and_sprint_writes_are_in_the_change_feed(app, client, project):
    since = client.get(f"{API}/changes/head").get_json()["cursor"]
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "Now"})
    _call(app, "update_milestone", SLUG, "M1", {"title": "Renamed"})
    _sprint(app, SLUG, "S1", "M1")
    _call(app, "start_sprint", SLUG, "S1")
    _call(app, "update_sprint", SLUG, "S1", {"goal": "ship"})
    _call(app, "ensure_backlog_sprint", SLUG)
    _call(app, "ensure_backlog_sprint", SLUG)   # second call creates nothing
    _call(app, "close_sprint", SLUG, "S1", "backlog", confirm_cross_milestone=True)
    feed = client.get(f"{API}/changes?since={since}&limit=500").get_json()["changes"]
    kinds = [(c["entity_type"], (c["snapshot"] or {}).get("key"),
              (c["snapshot"] or {}).get("state")) for c in feed
             if c["entity_type"] in ("milestone", "sprint")]
    assert kinds[:2] == [("milestone", "M1", "open"), ("milestone", "M1", "open")]
    sprint_states = [k[2] for k in kinds if k[0] == "sprint" and k[1] == "S1"]
    # create, start, update, close: closing then closed.
    assert sprint_states == ["planned", "active", "active", "closing", "closed"]
    assert [k for k in kinds if k[1] == "backlog"] == [("sprint", "backlog", "active")]
    last = [c for c in feed if c["entity_type"] == "sprint"
            and c["snapshot"]["key"] == "S1"][-1]
    assert last["snapshot"] == client.get(f"{API}/sprints/S1").get_json()
    assert last["version"] == last["snapshot"]["version"]
    m = [c for c in feed if c["entity_type"] == "milestone"][-1]
    assert m["snapshot"] == client.get(f"{API}/milestones/M1").get_json()
    assert m["snapshot"]["title"] == "Renamed"


# --------------------------------------------------------------------------- #
# export
# --------------------------------------------------------------------------- #
def test_export_carries_plan_settings_and_assignments(app, client, project):
    _seed(app)
    assert client.patch(API, json={"claim_prefers_active_sprint": True,
                                   "sprint_enforce_after": "2027-02-01"}).status_code == 200
    doc = _export(client)
    assert doc["project"]["claim_prefers_active_sprint"] is True
    assert doc["project"]["sprint_policy"] is None
    assert doc["project"]["sprint_enforce_after"] == "2027-02-01"
    assert [(m["key"], m["state"]) for m in doc["milestones"]] == [("M0", "closed"),
                                                                   ("M1", "open")]
    assert {s["key"]: s["state"] for s in doc["sprints"]} == {
        "backlog": "active", "S0": "closed", "S1": "active", "S2": "planned"}
    s0 = next(s for s in doc["sprints"] if s["key"] == "S0")
    assert s0["carry_over_to"] == "backlog" and s0["closed_at"] is not None
    assert s0["milestone_key"] == "M0"
    by_key = {t["key"]: t["sprint"] for t in doc["tasks"]}
    assert by_key == {"T-0": "S0", "T-1": "S1", "T-2": None, "T-3": "backlog"}
    assert [e["sprints"] for e in doc["epics"]] == [["S1", "S2"]]


# --------------------------------------------------------------------------- #
# import
# --------------------------------------------------------------------------- #
def _fresh(client, slug="dest"):
    assert client.post("/api/v1/projects", json={"slug": slug, "name": "D"}).status_code == 201
    return f"/api/v1/projects/{slug}"


def test_round_trip_into_a_fresh_project(app, client, project):
    _seed(app)
    assert client.patch(API, json={"claim_prefers_active_sprint": True}).status_code == 200
    doc = _export(client)
    # The source's policy stays off (so nothing is placed); the destination
    # gets all three settings from the document (reviewer P2-3).
    doc["project"].update(sprint_policy="off", sprint_enforce_after="2027-02-01")
    # Postgres task public_ids are global: the source must go first (as in
    # test_ports' lossless round trip).
    assert client.delete(API).status_code in (200, 204)
    dst = _fresh(client)
    r = client.post(f"{dst}/import", json=doc)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["milestones_created"] == 2 and body["sprints_created"] == 3
    assert body["project_settings_updated"] == ["claim_prefers_active_sprint",
                                                "sprint_enforce_after", "sprint_policy"]
    assert body["sprint_unknown_to_backlog"] == 0 and body["tasks_placed_in_backlog"] == 0
    assert body["plan_failed"] == [] and body["created"] == 4
    again = _export(client, dst)
    for section in ("milestones", "sprints"):
        a = [{k: v for k, v in r.items() if k not in ("closed_at",)} for r in _strip(doc[section])]
        b = [{k: v for k, v in r.items() if k not in ("closed_at",)}
             for r in _strip(again[section])]
        assert a == b, section
    assert {t["key"]: t["sprint"] for t in again["tasks"]} == {
        t["key"]: t["sprint"] for t in doc["tasks"]}
    assert [e["sprints"] for e in again["epics"]] == [["S1", "S2"]]
    assert again["project"]["claim_prefers_active_sprint"] is True
    assert again["project"]["sprint_policy"] == "off"
    assert again["project"]["sprint_enforce_after"] == "2027-02-01"
    s0 = {r["key"]: r for r in again["sprints"]}["S0"]
    assert s0["closed_at"] is not None and s0["carry_over_to"] == "backlog"
    # The imported active sprint holds the single active slot (SPACTIVE).
    _sprint(app, "dest", "S9", "M1")
    r = client.post(f"{dst}/sprints/S9/start")
    assert r.status_code == 409 and r.get_json()["code"] == "sprint_active_exists"
    # The sprint filter finds the imported members (pointers written).
    assert [t["key"] for t in client.get(f"{dst}/tasks?sprint=S1").get_json()] == ["T-1"]
    # Re-import: a genuine no-op.
    versions = {t["key"]: t["version"] for t in client.get(f"{dst}/tasks").get_json()}
    r = client.post(f"{dst}/import", json=doc)
    body = r.get_json()
    assert r.status_code == 200 and body["unchanged"] == 4 and body["updated"] == 0
    assert body["milestones_created"] == 0 and body["sprints_created"] == 0
    assert body["project_settings_updated"] == []
    assert {t["key"]: t["version"] for t in client.get(f"{dst}/tasks").get_json()} == versions


def test_import_moves_a_task_and_writes_its_history(app, client, project):
    _seed(app)
    doc = _export(client)
    t1 = next(t for t in doc["tasks"] if t["key"] == "T-1")
    before = client.get(f"{API}/tasks/T-1").get_json()["version"]
    t1["sprint"] = "S2"
    r = client.post(f"{API}/import", json=doc)
    body = r.get_json()
    assert r.status_code == 200 and body["updated"] == 1, body
    t = client.get(f"{API}/tasks/T-1").get_json()
    assert t["sprint"] == "S2" and t["version"] == before + 1
    hist = client.get(f"{API}/tasks/T-1/sprint-history").get_json()
    closed = [h for h in hist if h["left_at"] is not None]
    assert [(h["sprint"] if "sprint" in h else h.get("sprint_key"), h["left_reason"],
             h["to_sprint"] if "to_sprint" in h else h.get("to_sprint_key"))
            for h in closed] == [("S1", "moved", "S2")]
    assert [t["key"] for t in client.get(f"{API}/tasks?sprint=S1").get_json()] == []
    assert [t["key"] for t in client.get(f"{API}/tasks?sprint=S2").get_json()] == ["T-1"]
    # null removes it; an absent key keeps it.
    t1["sprint"] = None
    assert client.post(f"{API}/import", json=doc).get_json()["updated"] == 1
    assert client.get(f"{API}/tasks/T-1").get_json()["sprint"] is None
    del t1["sprint"]
    t1["title"] = "retitled"
    assert client.post(f"{API}/import", json=doc).get_json()["updated"] == 1
    assert client.get(f"{API}/tasks/T-1").get_json()["sprint"] is None


def test_unknown_sprints_land_in_backlog_and_are_counted(app, client, project):
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": "Demo"},
           "epics": [{"key": "E", "title": "E", "sprints": ["NOPE"]}],
           "tasks": [{"public_id": str(uuid.uuid4()), "key": "U-1", "title": "u",
                      "status": "todo", "sprint": "NOPE"},
                     {"public_id": str(uuid.uuid4()), "key": "U-2", "title": "u2",
                      "status": "todo"}]}
    r = client.post(f"{API}/import", json=doc)
    body = r.get_json()
    assert r.status_code == 200 and body["sprint_unknown_to_backlog"] == 2, body
    assert body["tasks_placed_in_backlog"] == 0
    assert client.get(f"{API}/tasks/U-1").get_json()["sprint"] == "backlog"
    assert client.get(f"{API}/tasks/U-2").get_json()["sprint"] is None
    assert client.get(f"{API}/epics/E").get_json()["sprints"] == ["backlog"]


def test_policy_places_unscheduled_open_tasks_in_backlog(app, client, project):
    assert client.patch(API, json={"sprint_policy": "advisory"}).status_code == 200
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    _sprint(app, SLUG, "S1", "M1")
    pubs = [str(uuid.uuid4()) for _ in range(4)]
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": "Demo"},
           "epics": [], "tasks": [
               {"public_id": pubs[0], "key": "P-1", "title": "open", "status": "todo"},
               {"public_id": pubs[1], "key": "P-2", "title": "done", "status": "done"},
               {"public_id": pubs[2], "key": "P-3", "title": "planned", "status": "todo",
                "sprint": "S1"},
               {"public_id": pubs[3], "key": "P-4", "title": "null", "status": "in_progress",
                "sprint": None}]}
    r = client.post(f"{API}/import", json=doc)
    body = r.get_json()
    assert r.status_code == 200 and body["tasks_placed_in_backlog"] == 2, body
    got = {k: client.get(f"{API}/tasks/{k}").get_json()["sprint"]
           for k in ("P-1", "P-2", "P-3", "P-4")}
    assert got == {"P-1": "backlog", "P-2": None, "P-3": "S1", "P-4": "backlog"}
    # Converges: the same document again places nothing and writes nothing.
    r = client.post(f"{API}/import", json=doc)
    assert r.get_json()["tasks_placed_in_backlog"] == 0
    assert r.get_json()["unchanged"] == 4
    # The SPEC.md import places too.
    md = "# Demo\n\n## To Do\n\n- [ ] MD-1 · markdown task.\n- [x] MD-2 · finished.\n"
    r = client.post(f"{API}/import", data=md, content_type="text/markdown")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["tasks_placed_in_backlog"] == 1
    assert client.get(f"{API}/tasks/MD-1").get_json()["sprint"] == "backlog"
    assert client.get(f"{API}/tasks/MD-2").get_json()["sprint"] is None


def test_policy_off_places_nothing(app, client, project):
    md = "# Demo\n\n## To Do\n\n- [ ] MD-1 · markdown task.\n"
    r = client.post(f"{API}/import", data=md, content_type="text/markdown")
    assert r.status_code == 200 and r.get_json()["tasks_placed_in_backlog"] == 0
    assert client.get(f"{API}/tasks/MD-1").get_json()["sprint"] is None
    assert client.get(f"{API}/sprints").get_json() == []   # no backlog created


def test_an_active_sprint_is_refused_while_the_slot_is_held(app, client, project):
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    _sprint(app, SLUG, "LIVE", "M1")
    _call(app, "start_sprint", SLUG, "LIVE")
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": "Demo"},
           "milestones": [{"key": "M1", "title": "M1", "state": "open"},
                          {"key": "MX", "title": "X", "state": "closed"}],
           "sprints": [{"key": "OTHER", "name": "o", "start_date": "2027-01-04",
                        "end_date": "2027-01-15", "state": "active", "kind": "iteration",
                        "milestone_key": "M1"},
                       {"key": "LATE", "name": "l", "start_date": "2027-01-04",
                        "end_date": "2027-01-15", "state": "planned", "kind": "iteration",
                        "milestone_key": "MX"},
                       {"key": "OLD", "name": "o", "start_date": "2027-01-04",
                        "end_date": "2027-01-15", "state": "closed", "kind": "iteration",
                        "milestone_key": "MX"}],
           "epics": [],
           "tasks": [{"public_id": str(uuid.uuid4()), "key": "O-1", "title": "o",
                      "status": "todo", "sprint": "OTHER"},
                     {"public_id": str(uuid.uuid4()), "key": "O-2", "title": "o",
                      "status": "done", "sprint": "OLD"}]}
    r = client.post(f"{API}/import", json=doc)
    body = r.get_json()
    assert r.status_code == 207, body
    assert sorted(f["item"] for f in body["plan_failed"]) == ["sprint LATE", "sprint OTHER"]
    assert body["sprints_created"] == 1 and body["milestones_created"] == 1
    assert client.get(f"{API}/tasks/O-1").get_json()["sprint"] == "backlog"
    assert client.get(f"{API}/tasks/O-2").get_json()["sprint"] == "OLD"
    assert client.get(f"{API}/sprints/OLD").get_json()["state"] == "closed"
    assert client.get(f"{API}/sprints/LIVE").get_json()["state"] == "active"


def test_import_applies_enforced_like_patch(client, project):
    """SPRINT-13: ``enforced`` has the PATCH precondition on an import too
    (the refusal itself: ``test_sprint_backfill``); a project with nothing
    unscheduled may switch."""
    doc = {"format": "spec-server-full/v1",
           "project": {"slug": SLUG, "name": "Demo", "sprint_policy": "enforced"},
           "epics": [], "tasks": []}
    r = client.post(f"{API}/import", json=doc)
    assert r.status_code in (200, 201), r.get_json()
    assert client.get(API).get_json()["sprint_policy"] == "enforced"


def test_import_refuses_a_bad_policy(client, project):
    doc = {"format": "spec-server-full/v1",
           "project": {"slug": SLUG, "name": "Demo", "sprint_policy": "on"},
           "epics": [], "tasks": []}
    assert client.post(f"{API}/import", json=doc).status_code == 422
    assert client.get(API).get_json()["sprint_policy"] is None


# --------------------------------------------------------------------------- #
# who may change settings through an import (as on PATCH)
# --------------------------------------------------------------------------- #
def _doc(**settings):
    return {"format": "spec-server-full/v1",
            "project": {"slug": "x", "name": "P", **settings}, "epics": [], "tasks": []}


@pytest.mark.parametrize("who", ["staff", "outsider_mgr"])
def test_a_writer_cannot_change_settings_by_import(cog, who):
    c, h, api = cog
    r = c.post(f"{api}/import", json=_doc(sprint_policy="advisory"), headers=h[who])
    assert r.status_code == 403, r.get_json()
    assert c.get(api, headers=h["grantor"]).get_json()["sprint_policy"] is None


def test_a_manager_sets_the_policy_but_not_the_claim_preference(cog):
    c, h, api = cog
    r = c.post(f"{api}/import", json=_doc(sprint_policy="advisory"), headers=h["manager"])
    assert r.status_code == 200 and r.get_json()["project_settings_updated"] == ["sprint_policy"]
    r = c.post(f"{api}/import", json=_doc(claim_prefers_active_sprint=True),
               headers=h["manager"])
    assert r.status_code == 403
    assert c.get(api, headers=h["grantor"]).get_json()["claim_prefers_active_sprint"] is False


def test_unchanged_settings_need_only_write(cog):
    c, h, api = cog
    r = c.post(f"{api}/import", json=_doc(sprint_policy=None, claim_prefers_active_sprint=False,
                                          sprint_enforce_after=None), headers=h["staff"])
    assert r.status_code == 200, r.get_json()


# --------------------------------------------------------------------------- #
# copy_backend
# --------------------------------------------------------------------------- #
class _Shift:
    """The same backend under another slug, so a copy runs on one backend."""

    def __init__(self, impl, src, dst):
        self.impl, self.src, self.dst = impl, src, dst

    def create_project(self, data, **kw):
        return self.impl.create_project({**data, "slug": self.dst}, **kw)

    def __getattr__(self, name):
        fn = getattr(self.impl, name)

        def call(*a, **kw):
            if a and a[0] == self.src:
                a = (self.dst, *a[1:])
            return fn(*a, **kw)
        return call


def test_copy_backend_copies_the_plan_and_assignments(app, client, project):
    _seed(app)
    assert client.patch(API, json={"sprint_policy": "advisory",
                                   "claim_prefers_active_sprint": True}).status_code == 200
    cb = _load("copy_backend")
    with app.app_context():
        src = cb.Backend(role="source", kind=app._backend, impl=app.storage)
        dest = cb.Backend(role="dest", kind=app._backend,
                          impl=_Shift(app.storage, SLUG, "copy"))
        report = cb.Report(dry_run=False)
        copier = cb.Copier(src, dest, report)
        copier.copy_project(SLUG)
        copier.copy_epics(SLUG)
        copier.copy_tasks(SLUG, copier._all_tasks(app.storage, SLUG))
        copier.copy_sprint_plan(SLUG)
    stats = report.stats
    assert stats["milestones"].copied == 2 and stats["sprints"].copied == 3
    assert stats["sprint_assignments"].failed == 0
    assert stats["project_settings"].copied == 1
    dst = "/api/v1/projects/copy"
    p = client.get(dst).get_json()
    assert p["sprint_policy"] == "advisory" and p["claim_prefers_active_sprint"] is True
    assert {s["key"]: s["state"] for s in client.get(f"{dst}/sprints").get_json()} == {
        "backlog": "active", "S0": "closed", "S1": "active", "S2": "planned"}
    got = {t["key"]: t["sprint"] for t in client.get(f"{dst}/tasks").get_json()}
    # T-2 was unscheduled and open: the advisory policy places it in backlog.
    assert got == {"T-0": "S0", "T-1": "S1", "T-2": "backlog", "T-3": "backlog"}
    assert client.get(f"{dst}/epics/E").get_json()["sprints"] == ["S1", "S2"]
    # Re-run: nothing new.
    report2 = cb.Report(dry_run=False)
    with app.app_context():
        cb.Copier(src, dest, report2).copy_sprint_plan(SLUG)
    assert report2.stats["milestones"].copied == 0 and report2.stats["sprints"].copied == 0


def test_copy_backend_copies_an_enforced_project(app, client, project):
    """SPRINT-13 (reviewer/data/reliability P1): the destination's switch to
    ``enforced`` is applied after the copied assignments, so it passes."""
    _seed(app)
    assert client.post(f"{API}/sprint-backfill").get_json()["has_more"] is False
    assert client.patch(API, json={"sprint_policy": "enforced"}).status_code == 200
    cb = _load("copy_backend")
    with app.app_context():
        src = cb.Backend(role="source", kind=app._backend, impl=app.storage)
        dest = cb.Backend(role="dest", kind=app._backend,
                          impl=_Shift(app.storage, SLUG, "copy"))
        report = cb.Report(dry_run=False)
        copier = cb.Copier(src, dest, report)
        copier.copy_project(SLUG)
        copier.copy_epics(SLUG)
        copier.copy_tasks(SLUG, copier._all_tasks(app.storage, SLUG))
        copier.copy_sprint_plan(SLUG)
    assert report.stats["sprint_assignments"].failed == 0
    dst = "/api/v1/projects/copy"
    assert client.get(dst).get_json()["sprint_policy"] == "enforced"
    got = {t["key"]: t["sprint"] for t in client.get(f"{dst}/tasks").get_json()}
    assert got == {"T-0": "S0", "T-1": "S1", "T-2": "backlog", "T-3": "backlog"}
    with app.app_context():
        assert app.storage.unscheduled_open("copy").count == 0


def test_copy_backend_fails_when_the_switch_is_refused(app, client, project):
    """The destination refuses the held-back switch (it has an unscheduled
    epic of its own): ``project_settings`` failed, so the exit code is 1."""
    _seed(app)
    client.post(f"{API}/sprint-backfill")
    assert client.patch(API, json={"sprint_policy": "enforced"}).status_code == 200
    cb = _load("copy_backend")
    with app.app_context():
        src = cb.Backend(role="source", kind=app._backend, impl=app.storage)
        dest = cb.Backend(role="dest", kind=app._backend,
                          impl=_Shift(app.storage, SLUG, "copy"))
        report = cb.Report(dry_run=False)
        copier = cb.Copier(src, dest, report)
        copier.copy_project(SLUG)
        app.storage.create_epic("copy", {"key": "E-X", "title": "unscheduled"})
        copier.copy_epics(SLUG)
        copier.copy_tasks(SLUG, copier._all_tasks(app.storage, SLUG))
        copier.copy_sprint_plan(SLUG)
    assert report.stats["project_settings"].failed == 1
    assert client.get("/api/v1/projects/copy").get_json()["sprint_policy"] is None


def test_round_trip_of_an_enforced_project(app, client, project):
    _seed(app)
    client.post(f"{API}/sprint-backfill")
    assert client.patch(API, json={"sprint_policy": "enforced"}).status_code == 200
    doc = _export(client)
    assert client.post("/api/v1/projects", json={"slug": "rt", "name": "RT"}).status_code == 201
    doc["project"]["slug"] = "rt"
    for row in (*doc["tasks"], *doc["epics"], *doc["milestones"], *doc["sprints"]):
        row.pop("public_id", None)   # one database: a new project gets new ids
    r = client.post("/api/v1/projects/rt/import", json=doc)
    assert r.status_code in (200, 201), r.get_json()
    assert "sprint_policy" in r.get_json()["project_settings_updated"]
    assert client.get("/api/v1/projects/rt").get_json()["sprint_policy"] == "enforced"


def test_copy_backend_dry_run_counts_only(app, client, project):
    _seed(app)
    cb = _load("copy_backend")
    with app.app_context():
        src = cb.Backend(role="source", kind=app._backend, impl=app.storage)
        dest = cb.Backend(role="dest", kind="fake", impl=object())
        report = cb.Report(dry_run=True)
        cb.Copier(src, dest, report).copy_sprint_plan(SLUG)
    assert report.stats["milestones"].would == 2
    assert report.stats["sprints"].would == 4
    assert report.stats["sprint_assignments"].would == 5   # 3 tasks + 2 epic memberships


# --------------------------------------------------------------------------- #
# reconcile (DynamoDB only: Postgres has no second copy to drift)
# --------------------------------------------------------------------------- #
def _reconcile(app, monkeypatch, *args):
    rc = _load("reconcile_sprint_pointers")
    monkeypatch.setenv("DYNAMODB_TABLE", app._dynamo_table.name)
    return rc.main(["--project", SLUG, *args])


def test_reconcile_repairs_pointer_drift(app, client, project, monkeypatch, capsys):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB only: Postgres keeps no membership pointer")
    from app.storage import keys as K
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    _sprint(app, SLUG, "S1", "M1")
    _call(app, "create_epic", SLUG, {"key": "E", "title": "E", "sprints": ["S1"]})
    t = _call(app, "create_task", SLUG, {"key": "R-1", "title": "r", "sprint": "S1"})
    e = client.get(f"{API}/epics/E").get_json()
    table = app._dynamo_table
    pk = K.pk(SLUG)
    # A non-transactional import left the task and epic without pointers...
    table.delete_item(Key={"PK": pk, "SK": K.sprint_item_sk("S1", "task", t.public_id)})
    table.delete_item(Key={"PK": pk, "SK": K.sprint_item_sk("S1", "epic", e["public_id"])})
    # ...and a pointer for a task that is gone.
    ghost = str(uuid.uuid4())
    pid = table.get_item(Key={"PK": pk, "SK": K.project_sk()})["Item"]["public_id"]
    table.put_item(Item={"PK": pk, "SK": K.sprint_item_sk("S1", "task", ghost),
                         "type": "sprint_item", "project_public_id": pid, "sprint_key": "S1",
                         "entity_type": "task", "entity_pubid": ghost,
                         "joined_at": "2027-01-01T00:00:00.000000Z"})
    assert client.get(f"{API}/tasks?sprint=S1").get_json() == []
    assert _reconcile(app, monkeypatch) == 1          # dry run: found, nothing written
    assert client.get(f"{API}/tasks?sprint=S1").get_json() == []
    assert _reconcile(app, monkeypatch, "--apply") == 0
    out = capsys.readouterr().out
    assert "missing_task=1/1" in out and "missing_epic=1/1" in out and "stale_task=1/1" in out
    assert [r["key"] for r in client.get(f"{API}/tasks?sprint=S1").get_json()] == ["R-1"]
    assert "Item" not in table.get_item(Key={"PK": pk,
                                             "SK": K.sprint_item_sk("S1", "task", ghost)})
    assert [x["key"] for x in client.get(f"{API}/sprints/S1/items?kind=epic").get_json()] == ["E"]
    assert _reconcile(app, monkeypatch) == 0          # clean
    assert _reconcile(app, monkeypatch, "--apply", "--max-writes", "0") == 0


def test_reconcile_fails_closed_when_the_task_moved(app, client, project, monkeypatch):
    """A repair is conditioned on what was read: a task that moved between the
    scan and the write is left alone (``skipped_changed``)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB only")
    rc = _load("reconcile_sprint_pointers")
    from app.storage import keys as K
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    _sprint(app, SLUG, "S1", "M1")
    _sprint(app, SLUG, "S2", "M1")
    t = _call(app, "create_task", SLUG, {"key": "R-1", "title": "r", "sprint": "S1"})
    table = app._dynamo_table
    table.delete_item(Key={"PK": K.pk(SLUG), "SK": K.sprint_item_sk("S1", "task", t.public_id)})
    items = list(rc.G.scan_all_items(table, SLUG))
    findings, _ = rc.classify(items)
    assert [f.shape for f in findings] == ["missing_task"]
    assert client.patch(f"{API}/tasks/R-1", json={"sprint": "S2"}).status_code == 200
    pid = next(i for i in items if i["SK"] == K.project_sk())["public_id"]
    from botocore.exceptions import ClientError
    with pytest.raises(ClientError) as exc:
        table.meta.client.transact_write_items(
            TransactItems=rc.actions_for(findings[0], pid, table.name))
    reasons = [r.get("Code") for r in exc.value.response.get("CancellationReasons", [])]
    assert reasons[0] == "ConditionalCheckFailed", exc.value.response
    assert "Item" not in table.get_item(
        Key={"PK": K.pk(SLUG), "SK": K.sprint_item_sk("S1", "task", t.public_id)})


def test_reconcile_refuses_an_unknown_project(app, monkeypatch):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB only")
    rc = _load("reconcile_sprint_pointers")
    monkeypatch.setenv("DYNAMODB_TABLE", app._dynamo_table.name)
    assert rc.main(["--project", "no-such-project"]) == 2


# --------------------------------------------------------------------------- #
# round-2 fixes (security P2-1, P2-2, P2-3)
# --------------------------------------------------------------------------- #
def test_an_epic_in_a_hundred_sprints_imports_on_both_backends(app, client, project):
    """P2-1: a group bigger than one transaction is split, never a 503."""
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    keys = [f"S{i:03d}" for i in range(100)]
    for k in keys:
        _sprint(app, SLUG, k, "M1")
    _call(app, "create_epic", SLUG, {"key": "OLD", "title": "existing"})
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": "Demo"},
           "epics": [{"key": "OLD", "title": "existing", "sprints": keys},
                     {"key": "NEW", "title": "new", "sprints": keys}],
           "tasks": []}
    r = client.post(f"{API}/import", json=doc)
    assert r.status_code == 200, r.get_json()
    for e in ("OLD", "NEW"):
        assert client.get(f"{API}/epics/{e}").get_json()["sprints"] == keys
    items = client.get(f"{API}/sprints/S099/items?kind=epic").get_json()
    assert sorted(x["key"] for x in items) == ["NEW", "OLD"]


def test_plan_lists_are_capped(client, project):
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": "Demo"},
           "milestones": [{"key": f"M{i}", "title": "m"} for i in range(1001)],
           "epics": [], "tasks": []}
    assert client.post(f"{API}/import", json=doc).status_code == 422


def test_settings_changed_after_the_check_are_refused(app, project):
    """P2-3: the import re-checks its change set against what the caller was
    allowed; a setting changed in between is a 409 and nothing is written."""
    from app.storage.errors import Conflict
    doc = {"project": {"sprint_policy": "advisory"}, "epics": [],
           "tasks": [{"public_id": str(uuid.uuid4()), "key": "X-1", "title": "x"}]}
    with pytest.raises(Conflict):
        _call(app, "import_doc", SLUG, doc, allowed_settings=frozenset())
    assert _call(app, "get_project", SLUG).sprint_policy is None
    with app.app_context():
        assert app.storage.list_tasks(SLUG, {"offset": 0, "limit": 100}) == []
    out = _call(app, "import_doc", SLUG, doc, allowed_settings=frozenset({"sprint_policy"}))
    assert out["project_settings_updated"] == ["sprint_policy"]


def test_duplicate_epic_rows_last_wins_and_recount_is_zero(app, client, project):
    """reviewer P2-1 / data F5, F6: the last row of a repeated epic key wins on
    both backends, and an unknown sprint is counted only when the backlog
    membership is actually added."""
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": "Demo"},
           "epics": [{"key": "E", "title": "E", "sprints": ["NOPE"]},
                     {"key": "E", "title": "E", "sprints": ["NOPE2"]}], "tasks": []}
    body = client.post(f"{API}/import", json=doc).get_json()
    assert body["sprint_unknown_to_backlog"] == 1, body
    assert client.get(f"{API}/epics/E").get_json()["sprints"] == ["backlog"]
    assert client.post(f"{API}/import", json=doc).get_json()["sprint_unknown_to_backlog"] == 0


def test_placement_uses_the_sprint_state_at_write_time(app, client, project, monkeypatch):
    """reliability P1-2: a sprint that closes after the import read it never
    receives an open task (Postgres decides on the locked rows; DynamoDB's
    state check refuses the write with a retry-safe 503 and the re-send
    decides again)."""
    from app.storage import sprint_port
    assert client.patch(API, json={"sprint_policy": "advisory"}).status_code == 200
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    _sprint(app, SLUG, "S1", "M1")
    _call(app, "start_sprint", SLUG, "S1")
    real = sprint_port.prepare
    fired = []

    def racing(be, slug, doc, allowed=None):
        out = real(be, slug, doc, allowed)
        if not fired:
            fired.append(1)
            be.close_sprint(slug, "S1", "backlog", confirm_cross_milestone=True)
        return out
    monkeypatch.setattr(sprint_port, "prepare", racing)
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": "Demo"},
           "epics": [], "tasks": [{"public_id": str(uuid.uuid4()), "key": "X-1",
                                   "title": "x", "status": "todo", "sprint": "S1"}]}
    r = client.post(f"{API}/import", json=doc)
    if r.status_code == 503:   # DynamoDB: the write saw the change
        r = client.post(f"{API}/import", json=doc)
    assert r.status_code == 200, r.get_json()
    assert client.get(f"{API}/sprints/S1").get_json()["state"] == "closed"
    assert client.get(f"{API}/tasks/X-1").get_json()["sprint"] == "backlog"


def test_reconcile_repairs_a_task_without_sprint_entered_at(app, client, project,
                                                            monkeypatch, capsys):
    """reviewer P2-2 / data F2: the hand-repaired shape; afterwards the close
    sweep carries the task (the close needs the pointer)."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB only")
    from app.storage import keys as K
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    _sprint(app, SLUG, "S1", "M1")
    _call(app, "start_sprint", SLUG, "S1")
    t = _call(app, "create_task", SLUG, {"key": "R-1", "title": "r", "sprint": "S1"})
    table = app._dynamo_table
    pk = K.pk(SLUG)
    table.delete_item(Key={"PK": pk, "SK": K.sprint_item_sk("S1", "task", t.public_id)})
    table.update_item(Key={"PK": pk, "SK": K.task_sk(t.public_id)},
                      UpdateExpression="REMOVE sprint_entered_at")
    assert _reconcile(app, monkeypatch, "--apply") == 0
    assert "missing_task=1/1" in capsys.readouterr().out
    _call(app, "close_sprint", SLUG, "S1", "backlog", confirm_cross_milestone=True)
    assert client.get(f"{API}/tasks/R-1").get_json()["sprint"] == "backlog"


def test_an_existing_task_move_re_decides_in_the_same_request(app, client, project,
                                                               monkeypatch):
    """data-reviewer r2 P2: moving an EXISTING task into a sprint that closes
    after the import read it re-reads the sprint and places the task in
    ``backlog`` within ONE request on both backends."""
    from app.storage import sprint_port
    assert client.patch(API, json={"sprint_policy": "advisory"}).status_code == 200
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    _sprint(app, SLUG, "S1", "M1")
    _call(app, "start_sprint", SLUG, "S1")
    pub = str(uuid.uuid4())
    row = {"public_id": pub, "key": "X-1", "title": "x", "status": "todo",
           "sprint": "backlog"}
    doc = {"format": "spec-server-full/v1", "project": {"slug": SLUG, "name": "Demo"},
           "epics": [], "tasks": [row]}
    assert client.post(f"{API}/import", json=doc).status_code == 200
    real = sprint_port.prepare
    fired = []

    def racing(be, slug, d, allowed=None):
        out = real(be, slug, d, allowed)
        if not fired:
            fired.append(1)
            be.close_sprint(slug, "S1", "backlog", confirm_cross_milestone=True)
        return out
    monkeypatch.setattr(sprint_port, "prepare", racing)
    row["sprint"] = "S1"
    row["title"] = "moved"
    r = client.post(f"{API}/import", json=doc)
    assert r.status_code == 200, r.get_json()
    t = client.get(f"{API}/tasks/X-1").get_json()
    assert t["sprint"] == "backlog" and t["title"] == "moved"
    assert client.get(f"{API}/tasks?sprint=S1").get_json() == []
