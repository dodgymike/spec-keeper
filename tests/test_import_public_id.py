"""STATUSLOG-5: an imported task ``public_id`` is validated as a UUID and
canonicalised on both backends.

Postgres stores ``public_id`` in a UUID column; DynamoDB used to store the JSON
import's string verbatim, so an upper-case, braced or unhyphenated UUID became a
second identity (and a non-UUID one a task whose status-interval keys the key
encoders refuse). Now both backends reject a non-UUID into ``failed`` and store
the canonical lowercase form, so the differently-written id of an existing task
updates it instead of creating a duplicate.
"""
from __future__ import annotations

import pytest

B = "/api/v1/projects/demo"
CANON = "abcdef01-2345-6789-abcd-ef0123456789"


def _doc(*tasks):
    return {"format": "spec-server-full/v1",
            "project": {"slug": "demo", "name": "Demo"}, "epics": [],
            "tasks": [{"key": None, "status": "todo", "section": "backlog",
                       "position": 1.0, "tags": [], **t} for t in tasks]}


@pytest.mark.parametrize("bad", ["not-a-uuid", "1234", "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz"])
def test_non_uuid_public_id_is_reported_not_written(client, project, bad):
    r = client.post(f"{B}/import", json=_doc(
        {"public_id": bad, "title": "Bad id"},
        {"public_id": CANON, "title": "Good id"}))
    assert r.status_code == 207, r.get_data(as_text=True)[:400]
    j = r.get_json()
    assert j["created"] == 1
    assert len(j["failed"]) == 1 and "public_id" in j["failed"][0]["error"]
    titles = [t["title"] for t in client.get(f"{B}/tasks").get_json()]
    assert titles == ["Good id"]


@pytest.mark.parametrize("written", [
    CANON.upper(), "{" + CANON + "}", CANON.replace("-", ""), "urn:uuid:" + CANON])
def test_variant_public_id_is_stored_canonical(client, project, written):
    r = client.post(f"{B}/import", json=_doc({"public_id": written, "title": "T"}))
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    got = client.get(f"{B}/tasks").get_json()
    assert [t["public_id"] for t in got] == [CANON]
    # Reachable by its canonical id, and a status change works on it.
    assert client.get(f"{B}/tasks/{CANON}").status_code == 200
    assert client.post(f"{B}/tasks/{CANON}/status",
                       json={"status": "blocked"}).status_code == 200


def test_variant_of_existing_public_id_updates_not_duplicates(client, project):
    assert client.post(f"{B}/import", json=_doc(
        {"public_id": CANON, "title": "First"})).status_code == 200
    r = client.post(f"{B}/import", json=_doc(
        {"public_id": CANON.upper(), "title": "Second"}))
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    j = r.get_json()
    assert j["created"] == 0
    got = client.get(f"{B}/tasks").get_json()
    assert [(t["public_id"], t["title"]) for t in got] == [(CANON, "Second")]


def test_empty_public_id_still_mints(client, project):
    r = client.post(f"{B}/import", json=_doc({"public_id": "", "title": "Minted"}))
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    got = client.get(f"{B}/tasks").get_json()
    assert len(got) == 1 and got[0]["public_id"]


def test_dynamodb_legacy_noncanonical_item_is_updated_not_duplicated(app, client, project):
    """reliability-reviewer: a DynamoDB task stored BEFORE STATUSLOG-5 under a
    verbatim upper-case id must be matched by a re-import (whose id is now
    canonicalised) and updated in place, not duplicated."""
    if app.config["STORAGE_BACKEND"] != "dynamodb":
        pytest.skip("Postgres stores public_id in a UUID column, always canonical")
    legacy = CANON.upper()
    assert client.post(f"{B}/import", json=_doc(
        {"public_id": CANON, "title": "Seed"})).status_code == 200
    # Re-key the seeded item to the legacy spelling, as a pre-fix import did.
    from app.storage import keys as K
    with app.app_context():
        st = app.storage
        item = st._get(K.pk("demo"), K.task_sk(CANON), consistent=True)
        st.table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
        item["SK"] = K.task_sk(legacy)
        item["public_id"] = legacy
        st.table.put_item(Item=item)
    r = client.post(f"{B}/import", json=_doc({"public_id": legacy, "title": "Again"}))
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    assert r.get_json()["created"] == 0
    got = client.get(f"{B}/tasks").get_json()
    assert [t["title"] for t in got] == ["Again"]
