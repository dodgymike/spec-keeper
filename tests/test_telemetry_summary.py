"""CCPLUGIN-13: ``GET /projects/{slug}/agent-runs/summary``. Runs on every
backend in ``TEST_BACKENDS``; one fixed fixture gives the SAME literal output on
each (backend parity). Auth-open local mode (a reader there holds billing); the
visibility matrix is in tests/test_agent_runs_read.py."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import telemetry as TM

RUNS = "/api/v1/projects/demo/agent-runs"
SUMMARY = RUNS + "/summary"
OPUS = "claude-opus-5-5|normal|standard|base"
HAIKU = "claude-haiku-5-5|normal|standard|base"
ZERO_ERR = {"tool_errors": 0, "api_errors": 0, "refusals": 0, "test_failures": 0,
            "hook_errors": 0, "spool_dropped": 0}
ZERO_TOK = dict.fromkeys(TM.USAGE_COUNTS, 0)


def _ok(resp, code=200):
    assert resp.status_code == code, (resp.status_code, resp.get_json())
    return resp.get_json()


def _run(started, **kw):
    body = {"contract": "agent-run/1", "run_id": str(uuid.uuid4()), "seq": 1,
            "status": "running", "started_at": started.isoformat()}
    body.update(kw)
    return body


def _post(client, body):
    _ok(client.post(RUNS, json=body), 201)
    return body["run_id"]


def _tok(**kw):
    """A model's token totals as the summary sends them: zero counts left out."""
    return {k: v for k, v in {**ZERO_TOK, **kw}.items() if v}


@pytest.fixture
def fixture(app, client, project):
    """Three parallel feature-runners on epic E1 sharing ONE human prompt, one
    reviewer run on an epic-less task, one unattributed run."""
    t0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=30)
    _ok(client.post("/api/v1/projects/demo/epics", json={"key": "E1", "title": "Epic"}), 201)
    t1, t2, t3 = (_ok(client.post("/api/v1/projects/demo/tasks",
                                  json={"title": f"T{i}", "epic_key": "E1"}), 201)["public_id"]
                  for i in range(3))
    t4 = _ok(client.post("/api/v1/projects/demo/tasks", json={"title": "T4"}), 201)["public_id"]
    with app.app_context():
        app.storage.create_model_price(
            {"price_class": OPUS, "currency": "USD", "effective_from": "2026-01-01T00:00:00Z",
             "per_mtok_minor": {"input": 1, "output": 3}}, created_by="test")
    shared = {"prompt_ids": ["shared-1"], "prompt_count": 1}
    for i, t in enumerate((t1, t2, t3)):
        _post(client, _run(t0 + timedelta(minutes=i), task_id=t, agent_label="feature-runner",
                           wall_seconds=100, active_seconds=60, human_wait_seconds=10,
                           usage={OPUS: {"input": 500_000}},
                           human=dict(shared), shared_prompts=True,
                           errors={"tool_errors": {"Bash": 1, "Edit": 1}, "api_errors": 1}))
    _post(client, _run(t0 + timedelta(minutes=5), task_id=t4, agent_label="reviewer",
                       wall_seconds=50, active_seconds=50,
                       usage={OPUS: {"input": 10, "output": 1_000_000}, HAIKU: {"input": 7}},
                       human={"prompt_ids": ["r-1", "r-2"], "correction_prompt_ids": ["r-2"],
                              "prompt_count": 2, "interrupts": 1, "tool_denials": 2}))
    _post(client, _run(t0 + timedelta(minutes=6), wall_seconds=5, active_seconds=5))
    return {"t0": t0, "tasks": (t1, t2, t3, t4)}


def _row(**kw):
    base = {"runs": 0, "wall_seconds": 0, "active_seconds": 0, "human_prompts": 0,
            "marked_corrections": 0, "interrupts": 0, "tool_denials": 0,
            "errors": dict(ZERO_ERR), "models": [], "human_wait_seconds": 0, "tokens": {},
            "cost": {"costs": {}, "unpriced": []}}
    base.update(kw)
    return base


FEATURE = dict(runs=3, wall_seconds=300, active_seconds=180, human_prompts=1,
               errors={**ZERO_ERR, "tool_errors": 6, "api_errors": 3},
               models=["claude-opus-5-5"], human_wait_seconds=30,
               tokens={"claude-opus-5-5": _tok(input=1_500_000)},
               # 3 x 0.5 minor, rounded ONCE per row: 1.5 -> 2 (per run it would be 0+0+0).
               cost={"costs": {"USD": 2}, "unpriced": []})
REVIEWER = dict(runs=1, wall_seconds=50, active_seconds=50, human_prompts=2,
                marked_corrections=1, interrupts=1, tool_denials=2,
                models=["claude-haiku-5-5", "claude-opus-5-5"],
                tokens={"claude-haiku-5-5": _tok(input=7),
                        "claude-opus-5-5": _tok(input=10, output=1_000_000)},
                cost={"costs": {"USD": 3}, "unpriced": [HAIKU]})
UNATTRIBUTED = dict(runs=1, wall_seconds=5, active_seconds=5)
TOTALS = _row(runs=5, wall_seconds=355, active_seconds=235, human_prompts=3,
              marked_corrections=1, interrupts=1, tool_denials=2,
              errors={**ZERO_ERR, "tool_errors": 6, "api_errors": 3},
              models=["claude-haiku-5-5", "claude-opus-5-5"], human_wait_seconds=30,
              tokens={"claude-haiku-5-5": _tok(input=7),
                      "claude-opus-5-5": _tok(input=1_500_010, output=1_000_000)},
              # exact 1.5 + 3.00001 = 4.50001 -> 5 (half-even only bites exact halves)
              cost={"costs": {"USD": 5}, "unpriced": [HAIKU]})


def test_group_by_epic_counts_one_shared_prompt_once(client, fixture):
    out = _ok(client.get(SUMMARY + "?group_by=epic"))
    assert out["group_by"] == "epic" and out["runs_read"] == 5
    assert out["rows"] == [
        {"key": "E1", **_row(**FEATURE)},
        # The epic-less task and the unattributed run share the null row.
        {"key": None, **_row(**{**REVIEWER, "runs": 2, "wall_seconds": 55,
                                "active_seconds": 55})},
    ]
    assert out["totals"] == TOTALS


def test_group_by_agent_and_task(client, fixture):
    t1, t2, t3, t4 = fixture["tasks"]
    out = _ok(client.get(SUMMARY + "?group_by=agent"))
    assert out["rows"] == [{"key": "feature-runner", **_row(**FEATURE)},
                           {"key": "reviewer", **_row(**REVIEWER)},
                           {"key": None, **_row(**UNATTRIBUTED)}]
    assert out["totals"] == TOTALS
    rows = {r["key"]: r for r in _ok(client.get(SUMMARY + "?group_by=task"))["rows"]}
    assert set(rows) == {t1, t2, t3, t4, None}
    # Per task the shared prompt is "a prompt during this task": one each.
    assert [rows[t]["human_prompts"] for t in (t1, t2, t3)] == [1, 1, 1]
    assert rows[t1]["cost"] == {"costs": {"USD": 0}, "unpriced": []}   # 0.5 -> 0 (half-even)
    assert rows[None]["runs"] == 1
    assert list(rows)[-1] is None   # the unattributed row last


def test_group_by_model_counts_a_run_in_each_model_it_used(client, fixture):
    out = _ok(client.get(SUMMARY + "?group_by=model"))
    keys = [r["key"] for r in out["rows"]]
    assert keys == ["claude-haiku-5-5", "claude-opus-5-5", None]
    haiku, opus, none = out["rows"]
    assert haiku["runs"] == 1 and haiku["tokens"] == {"claude-haiku-5-5": _tok(input=7)}
    assert haiku["cost"] == {"costs": {}, "unpriced": [HAIKU]}
    assert opus["runs"] == 4 and opus["wall_seconds"] == 350
    assert opus["cost"] == {"costs": {"USD": 5}, "unpriced": []}
    assert none["runs"] == 1 and none["tokens"] == {}
    assert out["totals"] == TOTALS   # each run once


def test_group_by_day_and_the_range(client, fixture):
    t0 = fixture["t0"]
    out = _ok(client.get(SUMMARY + "?group_by=day"))
    assert sum(r["runs"] for r in out["rows"]) == 5
    assert {r["key"] for r in out["rows"]} <= {t0.date().isoformat(),
                                              (t0 + timedelta(minutes=6)).date().isoformat()}
    frm = (t0 + timedelta(minutes=1)).isoformat().replace("+", "%2B")
    to = (t0 + timedelta(minutes=5)).isoformat().replace("+", "%2B")
    ranged = _ok(client.get(SUMMARY + f"?group_by=agent&from={frm}&to={to}"))
    assert ranged["runs_read"] == 2 and ranged["rows"][0]["runs"] == 2
    assert ranged["from"].startswith((t0 + timedelta(minutes=1)).isoformat()[:19])


def test_empty_range_is_an_empty_summary(client, project):
    out = _ok(client.get(SUMMARY + "?group_by=task"))
    assert out["rows"] == [] and out["runs_read"] == 0
    assert out["totals"] == _row()


def test_over_the_run_bound_is_422_never_partial(client, fixture, monkeypatch):
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 4)
    r = client.get(SUMMARY + "?group_by=task")
    assert r.status_code == 422 and r.get_json()["code"] == "too_many_runs"
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 5)
    _ok(client.get(SUMMARY + "?group_by=task"))


def test_over_the_response_cap_is_422(client, fixture, monkeypatch):
    from app.blueprints import telemetry as TB
    monkeypatch.setattr(TB, "MAX_RESPONSE_BYTES", 200)
    r = client.get(SUMMARY + "?group_by=task")
    assert r.status_code == 422 and r.get_json()["code"] == "too_many_runs"


@pytest.mark.parametrize("q", ["", "?group_by=sprint", "?group_by=task&from=2026-01-01T00:00:00"])
def test_bad_summary_queries_are_422(client, project, q):
    assert client.get(SUMMARY + q).status_code == 422


def test_summary_reads_with_the_projection_and_the_exact_bound(app, client, fixture, monkeypatch):
    from app.storage import agent_runs as AR
    seen = []
    real = app.storage.iter_agent_runs

    def spy(*a, **kw):
        seen.append((kw.get("omit"), kw.get("max_rows")))
        return real(*a, **kw)

    monkeypatch.setattr(app.storage, "iter_agent_runs", spy)
    _ok(client.get(SUMMARY + "?group_by=task"))
    assert seen == [(AR.SUMMARY_OMIT, TM.MAX_RUNS_READ)]
    with app.app_context():
        rows = [r for chunk in real("demo", omit=AR.SUMMARY_OMIT) for r in chunk]
    assert len(rows) == 5 and all(r["events"] is None and r["prompt"] is None for r in rows)


@pytest.mark.parametrize("chunk", [1, 2, 3, 1000])
def test_max_rows_yields_what_fits_then_refuses_on_the_next_pull(app, client, fixture, chunk):
    """The adapters read at most max_rows + 1 index entries: the runs within the
    bound come first, and only a further pull past it raises (422)."""
    from app.storage.errors import RunReadTooLarge
    with app.app_context():
        got = []
        it = app.storage.iter_agent_runs("demo", chunk=chunk, max_rows=3)
        with pytest.raises(RunReadTooLarge):
            for rows in it:
                got.extend(rows)
        assert len(got) == 3
        exact = [r for c in app.storage.iter_agent_runs("demo", chunk=chunk, max_rows=5) for r in c]
        assert len(exact) == 5   # exactly at the bound: no refusal


def test_a_read_past_its_deadline_is_a_503_with_retry_after(app, client, fixture, monkeypatch):
    from app.storage import agent_runs as AR
    monkeypatch.setattr(AR, "READ_DEADLINE_S", -1.0)
    for url in (SUMMARY + "?group_by=task", RUNS, f"{RUNS}/{uuid.uuid4()}"):
        r = client.get(url)
        assert r.status_code == 503, (url, r.get_json())
        assert r.headers["Retry-After"] == "5"
    monkeypatch.setattr(AR, "READ_DEADLINE_S", 10.0)
    _ok(client.get(SUMMARY + "?group_by=task"))
    with app.app_context():
        assert AR.current_deadline() is None   # never leaks past the request


def test_dynamodb_stranded_pointers_count_toward_the_bound(app, client, fixture, monkeypatch):
    """A part-finished delete can leave pointers of another incarnation of the slug in
    the run partitions; they are dropped, but they COUNT, so a partition full of them
    is a bounded read (reliability/data P2), never an unbounded page walk."""
    if app.config.get("STORAGE_BACKEND") != "dynamodb":
        pytest.skip("stranded pointers exist only on DynamoDB")
    from app.storage import keys as K
    t = fixture["t0"] + timedelta(hours=1)        # newer than every real run: read first
    with app.app_context():
        st = app.storage
        for i in range(6):
            rid = str(uuid.uuid4())
            st.table.put_item(Item={
                "PK": K.pk("demo"), "SK": K.run_index_sk(rid), "type": "agent_run_index",
                "run_id": rid, "project_public_id": "an-old-incarnation",
                "GSI4PK": K.gsi4_feed_pk("demo", K.FEED_RUN),
                "GSI4SK": K.run_gsi_sk(t + timedelta(seconds=i), rid)})
    out = _ok(client.get(SUMMARY + "?group_by=task"))
    assert out["runs_read"] == 5                   # dropped from the answer...
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 8)    # ...but 6 stranded + 5 real > 8
    r = client.get(SUMMARY + "?group_by=task")
    assert r.status_code == 422 and r.get_json()["code"] == "too_many_runs"


@pytest.mark.parametrize("skip,max_rows,raises,n", [
    (8, 6, False, 0),   # skip past the bound, fewer runs than the bound: empty, no refusal
    (8, 4, True, 0),    # more runs than the bound exist: refused
    (2, 6, False, 3), (5, 5, False, 0), (4, 4, True, 0)])
def test_skip_and_max_rows_answer_alike_on_both_backends(app, client, fixture, skip, max_rows,
                                                        raises, n):
    """Data-reviewer round 2 P1: a skip past max_rows is refused only when an entry
    beyond the bound exists (5 runs here), never up front."""
    from app.storage.errors import RunReadTooLarge
    with app.app_context():
        it = app.storage.iter_agent_runs("demo", skip=skip, max_rows=max_rows, chunk=2)
        got = []
        if raises:
            with pytest.raises(RunReadTooLarge):
                for rows in it:
                    got.extend(rows)
        else:
            got = [r for rows in it for r in rows]
        assert len(got) == n


def test_omit_never_drops_the_order(app, client, fixture):
    with app.app_context():
        rows = [r for c in app.storage.iter_agent_runs(
            "demo", omit=("run_id", "started_at", "task_id", "usage")) for r in c]
    assert len(rows) == 5 and all(r["run_id"] and r["started_at"] for r in rows)
    assert [r["started_at"] for r in rows] == sorted((r["started_at"] for r in rows), reverse=True)


# --------------------------------------------------------------------------- #
# ff17a4e8: the list's task / epic / agent / model filters on the summary.
# --------------------------------------------------------------------------- #
def test_summary_agent_filter_narrows_rows_and_totals(client, fixture):
    out = _ok(client.get(SUMMARY + "?group_by=agent&agent=feature-runner"))
    assert out["rows"] == [{"key": "feature-runner", **_row(**FEATURE)}]
    assert out["totals"] == {**_row(**FEATURE)}
    assert out["runs_read"] == 5   # read before the agent filter
    none = _ok(client.get(SUMMARY + "?group_by=agent&agent=nobody"))
    assert none["rows"] == [] and none["totals"] == _row() and none["runs_read"] == 5


def test_summary_task_filter_reads_only_that_task(client, fixture):
    t1, _, _, t4 = fixture["tasks"]
    out = _ok(client.get(SUMMARY + f"?group_by=task&task={t4}"))
    assert out["runs_read"] == 1
    assert out["rows"] == [{"key": t4, **_row(**REVIEWER)}]
    assert out["totals"] == _row(**REVIEWER)
    one = _ok(client.get(SUMMARY + f"?group_by=agent&task={t1}"))
    assert one["runs_read"] == 1 and one["totals"]["runs"] == 1
    assert one["rows"][0]["key"] == "feature-runner"


def test_summary_epic_filter_uses_the_tasks_epic_now(client, fixture):
    out = _ok(client.get(SUMMARY + "?group_by=epic&epic=E1"))
    assert out["rows"] == [{"key": "E1", **_row(**FEATURE)}]
    assert out["totals"] == _row(**FEATURE)
    by_task = _ok(client.get(SUMMARY + "?group_by=task&epic=E1"))
    assert {r["key"] for r in by_task["rows"]} == set(fixture["tasks"][:3])
    unknown = _ok(client.get(SUMMARY + "?group_by=task&epic=NOPE"))
    assert unknown["rows"] == [] and unknown["totals"] == _row() and unknown["runs_read"] == 0


def test_summary_model_filter_selects_runs_and_counts_them_whole(client, fixture):
    out = _ok(client.get(SUMMARY + "?group_by=agent&model=claude-haiku-5-5"))
    # Only the reviewer run used haiku; it counts whole, opus tokens included.
    assert out["rows"] == [{"key": "reviewer", **_row(**REVIEWER)}]
    assert out["totals"] == _row(**REVIEWER)
    by_model = _ok(client.get(SUMMARY + "?group_by=model&model=claude-haiku-5-5"))
    assert [r["key"] for r in by_model["rows"]] == ["claude-haiku-5-5", "claude-opus-5-5"]


def test_summary_filters_combine(client, fixture):
    out = _ok(client.get(SUMMARY + "?group_by=day&epic=E1&agent=reviewer"))
    assert out["rows"] == [] and out["totals"]["runs"] == 0
    out = _ok(client.get(SUMMARY + "?group_by=day&epic=E1&agent=feature-runner"
                                    "&model=claude-opus-5-5"))
    assert out["totals"] == _row(**FEATURE)


def test_summary_filters_never_lift_the_bound(client, fixture, monkeypatch):
    t4 = fixture["tasks"][3]
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 4)
    # The agent filter would leave 1 run, but 5 are in the range: still the 422.
    r = client.get(SUMMARY + "?group_by=agent&agent=reviewer")
    assert r.status_code == 422 and r.get_json()["code"] == "too_many_runs"
    # task narrows at the index, so it narrows the bound too.
    _ok(client.get(SUMMARY + f"?group_by=agent&task={t4}"))


@pytest.mark.parametrize("q", ["task=abc12345", "task=" + "A" * 36, "agent=Bad%20Agent",
                               "model=x%7Cy", "epic=" + "e" * 201, "epic=a%01b"])
def test_bad_summary_filters_are_422_like_the_list(client, project, q):
    assert client.get(SUMMARY + "?group_by=task&" + q).status_code == 422
    assert client.get(RUNS + "?" + q).status_code == 422


def test_summary_filters_are_in_the_openapi(client):
    spec = client.get("/openapi.json").get_json()
    params = {p["name"] for p in
              spec["paths"]["/api/v1/projects/{slug}/agent-runs/summary"]["get"]["parameters"]
              if p["in"] == "query"}
    assert {"task", "epic", "agent", "model", "from", "to", "group_by"} <= params
    assert not {"limit", "offset"} & params


# --------------------------------------------------------------------------- #
# ff17a4e8 gate round 1: epic now, task pushdown, the bound edges.
# --------------------------------------------------------------------------- #
def test_summary_epic_filter_follows_a_task_moved_to_another_epic(client, fixture):
    """The epic is the task's epic NOW: a freshly moved task is not read stale."""
    t1 = fixture["tasks"][0]
    _ok(client.post("/api/v1/projects/demo/epics", json={"key": "E2", "title": "Two"}), 201)
    task = _ok(client.get(f"/api/v1/projects/demo/tasks/{t1}"))
    _ok(client.patch(f"/api/v1/projects/demo/tasks/{t1}", json={"epic_key": "E2"},
                     headers={"If-Match": f'"v{task["version"]}"'}))
    e1 = _ok(client.get(SUMMARY + "?group_by=task&epic=E1"))
    e2 = _ok(client.get(SUMMARY + "?group_by=task&epic=E2"))
    assert {r["key"] for r in e1["rows"]} == set(fixture["tasks"][1:3])
    assert [r["key"] for r in e2["rows"]] == [t1]


def test_summary_pushes_the_task_filter_to_the_index(app, client, fixture, monkeypatch):
    seen = []
    real = app.storage.iter_agent_runs

    def spy(*a, **kw):
        seen.append(kw.get("task_id"))
        return real(*a, **kw)

    monkeypatch.setattr(app.storage, "iter_agent_runs", spy)
    t4 = fixture["tasks"][3]
    _ok(client.get(SUMMARY + f"?group_by=task&task={t4}&agent=reviewer&model=claude-haiku-5-5"))
    assert seen == [t4]


def test_summary_task_filter_past_the_bound_is_422(client, fixture, monkeypatch):
    t1 = fixture["tasks"][0]
    for i in range(2):   # t1 now has 3 runs
        _post(client, _run(fixture["t0"] + timedelta(minutes=10 + i), task_id=t1))
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 2)
    r = client.get(SUMMARY + f"?group_by=agent&task={t1}")
    assert r.status_code == 422 and r.get_json()["code"] == "too_many_runs"
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 3)
    assert _ok(client.get(SUMMARY + f"?group_by=agent&task={t1}"))["runs_read"] == 3


def test_summary_unknown_epic_is_empty_even_past_the_bound(client, fixture, monkeypatch):
    monkeypatch.setattr(TM, "MAX_RUNS_READ", 4)   # 5 runs in range
    out = _ok(client.get(SUMMARY + "?group_by=task&epic=NOPE"))
    assert out["rows"] == [] and out["runs_read"] == 0
    assert client.get("/api/v1/projects/nope/agent-runs/summary?group_by=task&epic=E1"
                      ).status_code == 404
