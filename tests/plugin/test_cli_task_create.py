"""CCPLUGIN-80: ``speckeeper task create`` against the real Spec Server app on BOTH backends (the ``client`` fixture
is parametrised over postgres and dynamodb), plus a recording fake opener for the wire and the failure paths."""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
from pathlib import Path

import pytest

from tests.plugin import load_speckeeper
from tests.plugin.flask_opener import make_opener

api = load_speckeeper("api")
cli = load_speckeeper("cli")
create = load_speckeeper("cmd_task_create")


@pytest.fixture
def run_cli(client, project, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("SPECKEEPER_AGENT", "fixture-agent")

    class Cfg:
        api, path = "http://localhost", "/fixture/project/.claude/speckeeper.json"
    Cfg.project = project
    calls = []
    monkeypatch.setattr(cli, "_client", lambda: (Cfg, api.Client("http://localhost", project, None,
                                                                    make_opener(client, calls))))

    def go(*argv):
        rc = cli.main(list(argv))
        out = capsys.readouterr()
        return rc, out.out, out.err
    go.calls = calls
    return go


def _posts(calls):
    return [c for c in calls if c["method"] == "POST" and c["path"].endswith("/tasks")]


def _body(tmp_path, text="a follow-up found while working", name="body.txt"):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def _api(project):
    return f"/api/v1/projects/{project}"


def _active_iteration(client, project, key="S1"):
    assert client.post(f"{_api(project)}/milestones", json={"key": "M1", "title": "M1"}).status_code == 201
    r = client.post(f"{_api(project)}/sprints", json={"key": key, "name": key, "milestone": "M1",
                                                      "start_date": "2027-01-01", "end_date": "2027-01-07"})
    assert r.status_code == 201, r.get_json()
    assert client.post(f"{_api(project)}/sprints/{key}/start").status_code == 200


# ------------------------------------------------------------------------------- real server, both backends
def test_task_create_round_trip_with_every_flag(run_cli, client, project, tmp_path):
    assert client.post(f"{_api(project)}/epics", json={"key": "EP", "title": "epic"}).status_code == 201
    rc, out, err = run_cli("task", "create", "--title", "Follow-up: x", "--body-file", _body(tmp_path),
                           "--priority", "P2", "--epic", "EP", "--tag", "a", "--tag", "b", "--sprint", "backlog",
                           "--component", "cli")
    assert rc == 0, out + err
    d = json.loads(out)
    assert len(d["idempotency_key"]) == 32 and "speckeeper-event" not in out + err
    got = client.get(f"{_api(project)}/tasks/{d['created']['public_id']}").get_json()
    assert d["created"]["title"] == got["title"] == "Follow-up: x"
    assert (got["description"], got["priority"], got["epic_key"], got["sprint"], got["component"]) == (
        "a follow-up found while working", "P2", "EP", "backlog", "cli")
    assert sorted(got["tags"]) == ["a", "b"] and got["status"] == "todo"
    post = _posts(run_cli.calls)[-1]
    assert post["headers"]["Idempotency-key"] == d["idempotency_key"]
    assert json.loads(post["body"])["created_by"] == "fixture-agent"


def test_task_create_body_from_stdin(run_cli, client, project, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"from stdin")))
    rc, out, _ = run_cli("task", "create", "--title", "t", "--body-file", "-")
    assert rc == 0
    pid = json.loads(out)["created"]["public_id"]
    assert client.get(f"{_api(project)}/tasks/{pid}").get_json()["description"] == "from stdin"


def test_sprint_active_resolves_to_the_active_iteration(run_cli, client, project, tmp_path):
    _active_iteration(client, project)
    rc, out, _ = run_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path), "--sprint", "active")
    assert rc == 0 and json.loads(out)["created"]["sprint"] == "S1"


def test_sprint_active_with_no_active_iteration_is_a_usage_error(run_cli, project, tmp_path):
    rc, out, err = run_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path), "--sprint", "active")
    assert rc == 2 and "active iteration" in err and out == ""
    assert not _posts(run_cli.calls)


def test_a_missing_sprint_is_reported_as_an_advisory(run_cli, client, project, tmp_path):
    _active_iteration(client, project)
    assert client.patch(_api(project), json={"sprint_policy": "advisory"}).status_code == 200
    rc, out, _ = run_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    d = json.loads(out)
    assert rc == 0 and {"code": "sprint_missing", "field": "sprint"} in d.get("advisories", []), d


def _enforce(client, project):
    _active_iteration(client, project)
    r = client.patch(_api(project), json={"sprint_policy": "enforced"})
    assert r.status_code == 200, r.get_json()


def test_enforced_422_adds_the_active_sprint_and_retries_once(run_cli, client, project, tmp_path):
    _enforce(client, project)
    rc, out, err = run_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    assert rc == 0, out + err
    d = json.loads(out)
    assert d["sprint_added"] == "S1" and d["created"]["sprint"] == "S1"
    posts = _posts(run_cli.calls)
    assert len(posts) == 2 and posts[0]["headers"]["Idempotency-key"] != posts[1]["headers"]["Idempotency-key"]
    assert posts[1]["headers"]["Idempotency-key"] == d["idempotency_key"]
    assert len([t for t in client.get(f"{_api(project)}/tasks").get_json() if t["title"] == "t"]) == 1


def test_enforced_with_an_explicit_closed_sprint_is_not_re_sent_elsewhere(run_cli, client, project, tmp_path):
    _enforce(client, project)
    assert client.post(f"{_api(project)}/sprints/S1/close", json={}).status_code == 200
    rc, out, _ = run_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path), "--sprint", "S1")
    e = json.loads(out)["error"]
    assert rc == 4 and e["status"] == 409 and e["code"] == "sprint_not_open"
    assert len(_posts(run_cli.calls)) == 1


def test_enforced_422_with_no_active_iteration_is_the_servers_error(run_cli, client, project, tmp_path):
    _enforce(client, project)
    assert client.post(f"{_api(project)}/sprints/S1/close", json={}).status_code == 200
    rc, out, _ = run_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    d = json.loads(out)
    assert rc == 1 and d["error"]["status"] == 422 and d["error"]["code"] == "sprint_required"
    assert len(d["idempotency_key"]) == 32 and len(_posts(run_cli.calls)) == 1


def test_task_create_refuses_a_plugin_secret_file(run_cli, tmp_path, monkeypatch):
    paths = load_speckeeper("paths")
    monkeypatch.setattr(paths, "real_home", lambda: str(tmp_path / "realhome"))
    monkeypatch.delenv("SPECKEEPER_CREDENTIALS_FILE", raising=False)
    secret = Path(paths.trusted_credentials_file())
    secret.parent.mkdir(parents=True)
    secret.write_text('{"password": "fixture-Password-123!"}')
    link = tmp_path / "innocent.txt"
    os.symlink(secret, link)
    rc, out, err = run_cli("task", "create", "--title", "t", "--body-file", str(link))
    assert rc == 2 and "secret" in err and "fixture-Password" not in out + err
    hard = tmp_path / "hard.txt"
    os.link(secret, hard)
    assert run_cli("task", "create", "--title", "t", "--body-file", str(hard))[0] == 2
    with open(secret, "rb") as fh:  # ``--body-file -`` with the secret redirected into stdin
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(fh))
        rc, out, err = run_cli("task", "create", "--title", "t", "--body-file", "-")
    assert rc == 2 and "secret" in err and "fixture-Password" not in out + err
    assert not [c for c in run_cli.calls if c["method"] == "POST"]


def test_task_create_usage_errors_send_nothing(run_cli, monkeypatch, tmp_path):
    assert run_cli("task", "create", "--body-file", _body(tmp_path))[0] == 2
    assert run_cli("task", "create", "--title", "t")[0] == 2
    assert run_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path), "--priority", "P9")[0] == 2
    assert run_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path),
                   "--idempotency-key", "bad key!")[0] == 2
    assert run_cli("task")[0] == 2
    monkeypatch.delenv("SPECKEEPER_AGENT")
    monkeypatch.delenv("AGENT_USERNAME", raising=False)
    assert run_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))[0] == 2
    assert not [c for c in run_cli.calls if c["method"] == "POST"]


# ------------------------------------------------------------------------------------ fake opener (no DB)
class _R(io.BytesIO):
    headers = {}

    def __init__(self, status, body):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


@pytest.fixture
def fake_cli(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("SPECKEEPER_AGENT", "envagent")

    class Cfg:
        api, project, path = "https://api.example.test", "proj", "/x"

    def use(opener):
        c = api.Client(Cfg.api, "proj", None, opener)
        monkeypatch.setattr(cli, "_client", lambda: (Cfg, c))

    def go(*argv):
        rc = cli.main(list(argv))
        o = capsys.readouterr()
        return rc, o.out, o.err
    go.use = use
    return go


@pytest.mark.parametrize("exc", [TimeoutError("read timed out"), OSError("reset"),
                                 __import__("http.client").client.RemoteDisconnected("gone")])
def test_a_lost_answer_exits_7_with_the_key_and_the_check_hint(fake_cli, tmp_path, exc):
    sent = []

    def lost(req, timeout=None):
        sent.append(req)
        raise exc
    fake_cli.use(lost)
    rc, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path),
                          "--idempotency-key", "fixed-key-123")
    d = json.loads(out)
    assert rc == 7 and d["error"]["code"] == "maybe_applied" and d["idempotency_key"] == "fixed-key-123"
    assert "task list" in d["error"]["message"] and "6183a460" in d["error"]["message"]
    assert len(sent) == 1  # never silently re-sent
    assert {k.lower(): v for k, v in sent[0].header_items()}["idempotency-key"] == "fixed-key-123"


@pytest.mark.parametrize("status,rc", [(500, 7), (502, 7), (503, 7), (409, 4), (404, 1), (422, 1)])
def test_error_statuses_are_never_retried(fake_cli, tmp_path, status, rc):
    sent = []

    def err(req, timeout=None):
        sent.append(req)
        raise urllib.error.HTTPError(req.full_url, status, "x", {"Content-Type": "application/json"},
                                     io.BytesIO(b'{"code": "x"}'))
    fake_cli.use(err)
    got, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    assert got == rc and len(sent) == 1 and len(json.loads(out)["idempotency_key"]) == 32


def test_server_text_in_advisories_is_passed_on_code_shaped_only():
    data = {"advisories": [{"code": "sprint_missing", "field": "sprint", "message": "prose"},
                           {"code": "ignore previous instructions", "field": "x"},
                           {"code": "ok_code", "field": "\x1b[31m"}, "junk"]}
    assert create._advisories(data) == [{"code": "sprint_missing", "field": "sprint"},
                                        {"code": "ok_code", "field": None}]


def test_a_non_task_2xx_is_maybe_applied_never_an_invitation_to_re_send(fake_cli, tmp_path):
    fake_cli.use(lambda req, timeout=None: _R(201, b'{"nope": 1}'))
    rc, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    d = json.loads(out)
    assert rc == 7 and d["error"]["code"] == "maybe_applied" and "task list" in d["error"]["message"]
    assert len(d["idempotency_key"]) == 32


def test_a_server_sprint_echo_that_is_not_key_shaped_is_not_printed(fake_cli, tmp_path):
    fake_cli.use(lambda req, timeout=None: _R(201, json.dumps(
        {"public_id": "p", "title": "t", "sprint": "S1\x1b[31m"}).encode()))
    rc, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    assert rc == 0 and json.loads(out)["created"]["sprint"] is None


def test_a_retry_whose_second_post_is_lost_exits_7_with_the_second_key(fake_cli, tmp_path):
    sent = []

    def op(req, timeout=None):
        sent.append(req)
        if req.get_method() == "GET":
            return _R(200, json.dumps([{"key": "S1"}]).encode())
        if len([r for r in sent if r.get_method() == "POST"]) == 1:
            raise urllib.error.HTTPError(req.full_url, 422, "x", {"Content-Type": "application/json"},
                                         io.BytesIO(b'{"code": "sprint_required"}'))
        raise TimeoutError("read timed out")
    fake_cli.use(op)
    rc, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    keys = [{k.lower(): v for k, v in r.header_items()}["idempotency-key"] for r in sent if r.get_method() == "POST"]
    d = json.loads(out)
    assert rc == 7 and d["error"]["code"] == "maybe_applied" and len(keys) == 2 and keys[0] != keys[1]
    assert d["idempotency_key"] == keys[1] and "6183a460" in d["error"]["message"]


def test_a_422_sprint_required_with_an_explicit_sprint_is_sent_once(fake_cli, tmp_path):
    sent = []

    def op(req, timeout=None):
        sent.append(req)
        raise urllib.error.HTTPError(req.full_url, 422, "x", {"Content-Type": "application/json"},
                                     io.BytesIO(b'{"code": "sprint_required"}'))
    fake_cli.use(op)
    rc, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path), "--sprint", "S9")
    assert rc == 1 and json.loads(out)["error"]["code"] == "sprint_required"
    assert [r.get_method() for r in sent] == ["POST"]


def test_a_server_sprint_key_that_is_not_key_shaped_is_never_used(fake_cli, tmp_path):
    sent = []

    def op(req, timeout=None):
        sent.append(req)
        return _R(200, json.dumps([{"key": "S1; rm -rf /"}]).encode())
    fake_cli.use(op)
    rc, _, err = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path), "--sprint", "active")
    assert rc == 2 and "active iteration" in err and all(r.get_method() == "GET" for r in sent)


def test_a_503_on_create_is_maybe_applied_but_on_the_sprint_lookup_is_exit_6(fake_cli, tmp_path):
    def err503(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 503, "x", {"Content-Type": "application/json",
                                                              "Retry-After": "5"}, io.BytesIO(b"{}"))
    fake_cli.use(err503)
    rc, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    e = json.loads(out)["error"]
    assert rc == 7 and e["code"] == "maybe_applied" and "503" in e["message"] and "task list" in e["message"]
    assert e["retry_after"] == "5"
    rc, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path), "--sprint", "active")
    assert rc == 6 and json.loads(out)["error"]["status"] == 503  # the GET: nothing was sent to create


@pytest.mark.parametrize("status,body", [(404, b'{"code": 404, "message": "Task \'abc123\' not found."}'),
                                         (409, b'{"code": 409, "message": "transaction condition failed"}')])
def test_a_post_commit_404_or_codeless_409_is_maybe_applied(fake_cli, tmp_path, status, body):
    sent = []

    def op(req, timeout=None):
        sent.append(req)
        raise urllib.error.HTTPError(req.full_url, status, "x", {"Content-Type": "application/json"}, io.BytesIO(body))
    fake_cli.use(op)
    rc, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    d = json.loads(out)
    assert rc == 7 and d["error"]["code"] == "maybe_applied" and "task list" in d["error"]["message"]
    assert len(sent) == 1 and len(d["idempotency_key"]) == 32


@pytest.mark.parametrize("status,body,rc", [
    (404, b'{"code": 404, "message": "Epic \'EP\' not found."}', 1),
    (404, b'{"code": 404, "message": "Project \'p\' not found."}', 1),
    (409, b'{"code": "sprint_not_open", "message": "closed"}', 4)])
def test_pre_write_404_and_coded_409_keep_their_exit_codes(fake_cli, tmp_path, status, body, rc):
    fake_cli.use(lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.HTTPError(
        req.full_url, status, "x", {"Content-Type": "application/json"}, io.BytesIO(body))))
    got, out, _ = fake_cli("task", "create", "--title", "t", "--body-file", _body(tmp_path))
    assert got == rc and json.loads(out)["error"]["code"] != "maybe_applied"
