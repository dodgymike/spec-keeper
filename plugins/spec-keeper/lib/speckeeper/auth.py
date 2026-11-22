"""Cognito agent-user authentication for the plugin (CCPLUGIN-6). Standard library only (boto3 optional).

The flow is ``scripts/agent_token.py``'s, ported:

* **Credentials** resolve in the same order as ``agent_token._load_config``, with one extra source:
  1. the Secrets Manager secret named by ``AGENT_CREDENTIALS_SECRET_ARN`` (or ``AGENT_CREDENTIALS_SECRET``), used
     only when ``boto3`` is importable. ``AGENT_USERNAME`` selects the user in its ``users`` map, or the single
     user if there is only one; the record's ``username`` is the Cognito sign-in name;
  2. otherwise a credentials file outside the repository: ``$SPECKEEPER_CREDENTIALS_FILE``, or
     ``~/.config/speckeeper/credentials.json``. It is JSON ``{"username", "password", "client_id", "region"}``
     and is used only if it is a regular file owned by the user with mode 0600 or stricter;
  3. env: ``AGENT_USERNAME`` / ``AGENT_PASSWORD`` / ``COGNITO_CLIENT_ID`` / ``COGNITO_REGION``. These override
     single fields from either source, exactly as in ``agent_token``.
* **InitiateAuth** (``USER_PASSWORD_AUTH``) is an UNSIGNED JSON POST to ``cognito-idp.<region>.amazonaws.com``.
  It needs no AWS credentials and no boto3.
* **Token cache.** The access token is kept in ``<data dir>/token.json``, mode 0600, written atomically, for at
  most ``CACHE_MAX_SECONDS`` (40 minutes) and never past the token's own expiry minus a 60 s skew. Callers
  re-mint once on a 401 with ``invalidate()`` and then ``token()``.

**Origin pinning (security gate P1 on CCPLUGIN-5).** The repository's ``.claude/speckeeper.json`` chooses ``api``,
and a repository can also set environment variables for a session (a tracked ``.claude/settings.json``). So
neither may decide where a token or a password goes:

* A token is handed out only for an **approved API origin**: one of ``BUILTIN_ORIGINS`` (the deployed API), or one
  the user added to the user-scope approvals file ``~/.config/speckeeper/origins.json`` (a regular file owned by the
  user, no group or other permission bits; its location cannot be changed by the environment). Plain ``http`` is
  approvable only for a loopback host, and only by the user, never built in.
* The **Cognito target** (region and app client) must be trusted for that origin before the password is sent: a
  value pinned by the origin's approval record must match, and a value that is not pinned is trusted only when it
  came from the 0600 credentials file, or from the same Secrets Manager secret as the password. A region or client
  id from the environment is used only when the approval pins the same value. (Resolution order still matches
  ``agent_token``; this is a policy check on top of it, so a mismatch is an ``AuthError``, never a silent fallback.)
* After minting, the token's ``iss`` must be the Cognito issuer of that region (and the pinned ``issuer``, if any),
  its ``client_id`` claim the client that minted it, and ``token_use`` ``access``. The token is cached per
  (origin, user, client), so a token minted for one origin is never reused for another.

**Secret safety.** The password and the token never appear in a log, an exception message, ``repr`` or stdout.
Errors are ``AuthError`` with a fixed message naming only what is missing or which step failed.
"""
from __future__ import annotations

import base64
import json
import os
import pwd
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request

from speckeeper import paths

CACHE_NAME = paths.CACHE_NAME
CACHE_MAX_SECONDS = 40 * 60
EXPIRY_SKEW = 60.0
NETWORK_TIMEOUT = 2.0
_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d", re.ASCII)
_CLIENT_ID = re.compile(r"[A-Za-z0-9]{1,128}", re.ASCII)
USER_AGENT = "spec-keeper-cc-plugin"
APPROVALS_NAME = paths.APPROVALS_NAME
MAX_APPROVALS_BYTES = 64 * 1024
#: Origins a token may go to without any user action. Holds no id: the region is public, and the app client and
#: pool come from the user's credentials (or a pin the user adds in the approvals file).
BUILTIN_ORIGINS = {"https://api.spec.elasticninja.com": {"region": "eu-west-1"}}
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*", re.ASCII)
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "[::1]"})
_ISSUER = re.compile(r"https://cognito-idp\.([a-z]{2}(?:-[a-z]+)+-\d)\.amazonaws\.com/[A-Za-z0-9_-]{1,64}", re.ASCII)
_POOL = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d_[A-Za-z0-9]{1,55}", re.ASCII)
_SOURCES = "_sources"  # key in a load_credentials result: field -> "secret" | "file" | "env"


class AuthError(RuntimeError):
    """Authentication failed. The message never contains a password, token or secret value."""


def _real_home() -> str:
    return paths.real_home()


def trusted_credentials_file() -> str:
    """See ``paths.trusted_credentials_file``; resolved through ``_real_home`` so tests can move the home."""
    h = _real_home()
    return os.path.join(h, ".config", "speckeeper", "credentials.json") if h else ""


def default_credentials_file(env=None) -> str:
    """The credentials file that is READ: ``$SPECKEEPER_CREDENTIALS_FILE``, else ``trusted_credentials_file()``.
    A file named by the variable still works, but its region and client id count as environment-supplied."""
    env = os.environ if env is None else env
    return env.get("SPECKEEPER_CREDENTIALS_FILE") or trusted_credentials_file()


def token_dir() -> str:
    """Where the token cache lives: ``~/.local/state/speckeeper`` of the REAL user, deliberately not
    ``$CLAUDE_PLUGIN_DATA``/``$XDG_STATE_HOME``/``$HOME``, so a repository cannot point the cache into its own tree
    (security gate, CCPLUGIN-6). Created 0700."""
    d = token_dir_path()
    if not d:
        raise AuthError("cannot resolve the home directory for the token cache")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def token_dir_path() -> str:
    """``token_dir()`` without creating it ("" if the home cannot be resolved)."""
    h = _real_home()
    return os.path.join(h, ".local", "state", "speckeeper") if h else ""


class _Credentials(dict):
    """The resolved credentials. ``repr``/``str`` never show a value (a traceback with locals, ``--showlocals`` or an
    error reporter would otherwise print the password)."""

    def __repr__(self) -> str:
        return "<speckeeper credentials>"

    __str__ = __repr__


MAX_PRIVATE_BYTES = 64 * 1024


def _private_file_ok(path: str) -> bool:
    """A regular file (not a symlink), owned by this user, with no group or other permission bits."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return _private_stat(st)


def _private_stat(st) -> bool:
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and (st.st_mode & 0o077) == 0


def _read_private(path: str, cap: int = MAX_PRIVATE_BYTES) -> bytes | None:
    """The bytes of a private file (see ``_private_file_ok``), checked on the OPEN descriptor (O_NOFOLLOW, fstat),
    so a swap between a check and the open cannot redirect the read. None if missing, not private, or over ``cap``."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not _private_stat(st) or st.st_size > cap:
            return None
        raw = os.read(fd, cap + 1)
        return raw if len(raw) <= cap else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _from_secret(secret_id: str, selector: str | None) -> dict:
    try:
        import boto3  # optional: only for the Secrets Manager path
    except ImportError:
        return {}
    try:
        try:
            from botocore.config import Config  # short and single-shot: botocore's defaults can take minutes
            client = boto3.client("secretsmanager", config=Config(connect_timeout=2, read_timeout=2,
                                                                  retries={"max_attempts": 1}))
        except ImportError:
            client = boto3.client("secretsmanager")
        data = json.loads(client.get_secret_value(SecretId=secret_id)["SecretString"])
    except Exception as exc:  # noqa: BLE001 - never surface secret material
        raise AuthError(f"could not read the agent-credentials secret ({type(exc).__name__})") from None
    if not isinstance(data, dict):
        raise AuthError("the agent-credentials secret is not a JSON object")
    cfg = {k: str(data[k]) for k in ("client_id", "region", "pool_id") if data.get(k)}
    users = data.get("users") if isinstance(data.get("users"), dict) else {}
    if selector is None and len(users) == 1:
        selector = next(iter(users))
    rec = users.get(selector) if selector else None
    if isinstance(rec, dict):
        cfg["username"] = str(rec.get("username") or selector)
        if rec.get("password"):
            cfg["password"] = str(rec["password"])
    return cfg


def _from_file(path: str) -> dict:
    raw = _read_private(path)
    if raw is None:
        return {}
    try:
        d = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise AuthError("the credentials file is not valid JSON") from None
    if not isinstance(d, dict):
        raise AuthError("the credentials file is not a JSON object")
    return {k: str(d[k]) for k in ("username", "password", "client_id", "region") if d.get(k)}


def load_credentials(env=None) -> dict:
    """Resolve ``{"username", "password", "client_id", "region"}``; ``AuthError`` names any missing field."""
    env = os.environ if env is None else env
    selector = env.get("AGENT_USERNAME")
    secret_id = env.get("AGENT_CREDENTIALS_SECRET_ARN") or env.get("AGENT_CREDENTIALS_SECRET")
    cfg: dict[str, str] = {}
    src: dict[str, str] = {}
    if secret_id:
        cfg = _from_secret(secret_id, selector)
        src = {k: "secret" for k in cfg}
    if not cfg.get("password"):
        f = default_credentials_file(env)
        trusted = bool(f) and f == trusted_credentials_file()
        for k, v in (_from_file(f).items() if f else ()):
            if k not in cfg:
                # Only the real user's default file is a trusted source; a file the environment named is "env-file".
                cfg[k], src[k] = v, ("file" if trusted else "env-file")
    for key, var in (("password", "AGENT_PASSWORD"), ("client_id", "COGNITO_CLIENT_ID"),
                     ("region", "COGNITO_REGION")):
        if env.get(var):
            cfg[key], src[key] = env[var], "env"
    if not cfg.get("username") and selector:
        cfg["username"], src["username"] = selector, "env"
    missing = [k for k in ("username", "password", "client_id", "region") if not cfg.get(k)]
    if missing:
        raise AuthError("missing agent auth config: " + ", ".join(missing))
    if not _REGION.fullmatch(cfg["region"]) or not _CLIENT_ID.fullmatch(cfg["client_id"]):
        raise AuthError("malformed region or client id in the agent auth config")
    if "pool_id" in cfg and not _POOL.fullmatch(cfg["pool_id"]):
        cfg.pop("pool_id")  # never trusted if malformed; only used to pin the issuer
        src.pop("pool_id", None)
    out = _Credentials(cfg)
    out[_SOURCES] = src
    return out


# ------------------------------------------------------------------------------------------ origin pinning
def default_approvals_file() -> str:
    """``~/.config/speckeeper/origins.json`` of the REAL user (the password database, not ``$HOME``). Deliberately
    not configurable through the environment, which a repository can set for a session."""
    h = _real_home()
    return os.path.join(h, ".config", "speckeeper", APPROVALS_NAME) if h else ""


def origin_of(api: str) -> str | None:
    """``scheme://host[:port]`` of an API base, lower-cased, default port dropped; None for anything that is not a
    plain https URL, or http to a loopback host (no user info, no query, no fragment)."""
    try:
        u = urllib.parse.urlsplit(api)
        port = u.port
    except (ValueError, TypeError, AttributeError):
        return None
    if u.scheme not in ("https", "http") or u.username is not None or u.password is not None or u.query \
            or u.fragment or not u.hostname:
        return None
    host = u.hostname.lower()
    if host == "::1":
        host = "[::1]"
    elif not _HOST.fullmatch(host):
        return None
    if u.scheme == "http" and host not in _LOOPBACK:
        return None
    if port is not None and not 0 < port < 65536:
        return None
    default = 443 if u.scheme == "https" else 80
    return "%s://%s%s" % (u.scheme, host, "" if port in (None, default) else ":%d" % port)


def _valid_record(rec) -> bool:
    if not isinstance(rec, dict) or set(rec) - {"region", "client_id", "issuer"}:
        return False
    if "region" in rec and not (isinstance(rec["region"], str) and _REGION.fullmatch(rec["region"])):
        return False
    if "client_id" in rec and not (isinstance(rec["client_id"], str) and _CLIENT_ID.fullmatch(rec["client_id"])):
        return False
    if "issuer" in rec:
        m = _ISSUER.fullmatch(rec["issuer"]) if isinstance(rec["issuer"], str) else None
        if not m or ("region" in rec and m.group(1) != rec["region"]):
            return False
    return True


def load_approvals(path: str | None = None) -> dict:
    """The user's approved origins: ``{"origins": {"https://host[:port]": {"region"?, "client_id"?, "issuer"?}}}``.
    A missing, loose, oversize or malformed file approves nothing extra; one bad entry drops only that entry."""
    path = path or default_approvals_file()
    raw = _read_private(path, MAX_APPROVALS_BYTES) if path else None
    if raw is None:
        return {}
    try:
        d = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return {}
    origins = d.get("origins") if isinstance(d, dict) else None
    if not isinstance(origins, dict):
        return {}
    out = {}
    for k, rec in origins.items():
        o = origin_of(k) if isinstance(k, str) else None
        if o is not None and o == k.rstrip("/").lower() and _valid_record(rec):
            out[o] = dict(rec)
    return out


def approved_origin(api: str, approvals_path: str | None = None) -> tuple[str, dict] | None:
    """``(origin, record)`` if a token may be sent to ``api``, else None. A built-in origin's record is merged with
    the user's (a user pin can add a client id or issuer, never change the built-in region)."""
    o = origin_of(api) if isinstance(api, str) else None
    if o is None:
        return None
    user = load_approvals(approvals_path)
    if o in BUILTIN_ORIGINS:
        rec = dict(user.get(o, {}))
        if rec.get("region", BUILTIN_ORIGINS[o]["region"]) != BUILTIN_ORIGINS[o]["region"]:
            return None
        rec.update(BUILTIN_ORIGINS[o])
        return o, rec
    if o in user:
        return o, user[o]
    return None


def check_target(cfg: dict, rec: dict) -> None:
    """``AuthError`` unless the Cognito region and app client in ``cfg`` are trusted for the approved origin
    ``rec`` (see the module docstring). Runs BEFORE the password is sent anywhere."""
    src = cfg.get(_SOURCES, {})
    for field in ("region", "client_id"):
        pinned = rec.get(field)
        if pinned is not None:
            if cfg[field] != pinned:
                raise AuthError(f"the agent auth {field} does not match the one approved for this API origin")
            continue
        s = src.get(field)
        if s == "file" or (s == "secret" and src.get("password") == "secret"):
            continue
        raise AuthError(f"the agent auth {field} comes from an untrusted source for this API origin; pin it in "
                        f"{APPROVALS_NAME}")


def _claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        d = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError, TypeError):
        return {}
    return d if isinstance(d, dict) else {}


def expected_issuer(cfg: dict, rec: dict) -> str | None:
    """The exact issuer a token must carry: the approval's pinned ``issuer``, else the pool named by the SAME secret
    that supplied the password (``pool_id``), else None (then only the region is checked)."""
    if "issuer" in rec:
        return rec["issuer"]
    src = cfg.get(_SOURCES, {})
    if cfg.get("pool_id") and src.get("pool_id") == "secret" and src.get("password") == "secret":
        return "https://cognito-idp.%s.amazonaws.com/%s" % (cfg["region"], cfg["pool_id"])
    return None


def check_token(token: str, cfg: dict, rec: dict) -> None:
    """``AuthError`` unless the (unverified) claims say this is an access token from the expected pool and client.
    The server verifies the signature; this check only stops a token from a foreign pool being sent on. It runs on
    every cache hit too, so a pin added after a token was cached applies at once."""
    c = _claims(token)
    iss = c.get("iss") if isinstance(c.get("iss"), str) else ""
    m = _ISSUER.fullmatch(iss)
    want = expected_issuer(cfg, rec)
    if not m or m.group(1) != cfg["region"] or (want is not None and iss != want) \
            or c.get("client_id") != cfg["client_id"] or c.get("token_use") != "access":
        raise AuthError("the minted token is not from the Cognito pool and client approved for this API origin")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # never re-send the password anywhere a 3xx points


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect)


def initiate_auth(cfg: dict, opener=None, timeout: float = NETWORK_TIMEOUT) -> tuple[str, float]:
    """USER_PASSWORD_AUTH -> (access token, expires_in seconds). Unsigned; no AWS credentials needed."""
    body = json.dumps({"AuthFlow": "USER_PASSWORD_AUTH", "ClientId": cfg["client_id"],
                       "AuthParameters": {"USERNAME": cfg["username"], "PASSWORD": cfg["password"]}}).encode()
    req = urllib.request.Request(
        f"https://cognito-idp.{cfg['region']}.amazonaws.com/", data=body, method="POST",
        headers={"Content-Type": "application/x-amz-json-1.1",
                 "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth", "User-Agent": USER_AGENT})
    del body  # the request now holds the only copy; a traceback's locals must not show the password
    try:
        with (opener or _NO_REDIRECT.open)(req, timeout=timeout) as resp:
            data = json.loads(resp.read(65536))
    except urllib.error.HTTPError as exc:
        req.data = None
        raise AuthError(f"Cognito authentication failed (HTTP {exc.code})") from None
    except Exception as exc:  # noqa: BLE001 - never surface password material
        req.data = None
        raise AuthError(f"Cognito authentication failed ({type(exc).__name__})") from None
    req.data = None
    result = data.get("AuthenticationResult") if isinstance(data, dict) else None
    token = result.get("AccessToken") if isinstance(result, dict) else None
    if not isinstance(token, str) or not token:
        raise AuthError("Cognito did not return an access token (challenge required?)")
    try:
        expires_in = float(result.get("ExpiresIn", 3600))
    except (TypeError, ValueError):
        expires_in = 3600.0
    return token, expires_in


class TokenProvider:
    """A cached access token for one agent user; ``repr`` never shows material."""

    def __init__(self, data_dir: str, api: str, cfg: dict | None = None, *, env=None, opener=None, clock=time.time,
                 approvals_path: str | None = None):
        self._dir, self._cfg, self._env, self._opener, self._clock = data_dir, cfg, env, opener, clock
        self._api, self._approvals = api, approvals_path

    @property
    def cache_path(self) -> str:
        return os.path.join(self._dir, CACHE_NAME)

    def _config(self) -> dict:
        if self._cfg is None:
            self._cfg = load_credentials(self._env)
        return self._cfg

    def _approved(self) -> tuple[str, dict]:
        a = approved_origin(self._api, self._approvals)
        if a is None:
            raise AuthError("the API origin is not approved for tokens; add it to " + APPROVALS_NAME)
        return a

    def _read_cache(self, key: dict) -> str | None:
        raw = _read_private(self.cache_path)
        if raw is None:
            return None
        try:
            d = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None
        now = self._clock()
        minted = d.get("minted_at") if isinstance(d, dict) else None
        if not (isinstance(minted, (int, float)) and minted <= now <= minted + CACHE_MAX_SECONDS):
            return None  # also a clock that went backwards: never trust the cache for longer than it existed
        if not (isinstance(d, dict) and all(d.get(k) == v for k, v in key.items())
                and isinstance(d.get("access_token"), str)
                and isinstance(d.get("expires_at"), (int, float)) and d["expires_at"] > self._clock()):
            return None
        return d["access_token"]

    def token(self) -> str:
        """An access token for ``api``. ``AuthError`` if its origin is not approved, or the Cognito target is not
        trusted for it, before any credential leaves the machine."""
        origin, rec = self._approved()
        cfg = self._config()
        check_target(cfg, rec)
        key = {"origin": origin, "username": cfg["username"], "client_id": cfg["client_id"]}
        cached = self._read_cache(key)
        if cached:
            try:
                check_token(cached, cfg, rec)  # a pin added since it was cached applies at once
                return cached
            except AuthError:
                self.invalidate()
        tok, expires_in = initiate_auth(cfg, self._opener)
        check_token(tok, cfg, rec)
        now = self._clock()
        expires_at = now + min(CACHE_MAX_SECONDS, max(0.0, expires_in - EXPIRY_SKEW))
        from speckeeper.fsutil import atomic_write
        try:
            os.makedirs(self._dir, mode=0o700, exist_ok=True)
            atomic_write(self.cache_path, json.dumps(dict(key, access_token=tok, expires_at=expires_at,
                                                          minted_at=now)).encode(), 0o600)
        except OSError:
            pass  # the cache is an optimisation: a read-only or full data dir must not discard a valid token
        return tok

    def invalidate(self) -> None:
        try:
            os.unlink(self.cache_path)
        except OSError:
            pass

    def __repr__(self) -> str:
        return "<TokenProvider>"
