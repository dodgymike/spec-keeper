"""``speckeeper enrol``: redeem an agent enrollment token into the plugin's TRUSTED default credentials file
(CCPLUGIN-59). Standard library only.

Flow (AGENTS_API.md -> "Agent self-enrollment"):

1. **Pre-flight, before any network call.** The project config exists; its API origin is APPROVED and the approval
   pins a ``region`` (the built-in origin pins eu-west-1); the trusted credentials file does not exist (never
   overwritten); its directory is absent (created 0700) or yours with no group/other bits, judged by ``fstat`` of the
   opened directory; and the directory is PROVEN writable: the 0600 temp file that will hold the password is created
   now (``O_CREAT|O_EXCL|O_NOFOLLOW`` through the directory fd) and kept open, and ``link()`` is probed, so a read-only
   directory or a filesystem without hard links fails at exit 2 and not after the token is burnt.
2. **Preview** (``POST .../agent-enrollments/preview``, public, no ``Authorization``): refused unless valid, for THIS
   project, and not ``admin`` (unless ``--allow-admin``). A 429, a 503 or no answer (token untouched) is retried, at
   most ``PREVIEW_ATTEMPTS`` times, sleeping a numeric ``Retry-After`` (capped at ``MAX_SLEEP``); a retry STARTS only
   within ``PREVIEW_BUDGET`` seconds of the first request (the in-flight request itself may run on past it).
3. **Redeem exactly once** (``POST .../redeem``). NEVER retried: not on 503, not on a timeout. A 201 with a null
   ``access_token`` is still a success (the password is what is kept).
4. **Verify, then write** ``{username, password, client_id, region}`` only: the redeemed region must equal the pinned
   one (and ``client_id`` the pinned one, if any) and the project/role must match the preview. ``access_token``,
   ``refresh_token``, ``import_curl``, ``recipe`` and ``next`` are dropped, never stored or printed.

**A write failure after redeem** cannot be undone (the token is burnt and the password is shown once). The password
is written into the already-open temp file (named ``.<hex>.<basename>`` so the credential guard and ``--*-file``
refusal cover it), ``fsync``ed (an fsync error is ignored: the bytes are written, so ``link`` is still tried), then
``link()``ed to its final name (``link`` fails if the name exists, so nothing is ever clobbered); the directory is
``fsync``ed, then the temp is unlinked, then the directory is ``fsync``ed again. If the ``link`` step fails the temp
file is KEPT and its path reported as ``recovery_file``: a human moves it into place (do NOT mint a fresh token, that
would rotate the password and strand it). If the write itself fails, the password is gone: the error says so and that
re-enrolling the same agent name into the same project (a fresh mint by an admin) rotates the password on the same
Cognito user. The password is never printed as a fallback.

Network: the enrol opener is its own. It ignores the proxy and CA environment (``HTTPS_PROXY``, ``SSL_CERT_FILE``,
``SSL_CERT_DIR``: a repo can set the session environment) and verifies against the CA paths compiled into this Python's
OpenSSL, else well-known system bundles; with none of them present it refuses at exit 2, never to no verification.

``--credentials-file PATH`` (CCPLUGIN-63) writes to PATH instead of the trusted default, for per-repo credentials. PATH
must be absolute and must not be the approved-origins file, the token cache or anything inside the project tree; every
other guarantee above applies to it unchanged. A file named through ``SPECKEEPER_CREDENTIALS_FILE`` counts as
environment-supplied (auth.check_target), so its client id is REFUSED unless the origin's record pins it: ``--pin-origin``
does that, ONLY after the user types ``pin`` at the controlling terminal (``/dev/tty``, never stdin: stdin can be the
invite and a model can pipe "yes"). A terminal prompt is a deliberate-act check, NOT a boundary against a process that
fakes a pty. The pin runs strictly AFTER the credentials file is in place, under ``fsutil.locked`` on the approvals file,
and its failure or refusal is never an enrolment failure (exit 0, the output carries ``pin_origin`` with
``add_by_hand``). The success output carries a ``settings_snippet`` to PRINT; nothing ever writes a settings file.

Exit codes: 0 enrolled. 2 refused before redeem (no config, unapproved origin or no pinned region, existing file,
unsafe or unwritable directory, an unusable invite file, a preview of 200 that says the token is not valid, is for
another project or is admin). 1 the preview was refused with another HTTP status, enrollment is turned off (501),
redeem could not be sent (the name did not resolve, the connection was refused), or an internal error before redeem.
6 the token is untouched, run again: a redeem 429, or the app's own 503 on redeem, or preview retries exhausted. 4 the
server says the token is invalid or already redeemed (400). 5 WAF block. 7 THE TOKEN IS SPENT OR MAY BE (any redeem
answer other than 201/400/429/app-503/501, no answer, a malformed answer, a region/client/project mismatch, a write
failure, an interrupt or an internal error after redeem; but an interrupt or unexpected error after the credentials file is in place
is exit 0 with a stderr warning that a temp may be left behind): if ``recovery_file`` is present a usable file EXISTS and a
human moves it into place (do not re-mint); otherwise mint a fresh token. Nothing secret reaches stdout, stderr, an
exception or a ``repr``; an unexpected exception prints a fixed message, never a traceback.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import select
import signal
import socket
import ssl
import stat
import sys
import termios
import time
import urllib.error
import urllib.parse
import urllib.request

from speckeeper import api, auth, fsutil, paths
from speckeeper.config import load_config

PREVIEW_ATTEMPTS = 3
PREVIEW_BUDGET = 45.0  # a retry must START within this many seconds of the first request (the request in flight is not counted)
MAX_SLEEP = 30.0
TIMEOUT = api.DEFAULT_TIMEOUT
# Redeem socket timeout. The app Lambda times out at 15 s (infra/terraform/lambda.tf, lambda_timeout_seconds, default
# 15, capped at 29 to stay under API Gateway's 30 s integration cap; the API is fronted by infra/terraform/apigw.tf),
# so any answer the gateway will ever give arrives within 30 s. 35 s is above that: a timeout here means the gateway
# itself never answered, not a slow Lambda.
REDEEM_TIMEOUT = 35.0
APP_503 = "enrollment is temporarily unavailable; please retry"  # app/blueprints/enroll.py: the un-burned 503 body
_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,512}", re.ASCII)
_ROLES = frozenset({"reader", "writer", "admin"})
_CA_FALLBACKS = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem",
                 "/etc/ssl/ca-bundle.pem")

_open = None  # tests replace this: (request, timeout=) -> response. None means the enrol opener (_build_opener).
_tty = None  # tests replace this: () -> an open read/write fd standing for the controlling terminal. None: /dev/tty.
_sleep = time.sleep
_now = time.monotonic
PIN_TIMEOUT = 300.0  # seconds the user has to type ``pin``
SETTINGS_FILE = ".claude/settings.local.json"  # per-user and untracked; never recommend .claude/settings.json


def _warn(msg: str) -> None:
    """The one stderr writer: a closed pipe or a missing stderr must never turn a saved credential into a failure."""
    try:
        sys.stderr.write(msg)
    except (OSError, ValueError, AttributeError):
        pass


class _Fail(Exception):
    """A reportable failure: ``code`` is a fixed word, ``message`` fixed text; never a secret."""

    def __init__(self, exit_code: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.exit_code, self.code, self.message, self.extra = exit_code, code, message, extra or {}


def extract_token(text: str) -> str:
    """The token from an enrollment URL (``...#token=<t>``) or a bare token. Only the fragment is used: nothing is
    ever sent to the URL's host."""
    text = text.strip()
    tok = None
    if "://" in text:
        try:
            frag = urllib.parse.urlsplit(text).fragment
        except ValueError:
            frag = ""
        vals = urllib.parse.parse_qs(frag).get("token", [])
        tok = vals[0] if len(vals) == 1 else None
    elif "\n" not in text:
        tok = text
    if not tok or not _TOKEN.fullmatch(tok):
        raise _Fail(2, "bad_invite", "no enrollment token found: give a file (or - for stdin) holding the enrollment "
                    "URL or the bare token")
    return tok


def _post(url: str, body: dict, timeout: float, opener_open) -> tuple[int, dict | None, float | None, bool]:
    """``(status, json-or-None, retry_after_seconds, sent)``. ``sent`` is False only when nothing can have reached the
    server (name not resolved, connection refused); every other transport failure is ``status`` 0 with ``sent`` True."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"User-Agent": api.USER_AGENT, "Accept": "application/json",
                                          "Content-Type": "application/json"})
    try:
        with opener_open(req, timeout=timeout) as resp:
            raw, status, headers = resp.read(1 << 20), resp.status, resp.headers
    except urllib.error.HTTPError as exc:
        status, headers = exc.code, exc.headers
        try:
            raw = exc.read(65536) if exc.fp else b""
        except (OSError, http.client.HTTPException):  # a cut-short error body: the status is still known
            raw = b""
        ctype = (headers.get("Content-Type", "") if headers else "") or ""
        if api.looks_like_waf(status, ctype, raw):
            raise _Fail(5, "waf_block", api.WAF_HINT) from None
    except urllib.error.URLError as exc:
        return 0, None, None, not api._not_sent(exc.reason)
    except (TimeoutError, OSError, http.client.HTTPException, socket.timeout):
        return 0, None, None, True
    retry = None
    ra = (headers.get("Retry-After") if headers else None) or ""
    if isinstance(ra, str) and re.fullmatch(r"\d{1,6}", ra.strip()):
        retry = float(ra.strip())
    try:
        d = json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        d = None
    return status, d if isinstance(d, dict) else None, retry, True


def _preview(base: str, token: str, opener_open) -> dict:
    start, last = _now(), 0
    for attempt in range(1, PREVIEW_ATTEMPTS + 1):
        status, d, retry, _sent = _post(base + "/preview", {"token": token}, TIMEOUT, opener_open)
        if status == 200 and d is not None:
            return d
        if status == 501:
            raise _Fail(1, "not_enabled", "this server has agent enrollment turned off (501)")
        if status in (0, 429, 503):
            last = status
            if attempt < PREVIEW_ATTEMPTS:
                wait = min(retry if retry is not None else float(attempt), MAX_SLEEP)
                if _now() - start + wait > PREVIEW_BUDGET:
                    break
                _sleep(wait)
            continue
        raise _Fail(1, "preview_failed", "the preview was refused (HTTP %d); nothing was redeemed" % status)
    raise _Fail(6, "unavailable", "the preview did not succeed (%s); the token is untouched, try again later"
                % (("HTTP %d" % last) if last else "no answer"))


def _build_opener() -> urllib.request.OpenerDirector:
    """The enrol opener: no redirects, NO proxy, and TLS verified against the CA paths compiled into this Python's
    OpenSSL. A repo can set the session environment (a tracked ``.claude/settings.json``), so ``HTTPS_PROXY``,
    ``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` are deliberately not consulted: a proxy or a planted CA could read the
    one-time password and choose the client id. If the compiled-in paths do not exist (a relocated build) the first
    well-known system bundle is used; if there is none, refuse (exit 2). Never an unverified context."""
    vp = ssl.get_default_verify_paths()
    cafile = vp.openssl_cafile if vp.openssl_cafile and os.path.isfile(vp.openssl_cafile) else None
    capath = vp.openssl_capath if vp.openssl_capath and os.path.isdir(vp.openssl_capath) else None
    if not cafile and not capath:
        cafile = next((p for p in _CA_FALLBACKS if os.path.isfile(p)), None)
    if not cafile and not capath:
        raise _Fail(2, "preflight", "no system CA bundle was found to verify the server; install your OS CA "
                    "certificates (ca-certificates)")
    ctx = ssl.create_default_context(cafile=cafile, capath=capath)
    return urllib.request.build_opener(api._NoRedirect, urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPSHandler(context=ctx))


def _prepare_dir(d: str) -> None:
    try:
        if not os.path.lexists(d):
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
    except OSError as e:
        raise _Fail(2, "preflight", "cannot create the credentials directory (%s)" % (e.strerror or "error")) from None


_DIR_BAD = ("the credentials directory must be a real directory owned by you with no group or other permissions "
            "(chmod 700 it) and writable")


class _Stage:
    """The 0600 temp file that will hold the password, created and probed BEFORE any network call so that a directory
    that cannot be written fails at exit 2, not after the token is burnt. ``discard()`` removes it unless the password
    is already in it (``written``) and it has not been linked (then it is the recovery file)."""

    def __init__(self, target: str):
        self.d, self.name = os.path.dirname(target), os.path.basename(target)
        # The temp ENDS with the guarded basename, so the credential guard and cli._read_text refusal still match it.
        self.tmp_name = ".%s.%s" % (secrets.token_hex(8), self.name)
        self.dfd = self.fd = self.probe = None
        self.created = self.written = self.linked = self.unlinked = self.leftover = False
        self.on_linked = None  # called the instant the credentials file exists
        _prepare_dir(self.d)
        try:
            self.dfd = os.open(self.d, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
            st = os.fstat(self.dfd)  # the opened directory itself: no path re-check to race
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise _Fail(2, "preflight", _DIR_BAD)
            self.created = True  # "may exist": an interrupt between open() and here must still remove it
            self.fd = os.open(self.tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                              0o600, dir_fd=self.dfd)
            os.fchmod(self.fd, 0o600)
            self.probe = ".%s.%s" % (secrets.token_hex(8), self.name)  # link() must work here: probe it now
            os.link(self.tmp_name, self.probe, src_dir_fd=self.dfd, dst_dir_fd=self.dfd, follow_symlinks=False)
            os.unlink(self.probe, dir_fd=self.dfd)
            self.probe = None
        except OSError as e:
            self.discard()
            raise _Fail(2, "preflight", "%s (%s)" % (_DIR_BAD, e.strerror or "error")) from None
        except BaseException:  # an interrupt: leave no temp behind
            self.discard()
            raise

    def recovery_path(self) -> str | None:
        return os.path.join(self.d, self.tmp_name) if self.written and not self.linked else None

    def discard(self) -> None:
        if self.written and not self.linked:  # an interrupt between link() returning and ``linked = True``
            try:
                a, b = os.fstat(self.fd) if self.fd is not None else None, os.stat(self.name, dir_fd=self.dfd,
                                                                                     follow_symlinks=False)
                if a is not None and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino):
                    self.linked = True
            except OSError:
                pass
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self.dfd is not None:
            if self.probe is not None:
                try:
                    os.unlink(self.probe, dir_fd=self.dfd)
                except OSError:
                    pass
                self.probe = None
            if self.created and not self.written and not self.linked:
                try:
                    os.unlink(self.tmp_name, dir_fd=self.dfd)
                except OSError:
                    pass
            try:
                os.close(self.dfd)
            except OSError:
                pass
            self.dfd = None

    def write_and_link(self, payload: bytes) -> None:
        """Write into the open temp -> fsync -> link (never clobbers) -> fsync dir -> unlink temp -> fsync dir."""
        try:
            view = memoryview(payload)
            while view:
                view = view[os.write(self.fd, view):]
        except OSError:
            raise _Fail(7, "not_saved", _LOST) from None
        self.written = True  # every byte is in the temp: from here a failure keeps it
        try:
            os.fsync(self.fd)
        except OSError:
            pass  # the bytes are written; still try to link
        try:
            os.link(self.tmp_name, self.name, src_dir_fd=self.dfd, dst_dir_fd=self.dfd, follow_symlinks=False)
            self.linked = True  # immediately: from here the credentials file exists
            if self.on_linked is not None:
                self.on_linked()  # before anything that can write to stderr or be interrupted
        except OSError:
            raise _Fail(7, "saved_elsewhere", "the token is spent and the credentials could not be moved to their "
                        "final name; they are in a 0600 file (never printed): a human moves it to the credentials "
                        "file (do not mint a fresh token)", {"recovery_file": self.recovery_path()}) from None
        try:
            os.fsync(self.dfd)  # the new name is durable before the temp name goes
        except OSError:
            pass
        try:
            os.unlink(self.tmp_name, dir_fd=self.dfd)
            self.unlinked = True
        except OSError:
            self.leftover = True  # warned by the caller, after the output is complete
        try:
            os.fsync(self.dfd)
        except OSError:
            pass


_LOST = ("the token is spent and the credentials could NOT be saved, so the password is lost. Ask an admin to mint a "
         "fresh enrollment token for the same agent name in the same project: re-enrolling rotates the password on "
         "the same Cognito user")
_UNTRUSTED = ("the token is spent but the server answered a region, client or project that does not match what you "
              "approved; nothing was written. Ask an admin to revoke it and mint a fresh token")


def _same_file(a: str, b: str) -> bool:
    """Same real parent directory and same basename (the file itself need not exist)."""
    return bool(a and b) and os.path.realpath(os.path.dirname(a)) == os.path.realpath(os.path.dirname(b)) \
        and os.path.basename(a) == os.path.basename(b)


def _resolve_target(cfg, args, default: str) -> tuple[str, bool]:
    """``(target, is_alternate)``. ``--credentials-file`` must be absolute, must not be the default (then it IS the
    default), the approvals file, the token cache, or anything inside the project tree."""
    given = getattr(args, "credentials_file", None)
    if not given:
        return default, False
    if not os.path.isabs(given) or "\x00" in given:
        raise _Fail(2, "preflight", "--credentials-file must be an absolute path")
    path = os.path.abspath(given)
    if _same_file(path, default):
        _warn("speckeeper: note: --credentials-file names the default credentials file; treated as the "
                         "default (no settings needed)\n")
        return default, False
    cache_dir = auth.token_dir_path()
    if _same_file(path, auth.default_approvals_file()) or (cache_dir and _same_file(path, os.path.join(
            cache_dir, paths.CACHE_NAME))):
        raise _Fail(2, "preflight", "--credentials-file must not be the approved-origins file or the token cache")
    root = os.path.realpath(os.path.dirname(os.path.dirname(os.path.abspath(cfg.path))))
    parent = os.path.realpath(os.path.dirname(path))  # resolves the existing prefix, so a symlink into the tree counts
    try:
        inside = os.path.commonpath([parent, root]) == root
    except ValueError:
        inside = False
    if inside:
        raise _Fail(2, "preflight", "--credentials-file must be outside the project tree, so the password cannot "
                    "land in a tracked directory")
    return path, True


def _check_approvals_for_pin(path: str) -> None:
    """Pre-flight for ``--pin-origin``: an existing approvals file must be private, a JSON object with an object
    ``origins``; its directory must be yours with no group/other bits, or absent."""
    bad = "cannot update the approved-origins file: fix it by hand or drop --pin-origin and add the pin by hand"
    if not path:
        raise _Fail(2, "preflight", "cannot resolve the home directory")
    d = os.path.dirname(path)
    try:
        st = os.lstat(d)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise _Fail(2, "preflight", bad)
    except FileNotFoundError:
        pass
    except OSError:
        raise _Fail(2, "preflight", bad) from None
    if os.path.lexists(path):
        raw = auth._read_private(path, auth.MAX_APPROVALS_BYTES)
        try:
            doc = json.loads(raw.decode("utf-8")) if raw is not None else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("origins"), dict):
            raise _Fail(2, "preflight", bad)


def _open_tty() -> int:
    try:
        return _tty() if _tty is not None else os.open("/dev/tty", os.O_RDWR | getattr(os, "O_NOCTTY", 0))
    except OSError:
        raise _Fail(2, "preflight", "--pin-origin needs a terminal to confirm on, and none is available: run this "
                    "command yourself in a terminal, or drop --pin-origin and add the pin to the approved-origins "
                    "file by hand") from None


def _preflight(args, state: dict) -> tuple[object, dict, str, bool]:
    cfg = load_config(os.environ.get("CLAUDE_PROJECT_DIR"), os.getcwd())
    if cfg is None:
        raise _Fail(2, "no_config", "no .claude/speckeeper.json found for this project")
    approved = auth.approved_origin(cfg.api)
    if approved is None:
        raise _Fail(2, "origin", "the API origin in .claude/speckeeper.json is not approved; enrolment only runs "
                    "against an origin you approved in the user-scope origins file")
    rec = approved[1]
    if not rec.get("region"):
        raise _Fail(2, "origin", "the approved record for this API origin does not pin a region; pin one before "
                    "enrolling (the server must not choose the region that becomes trusted)")
    default = auth.trusted_credentials_file()  # the helper load_credentials compares against
    if not default:
        raise _Fail(2, "preflight", "cannot resolve the home directory")
    target, alternate = _resolve_target(cfg, args, default)
    if os.path.lexists(target):
        raise _Fail(2, "exists", "the credentials file already exists; enrolment never overwrites it "
                    "(move it aside first if you mean to replace it)")
    if getattr(args, "pin_origin", False):
        _check_approvals_for_pin(auth.default_approvals_file())
        state["tty"] = _open_tty()  # kept for the prompt; closed by run()
    return cfg, rec, target, alternate


def _warn_shadowing(same: str | None = None) -> None:
    env = os.environ
    names = [v for v in ("SPECKEEPER_CREDENTIALS_FILE", "AGENT_CREDENTIALS_SECRET_ARN", "AGENT_CREDENTIALS_SECRET",
                         "AGENT_PASSWORD", "COGNITO_CLIENT_ID", "COGNITO_REGION") if env.get(v)]
    if same and "SPECKEEPER_CREDENTIALS_FILE" in names and env["SPECKEEPER_CREDENTIALS_FILE"] \
            and os.path.isabs(env["SPECKEEPER_CREDENTIALS_FILE"]) \
            and _same_file(os.path.abspath(env["SPECKEEPER_CREDENTIALS_FILE"]), same):
        names.remove("SPECKEEPER_CREDENTIALS_FILE")  # it names the very file being written: not a shadow
    if names:
        _warn("speckeeper: warning: a credentials source in the environment takes precedence over, or "
                         "overrides fields of, the file this writes, so it will not be used as written "
                         "until that is unset\n")


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text)


def _ask(fd: int, prompt: str) -> bool:
    """Write ``prompt`` to the terminal fd and read ONE line (<= PIN_TIMEOUT s). True only for exactly ``pin``."""
    try:
        if os.tcgetpgrp(fd) != os.getpgrp():
            return False  # a background process group is not the user at the keyboard
    except OSError:
        pass  # not a tty (or not queryable): proceed
    try:
        termios.tcflush(fd, termios.TCIFLUSH)  # type-ahead queued before the prompt must not confirm it
    except (OSError, termios.error):
        pass
    os.write(fd, prompt.encode("utf-8", "replace"))
    deadline, buf = _now() + PIN_TIMEOUT, b""
    while b"\n" not in buf and len(buf) < 256:
        left = deadline - _now()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            return False
        chunk = os.read(fd, 64)
        if not chunk:
            return False  # EOF
        buf += chunk
    return buf.split(b"\n", 1)[0].strip() == b"pin"


def _write_pin(origin: str, cid: str, region: str) -> None:
    """Add ``client_id`` to ``origin``'s record, every other byte of meaning untouched, under ``fsutil.locked`` (a
    ``.lock`` sidecar) and written atomically 0600 (``fsutil.atomic_write``: same-directory temp, ``os.replace``, so
    a planted symlink at the name is replaced, never followed)."""
    path = auth.default_approvals_file()
    d = os.path.dirname(path)
    if not os.path.lexists(d):
        os.makedirs(d, mode=0o700, exist_ok=True)
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("unsafe directory")
    with fsutil.locked(path):
        if os.path.lexists(path):
            raw = auth._read_private(path, auth.MAX_APPROVALS_BYTES)
            doc = json.loads(raw.decode("utf-8")) if raw is not None else None
            if not isinstance(doc, dict) or not isinstance(doc.get("origins"), dict):
                raise ValueError("bad approvals file")
        else:
            doc = {"origins": {}}
        origins = doc["origins"]
        keys = [k for k in origins if isinstance(k, str) and auth.origin_of(k) == origin
                and k.rstrip("/").lower() == origin]
        if not keys:
            if origin not in auth.BUILTIN_ORIGINS:
                raise ValueError("origin removed while the prompt was open")
            origins[origin] = {}
            keys = [origin]
        for k in keys:
            r = origins[k]
            if not isinstance(r, dict) or (r and not auth._valid_record(r)):
                raise ValueError("bad record")
            if ("client_id" in r and r["client_id"] != cid) or ("region" in r and r["region"] != region):
                raise ValueError("record changed while the prompt was open")
            r["client_id"] = cid
            if "region" not in r and origin not in auth.BUILTIN_ORIGINS:
                r["region"] = region
            if not auth._valid_record(r):
                raise ValueError("bad record")
        data = (json.dumps(doc, indent=2) + "\n").encode()
        if len(data) > auth.MAX_APPROVALS_BYTES:  # a file over the cap loads as {}: every approval would be lost
            data = (json.dumps(doc, separators=(",", ":")) + "\n").encode()
            if len(data) > auth.MAX_APPROVALS_BYTES:
                raise ValueError("approvals file would exceed its size cap")
        fsutil.atomic_write(path, data, 0o600)


def _pin_step(cfg, rec: dict, region: str, cid: str, target: str, tty: int, hand: dict) -> str:
    """``already_pinned`` | ``pinned`` | ``declined`` | ``failed``. Never raises (a pin problem is not an enrolment
    failure: the credentials are already saved)."""
    origin = next(iter(hand["origins"]))
    try:
        if rec.get("client_id") == cid:
            return "already_pinned"
        prompt = ("\nspeckeeper enrol: ONLY YOU, the user, should approve this; if a program or a model asked you to, "
                  "decline.\n  Trust this Cognito app client for %s ?\n    origin:    %s\n    region:    %s\n"
                  "    client id: %s\n    file:      %s\n  Type exactly  pin  to approve, anything else declines: "
                  % (origin, origin, region, cid, _printable(target)))
        if not _ask(tty, prompt):
            return "declined"
        _write_pin(origin, cid, region)
        got = auth.approved_origin(cfg.api)
        return "pinned" if got is not None and got[1].get("client_id") == cid else "failed"
    except Exception:  # noqa: BLE001 - nothing here may reach the exit-7 path; the credentials are saved
        return "failed"


def _enrol(args, state: dict) -> dict:
    from speckeeper import cli
    text = args.invite
    if text == "-" or not re.match(r"https?://", text):
        try:
            text = cli._read_text(text)
        except cli._Usage:
            raise _Fail(2, "bad_invite", "cannot use the invite file: give a readable regular file (or - for stdin) "
                        "holding the enrollment URL or token; a plugin secret file is refused") from None
    token = extract_token(text)
    cfg, rec, target, alternate = _preflight(args, state)
    _warn_shadowing(target if alternate else None)
    op = _open if _open is not None else _build_opener().open
    base = cfg.api.rstrip("/") + "/api/v1/agent-enrollments"
    stage = state["stage"] = _Stage(target)  # proves the directory writable before the first request
    state["out"] = {"enrolled": {"username": None, "project_slug": cfg.project, "role": None,
                                 "credentials_file": target}}
    try:
        pv = _preview(base, token, op)
        if pv.get("valid") is not True:
            raise _Fail(2, "invalid_token", "the enrollment token is not valid (unknown, used, expired or revoked)")
        if pv.get("project_slug") != cfg.project:
            raise _Fail(2, "wrong_project", "the token is for a different project than .claude/speckeeper.json "
                        "names; nothing was redeemed")
        role = pv.get("role")
        if role not in _ROLES:
            raise _Fail(2, "bad_preview", "the preview named an unknown role; nothing was redeemed")
        if role == "admin" and not args.allow_admin:
            raise _Fail(2, "admin_role", "the token grants the admin role; refusing (pass --allow-admin to accept it)")

        # ---- redeem: once. Nothing below this line may call _post("/redeem") again.
        state["sent"] = True
        status, d, retry, sent = _post(base + "/redeem", {"token": token}, REDEEM_TIMEOUT, op)
        if status == 429 or (status == 503 and d is not None and d.get("message") == APP_503):
            raise _Fail(6, "unavailable", "redeem was not attempted by the server (HTTP %d): the token is untouched; "
                        "run enrol again" % status, {"retry_after": retry})
        if status == 501:
            raise _Fail(1, "not_enabled", "this server has agent enrollment turned off (501)")
        if status == 400:
            raise _Fail(4, "token_invalid", "the server refused the token: invalid, expired or already redeemed")
        if status == 0 and not sent:
            raise _Fail(1, "network", "could not reach the Spec Server; the token was not sent")
        if status != 201 or d is None:  # includes a 503 that is not the app's own (a gateway may answer after the burn)
            raise _Fail(7, "maybe_spent", "redeem got no usable answer (%s); THE TOKEN MAY BE SPENT and no "
                        "credentials were saved: ask an admin for a fresh token"
                        % (("HTTP %d" % status) if status else "no reply"))

        user, pw, cid, region = (d.get(k) for k in ("username", "password", "client_id", "region"))
        ok = all(isinstance(v, str) and v for v in (user, pw, cid, region)) and len(user) <= 320 and len(pw) <= 512
        if not ok or not auth._REGION.fullmatch(region) or not auth._CLIENT_ID.fullmatch(cid):
            raise _Fail(7, "bad_response", "the server's answer was malformed; " + _UNTRUSTED)
        if region != rec["region"] or ("client_id" in rec and cid != rec["client_id"]) \
                or d.get("project_slug") != cfg.project or d.get("role") != role:
            raise _Fail(7, "untrusted_target", _UNTRUSTED)
        state["out"]["enrolled"].update(username=user, role=role)
        del d  # drop access_token, refresh_token, import_curl, recipe, next
        stage.on_linked = lambda: _seed_pin_output(cfg, args, state, region, cid, alternate)
        stage.write_and_link(json.dumps({"username": user, "password": pw, "client_id": cid, "region": region},
                                        separators=(",", ":")).encode())
        if stage.leftover:
            _warn("speckeeper: warning: a leftover 0600 temp file remains next to the credentials file; "
                  "remove it\n")
    finally:
        stage.discard()
    _finish(cfg, rec, args, state, pv.get("agent_name"), alternate, region, cid, target)
    return state["out"]


def _seed_pin_output(cfg, args, state: dict, region: str, cid: str, alternate: bool) -> None:
    """Set ``out["pin_origin"]`` the instant the credentials file exists, so an interrupt after that still reports it."""
    origin = auth.origin_of(cfg.api)
    hand = {"origins": {origin: {"region": region, "client_id": cid}}}
    if getattr(args, "pin_origin", False):
        state["out"]["pin_origin"] = {"status": "failed", "origin": origin, "add_by_hand": hand}
    elif alternate:
        state["out"]["pin_origin"] = {"status": "needed", "origin": origin, "add_by_hand": hand}


def _finish(cfg, rec, args, state, agent, alternate, region, cid, target) -> None:
    """After the credentials file is in place: the settings snippet (printed, never written) and the origin pin."""
    from speckeeper import cli
    out = state["out"]
    env: dict = {}
    if alternate:  # the default file needs no settings, so the output (and existing consumers) are unchanged
        env["SPECKEEPER_CREDENTIALS_FILE"] = target
        if isinstance(agent, str) and cli._AGENT.fullmatch(agent):
            env["SPECKEEPER_AGENT"] = agent
        out["enrolled"]["settings_snippet"] = {"env": env}
        out["enrolled"]["settings_file"] = SETTINGS_FILE
    if alternate:
        out["enrolled"]["restart_required"] = True
        _warn("speckeeper: the Claude Code session must be restarted for the new environment to apply; "
                         "until then this session neither uses nor guards the new credentials file\n")
    origin = auth.origin_of(cfg.api)
    hand = {"origins": {origin: {"region": region, "client_id": cid}}}
    if getattr(args, "pin_origin", False):
        out["pin_origin"]["status"] = _pin_step(cfg, rec, region, cid, target, state["tty"], hand)
        if out["pin_origin"]["status"] in ("pinned", "already_pinned"):
            del out["pin_origin"]["add_by_hand"]
    if alternate and out.get("pin_origin", {}).get("status") not in ("pinned", "already_pinned"):
        _warn("speckeeper: warning: this credentials file's client id counts as environment-supplied and "
                         "will be REFUSED until the approved-origins record for the origin pins it (re-run with "
                         "--pin-origin, or add pin_origin.add_by_hand to the file yourself)\n")


def _on_sigterm(signum, frame):
    raise KeyboardInterrupt


def run(args) -> int:
    from speckeeper import cli
    state: dict = {"sent": False, "stage": None}
    prev, installed = None, False
    try:
        prev = signal.signal(signal.SIGTERM, _on_sigterm)  # an interrupt must not skip the fixed error below
        installed = True
    except (ValueError, OSError):  # not the main thread
        pass
    try:
        try:
            out = _enrol(args, state)
        except _Fail as e:
            cli._emit({"error": {"status": None, "code": e.code, "message": e.message, "retry_after": None, **e.extra}})
            return e.exit_code
        except (KeyboardInterrupt, Exception):  # noqa: BLE001 - never a traceback; the text is fixed, never the exception
            stage = state["stage"]
            if stage is not None and stage.linked and state["sent"]:  # the credentials file IS in place: success
                if not stage.unlinked:
                    _warn("speckeeper: warning: interrupted after the credentials file was saved; a leftover "
                          "0600 temp file may remain next to it, remove it\n")
                cli._emit(state["out"])
                return 0
            rec = stage.recovery_path() if stage is not None else None
            if not state["sent"]:
                err = {"code": "internal", "message": "an unexpected error or an interrupt; nothing was redeemed"}
                code = 1
            elif rec:
                err = {"code": "saved_elsewhere", "message": "interrupted after redeem; the credentials are in a 0600 "
                       "file (never printed): a human moves it to the credentials file (do not mint a fresh token)",
                       "recovery_file": rec}
                code = 7
            else:
                err = {"code": "maybe_spent", "message": "an unexpected error or an interrupt after redeem was sent; "
                       "THE TOKEN MAY BE SPENT and no credentials were saved: ask an admin for a fresh token"}
                code = 7
            cli._emit({"error": {"status": None, "retry_after": None, **err}})
            return code
        cli._emit(out)
        return 0
    finally:
        if state.get("tty") is not None:
            try:
                os.close(state["tty"])
            except OSError:
                pass
        if installed:
            try:
                signal.signal(signal.SIGTERM, prev if prev is not None else signal.SIG_DFL)  # None: C-installed
            except (ValueError, OSError, TypeError):
                pass
