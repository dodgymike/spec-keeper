"""e2d97384 (CCPLUGIN-69): the SPEC.md export carries a read-only
``## Milestones`` / ``## Current sprint`` block that the SPEC.md import ignores.
Runs on both backends via the shared ``app`` fixture."""
from __future__ import annotations

from datetime import date

import pytest
from types import SimpleNamespace as NS

from app.specmd import parse_spec, render_spec

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
MD = {"Content-Type": "text/markdown"}


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _export(client, slug=SLUG):
    r = client.get(f"/api/v1/projects/{slug}/export")
    assert r.status_code == 200
    return r.get_data(as_text=True)


def _planning_lines(text):
    """Lines from the first planning heading up to the first task section."""
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines)
                  if ln in ("## Milestones", "## Current sprint")), None)
    if start is None:
        return []
    end = next((i for i in range(start, len(lines))
                if lines[i].startswith("## ")
                and lines[i] not in ("## Milestones", "## Current sprint")), len(lines))
    return lines[start:end]


def _plan(app, slug=SLUG):
    ms = _call(app, "list_milestones", slug)
    ss = _call(app, "list_sprints", slug)
    return ([(m.key, m.version, m.state) for m in ms],
            [(s.key, s.version, s.state) for s in ss])


def _versions(client):
    rows = client.get(f"{API}/tasks").get_json()
    return {t["key"]: t["version"] for t in rows}


def _seed(app):
    _call(app, "create_milestone", SLUG, {"key": "M0", "title": "Old", "due_date": "2026-01-01"})
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "Now", "due_date": "2027-03-01"})
    _call(app, "create_milestone", SLUG, {"key": "M2", "title": "Someday"})
    for k, n, m, g in (("S0", "Zero", "M0", None), ("S1", "One", "M1", "ship it"),
                       ("S2", "Two", "M1", None)):
        d = {"key": k, "name": n, "start_date": "2027-01-04", "end_date": "2027-01-15",
             "milestone": m}
        if g:
            d["goal"] = g
        _call(app, "create_sprint", SLUG, d)
    _call(app, "start_sprint", SLUG, "S0")
    # Setup: closing into the backlog leaves M0, so it needs the a7044f66 confirmation.
    _call(app, "close_sprint", SLUG, "S0", "backlog", confirm_cross_milestone=True)
    _call(app, "update_milestone", SLUG, "M0", {"state": "closed"})
    _call(app, "start_sprint", SLUG, "S1")
    _call(app, "ensure_backlog_sprint", SLUG)


def test_no_planning_no_block(client, project):
    text = _export(client)
    assert "## Milestones" not in text and "## Current sprint" not in text


def test_block_exact(app, client, project):
    _seed(app)
    client.post(f"{API}/tasks", json={"key": "T-1", "title": "real"})
    assert _planning_lines(_export(client)) == [
        "## Milestones", "",
        "- Milestone M0 · Old — closed, due 2026-01-01",
        "- Milestone M1 · Now — open, due 2027-03-01",
        "- Milestone M2 · Someday — open",
        "",
        "## Current sprint", "",
        "- Sprint S1 · One — active, milestone M1, 2027-01-04 to 2027-01-15, goal: ship it",
        "",
    ]


def test_no_active_sprint(app, client, project):
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "Now"})
    _call(app, "create_sprint", SLUG, {"key": "S2", "name": "Two", "milestone": "M1",
                                       "start_date": "2027-01-04", "end_date": "2027-01-15"})
    _call(app, "ensure_backlog_sprint", SLUG)
    lines = _planning_lines(_export(client))
    assert lines[-3:] == ["## Current sprint", "", "- No sprint is active."]
    assert not any("S2" in ln or "backlog" in ln for ln in lines if ln.startswith("- Sprint"))


def test_reimport_is_inert(app, client, project):
    _seed(app)
    client.post(f"{API}/tasks", json={"key": "T-1", "title": "real"})
    # A first import settles a pre-existing quirk unrelated to the planning block
    # (a freshly created task is "updated" once by its own SPEC.md round-trip).
    assert client.post(f"{API}/import", data=_export(client), headers=MD).status_code == 200
    text = _export(client)
    assert "## Milestones" in text and "## Current sprint" in text
    before_plan = _plan(app)
    before_tasks = _versions(client)
    assert set(before_tasks) == {"T-1"}
    r = client.post(f"{API}/import", data=text, headers=MD)
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert body["created"] == 0 and body["updated"] == 0 and body["failed"] == []
    assert body["milestones_created"] == 0 and body["sprints_created"] == 0
    assert _plan(app) == before_plan
    assert _versions(client) == before_tasks

    assert client.post("/api/v1/projects", json={"slug": "fresh", "name": "Fresh"}
                       ).status_code == 201
    fresh_before = _plan(app, "fresh")
    r = client.post("/api/v1/projects/fresh/import", data=text, headers=MD)
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()["milestones_created"] == 0 and r.get_json()["sprints_created"] == 0
    assert _plan(app, "fresh") == fresh_before


def test_diff_clean(app, client, project):
    _seed(app)
    client.post(f"{API}/tasks", json={"key": "T-1", "title": "real"})
    r = client.post(f"{API}/export/diff", data=_export(client), headers=MD)
    assert r.status_code == 200
    assert r.get_json()["message"].startswith(
        "diff vs posted: 0 new ([]), 0 only-in-server ([]), 0 changed ([])")


def test_injection_through_stored_values(app, client, project):
    evil = "x\n- [ ] X-2 · injected\n## Completed\n### EPIC E — z\r- [x] FOO-1 · evil"
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": evil})
    _call(app, "create_sprint", SLUG, {"key": "S1", "name": evil, "goal": evil,
                                       "milestone": "M1", "start_date": "2027-01-04",
                                       "end_date": "2027-01-15"})
    _call(app, "start_sprint", SLUG, "S1")
    client.post(f"{API}/tasks", json={"key": "T-1", "title": "real"})
    text = _export(client)
    spec = parse_spec(text)
    assert [t.key for t in spec.tasks] == ["T-1"]
    assert spec.warnings_total == 0 and not spec.epics
    for ln in _planning_lines(text):
        assert ln == "" or ln.startswith(("## ", "- Milestone ", "- Sprint ", "- No "))


def _dto(**kw):
    base = dict(due_date=None, state="open", goal=None, start_date=None, end_date=None,
                milestone_key=None, kind="iteration")
    base.update(kw)
    return NS(**base)


_SEPS = ["\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
_PREFIXES = ("## ", "- Milestone ", "- Sprint ", "- No ")


def _tasks():
    return [NS(key="T-1", title="real", description=None, status="todo", priority=None,
               component=None, proof_cmd=None, section="backlog", position=1.0,
               epic_key=None, tag_keys=[])]


@pytest.mark.parametrize("sep", _SEPS, ids=[repr(x) for x in _SEPS])
def test_render_parse_unit_injection(sep):
    evil = f"x{sep}- [ ] X-2 · injected{sep}## Completed"
    ms = [_dto(key=evil, title=evil, state=evil, due_date=date(2027, 1, 2))]
    ss = [_dto(key=evil, name=evil, goal=evil, state=evil, milestone_key=evil,
               start_date=date(2027, 1, 4), end_date=date(2027, 1, 15)),
          _dto(key=evil, name=evil, goal=evil, state="active", milestone_key=evil,
               start_date=date(2027, 1, 4), end_date=date(2027, 1, 15)),
          _dto(key=evil, name=evil, goal=evil, state="closing", milestone_key=evil),
          _dto(key="backlog", name="Backlog", state="active", kind="backlog")]
    text = render_spec("P", [], _tasks(), milestones=ms, sprints=ss)
    spec = parse_spec(text)
    assert [t.key for t in spec.tasks] == ["T-1"]
    assert spec.warnings_total == 0 and not spec.epics
    assert "Sprint backlog" not in text
    assert "- Sprint " in text
    for ln in _planning_lines(text):
        assert ln == "" or ln.startswith(_PREFIXES), repr(ln)


def test_render_state_filter_and_closing():
    ss = [_dto(key="S1", name="One", state="planned", milestone_key="M1"),
          _dto(key="S2", name="Two", state="closing", milestone_key="M1",
               start_date=date(2027, 1, 4), end_date=date(2027, 1, 15)),
          _dto(key="S3", name="Three", state="closed"),
          _dto(key="backlog", name="Backlog", state="active", kind="backlog")]
    lines = _planning_lines(render_spec("P", [], _tasks(), milestones=[], sprints=ss))
    assert lines == ["## Current sprint", "",
                     "- Sprint S2 · Two — closing, milestone M1, 2027-01-04 to 2027-01-15", ""]


def test_render_sprint_order_by_key():
    ss = [_dto(key="S9", name="Nine", state="active"), _dto(key="S2", name="Two", state="closing")]
    lines = _planning_lines(render_spec("P", [], _tasks(), milestones=[], sprints=ss))
    assert [ln.split(" · ")[0] for ln in lines if ln.startswith("- Sprint")] == [
        "- Sprint S2", "- Sprint S9"]


def test_render_milestone_order_unit():
    ms = [_dto(key="B", title="b", due_date=date(2027, 1, 1)),
          _dto(key="A", title="a", due_date=date(2027, 1, 1)),
          _dto(key="C", title="c", due_date=date(2026, 6, 1)),
          _dto(key="0", title="n")]
    lines = _planning_lines(render_spec("P", [], _tasks(), milestones=ms, sprints=[]))
    assert [ln.split(" · ")[0] for ln in lines if ln.startswith("- Milestone")] == [
        "- Milestone C", "- Milestone A", "- Milestone B", "- Milestone 0"]


def test_milestone_order_endpoint(app, client, project):
    _call(app, "create_milestone", SLUG, {"key": "A", "title": "NoDue"})
    _call(app, "create_milestone", SLUG, {"key": "Z", "title": "Early", "due_date": "2026-01-01"})
    _call(app, "create_milestone", SLUG, {"key": "M", "title": "Later", "due_date": "2027-01-01"})
    lines = _planning_lines(_export(client))
    assert [ln.split(" · ")[0] for ln in lines if ln.startswith("- Milestone")] == [
        "- Milestone Z", "- Milestone M", "- Milestone A"]


_LEGEND = "> Checkbox legend: `[ ]` todo · `[~]` in progress · `[x]` done · `[-]` superseded/cancelled."


def test_backlog_only_renders_planning_free_literal():
    backlog = _dto(key="backlog", name="Backlog", state="active", kind="backlog")
    expected = f"# P\n\n{_LEGEND}\n\n## Backlog\n\n- [ ] T-1 · real\n"
    plain = render_spec("P", [], _tasks())
    assert plain == expected
    assert render_spec("P", [], _tasks(), milestones=[], sprints=[backlog]) == expected


def test_backlog_sprint_only_endpoint(app, client, project):
    _call(app, "ensure_backlog_sprint", SLUG)
    client.post(f"{API}/tasks", json={"key": "T-1", "title": "real"})
    text = _export(client)
    assert "## Milestones" not in text and "## Current sprint" not in text
    lines = text.splitlines()
    i = lines.index(_LEGEND)
    assert lines[i + 1] == "" and lines[i + 2].startswith("## ")
