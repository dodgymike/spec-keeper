"""8e1e59c4: a JSON ``null`` ``carry_over_to`` is a 422 on ``close`` and
``cancel``, on both backends -- never read as "omitted".

``SprintCloseIn.carry_over_to`` does not allow ``None``, so ``{"carry_over_to":
null}`` fails schema validation before the storage adapter runs. If that ever
changed (``allow_none=True``), ``(body or {}).get("carry_over_to")`` would hand
``None`` to ``parse_target``, which treats it as absent and applies the H-S10
default target. Each scenario below therefore HAS a default (exactly one other
planned sprint of the milestone, S2), so a null read as "omitted" would answer
200 and carry the work instead of 422. The 422 must also write nothing.
"""
from __future__ import annotations

import pytest

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
DATES = {"start_date": "2027-01-04", "end_date": "2027-01-15"}


def _ok(r, status=201):
    assert r.status_code == status, r.get_json()
    return r.get_json()


def _get(client, path):
    return _ok(client.get(f"{API}{path}"), 200)


@pytest.fixture
def sprints(client, project):
    """M1 with S1 and S2 planned; one unfinished task in S1. S2 is the H-S10
    default target for S1, so an omitted target would succeed."""
    _ok(client.post(f"{API}/milestones", json={"key": "M1", "title": "M1"}))
    for key in ("S1", "S2"):
        _ok(client.post(f"{API}/sprints", json={"key": key, "name": key,
                                                "milestone": "M1", **DATES}))
    return _ok(client.post(f"{API}/tasks", json={"title": "open", "sprint": "S1"}))


@pytest.mark.parametrize("action, state", [("close", "active"), ("cancel", "planned")])
def test_null_carry_over_to_is_422_and_writes_nothing(client, sprints, action, state):
    if action == "close":
        _ok(client.post(f"{API}/sprints/S1/start"), 200)
    before = _get(client, "/sprints/S1")
    task_before = _get(client, f"/tasks/{sprints['public_id']}")

    r = client.post(f"{API}/sprints/S1/{action}", json={"carry_over_to": None},
                    headers={"If-Match": f'"v{before["version"]}"'})

    assert r.status_code == 422, r.get_json()
    assert "carry_over_to" in r.get_json()["errors"]["json"], r.get_json()
    after = _get(client, "/sprints/S1")
    assert (after["state"], after["version"], after["carry_over_to"]) == (
        state, before["version"], before["carry_over_to"])
    task_after = _get(client, f"/tasks/{sprints['public_id']}")
    assert (task_after["sprint"], task_after["version"]) == ("S1", task_before["version"])
    # The control: omitting the field takes the default, so the 422 above is
    # the null itself and not a missing target.
    r = client.post(f"{API}/sprints/S1/{action}",
                    headers={"If-Match": f'"v{before["version"]}"'})
    assert r.status_code == 200, r.get_json()
    assert (r.get_json()["carry_over_to"], r.get_json()["carried"]) == ("S2", 1)
