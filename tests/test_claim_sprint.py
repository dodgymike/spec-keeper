"""SPRINT-11: claim-next ``sprint`` filter and the project's
``claim_prefers_active_sprint`` preference, on both backends
(``SPRINTS_DEEPDIVE.md`` §5.5, H-S9 = A).

The filter is implemented exactly like ``epic`` (a ``WHERE`` under
``FOR UPDATE SKIP LOCKED`` / a GSI1 ``FilterExpression`` plus one more conjunct
of the conditional claim), so the exactly-one-winner guarantee is unchanged:
the threaded tests below prove it for a filtered claim and for the preference.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

SLUG = "demo"
API = f"/api/v1/projects/{SLUG}"
TASKS = f"{API}/tasks"
CLAIM = f"{TASKS}/claim-next"


def _call(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _plan(app, *keys):
    _call(app, "create_milestone", SLUG, {"key": "M1", "title": "M1"})
    for k in keys:
        _call(app, "create_sprint", SLUG, {
            "key": k, "name": f"Sprint {k}", "start_date": "2027-01-04",
            "end_date": "2027-01-15", "milestone": "M1"})


def _task(client, key, sprint=None, position=0, **extra):
    body = {"title": key, "key": key, "position": position, **extra}
    if sprint:
        body["sprint"] = sprint
    r = client.post(TASKS, json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _claim(client, agent="a1", **body):
    return client.post(CLAIM, json={"agent": agent, **body})


def _key(r):
    assert r.status_code == 200, (r.status_code, r.get_json())
    return r.get_json()["key"]


@pytest.fixture
def board(app, client, project):
    """Positions make the UNFILTERED order u0 < s1 < s2 < b0, so every filtered
    claim below provably skips earlier tasks."""
    _plan(app, "S1", "S2")
    _task(client, "U0", position=0)
    _task(client, "S1A", "S1", position=1)
    _task(client, "S2A", "S2", position=2)
    _task(client, "B0", "backlog", position=3)


def test_filter_by_key_none_and_backlog(client, board):
    assert _key(_claim(client, sprint="S2")) == "S2A"
    assert _claim(client, sprint="S2").status_code == 204       # S2 drained
    assert _key(_claim(client, sprint="backlog")) == "B0"
    assert _key(_claim(client, sprint="none")) == "U0"
    assert _claim(client, sprint="none").status_code == 204
    assert _key(_claim(client)) == "S1A"                         # unfiltered: the rest


def test_filter_by_public_id(app, client, board):
    sid = _call(app, "get_sprint", SLUG, "S1").public_id
    assert _key(_claim(client, sprint=sid)) == "S1A"


def test_active_filter(app, client, board):
    assert _claim(client, sprint="active").status_code == 204    # no active sprint
    _call(app, "start_sprint", SLUG, "S2")
    assert _key(_claim(client, sprint="active")) == "S2A"
    assert _claim(client, sprint="active").status_code == 204


def test_filter_errors(client, board):
    assert _claim(client, sprint="nope").status_code == 404
    assert _claim(client, sprint="a#b").status_code == 422
    assert _claim(client, sprint="").status_code == 422
    # Nothing was claimed by a refused request.
    assert client.get(f"{TASKS}?status=in_progress").get_json() == []


def test_null_sprint_is_unfiltered(client, board):
    assert _key(_claim(client, sprint=None)) == "U0"


def test_filter_applies_to_expired_lease_reclaim(app, client, board):
    """The reclaim partition (in_progress with an expired lease) is filtered
    too: an expired S1 task is not handed to a claimer asking for S2."""
    s1 = _key(_claim(client, "a1", sprint="S1", lease_ttl=1))
    assert s1 == "S1A"
    import time
    time.sleep(1.5)
    assert _key(_claim(client, "a2", sprint="S2")) == "S2A"
    assert _claim(client, "a2", sprint="S2").status_code == 204
    r = _claim(client, "a3", sprint="S1")                         # the reclaim
    assert _key(r) == "S1A" and r.get_json()["owner"] == "a3"


def test_preference_defaults_off_and_round_trips(client, project):
    assert client.get(API).get_json()["claim_prefers_active_sprint"] is False
    listed = [p for p in client.get("/api/v1/projects").get_json() if p["slug"] == SLUG]
    assert listed[0]["claim_prefers_active_sprint"] is False
    r = client.patch(API, json={"claim_prefers_active_sprint": True})
    assert r.status_code == 200 and r.get_json()["claim_prefers_active_sprint"] is True
    assert client.get(API).get_json()["claim_prefers_active_sprint"] is True
    # Another field's PATCH leaves it alone.
    r = client.patch(API, json={"name": "Renamed"})
    assert r.get_json()["claim_prefers_active_sprint"] is True
    assert client.patch(API, json={"claim_prefers_active_sprint": None}).status_code == 422
    assert client.patch(API, json={"claim_prefers_active_sprint": "yes"}).status_code == 422
    r = client.patch(API, json={"claim_prefers_active_sprint": False})
    assert r.get_json()["claim_prefers_active_sprint"] is False


def test_preference_in_change_feed_snapshot(client, project):
    client.patch(API, json={"claim_prefers_active_sprint": True})
    rows = client.get(f"{API}/changes").get_json()
    items = rows["changes"] if isinstance(rows, dict) else rows
    snaps = [c["snapshot"] for c in items
             if c.get("entity_type") == "project" and c.get("snapshot")]
    assert snaps and snaps[-1]["claim_prefers_active_sprint"] is True


def test_preference_off_ignores_active_sprint(app, client, board):
    _call(app, "start_sprint", SLUG, "S2")
    assert _key(_claim(client)) == "U0"                           # plain priority order


def test_preference_on_tries_active_then_falls_back(app, client, board):
    client.patch(API, json={"claim_prefers_active_sprint": True})
    _call(app, "start_sprint", SLUG, "S2")
    assert _key(_claim(client)) == "S2A"                          # active sprint first
    assert _key(_claim(client)) == "U0"                           # then unfiltered
    assert _key(_claim(client)) == "S1A"
    assert _key(_claim(client)) == "B0"                           # backlog stays claimable
    assert _claim(client).status_code == 204


def test_preference_on_without_active_sprint_is_unfiltered(client, board):
    client.patch(API, json={"claim_prefers_active_sprint": True})
    assert _key(_claim(client)) == "U0"


def test_explicit_sprint_beats_preference(app, client, board):
    client.patch(API, json={"claim_prefers_active_sprint": True})
    _call(app, "start_sprint", SLUG, "S2")
    assert _key(_claim(client, sprint="S1")) == "S1A"
    assert _claim(client, sprint="S1").status_code == 204         # no fallback
    assert _key(_claim(client, sprint="none")) == "U0"


def test_preference_respects_other_filters(app, client, board):
    """The fallback keeps ``priority_max``/``component``: it drops only the
    sprint."""
    client.patch(API, json={"claim_prefers_active_sprint": True})
    _task(client, "HI", priority="P0", position=9)
    _call(app, "start_sprint", SLUG, "S2")
    assert _key(_claim(client, priority_max="P0")) == "HI"        # S2A has no priority
    assert _claim(client, priority_max="P0").status_code == 204


def test_preference_with_idempotency_key_replays(app, client, board):
    client.patch(API, json={"claim_prefers_active_sprint": True})
    _call(app, "start_sprint", SLUG, "S2")
    h = {"Idempotency-Key": "claim-pref-1"}
    first = client.post(CLAIM, json={"agent": "a1"}, headers=h)
    assert _key(first) == "S2A"
    again = client.post(CLAIM, json={"agent": "a1"}, headers=h)
    assert again.status_code == 200 and again.get_json()["key"] == "S2A"
    # The fallback path is idempotent too.
    h2 = {"Idempotency-Key": "claim-pref-2"}
    assert _key(client.post(CLAIM, json={"agent": "a1"}, headers=h2)) == "U0"
    assert _key(client.post(CLAIM, json={"agent": "a1"}, headers=h2)) == "U0"
    assert len(client.get(f"{TASKS}?status=in_progress").get_json()) == 2


def _race(app, n, body):
    claimed, lock = [], threading.Lock()

    def worker(idx):
        r = app.test_client().post(CLAIM, json={"agent": f"agent-{idx}", **body})
        if r.status_code == 200:
            with lock:
                claimed.append(r.get_json()["key"])
        else:
            assert r.status_code == 204, (r.status_code, r.get_json())

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return claimed


def test_concurrent_filtered_claims_never_collide(app, client, project):
    """N racers with ``sprint=S1`` over N S1 tasks (plus decoys elsewhere):
    N distinct S1 tasks, no double claim, no decoy claimed."""
    _plan(app, "S1", "S2")
    n = 8
    for i in range(n):
        _task(client, f"S1-{i}", "S1", position=i)
        _task(client, f"X-{i}", "S2" if i % 2 else None, position=i)
    claimed = _race(app, n + 4, {"sprint": "S1"})
    assert sorted(claimed) == sorted(f"S1-{i}" for i in range(n))
    left = {t["key"] for t in client.get(f"{TASKS}?status=todo").get_json()}
    assert left == {f"X-{i}" for i in range(n)}


def test_concurrent_preferred_claims_never_collide(app, client, project):
    """2N racers with the preference on, N tasks in the active sprint and N
    outside it: every task claimed exactly once."""
    _plan(app, "S1")
    _call(app, "start_sprint", SLUG, "S1")
    client.patch(API, json={"claim_prefers_active_sprint": True})
    n = 6
    for i in range(n):
        _task(client, f"A-{i}", "S1", position=i)
        _task(client, f"O-{i}", position=i)
    claimed = _race(app, 2 * n + 2, {})
    assert len(claimed) == 2 * n and len(set(claimed)) == 2 * n
    assert client.get(f"{TASKS}?status=todo").get_json() == []


def test_dynamo_condition_rejects_a_candidate_outside_the_sprint(app, client, board):
    """DynamoDB: a candidate the (stale) index still lists is NOT claimed once
    the strong read shows it outside the wanted sprint, because the sprint is a
    conjunct of the claim's ConditionExpression, not only a FilterExpression.
    Driven through ``_try_claim_partition`` with NO filter, i.e. exactly what a
    stale GSI1 read would hand it."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB ConditionExpression conjunct")
    exp = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    with app.app_context():
        won = app.storage._try_claim_partition(
            SLUG, status="todo", agent="a1", exp_iso=exp, extra_filter=None,
            condition="(attribute_not_exists(#owner) OR #owner = :agent) "
                      "AND #status = :cur AND #sprk = :sprk",
            values={":cur": "todo", ":sprk": "nope"}, forward=True,
            extra_names={"#sprk": "sprint_key"})
    assert won is None
    assert client.get(f"{TASKS}?status=in_progress").get_json() == []
