"""CCPLUGIN-68: ``speckeeper milestone ...`` and ``speckeeper sprint ...`` (incl. ``sprint rollover``).

Two styles, as in test_cli_task_create.py: (1) the real Spec Server app on BOTH backends via the Flask opener (the
``client`` fixture is parametrised over postgres and dynamodb); (2) a scripted fake opener for the 202 loops, the 503
back-off (sleep injected, so nothing really sleeps) and the 409/412/422 branches."""
from __future__ import annotations

import datetime
import io
import json
import urllib.error

import pytest

from tests.plugin import load_speckeeper
from tests.plugin.flask_opener import make_opener

api = load_speckeeper("api")
cli = load_speckeeper("cli")
pl = load_speckeeper("planning")
ro = load_speckeeper("rollover")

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
                              ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],  # the resume's cross check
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


def test_a_second_close_in_progress_stops_with_exit_4_unless_the_sprint_reads_closing(fake_cli):
    fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", "closing", carry="S2")),
                                (200, _s("S1", "active", carry="S5"))],
                         ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
                         CLOSE: [_err(409, {"code": "close_in_progress"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 4 and json.loads(out)["error"]["code"] == "close_in_progress"
    # the same, but the sprint still reads closing: another instance is mid-close: stuck (exit 8), not a bare 409
    fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", "closing", carry="S2")),
                                (200, _s("S1", "closing", carry="S5"))],
                         ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
                         CLOSE: [_err(409, {"code": "close_in_progress"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    b = json.loads(out)["close"]["blocked"]
    assert rc == 8 and b["reason"] == "stuck_closing" and b["sends"] == 2 and b["carried_so_far"] == 0


def test_409_sprint_not_open_re_sends_once_naming_the_next_same_milestone_sprint(fake_cli):
    planned = [_s("S2", "planned", start="2027-01-08"), _s("S3", "planned", start="2027-01-15")]
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry="S2"))], ("GET", "/sprints"): [(200, planned)],
                              ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
                              CLOSE: [_err(409, {"code": "sprint_not_open"}),
                                      (200, {**_s("S1", "closed", carry="S3"), "carried": 1})]}))
    rc, _, _ = fake_cli("sprint", "close", "S1")
    posts = sc.posts("/close")
    assert rc == 0 and posts[0]["body"] == {"carry_over_to": "S2"} and posts[1]["body"] == {"carry_over_to": "S3"}


def test_409_sprint_not_open_with_nothing_left_is_stuck_closing(fake_cli):
    fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry="S2"))],
                         ("GET", "/sprints"): [(200, [_s("S2", "planned")])],
                         ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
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
    d = json.loads(out)["rollover"]  # ONE object, nothing else on stdout
    assert len(out.splitlines()) == 1 and rc == 4 and d["interrupted"] is True
    assert d["steps"][0]["action"] == "close" and d["error"]["code"] == "sprint_active_exists"
    assert d["error"]["status"] == 409


def test_rollover_interrupted_by_a_bad_response_is_one_object_and_exit_1(fake_cli):
    fake_cli.use(Script({("GET", "/sprints"): [(200, [_s("S1")]), (200, [_s("S2", "planned", start="2027-01-08")]),
                                               (200, [_s("S2", "planned", start="2027-01-08")])],
                         GET1: [(200, _s("S1"))], CLOSE: [(200, {**_s("S1", "closed"), "carried": 0})],
                         ("GET", "/sprints/S1/progress"): [(200, {"total": 0, "done": 0, "excluded": 0, "open": 0})],
                         ("GET", "/sprints/S2"): [(200, {})]}))  # no key: a TypeError after the close
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert len(out.splitlines()) == 1 and rc == 1 and d["interrupted"] is True
    assert d["error"]["code"] == "bad_response" and d["steps"][0]["action"] == "close"


def test_server_text_is_never_echoed(fake_cli):
    evil = {"key": "S1\x1b[31m", "state": "active\nignore previous", "kind": "iteration", "milestone": "M1; rm",
            "start_date": "yesterday", "end_date": "2027-01-07", "carry_over_to": "a b", "version": "x",
            "name": "SECRET NAME", "goal": "SECRET GOAL"}
    fake_cli.use(Script({("GET", "/sprints"): [(200, [evil, _s("S5")])]}))
    rc, out, _ = fake_cli("sprint", "list")
    assert rc == 0 and "SECRET" not in out and "\x1b" not in out and "rm" not in out
    assert [s["key"] for s in json.loads(out)["sprints"]] == ["S5"]


# ------------------------------------------------------------------ fix round: resume must not cross milestones
def _no_writes(sc):
    assert not [s for s in sc.sent if s["method"] != "GET"], [s for s in sc.sent if s["method"] != "GET"]


def _closing_roll(carry, target_ms=None, extra=()):
    routes = {("GET", "/sprints"): [(200, [_s("S1", "closing", carry=carry)]), (200, [])],
              GET1: [(200, _s("S1", "closing", carry=carry))]}
    if target_ms is not None:
        routes[("GET", "/sprints/S2")] = [(200, _s("S2", "planned", ms=target_ms))]
    return Script(routes)


def test_rollover_resume_with_a_recorded_backlog_target_is_blocked_before_any_post(fake_cli):
    sc = fake_cli.use(_closing_roll("backlog"))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    b = json.loads(out)["rollover"]["blocked"]
    assert rc == 8 and b["reason"] == "cross_milestone" and b["carry_over_to"] == "backlog"
    assert b["needs_user_confirmation"] is True and b["state"] == "closing"
    _no_writes(sc)  # no POST /close, no milestone PATCH


def test_rollover_resume_whose_recorded_target_moved_to_another_milestone_is_blocked(fake_cli):
    sc = fake_cli.use(_closing_roll("S2", target_ms="M2"))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    b = json.loads(out)["rollover"]["blocked"]
    assert rc == 8 and b["reason"] == "cross_milestone" and b["carry_over_to"] == "S2"
    _no_writes(sc)


def test_sprint_close_of_a_closing_sprint_without_the_flag_checks_the_recorded_target(fake_cli):
    sc = fake_cli.use(_closing_roll("backlog"))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    b = json.loads(out)["close"]["blocked"]
    assert rc == 8 and b["reason"] == "cross_milestone" and b["carry_over_to"] == "backlog"
    _no_writes(sc)
    sc = fake_cli.use(_closing_roll("S2", target_ms="M2"))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and json.loads(out)["close"]["blocked"]["reason"] == "cross_milestone"
    _no_writes(sc)
    # a same-milestone recorded target still resumes
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry="S2"))],
                              ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
                              CLOSE: [(200, {**_s("S1", "closed", carry="S2"), "carried": 1})]}))
    assert fake_cli("sprint", "close", "S1")[0] == 0 and sc.posts("/close")[0]["body"] == {"carry_over_to": "S2"}


def test_rollover_dry_run_reports_the_same_cross_milestone_block(fake_cli):
    for carry, tms in (("backlog", None), ("S2", "M2")):
        sc = fake_cli.use(_closing_roll(carry, target_ms=tms))
        rc, out, _ = fake_cli("sprint", "rollover", "--dry-run", "--today", TODAY)
        d = json.loads(out)["rollover"]
        assert rc == 8 and d["dry_run"] is True and d["blocked"]["reason"] == "cross_milestone"
        _no_writes(sc)


def test_unknown_milestones_are_never_the_same_milestone(fake_cli):
    # both milestones null: two Nones must not compare equal
    sc = fake_cli.use(Script({("GET", "/sprints"): [(200, [_s("S1", ms=None)]),
                                                    (200, [_s("S2", "planned", ms=None, start="2027-01-08")])]}))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    b = json.loads(out)["rollover"]["blocked"]
    assert rc == 8 and b["reason"] == "unknown_milestone" and b["milestone"] is None
    _no_writes(sc)
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", ms=None))], ("GET", "/sprints/S2"): [(200, _s("S2", "planned",
                                                                                                    ms=None))]}))
    rc, out, err = fake_cli("sprint", "close", "S1", "--carry-over-to", "S2")
    assert rc == 2 and "cross-milestone" in err
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and json.loads(out)["close"]["blocked"]["reason"] == "unknown_milestone"
    _no_writes(sc)
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing", ms=None))]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and json.loads(out)["close"]["blocked"]["reason"] == "unknown_milestone"
    _no_writes(sc)


def test_open_work_nothing_planned_and_a_closed_milestone_is_milestone_closed(fake_cli):
    sc = fake_cli.use(Script({("GET", "/sprints"): [(200, [_s("S1")]), (200, [])],
                              ("GET", "/sprints/S1/progress"): [(200, {"total": 3, "done": 0, "excluded": 0,
                                                                       "open": 3})],
                              ("GET", "/milestones/M1"): [(200, {"key": "M1", "state": "closed", "version": 2})]}))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    b = json.loads(out)["rollover"]["blocked"]
    assert rc == 8 and b["reason"] == "milestone_closed" and b["open"] == 3
    _no_writes(sc)


# ------------------------------------------------------------------------------------- sweep, fake opener
def _sweep(patch, milestones=("M1", "M2"), total=4, open_=0, planned_in_sweep=None, ms_state="open"):
    routes = {("GET", "/sprints"): [(200, [_s("S1")]), (200, []), (200, [])],
              ("GET", "/sprints/S1/progress"): [(200, {"total": 0, "done": 0, "excluded": 0, "open": 0})],
              CLOSE: [(200, {**_s("S1", "closed"), "carried": 0})],
              ("GET", "/milestones"): [(200, [{"key": k, "state": "open", "version": 3} for k in milestones])]}
    if planned_in_sweep is not None:
        routes[("GET", "/sprints")].append((200, planned_in_sweep))
    for k in milestones:
        routes[("GET", f"/milestones/{k}/progress")] = [(200, {"total": total, "done": total - open_,
                                                               "excluded": 0, "open": open_})]
        routes[("GET", f"/milestones/{k}")] = [(200, {"key": k, "state": ms_state, "version": 3})]
        routes[("PATCH", f"/milestones/{k}")] = patch.get(k, [(200, {"key": k, "state": "closed"})])
    return Script(routes)


def _patches(sc):
    return [s for s in sc.sent if s["method"] == "PATCH"]


def test_sweep_sends_if_match_and_a_409_or_412_is_noted_and_the_sweep_continues(fake_cli):
    for status in (409, 412):
        sc = fake_cli.use(_sweep({"M1": [_err(status, {"code": status})]}))
        rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
        d = json.loads(out)["rollover"]
        assert rc == 0 and [p["path"] for p in _patches(sc)] == ["/milestones/M1", "/milestones/M2"]
        assert all(p["headers"]["if-match"] == '"v3"' and p["body"] == {"state": "closed"} for p in _patches(sc))
        assert any(f"milestone M1 not closed: {status}" in n for n in d["notes"])
        assert [s["milestone"] for s in d["steps"] if s["action"] == "close_milestone"] == ["M2"]


def test_sweep_stops_on_a_429_and_notes_it(fake_cli):
    sc = fake_cli.use(_sweep({"M1": [_err(429, {"code": "rate_limited"})]}))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert rc == 0 and [p["path"] for p in _patches(sc)] == ["/milestones/M1"]
    assert any("stopped: rate limited (429)" in n for n in d["notes"])
    assert not [s for s in d["steps"] if s["action"] == "close_milestone"]


def test_sweep_does_not_close_a_milestone_with_no_work_open_work_a_sibling_sprint_or_already_closed(fake_cli):
    for kw in ({"total": 0}, {"open_": 1}, {"ms_state": "closed"}, {"planned_in_sweep": [_s("S5", "planned")]}):
        sc = fake_cli.use(_sweep({}, milestones=("M1",), **kw))
        rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
        assert rc == 0 and not _patches(sc), kw
    sc = fake_cli.use(_sweep({}, milestones=("M1",)))  # the control: all finished, nothing planned: closed
    assert fake_cli("sprint", "rollover", "--today", TODAY)[0] == 0 and len(_patches(sc)) == 1


def test_a_milestone_with_no_work_at_all_is_not_closed_by_the_sweep_real_server(run_cli, client, project):
    _ms(client, project, "M1")
    _ms(client, project, "M0")  # no sprints, no tasks
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _finish(client, project, _task(client, project, "S1"))
    rc, d, _ = _roll(run_cli)
    assert rc == 0 and [s.get("milestone") for s in d["steps"] if s["action"] == "close_milestone"] == ["M1"]
    assert client.get(f"{_api(project)}/milestones/M0").get_json()["state"] == "open"


def test_dry_run_on_a_finished_milestone_writes_nothing_not_even_the_milestone_patch(run_cli, client, project):
    _ms(client, project, "M1")
    _ms(client, project, "M2")
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _sp(client, project, "S3", "M2", "2027-01-08", "2027-01-21")
    _finish(client, project, _task(client, project, "S1"))
    rc, d, _ = _roll(run_cli, "--dry-run")
    assert rc == 0 and d["dry_run"] is True and "close_milestone" not in [s["action"] for s in d["steps"]]
    assert not _writes(run_cli.calls)
    assert client.get(f"{_api(project)}/milestones/M1").get_json()["state"] == "open"
    assert _sprint(client, project, "S1")["state"] == "active"


# ----------------------------------------------------------------------------------------- pinned literals
def test_the_bounds_are_pinned_by_literal():
    assert pl.MAX_RESENDS == 40 and ro.MAX_ROUNDS == 8 and pl.MAX_TRANSIENT == 3 and pl.MAX_RETRY_AFTER == 30


def test_catch_up_stops_after_eight_rounds_and_says_so(run_cli, client, project):
    _ms(client, project, "M1")
    _sp(client, project, "S1", "M1", "2026-11-06", "2026-11-12", start_it=True)
    starts = ["2026-11-13", "2026-11-20", "2026-11-27", "2026-12-04", "2026-12-11", "2026-12-18", "2026-12-25",
              "2027-01-01", "2027-01-08"]
    for i, s in enumerate(starts, 2):
        _sp(client, project, f"S{i}", "M1", s, (datetime.date.fromisoformat(s) + datetime.timedelta(days=6)).isoformat())
    rc, d, err = _roll(run_cli)
    assert rc == 0, (d, err)
    assert [s["action"] for s in d["steps"]].count("close") == 8
    assert any("catch-up stopped after 8 rounds" in n for n in d["notes"])
    assert _sprint(client, project, "S9")["state"] == "active" and _sprint(client, project, "S10")["state"] == "planned"


# ----------------------------------------------------------------------------------------- boundaries
def test_due_boundaries():
    cur = {"state": "active", "end_date": TODAY}
    assert ro._due(cur, [], TODAY) is False                                   # ends today: not yet overdue
    assert ro._due({**cur, "end_date": "2027-01-14"}, [], TODAY) is True
    assert ro._due({"state": "closing", "end_date": "2099-01-01"}, [], TODAY) is True  # an unfinished close
    assert ro._due(None, [{"start_date": TODAY}], TODAY) is True               # a planned start today is due
    assert ro._due(None, [{"start_date": "2027-01-16"}], TODAY) is False
    assert ro._due(None, [], TODAY) is False


def test_earliest_orders_by_date_then_key_not_by_key():
    def mk(k, d):
        return {"key": k, "start_date": d}
    got = pl.earliest([mk("S9", "2027-01-08"), mk("S10", "2027-01-01"), mk("S2", None), mk("S11", "2027-01-01")])
    assert [s["key"] for s in got] == ["S10", "S11", "S9", "S2"]


def test_auto_create_fits_exactly_on_the_due_date_but_not_a_day_after(run_cli, client, project):
    _ms(client, project, "M1", due_date="2027-01-21")  # the new sprint ends 2027-01-21
    _sp(client, project, "S1", "M1", "2027-01-01", "2027-01-07", start_it=True)
    _task(client, project, "S1")
    rc, d, err = _roll(run_cli)
    assert rc == 0 and d["blocked"] is None and d["steps"][0]["end_date"] == "2027-01-21", (d, err)


def test_auto_create_starts_after_a_current_sprint_that_ends_on_the_friday(run_cli, client, project):
    _ms(client, project, "M1")
    _sp(client, project, "S1", "M1", "2027-01-09", "2027-01-15", start_it=True)  # ends the Friday before today
    _task(client, project, "S1")
    rc, out, _ = run_cli("sprint", "rollover", "--dry-run", "--today", "2027-01-16")
    c = json.loads(out)["rollover"]["steps"][0]
    assert rc == 0 and c["action"] == "create_sprint" and (c["start_date"], c["end_date"]) == ("2027-01-16",
                                                                                              "2027-01-22")


# --------------------------------------------------------------------------------- auto-create duplicate 409
def _autocreate(existing, post=None):
    routes = {("GET", "/sprints"): [(200, [_s("S1")]), (200, []), (200, [_s("S1")]),
                                    (200, [_s("S2", "planned", start="2027-01-15", end="2027-01-21")]),
                                    (200, [_s("S2", "active", start="2027-01-15", end="2027-01-21")]), (200, [])],
              ("GET", "/sprints/S1/progress"): [(200, {"total": 2, "done": 0, "excluded": 0, "open": 2})],
              ("GET", "/milestones/M1"): [(200, {"key": "M1", "state": "open", "due_date": None, "version": 1})],
              ("GET", "/milestones"): [(200, [])],
              ("POST", "/sprints"): [_err(409, {})],
              ("GET", "/sprints/S2"): [(200, existing)],
              ("POST", "/sprints/S2/start"): [(200, _s("S2", "active", start="2027-01-15", end="2027-01-21"))],
              CLOSE: [(200, {**_s("S1", "closed", carry="S2"), "carried": 2})]}
    return Script(routes)


def _s2(**kw):
    d = {**_s("S2", "planned", start="2027-01-15", end="2027-01-21", version=1), "name": "Sprint 2", "goal": None}
    d.update(kw)
    return d


def test_a_duplicate_409_on_auto_create_is_ours_only_when_every_field_matches(fake_cli):
    sc = fake_cli.use(_autocreate(_s2()))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert rc == 0 and d["steps"][0]["existed"] is True and sc.posts("/close")[0]["body"] == {"carry_over_to": "S2"}
    for bad in ({"name": "Other"}, {"goal": "g"}, {"kind": "backlog"}, {"milestone": "M2"},
                {"start_date": "2027-01-16"}, {"end_date": "2027-01-22"}, {"state": "active"}):
        sc = fake_cli.use(_autocreate(_s2(**bad)))
        rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
        assert rc == 4 and json.loads(out)["error"]["status"] == 409 and not sc.posts("/close"), bad


# ------------------------------------------------------------------------------- close_sprint branches
def test_close_in_progress_and_sprint_not_open_that_read_closed_are_already_closed(fake_cli):
    for code in ("close_in_progress", "sprint_not_open"):
        sc = fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", "closed", carry="S2"))],
                                  CLOSE: [_err(409, {"code": code})]}))
        rc, out, _ = fake_cli("sprint", "close", "S1")
        r = json.loads(out)["closed"]
        assert rc == 0 and r["already_closed"] is True and r["carry_over_to"] == "S2" and len(sc.posts("/close")) == 1


def test_a_lost_answer_resolved_by_a_read_reports_the_recorded_target_and_is_not_already_closed(fake_cli, no_sleep):
    fake_cli.use(Script({GET1: [(200, _s("S1")), (200, _s("S1", "closed", carry="S7"))],
                         CLOSE: [TimeoutError("read timed out"), _err(412, {"code": 412})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    r = json.loads(out)["closed"]
    assert rc == 0 and r["already_closed"] is False and r["resolved_by_read"] is True and r["carry_over_to"] == "S7"


def test_sprint_not_open_is_re_sent_only_once_then_stuck_when_closing(fake_cli):
    planned = [_s("S2", "planned", start="2027-01-08"), _s("S3", "planned", start="2027-01-15"),
               _s("S4", "planned", start="2027-01-22")]
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing", carry="S2"))], ("GET", "/sprints"): [(200, planned)],
                              ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
                              CLOSE: [_err(409, {"code": "sprint_not_open"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    b = json.loads(out)["close"]["blocked"]
    assert rc == 8 and b["reason"] == "stuck_closing" and b["sends"] == 2
    assert [p["body"] for p in sc.posts("/close")] == [{"carry_over_to": "S2"}, {"carry_over_to": "S3"}]


def test_a_second_422_after_a_retarget_on_a_closing_sprint_is_stuck(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closing"))],
                              ("GET", "/sprints"): [(200, [_s("S3", "planned", start="2027-01-15")])],
                              CLOSE: [_err(422, {"code": "carry_over_target_required", "state": "closing"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and json.loads(out)["close"]["blocked"]["reason"] == "stuck_closing"
    assert [p["body"] for p in sc.posts("/close")] == [None, {"carry_over_to": "S3"}]


def test_sprint_not_open_on_an_active_sprint_with_no_candidate_is_target_not_open(fake_cli):
    fake_cli.use(Script({GET1: [(200, _s("S1"))], ("GET", "/sprints"): [(200, [])],
                         CLOSE: [_err(409, {"code": "sprint_not_open"})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 8 and json.loads(out)["close"]["blocked"]["reason"] == "target_not_open"


def test_closing_an_already_closed_sprint_sends_nothing(fake_cli):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1", "closed", carry="S2"))]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    r = json.loads(out)["closed"]
    assert rc == 0 and r["already_closed"] is True and r["sends"] == 0 and r["carry_over_to"] == "S2"
    _no_writes(sc)


def test_a_stuck_close_reports_what_it_carried_and_sent(fake_cli):
    fake_cli.use(Script({GET1: [(200, _s("S1"))], CLOSE: [(202, {"complete": False, "carried": 1})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    b = json.loads(out)["close"]["blocked"]
    assert rc == 8 and b["sends"] == pl.MAX_RESENDS and b["carried_so_far"] == pl.MAX_RESENDS


# ------------------------------------------------------------------------------------------------ start
def test_a_first_attempt_412_or_409_not_planned_that_reads_active_is_already_started(fake_cli):
    for err in (_err(412, {"code": 412}), _err(409, {"code": "sprint_not_planned"})):
        sc = fake_cli.use(Script({("GET", "/sprints/S2"): [(200, _s("S2", "planned", version=1)),
                                                           (200, _s("S2", "active", version=2))],
                                  ("POST", "/sprints/S2/start"): [err]}))
        rc, out, _ = fake_cli("sprint", "start", "S2")
        d = json.loads(out)
        assert rc == 0 and d["already_started"] is True and len(sc.posts("/start")) == 1
    for state in ("cancelled", "closed"):  # anything but active is a conflict
        fake_cli.use(Script({("GET", "/sprints/S2"): [(200, _s("S2", "planned", version=1)),
                                                      (200, _s("S2", state, version=2))],
                             ("POST", "/sprints/S2/start"): [_err(409, {"code": "sprint_not_planned"})]}))
        assert fake_cli("sprint", "start", "S2")[0] == 4
    sc = fake_cli.use(Script({("GET", "/sprints/S2"): [(200, _s("S2", "planned", version=1))],
                              ("POST", "/sprints/S2/start"): [_err(409, {"code": "sprint_active_exists"})]}))
    assert fake_cli("sprint", "start", "S2")[0] == 4 and len(sc.sent) == 2  # no read-back for this one


def test_the_retry_after_back_off_is_capped_at_30_seconds(fake_cli, no_sleep):
    fake_cli.use(Script({("GET", "/sprints/S2"): [(200, _s("S2", "planned", version=1))],
                         ("POST", "/sprints/S2/start"): [_err(503, {}, {"Retry-After": "999"}),
                                                         (200, _s("S2", "active", version=2))]}))
    rc, _, _ = fake_cli("sprint", "start", "S2")
    assert rc == 0 and no_sleep == [30.0]


# ------------------------------------------------------------ fix round 2: mutation-testing survivors
def _client(script):
    return api.Client("https://api.example.test", "proj", None, script)


class _SiblingScript(Script):
    """A Script whose milestone-filtered ``GET /sprints`` (the sweep's sibling check) answers like the server: only
    the sprints whose state is in the requested ``state`` list."""

    def __init__(self, routes, siblings):
        super().__init__(routes)
        self.siblings = siblings

    def __call__(self, req, timeout=None):
        import urllib.parse
        path = req.full_url.split("/api/v1/projects/proj", 1)[1].split("?", 1)[0]
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        if req.get_method() == "GET" and path == "/sprints" and "milestone" in qs:
            self.sent.append({"method": "GET", "path": path, "qs": req.full_url.split("?", 1)[1], "headers": {},
                              "body": None})
            states = set(qs.get("state", [""])[0].split(","))
            return _R(200, [s for s in self.siblings if s["state"] in states])
        return super().__call__(req, timeout)


def _sweep_routes(milestones=("M1",), total=4, open_=0):
    s = _sweep({}, milestones=milestones, total=total, open_=open_)
    return s.routes


def test_dry_run_never_sweeps_even_a_milestone_that_is_eligible_regardless(fake_cli):
    # M2 has no sprint at all and all its work is finished; the dry run closes nothing, yet must not PATCH it
    sc = fake_cli.use(_sweep({}, milestones=("M2",)))
    rc, out, _ = fake_cli("sprint", "rollover", "--dry-run", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert rc == 0 and d["dry_run"] is True and d["steps"][0] == {"action": "close", "sprint": "S1",
                                                                  "carry_over_to": None, "planned": True}
    _no_writes(sc)
    assert not [s for s in sc.sent if s["path"].startswith("/milestones")]  # not even the sweep's reads


@pytest.mark.parametrize("state", ["planned", "active", "closing"])
def test_the_sweep_leaves_a_milestone_with_a_sibling_sprint_in_any_open_state(fake_cli, state):
    sc = fake_cli.use(_SiblingScript(_sweep_routes(), [_s("S5", state, ms="M1")]))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    assert rc == 0 and not _patches(sc), state
    sib = [s for s in sc.sent if s["path"] == "/sprints" and "milestone=M1" in s["qs"]]
    assert sib and all(set(__import__("urllib.parse").parse.parse_qs(s["qs"])["state"][0].split(",")) ==
                       {"planned", "active", "closing"} for s in sib)
    # the control: a sibling that is closed or cancelled does not hold the milestone open
    for done in ("closed", "cancelled"):
        sc = fake_cli.use(_SiblingScript(_sweep_routes(), [_s("S5", done, ms="M1")]))
        assert fake_cli("sprint", "rollover", "--today", TODAY)[0] == 0 and len(_patches(sc)) == 1, done


@pytest.mark.parametrize("status,rc,code", [(404, 1, "boom"), (500, 7, "maybe_applied")])
def test_a_sweep_error_other_than_409_412_429_propagates_and_is_not_reported_as_closed(fake_cli, status, rc, code):
    sc = fake_cli.use(_sweep({"M1": [_err(status, {"code": "boom"})]}))
    got, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert got == rc and d["interrupted"] is True and d["error"]["code"] == code
    assert [s["action"] for s in d["steps"]] == ["close", "start"]  # the finished close survives
    assert not [s for s in d["steps"] if s["action"] == "close_milestone"]
    assert [p["path"] for p in _patches(sc)] == ["/milestones/M1"]  # the sweep ended there, M2 was never tried


def test_a_run_whose_only_step_is_a_start_with_no_sprint_does_not_sweep(fake_cli):
    # discovery sees a due planned sprint, the fresh re-read no longer lists it: the only step is start/None
    sc = fake_cli.use(Script({("GET", "/sprints"): [(200, []), (200, [_s("S2", "planned", start="2027-01-08")]),
                                                    (200, [])],
                              ("GET", "/milestones"): [(200, [{"key": "M1", "state": "open", "version": 3}])]}))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert rc == 0 and [(s["action"], s["sprint"], s["reason"]) for s in d["steps"]] == [
        ("start", None, "next_sprint_not_started")]
    assert not [s for s in sc.sent if s["path"].startswith("/milestones")]


def test_a_run_whose_only_completed_step_is_a_start_does_sweep(fake_cli):
    s2 = _s("S2", "planned", start="2027-01-08", end="2027-01-21", version=1)
    sc = fake_cli.use(Script({
        ("GET", "/sprints"): [(200, []), (200, [s2]), (200, [s2]), (200, [_s("S2", "active", start="2027-01-08",
                                                                           end="2027-01-21")]), (200, []), (200, [])],
        ("GET", "/sprints/S2"): [(200, s2)],
        ("POST", "/sprints/S2/start"): [(200, _s("S2", "active", start="2027-01-08", end="2027-01-21"))],
        ("GET", "/milestones"): [(200, [{"key": "M1", "state": "open", "version": 3}])],
        ("GET", "/milestones/M1/progress"): [(200, {"total": 2, "done": 2, "excluded": 0, "open": 0})],
        ("GET", "/milestones/M1"): [(200, {"key": "M1", "state": "open", "version": 3})],
        ("PATCH", "/milestones/M1"): [(200, {"key": "M1", "state": "closed"})]}))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert rc == 0 and [(s["action"], s.get("sprint") or s.get("milestone")) for s in d["steps"]] == [
        ("start", "S2"), ("close_milestone", "M1")]
    assert len(_patches(sc)) == 1


def test_earliest_breaks_a_start_date_tie_by_key():
    def mk(k, d):
        return {"key": k, "start_date": d}
    assert [s["key"] for s in pl.earliest([mk("S11", "2027-01-01"), mk("S10", "2027-01-01")])] == ["S10", "S11"]
    assert [s["key"] for s in pl.earliest([mk("S3", None), mk("S2", None), mk("S1", "2027-02-01")])] == [
        "S1", "S2", "S3"]


def test_a_409_with_a_string_code_or_a_non_409_on_auto_create_is_never_adopted(fake_cli):
    for post in (_err(409, {"code": "sprint_key_exists"}), _err(422, {"code": "validation"}), _err(422, {}),
                 _err(404, {})):
        sc = fake_cli.use(_autocreate(_s2()))
        sc.routes[("POST", "/sprints")] = [post]
        rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
        assert rc != 0 and "error" in json.loads(out) and not sc.posts("/close"), post
        assert not [s for s in sc.sent if s["path"] == "/sprints/S2"]  # the duplicate was never even looked at
    sc = fake_cli.use(_autocreate(_s2()))  # the control: a bare duplicate whose every field matches IS adopted
    assert fake_cli("sprint", "rollover", "--today", TODAY)[0] == 0 and sc.posts("/close")


def _cip_script(*gets, close, extra=None):
    routes = {GET1: [(200, g) for g in gets], CLOSE: close, ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
              ("GET", "/sprints"): [(200, [_s("S2", "planned", start="2027-01-08"),
                                           _s("S3", "planned", start="2027-01-15")])]}
    routes.update(extra or {})
    return Script(routes)


CIP = _err(409, {"code": "close_in_progress"})
OK = (200, {**_s("S1", "closed", carry="S2"), "carried": 1})


def test_close_in_progress_with_no_recorded_target_is_stuck_closing_and_never_re_sent(fake_cli):
    sc = fake_cli.use(_cip_script(_s("S1"), _s("S1", "closing", carry=None), close=[CIP]))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    b = json.loads(out)["close"]["blocked"]
    assert rc == 8 and b["reason"] == "stuck_closing" and b["sends"] == 1 and len(sc.posts("/close")) == 1
    sc = fake_cli.use(_cip_script(_s("S1"), _s("S1", "active", carry=None), close=[CIP]))  # not closing: a conflict
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 4 and json.loads(out)["error"]["code"] == "close_in_progress" and len(sc.posts("/close")) == 1


def test_a_second_close_in_progress_naming_the_same_target_is_stuck_or_a_conflict(fake_cli):
    sc = fake_cli.use(_cip_script(_s("S1"), _s("S1", "closing", carry="S2"), _s("S1", "closing", carry="S2"),
                                  close=[CIP]))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    b = json.loads(out)["close"]["blocked"]
    assert rc == 8 and b["reason"] == "stuck_closing" and b["sends"] == 2
    assert [p["body"] for p in sc.posts("/close")] == [None, {"carry_over_to": "S2"}]
    fake_cli.use(_cip_script(_s("S1"), _s("S1", "closing", carry="S2"), _s("S1", "active", carry="S2"), close=[CIP]))
    assert fake_cli("sprint", "close", "S1")[0] == 4
    # the first one with a usable target is re-sent exactly once and then succeeds
    sc = fake_cli.use(_cip_script(_s("S1"), _s("S1", "closing", carry="S2"), close=[CIP, OK]))
    assert fake_cli("sprint", "close", "S1")[0] == 0 and len(sc.posts("/close")) == 2


def test_sprint_not_open_twice_on_a_sprint_that_does_not_read_closing_is_a_conflict_not_stuck(fake_cli):
    NOT_OPEN = _err(409, {"code": "sprint_not_open"})
    # first read: active with a recorded S2 and NO target of ours: S2 is what was tried, so S3 is next
    sc = fake_cli.use(_cip_script(_s("S1"), _s("S1", "active", carry="S2"), _s("S1", "active", carry="S3"),
                                  close=[NOT_OPEN]))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 4 and json.loads(out)["error"]["code"] == "sprint_not_open"
    assert [p["body"] for p in sc.posts("/close")] == [None, {"carry_over_to": "S3"}]


def test_a_progressing_202_resets_the_transient_run_and_the_back_off_schedule(fake_cli, no_sleep):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1"))],
                              CLOSE: [_err(503), (202, {"complete": False, "carried": 1}), _err(503), _err(503),
                                      (200, {**_s("S1", "closed"), "carried": 0})]}))
    rc, out, _ = fake_cli("sprint", "close", "S1")
    assert rc == 0 and len(sc.posts("/close")) == 5 and json.loads(out)["closed"]["carried"] == 1
    assert no_sleep == [2.0, 2.0, 4.0]  # 2*n, n restarting after the progress


def test_a_409_handled_by_a_re_send_resets_the_transient_run(fake_cli, no_sleep):
    sc = fake_cli.use(_cip_script(_s("S1"), _s("S1", "closing", carry="S2"),
                                  close=[_err(503), _err(503), CIP, _err(503), _err(503), OK]))
    rc, _, _ = fake_cli("sprint", "close", "S1")
    assert rc == 0 and len(sc.posts("/close")) == 6 and no_sleep == [2.0, 4.0, 2.0, 4.0]


def test_the_back_off_is_two_n_seconds_for_503s_and_for_empty_202_pairs(fake_cli, no_sleep):
    fake_cli.use(Script({GET1: [(200, _s("S1"))], CLOSE: [_err(503)]}))
    assert fake_cli("sprint", "close", "S1")[0] == 8 and no_sleep == [2.0, 4.0]
    no_sleep.clear()
    fake_cli.use(Script({GET1: [(200, _s("S1"))], CLOSE: [(202, {"complete": False, "carried": 0})]}))
    assert fake_cli("sprint", "close", "S1")[0] == 8 and no_sleep == [2.0, 4.0]


def test_a_progressing_202_between_two_empty_ones_resets_the_empty_count(fake_cli, no_sleep):
    sc = fake_cli.use(Script({GET1: [(200, _s("S1"))],
                              CLOSE: [(202, {"complete": False, "carried": 0}), (202, {"complete": False,
                                                                                      "carried": 1}),
                                      (202, {"complete": False, "carried": 0}),
                                      (200, {**_s("S1", "closed"), "carried": 0})]}))
    assert fake_cli("sprint", "close", "S1")[0] == 0 and len(sc.posts("/close")) == 4 and no_sleep == []


def _closing(carry="S2", **kw):
    return pl.sprint_view(_s("S1", "closing", carry=carry, **kw))


def test_resume_of_a_closing_sprint_that_reads_closed_fresh_is_already_closed_without_a_post():
    sc = Script({GET1: [(200, _s("S1", "closed", carry="S2"))]})
    r = pl.close_sprint(_client(sc), _closing())
    assert r["already_closed"] is True and r["sends"] == 0 and r["carry_over_to"] == "S2"
    assert r["resolved_by_read"] is False and not sc.posts("/close")


@pytest.mark.parametrize("state", ["active", "planned", "cancelled"])
def test_resume_of_a_closing_sprint_that_reads_another_state_fresh_is_an_error_without_a_post(state):
    sc = Script({GET1: [(200, _s("S1", state, carry="S2"))]})
    with pytest.raises(ValueError):
        pl.close_sprint(_client(sc), _closing())
    assert not sc.posts("/close")
    assert pl.resume_check(_client(Script({GET1: [(200, _s("S1", state))]})), _closing())["state"] == state


def test_resume_sends_the_recorded_target_not_the_one_passed():
    sc = Script({GET1: [(200, _s("S1", "closing", carry="S2"))], ("GET", "/sprints/S2"): [(200, _s("S2", "planned"))],
                 CLOSE: [OK]})
    r = pl.close_sprint(_client(sc), _closing(carry="S9"), "S3")
    assert [p["body"] for p in sc.posts("/close")] == [{"carry_over_to": "S2"}] and r["carry_over_to"] == "S2"
    # a null recorded target falls back to the one passed
    sc = Script({GET1: [(200, _s("S1", "closing", carry=None))], CLOSE: [OK]})
    pl.close_sprint(_client(sc), _closing(carry=None), "S3")
    assert [p["body"] for p in sc.posts("/close")] == [{"carry_over_to": "S3"}]


@pytest.mark.parametrize("state", ["active", "closing"])
def test_round_blocks_a_current_sprint_with_an_unknown_milestone_before_any_request(state):
    sc = Script({})
    steps, notes = [], []
    cur = pl.sprint_view(_s("S1", state, ms=None))
    planned = [pl.sprint_view(_s("S2", "planned", ms=None, start="2027-01-08"))]
    with pytest.raises(pl.Blocked) as ei:
        ro._round(_client(sc), cur, planned, datetime.date.fromisoformat(TODAY), False, steps, notes)
    assert ei.value.info["reason"] == "unknown_milestone" and ei.value.info["sprint"] == "S1"
    assert ei.value.info["milestone"] is None and ei.value.info["state"] == state
    assert sc.sent == [] and steps == []  # no progress read, no close, no start


def test_round_closing_branch_leaves_the_target_to_the_fresh_read():
    # discovery said closing toward S2; by the time of the close the server records S3 (another instance)
    sc = Script({GET1: [(200, _s("S1", "closing", carry="S3"))], ("GET", "/sprints/S3"): [(200, _s("S3", "planned"))],
                 CLOSE: [(200, {**_s("S1", "closed", carry="S3"), "carried": 1})],
                 ("GET", "/sprints"): [(200, [])]})
    steps = []
    ro._round(_client(sc), pl.sprint_view(_s("S1", "closing", carry="S2")), [], datetime.date.fromisoformat(TODAY),
              False, steps, [])
    assert [p["body"] for p in sc.posts("/close")] == [{"carry_over_to": "S3"}] and steps[0]["carry_over_to"] == "S3"
    sc = Script({GET1: [(200, _s("S1", "closing", carry=None))], CLOSE: [(200, {**_s("S1", "closed"), "carried": 0})],
                 ("GET", "/sprints"): [(200, [])]})  # a stale discovery target is never sent when the server has none
    ro._round(_client(sc), pl.sprint_view(_s("S1", "closing", carry="S2")), [], datetime.date.fromisoformat(TODAY),
              False, [], [])
    assert [p["body"] for p in sc.posts("/close")] == [None]


# ---------------------------------------------------------------- the error record after a completed step
def _after_close(start_answer):
    """A rollover whose close completed and whose start of S2 then fails as ``start_answer``."""
    START = ("POST", "/sprints/S2/start")
    return Script({("GET", "/sprints"): [(200, [_s("S1")]), (200, [_s("S2", "planned", start="2027-01-08")]),
                                         (200, [_s("S2", "planned", start="2027-01-08")])],
                   GET1: [(200, _s("S1"))], CLOSE: [(200, {**_s("S1", "closed"), "carried": 0})],
                   ("GET", "/sprints/S1/progress"): [(200, {"total": 0, "done": 0, "excluded": 0, "open": 0})],
                   ("GET", "/sprints/S2"): [(200, _s("S2", "planned", version=1))], START: start_answer})


@pytest.mark.parametrize("answer,rc,status", [
    ([_err(412, {"code": 412})], 4, 412),
    ([_err(503)], 6, 503),
    ([TimeoutError("read timed out")], 7, 0),
])
def test_an_error_after_a_completed_step_keeps_the_cli_exit_code_and_prints_one_object(fake_cli, answer, rc, status):
    fake_cli.use(_after_close(answer))
    got, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert len(out.splitlines()) == 1 and got == rc and d["interrupted"] is True
    assert d["steps"][0]["action"] == "close" and d["error"]["status"] == status


def test_a_waf_block_after_a_completed_step_is_exit_5(fake_cli):
    class Waf(Script):
        def __call__(self, req, timeout=None):
            if req.get_method() == "POST" and req.full_url.endswith("/sprints/S2/start"):
                self.sent.append({"method": "POST", "path": "/sprints/S2/start", "qs": "", "headers": {}, "body": None})
                raise urllib.error.HTTPError(req.full_url, 403, "x", {"Content-Type": "text/html"},
                                             io.BytesIO(b"<html>Attention Required! | Cloudflare</html>"))
            return super().__call__(req, timeout)
    fake_cli.use(Waf(_after_close([_err(500)]).routes))
    got, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert got == 5 and d["interrupted"] is True and d["error"]["code"] == "waf_block" and len(out.splitlines()) == 1


def test_error_record_maps_every_class_like_the_cli(fake_cli):
    auth = load_speckeeper("auth")
    cases = [(api.ApiError(412, None, "m"), 4), (api.ApiError(409, "x", "m"), 4), (api.ApiError(503, None, "m"), 6),
             (api.ApiError(403, "waf_block", "m", waf=True), 5), (api.ApiError(0, "maybe_applied", "m"), 7),
             (api.ApiError(500, "boom", "m"), 1), (cli._Usage("nope"), 2), (ValueError("v"), 1), (TypeError("t"), 1),
             (auth.AuthError("a"), 1)]
    for exc, code in cases:
        assert ro._error_record(exc)[1] == code, exc
    assert ro._error_record(cli._Usage("nope"))[0]["code"] == "usage"
    assert ro._error_record(api.ApiError(429, "rate", "m", retry_after="9"))[0]["retry_after"] == "9"


def test_a_usage_error_after_a_completed_step_is_one_interrupted_object_with_exit_2(fake_cli, monkeypatch):
    fake_cli.use(_after_close([_err(500)]))

    def boom(c, key, if_match=None):
        raise cli._Usage("speckeeper: nope")
    monkeypatch.setattr(pl, "start_sprint", boom)
    got, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    d = json.loads(out)["rollover"]
    assert len(out.splitlines()) == 1 and got == 2 and d["interrupted"] is True and d["error"]["code"] == "usage"
    assert d["steps"][0]["action"] == "close"


def test_a_dry_run_error_is_the_clis_own_error_not_an_interrupted_object(fake_cli, monkeypatch):
    sc = fake_cli.use(_autocreate(_s2()))  # open work, nothing planned: the dry run records create_sprint first

    def boom(*a, **k):
        raise api.ApiError(503, "unavailable", "down")
    monkeypatch.setattr(ro, "_close_step", boom)
    rc, out, _ = fake_cli("sprint", "rollover", "--dry-run", "--today", TODAY)
    j = json.loads(out)
    assert rc == 6 and "rollover" not in j and j["error"]["status"] == 503
    _no_writes(sc)


# ---------------------------------------------------------------------------------- cross_milestone options
def test_cross_milestone_offers_at_most_three_retargets_earliest_first_and_the_slip(fake_cli):
    other = [_s(f"S{n}", "planned", ms="M2", start=d) for n, d in
             ((9, "2027-01-20"), (6, "2027-01-17"), (8, "2027-01-19"), (5, "2027-01-16"), (7, "2027-01-18"))]
    sc = fake_cli.use(Script({("GET", "/sprints"): [(200, [_s("S1")]), (200, other)],
                              ("GET", "/sprints/S1/progress"): [(200, {"total": 3, "done": 0, "excluded": 0,
                                                                       "open": 3})]}))
    rc, out, _ = fake_cli("sprint", "rollover", "--today", TODAY)
    b = json.loads(out)["rollover"]["blocked"]
    assert rc == 8 and b["reason"] == "cross_milestone"
    assert b["options"] == [{"action": "retarget_planned_sprint", "sprint": k, "into_milestone": "M1"}
                            for k in ("S5", "S6", "S7")] + [{"action": "slip_due_date_and_create_sprint",
                                                            "milestone": "M1"}]
    _no_writes(sc)
