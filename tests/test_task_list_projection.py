"""LIST projection omits notes/commits (spec-server task 7972fe66, P1).

``GET /projects/{slug}/tasks`` must OMIT the ``notes``/``commits`` keys
entirely from each row -- not emit them empty. ``GET /projects/{slug}/tasks/
{ident}`` and the other single-task responses (``complete``, ``claim-next``)
must still carry both, populated. Cross-backend (``app``/``project`` fixtures
parametrise over ``STORAGE_BACKEND``); no ``postgres_only`` marks here.
"""
from __future__ import annotations

BASE = "/api/v1/projects/demo/tasks"


def _seed_task_with_note_and_commit(client, key="P-1"):
    client.post(BASE, json={"title": "t", "key": key})
    client.post(f"{BASE}/{key}/notes", json={"body": "a note"})
    client.post(f"{BASE}/{key}/commits", json={"sha": "deadbeef"})


def test_list_omits_notes_and_commits_keys(client, project):
    _seed_task_with_note_and_commit(client, "P-1")

    rows = client.get(BASE).get_json()
    assert len(rows) == 1
    row = rows[0]
    assert "notes" not in row, row
    assert "commits" not in row, row
    # Sanity: the row is otherwise the normal task shape.
    assert row["key"] == "P-1"


def test_detail_still_includes_notes_and_commits(client, project):
    _seed_task_with_note_and_commit(client, "P-2")

    detail = client.get(f"{BASE}/P-2").get_json()
    assert "notes" in detail and "commits" in detail
    assert [n["body"] for n in detail["notes"]] == ["a note"]
    assert [c["sha"] for c in detail["commits"]] == ["deadbeef"]


def test_complete_response_still_includes_notes_and_commits(client, project):
    _seed_task_with_note_and_commit(client, "P-3")

    resp = client.post(f"{BASE}/P-3/complete",
                        json={"commit_sha": "abc123", "test_summary": "ok"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert "notes" in data and "commits" in data
    assert [n["body"] for n in data["notes"]] == ["a note"]
    # The pre-existing commit plus the one recorded by /complete.
    assert {c["sha"] for c in data["commits"]} == {"deadbeef", "abc123"}


def test_claim_next_response_still_includes_notes_and_commits(client, project):
    _seed_task_with_note_and_commit(client, "P-4")

    resp = client.post(f"{BASE}/claim-next", json={"agent": "agent-a"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["key"] == "P-4"
    assert "notes" in data and "commits" in data
    assert [n["body"] for n in data["notes"]] == ["a note"]
    assert [c["sha"] for c in data["commits"]] == ["deadbeef"]


def test_list_filtered_by_status_omits_notes_and_commits(client, project):
    _seed_task_with_note_and_commit(client, "P-5")

    rows = client.get(BASE, query_string={"status": "todo"}).get_json()
    assert len(rows) == 1
    assert "notes" not in rows[0]
    assert "commits" not in rows[0]


def test_list_filtered_by_owner_omits_notes_and_commits(client, project):
    _seed_task_with_note_and_commit(client, "P-6")
    claim = client.post(f"{BASE}/claim-next", json={"agent": "agent-b"})
    assert claim.status_code == 200

    rows = client.get(BASE, query_string={"owner": "agent-b"}).get_json()
    assert len(rows) == 1
    assert rows[0]["key"] == "P-6"
    assert "notes" not in rows[0]
    assert "commits" not in rows[0]
