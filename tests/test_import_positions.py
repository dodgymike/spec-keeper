"""850e6222: a SPEC.md carries ORDER, not positions.

An API-created task sits at position 1000.0 while ``parse_spec`` numbers a
document 1.0, 2.0, ...; comparing the two made the first export-then-import
round-trip report every API-created task ``updated`` and bump its version.
The import now keeps every stored position the document's order agrees with,
and still applies a reorder (rewriting only the task that moved). Runs on both
backends via the ``client``/``project`` fixtures (TEST_BACKENDS)."""
from __future__ import annotations

from app.specmd import ParsedTask, render_spec, resolve_import_positions

B = "/api/v1/projects/demo"
MD = {"Content-Type": "text/markdown"}


def _tasks(client):
    return {t["key"]: t for t in client.get(f"{B}/tasks").get_json()}


def _order(text, keys):
    """The keys' task lines in document order."""
    found = []
    for line in text.splitlines():
        for k in keys:
            if line.startswith("- [") and f"] {k} · " in line:
                found.append(k)
    return found


def _seed(client):
    assert client.post(f"{B}/epics", json={
        "key": "EP", "title": "Epic", "section": "backlog"}).status_code == 201
    for key in ("RT-1", "RT-2", "RT-3"):        # default position 1000.0
        assert client.post(f"{B}/tasks", json={
            "key": key, "title": f"Task {key}"}).status_code == 201
    for key in ("EP-1", "EP-2"):
        assert client.post(f"{B}/tasks", json={
            "key": key, "title": f"Task {key}", "epic_key": "EP"}).status_code == 201


def test_first_round_trip_of_api_created_tasks_is_a_no_op(client, project):
    _seed(client)
    before = _tasks(client)
    assert {t["position"] for t in before.values()} == {1000.0}
    text = client.get(f"{B}/export").get_data(as_text=True)

    r = client.post(f"{B}/import", data=text, headers=MD)
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert (body["created"], body["updated"], body["unchanged"]) == (0, 0, 5), body

    after = _tasks(client)
    for key, t in before.items():
        assert after[key]["version"] == t["version"] == 1, key
        assert after[key]["position"] == 1000.0, key
    assert client.get(f"{B}/export").get_data(as_text=True) == text


def test_reorder_in_markdown_applies_and_rewrites_only_the_moved_task(client, project):
    _seed(client)
    text = client.get(f"{B}/export").get_data(as_text=True)
    keys = ["RT-1", "RT-2", "RT-3"]
    assert _order(text, keys) == keys          # tied positions render by key
    lines = text.splitlines(keepends=True)
    i3 = next(i for i, l in enumerate(lines) if "] RT-3 · " in l)
    i1 = next(i for i, l in enumerate(lines) if "] RT-1 · " in l)
    moved = lines.pop(i3)
    lines.insert(i1, moved)                     # RT-3 to the top
    reordered = "".join(lines)

    r = client.post(f"{B}/import", data=reordered, headers=MD)
    body = r.get_json()
    assert (body["created"], body["updated"], body["unchanged"]) == (0, 1, 4), body

    after = _tasks(client)
    assert after["RT-3"]["version"] == 2
    assert after["RT-3"]["position"] < 1000.0
    for key in ("RT-1", "RT-2", "EP-1", "EP-2"):
        assert after[key]["version"] == 1, key
        assert after[key]["position"] == 1000.0, key

    exported = client.get(f"{B}/export").get_data(as_text=True)
    assert _order(exported, keys) == ["RT-3", "RT-1", "RT-2"]
    # ... and the reordered document is now itself a no-op round-trip.
    again = client.post(f"{B}/import", data=exported, headers=MD).get_json()
    assert (again["updated"], again["unchanged"]) == (0, 5), again


def test_new_task_lands_where_the_document_places_it(client, project):
    for key, pos in (("NT-1", 10.0), ("NT-3", 20.0)):
        assert client.post(f"{B}/tasks", json={
            "key": key, "title": key, "position": pos}).status_code == 201
    doc = ("## Backlog\n\n- [ ] NT-1 · NT-1\n- [ ] NT-2 · NT-2\n"
           "- [ ] NT-3 · NT-3\n")
    body = client.post(f"{B}/import", data=doc, headers=MD).get_json()
    assert (body["created"], body["updated"], body["unchanged"]) == (1, 0, 2), body
    after = _tasks(client)
    assert 10.0 < after["NT-2"]["position"] < 20.0
    assert (after["NT-1"]["version"], after["NT-3"]["version"]) == (1, 1)
    exported = client.get(f"{B}/export").get_data(as_text=True)
    assert _order(exported, ["NT-1", "NT-2", "NT-3"]) == ["NT-1", "NT-2", "NT-3"]


# --- the shared resolver (pure; identical on both backends by construction) --- #

def _pt(key, pos, section="backlog", epic=None):
    return ParsedTask(key=key, title=key, position=pos, section=section, epic_key=epic)


def _resolve(order, stored, **kw):
    tasks = {k: _pt(k, float(i + 1), **kw) for i, k in enumerate(order)}
    return {k: t.position for k, t in resolve_import_positions(tasks, stored).items()}


def test_resolver_keeps_positions_the_document_agrees_with():
    stored = {k: ("backlog", None, p) for k, p in (("A", 5.0), ("B", 7.0), ("C", 9.0))}
    assert _resolve(["A", "B", "C"], stored) == {"A": 5.0, "B": 7.0, "C": 9.0}


def test_resolver_moves_only_the_reordered_task():
    stored = {k: ("backlog", None, p) for k, p in (("A", 5.0), ("B", 7.0), ("C", 9.0))}
    got = _resolve(["A", "C", "B"], stored)
    assert got["A"] < got["C"] < got["B"]                  # document order holds
    assert sum(got[k] != stored[k][2] for k in "ABC") == 1  # one task rewritten


def test_resolver_tied_gap_falls_back_to_document_numbering():
    stored = {k: ("backlog", None, 1000.0) for k in ("A", "B")}
    assert _resolve(["A", "N", "B"], stored) == {"A": 1.0, "N": 2.0, "B": 3.0}


def test_resolver_task_moved_from_another_group_is_placed_not_kept():
    stored = {"A": ("backlog", None, 5.0), "X": ("done", None, 1.0)}
    got = _resolve(["A", "X"], stored)
    assert got == {"A": 5.0, "X": 6.0}


def test_resolver_does_not_mutate_its_input():
    tasks = {"A": _pt("A", 1.0)}
    resolve_import_positions(tasks, {"A": ("backlog", None, 1000.0)})
    assert tasks["A"].position == 1.0


def test_render_breaks_position_ties_by_key():
    ts = [ParsedTask(key=k, title=k, position=1000.0) for k in ("Z-1", "A-1", "M-1")]
    text = render_spec("T", [], ts)
    assert _order(text, ["A-1", "M-1", "Z-1"]) == ["A-1", "M-1", "Z-1"]
