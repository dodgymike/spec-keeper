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


def _state(app, key):
    st = _call(app, "get_sprint", SLUG, key).state
    return getattr(st, "value", st)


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
    """The fallback keeps ``priority_max``: it drops only the sprint (the 204
    proves it; ``component``/``epic`` are covered below)."""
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


def test_dynamo_claim_condition_carries_the_sprint(app, client, board):
    """DynamoDB: the sprint is a conjunct of the PRODUCTION claim condition,
    not only a FilterExpression. A PRIVATE backend instance (never the shared
    one) whose index reads ignore the FilterExpression -- what a stale GSI1
    read hands the claim -- still claims only a task of the wanted sprint."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB ConditionExpression conjunct")
    from app.storage.dynamo import DynamoBackend
    private = DynamoBackend(table=app.storage.table_name)
    real_query = private._query

    def stale_index(**kw):
        kw.pop("FilterExpression", None)      # every todo task is a candidate
        return real_query(**kw)

    private._query = stale_index
    exp = datetime.now(timezone.utc) + timedelta(minutes=5)
    with app.app_context():
        # The pre-check on the strong re-read must not be the only guard
        # either: switch it off on the private instance.
        private._sprint_matches = lambda item, want: True
        won = private._claim_candidate(SLUG, "a1", exp, epic=None, component=None,
                                       priority_max=None, sprint_want=("key", "S2"))
    assert won is not None and won[0]["key"] == "S2A"
    in_prog = {t["key"] for t in client.get(f"{TASKS}?status=in_progress").get_json()}
    assert in_prog == {"S2A"}
    with app.app_context():
        assert private._claim_candidate(SLUG, "a1", exp, epic=None, component=None,
                                        priority_max=None,
                                        sprint_want=("key", "S2")) is None
        won = private._claim_candidate(SLUG, "a2", exp, epic=None, component=None,
                                       priority_max=None, sprint_want=("none", None))
    assert won is not None and won[0]["key"] == "U0"


def test_active_includes_a_closing_sprint_and_a_closed_key_is_204(app, client, board):
    """``active`` (and the preference) cover the active OR CLOSING sprint, as
    the list filter does; once closed, its key is still known (204, not 404)."""
    _task(client, "S1B", "S1", position=5)
    _call(app, "start_sprint", SLUG, "S1")
    # Stop the close after its first step: the sprint is ``closing``, S1A/S1B
    # still in it.
    _call(app, "close_sprint", SLUG, "S1", carry_over_to="S2", max_chunks=0)
    assert _state(app, "S1") == "closing"
    assert _key(_claim(client, sprint="active")) == "S1A"
    client.patch(API, json={"claim_prefers_active_sprint": True})
    assert _key(_claim(client)) == "S1B"
    assert _key(_claim(client)) == "U0"                          # then unfiltered
    _call(app, "close_sprint", SLUG, "S1", carry_over_to="S2")
    assert _state(app, "S1") == "closed"
    assert _claim(client, sprint="S1").status_code == 204
    assert _claim(client, sprint="active").status_code == 204


@pytest.mark.parametrize("flt", ["component", "epic"])
def test_preference_fallback_keeps_component_and_epic(app, client, project, flt):
    """The fallback drops only the sprint: an active-sprint task outside the
    component/epic is never handed out, and neither is an unscheduled one."""
    _plan(app, "S1")
    client.post(f"{API}/epics", json={"key": "E1", "title": "E1"})
    _call(app, "start_sprint", SLUG, "S1")
    client.patch(API, json={"claim_prefers_active_sprint": True})
    _task(client, "IN-OTHER", "S1", position=0)                  # sprint, wrong group
    _task(client, "OUT-OTHER", position=1)                       # no sprint, wrong group
    match = {"component": "BE"} if flt == "component" else {"epic_key": "E1"}
    _task(client, "OUT-MATCH", position=2, **match)              # no sprint, right group
    body = {"component": "BE"} if flt == "component" else {"epic": "E1"}
    assert _key(_claim(client, **body)) == "OUT-MATCH"           # via the fallback
    assert _claim(client, **body).status_code == 204


def test_concurrent_same_key_preferred_claims_claim_once(app, client, project):
    """N racers sharing one Idempotency-Key with the preference on and ONE
    active-sprint task (so losers fall through to the unfiltered pass): one
    task claimed, every 200 carries it."""
    _plan(app, "S1")
    _call(app, "start_sprint", SLUG, "S1")
    client.patch(API, json={"claim_prefers_active_sprint": True})
    _task(client, "A-0", "S1", position=0)
    for i in range(4):
        _task(client, f"O-{i}", position=i)
    got, lock = [], threading.Lock()

    def worker(idx):
        r = app.test_client().post(CLAIM, json={"agent": "a1"},
                                   headers={"Idempotency-Key": "same-key-1"})
        with lock:
            got.append((r.status_code, (r.get_json() or {}).get("key")))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    keys = {k for st, k in got if st == 200}
    assert len(keys) == 1, got
    # 503 is retry-safe. 204: a same-key loser that found every task locked
    # by its racers before the winner committed (Postgres answers 204 there;
    # that pre-dates SPRINT-11 and is filed as a follow-up). What must hold:
    # ONE task claimed, and every 200 is it.
    assert all(st in (200, 204, 503) for st, _ in got), got
    assert len(client.get(f"{TASKS}?status=in_progress").get_json()) == 1


def test_claims_racing_sprint_moves_never_double_claim(app, client, project):
    """Preferred claimers race PATCHes moving the active sprint's tasks out:
    every claimed task is claimed exactly once, and in_progress == claimed."""
    _plan(app, "S1", "S2")
    _call(app, "start_sprint", SLUG, "S1")
    client.patch(API, json={"claim_prefers_active_sprint": True})
    n = 6
    for i in range(n):
        _task(client, f"A-{i}", "S1", position=i)
        _task(client, f"O-{i}", position=i)
    claimed, lock = [], threading.Lock()

    def claimer(idx):
        r = app.test_client().post(CLAIM, json={"agent": f"c{idx}"})
        if r.status_code == 200:
            with lock:
                claimed.append(r.get_json()["key"])

    def mover(idx):
        app.test_client().patch(f"{TASKS}/A-{idx}", json={"sprint": "S2"})

    threads = ([threading.Thread(target=claimer, args=(i,)) for i in range(2 * n + 2)]
               + [threading.Thread(target=mover, args=(i,)) for i in range(n)])
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(claimed) == len(set(claimed)) == 2 * n
    in_prog = {t["key"] for t in client.get(f"{TASKS}?status=in_progress").get_json()}
    assert in_prog == set(claimed)
