"""CCPLUGIN-7 test-engineer gate: exact wire bodies, exit codes, WAF matrix, auth/origin/redirect rules, text input
and agent resolution for the plugin CLI + client. A recording fake opener: no database, no network."""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.error

import pytest

from tests.plugin import load_speckeeper

api = load_speckeeper("api")
cli = load_speckeeper("cli")
binding = load_speckeeper("binding")
auth = load_speckeeper("auth")
TID = "00000000-0000-4000-8000-0000000000e1"


class _R(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(body)
        self.status, self.headers = status, {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Fake:
    """Records requests; answers with ``reply`` (status, dict) or raises an HTTPError built from ``error``."""
    def __init__(self, reply=(200, None), error=None):
        self.reqs, self.reply, self.error = [], reply, error

    def __call__(self, req, timeout=None):
        self.reqs.append(req)
        if self.error:
            status, ctype, body, extra = self.error
            hdr = {"Content-Type": ctype, **extra}
            raise urllib.error.HTTPError(req.full_url, status, "x", hdr, io.BytesIO(body))
        status, d = self.reply
        d = {"public_id": TID, "status": "todo", **(d or {})} if status != 204 else None
        return _R(status, json.dumps(d).encode() if d is not None else b"")

    @property
    def last(self):
        r = self.reqs[-1]
        return r.get_method(), r.full_url, {k.lower(): v for k, v in r.header_items()}, \
            (json.loads(r.data) if r.data else None)


def client(fake, tokens=None, base="https://api.example.test"):
    return api.Client(base, "proj", tokens, fake)


# ------------------------------------------------------------------------------------- exact bodies
def test_claim_next_body_and_route():
    f = Fake()
    client(f).claim_next("ag", epic="E", priority_max="P1", lease_ttl=90)
    m, url, _, b = f.last
    assert (m, url) == ("POST", "https://api.example.test/api/v1/projects/proj/tasks/claim-next")
    assert b == {"agent": "ag", "epic": "E", "priority_max": "P1", "lease_ttl": 90}
    client(f).claim_next("ag")
    assert f.last[3] == {"agent": "ag"}


def test_claim_next_204_is_none():
    assert client(Fake((204, None))).claim_next("ag") is None


def test_renew_body():
    f = Fake()
    client(f).renew(TID, "ag", lease_ttl=30)
    assert f.last[0] == "POST" and f.last[1].endswith(f"/tasks/{TID}/renew") and f.last[3] == {"agent": "ag", "lease_ttl": 30}
    client(f).renew(TID, "ag")
    assert f.last[3] == {"agent": "ag"}


def test_complete_body_and_if_match():
    f = Fake()
    client(f).complete(TID, "ag", "abc1234", "tests", "proof", "repo", '"v3"')
    m, url, h, b = f.last
    assert m == "POST" and url.endswith(f"/tasks/{TID}/complete")
    assert b == {"agent": "ag", "commit_sha": "abc1234", "test_summary": "tests", "proof_cmd": "proof", "repo": "repo"}
    assert h["if-match"] == '"v3"'
    client(f).complete(TID, "ag", "abc1234")
    assert client(f).complete(TID, "ag") and f.last[3] == {"agent": "ag"} and "if-match" not in f.last[2]


def test_release_body_and_if_match():
    f = Fake()
    client(f).release(TID, "ag")
    assert f.last[1].endswith(f"/tasks/{TID}/release") and f.last[3] == {"reset_to": "todo", "agent": "ag"}
    assert "if-match" not in f.last[2]
    client(f).release(TID, "ag", "blocked", '"v2"')
    assert f.last[3] == {"reset_to": "blocked", "agent": "ag"} and f.last[2]["if-match"] == '"v2"'


def test_status_note_reserve_get_bodies():
    f = Fake()
    client(f).set_status(TID, "blocked", "ag", "why")
    assert f.last[1].endswith(f"/tasks/{TID}/status") and f.last[3] == {"status": "blocked", "note": "why", "agent": "ag"}
    client(f).note(TID, "prose", "ag")
    assert f.last[1].endswith(f"/tasks/{TID}/notes") and f.last[3] == {"body": "prose", "author": "ag"}
    client(f).reserve("migration", "ag")
    assert f.last[1].endswith("/projects/proj/reservations") and f.last[3] == {"namespace": "migration", "reserved_by": "ag"}
    client(f).get_task(TID)
    assert f.last[0] == "GET" and f.last[3] is None and f.last[1].endswith(f"/tasks/{TID}")
    assert f.last[2]["user-agent"] == api.USER_AGENT and f.last[2]["accept"] == "application/json"
    assert "content-type" not in f.last[2]


def test_post_has_json_content_type():
    f = Fake()
    client(f).note(TID, "x", "ag")
    assert f.last[2]["content-type"] == "application/json"


@pytest.mark.parametrize("ok", ["a", "a.b-c_d", "x" * 128, TID])
def test_ref_accepts(ok):
    assert client(Fake()).get_task(ok)


@pytest.mark.parametrize("bad", ["", "x" * 129, "-a", ".a", "a\n", "a/b", "a%2fb", "a b", "é", "a?b", "a#b"])
def test_ref_rejects(bad):
    f = Fake()
    with pytest.raises(ValueError):
        client(f).get_task(bad)
    assert not f.reqs


def test_project_slug_validated():
    with pytest.raises(ValueError):
        api.Client("https://api.example.test", "bad slug", None, Fake())


# --------------------------------------------------------------------------------------- WAF shape
@pytest.mark.parametrize("status,ctype,body,exp", [
    (403, "text/html", b"{}", True),
    (403, "TEXT/HTML; charset=utf-8", b"{}", True),
    # a JSON 403 is the server's own answer, never a WAF block (security gate, CCPLUGIN-7)
    (403, "application/json", b"<html><body>x", False),
    (403, "application/json", b"<HTML>", False),
    (403, "application/json", b"Cloudflare Ray ID", False),
    (403, "", b"<html><body>x", True),
    (403, "", b"Cloudflare Ray ID", True),
    (403, "application/json", b'{"code":"forbidden"}', False),
    (403, None, b"plain", False),
    (403, "", b"x" * 2048 + b"cloudflare", False),
    (403, "", b"x" * 2038 + b"cloudflare", True),
    (401, "text/html", b"<html>cloudflare", False),
    (404, "text/html", b"<html>cloudflare", False),
    (500, "text/html", b"<html>cloudflare", False),
])
def test_looks_like_waf(status, ctype, body, exp):  # noqa: ids are long; fine
    assert api.looks_like_waf(status, ctype, body) is exp


def test_waf_error_shape():
    f = Fake(error=(403, "text/html", b"<html>cloudflare</html>", {}))
    with pytest.raises(api.ApiError) as e:
        client(f).note(TID, "x", "ag")
    assert (e.value.status, e.value.code, e.value.waf, e.value.message) == (403, "waf_block", True, api.WAF_HINT)


def test_json_error_fields_and_retry_after():
    f = Fake(error=(503, "application/json", b'{"code":"busy","message":"  try  \\n later "}', {"Retry-After": "17"}))
    with pytest.raises(api.ApiError) as e:
        client(f).note(TID, "x", "ag")
    assert (e.value.status, e.value.code, e.value.message, e.value.retry_after, e.value.waf) == \
        (503, "busy", "try later", "17", False)
    f = Fake(error=(500, "text/plain", b"not json", {}))
    with pytest.raises(api.ApiError) as e:
        client(f).get_task(TID)  # a read: an ordinary error
    assert (e.value.code, e.value.message, e.value.retry_after) == (None, "request failed", None)
    with pytest.raises(api.ApiError) as e:
        client(f).note(TID, "x", "ag")  # a write: it may have landed (reliability gate)
    assert e.value.status == 500 and e.value.code == "maybe_applied"


def test_network_error_is_status_0():
    def opener(req, timeout=None):
        raise urllib.error.URLError("boom secret-host")
    with pytest.raises(api.ApiError) as e:
        client(opener).get_task(TID)
    assert e.value.status == 0 and e.value.code == "network" and "secret-host" not in str(e.value)


# ----------------------------------------------------------------------------------------- auth
class Tok:
    def __init__(self):
        self.n, self.inv = 0, 0

    def token(self):
        self.n += 1
        return f"tok{self.n}"

    def invalidate(self):
        self.inv += 1


def test_token_sent_as_bearer_and_absent_without_provider():
    f = Fake()
    client(f, Tok()).get_task(TID)
    assert f.last[2]["authorization"] == "Bearer tok1"
    client(f, None).get_task(TID)
    assert "authorization" not in f.last[2]


def test_persistent_401_re_mints_exactly_once():
    f = Fake(error=(401, "application/json", b'{"code":"unauthorized"}', {}))
    t = Tok()
    with pytest.raises(api.ApiError) as e:
        client(f, t).get_task(TID)
    assert e.value.status == 401 and len(f.reqs) == 2 and t.inv == 1 and t.n == 2
    assert f.reqs[1].get_header("Authorization") == "Bearer tok2"


def test_401_without_a_token_provider_is_not_retried():
    f = Fake(error=(401, "application/json", b"{}", {}))
    with pytest.raises(api.ApiError) as e:
        client(f).get_task(TID)
    assert e.value.status == 401 and len(f.reqs) == 1


def test_other_errors_are_not_retried():
    for status in (403, 409, 412, 503):
        f = Fake(error=(status, "application/json", b"{}", {}))
        t = Tok()
        with pytest.raises(api.ApiError):
            client(f, t).get_task(TID)
        assert len(f.reqs) == 1 and t.inv == 0


@pytest.mark.parametrize("origin", [None, "https://other.example.test"])
def test_token_is_never_sent_outside_the_approved_origin(origin):
    f, t = Fake(), Tok()
    c = client(f, t)
    c.origin = origin
    with pytest.raises(api.ApiError) as e:
        c.get_task(TID)
    assert e.value.code == "origin" and not f.reqs and t.n == 0


def test_origin_check_ignores_the_query_string():
    f, t = Fake(), Tok()
    client(f, t).request("GET", "/tasks", query={"u": "https://evil.example.test/x"})
    assert f.reqs and t.n == 1


def test_the_default_opener_never_follows_a_redirect():
    h = api._NoRedirect()
    assert h.redirect_request(None, None, 307, "x", {}, "http://evil.example.test/") is None
    assert api._OPENER.handlers and any(isinstance(x, api._NoRedirect) for x in api._OPENER.handlers)


# ------------------------------------------------------------------------------------- the CLI
@pytest.fixture
def env(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("SPECKEEPER_AGENT", raising=False)
    monkeypatch.delenv("AGENT_USERNAME", raising=False)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", "00000000-0000-4000-8000-00000000a002")

    class E:
        fake = Fake()
        tmp = tmp_path

        class Cfg:
            api, project, path = "https://api.example.test", "proj", "/x"

        def use(self, fake):
            self.fake = fake
            monkeypatch.setattr(cli, "_client", lambda: (self.Cfg, client(fake)))

        def go(self, *argv):
            rc = cli.main(list(argv))
            o = capsys.readouterr()
            return rc, o.out, o.err

        def pending(self):
            d = tmp_path / "data" / "pending"
            return [json.loads(p.read_text()) for p in sorted(d.glob("*.json"))] if d.is_dir() else []

        def text(self, s, name="t.txt"):
            p = tmp_path / name
            p.write_bytes(s if isinstance(s, bytes) else s.encode())
            return str(p)
    e = E()
    e.use(Fake())
    monkeypatch.setenv("SPECKEEPER_AGENT", "envagent")
    return e


def test_exit_code_table():
    assert cli.EXIT == {"ok": 0, "error": 1, "usage": 2, "empty": 3, "conflict": 4, "waf": 5, "unavailable": 6,
                        "check": 7}


@pytest.mark.parametrize("status,ctype,body,rc", [
    (409, "application/json", b'{"code":"lease_not_held"}', 4),
    (412, "application/json", b"{}", 4),
    (503, "application/json", b"{}", 6),
    (403, "text/html", b"<html>", 5),
    (403, "application/json", b"{}", 1),
    (404, "application/json", b"{}", 1),
    (500, "application/json", b"{}", 7),  # a write that got a 5xx may have landed
    (401, "application/json", b"{}", 1),
])
def test_error_exit_codes(env, status, ctype, body, rc):
    env.use(Fake(error=(status, ctype, body, {"Retry-After": "9"})))
    got, out, _ = env.go("release", TID)
    assert got == rc
    e = json.loads(out)["error"]
    assert e["status"] == status and e["retry_after"] == (None if status == 403 and rc == 5 else "9")
    assert not env.pending()


def test_network_failure_exits_1_only_when_nothing_was_sent(env):
    def lost(req, timeout=None):
        raise OSError("x")  # sent, answer lost: it may have been applied
    env.use(lost)
    assert env.go("note", TID, "--body-file", env.text("x"))[0] == 7

    def refused(req, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))
    env.use(refused)
    assert env.go("note", TID, "--body-file", env.text("x"))[0] == 1


def test_auth_error_exit_1_and_no_secret(env, monkeypatch):
    class Boom:
        def token(self):
            raise auth.AuthError("no password configured")
    monkeypatch.setattr(cli, "_client", lambda: (env.Cfg, client(Fake(), Boom())))
    rc, out, _ = env.go("claim-next")
    assert rc == 1 and json.loads(out)["error"] == {"status": None, "code": "auth", "message": "no password configured",
                                                    "retry_after": None}


def test_usage_errors_exit_2(env):
    assert env.go("nosuchverb")[0] == 2
    assert env.go("complete", TID)[0] == 2  # --commit required


def test_ok_exit_0_and_empty_exit_3(env):
    assert env.go("renew", TID)[0] == 0
    env.use(Fake((204, None)))
    rc, out, err = env.go("claim-next")
    d = json.loads(out)
    assert rc == 3 and d["claimed"] is None and len(d["idempotency_key"]) == 32 and not env.pending()
    assert "speckeeper-event" not in out + err


# ------------------------------------------------------------------------- the verbs' wire via CLI
def test_cli_claim_flags_and_agent(env):
    rc, out, err = env.go("claim-next", "--epic", "E", "--priority-max", "P2", "--lease-ttl", "55")
    assert rc == 0
    assert env.fake.last[3] == {"agent": "envagent", "epic": "E", "priority_max": "P2", "lease_ttl": 55}


def test_cli_complete_wire(env):
    rc, out, _ = env.go("complete", TID, "--commit", "abc1234", "--tests-file", env.text("T", "a"),
                        "--proof-file", env.text("P", "b"), "--repo", "r", "--if-match", '"v7"')
    assert rc == 0
    m, url, h, b = env.fake.last
    assert b == {"agent": "envagent", "commit_sha": "abc1234", "test_summary": "T", "proof_cmd": "P", "repo": "r"}
    assert h["if-match"] == '"v7"'
    assert json.loads(out.splitlines()[0]) == {"completed": {"public_id": TID, "status": "todo"}}


def test_cli_release_block_note_reserve_renew_wire(env):
    env.go("release", TID, "--to", "blocked")
    assert env.fake.last[3] == {"reset_to": "blocked", "agent": "envagent"}
    env.go("release", TID)
    assert env.fake.last[3]["reset_to"] == "todo"
    env.go("block", TID, "--note-file", env.text("reason"))
    assert env.fake.last[3] == {"status": "blocked", "note": "reason", "agent": "envagent"}
    rc, out, err = env.go("note", TID, "--body-file", env.text("prose"))
    assert env.fake.last[3] == {"body": "prose", "author": "envagent"} and rc == 0
    assert json.loads(out) == {"noted": {"id": None}} or "noted" in json.loads(out)
    assert "speckeeper-event" not in out + err  # a note is not a task event
    env.go("reserve", "migration")
    assert env.fake.last[3] == {"namespace": "migration", "reserved_by": "envagent"}
    env.go("renew", TID, "--lease-ttl", "12")
    assert env.fake.last[3] == {"agent": "envagent", "lease_ttl": 12}


def test_task_view_is_minimal(env):
    env.use(Fake((200, {"notes": [{"body": "private"}], "commits": [1], "owner": "a", "version": 3, "title": "t"})))
    rc, out, _ = env.go("renew", TID)
    v = json.loads(out)["renewed"]
    assert "notes" not in v and "commits" not in v and v["owner"] == "a" and v["version"] == 3 and v["title"] == "t"


@pytest.mark.parametrize("argv,event", [(["claim-next"], "started"), (["bind", TID], "bound"),
                                        (["complete", TID, "--commit", "abc1234"], "completed"),
                                        (["release", TID], "released")])
def test_event_intents_nonce_stdout_stderr_and_fields(env, argv, event):
    rc, out, err = env.go(*argv)
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 2
    n = binding.NONCE_RX.fullmatch(lines[1])
    assert n and binding.NONCE_RX.search(err).group(1) == n.group(1) and err.strip() == lines[1]
    (rec,) = env.pending()
    assert rec["event"] == event and rec["task"] == TID and rec["project"] == "proj"
    assert rec["agent"] == "envagent" and rec["session"] == "00000000-0000-4000-8000-00000000a002"


def test_block_intent_and_claim_lease_field(env):
    env.use(Fake((200, {"lease_expires_at": "2030-01-01T00:00:00Z"})))
    env.go("claim-next")
    env.go("block", TID, "--note-file", env.text("r"))
    a, b = sorted(env.pending(), key=lambda r: r["event"])
    assert (a["event"], b["event"]) == ("blocked", "started")
    assert b["lease_expires_at"] == "2030-01-01T00:00:00Z" and a["agent"] == "envagent"


def test_bind_reads_the_task_with_get(env):
    env.go("bind", TID)
    assert env.fake.last[0] == "GET" and env.fake.last[3] is None


def test_whoami_and_version(env, monkeypatch):
    rc, out, _ = env.go("whoami")
    assert rc == 0 and json.loads(out) == {"project": "proj", "api": "https://api.example.test", "agent": "envagent"}
    assert not env.fake.reqs
    monkeypatch.setattr(cli, "_client", lambda: pytest.fail("version must not load config"))
    for v in ("version", "--version"):
        rc, out, err = env.go(v)
        assert rc == 0 and out == f"speckeeper {cli.__version__}\n" and err == ""


# ------------------------------------------------------------------------------- agent resolution
def test_agent_resolution_order_and_validation(env, monkeypatch):
    monkeypatch.setenv("AGENT_USERNAME", "usernameagent")
    env.go("claim-next")
    assert env.fake.last[3]["agent"] == "envagent"
    env.go("--agent", "flagagent", "claim-next")
    assert env.fake.last[3]["agent"] == "flagagent"
    monkeypatch.delenv("SPECKEEPER_AGENT")
    env.go("claim-next")
    assert env.fake.last[3]["agent"] == "usernameagent"
    monkeypatch.delenv("AGENT_USERNAME")
    n = len(env.fake.reqs)
    rc, out, err = env.go("claim-next")
    assert rc == 2 and "--agent" in err and len(env.fake.reqs) == n
    rc, _, err = env.go("reserve", "ns")
    assert rc == 2 and "--agent" in err and len(env.fake.reqs) == n


@pytest.mark.parametrize("bad", ["a b", "-x", ".x", "a/b", "x" * 201, "a\n", "é"])
def test_invalid_agent_slug_is_usage_error(env, bad):
    rc, _, err = env.go("--agent", bad, "claim-next")
    assert rc == 2 and not env.fake.reqs


@pytest.mark.parametrize("ok", ["a", "a.b-c_d@x", "x" * 200])
def test_valid_agent_slug(env, ok):
    assert env.go("--agent", ok, "claim-next")[0] == 0 and env.fake.last[3]["agent"] == ok


def test_whoami_agent_is_not_validated_or_required(env, monkeypatch):
    monkeypatch.delenv("SPECKEEPER_AGENT")
    rc, out, _ = env.go("whoami")
    assert rc == 0 and json.loads(out)["agent"] is None


# ----------------------------------------------------------------------------------- _read_text
def test_read_text_cap_and_stdin(env, monkeypatch):
    ok = "é" * 8192  # 16384 bytes exactly
    assert cli._read_text(env.text(ok)) == ok
    rc, _, err = env.go("note", TID, "--body-file", env.text("x" * 16385))
    assert rc == 2 and "16384" in err and not env.fake.reqs
    class In:
        buffer = io.BytesIO(b"from stdin")
    monkeypatch.setattr(sys, "stdin", In())
    assert env.go("note", TID, "--body-file", "-")[0] == 0 and env.fake.last[3]["body"] == "from stdin"
    class Big:
        buffer = io.BytesIO(b"y" * 16385)
    monkeypatch.setattr(sys, "stdin", Big())
    assert env.go("block", TID, "--note-file", "-")[0] == 2
    class Exact:
        buffer = io.BytesIO(b"y" * 16384)
    monkeypatch.setattr(sys, "stdin", Exact())
    assert env.go("block", TID, "--note-file", "-")[0] == 0


def test_read_text_reads_at_most_cap_plus_one_from_stdin(monkeypatch):
    asked = []
    class B:
        def read(self, n=-1):
            asked.append(n)
            return b"z" * 5
    class In:
        buffer = B()
    monkeypatch.setattr(sys, "stdin", In())
    cli._read_text("-")
    assert asked == [cli.MAX_TEXT_BYTES + 1]


# ------------------------------------------------------------------------------ _client policy
def _proj(tmp_path, url):
    p = tmp_path / "pr"
    (p / ".claude").mkdir(parents=True, exist_ok=True)
    (p / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "p", "api": url}))
    return p


def test_client_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "default_approvals_file", lambda: str(tmp_path / "none.json"))
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "pd"))
    p = _proj(tmp_path, "https://api.spec.elasticninja.com")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(p))
    cfg, c = cli._client()
    assert c.tokens is not None and c.origin == "https://api.spec.elasticninja.com" and cfg.project == "p"
    _proj(tmp_path, "http://127.0.0.1:8080")
    cfg, c = cli._client()
    assert c.tokens is None and c.base.startswith("http://127.0.0.1:8080/api/v1/projects/p")
    _proj(tmp_path, "https://evil.example.test")
    with pytest.raises(cli._Usage) as e:
        cli._client()
    assert "not approved" in str(e.value)
    (p / ".claude" / "speckeeper.json").unlink()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(cli._Usage) as e:
        cli._client()
    assert "no .claude/speckeeper.json" in str(e.value)


# ---------------------------------------------------------------------------- boundary additions
def test_waf_keyword_window_is_exactly_2048_bytes():
    assert api.looks_like_waf(403, "", b"x" * 2043 + b"<html") is True
    assert api.looks_like_waf(403, "", b"x" * 2044 + b"<html") is False


def test_a_token_is_refused_when_the_api_base_has_no_valid_origin():
    f, t = Fake(), Tok()
    c = api.Client("https://user@api.example.test", "proj", t, f)  # userinfo: origin_of() is None
    assert c.origin is None
    with pytest.raises(api.ApiError) as e:
        c.get_task(TID)
    assert e.value.code == "origin" and not f.reqs and t.n == 0


def test_falsy_but_present_optional_fields_are_still_sent():
    f = Fake()
    client(f).claim_next("ag", epic="", priority_max="", lease_ttl=0)
    assert f.last[3] == {"agent": "ag", "epic": "", "priority_max": "", "lease_ttl": 0}


def test_204_is_none_even_with_a_body_and_timeout_is_passed():
    seen = {}

    def opener(req, timeout=None):
        seen["t"] = timeout
        return _R(204, b'{"public_id":"x"}')
    c = api.Client("https://api.example.test", "proj", None, opener, timeout=3.5)
    assert c.claim_next("ag") is None and seen["t"] == 3.5


# ---------------------------------------------------------------- resource lease wire (test-engineer, a4ed4f6)
BASE = "https://api.example.test/api/v1/projects/proj"


def test_lock_acquire_exact_wire():
    f = Fake()
    client(f).lock_acquire("deploy:wave/1", "ag", 600, "why")
    m, url, h, b = f.last
    assert (m, url) == ("POST", BASE + "/locks") and h["content-type"] == "application/json"
    assert b == {"resource": "deploy:wave/1", "holder": "ag", "ttl_seconds": 600, "note": "why"}
    client(f).lock_acquire("r", "ag")
    assert f.last[3] == {"resource": "r", "holder": "ag"}
    client(f).lock_acquire("r", "ag", 0, "")  # 0 and "" are values, not "absent"
    assert f.last[3] == {"resource": "r", "holder": "ag", "ttl_seconds": 0, "note": ""}


def test_lock_renew_and_release_exact_wire():
    f = Fake()
    client(f).lock_renew("deploy:wave/1", 3, "ag", 60)
    assert f.last[0] == "POST" and f.last[1] == BASE + "/locks/deploy:wave/1/renew"
    assert f.last[3] == {"fence": 3, "holder": "ag", "ttl_seconds": 60}
    client(f).lock_renew("r", 0, "ag")
    assert f.last[3] == {"fence": 0, "holder": "ag"}
    client(f).lock_renew("r", 4, "ag", 0)
    assert f.last[3] == {"fence": 4, "holder": "ag", "ttl_seconds": 0}
    assert client(f).lock_release("deploy:wave/1", 3, "ag") is None
    assert f.last[0] == "POST" and f.last[1] == BASE + "/locks/deploy:wave/1/release"
    assert f.last[3] == {"fence": 3, "holder": "ag"}


def test_lock_resource_is_percent_quoted_in_the_path_only():
    f = Fake()
    client(f).lock_renew("a%b<c>\"d\\e|f{g}", 1, "ag")
    assert f.last[1] == BASE + "/locks/a%25b%3Cc%3E%22d%5Ce%7Cf%7Bg%7D/renew"
    assert f.last[3]["fence"] == 1 and "resource" not in f.last[3]
    client(f).lock_release("deploy:a@b=c,d+e-f._~/g", 1, "ag")  # the characters left unquoted
    assert f.last[1] == BASE + "/locks/deploy:a@b=c,d+e-f._~/g/release"
    client(f).lock_acquire("a%b", "ag")  # acquire carries the raw name in the body
    assert f.last[3]["resource"] == "a%b" and f.last[1] == BASE + "/locks"


_BAD_RES = ["", "/x", "a?b", "a#b", "a b", "a\tb", "a\nb", "é", "a" * 501, ".", "..", "a/../b", "a/./b", "a/..",
            "./x", "x/../../../other/tasks/T", "a/.."]


@pytest.mark.parametrize("bad", _BAD_RES)
def test_lock_resource_refused_on_all_three_verbs_before_any_send(bad):
    f = Fake()
    c = client(f)
    for call in (lambda: c.lock_acquire(bad, "ag"), lambda: c.lock_renew(bad, 1, "ag"),
                 lambda: c.lock_release(bad, 1, "ag")):
        with pytest.raises(ValueError):
            call()
    with pytest.raises(ValueError):
        c.lock_acquire(None, "ag")
    assert not f.reqs


@pytest.mark.parametrize("ok", ["a", "a" * 500, "a..b", ".hidden", "a/.b/..c", "deploy:x", "a/", "~x", "a\\b", "%41"])
def test_lock_resource_accepted(ok):
    f = Fake()
    client(f).lock_acquire(ok, "ag")
    assert f.last[3]["resource"] == ok


def test_cli_lock_verbs_wire_and_output(env):
    rc, out, err = env.go("lock", "acquire", "deploy:w/1", "--ttl", "5", "--note-file", env.text("n"))
    assert rc == 0 and json.loads(out) == {"lock": {"public_id": TID, "status": "todo"}} and not err
    assert env.fake.last[1] == BASE + "/locks"
    assert env.fake.last[3] == {"resource": "deploy:w/1", "holder": "envagent", "ttl_seconds": 5, "note": "n"}
    env.go("lock", "acquire", "deploy:w/1")
    assert env.fake.last[3] == {"resource": "deploy:w/1", "holder": "envagent"}
    rc, out, _ = env.go("lock", "renew", "deploy:w/1", "--fence", "7", "--ttl", "9")
    assert rc == 0 and "lock" in json.loads(out)
    assert env.fake.last[1] == BASE + "/locks/deploy:w/1/renew"
    assert env.fake.last[3] == {"fence": 7, "holder": "envagent", "ttl_seconds": 9}
    env.go("lock", "renew", "deploy:w/1", "--fence", "7")
    assert env.fake.last[3] == {"fence": 7, "holder": "envagent"}
    rc, out, err = env.go("lock", "release", "deploy:w/1", "--fence", "7")
    assert rc == 0 and json.loads(out) == {"released": {"resource": "deploy:w/1", "fence": 7}}
    assert env.fake.last[1] == BASE + "/locks/deploy:w/1/release"
    assert env.fake.last[3] == {"fence": 7, "holder": "envagent"}
    assert "speckeeper-event" not in out + err and not env.pending()  # a lease is not a task event


def test_cli_lock_usage_and_invalid_resource(env):
    assert env.go("lock", "renew", "r")[0] == 2 and env.go("lock", "release", "r")[0] == 2  # --fence required
    assert env.go("lock")[0] == 2
    n = len(env.fake.reqs)
    rc, out, _ = env.go("lock", "acquire", "a/../b")
    assert rc == 2 and json.loads(out)["error"]["code"] == "invalid" and len(env.fake.reqs) == n
    assert env.go("lock", "acquire", "r", "--note-file", env.tmp.as_posix() + "/missing")[0] == 2
    assert len(env.fake.reqs) == n


# ----------------------------------------------- idempotency, transport, error sanitising, replay, text input,
# ----------------------------------------------- emit (test-engineer mutation gate, a4ed4f6)
import http.client  # noqa: E402
import os  # noqa: E402
import signal  # noqa: E402
import socket  # noqa: E402

paths = load_speckeeper("paths")


class Script:
    """An opener answering each call from a list: (status, body-bytes) | an HTTPError spec | an exception."""
    def __init__(self, *steps):
        self.steps, self.reqs = list(steps), []

    def __call__(self, req, timeout=None):
        self.reqs.append(req)
        s = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(s, BaseException):
            raise s
        if s[0] >= 400:
            status, body = s[0], s[1]
            ctype = s[2] if len(s) > 2 else "application/json"
            raise urllib.error.HTTPError(req.full_url, status, "x", {"Content-Type": ctype}, io.BytesIO(body))
        return _R(s[0], s[1])

    def methods(self):
        return [r.get_method() for r in self.reqs]


KEY = "abcdefgh12345678"


def test_claim_and_reserve_send_the_idempotency_key_header_only_when_given():
    f = Fake()
    client(f).claim_next("ag", idempotency_key=KEY)
    assert f.last[2]["idempotency-key"] == KEY
    client(f).claim_next("ag")
    assert "idempotency-key" not in f.last[2]
    client(f).reserve("ns", "ag", idempotency_key=KEY)
    assert f.last[2]["idempotency-key"] == KEY and f.last[3] == {"namespace": "ns", "reserved_by": "ag"}
    client(f).reserve("ns", "ag")
    assert "idempotency-key" not in f.last[2]


@pytest.mark.parametrize("verb", ["claim-next", "reserve"])
def test_cli_idempotency_key_generated_sent_and_printed(env, verb):
    argv = [verb] + (["ns"] if verb == "reserve" else [])
    rc, out, _ = env.go(*argv)
    k1 = json.loads(out.splitlines()[0])["idempotency_key"]
    assert rc == 0 and len(k1) == 32 and all(c in "0123456789abcdef" for c in k1)
    assert env.fake.last[2]["idempotency-key"] == k1
    rc, out, _ = env.go(*argv)
    k2 = json.loads(out.splitlines()[0])["idempotency_key"]
    assert k2 != k1 and env.fake.last[2]["idempotency-key"] == k2  # fresh per invocation
    rc, out, _ = env.go(*argv, "--idempotency-key", KEY)
    assert rc == 0 and json.loads(out.splitlines()[0])["idempotency_key"] == KEY
    assert env.fake.last[2]["idempotency-key"] == KEY


@pytest.mark.parametrize("verb", ["claim-next", "reserve"])
@pytest.mark.parametrize("ok", ["a" * 8, "a" * 128, "A_b-9" * 3, "_" * 8, "a-b-c-d-e"])
def test_cli_idempotency_key_accepted(env, verb, ok):
    argv = [verb] + (["ns"] if verb == "reserve" else [])
    assert env.go(*argv, "--idempotency-key", ok)[0] == 0 and env.fake.last[2]["idempotency-key"] == ok


@pytest.mark.parametrize("verb", ["claim-next", "reserve"])
@pytest.mark.parametrize("bad", ["a" * 7, "a" * 129, "a" * 7 + ".", "abcdefg.h", "abcd efgh", "abcdefgh\n", "abcdéfgh", ""])
def test_cli_idempotency_key_rejected_before_anything_is_sent(env, verb, bad):
    argv = [verb] + (["ns"] if verb == "reserve" else [])
    n = len(env.fake.reqs)
    rc, out, err = env.go(*argv, "--idempotency-key", bad)
    if bad == "":  # an empty flag value falls back to a generated key
        assert rc == 0
        return
    assert rc == 2 and "--idempotency-key" in err and len(env.fake.reqs) == n and not env.pending()


@pytest.mark.parametrize("verb", ["claim-next", "reserve"])
@pytest.mark.parametrize("status,rc", [(409, 4), (503, 6), (500, 7), (404, 1)])
def test_cli_error_line_carries_the_idempotency_key(env, verb, status, rc):
    argv = [verb] + (["ns"] if verb == "reserve" else [])
    env.use(Fake(error=(status, "application/json", b"{}", {})))
    got, out, _ = env.go(*argv, "--idempotency-key", KEY)
    d = json.loads(out)
    assert got == rc and d["idempotency_key"] == KEY and d["error"]["status"] == status


def test_cli_claim_204_and_reserve_non_dict_print_the_key(env):
    env.use(Fake((204, None)))
    rc, out, _ = env.go("claim-next", "--idempotency-key", KEY)
    assert rc == 3 and json.loads(out) == {"claimed": None, "idempotency_key": KEY}
    env.use(Script((200, b"[1,2]")))
    rc, out, _ = env.go("reserve", "ns", "--idempotency-key", KEY)
    assert rc == 0 and json.loads(out) == {"reservation": [1, 2], "idempotency_key": KEY}


def test_a_non_dict_task_response_is_an_intent_error_not_a_crash(env):
    env.use(Script((200, b"[1]")))
    rc, out, err = env.go("claim-next")
    d = json.loads(out)
    assert rc == 7 and d["intent_error"] == "ValueError" and "speckeeper-event" not in out + err


@pytest.mark.parametrize("exc", [TypeError("x"), KeyError("k"), AttributeError("a")])
def test_an_unexpected_response_shape_is_a_bad_response_exit_1(env, monkeypatch, exc):
    def boom(self, *a, **k):
        raise exc
    monkeypatch.setattr(api.Client, "claim_next", boom)
    rc, out, _ = env.go("claim-next")
    d = json.loads(out)
    assert rc == 1 and d["error"] == {"status": None, "code": "bad_response",
                                     "message": "unexpected response from the server", "retry_after": None}


def test_claim_lease_field_is_kept_only_when_a_short_string(env):
    for lease, want in (("x" * 64, "x" * 64), ("x" * 65, None), (123, None), (None, None)):
        env.use(Fake((200, {"lease_expires_at": lease})))
        env.go("claim-next")
        assert env.pending()[-1]["lease_expires_at"] == want
        for p in (env.tmp / "data" / "pending").glob("*.json"):
            p.unlink()


# ----------------------------------------------------------------------------- transport classification
@pytest.mark.parametrize("reason", [socket.gaierror(-2, "no name"), ConnectionRefusedError(),
                                    OSError(101, "unreachable"), OSError(111, "refused"), OSError(113, "no route"),
                                    ConnectionRefusedError(111, "refused")])
def test_a_failure_before_anything_was_sent_is_network_for_a_write(reason):
    s = Script(urllib.error.URLError(reason))
    with pytest.raises(api.ApiError) as e:
        client(s).note(TID, "x", "ag")
    assert (e.value.status, e.value.code) == (0, "network") and type(reason).__name__ in e.value.message


@pytest.mark.parametrize("reason", [OSError(104, "reset"), OSError(110, "timed out"), OSError(32, "pipe"),
                                    OSError("no errno"), TimeoutError(), socket.timeout("t"), "a string reason",
                                    http.client.RemoteDisconnected("gone")])
def test_a_failure_after_sending_is_maybe_applied_for_a_write(reason):
    s = Script(urllib.error.URLError(reason))
    with pytest.raises(api.ApiError) as e:
        client(s).note(TID, "x", "ag")
    assert (e.value.status, e.value.code) == (0, "maybe_applied") and "may have been applied" in e.value.message


@pytest.mark.parametrize("exc", [urllib.error.URLError(OSError(104, "reset")), urllib.error.URLError("x"),
                                 urllib.error.URLError(socket.gaierror(-2, "x")), OSError(104, "reset"),
                                 TimeoutError(), http.client.IncompleteRead(b""), http.client.BadStatusLine("x"),
                                 http.client.RemoteDisconnected("x")])
def test_a_reads_transport_failure_is_always_network(exc):
    s = Script(exc)
    with pytest.raises(api.ApiError) as e:
        client(s).get_task(TID)
    assert (e.value.status, e.value.code) == (0, "network") and "may have been applied" not in e.value.message


@pytest.mark.parametrize("exc", [OSError(104, "reset"), http.client.IncompleteRead(b""), http.client.BadStatusLine("x"),
                                 http.client.RemoteDisconnected("x"), BrokenPipeError()])
def test_a_writes_bare_transport_failure_is_maybe_applied(exc):
    s = Script(exc)
    with pytest.raises(api.ApiError) as e:
        client(s).note(TID, "x", "ag")
    assert (e.value.status, e.value.code) == (0, "maybe_applied")


def test_a_bare_timeout_on_a_write_is_maybe_applied():
    with pytest.raises(api.ApiError) as e:
        client(Script(TimeoutError())).renew(TID, "ag")
    assert e.value.code == "maybe_applied"


@pytest.mark.parametrize("exc", [TimeoutError(), OSError(104, "reset"), urllib.error.URLError(OSError(104, "r"))])
def test_cli_exit_7_for_a_write_and_1_for_a_read(env, exc):
    env.use(Script(exc))
    assert env.go("renew", TID)[0] == 7
    assert env.go("bind", TID)[0] == 1


def test_non_503_5xx_on_a_write_is_maybe_applied_and_keeps_a_clean_retry_after():
    for status in (500, 502, 504):
        s = Script((status, b"{}", "text/html"))
        with pytest.raises(api.ApiError) as e:
            client(s).note(TID, "x", "ag")
        assert (e.value.status, e.value.code) == (status, "maybe_applied")
    f = Fake(error=(502, "application/json", b"{}", {"Retry-After": "30"}))
    with pytest.raises(api.ApiError) as e:
        client(f).note(TID, "x", "ag")
    assert e.value.code == "maybe_applied" and e.value.retry_after == "30"
    f = Fake(error=(502, "application/json", b"{}", {"Retry-After": "soon"}))
    with pytest.raises(api.ApiError) as e:
        client(f).note(TID, "x", "ag")
    assert e.value.retry_after is None
    # a 503 is the server's "nothing written", a 499 or a read's 5xx are ordinary
    for status, method_call, code in ((503, "w", None), (499, "w", None), (500, "r", None), (502, "r", None)):
        f = Fake(error=(status, "application/json", b"{}", {}))
        with pytest.raises(api.ApiError) as e:
            (client(f).note(TID, "x", "ag") if method_call == "w" else client(f).get_task(TID))
        assert e.value.code == code and e.value.status == status


def test_response_size_read_limit_and_boundary():
    mx = api.MAX_RESPONSE_BYTES
    asked = []

    class Rec(_R):
        def read(self, n=-1):
            asked.append(n)
            return super().read(n)
    c = api.Client("https://api.example.test", "proj", None, lambda req, timeout=None: Rec(200, b'{"a":1}'))
    assert c.get_task(TID) == {"a": 1} and asked == [mx + 1]
    exact = b'"' + b"a" * (mx - 2) + b'"'
    assert len(exact) == mx
    assert api.Client("https://api.example.test", "proj", None, Script((200, exact))).get_task(TID) == "a" * (mx - 2)
    for call in (lambda c: c.get_task(TID), lambda c: c.note(TID, "x", "ag")):
        c = api.Client("https://api.example.test", "proj", None, Script((200, b" " * (mx + 1))))
        with pytest.raises(api.ApiError) as e:
            call(c)
        assert (e.value.status, e.value.code) == (0, "maybe_applied") and "too large" in e.value.message


@pytest.mark.parametrize("body", [b"<html>ok</html>", b'{"a":', b"not json", b"\xff\xfe"])
def test_a_2xx_that_is_not_json_is_maybe_applied(body):
    with pytest.raises(api.ApiError) as e:
        client(Script((200, body))).note(TID, "x", "ag")
    assert (e.value.status, e.value.code) == (0, "maybe_applied") and "not JSON" in e.value.message


def test_a_2xx_and_the_cli_on_unreadable_answers(env):
    env.use(Script((200, b"<html>")))
    rc, out, _ = env.go("note", TID, "--body-file", env.text("x"))
    d = json.loads(out)
    assert rc == 7 and d["error"]["code"] == "maybe_applied" and not env.pending()


def test_empty_2xx_body_is_none():
    assert client(Script((200, b""))).note(TID, "x", "ag") is None


def test_default_timeout_outlasts_the_lambda_and_is_passed_through():
    assert api.DEFAULT_TIMEOUT >= 20
    seen = {}

    def opener(req, timeout=None):
        seen["t"] = timeout
        return _R(200, b"{}")
    api.Client("https://api.example.test", "proj", None, opener).get_task(TID)
    assert seen["t"] == api.DEFAULT_TIMEOUT


# ------------------------------------------------------------------------------- error text sanitising
@pytest.mark.parametrize("code,kept", [("busy", True), ("a_1", True), ("a" * 64, True), ("a" * 65, False),
                                       ("Busy", False), ("a b", False), ("a-b", False), ("", False), ("ok!!", False),
                                       ("é", False), ("a\nb", False), ("x" * 63, True)])
def test_server_code_is_passed_on_only_when_code_shaped(code, kept):
    f = Fake(error=(409, "application/json", json.dumps({"code": code, "message": "m"}).encode(), {}))
    with pytest.raises(api.ApiError) as e:
        client(f).get_task(TID)
    assert e.value.code == (code if kept else None)


@pytest.mark.parametrize("val,kept", [("17", True), ("0", True), ("123456", True), ("12345", True), ("1234567", False),
                                      (" 17 ", True), ("17abc", False), ("abc17", False), ("soon", False), ("-5", False),
                                      ("1.5", False), ("", False), ("17, 18", False),
                                      ("Wed, 21 Oct 2015 07:28:00 GMT", True),
                                      ("Wed, 21 Oct 2015 07:28:00 GMT; x", False),
                                      ("Wed, 21 Oct 2015 07:28:00 GMTX", False),
                                      ("Wed, 21 Oct 2015 07:28:00", False)])
def test_retry_after_is_passed_on_only_as_seconds_or_an_http_date(val, kept):
    f = Fake(error=(503, "application/json", b"{}", {"Retry-After": val}))
    with pytest.raises(api.ApiError) as e:
        client(f).get_task(TID)
    assert e.value.retry_after == (val.strip() if kept else None)


def test_error_message_is_collapsed_and_cut_to_300():
    f = Fake(error=(409, "application/json", json.dumps({"code": "c", "message": "a  b\n\tc " + "z" * 600}).encode(), {}))
    with pytest.raises(api.ApiError) as e:
        client(f).get_task(TID)
    assert len(e.value.message) == 300 and e.value.message.startswith("a b c z")


def test_waf_json_rule_is_case_insensitive_on_the_content_type():
    for ct in ("Application/JSON", "APPLICATION/JSON; charset=utf-8", "application/problem+json"):
        assert api.looks_like_waf(403, ct, b"<html>cloudflare") is False
    assert api.looks_like_waf(403, "text/html", b"") is True


# ----------------------------------------------------------------------------------- _with_intent
def test_with_intent_failure_reports_what_landed_exit_7_and_prints_no_nonce(env, monkeypatch):
    for exc in (OSError("disk"), ValueError("bad")):
        def boom(*a, **k):
            raise exc
        monkeypatch.setattr(binding, "write_intent", boom)
        rc, out, err = env.go("claim-next", "--idempotency-key", KEY)
        d = json.loads(out)
        assert rc == 7 and d["intent_error"] == type(exc).__name__ and d["claimed"]["public_id"] == TID
        assert d["idempotency_key"] == KEY  # `more` survives the failure
        assert "speckeeper-event" not in out + err and out.count("\n") == 1
    rc, out, err = env.go("complete", TID, "--commit", "abc1234")
    assert rc == 7 and json.loads(out)["intent_error"] == "ValueError" and "speckeeper-event" not in out + err


def test_with_intent_needs_a_task_id_in_the_response(env):
    for pid in (None, 5, ["x"]):
        env.use(Fake((200, {"public_id": pid})))
        rc, out, err = env.go("release", TID)
        d = json.loads(out)
        assert rc == 7 and d["intent_error"] == "ValueError" and "speckeeper-event" not in out + err
        assert not env.pending()


def test_with_intent_an_unwritable_data_dir_is_exit_7(env, monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(blocker))
    rc, out, err = env.go("bind", TID)
    d = json.loads(out)
    assert rc == 7 and d["intent_error"] in ("NotADirectoryError", "FileExistsError", "OSError")
    assert "speckeeper-event" not in out + err and d["bound"]["public_id"] == TID


# ----------------------------------------------------------------------------------------- replayed complete
def _replay(env, first, second, commit="abc1234", *extra):
    env.use(Script(first, second))
    rc, out, err = env.go("complete", TID, "--commit", commit, *extra)
    return rc, out, err


def _done(*shas, status="done"):
    return (200, json.dumps({"public_id": TID, "status": status, "commits": [{"sha": s} for s in shas]}).encode())


@pytest.mark.parametrize("first", [(409, b'{"code":"already_complete"}'), (412, b"{}")])
def test_a_replayed_complete_is_success_when_done_with_our_commit(env, first):
    rc, out, err = _replay(env, first, _done("zzz", "abc1234"))
    lines = out.strip().splitlines()
    assert rc == 0 and len(lines) == 2 and json.loads(lines[0])["replayed"] is True
    assert json.loads(lines[0])["completed"]["status"] == "done"
    assert env.pending()[0]["event"] == "completed" and "speckeeper-event" in err
    assert env.fake.methods() == ["POST", "GET"] and env.fake.reqs[1].full_url.endswith(f"/tasks/{TID}")


def test_a_412_replay_with_if_match(env):
    rc, out, _ = _replay(env, (412, b"{}"), _done("abc1234"), "abc1234", "--if-match", '"v1"')
    assert rc == 0 and json.loads(out.splitlines()[0])["replayed"] is True
    assert env.fake.reqs[0].get_header("If-match") == '"v1"'


@pytest.mark.parametrize("first,second", [
    ((409, b'{"code":"lease_not_held"}'), _done("abc1234")),       # another 409 is never a replay
    ((409, b"{}"), _done("abc1234")),
    ((409, b'{"code":"already_complete"}'), _done("abc1234", status="todo")),   # not done
    ((409, b'{"code":"already_complete"}'), _done("abc1234", status="in_progress")),
    ((409, b'{"code":"already_complete"}'), _done("abc9999")),      # done, but with someone else's commit
    ((409, b'{"code":"already_complete"}'), _done("zzz", "abc9999")),
    ((409, b'{"code":"already_complete"}'), _done()),
    ((412, b"{}"), _done("abc12345")),
    ((412, b"{}"), (200, b'{"public_id":"x","status":"done"}')),   # no commits key
    ((412, b"{}"), (200, b'{"status":"done","commits":"abc1234"}')),
    ((412, b"{}"), (200, b'{"status":"done","commits":["abc1234"]}')),
    ((412, b"{}"), (200, b"[1]")),
])
def test_a_replay_that_is_not_ours_stays_a_conflict(env, first, second):
    rc, out, err = _replay(env, first, second)
    d = json.loads(out)
    assert rc == 4 and d["error"]["status"] in (409, 412) and "replayed" not in out and not env.pending()
    assert "speckeeper-event" not in out + err


def test_only_409_already_complete_and_412_trigger_the_replay_check(env):
    for first in ((500, b"{}"), (404, b"{}"), (403, b"{}"), (503, b"{}")):
        env.use(Script(first, _done("abc1234")))
        rc, out, _ = env.go("complete", TID, "--commit", "abc1234")
        assert rc != 0 and env.fake.methods() == ["POST"] and "replayed" not in out


def test_replay_when_the_confirming_read_fails_is_not_success(env):
    env.use(Script((412, b"{}"), (404, b"{}")))
    rc, out, _ = env.go("complete", TID, "--commit", "abc1234")
    assert rc == 1 and json.loads(out)["error"]["status"] == 404


def test_a_normal_complete_has_no_replayed_flag(env):
    rc, out, _ = env.go("complete", TID, "--commit", "abc1234")
    assert rc == 0 and "replayed" not in out


def test_cli_release_if_match(env):
    env.go("release", TID, "--if-match", '"v3"')
    assert env.fake.last[2]["if-match"] == '"v3"'
    env.go("release", TID)
    assert "if-match" not in env.fake.last[2]


# ------------------------------------------------------------------------------------------- _emit
class _Sink:
    def __init__(self, name, log, fail=None, fail_on="write"):
        self.name, self.log, self.fail, self.fail_on, self.buf = name, log, fail, fail_on, []

    def write(self, s):
        if self.fail and self.fail_on == "write":
            raise self.fail
        self.buf.append(s)
        self.log.append((self.name, "write"))

    def flush(self):
        if self.fail and self.fail_on == "flush":
            raise self.fail
        self.log.append((self.name, "flush"))

    def text(self):
        return "".join(self.buf)


N = "0123456789abcdef" * 2


def test_emit_writes_compact_sorted_json_and_the_nonce_to_stderr_first(monkeypatch):
    log = []
    out, err = _Sink("out", log), _Sink("err", log)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    cli._emit({"b": [1, 2], "a": {"z": 1, "y": None}}, N)
    assert out.text() == '{"a":{"y":null,"z":1},"b":[1,2]}\n' + f"speckeeper-event: {N}\n"
    assert err.text() == f"speckeeper-event: {N}\n"
    assert log.index(("err", "write")) < log.index(("out", "write"))
    out.buf.clear(), err.buf.clear()
    cli._emit({"a": 1})
    assert out.text() == '{"a":1}\n' and err.text() == ""


@pytest.mark.parametrize("exc", [BrokenPipeError(32, "pipe"), OSError(5, "io"), ValueError("closed file")])
@pytest.mark.parametrize("where", ["write", "flush"])
def test_emit_survives_a_broken_stdout_and_still_delivers_stderr(monkeypatch, exc, where):
    log = []
    err = _Sink("err", log)
    monkeypatch.setattr(sys, "stdout", _Sink("out", log, exc, where))
    monkeypatch.setattr(sys, "stderr", err)
    cli._emit({"a": 1}, N)
    assert err.text() == f"speckeeper-event: {N}\n"


@pytest.mark.parametrize("exc", [BrokenPipeError(32, "pipe"), OSError(5, "io"), ValueError("closed file")])
@pytest.mark.parametrize("where", ["write", "flush"])
def test_emit_survives_a_broken_stderr_and_still_writes_stdout(monkeypatch, exc, where):
    log = []
    out = _Sink("out", log)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", _Sink("err", log, exc, where))
    cli._emit({"a": 1}, N)
    assert out.text() == '{"a":1}\n' + f"speckeeper-event: {N}\n"


def test_version_through_the_run_path_with_a_global_flag(env, monkeypatch):
    monkeypatch.setattr(cli, "_client", lambda: pytest.fail("version must not load config"))
    rc, out, err = env.go("--agent", "someone", "version")
    assert rc == 0 and out == f"speckeeper {cli.__version__}\n" and err == ""


# --------------------------------------------------------------------------------------- _read_text
def _no_hang(fn, seconds=5):
    def h(*a):
        raise AssertionError("_read_text blocked")
    old = signal.signal(signal.SIGALRM, h)
    signal.alarm(seconds)
    try:
        return fn()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_read_text_refuses_a_fifo_a_device_and_a_directory_without_blocking(tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    for target in (str(fifo), "/dev/null", str(tmp_path)):
        with pytest.raises(cli._Usage) as e:
            _no_hang(lambda: cli._read_text(target))
        assert "regular file" in str(e.value)


def test_read_text_follows_a_symlink_to_a_regular_file(tmp_path):
    real = tmp_path / "real"
    real.write_text("hi é")
    (tmp_path / "ln").symlink_to(real)
    assert cli._read_text(str(tmp_path / "ln")) == "hi é"
    assert cli._read_text(env_text := str(real)) == "hi é" and env_text


def test_read_text_not_utf8_and_read_errors(tmp_path, monkeypatch):
    bad = tmp_path / "bad"
    bad.write_bytes(b"ok \xff\xfe")
    with pytest.raises(cli._Usage) as e:
        cli._read_text(str(bad))
    assert "not UTF-8" in str(e.value)
    good = tmp_path / "good"
    good.write_text("x")

    def eio(fd, n):
        raise OSError(5, "Input/output error")
    with monkeypatch.context() as m:
        m.setattr(cli.os, "read", eio)
        with pytest.raises(cli._Usage) as e:
            cli._read_text(str(good))
    assert "cannot read" in str(e.value)
    with pytest.raises(cli._Usage) as e:
        cli._read_text(str(tmp_path / "missing"))
    assert "cannot open" in str(e.value)


def test_read_text_always_closes_its_descriptor(tmp_path, monkeypatch):
    opened, closed = [], []
    real_open, real_close = os.open, os.close

    def op(*a, **k):
        fd = real_open(*a, **k)
        opened.append(fd)
        return fd

    def cl(fd):
        closed.append(fd)
        real_close(fd)
    good, bad = tmp_path / "good", tmp_path / "bad"
    good.write_text("x")
    bad.write_bytes(b"\xff")
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with monkeypatch.context() as m:
        m.setattr(cli.os, "open", op)
        m.setattr(cli.os, "close", cl)
        cli._read_text(str(good))
        for p in (bad, fifo):
            with pytest.raises(cli._Usage):
                cli._read_text(str(p))
    assert len(opened) == 3 and sorted(opened) == sorted(closed)


def _refusing(monkeypatch, *plist):
    monkeypatch.setattr(cli, "_refused_paths", lambda: [str(p) for p in plist])


def test_read_text_refuses_the_secret_by_path_hard_link_and_symlink(tmp_path, monkeypatch):
    secret = tmp_path / "secret.json"
    secret.write_text("pw")
    other = tmp_path / "other.txt"
    other.write_text("fine")
    hard, soft = tmp_path / "hard", tmp_path / "soft"
    os.link(secret, hard)
    soft.symlink_to(secret)
    _refusing(monkeypatch, secret)
    for p in (secret, hard, soft):
        with pytest.raises(cli._Usage) as e:
            cli._read_text(str(p))
        assert "secret" in str(e.value) and "pw" not in str(e.value)
    assert cli._read_text(str(other)) == "fine"


def test_inode_match_needs_the_same_device_too(tmp_path, monkeypatch):
    f, g = tmp_path / "f", tmp_path / "g"
    f.write_text("a")
    g.write_text("b")
    fd = os.open(f, os.O_RDONLY)
    st = os.fstat(fd)
    real_stat = os.stat

    class S:  # same inode number, other device
        st_dev, st_ino = st.st_dev + 1, st.st_ino

    class T:  # same device, other inode
        st_dev, st_ino = st.st_dev, st.st_ino + 1000
    _refusing(monkeypatch, g)
    try:
        for fake, want in ((S, False), (T, False)):
            with monkeypatch.context() as m:
                m.setattr(cli.os, "stat", lambda p, fake=fake: fake if str(p) == str(g) else real_stat(p))
                assert cli._is_refused(fd, str(f)) is want
        with monkeypatch.context() as m:
            same = type("U", (), {"st_dev": st.st_dev, "st_ino": st.st_ino})
            m.setattr(cli.os, "stat", lambda p: same if str(p) == str(g) else real_stat(p))
            assert cli._is_refused(fd, str(f)) is True
    finally:
        os.close(fd)


def test_the_real_path_alone_refuses_when_the_secret_cannot_be_stat_ed(tmp_path, monkeypatch):
    secret = tmp_path / "secret.json"
    secret.write_text("pw")
    link = tmp_path / "link"
    link.symlink_to(secret)
    _refusing(monkeypatch, secret)
    real_stat = os.stat

    def blind(p, *a, **k):
        if str(p) == str(secret):
            raise OSError(13, "denied")
        return real_stat(p, *a, **k)
    fd = os.open(link, os.O_RDONLY)
    try:
        with monkeypatch.context() as m:
            m.setattr(cli.os, "stat", blind)
            assert cli._is_refused(fd, str(link)) is True  # by realpath only
            assert cli._is_refused(fd, str(tmp_path / "unrelated")) is False
    finally:
        os.close(fd)


def test_is_refused_fails_closed_when_the_descriptor_cannot_be_inspected(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_text("x")
    with monkeypatch.context() as m:
        m.setattr(cli.os, "fstat", lambda fd: (_ for _ in ()).throw(OSError(9, "bad fd")))
        with pytest.raises(cli._Usage) as e:
            cli._read_text(str(f))
    assert "refusing" in str(e.value)
    assert cli._is_refused(-1, str(f)) is True


def test_refused_paths_lists_all_four_secret_files(monkeypatch):
    monkeypatch.setattr(paths, "token_dir_path", lambda: "/t/dir")
    monkeypatch.setattr(paths, "trusted_credentials_file", lambda: "/t/trusted.json")
    monkeypatch.setattr(paths, "default_credentials_file", lambda: "/t/creds.json")
    monkeypatch.setattr(paths, "default_approvals_file", lambda: "/t/approvals.json")
    assert sorted(cli._refused_paths()) == sorted(["/t/dir/" + paths.CACHE_NAME, "/t/trusted.json", "/t/creds.json",
                                                   "/t/approvals.json"])
    monkeypatch.setattr(paths, "default_approvals_file", lambda: "")
    assert "" not in cli._refused_paths() and len(cli._refused_paths()) == 3

    def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(paths, "token_dir_path", boom)
    assert cli._refused_paths() == []


# ------------------------------------------------------------------------------------------ NONCE_RX
H = "0123456789abcdef" * 2


@pytest.mark.parametrize("text,found", [
    (f"speckeeper-event: {H}", [H]),
    (f"speckeeper-event: {H}\n", [H]),
    (f'{{"a":1}}\nspeckeeper-event: {H}\nmore', [H]),
    (f"x speckeeper-event: {H}", []),
    (f" speckeeper-event: {H}", []),
    (f"speckeeper-event: {H}x", []),
    (f"speckeeper-event: {H} ", []),
    (f"speckeeper-event: {H}0", []),
    (f"speckeeper-event: {H[:31]}", []),
    (f"speckeeper-event: {H[:16]}", []),
    (f"speckeeper-event: {H.upper()}", []),
    (f"speckeeper-event: {'g' * 32}", []),
    (f"speckeeper-event:  {H}", []),
    (f"speckeeper-event:{H}", []),
    (f"a\nspeckeeper-event: {H}\nspeckeeper-event: {'b' * 32}\n", [H, "b" * 32]),
])
def test_nonce_rx_is_a_whole_lowercase_32_hex_line(text, found):
    assert binding.NONCE_RX.findall(text) == found


def test_response_cap_holds_the_largest_lambda_response():
    assert api.MAX_RESPONSE_BYTES >= 6 * 1024 * 1024  # the API Gateway/Lambda response cap is 6 MB


# ------------------------------------------------------------------------------------- SPRINT-16: --sprint
def test_claim_next_sprint_is_sent_only_when_given():
    f = Fake()
    client(f).claim_next("ag", sprint="active")
    assert f.last[3] == {"agent": "ag", "sprint": "active"}
    client(f).claim_next("ag")  # an older server 422s on unknown fields: the key must be ABSENT, not null
    assert f.last[3] == {"agent": "ag"} and "sprint" not in f.last[3]
    client(f).claim_next("ag", epic="E", priority_max="P1", lease_ttl=90, sprint="S-1")
    assert f.last[3] == {"agent": "ag", "epic": "E", "priority_max": "P1", "lease_ttl": 90, "sprint": "S-1"}


@pytest.mark.parametrize("value", ["active", "backlog", "none", "SPRINT-16"])
def test_cli_claim_next_sprint_reaches_the_body(env, value):
    rc, _, _ = env.go("claim-next", "--sprint", value)
    assert rc == 0 and env.fake.last[3] == {"agent": "envagent", "sprint": value}


def test_cli_claim_next_without_sprint_omits_the_key(env):
    assert env.go("claim-next")[0] == 0
    assert "sprint" not in env.fake.last[3]


def test_cli_claim_next_sprint_composes_with_epic_and_idempotency_key(env):
    rc, out, _ = env.go("claim-next", "--epic", "E", "--sprint", "active", "--priority-max", "P2",
                        "--lease-ttl", "55", "--idempotency-key", "key-12345678")
    assert rc == 0
    m, url, hdr, body = env.fake.last
    assert body == {"agent": "envagent", "epic": "E", "priority_max": "P2", "lease_ttl": 55, "sprint": "active"}
    assert hdr["idempotency-key"] == "key-12345678" and json.loads(out.splitlines()[0])["idempotency_key"] == "key-12345678"


def test_cli_claim_next_sprint_requires_a_value(env):
    assert env.go("claim-next", "--sprint")[0] == 2


def test_usage_text_lists_sprint(capsys):
    assert "--sprint" in cli.__doc__
    try:
        cli.main(["claim-next", "--help"])
    except SystemExit:
        pass
    assert "--sprint" in capsys.readouterr().out


# ------------------------------------------------------------------ import / export (CCPLUGIN-60)
class Raw:
    """Answers every request with (status, content-type, bytes); records them."""
    def __init__(self, status=200, ctype="application/json", body=b"{}", error=None):
        self.reqs, self.reply, self.error = [], (status, ctype, body), error

    def __call__(self, req, timeout=None):
        self.reqs.append(req)
        if self.error:
            raise self.error
        status, ctype, body = self.reply
        r = _R(status, body)
        r.headers = {"Content-Type": ctype}
        return r

    @property
    def last(self):
        r = self.reqs[-1]
        return r.get_method(), r.full_url, {k.lower(): v for k, v in r.header_items()}, r.data


MD = "# Demo\n\n## E\n\n- [ ] T-1 · A task\n"


def test_request_raw_body_sends_bytes_and_content_type():
    f = Raw()
    client(f).request("POST", "/import", raw_body=b"# x\xc3\xa9", content_type="text/markdown")
    m, url, h, data = f.last
    assert (m, url.endswith("/projects/proj/import"), h["content-type"], data) == \
        ("POST", True, "text/markdown", b"# x\xc3\xa9")
    with pytest.raises(ValueError):
        client(f).request("POST", "/import", body={"a": 1}, raw_body=b"x", content_type="text/markdown")
    with pytest.raises(ValueError):
        client(f).request("POST", "/import", raw_body=b"x")


def test_request_json_behaviour_is_unchanged():
    f = Fake()
    st, d, _ = client(f).request("POST", "/x", {"a": "é"})
    assert st == 200 and d["status"] == "todo"
    assert f.last[2]["content-type"] == "application/json" and f.last[3] == {"a": "é"}
    f2 = Raw(ctype="text/markdown", body=b"# not json")
    with pytest.raises(api.ApiError) as ei:  # a JSON caller still gets maybe_applied for a non-JSON 2xx
        client(f2).request("POST", "/x", {"a": 1})
    assert ei.value.code == "maybe_applied"


def test_raw_response_returns_bytes_and_a_get_failure_is_not_maybe_applied(monkeypatch):
    st, raw, h = client(Raw(ctype="text/markdown", body=b"# doc")).request("GET", "/export", raw_response=True)
    assert (st, raw) == (200, b"# doc")
    monkeypatch.setattr(api, "MAX_RESPONSE_BYTES", 4)
    with pytest.raises(api.ApiError) as ei:
        client(Raw(ctype="text/markdown", body=b"# too big")).request("GET", "/export", raw_response=True)
    assert ei.value.code == "too_large" and ei.value.code != "maybe_applied"


def test_import_markdown_wire(env):
    f = Raw(200, "application/json", b'{"created": 1, "failed": []}')
    env.use(f)
    rc, out, _ = env.go("import", env.text(MD, "SPEC.md"))
    assert rc == 0 and json.loads(out) == {"imported": {"created": 1, "failed": []}}
    m, url, h, data = f.last
    assert (m, url.split("/projects/proj")[1], h["content-type"], data) == ("POST", "/import", "text/markdown",
                                                                           MD.encode())
    assert not env.pending()


def test_import_json_document_is_detected_and_sent_unmodified(env):
    doc = b'  {"project":  {"slug": "p"},\n "tasks": []}\n'
    f = Raw(200, "application/json", b'{"created": 0}')
    env.use(f)
    rc, out, _ = env.go("import", env.text(doc, "x.dat"))
    assert rc == 0
    assert f.last[2]["content-type"] == "application/json" and f.last[3] == doc  # not re-serialised
    # a markdown file that merely starts with a brace, or broken JSON, is markdown
    # ("[1]" moved to the refusal test: valid non-object JSON is now a usage error, not markdown)
    for text in ("{not json}\n", "{\"a\": 1} trailing"):
        env.use(Raw())
        env.go("import", env.text(text, "y.md"))
        assert env.fake.last[2]["content-type"] == "text/markdown"


def test_import_207_exits_0_and_marks_partial(env):
    env.use(Raw(207, "application/json", b'{"created": 1, "failed": [{"key": "T-2"}]}'))
    rc, out, _ = env.go("import", env.text(MD))
    assert rc == 0 and json.loads(out)["partial"] is True and json.loads(out)["imported"]["failed"]


def test_import_dry_run_posts_to_the_diff_route(env):
    f = Raw(200, "application/json", b'{"message": "diff vs posted: 0 new"}')
    env.use(f)
    rc, out, _ = env.go("import", env.text(MD), "--dry-run")
    assert rc == 0 and json.loads(out) == {"dry_run": {"message": "diff vs posted: 0 new"}}
    assert f.last[1].endswith("/projects/proj/export/diff") and f.last[2]["content-type"] == "text/markdown"


def test_import_dry_run_refuses_a_json_document(env):
    f = Raw()
    env.use(f)
    rc, out, err = env.go("import", env.text('{"tasks": []}'), "--dry-run")
    assert rc == 2 and f.reqs == [] and "SPEC.md only" in err


def test_import_size_cap_utf8_and_missing_file(env):
    f = Raw()
    env.use(f)
    rc, _, err = env.go("import", env.text(b"a" * (cli.MAX_DOC_BYTES + 1)))
    assert rc == 2 and "longer than" in err
    rc, _, err = env.go("import", env.text(b"a" * cli.MAX_DOC_BYTES, "ok.md"))
    assert rc == 0  # exactly at the cap is accepted
    rc, _, err = env.go("import", env.text(b"\xff\xfe", "bad.md"))
    assert rc == 2 and "UTF-8" in err
    rc, _, err = env.go("import", str(env.tmp / "nope.md"))
    assert rc == 2
    rc, _, err = env.go("import", str(env.tmp))  # a directory
    assert rc == 2
    assert len(f.reqs) == 1


def test_import_refuses_a_plugin_secret_file(env, monkeypatch):
    p = env.text("secret", "creds.dat")
    monkeypatch.setattr(cli, "_refused_paths", lambda: [p])
    env.use(Raw())
    rc, out, err = env.go("import", p)
    assert rc == 2 and "secret" in err and env.fake.reqs == []


def test_import_5xx_is_maybe_applied_and_errors_never_carry_the_body(env):
    body = "# TOP-SECRET-BODY\n"
    env.use(Fake(error=(500, "text/plain", b"boom", {})))
    rc, out, _ = env.go("import", env.text(body))
    assert rc == 7 and "maybe_applied" in out and "TOP-SECRET-BODY" not in out
    env.use(Raw(error=urllib.error.URLError(TimeoutError())))
    rc, out, _ = env.go("import", env.text(body))
    assert rc == 7 and "TOP-SECRET-BODY" not in out


def test_import_needs_no_agent(env, monkeypatch):
    monkeypatch.delenv("SPECKEEPER_AGENT")
    env.use(Raw())
    assert env.go("import", env.text(MD))[0] == 0
    assert env.go("export")[0] != 2


def _export_env(env, body=b"# Demo\n", ctype="text/markdown; charset=utf-8"):
    f = Raw(200, ctype, body)
    env.use(f)
    return f


def test_export_to_stdout_is_the_raw_document(env, monkeypatch, capsys):
    f = _export_env(env, "# Démo\n".encode())
    out = io.BytesIO()

    class Stdout:
        buffer = out

        def write(self, s):
            raise AssertionError("text write")
    monkeypatch.setattr(sys, "stdout", Stdout())
    rc = cli.main(["export"])
    assert rc == 0 and out.getvalue() == "# Démo\n".encode()
    m, url, h, _ = f.last
    assert (m, url.split("/projects/proj")[1], h["accept"]) == ("GET", "/export", "text/markdown")


def test_export_json_query(env):
    f = _export_env(env, b'{"tasks": []}', "application/json")
    rc, out, _ = env.go("export", "--json", "-o", str(env.tmp / "d.json"))
    assert rc == 0 and f.last[1].endswith("/projects/proj/export?format=json")
    assert json.loads(out) == {"exported": {"path": str(env.tmp / "d.json"), "format": "json", "bytes": 13}}
    assert (env.tmp / "d.json").read_bytes() == b'{"tasks": []}'


def test_export_output_is_atomic_replaces_symlink_and_leaves_no_temp(env):
    _export_env(env, b"# new\n")
    target = env.tmp / "elsewhere.txt"
    target.write_text("keep")
    link = env.tmp / "SPEC.md"
    link.symlink_to(target)
    rc, out, _ = env.go("export", "-o", str(link))
    assert rc == 0 and json.loads(out)["exported"]["bytes"] == 6 and json.loads(out)["exported"]["format"] == "markdown"
    assert not link.is_symlink() and link.read_bytes() == b"# new\n"
    assert target.read_text() == "keep"  # the symlink's target was not written through
    assert [p.name for p in env.tmp.iterdir() if p.name.endswith(".tmp")] == []


def test_export_output_refuses_secret_files_and_bad_paths(env, monkeypatch):
    secret = env.text("secret", "creds.dat")
    monkeypatch.setattr(cli, "_refused_paths", lambda: [secret, str(env.tmp / "not-yet.dat")])
    f = _export_env(env)
    for target in (secret, str(env.tmp / "not-yet.dat")):
        rc, _, err = env.go("export", "-o", target)
        assert rc == 2 and "secret" in err
    assert open(secret).read() == "secret" and f.reqs == []
    assert env.go("export", "-o", str(env.tmp))[0] == 2  # a directory
    assert env.go("export", "-o", str(env.tmp / "no" / "dir" / "x"))[0] == 2
    assert f.reqs == []


def test_export_non_json_answer_is_a_plain_error_not_maybe_applied(env):
    env.use(Raw(200, "text/html", b"<html>edge page</html>"))
    rc, out, _ = env.go("export")
    assert rc == 1 and "maybe_applied" not in out and "edge page" not in out
    env.use(Raw(200, "text/markdown", b"# x"))
    rc, out, _ = env.go("export", "--json")  # asked for JSON, got markdown
    assert rc == 1 and "maybe_applied" not in out
    env.use(Raw(error=urllib.error.URLError(TimeoutError())))
    rc, out, _ = env.go("export")
    assert rc == 1 and "maybe_applied" not in out


# ---- CCPLUGIN-60 test-engineer gap fills
def test_401_re_mint_resends_the_raw_body_and_content_type():
    f = Raw(error=urllib.error.HTTPError("u", 401, "x", {}, io.BytesIO(b'{"code":"unauthorized"}')))
    t = Tok()
    with pytest.raises(api.ApiError) as e:
        client(f, t).request("POST", "/import", raw_body=b"# \xc3\xa9\n", content_type="text/markdown")
    assert e.value.status == 401 and len(f.reqs) == 2 and t.inv == 1
    for r in f.reqs:
        assert r.data == b"# \xc3\xa9\n" and r.get_header("Content-type") == "text/markdown"
    assert f.reqs[1].get_header("Authorization") == "Bearer tok2"


def test_import_cap_boundary_is_exact_and_a_json_array_is_refused(env):
    f = Raw()
    env.use(f)
    assert cli._read_doc(env.text(b"a" * cli.MAX_DOC_BYTES, "at.md"))[1] == "text/markdown"
    with pytest.raises(cli._Usage):
        cli._read_doc(env.text(b"a" * (cli.MAX_DOC_BYTES + 1), "over.md"))
    # Changed on a gate finding (reviewer P2-3), not to make a test pass: valid JSON that is not an object used to be
    # sent as markdown and silently import nothing; it is now refused before anything is sent.
    for i, doc in enumerate((b'[{"a": 1}]', b"42", b'"str"', b"null", b"true")):
        rc, _, err = env.go("import", env.text(doc, f"nonobj{i}.json"))
        assert rc == 2 and "neither a SPEC.md nor an export document" in err
    assert f.reqs == []
    assert cli._read_doc(env.text(b"[ ] not json", "md.md"))[1] == "text/markdown"  # unparsable: still markdown
    assert cli._read_doc(env.text(b"-1 item", "md2.md"))[1] == "text/markdown"


def test_import_refuses_secret_by_hard_link_and_symlink(env, monkeypatch, tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text("pw")
    hard, soft = tmp_path / "hard", tmp_path / "soft"
    os.link(secret, hard)
    soft.symlink_to(secret)
    monkeypatch.setattr(cli, "_refused_paths", lambda: [str(secret)])
    f = Raw()
    env.use(f)
    for p in (secret, hard, soft):
        rc, out, err = env.go("import", str(p))
        assert rc == 2 and "secret" in err and "pw" not in out + err
    assert f.reqs == []


def test_export_output_refuses_secret_by_hard_link_and_symlink(env, monkeypatch, tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text("pw")
    hard, soft = tmp_path / "hard", tmp_path / "soft"
    os.link(secret, hard)
    soft.symlink_to(secret)
    monkeypatch.setattr(cli, "_refused_paths", lambda: [str(secret)])
    f = _export_env(env)
    for p in (hard, soft):
        rc, _, err = env.go("export", "-o", str(p))
        assert rc == 2 and "secret" in err
    assert secret.read_text() == "pw" and f.reqs == []


def test_export_write_and_replace_failures_leave_no_temp_and_keep_the_target(env, monkeypatch, tmp_path):
    _export_env(env, b"# new\n")
    target = tmp_path / "SPEC.md"
    target.write_text("old")

    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    for name in ("replace", "fsync"):
        with monkeypatch.context() as m:
            m.setattr(cli.os, name, boom)
            rc, _, err = env.go("export", "-o", str(target))
        assert rc == 2 and "cannot write" in err and target.read_text() == "old"
        assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_export_http_failure_is_exit_1_not_7_and_charset_markdown_is_accepted(env):
    env.use(Raw(error=urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO(b"boom"))))
    rc, out, _ = env.go("export")
    assert rc == 1 and "maybe_applied" not in out
    _export_env(env, b"# ok\n", "text/markdown; charset=utf-8")
    assert env.go("export", "-o", str(env.tmp / "o.md"))[0] == 0


# ---- CCPLUGIN-60 fix round (reviewer + security gates)
def _stdout_failing(monkeypatch, where, exc):
    class Buf:
        def write(self, b):
            if where == "write":
                raise exc
            return len(b)

        def flush(self):
            if where == "flush":
                raise exc

    class Stdout:
        buffer = Buf()
    monkeypatch.setattr(sys, "stdout", Stdout())


@pytest.mark.parametrize("where", ["write", "flush"])
def test_export_to_stdout_failure_is_a_non_zero_exit_with_a_stderr_line(env, monkeypatch, capsys, where):
    _export_env(env, b"# x\n")
    _stdout_failing(monkeypatch, where, OSError(28, "No space left on device"))
    assert cli.main(["export"]) == cli.EXIT["error"]
    assert "could not write the export" in capsys.readouterr().err


def test_export_to_a_broken_pipe_exits_non_zero_quietly(env, monkeypatch, capsys):
    _export_env(env, b"# x\n")
    _stdout_failing(monkeypatch, "flush", BrokenPipeError())
    assert cli.main(["export"]) == cli.EXIT["error"]
    assert capsys.readouterr().err == ""


def test_import_detects_a_json_object_behind_a_bom_and_sends_the_original_bytes(env):
    doc = b'\xef\xbb\xbf \n{"tasks": []}'
    data, ct = cli._read_doc(env.text(doc, "bom.json"))
    assert (data, ct) == (doc, "application/json")
    # the server accepts ONE leading BOM then whitespace; whitespace then a BOM, or two BOMs, is not JSON there
    for bad in (b' \xef\xbb\xbf{"tasks": []}', b'\xef\xbb\xbf\xef\xbb\xbf{"tasks": []}'):
        assert cli._read_doc(env.text(bad, "badbom.json"))[1] == "text/markdown"
    assert cli._read_doc(env.text(b"\xef\xbb\xbf# Spec\n", "bom.md"))[1] == "text/markdown"
    rc, _, err = env.go("import", env.text(b"\xef\xbb\xbf[1]", "bomarr.json"))
    assert rc == 2 and "neither a SPEC.md" in err


def test_raw_response_on_a_non_get_keeps_maybe_applied_when_too_large(monkeypatch):
    monkeypatch.setattr(api, "MAX_RESPONSE_BYTES", 4)
    with pytest.raises(api.ApiError) as ei:
        client(Raw(ctype="text/markdown", body=b"# too big")).request("POST", "/x", raw_response=True)
    assert ei.value.code == "maybe_applied"


def test_write_atomic_fsyncs_the_directory_and_ignores_its_failure(tmp_path, monkeypatch):
    synced = []
    real_fsync = os.fsync

    def fsync(fd):
        synced.append(os.path.isdir(f"/proc/self/fd/{fd}"))
        return real_fsync(fd)
    monkeypatch.setattr(cli.os, "fsync", fsync)
    cli._write_atomic(str(tmp_path / "a.md"), b"x")
    assert synced == [False, True] and (tmp_path / "a.md").read_bytes() == b"x"

    def fsync_dir_fails(fd):
        if os.path.isdir(f"/proc/self/fd/{fd}"):
            raise OSError(5, "EIO")
        return real_fsync(fd)
    monkeypatch.setattr(cli.os, "fsync", fsync_dir_fails)
    cli._write_atomic(str(tmp_path / "b.md"), b"y")
    assert (tmp_path / "b.md").read_bytes() == b"y"


def test_export_target_that_does_not_exist_yet_obeys_the_credentials_recovery_name_rule(tmp_path, monkeypatch):
    paths = load_speckeeper("paths")
    cdir = tmp_path / "cfg"
    cdir.mkdir()
    cred = str(cdir / "trusted.json")
    monkeypatch.setattr(paths, "trusted_credentials_file", lambda: cred)
    monkeypatch.setattr(cli, "_refused_paths", lambda: [])
    link = tmp_path / "via-link"
    link.symlink_to(cdir)
    for target in (cred, str(cdir / ".abc123.trusted.json"), str(link / ".ff00.trusted.json"),
                   str(cdir / ".." / "cfg" / "trusted.json")):
        with pytest.raises(cli._Usage, match="secret"):
            cli._check_export_target(target)
    cli._check_export_target(str(cdir / "SPEC.md"))  # another name in the same directory is fine
    cli._check_export_target(str(tmp_path / "trusted.json"))  # the same name elsewhere is fine


def test_export_rechecks_the_target_just_before_writing(env, monkeypatch):
    _export_env(env, b"# new\n")
    target = env.tmp / "SPEC.md"
    calls = []
    real = cli._check_export_target

    def check(p):
        calls.append(p)
        if len(calls) == 2:  # the path turned into a secret while the request was in flight
            raise cli._Usage("speckeeper: refusing to write over a plugin secret file")
        real(p)
    monkeypatch.setattr(cli, "_check_export_target", check)
    rc, _, err = env.go("export", "-o", str(target))
    assert rc == 2 and "secret" in err and len(calls) == 2 and not target.exists()


def test_stdin_that_is_a_regular_secret_file_is_refused(env, monkeypatch, tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text("pw")
    monkeypatch.setattr(cli, "_refused_paths", lambda: [str(secret)])
    with open(secret, "rb") as fh:
        class In:
            buffer = fh

            def fileno(self):
                return fh.fileno()
        monkeypatch.setattr(sys, "stdin", In())
        rc, out, err = env.go("note", TID, "--body-file", "-")
    assert rc == 2 and "secret" in err and "pw" not in out + err and env.fake.reqs == []
    other = tmp_path / "other.txt"
    other.write_text("fine")
    with open(other, "rb") as fh:
        class In2:
            buffer = fh

            def fileno(self):
                return fh.fileno()
        monkeypatch.setattr(sys, "stdin", In2())
        assert env.go("note", TID, "--body-file", "-")[0] == 0


# ---- CCPLUGIN-60 fix round 2
class Short(Raw):
    """Declares more bytes than it delivers: the connection closed early (http.client returns the short body)."""
    def __call__(self, req, timeout=None):
        r = super().__call__(req, timeout)
        r.headers["content-length"] = str(len(self.reply[2]) + 50)  # lower-case: the lookup is case-insensitive
        return r


def test_a_response_shorter_than_its_content_length_is_an_error_on_every_path():
    body = b'{"a": 1}'
    with pytest.raises(api.ApiError) as ei:
        client(Short(body=body)).request("GET", "/x")
    assert ei.value.code == "network"
    with pytest.raises(api.ApiError) as ei:
        client(Short(body=body)).request("GET", "/export", raw_response=True)
    assert ei.value.code == "network"
    with pytest.raises(api.ApiError) as ei:
        client(Short(body=body)).request("POST", "/x", {"a": 1})
    assert ei.value.code == "maybe_applied"
    with pytest.raises(api.ApiError) as ei:
        client(Short(body=body)).request("POST", "/export/diff", raw_body=b"x", content_type="text/markdown",
                                         read_only=True)
    assert ei.value.code == "network"

    class Exact(Raw):
        def __call__(self, req, timeout=None):
            r = super().__call__(req, timeout)
            r.headers["Content-Length"] = str(len(body))
            return r
    assert client(Exact(body=body)).request("GET", "/x")[1] == {"a": 1}


def test_a_truncated_export_keeps_the_existing_target_and_leaves_no_temp(env):
    target = env.tmp / "SPEC.md"
    target.write_bytes(b"# the good mirror\n")
    env.use(Short(200, "text/markdown", b"# trunc"))
    rc, out, _ = env.go("export", "-o", str(target))
    assert rc == 1 and "network" in out
    assert target.read_bytes() == b"# the good mirror\n"
    assert [p.name for p in env.tmp.iterdir() if p.name.endswith(".tmp")] == []


def test_a_truncated_export_to_stdout_writes_nothing_and_exits_non_zero(env, monkeypatch, capsys):
    env.use(Short(200, "application/json", b'{"tasks": ['))
    out = io.BytesIO()

    class Stdout:
        buffer = out

        def write(self, s):  # the JSON error line
            return len(s)

        def flush(self):
            pass
    monkeypatch.setattr(sys, "stdout", Stdout())
    assert cli.main(["export", "--json"]) == 1
    assert out.getvalue() == b""


def test_export_json_must_be_a_json_object(env, tmp_path):
    for bad in (b'{"tasks": [', b"[1]", b"42"):
        env.use(Raw(200, "application/json", bad))
        rc, out, _ = env.go("export", "--json", "-o", str(tmp_path / "e.json"))
        assert rc == 1 and "bad_response" in out and not (tmp_path / "e.json").exists()


def test_import_retry_safe_flag_for_json_documents_without_public_ids(env):
    def run(doc, err):
        env.use(Raw(error=err) if not isinstance(err, tuple) else Fake(error=err))
        rc, out, _ = env.go("import", env.text(doc, "d.json"))
        return rc, json.loads(out)["error"]
    no_id = json.dumps({"tasks": [{"public_id": "a1", "title": "x"}, {"title": "y"}]})
    all_id = json.dumps({"tasks": [{"public_id": "a1", "title": "x"}]})
    for err, code in ((urllib.error.URLError(TimeoutError()), 7), ((500, "text/plain", b"boom", {}), 7),
                      ((503, "application/json", b'{"code": "unavailable"}', {}), 6)):
        rc, e = run(no_id, err)
        assert rc == code and e["retry_safe"] is False and "duplicate" in e["hint"]
        rc, e = run(all_id, err)
        assert rc == code and "retry_safe" not in e and "hint" not in e
    rc, e = run(MD, urllib.error.URLError(TimeoutError()))  # a SPEC.md is always safe to re-run
    assert rc == 7 and "retry_safe" not in e


def test_dry_run_timeout_is_a_plain_network_error(env):
    env.use(Raw(error=urllib.error.URLError(TimeoutError())))
    rc, out, _ = env.go("import", env.text(MD), "--dry-run")
    assert rc == 1 and "network" in out and "maybe_applied" not in out
    env.use(Fake(error=(500, "text/plain", b"boom", {})))
    rc, out, _ = env.go("import", env.text(MD), "--dry-run")
    assert rc == 1 and "maybe_applied" not in out and '"status":500' in out
    env.use(Fake(error=(503, "application/json", b'{"code": "unavailable"}', {})))
    rc, out, _ = env.go("import", env.text(MD), "--dry-run")
    assert rc == 6 and "maybe_applied" not in out


def test_write_atomic_cleans_up_when_fdopen_or_an_interrupt_strikes(tmp_path, monkeypatch):
    closed = []
    real_close = os.close

    def bad_fdopen(fd, *a, **k):
        raise OSError(24, "too many open files")
    monkeypatch.setattr(cli.os, "fdopen", bad_fdopen)
    monkeypatch.setattr(cli.os, "close", lambda fd: (closed.append(fd), real_close(fd))[1])
    with pytest.raises(OSError):
        cli._write_atomic(str(tmp_path / "a.md"), b"x")
    assert closed and list(tmp_path.iterdir()) == []
    monkeypatch.undo()

    def interrupt(fd):
        raise KeyboardInterrupt
    monkeypatch.setattr(cli.os, "fsync", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli._write_atomic(str(tmp_path / "b.md"), b"x")
    assert list(tmp_path.iterdir()) == []


def test_stdout_failure_mutes_fd_1_when_it_is_real(env, monkeypatch):
    called = []
    monkeypatch.setattr(cli.os, "dup2", lambda a, b: called.append(b))

    class Buf:
        def write(self, b):
            raise OSError(28, "full")

    class Stdout:
        buffer = Buf()

        def fileno(self):
            return 1
    _export_env(env, b"# x\n")
    monkeypatch.setattr(sys, "stdout", Stdout())
    assert cli.main(["export"]) == 1 and called == [1]


# ------------------------------------------------------------------------- whoami --verify / ping (CCPLUGIN-64)
def _jwt(claims):
    import base64
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{b({'alg': 'none'})}.{b(claims)}.sigsecret"


class JTok(Tok):
    def __init__(self, claims):
        super().__init__()
        self.jwt = _jwt(claims)

    def token(self):
        return self.jwt


def _verify_env(env, claims, fake=None):
    t = JTok(claims)
    env.fake = fake or Fake()
    cli_client = lambda: (env.Cfg, client(env.fake, t))
    return t, cli_client


def test_verify_200_reports_identity_without_leaking_token(env, monkeypatch):
    t, mk = _verify_env(env, {"username": "alice", "cognito:groups": ["spec-readers", "spec-writers"], "sub": "SUBSECRET"})
    monkeypatch.setattr(cli, "_client", mk)
    rc, out, err = env.go("whoami", "--verify")
    v = json.loads(out)
    assert rc == 0 and v["project"] == "proj" and v["agent"] == "envagent"
    assert v["verify"] == {"auth": "token", "status": 200, "project_access": "read", "username": "alice",
                           "groups": ["spec-readers", "spec-writers"], "role": "writer", "membership": "readable"}
    assert [(r.get_method(), r.full_url) for r in env.fake.reqs] == [("GET", "https://api.example.test/api/v1/projects/proj")]
    for leak in (t.jwt, t.jwt.split(".")[1], t.jwt.split(".")[2], "SUBSECRET"):
        assert leak not in out and leak not in err
    rc2, out2, _ = env.go("ping")
    assert rc2 == 0 and json.loads(out2) == v


def test_verify_404_and_403(env, monkeypatch):
    _, mk = _verify_env(env, {"cognito:username": "bob", "cognito:groups": ["spec-readers"]},
                        Fake(error=(404, "application/json", b'{"code":"not_found","message":"nope"}', {})))
    monkeypatch.setattr(cli, "_client", mk)
    rc, out, _ = env.go("ping")
    v = json.loads(out)["verify"]
    assert rc == 1 and v["status"] == 404 and v["membership"] == "not_member_or_missing" and v["project_access"] == "none"
    assert v["username"] == "bob" and v["role"] == "reader" and "nope" not in out
    _, mk = _verify_env(env, {}, Fake(error=(403, "application/json", b'{"code":"forbidden"}', {})))
    monkeypatch.setattr(cli, "_client", mk)
    rc, out, _ = env.go("whoami", "--verify")
    v = json.loads(out)["verify"]
    assert rc == 1 and v["membership"] == "group_denied" and v["project_access"] == "forbidden" and v["role"] is None


def test_verify_auth_off_sends_no_authorization(env):
    rc, out, _ = env.go("whoami", "--verify")
    v = json.loads(out)["verify"]
    assert rc == 0 and v["auth"] == "off" and v["username"] is None and v["groups"] == [] and v["role"] is None
    assert "authorization" not in env.fake.last[2] and len(env.fake.reqs) == 1


def test_verify_drops_hostile_claims(env, monkeypatch):
    _, mk = _verify_env(env, {"username": "x" * 129, "cognito:username": "bad\nname",
                              "cognito:groups": ["spec-admins", "a b", 5, None, "y" * 129, "\x1b[31m"]})
    monkeypatch.setattr(cli, "_client", mk)
    v = json.loads(env.go("ping")[1])["verify"]
    assert v["username"] is None and v["groups"] == ["spec-admins"] and v["role"] == "admin"
    _, mk = _verify_env(env, {"username": 7, "cognito:groups": "spec-admins"})
    monkeypatch.setattr(cli, "_client", mk)
    v = json.loads(env.go("ping")[1])["verify"]
    assert v["username"] is None and v["groups"] == [] and v["role"] is None
    _, mk = _verify_env(env, {"cognito:groups": [f"g{i}" for i in range(40)] })
    monkeypatch.setattr(cli, "_client", mk)
    assert len(json.loads(env.go("ping")[1])["verify"]["groups"]) == 32


def test_verify_auth_error_and_other_errors_use_existing_handlers(env, monkeypatch):
    class Bad:
        def token(self):
            raise auth.AuthError("no creds")
        def invalidate(self):
            pass
    monkeypatch.setattr(cli, "_client", lambda: (env.Cfg, client(Fake(), Bad())))
    rc, out, _ = env.go("ping")
    assert rc == 1 and json.loads(out)["error"]["code"] == "auth"
    monkeypatch.setattr(cli, "_client", lambda: (env.Cfg, client(Fake(error=(503, "application/json", b"{}", {})))))
    rc, out, _ = env.go("whoami", "--verify")
    assert rc == 6 and "verify" not in json.loads(out)


def test_plain_whoami_still_sends_nothing(env):
    env.go("whoami")
    assert not env.fake.reqs


def test_verify_waf_html_403_is_exit_5_not_group_denied(env, monkeypatch):
    _, mk = _verify_env(env, {"username": "alice"},
                        Fake(error=(403, "text/html", b"<html>cloudflare blocked</html>", {})))
    monkeypatch.setattr(cli, "_client", mk)
    rc, out, _ = env.go("whoami", "--verify")
    assert rc == 5 and "group_denied" not in out and "verify" not in json.loads(out)


def test_verify_second_token_call_autherror_keeps_result(env, monkeypatch):
    class Twice(Tok):
        n = 0
        def token(self):
            Twice.n += 1
            if Twice.n > 1:
                raise auth.AuthError("remint failed")
            return _jwt({"username": "alice"})
    env.fake = Fake()
    monkeypatch.setattr(cli, "_client", lambda: (env.Cfg, client(env.fake, Twice())))
    rc, out, err = env.go("ping")
    v = json.loads(out)["verify"]
    assert rc == 0 and v["status"] == 200 and v["username"] is None and v["groups"] == [] and v["role"] is None
    assert "alice" not in out and "sigsecret" not in out + err


def test_verify_persistent_401_after_remint_errors_without_token(env, monkeypatch):
    t, mk = _verify_env(env, {"username": "alice", "sub": "SUBSECRET"},
                        Fake(error=(401, "application/json", b'{"code":"unauthorized"}', {})))
    monkeypatch.setattr(cli, "_client", mk)
    rc, out, err = env.go("ping")
    assert rc == 1 and len(env.fake.reqs) == 2 and t.inv == 1 and "verify" not in json.loads(out)
    for leak in (t.jwt, t.jwt.split(".")[1], "SUBSECRET"):
        assert leak not in out and leak not in err


def test_verify_network_error_exit_1(env, monkeypatch):
    def boom(req, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError())
    env.fake = boom
    monkeypatch.setattr(cli, "_client", lambda: (env.Cfg, client(boom)))
    rc, out, _ = env.go("whoami", "--verify")
    assert rc == 1 and json.loads(out)["error"]["code"] == "network"


def test_verify_keeps_global_agent_flag(env):
    rc, out, _ = env.go("--agent", "xagent", "whoami", "--verify")
    assert rc == 0 and json.loads(out)["agent"] == "xagent"


def test_verify_non_jwt_token_gives_null_identity(env, monkeypatch):
    class Junk(Tok):
        def token(self):
            return "not.@@@base64!!.x"
    env.fake = Fake()
    monkeypatch.setattr(cli, "_client", lambda: (env.Cfg, client(env.fake, Junk())))
    rc, out, _ = env.go("ping")
    v = json.loads(out)["verify"]
    assert rc == 0 and v["username"] is None and v["groups"] == [] and v["role"] is None
