"""CCPLUGIN-7 gate (test-engineer): the lock bodies and quoting, the retry-safety surface (Idempotency-Key, exit 7),
response sanitising, the text-file reader, intents, the replayed complete, _emit and the anchored nonce. No network:
a scripted opener stands in for the server (the round trips against the real app stay in test_cli.py)."""
from __future__ import annotations

import http.client
import io
import json
import os
import socket
import ssl
import urllib.error

import pytest

from tests.plugin import load_speckeeper

api = load_speckeeper("api")
cli = load_speckeeper("cli")
binding = load_speckeeper("binding")
paths = load_speckeeper("paths")

TID = "00000000-0000-4000-8000-0000000000e1"


class _Resp(io.BytesIO):
    def __init__(self, body=b"{}", status=200):
        super().__init__(body)
        self.status, self.headers = status, {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def _http_error(req, status, body=b"{}", ctype="application/json", headers=None):
    return urllib.error.HTTPError(req.full_url, status, "x", dict({"Content-Type": ctype}, **(headers or {})),
                                  io.BytesIO(body))


class Script:
    """An opener that records every request and answers from ``handler(req) -> body bytes | Exception``."""

    def __init__(self, handler=None):
        self.reqs, self.timeouts, self.handler = [], [], handler or (lambda req: b"{}")

    def __call__(self, req, timeout=None):
        self.reqs.append(req)
        self.timeouts.append(timeout)
        out = self.handler(req)
        if isinstance(out, BaseException):
            raise out
        if isinstance(out, tuple):
            return _Resp(*out)
        return _Resp(out)

    @property
    def last(self):
        return self.reqs[-1]

    def body(self, i=-1):
        return json.loads(self.reqs[i].data)

    def header(self, name, i=-1):
        return self.reqs[i].get_header(name.capitalize())


def _client(op):
    return api.Client("https://api.example.test", "p", None, op)


@pytest.fixture
def cli_with(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("SPECKEEPER_AGENT", "fixture-agent")
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", "00000000-0000-4000-8000-00000000a001")

    def make(op):
        class Cfg:
            api, project, path = "https://api.example.test", "p", "/fixture/x"
        monkeypatch.setattr(cli, "_client", lambda: (Cfg, api.Client(Cfg.api, "p", None, op)))

        def go(*argv):
            rc = cli.main(list(argv))
            o = capsys.readouterr()
            return rc, o.out, o.err
        return go
    return make


def _task(**kw):
    return json.dumps(dict({"public_id": TID, "title": "t", "status": "in_progress", "owner": "fixture-agent",
                            "version": 2}, **kw)).encode()


def _pending(tmp_path, nonce):
    return json.loads((tmp_path / "data" / "pending" / (nonce + ".json")).read_text())


def _nonce(text):
    m = binding.NONCE_RX.search(text)
    return m.group(1) if m else None


# ------------------------------------------------------------------------------------- lock bodies, URLs
def test_lock_acquire_sends_exactly_what_it_was_given():
    op = Script()
    c = _client(op)
    c.lock_acquire("deploy:x", "h")
    assert op.body() == {"resource": "deploy:x", "holder": "h"} and op.last.full_url.endswith("/locks")
    c.lock_acquire("deploy:x", "h", ttl_seconds=0, note="")  # falsy-but-given values are still sent
    assert op.body() == {"resource": "deploy:x", "holder": "h", "ttl_seconds": 0, "note": ""}
    c.lock_acquire("deploy:x", "h", ttl_seconds=90, note="why")
    assert op.body() == {"resource": "deploy:x", "holder": "h", "ttl_seconds": 90, "note": "why"}


def test_lock_renew_and_release_bodies_and_paths():
    op = Script()
    c = _client(op)
    c.lock_renew("deploy:x", 7, "h")
    assert op.body() == {"fence": 7, "holder": "h"} and op.last.full_url.endswith("/locks/deploy:x/renew")
    c.lock_renew("deploy:x", 7, "h", ttl_seconds=0)
    assert op.body() == {"fence": 7, "holder": "h", "ttl_seconds": 0}
    c.lock_renew("deploy:x", 7, "h", ttl_seconds=60)
    assert op.body()["ttl_seconds"] == 60
    assert c.lock_release("deploy:x", 7, "h") is None
    assert op.body() == {"fence": 7, "holder": "h"} and op.last.full_url.endswith("/locks/deploy:x/release")
    assert op.last.get_method() == "POST"


def test_lock_resource_quoting_keeps_the_safe_set_and_encodes_the_rest():
    op = Script()
    c = _client(op)
    c.lock_release("path:a/b@c=d,e+f-g._~h", 1, "h")
    assert op.last.full_url.endswith("/locks/path:a/b@c=d,e+f-g._~h/release")
    c.lock_release('x%y"z<>|\\^`{}[]!$&\'()*;', 1, "h")
    tail = op.last.full_url.split("/locks/", 1)[1].rsplit("/release", 1)[0]
    assert tail == "x%25y%22z%3C%3E%7C%5C%5E%60%7B%7D%5B%5D%21%24%26%27%28%29%2A%3B"


@pytest.mark.parametrize("bad", ["a\nb", "a\tb", "a\x7fb", "x" * 501, "/x", "a?b", "a#b", "a b", "é"])
def test_every_lock_verb_validates_the_resource_before_sending(bad):
    c = _client(Script(lambda r: pytest.fail("sent")))
    for call in (lambda: c.lock_acquire(bad, "h"), lambda: c.lock_renew(bad, 1, "h"),
                 lambda: c.lock_release(bad, 1, "h")):
        with pytest.raises(ValueError):
            call()


@pytest.mark.parametrize("ok", ["x", "a/b", "x" * 500, "a!~z", "a:b"])
def test_a_valid_lock_resource_is_accepted(ok):
    assert _client(Script()).lock_acquire(ok, "h") == {}


def test_a_non_string_resource_is_refused():
    with pytest.raises(ValueError):
        _client(Script()).lock_acquire(None, "h")


# ------------------------------------------------------------------------- the CLI lock verbs (bodies)
def test_cli_lock_verbs_send_the_agent_fence_ttl_and_note(cli_with, tmp_path):
    op = Script()
    go = cli_with(op)
    note = tmp_path / "n.txt"
    note.write_text("deploying")
    rc, out, _ = go("lock", "acquire", "deploy:z", "--ttl", "120", "--note-file", str(note))
    assert rc == 0 and json.loads(out) == {"lock": {}}
    assert op.body() == {"resource": "deploy:z", "holder": "fixture-agent", "ttl_seconds": 120, "note": "deploying"}
    rc, out, _ = go("lock", "renew", "deploy:z", "--fence", "9", "--ttl", "30")
    assert rc == 0 and op.body() == {"fence": 9, "holder": "fixture-agent", "ttl_seconds": 30}
    rc, out, _ = go("lock", "renew", "deploy:z", "--fence", "9")
    assert "ttl_seconds" not in op.body()
    rc, out, _ = go("lock", "release", "deploy:z", "--fence", "9")
    assert rc == 0 and json.loads(out) == {"released": {"resource": "deploy:z", "fence": 9}}
    assert op.body() == {"fence": 9, "holder": "fixture-agent"}
    rc, out, _ = go("lock", "acquire", "deploy:z")
    assert op.body() == {"resource": "deploy:z", "holder": "fixture-agent"}


def test_cli_lock_with_a_bad_resource_is_a_json_usage_error(cli_with):
    go = cli_with(Script(lambda r: pytest.fail("sent")))
    rc, out, _ = go("lock", "acquire", "/abs")
    assert rc == 2 and json.loads(out)["error"]["code"] == "invalid"


# ------------------------------------------------------------------------------- Idempotency-Key
def test_claim_and_reserve_send_the_key_they_print_and_a_fresh_one_each_run(cli_with):
    op = Script(lambda r: _task() if "claim-next" in r.full_url else b'{"value": 3}')
    go = cli_with(op)
    keys = []
    for argv in (("claim-next",), ("claim-next",), ("reserve", "migration"), ("reserve", "migration")):
        rc, out, _ = go(*argv)
        assert rc == 0
        k = json.loads(out.splitlines()[0])["idempotency_key"]
        assert op.header("Idempotency-Key") == k and len(k) == 32 and int(k, 16) >= 0
        keys.append(k)
    assert len(set(keys)) == 4


def test_a_given_key_is_sent_unchanged(cli_with):
    op = Script(lambda r: _task() if "claim-next" in r.full_url else b'{"value": 3}')
    go = cli_with(op)
    k = "retry-key_0123456789"
    for argv in (("claim-next",), ("reserve", "migration")):
        rc, out, _ = go(*argv, "--idempotency-key", k)
        assert rc == 0 and op.header("Idempotency-Key") == k and json.loads(out.splitlines()[0])["idempotency_key"] == k


@pytest.mark.parametrize("key,ok", [("a" * 7, False), ("a" * 8, True), ("a" * 128, True), ("a" * 129, False),
                                    ("has space1", False), ("bang!bang!", False), ("new\nline12", False),
                                    ("é" * 8, False), ("ok-_AZ09", True), ("", True)])
@pytest.mark.parametrize("verb", [("claim-next",), ("reserve", "migration")])
def test_the_idempotency_key_flag_is_validated_before_anything_is_sent(cli_with, verb, key, ok):
    op = Script(lambda r: _task() if "claim-next" in r.full_url else b'{"value": 3}')
    rc, out, err = cli_with(op)(*verb, "--idempotency-key", key)
    if ok:
        assert rc == 0 and len(op.reqs) == 1
    else:
        assert rc == 2 and op.reqs == [] and "idempotency-key" in err


@pytest.mark.parametrize("status,rc_want", [(409, 4), (412, 4), (503, 6), (500, 7)])
@pytest.mark.parametrize("verb", [("claim-next",), ("reserve", "migration")])
def test_an_error_still_prints_the_key_so_the_retry_can_reuse_it(cli_with, verb, status, rc_want):
    go = cli_with(Script(lambda r: _http_error(r, status, b'{"code": "boom"}')))
    rc, out, _ = go(*verb)
    d = json.loads(out)
    # a write's 5xx other than 503 "may have been applied" (reliability gate): its code says so
    assert rc == rc_want and len(d["idempotency_key"]) == 32
    assert d["error"]["code"] == ("maybe_applied" if status == 500 else "boom")


@pytest.mark.parametrize("verb", [("claim-next",), ("reserve", "migration")])
def test_a_lost_answer_prints_the_key_and_exits_7(cli_with, verb):
    go = cli_with(Script(lambda r: TimeoutError("read timed out")))
    rc, out, _ = go(*verb, "--idempotency-key", "retry-key_0123456789")
    d = json.loads(out)
    assert rc == 7 and d["idempotency_key"] == "retry-key_0123456789" and d["error"]["code"] == "maybe_applied"


def test_an_empty_claim_prints_its_key_exits_3_and_writes_no_intent(cli_with, tmp_path):
    go = cli_with(Script(lambda r: (b"", 204)))
    rc, out, err = go("claim-next")
    assert rc == 3 and len(json.loads(out)["idempotency_key"]) == 32 and _nonce(out + err) is None
    assert not (tmp_path / "data" / "pending").exists()


def test_other_verbs_send_no_idempotency_key(cli_with):
    op = Script(lambda r: _task())
    go = cli_with(op)
    for argv in (("renew", TID), ("release", TID), ("complete", TID, "--commit", "abc1234")):
        go(*argv)
        assert op.header("Idempotency-Key") is None


def test_claim_and_reserve_bodies_carry_the_agent_and_filters(cli_with):
    op = Script(lambda r: _task() if "claim-next" in r.full_url else b'{"value": 3}')
    go = cli_with(op)
    go("claim-next", "--epic", "E1", "--priority-max", "P1", "--lease-ttl", "600")
    assert op.body() == {"agent": "fixture-agent", "epic": "E1", "priority_max": "P1", "lease_ttl": 600}
    go("claim-next")
    assert op.body() == {"agent": "fixture-agent"}
    go("reserve", "migration")
    assert op.body() == {"namespace": "migration", "reserved_by": "fixture-agent"}


# ------------------------------------------------------ _not_sent / _maybe_applied / exit 7 / MAX+1
@pytest.mark.parametrize("reason,want", [
    (socket.gaierror(-2, "nx"), True), (ConnectionRefusedError(111, "r"), True),
    (OSError(101, "unreachable"), True), (OSError(111, "refused"), True), (OSError(113, "no route"), True),
    (OSError(110, "timed out"), False), (OSError(104, "reset"), False), (ConnectionResetError(104, "r"), False),
    (BrokenPipeError(32, "p"), False), (TimeoutError("t"), False), (socket.timeout("t"), False),
    (ssl.SSLError("tls"), False), (OSError("no errno"), False), ("a string reason", False), (None, False),
])
def test_not_sent_classification(reason, want):
    assert api._not_sent(reason) is want


@pytest.mark.parametrize("exc,code", [
    (urllib.error.URLError(OSError(101, "unreachable")), "network"),
    (urllib.error.URLError(OSError(113, "no route")), "network"),
    (urllib.error.URLError(ConnectionResetError(104, "reset")), "maybe_applied"),
    (urllib.error.URLError(ssl.SSLError("tls")), "maybe_applied"),
    (urllib.error.URLError("some string"), "maybe_applied"),
    (ConnectionResetError(104, "reset"), "maybe_applied"),
    (BrokenPipeError(32, "p"), "maybe_applied"),
    (socket.timeout("t"), "maybe_applied"),
    (http.client.BadStatusLine("x"), "maybe_applied"),
    (http.client.RemoteDisconnected("gone"), "maybe_applied"),
])
def test_what_became_of_the_request_is_classified_and_never_blames_the_token(exc, code):
    with pytest.raises(api.ApiError) as e:
        _client(Script(lambda r: exc)).complete(TID, "a")
    assert e.value.code == code and e.value.status == 0 and not e.value.waf
    if code == "maybe_applied":
        assert "check before re-running" in e.value.message


@pytest.mark.parametrize("exc,rc", [(urllib.error.URLError(OSError(111, "r")), 1),
                                    (urllib.error.URLError(ConnectionResetError(104, "r")), 7),
                                    (TimeoutError("t"), 7), (http.client.IncompleteRead(b"x"), 7)])
def test_only_a_possibly_applied_failure_exits_7(cli_with, exc, rc):
    out = cli_with(Script(lambda r: exc))("renew", TID)
    assert out[0] == rc and json.loads(out[1])["error"]["code"] in ("network", "maybe_applied")


def _valid_json_of(n):
    pad = n - len(b'{"a":""}')
    body = b'{"a":"' + b"x" * pad + b'"}'
    assert len(body) == n
    return body


def test_a_response_of_exactly_the_cap_is_read_and_one_byte_more_is_too_large():
    ok = _client(Script(lambda r: _valid_json_of(api.MAX_RESPONSE_BYTES))).get_task(TID)
    assert len(ok["a"]) > api.MAX_RESPONSE_BYTES - 20
    with pytest.raises(api.ApiError) as e:
        _client(Script(lambda r: _valid_json_of(api.MAX_RESPONSE_BYTES + 1))).get_task(TID)
    assert e.value.code == "maybe_applied" and "too large" in e.value.message


@pytest.mark.parametrize("body", [b"not json", b"<html>", b'{"a":', b"\xff\xfe"])
def test_a_2xx_that_is_not_json_is_maybe_applied_not_none(body):
    with pytest.raises(api.ApiError) as e:
        _client(Script(lambda r: body)).complete(TID, "a")
    assert e.value.code == "maybe_applied" and "not JSON" in e.value.message and e.value.status == 0


def test_an_empty_2xx_is_none_and_204_claim_is_none():
    assert _client(Script(lambda r: b"")).get_task(TID) is None
    assert _client(Script(lambda r: (b"", 204))).claim_next("a") is None


def test_the_timeout_reaches_the_opener():
    op = Script()
    _client(op).get_task(TID)
    assert op.timeouts == [api.DEFAULT_TIMEOUT] and api.DEFAULT_TIMEOUT >= 20
    c = api.Client("https://api.example.test", "p", None, op, timeout=3)
    c.get_task(TID)
    assert op.timeouts[-1] == 3


# ------------------------------------------------------------------- server text is sanitised
@pytest.mark.parametrize("code,kept", [("ok_code_1", True), ("a" * 64, True), ("a" * 65, False), ("Upper", False),
                                       ("has space", False), ("dash-ed", False), ("", False), ("new\nline", False),
                                       ("trail\n", False), ("é", False), (5, False), (None, False)])
def test_only_a_code_shaped_code_is_echoed(code, kept):
    body = json.dumps({"code": code, "message": "m"}).encode()
    with pytest.raises(api.ApiError) as e:
        _client(Script(lambda r: _http_error(r, 409, body))).release(TID, "a")
    assert e.value.code == (code if kept else None)


@pytest.mark.parametrize("ra,kept", [("7", True), ("120", True), ("123456", True), ("1234567", False),
                                     ("-1", False), ("7abc", False), ("abc", False), ("1.5", False), ("", False),
                                     ("٣", False), ("7\r\nX: y", False),
                                     ("Wed, 21 Nov 2026 10:00:00 GMT", True),
                                     ("Wed, 21 Nov 2026 10:00:00 GMT junk", False),
                                     ("junk Wed, 21 Nov 2026 10:00:00 GMT", False),
                                     ("Wed, 21 Nov 2026 10:00:00 UTC", False), ("Wed 21 Nov 2026 10:00:00 GMT", False)])
def test_only_seconds_or_an_http_date_is_passed_as_retry_after(ra, kept):
    with pytest.raises(api.ApiError) as e:
        _client(Script(lambda r: _http_error(r, 503, b"{}", headers={"Retry-After": ra}))).release(TID, "a")
    assert e.value.retry_after == (ra if kept else None)


def test_retry_after_whitespace_is_trimmed_and_a_missing_header_is_none():
    with pytest.raises(api.ApiError) as e:
        _client(Script(lambda r: _http_error(r, 503, b"{}", headers={"Retry-After": " 7 "}))).release(TID, "a")
    assert e.value.retry_after == "7"
    with pytest.raises(api.ApiError) as e:
        _client(Script(lambda r: _http_error(r, 503))).release(TID, "a")
    assert e.value.retry_after is None


def test_the_error_message_is_collapsed_and_capped():
    body = json.dumps({"code": "x", "message": "a\n\n  b\t" + "z" * 1000}).encode()
    with pytest.raises(api.ApiError) as e:
        _client(Script(lambda r: _http_error(r, 409, body))).release(TID, "a")  # (a write's 500 is maybe_applied)
    assert e.value.message.startswith("a b z") and len(e.value.message) == 300
    with pytest.raises(api.ApiError) as e:
        _client(Script(lambda r: _http_error(r, 409, b"<<not json"))).release(TID, "a")
    assert e.value.message == "request failed" and e.value.code is None


# ----------------------------------------------------------------------------------- looks_like_waf
@pytest.mark.parametrize("status,ctype,body,want", [
    (403, "text/html", b"", True), (403, "TEXT/HTML; charset=utf-8", b"", True),
    (403, "text/plain", b"<HTML>x", True), (403, "text/plain", b"Cloudflare Ray ID", True),
    (403, None, b"<html>", True), (403, "", b"cloudflare", True),
    (403, "text/plain", b"plain nope", False), (403, "", b"", False),
    (403, "application/json", b"<html>cloudflare", False), (403, "Application/JSON", b"<html>", False),
    (403, "application/problem+json", b"<html>", False), (403, "text/html+json", b"<html>", False),
    (401, "text/html", b"<html>cloudflare", False), (429, "text/html", b"<html>", False),
    (500, "text/html", b"<html>", False), (404, "text/html", b"<html>", False),
    (403, "text/plain", b"x" * 2048 + b"<html>", False), (403, "text/plain", b"x" * 2040 + b"<html>", True),
])
def test_looks_like_waf(status, ctype, body, want):
    assert api.looks_like_waf(status, ctype, body) is want


# ----------------------------------------------------------------------------------------- _read_text
def _note(cli_with, *args):
    op = Script()
    return cli_with(op), op


def test_text_comes_from_a_utf8_file_exactly_and_from_stdin(cli_with, tmp_path, monkeypatch):
    go, op = _note(cli_with)
    f = tmp_path / "t.txt"
    f.write_bytes("héllo ☃ $(x) 'q'\n".encode())
    assert go("note", TID, "--body-file", str(f))[0] == 0
    assert op.body() == {"body": "héllo ☃ $(x) 'q'\n", "author": "fixture-agent"}
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO("from stdin ☃".encode())))
    assert go("note", TID, "--body-file", "-")[0] == 0 and op.body()["body"] == "from stdin ☃"


def test_the_size_cap_is_16_kib_exactly_for_files_and_stdin(cli_with, tmp_path, monkeypatch):
    go, op = _note(cli_with)
    ok, big = tmp_path / "ok", tmp_path / "big"
    ok.write_bytes(b"a" * 16384)
    big.write_bytes(b"a" * 16385)
    assert go("note", TID, "--body-file", str(ok))[0] == 0 and len(op.body()["body"]) == 16384
    n = len(op.reqs)
    rc, out, err = go("note", TID, "--body-file", str(big))
    assert rc == 2 and "16384" in err and len(op.reqs) == n
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"a" * 16385)))
    assert go("note", TID, "--body-file", "-")[0] == 2 and len(op.reqs) == n
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"a" * 16384)))
    assert go("note", TID, "--body-file", "-")[0] == 0


def test_the_cap_counts_bytes_not_characters(cli_with, tmp_path):
    go, op = _note(cli_with)
    f = tmp_path / "mb"
    f.write_bytes("é".encode() * 8193)  # 8193 chars, 16386 bytes
    assert go("note", TID, "--body-file", str(f))[0] == 2 and op.reqs == []


def test_invalid_utf8_is_refused_for_files_and_stdin_and_never_replaced(cli_with, tmp_path, monkeypatch):
    go, op = _note(cli_with)
    f = tmp_path / "b"
    f.write_bytes(b"ok \xff bad")
    assert go("note", TID, "--body-file", str(f))[0] == 2
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"ok \xff bad")))
    rc, _, err = go("note", TID, "--body-file", "-")
    assert rc == 2 and "UTF-8" in err and op.reqs == []


@pytest.mark.parametrize("kind", ["dir", "devnull", "fifo", "missing"])
def test_only_a_regular_file_is_read(cli_with, tmp_path, kind):
    go, op = _note(cli_with)
    p = {"dir": tmp_path, "devnull": "/dev/null", "missing": tmp_path / "nope"}.get(kind)
    if kind == "fifo":
        p = tmp_path / "ff"
        os.mkfifo(p)
    rc, out, err = go("note", TID, "--body-file", str(p))
    assert rc == 2 and op.reqs == [] and err.startswith("speckeeper:")


def test_a_symlink_to_a_regular_file_is_followed(cli_with, tmp_path):
    go, op = _note(cli_with)
    f = tmp_path / "real"
    f.write_text("via link")
    (tmp_path / "ln").symlink_to(f)
    assert go("note", TID, "--body-file", str(tmp_path / "ln"))[0] == 0 and op.body()["body"] == "via link"


@pytest.mark.parametrize("which", ["cache", "trusted", "creds", "approvals"])
@pytest.mark.parametrize("how", ["direct", "symlink", "relative", "dotdot"])
def test_each_plugin_secret_file_is_refused_however_it_is_named(cli_with, tmp_path, monkeypatch, which, how):
    go, op = _note(cli_with)
    d = tmp_path / "state"
    d.mkdir()
    target = {"cache": d / paths.CACHE_NAME, "trusted": d / "trusted.json", "creds": d / "creds.json",
              "approvals": d / "origins.json"}[which]
    for f in (d / paths.CACHE_NAME, d / "trusted.json", d / "creds.json", d / "origins.json"):
        f.write_text("fixture-secret-VALUE")
    monkeypatch.setattr(paths, "token_dir_path", lambda: str(d))
    monkeypatch.setattr(paths, "trusted_credentials_file", lambda: str(d / "trusted.json"))
    monkeypatch.setattr(paths, "default_credentials_file", lambda env=None: str(d / "creds.json"))
    monkeypatch.setattr(paths, "default_approvals_file", lambda: str(d / "origins.json"))
    if how == "direct":
        arg = str(target)
    elif how == "symlink":
        (tmp_path / "ln").symlink_to(target)
        arg = str(tmp_path / "ln")
    elif how == "relative":
        monkeypatch.chdir(d)
        arg = target.name
    else:
        arg = str(d / ".." / "state" / target.name)
    rc, out, err = go("note", TID, "--body-file", arg)
    assert rc == 2 and "secret" in err and op.reqs == [] and "fixture-secret" not in out + err
    other = d / "innocent.txt"
    other.write_text("fine")
    assert go("note", TID, "--body-file", str(other))[0] == 0  # not everything in that directory is refused


def test_a_secret_file_flag_on_every_text_verb_is_refused(cli_with, tmp_path, monkeypatch):
    go, op = _note(cli_with)
    s = tmp_path / "creds.json"
    s.write_text("fixture-secret-VALUE")
    monkeypatch.setattr(paths, "default_credentials_file", lambda env=None: str(s))
    for argv in (("block", TID, "--note-file", str(s)), ("complete", TID, "--commit", "abc1234", "--tests-file",
                                                         str(s)),
                 ("complete", TID, "--commit", "abc1234", "--proof-file", str(s)),
                 ("lock", "acquire", "x:y", "--note-file", str(s))):
        assert go(*argv)[0] == 2
    assert op.reqs == []


# ---------------------------------------------------------------------------------- _with_intent
def test_the_intent_records_event_task_project_agent_and_session(cli_with, tmp_path):
    rows = {"claim-next": ("started", ("claim-next",)), "bind": ("bound", ("bind", TID)),
            "release": ("released", ("release", TID)), "complete": ("completed", ("complete", TID, "--commit", "abc1234"))}
    f = tmp_path / "why"
    f.write_text("because")
    rows["block"] = ("blocked", ("block", TID, "--note-file", str(f)))
    go = cli_with(Script(lambda r: _task(lease_expires_at="2030-01-01T00:00:00Z")))
    for verb, (event, argv) in rows.items():
        rc, out, err = go(*argv)
        n = _nonce(err)
        assert rc == 0 and n and _nonce(out) == n and out.rstrip().endswith("speckeeper-event: " + n)
        rec = _pending(tmp_path, n)
        assert rec["event"] == event and rec["task"] == TID and rec["project"] == "p"
        assert rec["agent"] == "fixture-agent" and rec["session"] == "00000000-0000-4000-8000-00000000a001"
        assert ("lease_expires_at" in rec) == (verb == "claim-next")
        if verb == "claim-next":
            assert rec["lease_expires_at"] == "2030-01-01T00:00:00Z"


def test_a_missing_or_oversized_lease_is_recorded_as_null_and_no_session_is_invented(cli_with, tmp_path, monkeypatch):
    monkeypatch.delenv("SPECKEEPER_SESSION_ID", raising=False)
    go = cli_with(Script(lambda r: _task(lease_expires_at="x" * 65)))
    rc, out, err = go("claim-next")
    rec = _pending(tmp_path, _nonce(err))
    assert rec["lease_expires_at"] is None and "session" not in rec
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", "bad id/../")
    go = cli_with(Script(lambda r: _task(lease_expires_at=5)))
    rc, out, err = go("claim-next")
    rec = _pending(tmp_path, _nonce(err))
    assert rec["lease_expires_at"] is None and "session" not in rec


@pytest.mark.parametrize("verb", [("claim-next",), ("bind", TID), ("release", TID),
                                  ("complete", TID, "--commit", "abc1234")])
def test_an_unwritable_intent_exits_7_prints_what_landed_and_no_nonce(cli_with, tmp_path, monkeypatch, verb):
    monkeypatch.setattr(binding, "write_intent", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "ENOSPC")))
    go = cli_with(Script(lambda r: _task()))
    rc, out, err = go(*verb)
    d = json.loads(out)
    assert rc == 7 and d["intent_error"] == "OSError"
    assert _nonce(out + err) is None and "speckeeper-event" not in out + err
    assert any(isinstance(v, dict) and v.get("public_id") == TID for v in d.values())


@pytest.mark.parametrize("resp", [b"{}", b'{"public_id": 5}', b'{"public_id": "has space"}', b'"just a string"',
                                  b'{"public_id": "' + b"a" * 200 + b'"}'])
def test_a_response_with_no_usable_task_id_exits_7_without_a_nonce(cli_with, resp):
    rc, out, err = cli_with(Script(lambda r: resp))("claim-next")
    d = json.loads(out)
    assert rc == 7 and "intent_error" in d and _nonce(out + err) is None


def test_a_replay_that_cannot_write_its_intent_keeps_the_replayed_flag(cli_with, monkeypatch):
    monkeypatch.setattr(binding, "write_intent", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "ENOSPC")))

    def h(r):
        return _http_error(r, 409, b'{"code": "already_complete"}') if r.get_method() == "POST" else _task(
            status="done", commits=[{"sha": "abc1234"}])
    rc, out, _ = cli_with(Script(h))("complete", TID, "--commit", "abc1234")
    d = json.loads(out)
    assert rc == 7 and d["replayed"] is True and d["intent_error"] == "OSError"


# ------------------------------------------------------------------------------ replayed complete
def _complete_script(post_status, post_code, get_status, sha="abc1234"):
    def h(r):
        if r.get_method() == "POST":
            return _http_error(r, post_status, json.dumps({"code": post_code}).encode())
        return _task(status=get_status, commits=[{"sha": sha}])  # a replay needs OUR commit recorded
    return Script(h)


def test_a_409_already_complete_on_a_done_task_is_a_replayed_success(cli_with, tmp_path):
    op = _complete_script(409, "already_complete", "done")
    rc, out, err = cli_with(op)("complete", TID, "--commit", "abc1234")
    first = json.loads(out.splitlines()[0])
    assert rc == 0 and first["replayed"] is True and first["completed"]["status"] == "done"
    assert [r.get_method() for r in op.reqs] == ["POST", "GET"] and op.last.full_url.endswith("/tasks/" + TID)
    assert _pending(tmp_path, _nonce(err))["event"] == "completed"


@pytest.mark.parametrize("status,code,get", [
    (409, "already_complete", "todo"), (409, "already_complete", "in_progress"), (409, "already_complete", "blocked"),
    (409, "lease_not_held", "done"), (409, None, "done"), (409, "already_completed", "done")])
def test_any_other_conflict_stays_a_conflict_and_writes_no_intent(cli_with, tmp_path, status, code, get):
    op = _complete_script(status, code, get)
    rc, out, err = cli_with(op)("complete", TID, "--commit", "abc1234")
    d = json.loads(out)
    assert rc == 4 and d["error"]["status"] == status and "replayed" not in d
    assert _nonce(out + err) is None and not (tmp_path / "data" / "pending").exists()


def test_a_replay_whose_confirming_read_fails_is_that_error(cli_with):
    def h(r):
        return _http_error(r, 409, b'{"code": "already_complete"}') if r.get_method() == "POST" \
            else _http_error(r, 404, b'{"code": "not_found"}')
    rc, out, err = cli_with(Script(h))("complete", TID, "--commit", "abc1234")
    assert rc == 1 and json.loads(out)["error"]["status"] == 404 and _nonce(out + err) is None


def test_a_replay_whose_task_body_is_not_a_task_is_still_a_conflict(cli_with):
    def h(r):
        return _http_error(r, 409, b'{"code": "already_complete"}') if r.get_method() == "POST" else b'["done"]'
    assert cli_with(Script(h))("complete", TID, "--commit", "abc1234")[0] == 4


# ------------------------------------------------------------------------------------- If-Match
def test_release_and_complete_send_if_match_only_when_given(cli_with):
    op = Script(lambda r: _task())
    go = cli_with(op)
    go("release", TID, "--if-match", '"v5"')
    assert op.header("If-Match") == '"v5"' and op.last.full_url.endswith("/release")
    assert op.body() == {"reset_to": "todo", "agent": "fixture-agent"}
    go("release", TID, "--to", "blocked")
    assert op.header("If-Match") is None and op.body()["reset_to"] == "blocked"
    go("complete", TID, "--commit", "abc1234", "--if-match", '"v5"')
    assert op.header("If-Match") == '"v5"'
    go("complete", TID, "--commit", "abc1234")
    assert op.header("If-Match") is None
    assert op.body() == {"agent": "fixture-agent", "commit_sha": "abc1234"}


def test_a_stale_if_match_412_is_exit_4_with_no_intent(cli_with, tmp_path):
    go = cli_with(Script(lambda r: _http_error(r, 412, b'{"code": "version_conflict"}')))
    rc, out, err = go("release", TID, "--if-match", '"v1"')
    assert rc == 4 and json.loads(out)["error"]["status"] == 412 and _nonce(out + err) is None


# ------------------------------------------------------------------------- exit codes in the CLI
@pytest.mark.parametrize("make,rc", [
    (lambda r: _http_error(r, 403, b"<html>cloudflare</html>", "text/html"), 5),
    (lambda r: _http_error(r, 403, b'{"code":"forbidden"}'), 1),
    (lambda r: _http_error(r, 503, b"{}"), 6), (lambda r: _http_error(r, 504, b"{}"), 7),
    (lambda r: _http_error(r, 404, b"{}"), 1), (lambda r: _http_error(r, 409, b"{}"), 4),
    (lambda r: _http_error(r, 412, b"{}"), 4), (lambda r: urllib.error.URLError(OSError(111, "r")), 1),
    (lambda r: TimeoutError("t"), 7)])
def test_exit_code_table(cli_with, make, rc):
    assert cli_with(Script(make))("renew", TID)[0] == rc


def test_a_non_dict_reserve_response_is_wrapped(cli_with):
    rc, out, _ = cli_with(Script(lambda r: b"[1]"))("reserve", "m")
    d = json.loads(out)
    assert rc == 0 and d["reservation"] == [1] and len(d["idempotency_key"]) == 32


def test_note_prints_the_note_id_only(cli_with, tmp_path):
    f = tmp_path / "n"
    f.write_text("x")
    rc, out, _ = cli_with(Script(lambda r: b'{"id": 4, "body": "secret prose"}'))("note", TID, "--body-file", str(f))
    assert rc == 0 and json.loads(out) == {"noted": {"id": 4}}


# ------------------------------------------------------------------------------------------- _emit
class _Sink:
    def __init__(self, log, name, exc=None):
        self.log, self.name, self.exc, self.text = log, name, exc, ""

    def write(self, s):
        if self.exc:
            raise self.exc
        self.log.append(self.name)
        self.text += s

    def flush(self):
        if self.exc:
            raise self.exc


def test_emit_writes_stderr_first_then_stdout_and_both_carry_the_nonce(monkeypatch):
    log = []
    e, o = _Sink(log, "err"), _Sink(log, "out")
    monkeypatch.setattr("sys.stderr", e)
    monkeypatch.setattr("sys.stdout", o)
    cli._emit({"b": 1, "a": "x"}, "f" * 32)
    assert log[0] == "err" and log[1:] == ["out", "out"]
    assert e.text == "speckeeper-event: " + "f" * 32 + "\n"
    assert o.text == '{"a":"x","b":1}\nspeckeeper-event: ' + "f" * 32 + "\n"


def test_emit_without_a_nonce_writes_only_the_json_to_stdout(monkeypatch):
    log = []
    e, o = _Sink(log, "err"), _Sink(log, "out")
    monkeypatch.setattr("sys.stderr", e)
    monkeypatch.setattr("sys.stdout", o)
    cli._emit({"a": 1})
    assert e.text == "" and o.text == '{"a":1}\n'


@pytest.mark.parametrize("exc", [BrokenPipeError(32, "EPIPE"), OSError(5, "EIO"), ValueError("closed file")])
def test_a_dead_stdout_never_loses_the_stderr_nonce_and_never_raises(monkeypatch, exc):
    log = []
    e = _Sink(log, "err")
    monkeypatch.setattr("sys.stderr", e)
    monkeypatch.setattr("sys.stdout", _Sink(log, "out", exc))
    cli._emit({"a": 1}, "a" * 32)
    assert e.text == "speckeeper-event: " + "a" * 32 + "\n"


@pytest.mark.parametrize("exc", [BrokenPipeError(32, "EPIPE"), OSError(5, "EIO"), ValueError("closed file")])
def test_a_dead_stderr_never_loses_the_stdout_nonce_and_never_raises(monkeypatch, exc):
    log = []
    o = _Sink(log, "out")
    monkeypatch.setattr("sys.stderr", _Sink(log, "err", exc))
    monkeypatch.setattr("sys.stdout", o)
    cli._emit({"a": 1}, "a" * 32)
    assert o.text.endswith("speckeeper-event: " + "a" * 32 + "\n")


def test_a_cli_run_with_a_dead_stdout_still_prints_the_nonce_on_stderr(cli_with, monkeypatch, capsys):
    go = cli_with(Script(lambda r: _task()))
    monkeypatch.setattr("sys.stdout", _Sink([], "out", BrokenPipeError(32, "EPIPE")))
    rc = cli.main(["claim-next"])
    assert rc == 0 and _nonce(capsys.readouterr().err)


# ------------------------------------------------------------------------------------- whoami / version
def _whoami(cli_with, *argv):
    rc, out, _ = cli_with(Script())(*argv)
    return rc, json.loads(out)


def test_whoami_resolves_the_agent_the_way_mutations_do(cli_with, monkeypatch):
    monkeypatch.setenv("AGENT_USERNAME", "from-username")
    assert _whoami(cli_with, "whoami") == (0, {"agent": "fixture-agent", "api": "https://api.example.test",
                                              "project": "p"})
    assert _whoami(cli_with, "--agent", "from-flag", "whoami")[1]["agent"] == "from-flag"
    monkeypatch.delenv("SPECKEEPER_AGENT")
    assert _whoami(cli_with, "whoami")[1]["agent"] == "from-username"
    monkeypatch.setenv("AGENT_USERNAME", "not a slug!")
    assert _whoami(cli_with, "whoami") == (0, {"agent": None, "api": "https://api.example.test", "project": "p"})
    monkeypatch.delenv("AGENT_USERNAME")
    assert _whoami(cli_with, "whoami")[1]["agent"] is None  # never fatal
    assert _whoami(cli_with, "--agent", "bad slug", "whoami")[1]["agent"] is None


def test_whoami_sends_nothing_and_writes_no_intent(cli_with, tmp_path):
    op = Script()
    cli_with(op)("whoami")
    assert op.reqs == [] and not (tmp_path / "data").exists()


def test_version_is_one_plain_line_with_or_without_global_flags(cli_with, capsys):
    want = "speckeeper " + cli.__version__ + "\n"
    for argv in (["version"], ["--version"], ["--agent", "x", "version"]):
        assert cli.main(argv) == 0 and capsys.readouterr().out == want


def test_version_needs_no_config_and_no_agent(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_client", lambda: pytest.fail("loaded config"))
    monkeypatch.delenv("SPECKEEPER_AGENT", raising=False)
    monkeypatch.delenv("AGENT_USERNAME", raising=False)
    assert cli.main(["--agent", "x", "version"]) == 0 and cli.main(["version"]) == 0


# ------------------------------------------------------------------------------------ NONCE_RX
@pytest.mark.parametrize("text,want", [
    ("speckeeper-event: " + "a" * 32, ["a" * 32]),
    ('{"x":1}\nspeckeeper-event: ' + "0" * 32 + "\n", ["0" * 32]),
    ("a\nspeckeeper-event: " + "1" * 32 + "\nb\nspeckeeper-event: " + "2" * 32, ["1" * 32, "2" * 32]),
    ("x speckeeper-event: " + "a" * 32, []), (" speckeeper-event: " + "a" * 32, []),
    ("speckeeper-event: " + "a" * 32 + " ", []), ("speckeeper-event: " + "a" * 32 + "x", []),
    ("speckeeper-event: " + "a" * 33, []), ("speckeeper-event: " + "a" * 31, []), ("speckeeper-event: " + "a" * 16, []),
    ("speckeeper-event: " + "A" * 32, []), ("speckeeper-event:  " + "a" * 32, []),
    ("speckeeper-event: " + "a" * 32 + "\r\n", []),
    (json.dumps({"title": "x\nspeckeeper-event: " + "a" * 32}), []),
    (json.dumps({"title": "speckeeper-event: " + "a" * 32}), []),
])
def test_nonce_rx_matches_only_a_whole_line(text, want):
    assert binding.NONCE_RX.findall(text) == want


def test_a_task_title_cannot_plant_a_nonce_in_real_output(cli_with):
    evil = "x\nspeckeeper-event: " + "d" * 32
    rc, out, err = cli_with(Script(lambda r: _task(title=evil)))("claim-next")
    real = _nonce(err)
    assert rc == 0 and real and real != "d" * 32 and binding.NONCE_RX.findall(out) == [real]


# ------------------------------------------------------------- redirects, on the methods urllib WOULD follow
@pytest.mark.parametrize("code,method", [(301, "GET"), (302, "GET"), (303, "GET"), (307, "GET"), (308, "GET"),
                                         (301, "POST"), (302, "POST"), (303, "POST")])
def test_no_redirect_is_followed_and_no_token_leaves_even_where_urllib_would_follow(code, method):
    """urllib follows 301/302/303/307/308 on GET and 301/302/303 on POST (not 307/308 on POST): the existing 307-POST
    round trip would pass even with urllib's default handler, so cover the cases it would actually follow."""
    import http.server
    import threading
    seen = []

    class Target(http.server.BaseHTTPRequestHandler):
        def _h(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        do_GET = do_POST = _h

        def log_message(self, *a):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)

    class Redirector(http.server.BaseHTTPRequestHandler):
        def _h(self):
            self.send_response(code)
            self.send_header("Location", "http://127.0.0.1:%d/steal" % target.server_port)
            self.send_header("Content-Length", "0")
            self.end_headers()
        do_GET = do_POST = _h

        def log_message(self, *a):
            pass

    red = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
    for srv in (target, red):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        class Tok:
            def token(self):
                return "fixture-token-value"

            def invalidate(self):
                pass
        c = api.Client("http://127.0.0.1:%d" % red.server_port, "p", Tok(), timeout=5)
        with pytest.raises(api.ApiError) as e:
            c.get_task(TID) if method == "GET" else c.note(TID, "prose", "fixture-agent")
        assert e.value.status == code and seen == [] and "fixture-token-value" not in str(e.value)
    finally:
        for srv in (target, red):
            srv.shutdown()
            srv.server_close()


def test_an_unexpected_response_object_is_a_json_bad_response_not_a_traceback(cli_with):
    class Odd(io.BytesIO):
        status = 200
        headers = None  # .items() on None: AttributeError inside the client

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass
    rc, out, _ = cli_with(lambda req, timeout=None: Odd(b"{}"))("renew", TID)
    assert rc == 1 and json.loads(out)["error"]["code"] == "bad_response"



def test_a_412_replay_and_a_done_task_with_someone_elses_commit(cli_with, tmp_path):
    # a retry that carried --if-match gets 412 once the first attempt landed: a replay if OUR commit is recorded
    rc, out, err = cli_with(_complete_script(412, "version_conflict", "done"))("complete", TID, "--commit", "abc1234")
    assert rc == 0 and json.loads(out.splitlines()[0])["replayed"] is True
    rc, out, err = cli_with(_complete_script(409, "already_complete", "done", sha="fff0000"))(
        "complete", TID, "--commit", "abc1234")
    assert rc == 4 and "replayed" not in out and _nonce(out + err) is None


def test_a_write_that_gets_a_500_is_maybe_applied_not_a_plain_error(cli_with):
    rc, out, _ = cli_with(Script(lambda r: _http_error(r, 500, b"{}")))("release", TID)
    assert rc == 7 and json.loads(out)["error"]["code"] == "maybe_applied"
