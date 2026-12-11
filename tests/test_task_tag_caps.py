"""1db572ce: task tags are capped (<= 50 tags, each 1-64 chars) on create, PATCH,
JSON import and SPEC.md import, identically on both backends."""
from __future__ import annotations

import pytest

B = "/api/v1/projects/demo"
BASE = f"{B}/tasks"

OVER = [
    pytest.param(["t%d" % i for i in range(51)], id="51-tags"),
    pytest.param(["x" * 65], id="65-char-tag"),
    pytest.param([""], id="empty-tag"),
    pytest.param(["y" * 3000], id="3000-char-tag"),
]


def _mk(client, key, tags=None):
    body = {"title": key, "key": key}
    if tags is not None:
        body["tags"] = tags
    return client.post(BASE, json=body)


def _tags_error(resp):
    assert resp.status_code == 422, resp.get_json()
    body = resp.get_json()
    assert "tags" in body["errors"]["json"], body
    return body


def test_create_at_the_limits_is_accepted(client, project):
    tags = ["%02d" % i + "a" * 62 for i in range(50)]
    assert all(len(t) == 64 for t in tags)
    r = _mk(client, "OK-1", tags)
    assert r.status_code == 201, r.get_json()
    assert len(r.get_json()["tags"]) == 50


@pytest.mark.parametrize("tags", OVER)
def test_create_over_the_limits_is_422(client, project, tags):
    _tags_error(_mk(client, "BAD-1", tags))
    assert client.get(BASE).get_json() == []


@pytest.mark.parametrize("tags", OVER)
def test_patch_over_the_limits_is_422_and_task_unchanged(client, project, tags):
    task = _mk(client, "P-1", ["keep"]).get_json()
    r = client.patch(f"{BASE}/P-1", json={"tags": tags},
                     headers={"If-Match": f'"v{task["version"]}"'})
    _tags_error(r)
    after = client.get(f"{BASE}/P-1").get_json()
    assert after["version"] == task["version"]
    assert after["tags"] == ["keep"]


def _json_doc(client):
    r = client.get(f"{B}/export?format=json")
    assert r.status_code == 200
    return r.get_json()


@pytest.mark.parametrize("tags", OVER)
def test_json_import_over_the_limits_is_422_and_writes_nothing(client, project, tags):
    assert _mk(client, "J-1", ["a"]).status_code == 201
    doc = _json_doc(client)
    victim = doc["tasks"][0] if "tasks" in doc else doc["epics"][0]["tasks"][0]
    victim["tags"] = tags
    other = dict(victim, key="J-2", title="J-2", tags=["fine"])
    other.pop("public_id", None)
    (doc["tasks"] if "tasks" in doc else doc["epics"][0]["tasks"]).append(other)
    r = client.post(f"{B}/import", json=doc)
    assert r.status_code == 422, r.get_json()
    after = {t["key"]: t for t in client.get(BASE).get_json()}
    assert set(after) == {"J-1"}
    assert after["J-1"]["tags"] == ["a"]


def test_specmd_validator_rejects_over_cap_tags_per_task():
    """``validate_parsed_task`` (called by BOTH adapters) turns a bad task into a
    per-task ``failed`` row. The SPEC.md parser cannot currently produce a tag
    from a non-meta token, so the cap is defence in depth and tested directly."""
    from app.specmd import ParsedTask, TaskValidationError, validate_parsed_task

    def pt(tags):
        return ParsedTask(key="E-1", title="t", status="todo", tags=tags)

    validate_parsed_task(pt(["a" * 64] * 50))
    for bad in (["z" * 65], [""], ["t%d" % i for i in range(51)]):
        with pytest.raises(TaskValidationError) as ei:
            validate_parsed_task(pt(bad))
        assert "E-1" in str(ei.value) and "z" * 65 not in str(ei.value)


def test_specmd_import_with_long_paren_tag_does_not_error(client, project):
    doc = ("# Demo\n\n## To Do\n\n### EPIC E — Epic\n\n"
           f"- [ ] E-1 · Long (BE, {'z' * 3000}).\n- [ ] E-2 · Fine (BE).\n")
    r = client.post(f"{B}/import", data=doc, headers={"Content-Type": "text/markdown"})
    assert r.status_code == 200, r.get_json()
    assert {t["key"] for t in client.get(BASE).get_json()} == {"E-1", "E-2"}
