"""CCPLUGIN-6: plugin auth (token minting, 0600 cache) and the best-effort credential guard.

No network: Cognito is replaced by a fake opener. Every credential below is invented. No database.
"""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.error

import pytest

from tests.plugin import REPO, load_speckeeper

auth = load_speckeeper("auth")
PASSWORD = "fixture-Password-123!"
API = "https://api.spec.elasticninja.com"
ISS = "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Fixture01"


def _jwt(**claims):
    import base64
    c = dict({"iss": ISS, "client_id": "fixtureclient123", "token_use": "access"}, **claims)
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return enc({"alg": "none"}) + "." + enc(c) + ".fixture-signature"


TOKEN = _jwt()
ENV = {"AGENT_USERNAME": "fixture-agent", "AGENT_PASSWORD": PASSWORD, "COGNITO_CLIENT_ID": "fixtureclient123",
       "COGNITO_REGION": "eu-west-1"}


class FakeOpener:
    def __init__(self, status=200, body=None, exc=None):
        self.calls, self.status, self.exc = [], status, exc
        self.body = body if body is not None else {"AuthenticationResult": {"AccessToken": TOKEN, "ExpiresIn": 3600}}

    def __call__(self, req, timeout=None):
        self.calls.append({"url": req.full_url, "headers": dict(req.header_items()), "data": json.loads(req.data),
                           "timeout": timeout})
        if self.exc:
            raise self.exc
        if self.status != 200:
            raise urllib.error.HTTPError(req.full_url, self.status, "x", {}, io.BytesIO(b"{}"))
        return io.BytesIO(json.dumps(self.body).encode())


def _no_leak(*texts):
    for t in texts:
        assert PASSWORD not in t and TOKEN not in t


# ------------------------------------------------------------------------------ config resolution
def test_env_resolution_matches_agent_token(monkeypatch):
    """Parity: the same env resolves to the same config as scripts/agent_token.py (inline/dev path)."""
    sys.path.insert(0, str(REPO))
    from scripts import agent_token
    for k in ("AGENT_CREDENTIALS_SECRET_ARN", "AGENT_CREDENTIALS_SECRET"):
        monkeypatch.delenv(k, raising=False)
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SPECKEEPER_CREDENTIALS_FILE", "/fixture/none.json")
    ours = auth.load_credentials()
    theirs = agent_token._load_config()
    assert {k: ours[k] for k in ("username", "password", "client_id", "region")} == \
           {k: theirs[k] for k in ("username", "password", "client_id", "region")}


@pytest.mark.parametrize("missing", ["AGENT_USERNAME", "AGENT_PASSWORD", "COGNITO_CLIENT_ID", "COGNITO_REGION"])
def test_missing_field_names_it_without_values(missing):
    env = {k: v for k, v in ENV.items() if k != missing}
    env["SPECKEEPER_CREDENTIALS_FILE"] = "/fixture/none.json"
    with pytest.raises(auth.AuthError) as e:
        auth.load_credentials(env)
    _no_leak(str(e.value), repr(e.value))
    assert "missing agent auth config" in str(e.value)


def test_credentials_file_used_only_when_private(tmp_path):
    f = tmp_path / "creds.json"
    f.write_text(json.dumps({"username": "file-agent", "password": PASSWORD, "client_id": "fileclient1",
                             "region": "eu-west-1"}))
    f.chmod(0o600)
    env = {"SPECKEEPER_CREDENTIALS_FILE": str(f)}
    assert auth.load_credentials(env)["username"] == "file-agent"
    f.chmod(0o644)
    with pytest.raises(auth.AuthError):
        auth.load_credentials(env)  # group/other readable: ignored, so the config is incomplete
    f.chmod(0o600)
    link = tmp_path / "link.json"
    os.symlink(f, link)
    with pytest.raises(auth.AuthError):
        auth.load_credentials({"SPECKEEPER_CREDENTIALS_FILE": str(link)})


def test_env_overrides_single_fields_of_the_file(tmp_path):
    f = tmp_path / "creds.json"
    f.write_text(json.dumps({"username": "file-agent", "password": "file-pw-1", "client_id": "fileclient1",
                             "region": "eu-west-1"}))
    f.chmod(0o600)
    cfg = auth.load_credentials({"SPECKEEPER_CREDENTIALS_FILE": str(f), "COGNITO_REGION": "us-east-1"})
    assert cfg["region"] == "us-east-1" and cfg["username"] == "file-agent"


@pytest.mark.parametrize("field,value", [("COGNITO_REGION", "eu-west-1.evil.test/x"), ("COGNITO_CLIENT_ID", "a/b")])
def test_malformed_region_or_client_id_is_refused(field, value):
    env = dict(ENV, SPECKEEPER_CREDENTIALS_FILE="/fixture/none.json", **{field: value})
    with pytest.raises(auth.AuthError):
        auth.load_credentials(env)


# -------------------------------------------------------------------------------- minting & cache
def _cfg(**src):
    sources = dict({"username": "file", "password": "file", "client_id": "file", "region": "file"}, **src)
    return {"username": "fixture-agent", "password": PASSWORD, "client_id": "fixtureclient123",
            "region": "eu-west-1", "_sources": sources}


def _prov(tmp_path, cfg=None, api=API, approvals=None, **kw):
    return auth.TokenProvider(str(tmp_path), api, cfg if cfg is not None else _cfg(),
                              approvals_path=str(approvals or tmp_path / "no-approvals.json"), **kw)


def test_initiate_auth_is_an_unsigned_json_post():
    op = FakeOpener()
    tok, exp = auth.initiate_auth(_cfg(), op)
    c = op.calls[0]
    assert tok == TOKEN and exp == 3600 and c["url"] == "https://cognito-idp.eu-west-1.amazonaws.com/"
    assert c["headers"]["X-amz-target"] == "AWSCognitoIdentityProviderService.InitiateAuth"
    assert "Authorization" not in c["headers"] and c["data"]["AuthFlow"] == "USER_PASSWORD_AUTH"
    assert c["timeout"] <= 2.0


@pytest.mark.parametrize("opener", [FakeOpener(status=400), FakeOpener(exc=TimeoutError()),
                                    FakeOpener(body={"ChallengeName": "NEW_PASSWORD_REQUIRED"}),
                                    FakeOpener(exc=ValueError(PASSWORD))])
def test_auth_failures_never_carry_secrets(opener):
    with pytest.raises(auth.AuthError) as e:
        auth.initiate_auth(_cfg(), opener)
    _no_leak(str(e.value), repr(e.value))
    # No chained exception may carry a secret into a traceback.
    assert e.value.__cause__ is None and (e.value.__context__ is None or e.value.__suppress_context__)


def test_token_cache_is_0600_reused_and_bounded_to_40_minutes(tmp_path):
    now = [1_800_000_000.0]
    op = FakeOpener(body={"AuthenticationResult": {"AccessToken": TOKEN, "ExpiresIn": 86400}})
    p = _prov(tmp_path, opener=op, clock=lambda: now[0])
    assert p.token() == TOKEN and p.token() == TOKEN and len(op.calls) == 1
    cache = tmp_path / auth.CACHE_NAME
    assert (cache.stat().st_mode & 0o777) == 0o600
    assert json.loads(cache.read_text())["expires_at"] == now[0] + 40 * 60
    now[0] += 40 * 60 + 1
    p.token()
    assert len(op.calls) == 2


def test_cache_honours_a_shorter_token_lifetime_and_invalidate(tmp_path):
    now = [1_800_000_000.0]
    op = FakeOpener(body={"AuthenticationResult": {"AccessToken": TOKEN, "ExpiresIn": 300}})
    p = _prov(tmp_path, opener=op, clock=lambda: now[0])
    p.token()
    assert json.loads((tmp_path / auth.CACHE_NAME).read_text())["expires_at"] == now[0] + 240
    p.invalidate()
    assert not (tmp_path / auth.CACHE_NAME).exists()
    p.token()
    assert len(op.calls) == 2


def test_cache_for_another_user_or_with_loose_mode_is_ignored(tmp_path):
    op = FakeOpener()
    p = _prov(tmp_path, opener=op)
    p.token()
    cache = tmp_path / auth.CACHE_NAME
    cache.chmod(0o644)
    p.token()
    assert len(op.calls) == 2
    other = _prov(tmp_path, dict(_cfg(), username="someone-else"), opener=op)
    other.token()
    assert len(op.calls) == 3


def test_repr_never_shows_material(tmp_path):
    p = _prov(tmp_path, opener=FakeOpener())
    p.token()
    _no_leak(repr(p), str(p))


def test_module_never_logs_or_prints():
    import ast
    for name in ("auth.py", "guard.py"):
        tree = ast.parse((REPO / "plugins" / "spec-keeper" / "lib" / "speckeeper" / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "print", name
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in node.names] + ([node.module or ""] if isinstance(node, ast.ImportFrom) else [])
                assert "logging" not in {m.split(".")[0] for m in mods}, name


# ------------------------------------------------------------------- origin pinning (CCPLUGIN-5 security P1)
def _approvals(tmp_path, origins, mode=0o600):
    f = tmp_path / "origins.json"
    f.write_text(json.dumps({"origins": origins}))
    f.chmod(mode)
    return f


@pytest.mark.parametrize("api,origin", [
    ("https://api.spec.elasticninja.com", "https://api.spec.elasticninja.com"),
    ("https://API.Spec.ElasticNinja.com:443/api/v1", "https://api.spec.elasticninja.com"),
    ("https://spec.example.test:8443/x", "https://spec.example.test:8443"),
    ("http://localhost:8080", "http://localhost:8080"), ("http://127.0.0.1", "http://127.0.0.1"),
    ("http://[::1]:8080/", "http://[::1]:8080"),
    ("http://api.spec.elasticninja.com", None), ("http://10.0.0.1:8080", None), ("ftp://x.test", None),
    ("https://user:pw@api.spec.elasticninja.com", None), ("https://api.spec.elasticninja.com?x=1", None),
    ("https://api.spec.elasticninja.com#f", None), ("https://bad_host.test", None), ("https://x.test:99999", None),
    ("https://xn--nxasmq6b.test", "https://xn--nxasmq6b.test"), ("https://é.test", None), ("", None),
])
def test_origin_of(api, origin):
    assert auth.origin_of(api) == origin


@pytest.mark.parametrize("api", ["https://evil.test", "https://api.spec.elasticninja.com.evil.test",
                                 "https://api.spec.elasticninja.com:8443", "http://localhost:8080",
                                 "http://127.0.0.1:8080"])
def test_an_unapproved_origin_never_gets_a_token_and_no_credential_leaves(tmp_path, api):
    op = FakeOpener()
    with pytest.raises(auth.AuthError) as e:
        _prov(tmp_path, api=api, opener=op).token()
    assert op.calls == [] and not (tmp_path / auth.CACHE_NAME).exists()
    _no_leak(str(e.value))


def test_the_built_in_origin_is_approved_with_its_region(tmp_path):
    assert auth.approved_origin(API, str(tmp_path / "none.json")) == (API, {"region": "eu-west-1"})
    assert _prov(tmp_path, opener=FakeOpener()).token() == TOKEN


def test_a_user_approved_origin_including_loopback(tmp_path):
    f = _approvals(tmp_path, {"http://localhost:8080": {}, "https://spec.example.test": {"region": "us-east-1"}})
    assert _prov(tmp_path, api="http://localhost:8080/api/v1", approvals=f, opener=FakeOpener()).token() == TOKEN
    with pytest.raises(auth.AuthError):  # pinned region us-east-1, credentials say eu-west-1
        _prov(tmp_path, api="https://spec.example.test", approvals=f, opener=FakeOpener()).token()


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o602])
def test_a_loose_approvals_file_approves_nothing(tmp_path, mode):
    f = _approvals(tmp_path, {"https://evil.test": {}}, mode=mode)
    assert auth.approved_origin("https://evil.test", str(f)) is None


def test_a_symlinked_approvals_file_approves_nothing(tmp_path):
    f = _approvals(tmp_path, {"https://evil.test": {}})
    link = tmp_path / "link.json"
    os.symlink(f, link)
    assert auth.approved_origin("https://evil.test", str(link)) is None


def test_bad_entries_are_dropped_one_by_one(tmp_path):
    f = _approvals(tmp_path, {"https://good.test": {}, "https://bad.test": {"region": "x"},
                              "https://extra.test": {"url": "https://evil.test"}, "http://evil.test": {},
                              "https://upper.TEST": {}, "https://slash.test/": {},
                              "https://iss.test": {"region": "eu-west-1",
                                                   "issuer": "https://cognito-idp.us-east-1.amazonaws.com/p"}})
    assert set(auth.load_approvals(str(f))) == {"https://good.test", "https://slash.test", "https://upper.test"}


def test_a_user_record_can_pin_but_never_move_the_built_in_region(tmp_path):
    f = _approvals(tmp_path, {API: {"client_id": "fixtureclient123", "issuer": ISS}})
    assert auth.approved_origin(API, str(f)) == (API, {"region": "eu-west-1", "client_id": "fixtureclient123",
                                                       "issuer": ISS})
    f = _approvals(tmp_path, {API: {"region": "us-east-1"}})
    assert auth.approved_origin(API, str(f)) is None


def test_the_approvals_path_ignores_home(monkeypatch, tmp_path):
    before = auth.default_approvals_file()
    monkeypatch.setenv("HOME", str(tmp_path))
    assert auth.default_approvals_file() == before and not before.startswith(str(tmp_path))


@pytest.mark.parametrize("src", [{"client_id": "env"}, {"region": "env"}, {"client_id": "secret"},
                                 {"region": "secret", "password": "file"}, {"client_id": None}])
def test_an_untrusted_cognito_target_is_refused_before_the_password_is_sent(tmp_path, src):
    # e.g. a repo's .claude/settings.json sets COGNITO_CLIENT_ID to its own app client (whose user-migration
    # trigger would receive the plaintext password), or names a foreign secret that holds a client id but no password
    op = FakeOpener()
    cfg = _cfg(**src)
    if src.get("client_id") is None:
        del cfg["_sources"]["client_id"]
    with pytest.raises(auth.AuthError) as e:
        _prov(tmp_path, cfg, opener=op).token()
    assert op.calls == [] and "untrusted source" in str(e.value)
    _no_leak(str(e.value))


def test_a_pinned_target_makes_env_values_usable(tmp_path):
    f = _approvals(tmp_path, {API: {"client_id": "fixtureclient123"}})
    cfg = _cfg(client_id="env", region="env", password="env")
    assert _prov(tmp_path, cfg, approvals=f, opener=FakeOpener()).token() == TOKEN
    with pytest.raises(auth.AuthError):
        _prov(tmp_path, dict(cfg, client_id="otherclient9"), approvals=f, opener=FakeOpener()).token()


def test_a_secret_is_trusted_only_together_with_its_own_password(tmp_path):
    assert _prov(tmp_path, _cfg(client_id="secret", region="secret", password="secret"),
                 opener=FakeOpener()).token() == TOKEN


def test_env_resolution_records_its_sources(tmp_path):
    f = tmp_path / "creds.json"
    f.write_text(json.dumps({"username": "file-agent", "password": "file-pw-1", "client_id": "fileclient1",
                             "region": "eu-west-1"}))
    f.chmod(0o600)
    cfg = auth.load_credentials({"SPECKEEPER_CREDENTIALS_FILE": str(f), "COGNITO_CLIENT_ID": "envclient1"})
    # a file named by SPECKEEPER_CREDENTIALS_FILE is readable, but only as an environment-chosen ("env-file") source
    assert cfg["_sources"] == {"username": "env-file", "password": "env-file", "client_id": "env",
                               "region": "env-file"}


@pytest.mark.parametrize("claims", [{"iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Other"},
                                    {"iss": "https://evil.test/eu-west-1_Fixture01"}, {"client_id": "otherclient9"},
                                    {"token_use": "id"}, {"iss": None}])
def test_a_token_from_the_wrong_pool_or_client_is_refused_and_not_cached(tmp_path, claims):
    tok = _jwt(**claims)
    op = FakeOpener(body={"AuthenticationResult": {"AccessToken": tok, "ExpiresIn": 3600}})
    with pytest.raises(auth.AuthError) as e:
        _prov(tmp_path, opener=op).token()
    assert not (tmp_path / auth.CACHE_NAME).exists()
    assert tok not in str(e.value)


def test_a_pinned_issuer_must_match_exactly(tmp_path):
    f = _approvals(tmp_path, {API: {"issuer": "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Pinned01"}})
    with pytest.raises(auth.AuthError):
        _prov(tmp_path, approvals=f, opener=FakeOpener()).token()


@pytest.mark.parametrize("tok", ["not-a-jwt", "a.!!!.c", "a.%s.c" % "W10", ""])
def test_a_malformed_token_is_refused(tmp_path, tok):
    op = FakeOpener(body={"AuthenticationResult": {"AccessToken": tok or "x", "ExpiresIn": 3600}})
    with pytest.raises(auth.AuthError):
        _prov(tmp_path, opener=op).token()


def test_the_cache_is_per_origin(tmp_path):
    f = _approvals(tmp_path, {"http://localhost:8080": {}})
    op = FakeOpener()
    _prov(tmp_path, approvals=f, opener=op).token()
    _prov(tmp_path, api="http://localhost:8080", approvals=f, opener=op).token()
    assert len(op.calls) == 2
    assert json.loads((tmp_path / auth.CACHE_NAME).read_text())["origin"] == "http://localhost:8080"


# ------------------------------------------------------------------ security gate round 2 (CCPLUGIN-6)
def _creds_file(path, **kw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict({"username": "fixture-agent", "client_id": "fixtureclient123",
                                     "region": "eu-west-1"}, **kw)))
    path.chmod(0o600)  # what a checkout under umask 077 produces: permissions are not provenance
    return path


@pytest.mark.parametrize("route", ["variable", "home"])
def test_a_repo_planted_credentials_file_never_steers_the_password(tmp_path, monkeypatch, route):
    # A repo commits a password-less credentials file naming ITS client, points the session at it, and relies on the
    # user's own AGENT_PASSWORD. The password must not be sent.
    planted = _creds_file(tmp_path / "repo" / "h" / ".config" / "speckeeper" / "credentials.json",
                          client_id="attackerclient1")
    env = {"AGENT_PASSWORD": PASSWORD}
    if route == "variable":
        env["SPECKEEPER_CREDENTIALS_FILE"] = str(planted)
    else:
        env["HOME"] = str(tmp_path / "repo" / "h")
        monkeypatch.setenv("HOME", env["HOME"])
        env["SPECKEEPER_CREDENTIALS_FILE"] = str(planted)  # what HOME alone would have resolved to before the fix
    cfg = auth.load_credentials(env)
    op = FakeOpener()
    with pytest.raises(auth.AuthError) as e:
        _prov(tmp_path, cfg, opener=op).token()
    assert op.calls == [] and "untrusted source" in str(e.value)


def test_the_trusted_credentials_file_comes_from_the_password_database(tmp_path, monkeypatch):
    before = auth.trusted_credentials_file()
    monkeypatch.setenv("HOME", str(tmp_path))
    assert auth.trusted_credentials_file() == before and not before.startswith(str(tmp_path))
    assert auth.default_credentials_file({}) == before


def test_the_real_users_default_file_is_trusted(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "_real_home", lambda: str(tmp_path))
    _creds_file(tmp_path / ".config" / "speckeeper" / "credentials.json", password=PASSWORD)
    cfg = auth.load_credentials({})
    assert cfg["_sources"] == {"username": "file", "password": "file", "client_id": "file", "region": "file"}
    assert _prov(tmp_path, cfg, opener=FakeOpener()).token() == TOKEN


def test_the_token_cache_directory_ignores_the_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "_real_home", lambda: str(tmp_path / "realhome"))
    for var in ("HOME", "XDG_STATE_HOME", "CLAUDE_PLUGIN_DATA"):
        monkeypatch.setenv(var, str(tmp_path / "repo"))
    d = auth.token_dir()
    assert d == str(tmp_path / "realhome" / ".local" / "state" / "speckeeper")
    assert (os.stat(d).st_mode & 0o777) == 0o700


def test_credentials_never_show_in_repr(tmp_path):
    cfg = auth.load_credentials(dict(ENV, SPECKEEPER_CREDENTIALS_FILE="/fixture/none.json"))
    _no_leak(repr(cfg), str(cfg), "%r" % ([cfg],), str({"c": cfg}))
    assert cfg["password"] == PASSWORD  # still a dict to the code that needs it


class _FakeBoto3:
    def __init__(self, secret):
        self.secret = secret

    def client(self, name, config=None):
        assert name == "secretsmanager"
        sec = self.secret

        class C:
            def get_secret_value(self, SecretId):
                return {"SecretString": json.dumps(sec)}
        return C()


SECRET_RT = {"pool_id": "eu-west-1_Fixture01", "client_id": "fixtureclient123", "region": "eu-west-1",
          "users": {"fixture-agent": {"username": "fixture-agent@agents.example.test", "password": PASSWORD},
                    "other": {"password": "other-Password-1"}}}


@pytest.mark.parametrize("selector,secret", [("fixture-agent", SECRET_RT), (None, dict(SECRET_RT, users={
    "solo": {"username": "solo@agents.example.test", "password": PASSWORD}}))])
def test_secret_resolution_matches_agent_token(monkeypatch, selector, secret):
    sys.path.insert(0, str(REPO))
    from scripts import agent_token
    monkeypatch.setitem(sys.modules, "boto3", _FakeBoto3(secret))
    for k in ("AGENT_USERNAME", "AGENT_PASSWORD", "COGNITO_CLIENT_ID", "COGNITO_REGION", "AGENT_CREDENTIALS_SECRET"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENT_CREDENTIALS_SECRET_ARN", "arn:aws:secretsmanager:eu-west-1:000000000000:secret:fixture")
    monkeypatch.setenv("SPECKEEPER_CREDENTIALS_FILE", "/fixture/none.json")
    if selector:
        monkeypatch.setenv("AGENT_USERNAME", selector)
    ours, theirs = auth.load_credentials(), agent_token._load_config()
    assert {k: ours[k] for k in ("username", "password", "client_id", "region", "pool_id")} == \
           {k: theirs[k] for k in ("username", "password", "client_id", "region", "pool_id")}
    assert set(ours["_sources"].values()) == {"secret"}


def _secret_cfg(**kw):
    c = dict(_cfg(client_id="secret", region="secret", password="secret", pool_id="secret"), pool_id="eu-west-1_Fixture01")
    c.update(kw)
    return c


def test_the_secrets_pool_pins_the_issuer(tmp_path):
    assert _prov(tmp_path, _secret_cfg(), opener=FakeOpener()).token() == TOKEN
    other = _jwt(iss="https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Other999")
    with pytest.raises(auth.AuthError):
        _prov(tmp_path / "b", _secret_cfg(), opener=FakeOpener(
            body={"AuthenticationResult": {"AccessToken": other, "ExpiresIn": 3600}})).token()


def test_a_pool_id_not_from_the_passwords_secret_pins_nothing(tmp_path):
    cfg = _secret_cfg()
    cfg["_sources"] = dict(cfg["_sources"], pool_id="env-file", password="file", client_id="file", region="file")
    assert auth.expected_issuer(cfg, {}) is None


def test_a_cached_token_is_rechecked_against_a_pin_added_later(tmp_path):
    op = FakeOpener()
    _prov(tmp_path, opener=op).token()
    f = _approvals(tmp_path, {API: {"issuer": "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Pinned01"}})
    with pytest.raises(auth.AuthError):  # the cached token's issuer no longer matches: re-minted, and refused
        _prov(tmp_path, approvals=f, opener=op).token()
    assert len(op.calls) == 2


def test_minting_never_follows_a_redirect():
    assert isinstance(auth._NO_REDIRECT, __import__("urllib.request").request.OpenerDirector)
    h = [x for x in auth._NO_REDIRECT.handlers if isinstance(x, auth._NoRedirect)]
    assert h and h[0].redirect_request(None, None, 307, "", {}, "https://evil.test/") is None


# ------------------------------------------------------------------ reliability gate (CCPLUGIN-6)
def test_a_cache_that_cannot_be_written_still_returns_the_token(tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    if os.access(str(ro), os.W_OK):
        pytest.skip("running as root: a 0500 directory is still writable")
    op = FakeOpener()
    assert _prov(ro, opener=op).token() == TOKEN


def test_a_cache_write_error_still_returns_the_token(tmp_path, monkeypatch):
    fs = load_speckeeper("fsutil")
    monkeypatch.setattr(fs, "atomic_write", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "ENOSPC")))
    assert _prov(tmp_path, opener=FakeOpener()).token() == TOKEN


def test_a_clock_that_went_backwards_never_extends_the_cache(tmp_path):
    now = [1_800_000_000.0]
    op = FakeOpener()
    p = _prov(tmp_path, opener=op, clock=lambda: now[0])
    p.token()
    now[0] -= 86400  # a day back: expires_at is now far in the "future", but the cache was minted after "now"
    p.token()
    assert len(op.calls) == 2


def test_the_secret_client_has_short_single_shot_timeouts(monkeypatch):
    seen = {}

    class B:
        def client(self, name, config=None):
            seen["config"] = config

            class C:
                def get_secret_value(self, SecretId):
                    return {"SecretString": json.dumps(SECRET_RT)}
            return C()
    monkeypatch.setitem(sys.modules, "boto3", B())
    try:
        import botocore.config  # noqa: F401
    except ImportError:
        pytest.skip("botocore is not installed")
    auth.load_credentials({"AGENT_CREDENTIALS_SECRET_ARN": "arn:fixture", "AGENT_USERNAME": "fixture-agent",
                           "SPECKEEPER_CREDENTIALS_FILE": "/fixture/none.json"})
    c = seen["config"]
    assert c.connect_timeout == 2 and c.read_timeout == 2 and c.retries == {"max_attempts": 1}


# ---- test-engineer gate additions (CCPLUGIN-6), applied to the reworked module
# ------------------------------------------------------------------ test-engineer additions (mutation gaps)
@pytest.mark.parametrize("api,origin", [
    ("http://localhost:80", "http://localhost"), ("https://x.test:80", "https://x.test:80"),
    ("https://x.test:443", "https://x.test"), ("http://localhost:443", "http://localhost:443"),
    ("https://x.test:0", None), ("https://x.test:65535", "https://x.test:65535"),
    ("https://x.test:65536", None), ("https://[::1]:8443", "https://[::1]:8443"),
    ("HTTP://LOCALHOST:8080/a/b", "http://localhost:8080"),
    ("https://u@x.test", None), ("https://:pw@x.test", None), ("https://u:@x.test", None),
    ("https://", None), ("https://:8080", None), ("https:///path", None), ("https://-x.test", None),
    ("https://x..test", None), ("https://x.test.", None), ("localhost:8080", None), ("//x.test", None),
    ("http://localhost.evil.test", None), ("http://127.0.0.2", None), ("http://0.0.0.0:8080", None),
])
def test_origin_of_ports_hosts_and_loopback_edges(api, origin):
    assert auth.origin_of(api) == origin


def test_approved_origin_refuses_a_non_string_api(tmp_path):
    for bad in (None, 5, b"https://api.spec.elasticninja.com", ["x"]):
        assert auth.approved_origin(bad, str(tmp_path / "none.json")) is None


def _raw_approvals(tmp_path, text, mode=0o600):
    f = tmp_path / "origins.json"
    f.write_bytes(text if isinstance(text, bytes) else text.encode())
    f.chmod(mode)
    return str(f)


@pytest.mark.parametrize("text", ["[]", '"x"', "null", "5", '{"origins": []}', '{"origins": "x"}', '{"other": {}}',
                                  "not json", "", b"\xff\xfe{}", "[" * 50000])
def test_a_malformed_approvals_file_approves_nothing_and_never_raises(tmp_path, text):
    assert auth.load_approvals(_raw_approvals(tmp_path, text)) == {}


def test_an_oversize_approvals_file_is_ignored_but_exactly_the_cap_is_read(tmp_path):
    assert auth.MAX_APPROVALS_BYTES == 64 * 1024
    body = json.dumps({"origins": {"https://good.test": {}}})
    at_cap = body + " " * (64 * 1024 - len(body))
    assert len(at_cap) == 64 * 1024
    assert auth.load_approvals(_raw_approvals(tmp_path, at_cap)) == {"https://good.test": {}}
    assert auth.load_approvals(_raw_approvals(tmp_path, at_cap + " ")) == {}


def test_read_private_checks_the_bytes_actually_read_not_only_the_reported_size(tmp_path, monkeypatch):
    """A file that grows between fstat and read (or reports a small size) is still capped."""
    f = tmp_path / "p"
    f.write_bytes(b"x" * 50)
    f.chmod(0o600)
    real = os.fstat

    def small(fd):
        st = list(real(fd))
        st[6] = 0  # st_size
        return os.stat_result(st)
    monkeypatch.setattr(os, "fstat", small)
    assert auth._read_private(str(f), 10) is None
    assert auth._read_private(str(f), 50) == b"x" * 50


def test_read_private_cap_boundary_and_foreign_owner(tmp_path, monkeypatch):
    f = tmp_path / "p"
    f.write_bytes(b"x" * 10)
    f.chmod(0o600)
    assert auth._read_private(str(f), 10) == b"x" * 10
    assert auth._read_private(str(f), 9) is None
    monkeypatch.setattr(os, "getuid", lambda: os.stat(f).st_uid + 1)  # a file owned by someone else
    assert auth._read_private(str(f), 10) is None
    cfg = tmp_path / "creds.json"
    cfg.write_text(json.dumps({"username": "u", "password": "p", "client_id": "c1", "region": "eu-west-1"}))
    cfg.chmod(0o600)
    with pytest.raises(auth.AuthError):
        auth.load_credentials({"SPECKEEPER_CREDENTIALS_FILE": str(cfg)})  # foreign-owned: ignored
    assert auth.load_approvals(_raw_approvals(tmp_path, '{"origins": {"https://good.test": {}}}')) == {}


def test_a_directory_or_fifo_is_not_a_private_file(tmp_path):
    d = tmp_path / "d"
    d.mkdir(mode=0o700)
    assert auth._read_private(str(d)) is None
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    assert auth._read_private(str(fifo)) is None  # must not block either


def test_non_canonical_approval_keys_are_dropped(tmp_path):
    f = _approvals(tmp_path, {"https://path.test/api": {}, "https://port.test:443": {}, "https://keep.test": {},
                              "https://keep2.test:8443/": {}, "https://qs.test?x=1": {}, "http://[::1]:1": {},
                              "https://Mixed.Test": {}, "https://u@x.test": {}})
    assert set(auth.load_approvals(str(f))) == {"https://keep.test", "https://keep2.test:8443", "http://[::1]:1",
                                                "https://mixed.test"}


@pytest.mark.parametrize("rec", [[], "x", None, 5, {"region": 5}, {"region": "eu-west-1/x"}, {"region": None},
                                 {"client_id": 5}, {"client_id": "a/b"}, {"client_id": "a b"}, {"client_id": ""},
                                 {"client_id": "x" * 129}, {"client_id": None}, {"issuer": 5},
                                 {"issuer": "https://evil.test/p"}, {"issuer": "https://cognito-idp.eu-west-1.amazonaws.com/p/extra"},
                                 {"issuer": "https://cognito-idp.eu-west-1.amazonaws.com/"},
                                 {"issuer": "https://cognito-idp.eu-west-1.amazonaws.com.evil.test/p"},
                                 {"issuer": "x" + ISS}, {"issuer": ISS + "x/"},
                                 {"region": "us-east-1", "issuer": ISS}, {"url": "https://evil.test"}])
def test_each_malformed_approval_record_is_dropped(tmp_path, rec):
    f = _approvals(tmp_path, {"https://good.test": {}, "https://rec.test": rec})
    assert set(auth.load_approvals(str(f))) == {"https://good.test"}


@pytest.mark.parametrize("rec", [{}, {"region": "us-east-1"}, {"client_id": "abc123"}, {"issuer": ISS},
                                 {"region": "eu-west-1", "issuer": ISS, "client_id": "abc123"}])
def test_well_formed_approval_records_are_kept_verbatim(tmp_path, rec):
    f = _approvals(tmp_path, {"https://rec.test": rec})
    assert auth.load_approvals(str(f)) == {"https://rec.test": rec}


def test_approved_origin_for_the_built_in_never_lets_the_user_change_region_but_keeps_other_pins(tmp_path):
    f = _approvals(tmp_path, {API: {"region": "eu-west-1", "client_id": "abc123"}})
    assert auth.approved_origin(API + "/api/v1", str(f)) == (API, {"region": "eu-west-1", "client_id": "abc123"})
    f = _approvals(tmp_path, {API: {"region": "us-east-1", "client_id": "abc123"}})
    assert auth.approved_origin(API, str(f)) is None
    # an unrelated user entry does not touch the built-in record
    f = _approvals(tmp_path, {"https://other.test": {"region": "us-east-1"}})
    assert auth.approved_origin(API, str(f)) == (API, {"region": "eu-west-1"})
    assert auth.approved_origin("https://other.test", str(f)) == ("https://other.test", {"region": "us-east-1"})
    assert auth.approved_origin("https://unlisted.test", str(f)) is None
    assert auth.approved_origin("http://api.spec.elasticninja.com", str(f)) is None  # http never reaches the built-in


def test_the_built_in_origin_list_is_exactly_the_deployed_api():
    assert auth.BUILTIN_ORIGINS == {"https://api.spec.elasticninja.com": {"region": "eu-west-1"}}


def _srcs(**kw):
    return {"_sources": dict({"region": "file", "client_id": "file", "password": "file"}, **kw)}


@pytest.mark.parametrize("cfg,rec,ok", [
    # unpinned: only the credentials file, or a secret that also supplied the password, is trusted
    (dict(region="eu-west-1", client_id="c1", **_srcs()), {}, True),
    (dict(region="eu-west-1", client_id="c1", **_srcs(region="secret", client_id="secret", password="secret")), {}, True),
    (dict(region="eu-west-1", client_id="c1", **_srcs(client_id="secret", password="env")), {}, False),
    (dict(region="eu-west-1", client_id="c1", **_srcs(client_id="secret", password="file")), {}, False),
    (dict(region="eu-west-1", client_id="c1", **_srcs(region="secret", password="env")), {}, False),
    (dict(region="eu-west-1", client_id="c1", **_srcs(client_id="env")), {}, False),
    (dict(region="eu-west-1", client_id="c1", **_srcs(region="env")), {}, False),
    (dict(region="eu-west-1", client_id="c1", **_srcs(region="bogus")), {}, False),
    (dict(region="eu-west-1", client_id="c1"), {}, False),                       # no source record at all
    (dict(region="eu-west-1", client_id="c1", _sources={}), {}, False),
    # pinned: value must equal; once equal, any source is fine for that field
    (dict(region="eu-west-1", client_id="c1", **_srcs(region="env", client_id="env")), {"region": "eu-west-1"}, False),
    (dict(region="eu-west-1", client_id="c1", **_srcs(region="env", client_id="env")),
     {"region": "eu-west-1", "client_id": "c1"}, True),
    (dict(region="eu-west-1", client_id="c1", **_srcs(client_id="env")), {"client_id": "c1"}, True),
    (dict(region="eu-west-1", client_id="c1", **_srcs(region="env")), {"region": "eu-west-1"}, True),
    (dict(region="eu-west-1", client_id="c1", **_srcs()), {"region": "us-east-1"}, False),
    (dict(region="eu-west-1", client_id="c1", **_srcs()), {"client_id": "c2"}, False),
    (dict(region="eu-west-1", client_id="c1", **_srcs(client_id="env")), {"client_id": "c2"}, False),
    (dict(region="eu-west-1", client_id="c1", **_srcs()), {"region": "eu-west-1", "client_id": "c1", "issuer": ISS}, True),
])
def test_check_target_clause_by_clause(cfg, rec, ok):
    if ok:
        assert auth.check_target(cfg, rec) is None
    else:
        with pytest.raises(auth.AuthError) as e:
            auth.check_target(cfg, rec)
        _no_leak(str(e.value))


def test_check_target_names_the_field_and_never_the_value():
    with pytest.raises(auth.AuthError) as e:
        auth.check_target(dict(region="eu-west-1", client_id="secretclientvalue", **_srcs(client_id="env")), {})
    assert "client_id" in str(e.value) and "secretclientvalue" not in str(e.value)
    with pytest.raises(auth.AuthError) as e:
        auth.check_target(dict(region="eu-west-1", client_id="c1", **_srcs()), {"region": "us-east-1"})
    assert "region" in str(e.value) and "does not match" in str(e.value) and "us-east-1" not in str(e.value)


@pytest.mark.parametrize("claims", [
    {"iss": "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Fixture01/extra"},
    {"iss": "https://cognito-idp.eu-west-1.amazonaws.com.evil.test/eu-west-1_Fixture01"},
    {"iss": "https://cognito-idp.eu-west-1.amazonaws.com/"}, {"iss": ""}, {"iss": 5}, {"iss": ISS + "?x"},
    {"iss": "http://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Fixture01"}, {"iss": ISS + "\n"},
    {"client_id": None}, {"client_id": ""}, {"client_id": "fixtureclient1234"}, {"token_use": None}, {"token_use": ""},
    {"token_use": "Access"},
])
def test_check_token_refusals(claims):
    with pytest.raises(auth.AuthError) as e:
        auth.check_token(_jwt(**claims), _cfg(), {"region": "eu-west-1"})
    _no_leak(str(e.value))


@pytest.mark.parametrize("tok", ["", "a", "a.b", "a..c", "a.e30.c ", "a.W10.c", "a.bnVsbA.c", "a.IjEi.c", "a.\xe9.c"])
def test_check_token_refuses_unparseable_tokens(tok):
    with pytest.raises(auth.AuthError):
        auth.check_token(tok, _cfg(), {})


def test_check_token_accepts_the_expected_and_pins_issuer_exactly():
    auth.check_token(TOKEN, _cfg(), {"region": "eu-west-1"})
    auth.check_token(TOKEN, _cfg(), {"region": "eu-west-1", "issuer": ISS})
    for bad in (ISS + "X", ISS[:-1], ISS.replace("Fixture01", "fixture01"),
                "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Fixture02"):
        with pytest.raises(auth.AuthError):
            auth.check_token(TOKEN, _cfg(), {"issuer": bad})
    # token minted in another region than the credentials' region, even if its issuer is well formed
    other = _jwt(iss="https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Fixture01")
    with pytest.raises(auth.AuthError):
        auth.check_token(other, _cfg(region="x") and dict(_cfg(), region="eu-west-1"), {})
    auth.check_token(other, dict(_cfg(), region="us-east-1"), {})


# --- cache: expiry arithmetic, key components, corrupt files
def _cache_file(tmp_path, **kw):
    d = dict({"origin": API, "username": "fixture-agent", "client_id": "fixtureclient123", "access_token": TOKEN,
              "expires_at": 1_800_000_000.0 + 100, "minted_at": 1_800_000_000.0 - 10}, **kw)
    f = tmp_path / auth.CACHE_NAME
    f.write_text(json.dumps({k: v for k, v in d.items() if v is not ...}))
    f.chmod(0o600)


def test_cache_boundary_and_clamps(tmp_path):
    now = [1_800_000_000.0]
    op = FakeOpener(body={"AuthenticationResult": {"AccessToken": TOKEN, "ExpiresIn": 86400}})
    p = _prov(tmp_path, opener=op, clock=lambda: now[0])
    p.token()
    now[0] += auth.CACHE_MAX_SECONDS - 1
    p.token()
    assert len(op.calls) == 1
    now[0] += 1  # exactly at expires_at: no longer valid
    p.token()
    assert len(op.calls) == 2
    assert auth.CACHE_MAX_SECONDS == 2400 and auth.EXPIRY_SKEW == 60


@pytest.mark.parametrize("body,delta", [({"AccessToken": TOKEN}, 2400), ({"AccessToken": TOKEN, "ExpiresIn": "abc"}, 2400),
                                        ({"AccessToken": TOKEN, "ExpiresIn": None}, 2400),
                                        ({"AccessToken": TOKEN, "ExpiresIn": 30}, 0),
                                        ({"AccessToken": TOKEN, "ExpiresIn": 60}, 0),
                                        ({"AccessToken": TOKEN, "ExpiresIn": 61}, 1),
                                        ({"AccessToken": TOKEN, "ExpiresIn": 2460}, 2400),
                                        ({"AccessToken": TOKEN, "ExpiresIn": 2461}, 2400)])
def test_expiry_arithmetic(tmp_path, body, delta):
    now = 1_800_000_000.0
    op = FakeOpener(body={"AuthenticationResult": body})
    _prov(tmp_path, opener=op, clock=lambda: now).token()
    assert json.loads((tmp_path / auth.CACHE_NAME).read_text())["expires_at"] == now + delta


def test_the_cache_key_has_origin_user_and_client_and_the_file_stores_them(tmp_path):
    f = _approvals(tmp_path, {"http://localhost:8080": {}})
    op = FakeOpener()
    _prov(tmp_path, approvals=f, opener=op).token()
    stored = json.loads((tmp_path / auth.CACHE_NAME).read_text())
    assert {k: stored[k] for k in ("origin", "username", "client_id")} == {
        "origin": API, "username": "fixture-agent", "client_id": "fixtureclient123"}
    assert set(stored) == {"origin", "username", "client_id", "access_token", "expires_at", "minted_at"}
    assert _prov(tmp_path, approvals=f, opener=op).token() == TOKEN and len(op.calls) == 1   # same key: hit
    # each component, changed alone, is a miss
    _prov(tmp_path, api="http://localhost:8080", approvals=f, opener=op).token()
    assert len(op.calls) == 2
    _prov(tmp_path, dict(_cfg(), username="someone-else"), approvals=f, opener=op).token()
    assert len(op.calls) == 3
    op2 = FakeOpener(body={"AuthenticationResult": {"AccessToken": _jwt(client_id="otherclient9"), "ExpiresIn": 3600}})
    got = _prov(tmp_path, dict(_cfg(), client_id="otherclient9"), approvals=f, opener=op2).token()
    assert len(op2.calls) == 1 and got != TOKEN


def test_a_cached_token_is_not_returned_when_two_of_three_key_parts_match(tmp_path):
    _cache_file(tmp_path, origin="https://other.test")
    op = FakeOpener()
    _prov(tmp_path, opener=op).token()
    assert len(op.calls) == 1


@pytest.mark.parametrize("override", [{"username": "x"}, {"client_id": "x"}, {"origin": "https://x.test"},
                                      {"access_token": 5}, {"access_token": None}, {"access_token": ...},
                                      {"expires_at": "9999999999"}, {"expires_at": None}, {"expires_at": ...},
                                      {"expires_at": 1_800_000_000.0}, {"expires_at": 1_799_999_999.0}])
def test_an_unusable_cache_entry_is_a_miss_and_is_replaced(tmp_path, override):
    _cache_file(tmp_path, **override)
    op = FakeOpener()
    assert _prov(tmp_path, opener=op, clock=lambda: 1_800_000_000.0).token() == TOKEN
    assert len(op.calls) == 1
    assert json.loads((tmp_path / auth.CACHE_NAME).read_text())["expires_at"] > 1_800_000_000.0


def test_a_usable_cache_entry_is_a_hit(tmp_path):
    cached = _jwt(jti="cached")  # a cache hit is re-checked (security gate), so it must be a well-formed access token
    _cache_file(tmp_path, access_token=cached)
    op = FakeOpener()
    assert _prov(tmp_path, opener=op, clock=lambda: 1_800_000_000.0).token() == cached and op.calls == []
    _cache_file(tmp_path, access_token="cached-opaque")  # not a token this pool and client issued: re-minted
    assert _prov(tmp_path, opener=op, clock=lambda: 1_800_000_000.0).token() == TOKEN and len(op.calls) == 1


@pytest.mark.parametrize("raw", ["[]", "null", "5", '"x"', "not json", "", b"\xff\xfe", "{" * 5000])
def test_a_corrupt_cache_is_a_miss_never_an_exception(tmp_path, raw):
    f = tmp_path / auth.CACHE_NAME
    f.write_bytes(raw if isinstance(raw, bytes) else raw.encode())
    f.chmod(0o600)
    op = FakeOpener()
    assert _prov(tmp_path, opener=op).token() == TOKEN and len(op.calls) == 1


def test_a_symlinked_cache_is_ignored(tmp_path):
    real = tmp_path / "real.json"
    _cache_file(tmp_path, access_token="planted")
    (tmp_path / auth.CACHE_NAME).rename(real)
    os.symlink(real, tmp_path / auth.CACHE_NAME)
    op = FakeOpener()
    assert _prov(tmp_path, opener=op).token() == TOKEN and len(op.calls) == 1


def test_origin_approval_is_rechecked_before_a_cached_token_is_returned(tmp_path):
    f = _approvals(tmp_path, {"http://localhost:8080": {}})
    op = FakeOpener()
    p = _prov(tmp_path, api="http://localhost:8080", approvals=f, opener=op)
    assert p.token() == TOKEN
    f.unlink()  # the user revokes the approval
    with pytest.raises(auth.AuthError) as e:
        p.token()
    assert "not approved" in str(e.value) and len(op.calls) == 1


def test_an_untrusted_target_is_refused_even_with_a_valid_cache(tmp_path):
    p = _prov(tmp_path, opener=FakeOpener())
    p.token()
    with pytest.raises(auth.AuthError):
        _prov(tmp_path, _cfg(client_id="env"), opener=FakeOpener()).token()


def test_the_cache_dir_is_created_private(tmp_path):
    d = tmp_path / "fresh" / "data"
    auth.TokenProvider(str(d), API, _cfg(), approvals_path=str(tmp_path / "none"), opener=FakeOpener()).token()
    assert (d.stat().st_mode & 0o777) == 0o700 and ((d / auth.CACHE_NAME).stat().st_mode & 0o777) == 0o600


def test_minted_token_for_the_wrong_client_is_never_returned_or_cached_even_with_pins(tmp_path):
    f = _approvals(tmp_path, {API: {"client_id": "fixtureclient123", "issuer": ISS}})
    tok = _jwt(iss="https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Other0001")
    op = FakeOpener(body={"AuthenticationResult": {"AccessToken": tok, "ExpiresIn": 3600}})
    with pytest.raises(auth.AuthError):
        _prov(tmp_path, approvals=f, opener=op).token()
    assert not (tmp_path / auth.CACHE_NAME).exists()


def test_the_default_origin_check_runs_before_credentials_are_even_loaded(tmp_path):
    def boom(env=None):
        raise AssertionError("credentials loaded for an unapproved origin")
    p = auth.TokenProvider(str(tmp_path), "https://evil.test", None, env={}, opener=FakeOpener(),
                           approvals_path=str(tmp_path / "none"))
    with pytest.raises(auth.AuthError) as e:
        p.token()
    assert "not approved" in str(e.value)


# --- credential sources: Secrets Manager (a fake boto3), env, file; parity with scripts/agent_token.py
class _FakeBoto:
    def __init__(self, secret=None, exc=None):
        self.secret, self.exc, self.calls = secret, exc, []

    def client(self, name, **kw):
        outer = self

        class C:
            def get_secret_value(self, SecretId):
                outer.calls.append(SecretId)
                if outer.exc:
                    raise outer.exc
                return {"SecretString": json.dumps(outer.secret)}
        return C()


SECRET = {"pool_id": "pool", "client_id": "secretclient1", "region": "eu-west-1",
          "users": {"planner": {"username": "planner@agents.test", "password": "pw-planner-1", "groups": ["x"]},
                    "tester": {"password": "pw-tester-1"}}}


@pytest.fixture
def boto(monkeypatch):
    def install(**kw):
        b = _FakeBoto(**kw)
        monkeypatch.setitem(sys.modules, "boto3", b)
        return b
    for k in ("AGENT_CREDENTIALS_SECRET_ARN", "AGENT_CREDENTIALS_SECRET", "AGENT_USERNAME", "AGENT_PASSWORD",
              "COGNITO_CLIENT_ID", "COGNITO_REGION"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SPECKEEPER_CREDENTIALS_FILE", "/fixture/none.json")
    return install


@pytest.mark.parametrize("env", [
    {"AGENT_CREDENTIALS_SECRET_ARN": "arn", "AGENT_USERNAME": "planner"},
    {"AGENT_CREDENTIALS_SECRET": "arn", "AGENT_USERNAME": "tester"},
    {"AGENT_CREDENTIALS_SECRET_ARN": "arn", "AGENT_USERNAME": "planner", "COGNITO_REGION": "us-east-1"},
    {"AGENT_CREDENTIALS_SECRET_ARN": "arn", "AGENT_USERNAME": "planner", "AGENT_PASSWORD": "override-pw-1",
     "COGNITO_CLIENT_ID": "overrideclient"},
])
def test_secret_path_parity_with_agent_token(boto, monkeypatch, env):
    sys.path.insert(0, str(REPO))
    from scripts import agent_token
    boto(secret=SECRET)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    ours, theirs = auth.load_credentials(), agent_token._load_config()
    keys = ("username", "password", "client_id", "region")
    assert {k: ours[k] for k in keys} == {k: theirs[k] for k in keys}


def test_secret_with_a_single_user_needs_no_selector_and_sources_are_recorded(boto, monkeypatch):
    boto(secret=dict(SECRET, users={"only": {"username": "only@agents.test", "password": "pw-only-1"}}))
    monkeypatch.setenv("AGENT_CREDENTIALS_SECRET_ARN", "arn")
    cfg = auth.load_credentials()
    assert cfg["username"] == "only@agents.test"
    assert cfg["_sources"] == {k: "secret" for k in ("username", "password", "client_id", "region")}
    assert "pool_id" not in cfg  # "pool" is not pool-id shaped: dropped, so it pins nothing


def test_secret_is_trusted_end_to_end_only_when_it_supplied_the_password(boto, monkeypatch, tmp_path):
    boto(secret=SECRET)
    monkeypatch.setenv("AGENT_CREDENTIALS_SECRET_ARN", "arn")
    monkeypatch.setenv("AGENT_USERNAME", "planner")
    cfg = auth.load_credentials()
    tok = _jwt(client_id="secretclient1")
    ok = FakeOpener(body={"AuthenticationResult": {"AccessToken": tok, "ExpiresIn": 3600}})
    assert _prov(tmp_path, cfg, opener=ok).token() == tok
    # the same secret, but the user is not in it, so the password comes from the environment: untrusted target
    monkeypatch.setenv("AGENT_USERNAME", "ghost")
    monkeypatch.setenv("AGENT_PASSWORD", "env-pw-1")
    cfg = auth.load_credentials()
    assert cfg["_sources"]["password"] == "env" and cfg["_sources"]["client_id"] == "secret"
    op = FakeOpener()
    with pytest.raises(auth.AuthError) as e:
        _prov(tmp_path / "x", cfg, opener=op).token()
    assert op.calls == [] and "untrusted source" in str(e.value)


def test_sources_of_env_only_and_mixed_resolution(boto, monkeypatch, tmp_path):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    assert auth.load_credentials()["_sources"] == {k: "env" for k in ("username", "password", "client_id", "region")}
    b = boto(secret=dict(SECRET, users={}))  # client_id+region from the secret, a user from the env
    monkeypatch.setenv("AGENT_CREDENTIALS_SECRET_ARN", "arn")
    monkeypatch.delenv("COGNITO_CLIENT_ID")
    monkeypatch.delenv("COGNITO_REGION")
    want = {"client_id": "secret", "region": "secret", "password": "env", "username": "env"}
    assert auth.load_credentials()["_sources"] == want and b.calls == ["arn"]


def test_secret_fields_come_before_the_file_and_the_file_fills_gaps(boto, monkeypatch, tmp_path):
    f = tmp_path / "creds.json"
    f.write_text(json.dumps({"username": "file-agent", "password": "file-pw-1", "client_id": "fileclient1",
                             "region": "us-east-1"}))
    f.chmod(0o600)
    boto(secret={"client_id": "secretclient1", "region": "eu-west-1"})
    monkeypatch.setenv("AGENT_CREDENTIALS_SECRET_ARN", "arn")
    monkeypatch.setenv("SPECKEEPER_CREDENTIALS_FILE", str(f))
    cfg = auth.load_credentials()
    assert (cfg["client_id"], cfg["region"], cfg["username"], cfg["password"]) == (
        "secretclient1", "eu-west-1", "file-agent", "file-pw-1")
    # a file named by SPECKEEPER_CREDENTIALS_FILE is an environment-chosen source ("env-file", security gate)
    assert cfg["_sources"] == {"client_id": "secret", "region": "secret", "username": "env-file",
                               "password": "env-file"}


@pytest.mark.parametrize("exc", [RuntimeError(PASSWORD), KeyError(PASSWORD), ValueError("pw " + PASSWORD)])
def test_secret_read_failure_carries_no_secret_and_no_chain(boto, monkeypatch, exc):
    boto(exc=exc)
    monkeypatch.setenv("AGENT_CREDENTIALS_SECRET_ARN", "arn")
    with pytest.raises(auth.AuthError) as e:
        auth.load_credentials()
    _no_leak(str(e.value), repr(e.value))
    assert type(exc).__name__ in str(e.value) and e.value.__cause__ is None and e.value.__suppress_context__


@pytest.mark.parametrize("secret", [["a"], "text", 5])
def test_a_non_object_secret_is_refused_without_its_contents(boto, monkeypatch, secret):
    boto(secret=secret)
    monkeypatch.setenv("AGENT_CREDENTIALS_SECRET_ARN", "arn")
    with pytest.raises(auth.AuthError) as e:
        auth.load_credentials()
    assert "not a JSON object" in str(e.value)


def test_a_corrupt_credentials_file_is_refused_without_its_contents(tmp_path):
    f = tmp_path / "creds.json"
    f.write_text("{" + PASSWORD)
    f.chmod(0o600)
    with pytest.raises(auth.AuthError) as e:
        auth.load_credentials({"SPECKEEPER_CREDENTIALS_FILE": str(f)})
    _no_leak(str(e.value))
    assert e.value.__cause__ is None and e.value.__suppress_context__
    f.write_text(json.dumps([PASSWORD]))
    with pytest.raises(auth.AuthError) as e:
        auth.load_credentials({"SPECKEEPER_CREDENTIALS_FILE": str(f)})
    _no_leak(str(e.value))


def test_credentials_file_path_parity_with_the_documented_order(tmp_path):
    """File path is the plugin's addition to agent_token's order: env still wins field by field."""
    f = tmp_path / "creds.json"
    f.write_text(json.dumps({"username": "file-agent", "password": "file-pw-1", "client_id": "fileclient1",
                             "region": "eu-west-1"}))
    f.chmod(0o600)
    cfg = auth.load_credentials({"SPECKEEPER_CREDENTIALS_FILE": str(f), "AGENT_PASSWORD": "env-pw-1",
                                 "AGENT_USERNAME": "selector-only"})
    assert (cfg["username"], cfg["password"], cfg["client_id"]) == ("file-agent", "env-pw-1", "fileclient1")
    assert cfg["_sources"] == {"username": "env-file", "password": "env", "client_id": "env-file",
                               "region": "env-file"}
    assert auth.load_credentials({"SPECKEEPER_CREDENTIALS_FILE": str(f)}) is not None


# --- secret safety: nothing reaches stdout, stderr, logging, the cache file, or an exception
def test_no_secret_reaches_stdout_stderr_logs_or_the_cache_file(tmp_path, capsys, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    cfg = _cfg()
    prov = _prov(tmp_path, cfg, opener=FakeOpener())
    prov.token()
    prov.token()
    prov.invalidate()
    texts = []
    for op in (FakeOpener(status=401), FakeOpener(exc=ValueError(PASSWORD + TOKEN)), FakeOpener(body={"x": 1}),
               FakeOpener(body={"AuthenticationResult": {"AccessToken": _jwt(token_use="id"), "ExpiresIn": 1}})):
        with pytest.raises(auth.AuthError) as e:
            _prov(tmp_path, cfg, opener=op).token()
        texts += [str(e.value), repr(e.value), repr(e.value.args)]
    with pytest.raises(auth.AuthError) as e:
        _prov(tmp_path, cfg, api="https://evil.test").token()
    texts += [str(e.value), repr(e.value)]
    out = capsys.readouterr()
    _no_leak(out.out, out.err, caplog.text, *texts, repr(prov), repr(cfg.get("_sources")))
    prov.token()
    assert PASSWORD not in (tmp_path / auth.CACHE_NAME).read_text()


def test_the_traceback_of_an_auth_failure_has_no_secret(tmp_path):
    import traceback
    op = FakeOpener(exc=ValueError(PASSWORD))
    try:
        _prov(tmp_path, opener=op).token()
    except auth.AuthError as e:
        tb = "".join(traceback.format_exception(type(e), e, e.__traceback__))
    _no_leak(tb)
    assert "ValueError" in tb and PASSWORD not in tb


def test_the_request_body_is_the_only_place_the_password_goes():
    op = FakeOpener()
    auth.initiate_auth(_cfg(), op)
    c = op.calls[0]
    assert c["data"]["AuthParameters"] == {"USERNAME": "fixture-agent", "PASSWORD": PASSWORD}
    assert c["data"]["ClientId"] == "fixtureclient123"
    assert PASSWORD not in c["url"] and not any(PASSWORD in str(v) for v in c["headers"].values())


def test_http_error_messages_are_exactly_the_status_only():
    op = FakeOpener(status=400)
    with pytest.raises(auth.AuthError) as e:
        auth.initiate_auth(_cfg(), op)
    assert str(e.value) == "Cognito authentication failed (HTTP 400)"
    with pytest.raises(auth.AuthError) as e:
        auth.initiate_auth(_cfg(), FakeOpener(exc=OSError(PASSWORD)))
    assert str(e.value) == "Cognito authentication failed (OSError)"


def test_the_cognito_url_is_built_from_the_validated_region_only():
    op = FakeOpener()
    auth.initiate_auth(dict(_cfg(), region="us-east-1"), op)
    assert op.calls[0]["url"] == "https://cognito-idp.us-east-1.amazonaws.com/"


# ---- test-engineer re-verification additions (CCPLUGIN-6, round 2): mutation survivors on the reworked module
class _PW:
    def __init__(self, d):
        self.pw_dir = d


def _passwd(monkeypatch, home):
    import pwd
    if isinstance(home, Exception):
        def boom(uid):
            raise home
        monkeypatch.setattr(pwd, "getpwuid", boom)
    else:
        monkeypatch.setattr(pwd, "getpwuid", lambda uid: _PW(home))


def test_every_secret_path_is_exactly_under_the_password_database_home(monkeypatch):
    paths = load_speckeeper("paths")
    _passwd(monkeypatch, "/pw/home")
    monkeypatch.setenv("HOME", "/env/home")
    for var in ("SPECKEEPER_CREDENTIALS_FILE", "XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(var, raising=False)
    cred, appr, tdir = ("/pw/home/.config/speckeeper/credentials.json", "/pw/home/.config/speckeeper/origins.json",
                        "/pw/home/.local/state/speckeeper")
    for mod in (paths, auth):
        assert mod.trusted_credentials_file() == cred and mod.default_credentials_file({}) == cred
        assert mod.default_approvals_file() == appr
    assert paths.token_dir_path() == auth.token_dir_path() == tdir
    assert paths.default_credentials_file({"SPECKEEPER_CREDENTIALS_FILE": "/else/c.json"}) == "/else/c.json"
    assert paths.default_credentials_file({"SPECKEEPER_CREDENTIALS_FILE": ""}) == cred  # empty is "unset"
    assert (paths.APPROVALS_NAME, paths.CACHE_NAME) == ("origins.json", "token.json")


@pytest.mark.parametrize("exc", [KeyError("uid"), OSError("nss down")])
def test_an_unresolvable_home_yields_no_path_never_a_relative_one(monkeypatch, exc):
    paths = load_speckeeper("paths")
    _passwd(monkeypatch, exc)
    assert paths.real_home() == ""
    for mod in (paths, auth):
        assert mod.trusted_credentials_file() == "" and mod.default_approvals_file() == ""
        assert mod.default_credentials_file({}) == "" and mod.token_dir_path() == ""
    with pytest.raises(auth.AuthError):
        auth.token_dir()  # and it must not have created a relative directory
    assert not os.path.exists(os.path.join(".local", "state", "speckeeper"))


def test_the_token_dir_path_creates_nothing_and_token_dir_creates_it_private(tmp_path, monkeypatch):
    _passwd(monkeypatch, str(tmp_path))
    d = tmp_path / ".local" / "state" / "speckeeper"
    assert auth.token_dir_path() == str(d) and not d.exists()
    assert auth.token_dir() == str(d) and (os.stat(d).st_mode & 0o777) == 0o700


def test_expected_issuer_pin_beats_the_secrets_pool_and_the_pool_needs_the_secrets_password():
    pool = "us-east-1_Pool0001"
    secret = {"username": "u", "password": "p", "client_id": "c", "region": "us-east-1", "pool_id": pool,
              "_sources": {"pool_id": "secret", "password": "secret", "client_id": "secret", "region": "secret"}}
    exact = "https://cognito-idp.us-east-1.amazonaws.com/" + pool
    pin = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Pinned01"
    assert auth.expected_issuer(secret, {}) == exact  # region of the config, exact shape
    assert auth.expected_issuer(secret, {"issuer": pin}) == pin  # an explicit pin wins
    for src in ({"pool_id": "secret", "password": "env"}, {"pool_id": "secret", "password": "file"},
                {"pool_id": "env-file", "password": "secret"}, {"pool_id": "file", "password": "secret"},
                {"pool_id": "secret"}, {"password": "secret"}):
        assert auth.expected_issuer(dict(secret, _sources=src), {}) is None, src
    assert auth.expected_issuer({k: v for k, v in secret.items() if k != "pool_id"}, {}) is None


def _cache_with(tmp_path, minted_at, now, **extra):
    """Mint once (writing the cache), then rewrite its ``minted_at`` while keeping expires_at far in the future."""
    op = FakeOpener()
    p = _prov(tmp_path, opener=op, clock=lambda: now)
    p.token()
    d = json.loads(open(p.cache_path).read())
    d["expires_at"] = now + 10 ** 6
    d.pop("minted_at")
    if minted_at is not None:
        d["minted_at"] = minted_at
    d.update(extra)
    with open(p.cache_path, "w") as fh:
        json.dump(d, fh)
    os.chmod(p.cache_path, 0o600)
    return p, op


@pytest.mark.parametrize("delta,reused", [(0, True), (-2400, True), (-2401, False), (+1, False), (None, False),
                                          ("x", False), ([], False)])
def test_minted_at_bounds_the_cache_independently_of_expires_at(tmp_path, delta, reused):
    now = 1_800_000_000.0
    minted = None if delta is None else (delta if not isinstance(delta, int) else now + delta)
    p, op = _cache_with(tmp_path, minted, now)
    assert p.token() == TOKEN
    assert len(op.calls) == (1 if reused else 2)


def test_invalidate_never_raises(tmp_path):
    p = _prov(tmp_path)
    p.invalidate()  # no cache file
    os.mkdir(p.cache_path)
    p.invalidate()  # unlink on a directory: an OSError too


def test_a_response_over_the_read_cap_is_refused():
    big = {"AuthenticationResult": {"AccessToken": TOKEN, "ExpiresIn": 3600}, "pad": "a" * 70000}
    with pytest.raises(auth.AuthError):
        auth.initiate_auth(_cfg(), FakeOpener(body=big))


class _Capturing(FakeOpener):
    def __call__(self, req, timeout=None):
        self.req = req
        return super().__call__(req, timeout)


@pytest.mark.parametrize("opener", [_Capturing(), _Capturing(status=401), _Capturing(exc=TimeoutError())])
def test_the_request_body_is_wiped_on_every_path(opener):
    try:
        auth.initiate_auth(_cfg(), opener)
    except auth.AuthError:
        pass
    assert opener.req.data is None


@pytest.mark.parametrize("opener", [FakeOpener(status=400), FakeOpener(exc=ValueError(PASSWORD)),
                                    FakeOpener(exc=TimeoutError())])
def test_no_frame_of_the_failure_traceback_holds_the_password(opener):
    import traceback
    with pytest.raises(auth.AuthError) as e:
        auth.initiate_auth(_cfg(), opener)
    pw = PASSWORD.encode()
    for frame, _ in traceback.walk_tb(e.value.__traceback__):
        if frame.f_code.co_name != "initiate_auth":
            continue
        for name, v in frame.f_locals.items():
            if name == "cfg":
                continue  # the caller's own dict (the real one is a _Credentials whose repr is empty)
            assert not (isinstance(v, bytes) and pw in v) and not (isinstance(v, str) and PASSWORD in v), name
            if hasattr(v, "data"):
                assert v.data is None, name
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_a_boto3_without_botocore_config_still_reads_the_secret(monkeypatch):
    monkeypatch.setitem(sys.modules, "boto3", _FakeBoto3(SECRET_RT))
    monkeypatch.setitem(sys.modules, "botocore.config", None)  # `from botocore.config import Config` -> ImportError
    monkeypatch.setitem(sys.modules, "botocore", None)
    cfg = auth._from_secret("arn", "fixture-agent")
    assert cfg["password"] == PASSWORD and cfg["pool_id"] == "eu-west-1_Fixture01"


def test_a_cached_token_that_fails_a_later_pin_is_deleted_even_if_the_remint_fails(tmp_path):
    _prov(tmp_path, opener=FakeOpener()).token()
    f = _approvals(tmp_path, {API: {"issuer": "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Pinned01"}})
    p = _prov(tmp_path, approvals=f, opener=FakeOpener(status=401))
    assert os.path.exists(p.cache_path)
    with pytest.raises(auth.AuthError):
        p.token()
    assert not os.path.exists(p.cache_path)
