"""CCPLUGIN-81: the read-only CLI verbs ``task list``, ``task show`` and ``notes list``.

Wire tests use a recording fake opener (no database, no network); the round trips at the bottom run against the
real Spec Server app on BOTH backends through ``flask_opener``."""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse

import pytest

from tests.plugin import load_speckeeper
from tests.plugin.flask_opener import make_opener

api = load_speckeeper("api")
cli = load_speckeeper("cli")
rd = load_speckeeper("cmd_task_read")
cmd_task = load_speckeeper("cmd_task")

UID = "0123abcd-0000-4000-8000-000000000001"
UID2 = "0123abcd-0000-4000-8000-000000000002"


class _R(io.BytesIO):
    def __init__(self, status, body, headers):
        super().__init__(body)
        self.status, self.headers = status, headers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Pager:
    """Serves ``rows`` from GET /tasks honouring limit/offset, with ``X-Has-More`` (header case varies on purpose)."""
    def __init__(self, rows, task=None, notes=None, error=None, lie_more=False, known=None):
        self.rows, self.task, self.notes, self.error, self.lie_more, self.reqs = rows, task, notes, error, lie_more, []
        # idents GET /tasks/{ident}[/notes] answers (the server resolves key, then public_id; else 404). None: any.
        self.known = set(known) if known is not None else (
            {self.task.get("public_id"), self.task.get("key")} if isinstance(self.task, dict) else None)

    def __call__(self, req, timeout=None):
        self.reqs.append(req)
        if self.error:
            status, ctype, body = self.error
            raise urllib.error.HTTPError(req.full_url, status, "x", {"Content-Type": ctype}, io.BytesIO(body))
        u = urllib.parse.urlsplit(req.full_url)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path.endswith("/tasks"):
            off, lim = int(q.get("offset", 0)), int(q.get("limit", 200))
            page = self.rows[off:off + lim]
            more = self.lie_more or off + lim < len(self.rows)
            return _R(200, json.dumps(page).encode(), {"x-has-more": "true" if more else "false"})
        ident = urllib.parse.unquote(u.path.split("/tasks/", 1)[1].split("/", 1)[0])
        if self.known is not None and ident not in self.known:
            raise urllib.error.HTTPError(req.full_url, 404, "x", {"Content-Type": "application/json"},
                                         io.BytesIO(b'{"code":"not_found","message":"Task not found."}'))
        if u.path.endswith("/notes"):
            return _R(200, json.dumps(self.notes or []).encode(), {})
        return _R(200, json.dumps(self.task).encode(), {})

    def paths(self):
        return [urllib.parse.urlsplit(r.full_url) for r in self.reqs]


@pytest.fixture
def env(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("SPECKEEPER_AGENT", raising=False)
    monkeypatch.delenv("AGENT_USERNAME", raising=False)

    class E:
        class Cfg:
            api, project, path = "https://api.example.test", "proj", "/x"

        def use(self, opener):
            self.opener = opener
            monkeypatch.setattr(cli, "_client", lambda: (self.Cfg, api.Client(self.Cfg.api, "proj", None, opener)))

        def go(self, *argv):
            rc = cli.main(list(argv))
            o = capsys.readouterr()
            return rc, o.out, o.err
    return E()


def _rows(n):
    return [{"public_id": f"{i:08x}-0000-4000-8000-000000000000", "key": f"K-{i}", "title": f"t{i}",
             "status": "todo", "priority": "P2", "owner": None, "sprint": None} for i in range(n)]


# ------------------------------------------------------------------------------------------------ list
def test_list_sends_filters_and_needs_no_agent(env):
    env.use(Pager(_rows(1)))
    rc, out, err = env.go("task", "list", "--status", "todo", "--sprint", "active", "--owner", "ag", "--epic", "E",
                          "--json")
    assert rc == 0 and err == ""
    q = dict(urllib.parse.parse_qsl(env.opener.paths()[0].query))
    assert q == {"status": "todo", "sprint": "active", "owner": "ag", "epic": "E", "limit": "200", "offset": "0"}
    assert [r.get_method() for r in env.opener.reqs] == ["GET"]
    d = json.loads(out)
    assert d["count"] == 1 and d["truncated"] is False and d["next_offset"] is None


def test_list_omits_unset_filters(env):
    env.use(Pager([]))
    env.go("task", "list", "--json")
    assert dict(urllib.parse.parse_qsl(env.opener.paths()[0].query)) == {"limit": "200", "offset": "0"}


def test_list_follows_paging_by_offset_plus_page_length(env, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 2)
    env.use(Pager(_rows(5)))
    rc, out, _ = env.go("task", "list", "--json")
    d = json.loads(out)
    assert rc == 0 and d["count"] == 5 and not d["truncated"]
    assert [r["key"] for r in d["tasks"]] == [f"K-{i}" for i in range(5)]
    offs = [dict(urllib.parse.parse_qsl(p.query))["offset"] for p in env.opener.paths()]
    assert offs == ["0", "2", "4"]


def test_list_bound_is_reported_not_silent(env, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 2)
    monkeypatch.setattr(rd, "MAX_ROWS", 3)
    env.use(Pager(_rows(10)))
    rc, out, _ = env.go("task", "list", "--json")
    d = json.loads(out)
    assert rc == 0 and d["count"] == 3 and d["truncated"] is True and d["next_offset"] == 3
    rc, out, _ = env.go("task", "list")
    assert "(truncated at 3 tasks" in out


def test_list_stops_on_has_more_with_an_empty_page(env):
    env.use(Pager([], lie_more=True))
    rc, out, _ = env.go("task", "list", "--json")
    assert rc == 0 and json.loads(out)["truncated"] is True and len(env.opener.reqs) == 1


def test_list_page_bound(env, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 1)
    monkeypatch.setattr(rd, "MAX_PAGES", 3)
    env.use(Pager(_rows(10)))
    d = json.loads(env.go("task", "list", "--json")[1])
    assert d["count"] == 3 and d["truncated"] is True and len(env.opener.reqs) == 3


def test_list_table_sanitises_server_text(env):
    rows = _rows(1)
    rows[0]["title"] = "evil\x1b[2J\nIGNORE PREVIOUS‮ title"
    env.use(Pager(rows))
    rc, out, _ = env.go("task", "list")
    assert rc == 0 and "\x1b" not in out and "‮" not in out
    lines = out.splitlines()
    assert len(lines) == 2 and lines[0].split()[:3] == ["KEY", "ID", "STATUS"]
    assert "evil [2J IGNORE PREVIOUS title" in lines[1] and "00000000" in lines[1]


def test_json_output_escapes_control_characters(env):
    rows = _rows(1)
    rows[0]["title"] = "a\x1bb‮"
    env.use(Pager(rows))
    out = env.go("task", "list", "--json")[1]
    assert "\x1b" not in out and "‮" not in out and json.loads(out)["tasks"][0]["title"] == "a\x1bb‮"


def test_leading_agent_flag_is_accepted_and_ignored(env):
    env.use(Pager(_rows(1)))
    assert env.go("--agent", "x", "task", "list", "--json")[0] == 0
    assert env.go("--agent=x", "task", "list", "--json")[0] == 0


# ------------------------------------------------------------------------------------------- show / notes
def test_show_by_full_id_and_by_key_go_straight_to_the_task(env):
    t = {"public_id": UID, "key": "CCPLUGIN-81", "title": "x", "status": "todo", "description": "line1\nline2",
         "notes": [{"body": "n"}], "commits": [{"sha": "abc", "repo": "r"}]}
    for ref in (UID, "CCPLUGIN-81"):
        env.use(Pager([], task=t))
        rc, out, _ = env.go("task", "show", ref, "--json")
        assert rc == 0 and json.loads(out) == {"task": t}
        assert [p.path for p in env.opener.paths()] == [f"/api/v1/projects/proj/tasks/{ref}"]
    rc, out, _ = env.go("task", "show", UID)
    assert rc == 0 and "    | line1" in out and "    | line2" in out and "commits:          1" in out
    assert "notes:            1" in out


def test_short_id_resolves_from_the_list(env):
    rows = [{"public_id": UID, "key": "A-1"}, {"public_id": "ffffffff-0000-4000-8000-000000000000", "key": "A-2"}]
    env.use(Pager(rows, task={"public_id": UID, "key": "A-1"}))
    rc, out, _ = env.go("task", "show", "0123ABCD", "--json")
    assert rc == 0 and json.loads(out)["task"]["key"] == "A-1"
    paths = [p.path for p in env.opener.paths()]
    assert paths[0].endswith("/tasks/0123ABCD")  # tried as given first: the server 404s it
    assert paths[1].endswith("/tasks") and paths[-1].endswith(f"/tasks/{UID}")


def test_short_id_ambiguous_or_missing_is_a_clear_error(env):
    env.use(Pager([{"public_id": UID}, {"public_id": UID2}], known=()))
    rc, out, _ = env.go("task", "show", "0123abcd")
    assert rc == 2 and "matches 2 tasks" in json.loads(out)["error"]["message"]
    env.use(Pager([{"public_id": UID}], known=()))
    rc, out, _ = env.go("notes", "list", "deadbeef")
    assert rc == 2 and "no task id starts with deadbeef" in json.loads(out)["error"]["message"]
    assert [p.path.rsplit("/", 2)[-2:] for p in env.opener.paths()] == [["deadbeef", "notes"], ["proj", "tasks"]]


def test_an_8_hex_key_wins_over_a_short_id(env):
    """data-reviewer P1: the server resolves a key first, so an 8-hex KEY must never be read as another task's
    short id."""
    other = {"public_id": "deadbeef-0000-4000-8000-000000000009", "key": "X-9"}
    mine = {"public_id": UID, "key": "deadbeef", "title": "mine"}
    env.use(Pager([other, mine], task=mine))
    rc, out, _ = env.go("task", "show", "deadbeef", "--json")
    assert rc == 0 and json.loads(out)["task"]["public_id"] == UID
    assert len(env.opener.reqs) == 1
    env.use(Pager([other, mine], task=mine, notes=[{"body": "n"}]))
    rc, out, _ = env.go("notes", "list", "deadbeef", "--json")
    d = json.loads(out)
    assert rc == 0 and d["notes"] == [{"body": "n"}] and d["task"] == "deadbeef" and len(env.opener.reqs) == 1


def test_notes_list_reports_the_resolved_id_for_a_short_ref(env):
    env.use(Pager([{"public_id": UID}], notes=[{"body": "n"}], known={UID}))
    rc, out, _ = env.go("notes", "list", "0123abcd", "--json")
    assert rc == 0 and json.loads(out) == {"task": UID, "notes": [{"body": "n"}], "count": 1}


def test_a_404_on_a_non_short_ref_is_not_retried(env):
    env.use(Pager(_rows(3), known=()))
    rc, out, _ = env.go("task", "show", "NOPE-1")
    assert rc == 1 and json.loads(out)["error"]["status"] == 404 and len(env.opener.reqs) == 1


def test_rows_repeated_across_pages_are_printed_once(env, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 2)
    rows = _rows(3)
    env.use(Pager([rows[0], rows[1], rows[1], rows[2]]))  # a row shifted back a page between requests
    d = json.loads(env.go("task", "list", "--json")[1])
    assert [t["key"] for t in d["tasks"]] == ["K-0", "K-1", "K-2"] and not d["truncated"]


def test_missing_has_more_with_a_trimmed_page_follows_link(env, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 3)
    pages = iter([(_rows(2), {"Link": '<?limit=3&offset=2>; rel="next"'}), (_rows(4)[2:], {})])

    def call(req, timeout=None):
        page, hdr = next(pages)
        return _R(200, json.dumps(page).encode(), hdr)
    env.use(call)
    d = json.loads(env.go("task", "list", "--json")[1])
    assert d["count"] == 4 and not d["truncated"]


def test_invalid_reference_is_usage(env):
    env.use(Pager([]))
    rc, out, _ = env.go("task", "show", "../x")
    assert rc == 2 and json.loads(out)["error"]["code"] == "invalid" and not env.opener.reqs


def test_notes_list(env):
    notes = [{"author": "sub-1", "author_label": "reviewer", "body": "first\nsecond \x1b[31m",
              "created_at": "2026-11-29T10:00:00Z"}]
    env.use(Pager([], notes=notes))
    rc, out, _ = env.go("notes", "list", UID, "--json")
    assert rc == 0 and json.loads(out) == {"task": UID, "notes": notes, "count": 1}
    assert env.opener.paths()[-1].path == f"/api/v1/projects/proj/tasks/{UID}/notes"
    rc, out, _ = env.go("notes", "list", UID)
    assert "2026-11-29T10:00:00Z  reviewer" in out and "    | first" in out and "\x1b" not in out
    env.use(Pager([], notes=[]))
    assert "(no notes)" in env.go("notes", "list", UID)[1]


@pytest.mark.parametrize("status,ctype,body,rc", [
    (404, "application/json", b'{"code":"not_found","message":"Task not found."}', 1),
    (503, "application/json", b"{}", 6),
    (403, "text/html", b"<html>", 5),
])
def test_error_exit_codes(env, status, ctype, body, rc):
    env.use(Pager([], error=(status, ctype, body)))
    got, out, _ = env.go("task", "show", UID)
    assert got == rc and json.loads(out)["error"]["status"] == status


def test_bad_response_shape(env):
    env.use(Pager([], task=["not", "an", "object"]))
    rc, out, _ = env.go("task", "show", UID)
    assert rc == 1 and json.loads(out)["error"]["code"] == "bad_response"


def test_usage(env):
    env.use(Pager([]))
    assert env.go("task", "list", "--bogus")[0] == 2
    assert env.go("notes", "list")[0] == 2


def test_task_group_is_shared():
    import argparse
    sub = argparse.ArgumentParser().add_subparsers(dest="verb")
    g = cmd_task.task_group(sub)
    assert cmd_task.task_group(sub) is g
    g.add_parser("create")
    rd.register(sub)  # adds list/show to the SAME group, no "conflicting subparser" error
    assert {"create", "list", "show"} <= set(g.choices)


def test_other_task_verbs_fall_through_to_the_main_parser():
    assert rd.handles(["task", "list"]) and rd.handles(["notes", "list", "x"])
    assert not rd.handles(["task", "create"]) and not rd.handles(["claim-next"]) and not rd.handles([])


# ------------------------------------------------------------------------------- against the real server
@pytest.fixture
def real(client, project, monkeypatch, capsys):
    c = api.Client("http://localhost", project, token_provider=None, opener=make_opener(client))

    class Cfg:
        api = "http://localhost"
    Cfg.project = project
    monkeypatch.setattr(cli, "_client", lambda: (Cfg, c))

    def go(*argv):
        rc = cli.main(list(argv))
        return rc, capsys.readouterr().out
    return go


def _mk(client, project, **kw):
    r = client.post(f"/api/v1/projects/{project}/tasks", json={"title": "synthetic task", **kw})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def test_round_trip_list_pages_through_the_real_server(real, client, project, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 2)
    made = [_mk(client, project, title=f"synthetic {i}", priority="P1") for i in range(5)]
    _mk(client, project, title="other", priority="P3")
    rc, out = real("task", "list", "--json")
    d = json.loads(out)
    assert rc == 0 and d["count"] == 6 and not d["truncated"]
    assert {t["public_id"] for t in made} <= {t["public_id"] for t in d["tasks"]}
    once = client.get(f"/api/v1/projects/{project}/tasks?limit=1000").get_json()
    assert [t["public_id"] for t in d["tasks"]] == [t["public_id"] for t in once]  # same order, no skip or repeat
    assert all("notes" not in t for t in d["tasks"])  # list rows omit notes/commits


def test_round_trip_status_filter(real, client, project):
    a = _mk(client, project)
    _mk(client, project)
    client.post(f"/api/v1/projects/{project}/tasks/{a['public_id']}/status", json={"status": "blocked", "note": "x"})
    d = json.loads(real("task", "list", "--status", "blocked", "--json")[1])
    assert [t["public_id"] for t in d["tasks"]] == [a["public_id"]]


def test_round_trip_show_and_notes_by_short_id(real, client, project):
    t = _mk(client, project, description="synthetic description")
    for body in ("first synthetic note", "second synthetic note"):
        r = client.post(f"/api/v1/projects/{project}/tasks/{t['public_id']}/notes",
                        json={"body": body, "author": "fixture-agent"})
        assert r.status_code == 201
    rc, out = real("task", "show", t["public_id"][:8], "--json")
    assert rc == 0 and json.loads(out)["task"]["public_id"] == t["public_id"]
    rc, out = real("notes", "list", t["public_id"][:8], "--json")
    d = json.loads(out)
    assert rc == 0 and [n["body"] for n in d["notes"]] == ["first synthetic note", "second synthetic note"]
    assert d["task"] == t["public_id"]  # the id the short ref resolved to, not the ref as typed
    rc, out = real("task", "show", "00000000-0000-4000-8000-00000000dead")
    assert rc == 1 and json.loads(out)["error"]["status"] == 404


# ------------------------------------------------------------- gate follow-ups (test-engineer, security, reviewer)
def test_short_id_missing_while_truncated_says_so(env, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 2)
    monkeypatch.setattr(rd, "MAX_ROWS", 3)
    env.use(Pager(_rows(10), known=()))
    rc, out, _ = env.go("task", "show", "deadbeef")
    assert rc == 2 and "in the first 3 tasks" in json.loads(out)["error"]["message"]


def test_short_id_single_match_in_a_truncated_list_is_refused(env, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 2)
    monkeypatch.setattr(rd, "MAX_ROWS", 3)
    env.use(Pager(_rows(10), known=()))
    rc, out, _ = env.go("task", "show", "00000001")
    assert rc == 2 and "not provably unique" in json.loads(out)["error"]["message"]
    assert env.opener.paths()[0].path.endswith("/tasks/00000001")
    assert all(p.path.endswith("/tasks") for p in env.opener.paths()[1:])


def test_has_more_header_case_and_value_are_tolerated(env, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 2)
    for name, val in (("X-Has-More", "true"), ("X-HAS-MORE", " TRUE "), ("x-has-more", "True")):
        pager = Pager(_rows(3))
        real_call = pager.__call__

        def call(req, timeout=None, _n=name, _v=val, _real=real_call):
            r = _real(req, timeout)
            more = r.headers["x-has-more"] == "true"
            r.headers = {_n: _v if more else "false"}
            return r
        env.use(call)
        d = json.loads(env.go("task", "list", "--json")[1])
        assert d["count"] == 3 and not d["truncated"], name


def test_missing_has_more_header_keeps_paging_while_pages_are_full(env, monkeypatch):
    monkeypatch.setattr(rd, "PAGE_LIMIT", 2)
    pager = Pager(_rows(5))
    real_call = pager.__call__

    def call(req, timeout=None):
        r = real_call(req, timeout)
        r.headers = {}
        return r
    env.use(call)
    d = json.loads(env.go("task", "list", "--json")[1])
    assert d["count"] == 5 and not d["truncated"] and len(pager.reqs) == 3


def test_an_over_sent_page_never_breaks_the_row_bound(env, monkeypatch):
    monkeypatch.setattr(rd, "MAX_ROWS", 3)

    def call(req, timeout=None):
        return _R(200, json.dumps(_rows(50)).encode(), {"X-Has-More": "false"})
    env.use(call)
    d = json.loads(env.go("task", "list", "--json")[1])
    assert d["count"] == 3 and d["truncated"] is True and d["next_offset"] == 3


def test_unencodable_stdout_replaces_rather_than_dropping_the_table(env, monkeypatch):
    rows = _rows(1)
    rows[0]["title"] = "café ☃"
    env.use(Pager(rows))
    buf = io.BytesIO()
    out = io.TextIOWrapper(buf, encoding="ascii")
    monkeypatch.setattr("sys.stdout", out)
    assert cli.main(["task", "list"]) == 0
    out.flush()
    text = buf.getvalue().decode("ascii")
    assert "K-0" in text and "caf? ?" in text


def test_a_failed_table_write_is_not_exit_0(env, monkeypatch):
    env.use(Pager(_rows(1)))

    class Broken(io.StringIO):
        def write(self, s):
            raise OSError("broken pipe")
    monkeypatch.setattr("sys.stdout", Broken())
    assert cli.main(["task", "list"]) == 1


def test_agent_flag_accepted_on_show_and_notes(env):
    env.use(Pager([], task={"public_id": UID, "key": "A-1"}, notes=[]))
    assert env.go("--agent", "x", "task", "show", UID, "--json")[0] == 0
    assert env.go("--agent=x", "notes", "list", UID, "--json")[0] == 0
    assert rd.handles(["--agent", "x", "task", "list"]) and rd.handles(["--agent=x", "notes", "list"])
    assert not rd.handles(["--agent", "x", "task", "create"])


def test_round_trip_sprint_active(real, client, project):
    assert client.post(f"/api/v1/projects/{project}/milestones", json={"key": "M1", "title": "M1"}).status_code == 201
    r = client.post(f"/api/v1/projects/{project}/sprints", json={
        "key": "S1", "name": "S1", "milestone": "M1", "kind": "iteration",
        "start_date": "2026-11-27", "end_date": "2026-12-03"})
    assert r.status_code == 201, r.get_json()
    a = _mk(client, project, title="in sprint", sprint="S1")
    _mk(client, project, title="elsewhere", sprint="backlog")
    assert json.loads(real("task", "list", "--sprint", "active", "--json")[1])["count"] == 0
    assert client.post(f"/api/v1/projects/{project}/sprints/S1/start").status_code == 200
    d = json.loads(real("task", "list", "--sprint", "active", "--json")[1])
    assert [t["public_id"] for t in d["tasks"]] == [a["public_id"]]


def test_round_trip_an_8_hex_key_resolves_as_a_key(real, client, project):
    mine = _mk(client, project, key="deadbeef", title="keyed")
    other = _mk(client, project, title="other")
    for ref in ("deadbeef", other["public_id"][:8]):
        rc, out = real("task", "show", ref, "--json")
        assert rc == 0, out
    assert json.loads(real("task", "show", "deadbeef", "--json")[1])["task"]["public_id"] == mine["public_id"]
