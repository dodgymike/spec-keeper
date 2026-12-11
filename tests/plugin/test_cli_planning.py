"""CCPLUGIN-68: ``speckeeper milestone ...`` and ``speckeeper sprint ...`` (incl. ``sprint rollover``).

Two styles, as in test_cli_task_create.py: (1) the real Spec Server app on BOTH backends via the Flask opener (the
``client`` fixture is parametrised over postgres and dynamodb); (2) a scripted fake opener for the 202 loops, the 503
back-off (sleep injected, so nothing really sleeps) and the 409/412/422 branches."""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from tests.plugin import load_speckeeper
from tests.plugin.flask_opener import make_opener

api = load_speckeeper("api")
cli = load_speckeeper("cli")
pl = load_speckeeper("planning")

TODAY = "2027-01-15"  # a Friday


def _api(project):
    return f"/api/v1/projects/{project}"


# ----------------------------------------------------------------------------------------------- fixtures
@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    slept = []
    monkeypatch.setattr(pl, "sleep", slept.append)
    return slept


@pytest.fixture
def run_cli(client, project, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("SPECKEEPER_AGENT", raising=False)  # these verbs send no agent
    monkeypatch.delenv("AGENT_USERNAME", raising=False)

    class Cfg:
        api, path = "http://localhost", "/fixture/project/.claude/speckeeper.json"
    Cfg.project = project
    calls = []
    monkeypatch.setattr(cli, "_client", lambda: (Cfg, api.Client("http://localhost", project, None,
                                                                    make_opener(client, calls))))

    def go(*argv):
        rc = cli.main(list(argv))
        o = capsys.readouterr()
        return rc, o.out, o.err
    go.calls = calls
    return go


def _writes(calls):
    return [c for c in calls if c["method"] != "GET"]


def _ms(client, project, key, **kw):
    r = client.post(f"{_api(project)}/milestones", json={"key": key, "title": key, **kw})
    assert r.status_code == 201, r.get_json()


def _sp(client, project, key, ms, start, end, start_it=False):
    r = client.post(f"{_api(project)}/sprints", json={"key": key, "name": key, "milestone": ms,
                                                      "start_date": start, "end_date": end})
    assert r.status_code == 201, r.get_json()
    if start_it:
        assert client.post(f"{_api(project)}/sprints/{key}/start").status_code == 200


def _task(client, project, sprint, title="t"):
    r = client.post(f"{_api(project)}/tasks", json={"title": title, "sprint": sprint})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


def _finish(client, project, pid):
    r = client.post(f"{_api(project)}/tasks/{pid}/status", json={"status": "cancelled", "agent": "x"})
    assert r.status_code == 200, r.get_json()


def _sprint(client, project, key):
    return client.get(f"{_api(project)}/sprints/{key}").get_json()


def _task_sprint(client, project, pid):
    return client.get(f"{_api(project)}/tasks/{pid}").get_json()["sprint"]


def _roll(run_cli, *extra):
    rc, out, err = run_cli("sprint", "rollover", "--today", TODAY, *extra)
    return rc, json.loads(out)["rollover"] if out.startswith('{"rollover"') else json.loads(out), err


# ----------------------------------------------------------------------------- real server: verb round trips
def test_milestone_verbs_round_trip(run_cli, client, project, tmp_path):
    desc = tmp_path / "d.txt"
    desc.write_text("the outcome")
    rc, out, err = run_cli("milestone", "create", "--key", "M1", "--title", "First", "--due", "2027-03-31",
                           "--description-file", str(desc))
    assert rc == 0, out + err
    assert json.loads(out)["created"] == {"key": "M1", "state": "open", "due_date": "2027-03-31", "version": 1}
    assert "the outcome" not in out and "First" not in out  # descriptions and titles are never echoed
    assert client.get(f"{_api(project)}/milestones/M1").get_json()["description"] == "the outcome"
    rc, out, _ = run_cli("milestone", "list", "--state", "open")
    assert rc == 0 and json.loads(out) == {"milestones": [{"key": "M1", "state": "open", "due_date": "2027-03-31",
                                                           "version": 1}], "truncated": False}
    rc, out, _ = run_cli("milestone", "progress", "M1")
    p = json.loads(out)["progress"]
    assert rc == 0 and (p["milestone"], p["total"], p["open"], p["state"]) == ("M1", 0, 0, "open")
    rc, out, _ = run_cli("milestone", "close", "M1")
    assert rc == 0 and json.loads(out)["closed"]["state"] == "closed"
    assert run_cli.calls[-1]["headers"]["If-match"] == '"v1"'
    assert json.loads(run_cli.calls[-1]["body"]) == {"state": "closed"}
    before = len(_writes(run_cli.calls))
    rc, out, _ = run_cli("milestone", "close", "M1")  # already closed: reported, nothing sent
    assert rc == 0 and json.loads(out)["already_closed"] is True and len(_writes(run_cli.calls)) == before


def test_milestone_close_with_an_open_sprint_is_exit_4(run_cli, client, project):
    _ms(client, project, "M1")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07")
    rc, out, _ = run_cli("milestone", "close", "M1")
    e = json.loads(out)["error"]
    assert rc == 4 and e["code"] == "milestone_has_open_sprints"


def test_sprint_verbs_round_trip(run_cli, client, project, tmp_path):
    _ms(client, project, "M1")
    goal = tmp_path / "g.txt"
    goal.write_text("ship it")
    rc, out, err = run_cli("sprint", "create", "--key", "S1", "--name", "Sprint 1", "--milestone", "M1",
                           "--start", "2027-01-01", "--end", "2027-01-07", "--goal-file", str(goal))
    assert rc == 0, out + err
    assert json.loads(out)["created"] == {"key": "S1", "state": "planned", "kind": "iteration", "milestone": "M1",
                                          "start_date": "2027-01-01", "end_date": "2027-01-07",
                                          "carry_over_to": None, "version": 1}
    assert "ship it" not in out and "Sprint 1" not in out
    rc, out, _ = run_cli("sprint", "list", "--state", "planned,active", "--kind", "iteration", "--milestone", "M1")
    assert rc == 0 and [s["key"] for s in json.loads(out)["sprints"]] == ["S1"]
    rc, out, _ = run_cli("sprint", "start", "S1")  # reads the version, sends it as If-Match
    d = json.loads(out)
    assert rc == 0 and d["started"]["state"] == "active" and d["already_started"] is False
    assert run_cli.calls[-1]["headers"]["If-match"] == '"v1"'
    _task(client, project, "S1")
    rc, out, _ = run_cli("sprint", "progress", "S1")
    p = json.loads(out)["progress"]
    assert rc == 0 and (p["sprint"], p["state"], p["milestone"], p["total"], p["open"]) == ("S1", "active", "M1", 1, 1)
    rc, out, _ = run_cli("sprint", "close", "S1")  # open work, no target, no planned sprint: needs a target
    d = json.loads(out)
    assert rc == 8 and d["close"]["blocked"]["reason"] == "target_required"
    assert _sprint(client, project, "S1")["state"] == "active"
    _finish(client, project, client.get(f"{_api(project)}/tasks?sprint=S1").get_json()[0]["public_id"])
    rc, out, _ = run_cli("sprint", "close", "S1")
    d = json.loads(out)["closed"]
    assert rc == 0 and d["sprint"] == "S1" and d["state"] == "closed" and d["carry_over_to"] is None
    assert _sprint(client, project, "S1")["state"] == "closed"


def test_sprint_start_with_an_explicit_if_match(run_cli, client, project):
    _ms(client, project, "M1")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07")
    assert run_cli("sprint", "start", "S1", "--if-match", "v9")[0] == 4  # stale: 412
    rc, out, _ = run_cli("sprint", "start", "S1", "--if-match", '"v1"')
    assert rc == 0 and json.loads(out)["started"]["state"] == "active"
    assert run_cli("sprint", "start", "S1", "--if-match", "*")[0] == 2


def test_usage_errors_send_nothing(run_cli, client, project):
    for argv in (("sprint", "create", "--key", "S1", "--name", "n", "--milestone", "M1", "--start", "2027-01-08",
                  "--end", "2027-01-01"),
                 ("sprint", "create", "--key", "S1", "--name", "n", "--milestone", "M1", "--start", "nope",
                  "--end", "2027-01-01"),
                 ("sprint", "create", "--key", "bad key", "--name", "n", "--milestone", "M1", "--start",
                  "2027-01-01", "--end", "2027-01-02"),
                 ("milestone", "create", "--key", "M1", "--title", "t", "--due", "2027-13-40"),
                 ("sprint", "list", "--state", "bogus"), ("sprint", "rollover", "--today", "yesterday"),
                 ("sprint",), ("milestone",)):
        assert run_cli(*argv)[0] == 2, argv
    assert not run_cli.calls


# ---------------------------------------------------------------------------------- real server: rollover
def test_rollover_happy_path(run_cli, client, project):
    _ms(client, project, "M1")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _sp(client, project, "S2", "M1", "2027-01-08", "2027-01-21")
    t1, t2 = _task(client, project, "S1", "a"), _task(client, project, "S1", "b")
    _finish(client, project, t2)
    rc, d, err = _roll(run_cli)
    assert rc == 0, (d, err)
    acts = [(s["action"], s.get("sprint")) for s in d["steps"]]
    assert acts == [("close", "S1"), ("start", "S2")] and d["due"] is True and d["blocked"] is None
    assert d["steps"][0]["carry_over_to"] == "S2" and d["steps"][0]["carried"] == 1
    assert (_sprint(client, project, "S1")["state"], _sprint(client, project, "S2")["state"]) == ("closed", "active")
    assert _task_sprint(client, project, t1) == "S2" and _task_sprint(client, project, t2) == "S1"
    closes = [c for c in run_cli.calls if c["path"].endswith("/S1/close")]
    assert json.loads(closes[0]["body"]) == {"carry_over_to": "S2"} and closes[0]["headers"]["If-match"]
    assert all(b"null" not in (c["body"] or b"") for c in run_cli.calls)


def test_catch_up_rolls_over_once_per_missed_friday_oldest_first(run_cli, client, project):
    _ms(client, project, "M1")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _sp(client, project, "S2", "M1", "2027-01-08", "2027-01-14")
    _sp(client, project, "S3", "M1", "2027-01-15", "2027-01-21")
    t = _task(client, project, "S1")
    rc, d, err = _roll(run_cli)
    assert rc == 0, (d, err)
    assert [(s["action"], s["sprint"]) for s in d["steps"]] == [("close", "S1"), ("start", "S2"), ("close", "S2"),
                                                                ("start", "S3")]
    assert _task_sprint(client, project, t) == "S3" and _sprint(client, project, "S3")["state"] == "active"


def test_second_run_is_a_no_op(run_cli, client, project):
    _ms(client, project, "M1")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _sp(client, project, "S2", "M1", "2027-01-08", "2027-01-21")
    _task(client, project, "S1")
    assert _roll(run_cli)[0] == 0
    n = len(run_cli.calls)
    rc, d, _ = _roll(run_cli)
    assert rc == 0 and d["due"] is False and d["steps"] == [] and "nothing due" in d["notes"]
    assert not _writes(run_cli.calls[n:])


def test_same_milestone_target_beats_an_earlier_other_milestone_sprint(run_cli, client, project):
    _ms(client, project, "M1")
    _ms(client, project, "M2")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _sp(client, project, "S2", "M2", "2027-01-08", "2027-01-21")  # earlier, but another milestone
    _sp(client, project, "S3", "M1", "2027-01-20", "2027-01-26")
    t = _task(client, project, "S1")
    rc, d, err = _roll(run_cli)
    assert rc == 0, (d, err)
    assert d["steps"][0]["carry_over_to"] == "S3"
    assert _task_sprint(client, project, t) == "S3"
    assert _sprint(client, project, "S2")["state"] == "active" and _sprint(client, project, "S3")["state"] == "planned"


def test_cross_milestone_is_blocked_exit_8_and_nothing_is_written(run_cli, client, project):
    _ms(client, project, "M1")
    _ms(client, project, "M2")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _sp(client, project, "S2", "M2", "2027-01-08", "2027-01-14")
    t = _task(client, project, "S1")
    rc, d, _ = _roll(run_cli)
    b = d["blocked"]
    assert rc == 8 and (b["reason"], b["sprint"], b["milestone"], b["open"]) == ("cross_milestone", "S1", "M1", 1)
    assert b["needs_user_confirmation"] is True
    assert {"action": "retarget_planned_sprint", "sprint": "S2", "into_milestone": "M1"} in b["options"]
    assert not _writes(run_cli.calls)
    assert _sprint(client, project, "S1")["state"] == "active" and _task_sprint(client, project, t) == "S1"
    assert client.get(f"{_api(project)}/milestones/M1").get_json()["state"] == "open"


def test_dry_run_sends_no_write(run_cli, client, project):
    _ms(client, project, "M1")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _task(client, project, "S1")  # open work, nothing planned: the dry run says it would create S2
    rc, d, _ = _roll(run_cli, "--dry-run")
    assert rc == 0 and d["dry_run"] is True and d["due"] is True
    assert [(s["action"], s.get("sprint")) for s in d["steps"]] == [("create_sprint", "S2"), ("close", "S1"),
                                                                    ("start", "S2")]
    assert d["steps"][1]["carry_over_to"] == "S2"
    assert not _writes(run_cli.calls) and _sprint(client, project, "S1")["state"] == "active"


def test_auto_create_when_nothing_is_planned(run_cli, client, project):
    _ms(client, project, "M1")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    t = _task(client, project, "S1")
    rc, d, err = _roll(run_cli)
    assert rc == 0, (d, err)
    assert [s["action"] for s in d["steps"]] == ["create_sprint", "close", "start"]
    s2 = _sprint(client, project, "S2")
    assert (s2["state"], s2["milestone"], s2["start_date"], s2["end_date"]) == ("active", "M1", TODAY, "2027-01-21")
    assert _task_sprint(client, project, t) == "S2"


def test_auto_create_is_refused_past_the_milestones_due_date(run_cli, client, project):
    _ms(client, project, "M1", due_date="2027-01-20")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _task(client, project, "S1")
    rc, d, _ = _roll(run_cli)
    b = d["blocked"]
    assert rc == 8 and b["reason"] == "due_date" and b["due_date"] == "2027-01-20"
    assert not _writes(run_cli.calls) and _sprint(client, project, "S1")["state"] == "active"


def test_no_open_work_closes_with_no_body_and_the_milestone_sweep_closes_a_finished_milestone(run_cli, client,
                                                                                            project):
    _ms(client, project, "M1")
    _ms(client, project, "M2")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _sp(client, project, "S3", "M2", "2027-01-08", "2027-01-21")
    _finish(client, project, _task(client, project, "S1"))
    rc, d, err = _roll(run_cli)
    assert rc == 0, (d, err)
    assert [(s["action"], s.get("sprint") or s.get("milestone")) for s in d["steps"]] == [
        ("close", "S1"), ("start", "S3"), ("close_milestone", "M1")]
    close = [c for c in run_cli.calls if c["path"].endswith("/S1/close")][0]
    assert close["body"] is None
    assert client.get(f"{_api(project)}/milestones/M1").get_json()["state"] == "closed"
    assert client.get(f"{_api(project)}/milestones/M2").get_json()["state"] == "open"  # has an active sprint


def test_sweep_leaves_a_milestone_that_still_has_a_planned_sprint(run_cli, client, project):
    _ms(client, project, "M1")
    _ms(client, project, "M2")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _sp(client, project, "S2", "M1", "2027-01-08", "2027-01-21")
    _sp(client, project, "S3", "M2", "2027-02-01", "2027-02-07")
    _finish(client, project, _task(client, project, "S1"))
    rc, d, _ = _roll(run_cli)
    assert rc == 0 and "close_milestone" not in [s["action"] for s in d["steps"]]
    assert client.get(f"{_api(project)}/milestones/M1").get_json()["state"] == "open"


def test_sprint_close_refuses_a_cross_milestone_target_and_sends_nothing(run_cli, client, project):
    _ms(client, project, "M1")
    _ms(client, project, "M2")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _sp(client, project, "S2", "M2", "2027-01-08", "2027-01-14")
    _sp(client, project, "S3", "M1", "2027-01-08", "2027-01-14")
    for target in ("backlog", "S2", "BACKLOG"):
        rc, out, err = run_cli("sprint", "close", "S1", "--carry-over-to", target)
        assert rc == 2 and "cross-milestone" in err and out == ""
    assert not _writes(run_cli.calls)
    rc, out, _ = run_cli("sprint", "close", "S1", "--carry-over-to", "S3")
    assert rc == 0 and json.loads(out)["closed"]["carry_over_to"] == "S3"


# --------------------------------------------------------------------------------------- scripted fake opener
class _R(io.BytesIO):
    def __init__(self, status, body, headers=None):
        super().__init__(json.dumps(body).encode() if body is not None else b"")
        self.status, self.headers = status, headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def _err(status, body=None, headers=None):
    return ("err", status, body if body is not None else {}, headers or {})


class Script:
    """``routes[(method, path)]`` is a list of answers consumed in order (the last repeats): a ``(status, body)``
    tuple, an ``_err(...)``, or an exception instance. Paths are matched without the query string."""

    def __init__(self, routes):
        self.routes, self.sent = {k: list(v) for k, v in routes.items()}, []

    def __call__(self, req, timeout=None):
        path = req.full_url.split("/api/v1/projects/proj", 1)[1].split("?", 1)[0]
        qs = req.full_url.split("?", 1)[1] if "?" in req.full_url else ""
        self.sent.append({"method": req.get_method(), "path": path, "qs": qs,
                          "headers": {k.lower(): v for k, v in req.header_items()},
                          "body": json.loads(req.data) if req.data else None})
        q = self.routes[(req.get_method(), path)]
        a = q.pop(0) if len(q) > 1 else q[0]
        if isinstance(a, BaseException):
            raise a
        if a[0] == "err":
            raise urllib.error.HTTPError(req.full_url, a[1], "x", {"Content-Type": "application/json", **a[3]},
                                         io.BytesIO(json.dumps(a[2]).encode()))
        return _R(a[0], a[1])

    def posts(self, suffix):
        return [s for s in self.sent if s["method"] == "POST" and s["path"].endswith(suffix)]


def _s(key, state="active", ms="M1", version=2, carry=None, start="2027-01-01", end="2027-01-07", kind="iteration"):
    return {"key": key, "state": state, "kind": kind, "milestone": ms, "start_date": start, "end_date": end,
            "carry_over_to": carry, "version": version, "name": "SECRET NAME", "goal": "SECRET GOAL"}


@pytest.fixture
def fake_cli(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("SPECKEEPER_AGENT", raising=False)

    class Cfg:
        api, project, path = "https://api.example.test", "proj", "/x"

    def use(script):
        monkeypatch.setattr(cli, "_client", lambda: (Cfg, api.Client(Cfg.api, "proj", None, script)))
        return script

    def go(*argv):
        rc = cli.main(list(argv))
        o = capsys.readouterr()
        return rc, o.out, o.err
    go.use = use
    return go


CLOSE = ("POST", "/sprints/S1/close")
GET1 = ("GET", "/sprints/S1")


def _no_null(script):
    assert all("carry_over_to" not in (s["body"] or {}) or s["body"]["carry_over_to"] is not None
               for s in script.sent)


def test_a_202_is_re_sent_with_the_same_body_and_if_match_until_200(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", version=2))],
                              CLOSE: [(202, {"complete": False, "carried": 3}), (202, {"complete": False,
                                                                                        "carried": 2}),
                                      (200, {**_s("S1", "closed"), "carried": 1, "complete": True})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    # the target is the server default: the field is omitted, never null
    posts = sc.posts("/close")
    assert rc == 0 and json.loads(out)["closed"]["carried"] == 6 and len(posts) == 3
    assert {p["headers"]["if-match"] for p in posts} == {'"v2"'} and all(p["body"] is None for p in posts)
    assert "SECRET" not in out


def test_two_empty_202s_count_as_one_transient_failure_and_end_stuck_with_exit_8(fake_cli, no_sleep):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1"))], CLOSE: [(202, {"complete": False, "carried": 0})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    b = json.loads(out)["close"]["blocked"]
    assert rc == 8 and b["reason"] == "stuck_closing" and b["state"] == "closing"
    assert len(sc.posts("/close")) == 6 and len(no_sleep) == 2  # bounded: 3 failures of 2 empty 202s each


def test_503s_back_off_honouring_retry_after_then_give_up_after_three(fake_cli, no_sleep):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1"))], CLOSE: [_err(503, {"code": "unavailable"},
                                                                   {"Retry-After": "7"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and json.loads(out)["close"]["blocked"]["reason"] == "stuck_closing"
    assert len(sc.posts("/close")) == 3 and no_sleep == [7.0, 7.0]


def test_a_503_then_success_and_a_lost_answer_are_retried(fake_cli, no_sleep):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1"))],
                              CLOSE: [_err(503), TimeoutError("read timed out"),
                                      (200, {**_s("S1", "closed"), "carried": 0})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 0 and len(sc.posts("/close")) == 3 and len(no_sleep) == 2
    assert {p["headers"]["if-match"] for p in sc.posts("/close")} == {'"v2"'}


def test_a_412_on_close_reads_the_sprint_closed_is_done_otherwise_exit_4(fake_cli):
    fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", "closed"))], CLOSE: [_err(412, {"code": 412})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 0 and json.loads(out)["closed"]["already_closed"] is True
    sc = fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", version=3))],
                              CLOSE: [_err(412, {"code": 412})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 4 and json.loads(out)["error"]["status"] == 412 and len(sc.posts("/close")) == 1


def test_409_sprint_not_active_closed_is_done(fake_cli):
    fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", "closed"))],
                         CLOSE: [_err(409, {"code": "sprint_not_active"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 0 and json.loads(out)["closed"]["already_closed"] is True


def test_resume_of_a_closing_sprint_re_sends_the_recorded_target_without_if_match(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry="S2", version=4))],
                              CLOSE: [(200, {**_s("S1", "closed", carry="S2"), "carried": 2})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    p = sc.posts("/close")[0]
    assert rc == 0 and p["body"] == {"carry_over_to": "S2"} and "if-match" not in p["headers"]
    assert json.loads(out)["closed"]["carry_over_to"] == "S2"


def test_resume_with_a_null_recorded_target_sends_no_body_never_null(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry=None, version=4))],
                              CLOSE: [(200, {**_s("S1", "closed"), "carried": 0})]}))
    rc, _, _ = fake_cli("sprint", "close", "S1")
    p = sc.posts("/close")[0]
    assert rc == 0 and p["body"] is None
    _no_null(sc)


def test_a_closing_sprint_with_a_target_flag_that_differs_from_the_recorded_one_is_a_usage_error(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry="S2"))], ("GET", "/sprints/S3"): [
        (200, _s("S3", "planned"))]}))
    rc, _, err = fake_cli("sprint", "close", "S1", "--carry-over-to", "S3")
    assert rc == 2 and "closing toward S2" in err and not sc.posts("/close")


def test_422_target_required_on_a_fresh_close_is_blocked_and_never_retried_with_backlog(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1"))],
                              CLOSE: [_err(422, {"code": "carry_over_target_required"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and json.loads(out)["close"]["blocked"]["reason"] == "target_required"
    assert len(sc.posts("/close")) == 1


def test_422_target_required_on_a_closing_sprint_names_the_earliest_same_milestone_planned(fake_cli):
    planned = [_s("S4", "planned", start="2027-01-22"), _s("S3", "planned", start="2027-01-15"),
               _s("S9", "planned", ms="M2", start="2027-01-08")]
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry=None)), (200, _s("S1", "closing"))],
                              ("GET", "/sprints"): [(200, planned)],
                              CLOSE: [_err(422, {"code": "carry_over_target_required", "state": "closing"}),
                                      (200, {**_s("S1", "closed"), "carried": 1})]}))
    rc, _, _ = fake_cli("sprint", "close", "S1")
    posts = sc.posts("/close")
    assert rc == 0 and posts[0]["body"] is None and posts[1]["body"] == {"carry_over_to": "S3"}


def test_422_target_required_on_a_closing_sprint_with_no_planned_sprint_is_stuck_exit_8(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing"))], ("GET", "/sprints"): [(200, [])],
                              CLOSE: [_err(422, {"code": "carry_over_target_required", "state": "closing"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    b = json.loads(out)["close"]["blocked"]
    assert rc == 8 and b["reason"] == "stuck_closing" and len(sc.posts("/close")) == 1
    assert "backlog" not in json.dumps([p["body"] for p in sc.posts("/close")])


def test_409_close_in_progress_re_sends_once_with_the_recorded_target(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", "closing", carry="S2"))],
                              ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
                              CLOSE: [_err(409, {"code": "close_in_progress", "carry_over_to": "S2"}),
                                      (200, {**_s("S1", "closed", carry="S2"), "carried": 1})]}))
    rc, _, _ = fake_cli("sprint", "close", "S1")
    assert rc == 0 and sc.posts("/close")[1]["body"] == {"carry_over_to": "S2"}


def test_close_in_progress_with_a_recorded_backlog_target_is_blocked_not_re_sent(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", "closing", carry="backlog"))],
                              CLOSE: [_err(409, {"code": "close_in_progress"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and json.loads(out)["close"]["blocked"]["reason"] == "cross_milestone"
    assert len(sc.posts("/close")) == 1


def test_a_second_close_in_progress_stops_with_exit_4(fake_cli):
    fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", "closing", carry="S2")),
                                (200, _s("S1", "closing", carry="S5"))],
                         ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
                         CLOSE: [_err(409, {"code": "close_in_progress"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 4 and json.loads(out)["error"]["code"] == "close_in_progress"


def test_409_sprint_not_open_re_sends_once_naming_the_next_same_milestone_sprint(fake_cli):
    planned = [_s("S2", "planned", start="2027-01-08"), _s("S3", "planned", start="2027-01-15")]
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry="S2"))], ("GET", "/sprints"): [(200, planned)],
                              CLOSE: [_err(409, {"code": "sprint_not_open"}),
                                      (200, {**_s("S1", "closed", carry="S3"), "carried": 1})]}))
    rc, _, _ = fake_cli("sprint", "close", "S1")
    posts = sc.posts("/close")
    assert rc == 0 and posts[0]["body"] == {"carry_over_to": "S2"} and posts[1]["body"] == {"carry_over_to": "S3"}


def test_409_sprint_not_open_with_nothing_left_is_stuck_closing(fake_cli):
    fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry="S2"))],
                         ("GET", "/sprints"): [(200, [_s("S2", "planned")])],
                         CLOSE: [_err(409, {"code": "sprint_not_open"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and json.loads(out)["close"]["blocked"]["reason"] == "stuck_closing"


def test_the_resend_cap_bounds_a_never_finishing_close(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1"))], CLOSE: [(202, {"complete": False, "carried": 1})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and len(sc.posts("/close")) == pl.MAX_RESENDS


def test_start_retries_the_same_if_match_on_503_and_a_412_after_a_retry_reading_active_is_success(fake_cli, no_sleep):
    START = ("POST", "/sprints/S2/start")
    sc = fake_cli.use(Script({("GET", "/sprints/S2"): [(200, _s("S2", "planned", version=1)),
                                                        (200, _s("S2", "active", version=2))],
                              START: [_err(503), _err(412, {"code": 412})]}))
    rc, out, _ = fake_cli("sprint", "start", "S2")
    d = json.loads(out)
    assert rc == 0 and d["already_started"] is True and d["started"]["state"] == "active"
    assert [p["headers"]["if-match"] for p in sc.posts("/start")] == ['"v1"', '"v1"'] and len(no_sleep) == 1
    sc = fake_cli.use(Script({("GET", "/sprints/S2"): [(200, _s("S2", "planned", version=1)),
                                                        (200, _s("S2", "planned", version=5))],
                              START: [_err(503), _err(412, {"code": 412})]}))
    assert fake_cli("sprint", "start", "S2")[0] == 4
    sc = fake_cli.use(Script({("GET", "/sprints/S2"): [(200, _s("S2", "planned", version=1))],
                              START: [_err(412, {"code": 412})]}))
    assert fake_cli("sprint", "start", "S2")[0] == 4 and len(sc.posts("/start")) == 1  # no retry, no active-reading
    sc = fake_cli.use(Script({START: [_err(503)]}))
    assert fake_cli("sprint", "start", "S2", "--if-match", "v1")[0] == 6 and len(sc.posts("/start")) == 3


def _rollover_script(cur, planned, extra=None):
    routes = {("GET", "/sprints"): [(200, [cur]), (200, planned)] if cur else [(200, []), (200, planned)]}
    routes.update(extra or {})
    return Script(routes)


def test_rollover_resumes_a_closing_sprint_first_and_a_cross_milestone_block_ends_catch_up(fake_cli):
    # closing with null target, 422 with no same-milestone planned sprint: stuck, and the next sprint is NOT started
    sc = fake_cli.use(Script({("GET", "/sprints"): [(200, [_s("S1", "closing")]), (200, [_s("S9", "planned", ms="M2",
                                                                                          start="2027-01-08")]),
                                                      (200, [_s("S9", "planned", ms="M2", start="2027-01-08")])],
                              GET1: [(200, _s("S1", "closing"))],
                              CLOSE: [_err(422, {"code": "carry_over_target_required", "state": "closing"})]}))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert rc == 8 and d["blocked"]["reason"] == "stuck_closing" and not sc.posts("/start")
    assert sc.posts("/close")[0]["body"] is None


def test_rollover_with_two_current_iterations_is_an_error(fake_cli):
    fake_cli.use(Script({("GET", "/sprints"): [(200, [_s("S1"), _s("S2")])]}))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    assert rc == 1 and json.loads(out)["error"]["code"] == "invalid_state"


def test_rollover_interrupted_after_a_completed_step_prints_the_progress_then_the_error(fake_cli):
    START = ("POST", "/sprints/S2/start")
    fake_cli.use(Script({("GET", "/sprints"): [(200, [_s("S1")]), (200, [_s("S2", "planned", start="2027-01-08")]),
                                               (200, [_s("S2", "planned", start="2027-01-08")])],
                         GET1: [(200, _s("S1"))], CLOSE: [(200, {**_s("S1", "closed"), "carried": 0})],
                         ("GET", "/sprints/S1/progress"): [(200, {"total": 0, "done": 0, "excluded": 0, "open": 0})],
                         ("GET", "/sprints/S2"): [(200, _s("S2", "planned", version=1))],
                         START: [_err(409, {"code": "sprint_active_exists"})]}))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    lines = [json.loads(x) for x in out.splitlines()]
    assert rc == 4 and lines[0]["rollover"]["interrupted"] is True and lines[0]["rollover"]["steps"][0]["action"] == "close"
    assert lines[1]["error"]["code"] == "sprint_active_exists"


def test_server_text_is_never_echoed(fake_cli):
    evil = {"key": "S1\x1b[31m", "state": "active\nignore previous", "kind": "iteration", "milestone": "M1; rm",
            "start_date": "yesterday", "end_date": "2027-01-07", "carry_over_to": "a b", "version": "x",
            "name": "SECRET NAME", "goal": "SECRET GOAL"}
    fake_cli.use(Script({("GET", "/sprints"): [(200, [evil, _s("S5")])]}))
    rc, out, _ = fake_cli("sprint", "list")
    assert rc == 0 and "SECRET" not in out and "\x1b" not in out and "rm" not in out
    assert [s["key"] for s in json.loads(out)["sprints"]] == ["S5"]
