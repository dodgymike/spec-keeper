"""CCPLUGIN-59: ``speckeeper enrol``. A fake opener and a temporary fake home: no network, no database, and the real
home is never touched."""
from __future__ import annotations

import http.client
import io
import json
import os
import stat
import urllib.error

import pytest

from tests.plugin import load_speckeeper

cli = load_speckeeper("cli")
enrol = load_speckeeper("enrol")
paths = load_speckeeper("paths")

TOKEN = "TOKENtokenTOKENtoken0123456789abcdefXYZ"
PASSWORD = "Pa55-w0rd-SECRETvalue!"
ACCESS = "eyJACCESSsecret.payload.sig"
REFRESH = "REFRESHsecretvalue"
SECRETS = (TOKEN, PASSWORD, ACCESS, REFRESH)
API = "https://api.spec.elasticninja.com"
PREVIEW = {"valid": True, "project_slug": "proj", "role": "writer", "agent_name": "alice", "expires_at": 1}
REDEEM = {"access_token": ACCESS, "refresh_token": REFRESH, "expires_in": 3600, "username": "alice.proj.1@x.internal",
          "password": PASSWORD, "client_id": "agentclient123", "region": "eu-west-1", "project_slug": "proj",
          "role": "writer", "api_base": API, "import_curl": "curl -H 'Authorization: Bearer " + ACCESS + "'",
          "next": ["save " + PASSWORD], "recipe": {"a": REFRESH}, "note": None}
sleeps: list = []


class _R(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(body)
        self.status, self.headers = status, {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Fake:
    """``script``: list of (url suffix, reply) consumed per call. reply = (status, dict|None[, headers]) or an
    exception instance to raise."""
    def __init__(self, *script):
        self.script, self.reqs, self.timeouts = list(script), [], []

    def __call__(self, req, timeout=None):
        self.reqs.append(req)
        self.timeouts.append(timeout)
        suffix, reply = self.script.pop(0)
        assert req.full_url.endswith(suffix), req.full_url
        if isinstance(reply, BaseException):
            raise reply
        status, d, *h = reply
        hdr = dict(h[0]) if h else {}
        body = json.dumps(d).encode() if d is not None else b""
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "x", {"Content-Type": "application/json", **hdr},
                                         io.BytesIO(body))
        return _R(status, body)

    def paths_called(self):
        return [r.full_url.rsplit("/", 1)[1] for r in self.reqs]


@pytest.fixture(autouse=True)
def _sigterm_isolated():
    import signal
    orig = signal.getsignal(signal.SIGTERM)
    sentinel = lambda *_: None  # noqa: E731
    signal.signal(signal.SIGTERM, sentinel)
    try:
        yield sentinel
        assert signal.getsignal(signal.SIGTERM) is sentinel, "enrol leaked its SIGTERM handler"
    finally:
        signal.signal(signal.SIGTERM, orig)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "proj", "api": API}))
    os.chmod(proj / ".claude" / "speckeeper.json", 0o644)
    monkeypatch.setattr(paths, "real_home", lambda: str(home))
    for v in ("SPECKEEPER_CREDENTIALS_FILE", "AGENT_CREDENTIALS_SECRET_ARN", "AGENT_CREDENTIALS_SECRET"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(proj))
    monkeypatch.chdir(proj)
    monkeypatch.setattr(enrol, "_sleep", lambda s: sleeps.append(s))
    sleeps.clear()
    invite = tmp_path / "invite.txt"
    invite.write_text("https://spec.example.test/enroll#token=" + TOKEN + "\n")
    return type("E", (), {"home": home, "proj": proj, "invite": str(invite), "tmp": tmp_path,
                          "target": paths.trusted_credentials_file()})


def go(monkeypatch, capsys, fake, *argv):
    monkeypatch.setattr(enrol, "_open", fake)
    rc = cli.main(["enrol", *argv])
    out, err = capsys.readouterr()
    for s in SECRETS:
        assert s not in out and s not in err, "secret leaked"
    return rc, out, err


def ok_fake():
    return Fake(("/preview", (200, PREVIEW)), ("/redeem", (201, REDEEM)))


def write_approvals(rec_by_origin):
    os.makedirs(os.path.dirname(paths.default_approvals_file()), mode=0o700, exist_ok=True)
    ap = paths.default_approvals_file()
    if os.path.exists(ap):
        os.unlink(ap)
    with open(os.open(ap, os.O_CREAT | os.O_WRONLY, 0o600), "w") as fh:
        json.dump({"origins": rec_by_origin}, fh)


def test_success_writes_exact_file_and_prints_no_secret(env, monkeypatch, capsys):
    f = ok_fake()
    rc, out, err = go(monkeypatch, capsys, f, env.invite)
    assert rc == 0
    assert json.loads(out)["enrolled"] == {"username": REDEEM["username"], "project_slug": "proj", "role": "writer",
                                           "credentials_file": env.target}
    assert json.load(open(env.target)) == {"username": REDEEM["username"], "password": PASSWORD,
                                           "client_id": "agentclient123", "region": "eu-west-1"}
    assert stat.S_IMODE(os.stat(env.target).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(env.target)).st_mode) == 0o700
    assert os.listdir(os.path.dirname(env.target)) == [os.path.basename(env.target)]  # temp unlinked
    assert f.paths_called() == ["preview", "redeem"]
    for r in f.reqs:
        h = {k.lower(): v for k, v in r.header_items()}
        assert "authorization" not in h and h["user-agent"] == "spec-keeper-cc-plugin"
        assert json.loads(r.data) == {"token": TOKEN}
        assert r.full_url.startswith(API + "/api/v1/agent-enrollments/")  # never the invite URL's host


def test_written_file_is_trusted_by_auth(env, monkeypatch, capsys):
    go(monkeypatch, capsys, ok_fake(), env.invite)
    c = load_speckeeper("auth").load_credentials({})
    assert c["_sources"]["region"] == "file" and c["client_id"] == "agentclient123"


def test_null_access_token_still_success(env, monkeypatch, capsys):
    d = dict(REDEEM, access_token=None, refresh_token=None, expires_in=None, note="sign in yourself")
    rc, _, _ = go(monkeypatch, capsys, Fake(("/preview", (200, PREVIEW)), ("/redeem", (201, d))), env.invite)
    assert rc == 0 and os.path.exists(env.target)


def test_bare_token_stdin_and_url_literal(env, monkeypatch, capsys):
    import sys
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(TOKEN.encode())))
    assert go(monkeypatch, capsys, ok_fake(), "-")[0] == 0
    os.unlink(env.target)
    assert go(monkeypatch, capsys, ok_fake(), "https://h.test/enroll#token=" + TOKEN)[0] == 0


@pytest.mark.parametrize("text", ["", "short", "https://h.test/enroll", "https://h.test/e#token=a&token=b",
                                  "two\nlines"])
def test_bad_invite_makes_no_request(env, monkeypatch, capsys, tmp_path, text):
    p = tmp_path / "bad.txt"
    p.write_text(text)
    f = Fake()
    rc, out, _ = go(monkeypatch, capsys, f, str(p))
    assert rc == 2 and f.reqs == [] and json.loads(out)["error"]["code"] == "bad_invite"


def test_refuses_plugin_secret_file_as_invite(env, monkeypatch, capsys):
    os.makedirs(os.path.dirname(env.target), mode=0o700)
    with open(env.target, "w") as fh:
        fh.write(TOKEN)
    f = Fake()
    monkeypatch.setattr(enrol, "_open", f)
    assert cli.main(["enrol", env.target]) == 2 and f.reqs == []
    capsys.readouterr()


def test_unapproved_origin_refused_before_network(env, monkeypatch, capsys):
    cfgf = env.proj / ".claude" / "speckeeper.json"
    cfgf.write_text(json.dumps({"project": "proj", "api": "https://evil.example.test"}))
    f = Fake()
    rc, out, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 2 and f.reqs == [] and json.loads(out)["error"]["code"] == "origin"
    cfgf.write_text(json.dumps({"project": "proj", "api": "http://localhost:8080"}))
    assert go(monkeypatch, capsys, f, env.invite)[0] == 2 and f.reqs == []


def test_approved_origin_without_region_pin_refused(env, monkeypatch, capsys):
    write_approvals({"https://spec.example.test": {}})
    (env.proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "proj",
                                                                      "api": "https://spec.example.test"}))
    f = Fake()
    rc, out, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 2 and f.reqs == [] and "pin" in json.loads(out)["error"]["message"]


def test_existing_target_never_overwritten(env, monkeypatch, capsys):
    os.makedirs(os.path.dirname(env.target), mode=0o700)
    open(env.target, "w").write("old")
    f = Fake()
    rc, out, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 2 and f.reqs == [] and open(env.target).read() == "old"


def test_loose_parent_dir_refused(env, monkeypatch, capsys):
    os.makedirs(os.path.dirname(env.target))
    os.chmod(os.path.dirname(env.target), 0o755)
    f = Fake()
    assert go(monkeypatch, capsys, f, env.invite)[0] == 2 and f.reqs == []


def test_no_config_is_usage(env, monkeypatch, capsys):
    os.unlink(env.proj / ".claude" / "speckeeper.json")
    assert go(monkeypatch, capsys, Fake(), env.invite)[0] == 2


@pytest.mark.parametrize("pv,code", [({"valid": False}, "invalid_token"),
                                     (dict(PREVIEW, project_slug="other"), "wrong_project"),
                                     (dict(PREVIEW, role="admin"), "admin_role"),
                                     (dict(PREVIEW, role="root"), "bad_preview")])
def test_preview_refusals_never_redeem(env, monkeypatch, capsys, pv, code):
    f = Fake(("/preview", (200, pv)))
    rc, out, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 2 and json.loads(out)["error"]["code"] == code and f.paths_called() == ["preview"]
    assert not os.path.exists(env.target)
    assert os.listdir(os.path.dirname(env.target)) == []  # the pre-flight temp is unlinked on every refusal


def test_admin_allowed_with_flag(env, monkeypatch, capsys):
    f = Fake(("/preview", (200, dict(PREVIEW, role="admin"))), ("/redeem", (201, dict(REDEEM, role="admin"))))
    assert go(monkeypatch, capsys, f, env.invite, "--allow-admin")[0] == 0


def test_preview_503_then_429_retried_with_retry_after_then_ok(env, monkeypatch, capsys):
    f = Fake(("/preview", (503, None)), ("/preview", (429, {}, {"Retry-After": "7"})), ("/preview", (200, PREVIEW)),
             ("/redeem", (201, REDEEM)))
    assert go(monkeypatch, capsys, f, env.invite)[0] == 0
    assert sleeps == [1.0, 7.0] and f.paths_called().count("redeem") == 1


def test_retry_after_capped(env, monkeypatch, capsys):
    f = Fake(("/preview", (429, {}, {"Retry-After": "9999"})), ("/preview", (200, PREVIEW)),
             ("/redeem", (201, REDEEM)))
    go(monkeypatch, capsys, f, env.invite)
    assert sleeps == [30.0]


def test_preview_503_exhausted_is_exit_6_and_never_redeems(env, monkeypatch, capsys):
    f = Fake(*[("/preview", (503, None))] * 3)
    rc, _, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 6 and f.paths_called() == ["preview"] * 3 and not os.path.exists(env.target)


def test_preview_501_is_exit_1(env, monkeypatch, capsys):
    assert go(monkeypatch, capsys, Fake(("/preview", (501, None))), env.invite)[0] == 1


APP_503 = {"code": 503, "status": "Service Unavailable", "message": enrol.APP_503}


@pytest.mark.parametrize("status,body,rc", [(503, APP_503, 6), (429, {"code": "x"}, 6), (400, {"code": "x"}, 4),
                                            (501, {"code": "x"}, 1), (500, {"code": "x"}, 7),
                                            (502, {"code": "x"}, 7),
                                            (503, {"message": "Service Unavailable"}, 7),  # a gateway, maybe after the burn
                                            (503, None, 7)])
def test_redeem_error_statuses_are_never_retried(env, monkeypatch, capsys, status, body, rc):
    f = Fake(("/preview", (200, PREVIEW)), ("/redeem", (status, body, {"Retry-After": "3"})))
    r, _, _ = go(monkeypatch, capsys, f, env.invite)
    assert r == rc and f.paths_called() == ["preview", "redeem"] and sleeps == []
    assert not os.path.exists(env.target)


def test_redeem_timeout_is_exit_7_and_not_retried(env, monkeypatch, capsys):
    f = Fake(("/preview", (200, PREVIEW)), ("/redeem", TimeoutError("t")))
    rc, out, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 7 and f.paths_called() == ["preview", "redeem"] and "SPENT" in out


def test_redeem_connection_refused_means_not_sent(env, monkeypatch, capsys):
    f = Fake(("/preview", (200, PREVIEW)), ("/redeem", urllib.error.URLError(ConnectionRefusedError())))
    assert go(monkeypatch, capsys, f, env.invite)[0] == 1


def test_redeem_non_json_2xx_is_exit_7(env, monkeypatch, capsys):
    class Odd(Fake):
        def __call__(self, req, timeout=None):
            if req.full_url.endswith("/preview"):
                return super().__call__(req, timeout)
            return _R(201, b"<html>")
    assert go(monkeypatch, capsys, Odd(("/preview", (200, PREVIEW))), env.invite)[0] == 7


@pytest.mark.parametrize("patch", [{"region": "us-east-1"}, {"project_slug": "other"}, {"role": "admin"},
                                   {"password": ""}, {"client_id": "bad id"}])
def test_redeemed_mismatch_writes_nothing(env, monkeypatch, capsys, patch):
    f = Fake(("/preview", (200, PREVIEW)), ("/redeem", (201, dict(REDEEM, **patch))))
    rc, _, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 7 and not os.path.exists(env.target)
    assert os.listdir(os.path.dirname(env.target)) == []


def test_pinned_client_id_must_match(env, monkeypatch, capsys):
    write_approvals({API: {"client_id": "pinnedclient1"}})
    assert go(monkeypatch, capsys, ok_fake(), env.invite)[0] == 7
    assert not os.path.exists(env.target)
    write_approvals({API: {"client_id": "agentclient123"}})
    assert go(monkeypatch, capsys, ok_fake(), env.invite)[0] == 0


def _link_fails_after_probe(monkeypatch):
    real, n = os.link, [0]

    def boom(*a, **k):
        n[0] += 1
        if n[0] == 1:  # the pre-flight probe must work
            return real(*a, **k)
        raise OSError(1, "no")
    monkeypatch.setattr(os, "link", boom)


def test_link_failure_keeps_0600_recovery_file_without_printing_it(env, monkeypatch, capsys):
    _link_fails_after_probe(monkeypatch)
    rc, out, _ = go(monkeypatch, capsys, ok_fake(), env.invite)
    e = json.loads(out)["error"]
    assert rc == 7 and e["code"] == "saved_elsewhere" and not os.path.exists(env.target)
    rec = e["recovery_file"]
    assert stat.S_IMODE(os.stat(rec).st_mode) == 0o600 and json.load(open(rec))["password"] == PASSWORD
    assert os.path.basename(rec).endswith("." + os.path.basename(env.target))  # named so the guard covers it


def test_write_failure_reports_loss_and_leaves_no_temp(env, monkeypatch, capsys):
    d = os.path.dirname(env.target)

    def boom(fd, data):
        raise OSError(28, "full")
    monkeypatch.setattr(os, "write", boom)
    rc, out, _ = go(monkeypatch, capsys, ok_fake(), env.invite)
    e = json.loads(out)["error"]
    assert rc == 7 and e["code"] == "not_saved" and "password is lost" in e["message"]
    assert os.listdir(d) == []


def test_fsync_failure_still_links(env, monkeypatch, capsys):
    def boom(fd):
        raise OSError(5, "io")
    monkeypatch.setattr(os, "fsync", boom)
    rc, _, _ = go(monkeypatch, capsys, ok_fake(), env.invite)
    assert rc == 0 and json.load(open(env.target))["password"] == PASSWORD
    assert os.listdir(os.path.dirname(env.target)) == [os.path.basename(env.target)]


def test_dir_is_fsynced_after_link_before_unlink_and_again_after(env, monkeypatch, capsys):
    events = []
    rl, ru, rf = os.link, os.unlink, os.fsync

    def link(*a, **k):
        events.append("link")
        return rl(*a, **k)

    def unlink(*a, **k):
        events.append("unlink")
        return ru(*a, **k)

    def fsync(fd):
        events.append("fsync_dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync_file")
        return rf(fd)
    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "fsync", fsync)
    assert go(monkeypatch, capsys, ok_fake(), env.invite)[0] == 0
    assert events[-5:] == ["fsync_file", "link", "fsync_dir", "unlink", "fsync_dir"]


def test_leftover_warning_only_when_the_unlink_itself_fails(env, monkeypatch, capsys):
    ru, rf = os.unlink, os.fsync
    state = {"dirs": 0}

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            state["dirs"] += 1
            if state["dirs"] == 2:  # the second dir fsync fails; the unlink worked
                raise OSError(5, "io")
        return rf(fd)
    monkeypatch.setattr(os, "fsync", fsync)
    rc, _, err = go(monkeypatch, capsys, ok_fake(), env.invite)
    assert rc == 0 and "leftover" not in err
    os.unlink(env.target)
    monkeypatch.setattr(os, "fsync", rf)
    calls = [0]

    def unlink(name, *a, **k):
        calls[0] += 1
        if calls[0] > 1:  # the pre-flight probe unlink works; the post-link one fails
            raise OSError(1, "no")
        return ru(name, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    rc, _, err = go(monkeypatch, capsys, ok_fake(), env.invite)
    assert rc == 0 and "leftover" in err


def test_race_target_created_after_preflight_is_not_clobbered(env, monkeypatch, capsys):
    real = enrol._Stage.write_and_link

    def racing(self, payload):
        open(env.target, "w").write("mine")
        return real(self, payload)
    monkeypatch.setattr(enrol._Stage, "write_and_link", racing)
    rc, out, _ = go(monkeypatch, capsys, ok_fake(), env.invite)
    assert rc == 7 and open(env.target).read() == "mine"
    assert json.loads(out)["error"]["code"] == "saved_elsewhere"


def test_env_credential_source_warns_without_secret(env, monkeypatch, capsys):
    monkeypatch.setenv("SPECKEEPER_CREDENTIALS_FILE", str(env.tmp / "elsewhere.json"))
    rc, _, err = go(monkeypatch, capsys, ok_fake(), env.invite)
    assert rc == 0 and "environment" in err and os.path.exists(env.target)  # still writes the trusted one


def test_waf_block_is_exit_5(env, monkeypatch, capsys):
    e = urllib.error.HTTPError(API, 403, "x", {"Content-Type": "text/html"}, io.BytesIO(b"<html>cloudflare"))
    assert go(monkeypatch, capsys, Fake(("/preview", e)), env.invite)[0] == 5


def test_preview_500_is_not_retried(env, monkeypatch, capsys):
    f = Fake(("/preview", (500, None)))
    rc, out, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 1 and f.paths_called() == ["preview"] and json.loads(out)["error"]["code"] == "preview_failed"


def test_unwritable_dir_exits_2_before_any_request(env, monkeypatch, capsys):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    d = os.path.dirname(env.target)
    os.makedirs(d, mode=0o700)
    os.chmod(d, 0o500)
    try:
        f = Fake()
        rc, out, _ = go(monkeypatch, capsys, f, env.invite)
    finally:
        os.chmod(d, 0o700)
    assert rc == 2 and f.reqs == [] and json.loads(out)["error"]["code"] == "preflight"
    assert os.listdir(d) == []


def test_no_hardlink_support_exits_2_before_any_request(env, monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError(1, "not permitted")
    monkeypatch.setattr(os, "link", boom)
    f = Fake()
    rc, out, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 2 and f.reqs == [] and os.listdir(os.path.dirname(env.target)) == []


def test_temp_file_exists_and_is_open_before_the_first_request(env, monkeypatch, capsys):
    seen = []

    class Spy(Fake):
        def __call__(self, req, timeout=None):
            seen.append(sorted(os.listdir(os.path.dirname(env.target))))
            return super().__call__(req, timeout)
    go(monkeypatch, capsys, Spy(("/preview", (200, PREVIEW)), ("/redeem", (201, REDEEM))), env.invite)
    assert len(seen[0]) == 1 and seen[0][0].endswith("." + os.path.basename(env.target))


def test_recovery_file_is_denied_by_the_guard_and_refused_as_text(env, monkeypatch, capsys):
    _link_fails_after_probe(monkeypatch)
    rc, out, _ = go(monkeypatch, capsys, ok_fake(), env.invite)
    rec = json.loads(out)["error"]["recovery_file"]
    guard = load_speckeeper("guard")
    lst = guard.guarded_paths(os.path.join(str(env.tmp), "data"), env.target)
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": rec}}
    assert guard.check(payload, lst) == guard.REASON
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "mv " + rec + " x"}}
    assert guard.check(payload, lst) == guard.REASON
    with pytest.raises(cli._Usage):
        cli._read_text(rec)
    sibling = os.path.join(os.path.dirname(rec), "." + "ab" * 8 + "." + os.path.basename(env.target))
    with open(sibling, "w") as fh:  # another enrol temp name in that directory is refused too
        fh.write("x")
    with pytest.raises(cli._Usage):
        cli._read_text(sibling)


def test_enrol_opener_ignores_proxy_and_ca_environment(monkeypatch, tmp_path):
    import ssl
    import urllib.request
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "evil.pem"))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    vp = ssl.get_default_verify_paths()
    seen = {}
    real = ssl.create_default_context

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)
    monkeypatch.setattr(ssl, "create_default_context", spy)
    op = enrol._build_opener()
    proxies = [h for h in op.handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert all(h.proxies == {} for h in proxies)  # an empty ProxyHandler registers nothing; the env-reading default is gone
    assert seen.get("cafile") in (vp.openssl_cafile, None) or seen.get("cafile", "").startswith("/etc/")
    assert seen.get("cafile") != str(tmp_path / "evil.pem") and seen.get("capath") != str(tmp_path)
    assert seen.get("cafile") or seen.get("capath")  # never the env-honouring default
    https = [h for h in op.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(https) == 1 and https[0]._context.verify_mode == ssl.CERT_REQUIRED and https[0]._context.check_hostname


def test_no_ca_bundle_refuses_at_exit_2_never_unverified(env, monkeypatch, capsys):
    import ssl

    class VP:
        openssl_cafile, openssl_capath = "/nonexistent/x", "/nonexistent/y"
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: VP)
    monkeypatch.setattr(enrol, "_CA_FALLBACKS", ())
    monkeypatch.setattr(enrol, "_open", None)
    rc = cli.main(["enrol", env.invite])
    assert rc == 2 and json.loads(capsys.readouterr().out)["error"]["code"] == "preflight"


def test_redeem_uses_the_longer_timeout(env, monkeypatch, capsys):
    f = ok_fake()
    go(monkeypatch, capsys, f, env.invite)
    assert f.timeouts == [enrol.TIMEOUT, 35.0]


def test_preview_budget_stops_retries(env, monkeypatch, capsys):
    monkeypatch.setattr(enrol, "PREVIEW_BUDGET", 5.0)
    f = Fake(("/preview", (429, {}, {"Retry-After": "7"})))
    rc, _, _ = go(monkeypatch, capsys, f, env.invite)
    assert rc == 6 and f.paths_called() == ["preview"] and sleeps == []


def test_unreadable_invite_is_a_json_bad_invite(env, monkeypatch, capsys):
    rc, out, _ = go(monkeypatch, capsys, Fake(), str(env.tmp / "missing.txt"))
    assert rc == 2 and json.loads(out)["error"]["code"] == "bad_invite"


@pytest.mark.parametrize("var", ["AGENT_PASSWORD", "COGNITO_CLIENT_ID", "COGNITO_REGION"])
def test_single_field_overrides_warn(env, monkeypatch, capsys, var):
    monkeypatch.setenv(var, "x")
    rc, _, err = go(monkeypatch, capsys, ok_fake(), env.invite)
    assert rc == 0 and "environment" in err


def _after_preview(env, monkeypatch, capsys, exc):
    class Boom(Fake):
        def __call__(self, req, timeout=None):
            if req.full_url.endswith("/redeem"):
                self.reqs.append(req)
                raise exc
            return super().__call__(req, timeout)
    f = Boom(("/preview", (200, PREVIEW)))
    rc, out, err = go(monkeypatch, capsys, f, env.invite)
    return rc, out, err, f


@pytest.mark.parametrize("exc", [http.client.IncompleteRead(b"x"), RecursionError(), RuntimeError("PW " + PASSWORD),
                                 KeyboardInterrupt()])
def test_unexpected_exception_after_redeem_is_fixed_exit_7(env, monkeypatch, capsys, exc):
    rc, out, err, f = _after_preview(env, monkeypatch, capsys, exc)
    assert rc == 7 and json.loads(out)["error"]["code"] == "maybe_spent" and "Traceback" not in err
    assert f.paths_called() == ["preview", "redeem"] and os.listdir(os.path.dirname(env.target)) == []


def test_cut_short_error_body_after_redeem_is_exit_7(env, monkeypatch, capsys):
    class Bad(io.BytesIO):
        def read(self, n=-1):
            raise http.client.IncompleteRead(b"")
    e = urllib.error.HTTPError(API, 502, "x", {"Content-Type": "application/json"}, Bad())
    rc, out, _, _ = _after_preview(env, monkeypatch, capsys, e)
    assert rc == 7 and json.loads(out)["error"]["code"] == "maybe_spent"


def test_deeply_nested_json_after_redeem_is_exit_7(env, monkeypatch, capsys):
    class Deep(Fake):
        def __call__(self, req, timeout=None):
            if req.full_url.endswith("/redeem"):
                return _R(201, b"[" * 100000)
            return super().__call__(req, timeout)
    rc, out, _ = go(monkeypatch, capsys, Deep(("/preview", (200, PREVIEW))), env.invite)
    assert rc == 7 and json.loads(out)["error"]["code"] == "maybe_spent"


def test_sigterm_after_redeem_is_fixed_exit_7_and_handler_restored(env, monkeypatch, capsys):
    import signal
    prev = signal.getsignal(signal.SIGTERM)

    class Term(Fake):
        def __call__(self, req, timeout=None):
            if req.full_url.endswith("/redeem"):
                signal.raise_signal(signal.SIGTERM)
            return super().__call__(req, timeout)
    rc, out, err = go(monkeypatch, capsys, Term(("/preview", (200, PREVIEW))), env.invite)
    assert rc == 7 and json.loads(out)["error"]["code"] == "maybe_spent" and "Traceback" not in err
    assert signal.getsignal(signal.SIGTERM) == prev
    assert os.listdir(os.path.dirname(env.target)) == []


def test_internal_error_before_redeem_is_exit_1(env, monkeypatch, capsys):
    monkeypatch.setattr(enrol, "_preview", lambda *a: (_ for _ in ()).throw(ValueError("PW " + PASSWORD)))
    rc, out, err = go(monkeypatch, capsys, Fake(), env.invite)
    assert rc == 1 and json.loads(out)["error"]["code"] == "internal"
    assert os.listdir(os.path.dirname(env.target)) == []


def test_nothing_is_written_outside_the_fake_home(env, monkeypatch, capsys):
    def snapshot():
        return sorted(str(p.relative_to(env.tmp)) for p in env.tmp.rglob("*"))
    before = set(snapshot())
    assert go(monkeypatch, capsys, ok_fake(), env.invite)[0] == 0
    new = set(snapshot()) - before
    assert new and all(p == "home" or p.startswith("home" + os.sep) for p in new), new


def test_interrupt_on_post_link_unlink_is_success_exit_0(env, monkeypatch, capsys):
    ru, calls = os.unlink, [0]

    def unlink(name, *a, **k):
        calls[0] += 1
        if calls[0] > 1:  # the probe unlink worked; the temp unlink after the real link is interrupted
            raise KeyboardInterrupt
        return ru(name, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    rc, out, err = go(monkeypatch, capsys, ok_fake(), env.invite)
    assert rc == 0 and json.loads(out)["enrolled"]["username"] == REDEEM["username"]
    assert "temp file may remain" in err and json.load(open(env.target))["password"] == PASSWORD


def test_interrupt_between_link_return_and_flag_is_still_success(env, monkeypatch, capsys):
    rl, n = os.link, [0]

    def link(*a, **k):
        n[0] += 1
        r = rl(*a, **k)
        if n[0] == 2:
            raise KeyboardInterrupt  # the real link happened, but the caller never saw it return
        return r
    monkeypatch.setattr(os, "link", link)
    rc, out, _ = go(monkeypatch, capsys, ok_fake(), env.invite)
    assert rc == 0 and "enrolled" in json.loads(out) and os.path.exists(env.target)


def test_interrupt_on_the_real_link_gives_recovery_file(env, monkeypatch, capsys):
    rl, n = os.link, [0]

    def link(*a, **k):
        n[0] += 1
        if n[0] == 1:
            return rl(*a, **k)
        raise KeyboardInterrupt
    monkeypatch.setattr(os, "link", link)
    rc, out, _ = go(monkeypatch, capsys, ok_fake(), env.invite)
    e = json.loads(out)["error"]
    assert rc == 7 and e["code"] == "saved_elsewhere" and not os.path.exists(env.target)
    assert stat.S_IMODE(os.stat(e["recovery_file"]).st_mode) == 0o600


def test_interrupt_during_stage_creation_leaves_no_temp(env, monkeypatch, capsys):
    rf = os.fchmod

    def boom(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(os, "fchmod", boom)
    with pytest.raises(KeyboardInterrupt):
        enrol._Stage(env.target)
    monkeypatch.setattr(os, "fchmod", rf)
    assert os.listdir(os.path.dirname(env.target)) == []


def test_interrupt_during_probe_unlink_removes_the_probe_name(env, monkeypatch, capsys):
    ru = os.unlink

    def unlink(name, *a, **k):
        if not unlink.done:
            unlink.done = True
            raise KeyboardInterrupt
        return ru(name, *a, **k)
    unlink.done = False
    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(KeyboardInterrupt):
        enrol._Stage(env.target)
    assert os.listdir(os.path.dirname(env.target)) == []


def test_hard_link_to_credentials_dir_file_is_refused_as_text(env, monkeypatch, capsys):
    _link_fails_after_probe(monkeypatch)
    rc, out, _ = go(monkeypatch, capsys, ok_fake(), env.invite)
    rec = json.loads(out)["error"]["recovery_file"]
    outside = str(env.tmp / "elsewhere.txt")
    import posix
    posix.link(rec, outside)  # the real link, not the patched one
    with pytest.raises(cli._Usage):
        cli._read_text(outside)
