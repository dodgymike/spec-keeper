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


# --- fix round 1 (test-engineer on e874d3c): group moves, k>1 gaps, all-new --- #

def _resolve_rows(rows, stored):
    """rows: (key, section, epic) in document order."""
    tasks = {k: _pt(k, float(i + 1), section=s, epic=e) for i, (k, s, e) in enumerate(rows)}
    return {k: t.position for k, t in resolve_import_positions(tasks, stored).items()}


def test_resolver_task_moved_out_of_an_epic_is_placed_not_kept():
    stored = {"A": ("backlog", None, 5.0), "X": ("backlog", "EP", 6.0),
              "B": ("backlog", None, 7.0)}
    got = _resolve_rows([("A", "backlog", None), ("B", "backlog", None),
                         ("X", "backlog", None)], stored)
    # X's stored 6.0 would fit between A and B; moved out of EP it is placed
    # after B, where the document puts it.
    assert (got["A"], got["B"]) == (5.0, 7.0) and got["X"] > 7.0


def test_resolver_task_moved_between_epics_is_placed_not_kept():
    stored = {"A": ("backlog", "E2", 5.0), "X": ("backlog", "E1", 6.0),
              "B": ("backlog", "E2", 7.0)}
    got = _resolve_rows([("A", "backlog", "E2"), ("B", "backlog", "E2"),
                         ("X", "backlog", "E2")], stored)
    assert (got["A"], got["B"]) == (5.0, 7.0) and got["X"] > 7.0


def test_resolver_empty_stored_epic_matches_no_epic():
    stored = {"A": ("backlog", "", 5.0), "B": ("backlog", None, 7.0)}
    got = _resolve_rows([("A", "backlog", None), ("B", "backlog", None)], stored)
    assert got == {"A": 5.0, "B": 7.0}


def test_resolver_task_moved_between_sections_sits_between_neighbours():
    stored = {"A": ("backlog", None, 5.0), "X": ("done", None, 6.0),
              "B": ("backlog", None, 9.0)}
    got = _resolve_rows([("A", "backlog", None), ("B", "backlog", None),
                         ("X", "backlog", None)], stored)
    assert (got["A"], got["B"]) == (5.0, 9.0) and got["X"] == 10.0
    got = _resolve_rows([("A", "backlog", None), ("X", "backlog", None),
                         ("B", "backlog", None)],
                        {**stored, "X": ("done", None, 1.0)})
    assert got == {"A": 5.0, "X": 7.0, "B": 9.0}


def test_resolver_appends_and_prepends_several():
    stored = {"A": ("backlog", None, 5.0), "B": ("backlog", None, 7.0)}
    assert _resolve(["A", "B", "N1", "N2"], stored) == \
        {"A": 5.0, "B": 7.0, "N1": 8.0, "N2": 9.0}
    # prepend: spread over (0, first kept), never negative (claim-index order)
    assert _resolve(["N1", "N2", "A", "B"], stored) == \
        {"N1": 1.6667, "N2": 3.3333, "A": 5.0, "B": 7.0}
    # placed positions sit on the 4-decimal grid keys.gsi1_sk keeps
    assert _resolve(["A", "N1", "N2", "B"], stored) == \
        {"A": 5.0, "N1": 5.6667, "N2": 6.3333, "B": 7.0}


def test_resolver_never_places_a_non_positive_position():
    stored = {"A": ("backlog", None, 1.0), "B": ("backlog", None, 2.0)}
    got = _resolve(["N1", "N2", "N3", "A", "B"], stored)
    assert got == {"N1": 0.25, "N2": 0.5, "N3": 0.75, "A": 1.0, "B": 2.0}
    # a first kept task at or below 0 leaves no positive room: fallback
    stored = {"A": ("backlog", None, -3.0), "B": ("backlog", None, 2.0)}
    assert _resolve(["N1", "A", "B"], stored) == {"N1": 1.0, "A": 2.0, "B": 3.0}
    # an append after a negative kept task would be -4.0: increasing, but a
    # negative claim-index key; only the positivity check stops it (test gate)
    stored = {"A": ("backlog", None, -5.0)}
    assert _resolve(["A", "N"], stored) == {"A": 1.0, "N": 2.0}


def test_resolver_gap_narrower_than_the_claim_index_grid_falls_back():
    # 1.0 and 1.00004 differ, but both are 1.0000 on gsi1_sk's 4 decimal
    # places, so a task between them could claim out of order on DynamoDB.
    stored = {"A": ("backlog", None, 1.0), "B": ("backlog", None, 1.00004)}
    assert _resolve(["A", "N", "B"], stored) == {"A": 1.0, "N": 2.0, "B": 3.0}
    # raw 0.99996 < 1.0 < 1.00006, but the placed 1.0 equals 0.99996 at 4
    # decimal places: only the on-grid comparison sees the tie (test gate)
    stored = {"A": ("backlog", None, 0.99996), "B": ("backlog", None, 1.00006)}
    assert _resolve(["A", "N", "B"], stored) == {"A": 1.0, "N": 2.0, "B": 3.0}
    stored = {"A": ("backlog", None, 1.0), "B": ("backlog", None, 1.0003)}
    assert _resolve(["A", "N", "B"], stored) == {"A": 1.0, "N": 1.0002, "B": 1.0003}


def test_resolver_all_new_group_takes_document_numbering():
    assert _resolve(["X", "Y", "Z"], {}) == {"X": 1.0, "Y": 2.0, "Z": 3.0}


def _move_line(text, key, line_prefix, after=False):
    lines = text.splitlines(keepends=True)
    i = next(i for i, l in enumerate(lines) if f"] {key} · " in l)
    moved = lines.pop(i)
    j = next(i for i, l in enumerate(lines) if l.startswith(line_prefix))
    lines.insert(j + 1 if after else j, moved)
    return "".join(lines)


def test_moving_a_task_into_an_epic_in_markdown(client, project):
    _seed(client)
    text = client.get(f"{B}/export").get_data(as_text=True)
    moved = _move_line(text, "RT-2", "- [ ] EP-2 · ", after=True)   # into EP, last
    body = client.post(f"{B}/import", data=moved, headers=MD).get_json()
    assert (body["created"], body["updated"], body["unchanged"]) == (0, 1, 4), body
    after = _tasks(client)
    assert after["RT-2"]["epic_key"] == "EP" and after["RT-2"]["version"] == 2
    for key in ("RT-1", "RT-3", "EP-1", "EP-2"):
        assert after[key]["version"] == 1, key
    exported = client.get(f"{B}/export").get_data(as_text=True)
    assert _order(exported, ["EP-1", "EP-2", "RT-2"]) == ["EP-1", "EP-2", "RT-2"]
    again = client.post(f"{B}/import", data=exported, headers=MD).get_json()
    assert (again["updated"], again["unchanged"]) == (0, 5), again


def test_moving_a_task_between_sections_in_markdown(client, project):
    for key, pos in (("SC-1", 10), ("SC-2", 20), ("SC-3", 30)):   # integer positions
        assert client.post(f"{B}/tasks", json={
            "key": key, "title": key, "position": pos}).status_code == 201
    assert client.post(f"{B}/tasks", json={
        "key": "DN-1", "title": "DN-1", "position": 5, "section": "completed",
        }).status_code == 201
    text = client.get(f"{B}/export").get_data(as_text=True)
    noop = client.post(f"{B}/import", data=text, headers=MD).get_json()
    assert (noop["updated"], noop["unchanged"]) == (0, 4), noop

    moved = _move_line(text, "DN-1", "- [ ] SC-3 · ")    # completed -> backlog
    body = client.post(f"{B}/import", data=moved, headers=MD).get_json()
    assert (body["created"], body["updated"], body["unchanged"]) == (0, 1, 3), body
    after = _tasks(client)
    assert after["DN-1"]["section"] == "backlog" and after["DN-1"]["version"] == 2
    assert 20 < after["DN-1"]["position"] < 30
    assert [after[k]["version"] for k in ("SC-1", "SC-2", "SC-3")] == [1, 1, 1]
    exported = client.get(f"{B}/export").get_data(as_text=True)
    assert _order(exported, ["SC-1", "SC-2", "DN-1", "SC-3"]) == \
        ["SC-1", "SC-2", "DN-1", "SC-3"]
    again = client.post(f"{B}/import", data=exported, headers=MD).get_json()
    assert (again["updated"], again["unchanged"]) == (0, 4), again


def test_insert_between_tied_tasks_renumbers_that_group(client, project):
    _seed(client)
    text = client.get(f"{B}/export").get_data(as_text=True)
    lines = text.splitlines(keepends=True)
    i = next(i for i, l in enumerate(lines) if "] RT-2 · " in l)
    lines.insert(i, "- [ ] RT-9 · Inserted\n")
    body = client.post(f"{B}/import", data="".join(lines), headers=MD).get_json()
    assert (body["created"], body["updated"], body["unchanged"]) == (1, 3, 2), body
    after = _tasks(client)
    assert [after[k]["version"] for k in ("RT-1", "RT-2", "RT-3")] == [2, 2, 2]
    assert [after[k]["version"] for k in ("EP-1", "EP-2")] == [1, 1]
    exported = client.get(f"{B}/export").get_data(as_text=True)
    keys = ["RT-1", "RT-9", "RT-2", "RT-3"]
    assert _order(exported, keys) == keys
    again = client.post(f"{B}/import", data=exported, headers=MD).get_json()
    assert (again["updated"], again["unchanged"]) == (0, 6), again


def test_prepended_tasks_claim_in_document_order(client, project):
    """data-reviewer (e874d3c): tasks prepended above a group imported at 1.0,
    2.0 get positive positions, so claim-next (DynamoDB: the zero-padded GSI1 sort
    key) hands them out in document order, the same as Postgres."""
    doc = "## Backlog\n\n- [ ] CL-A · A\n- [ ] CL-B · B\n"
    assert client.post(f"{B}/import", data=doc, headers=MD).status_code == 200
    doc = ("## Backlog\n\n- [ ] CL-1 · 1\n- [ ] CL-2 · 2\n- [ ] CL-3 · 3\n"
           "- [ ] CL-A · A\n- [ ] CL-B · B\n")
    body = client.post(f"{B}/import", data=doc, headers=MD).get_json()
    assert (body["created"], body["updated"], body["unchanged"]) == (3, 0, 2), body
    assert all(t["position"] > 0 for t in _tasks(client).values())
    got = []
    for _ in range(5):
        r = client.post(f"{B}/tasks/claim-next", json={"agent": "claimer"})
        assert r.status_code == 200, r.get_data(as_text=True)
        got.append(r.get_json()["key"])
    assert got == ["CL-1", "CL-2", "CL-3", "CL-A", "CL-B"]


def test_resolver_non_finite_stored_position_is_placed_not_kept():
    for bad in (float("nan"), float("inf")):
        stored = {"A": ("backlog", None, 1.0), "B": ("backlog", None, bad)}
        got = _resolve(["A", "B", "N"], stored)
        assert got == {"A": 1.0, "B": 2.0, "N": 3.0}, bad
