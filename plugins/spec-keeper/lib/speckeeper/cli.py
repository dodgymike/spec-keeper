"""The ``speckeeper`` command line (CCPLUGIN-5 skeleton + CCPLUGIN-7 task verbs).

    speckeeper hook <Event>                        (Claude Code hooks; never fails, never prints)
    speckeeper spool-send                          (the detached telemetry sender a hook starts; never prints)
    speckeeper version
    speckeeper whoami [--verify]                   (--verify, or ``ping``: GET the project, report role/access; CCPLUGIN-64)
    speckeeper ping
    speckeeper claim-next [--epic E] [--sprint active|backlog|none|KEY] [--priority-max P1] [--lease-ttl S]
    speckeeper renew <task> [--lease-ttl S]
    speckeeper complete <task> --commit SHA [--tests-file F] [--proof-file F] [--repo R]
    speckeeper release <task> [--to todo]
    speckeeper block <task> --note-file F
    speckeeper note <task> --body-file F           (F may be "-" for stdin)
    speckeeper reserve <namespace>
    speckeeper enrol <invite-file|-|enrollment-url> [--allow-admin] [--credentials-file ABSPATH] [--pin-origin]   (CCPLUGIN-59/63; see enrol.py)
    speckeeper import <file|-> [--dry-run]         (CCPLUGIN-60; a SPEC.md or a JSON export document, up to 4 MiB)
    speckeeper export [--json] [-o PATH]           (CCPLUGIN-60; the document on stdout, or written to PATH)
    speckeeper lock acquire <resource> [--ttl S] [--note-file F]
    speckeeper lock renew <resource> --fence N [--ttl S]
    speckeeper lock release <resource> --fence N
    speckeeper milestone create|list|close|progress ...      (CCPLUGIN-68; see cmd_milestone.py)
    speckeeper sprint create|list|start|close|progress|rollover ...   (CCPLUGIN-68; see cmd_sprint.py, rollover.py; exit 8 = blocked)

* ``--agent`` (or ``$SPECKEEPER_AGENT``, else ``$AGENT_USERNAME``) is ALWAYS sent, on every task mutation
  (claim-next, renew, complete, release, status): on the deployed server the verified identity is a namespaced alias,
  never the slug, and an owned task refuses a change that names no agent (409 ``lease_not_held``).
* ``import`` and ``export`` do not need ``--agent``: the token attributes them. Re-running ``import`` after exit 7
  (``maybe_applied``) is safe for a SPEC.md or a document produced by ``export --json`` (a JSON task with no
  ``public_id`` gets a new id each time, so the error then carries ``"retry_safe": false``); a 207 (``failed`` or ``plan_failed`` is non-empty) exits 0 with ``"partial": true``
  and the server's ``failed``/``plan_failed`` lists in the output.
* Free text comes from a file or stdin, never from a shell-quoted argument.
* Output: one JSON object on stdout, plus, for task-scoped verbs, a final machine line
  ``speckeeper-event: <nonce>`` on stdout AND stderr for the binder (CCPLUGIN-8; stderr survives a stdout
  redirect, DECISIONS CCPLUGIN-2 row 5). Exit codes: 0 ok, 3 nothing to claim (204), 4 conflict (409/412),
  5 WAF block, 6 unavailable (503), 7 check before re-running (maybe_applied), 8 blocked or stuck
  (milestone/sprint verbs; planning.BLOCKED), 1 any other error, 2 usage.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import stat
import sys

from speckeeper import __version__

MAX_TEXT_BYTES = 16384  # the server's MAX_TEXT_LEN
MAX_DOC_BYTES = 4 * 1024 * 1024  # the server's default MAX_CONTENT_LENGTH: the largest import body it accepts
_AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,199}", re.ASCII)
_IDEM = re.compile(r"[A-Za-z0-9_-]{8,128}", re.ASCII)
EXIT = {"ok": 0, "error": 1, "usage": 2, "empty": 3, "conflict": 4, "waf": 5, "unavailable": 6, "check": 7}


class _Usage(Exception):
    """A caller mistake: exit 2 with a fixed message on stderr."""


def _refused_paths() -> list[str]:
    """Files a ``--*-file`` flag must never read: the plugin's own secrets (security gate, CCPLUGIN-7). A
    prompt-injected agent could otherwise post a credentials file to the shared backlog with one flag."""
    try:
        from speckeeper import paths
        out = [os.path.join(paths.token_dir_path(), paths.CACHE_NAME), paths.trusted_credentials_file(),
               paths.default_credentials_file(), paths.default_approvals_file()]
    except Exception:  # noqa: BLE001
        return []
    return [p for p in out if p]


def _cred_rule():
    """``(stat of the credentials directory, its path, name predicate)`` or None. The predicate matches the
    credentials basename and enrol's ``.<hex>.<basename>`` recovery file (NOT every file in that directory)."""
    try:
        from speckeeper import paths
        cred = paths.trusted_credentials_file()
        cdir = os.stat(os.path.dirname(cred)) if cred else None
    except Exception:  # noqa: BLE001
        return None
    if cdir is None:
        return None
    base = os.path.basename(cred)
    return cdir, os.path.dirname(cred), (lambda n: n == base or (n.startswith(".") and n.endswith("." + base)))


def _is_refused(fd: int, path: str) -> bool:
    """The opened file IS one of the plugin's secret files: same device and inode (a hard link or a symlink swapped in
    after a path check cannot slip past), or the same real path."""
    try:
        st = os.fstat(fd)
    except OSError:
        return True
    rule = _cred_rule()
    if rule is not None:
        cdir, cdir_path, _is_cred_name = rule
        try:
            pst = os.stat(os.path.dirname(os.path.realpath(path)))
            if (pst.st_dev, pst.st_ino) == (cdir.st_dev, cdir.st_ino) and _is_cred_name(
                    os.path.basename(os.path.realpath(path))):
                return True
        except OSError:
            pass
        try:  # a hard link to such a file, placed elsewhere, is the same inode
            with os.scandir(cdir_path) as it:
                for ent in it:
                    try:
                        es = ent.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if _is_cred_name(ent.name) and stat.S_ISREG(es.st_mode) and (es.st_dev, es.st_ino) == (st.st_dev, st.st_ino):
                        return True
        except OSError:
            pass
    for p in _refused_paths():
        try:
            s2 = os.stat(p)
        except OSError:
            continue
        if (s2.st_dev, s2.st_ino) == (st.st_dev, st.st_ino):
            return True
    return os.path.realpath(path) in [os.path.realpath(p) for p in _refused_paths()]


def _read_bytes(path: str, limit: int, noun: str) -> bytes:
    """Up to ``limit`` + 1 bytes (the caller checks the cap) from a regular file, or stdin for ``-``. A FIFO or
    device never blocks, a symlink is followed only to a regular file, and the plugin's secret files are refused."""
    if path == "-":
        try:
            sfd = sys.stdin.fileno()
            if stat.S_ISREG(os.fstat(sfd).st_mode) and _is_refused(sfd, "-"):  # ``< secret`` redirected in
                raise _Usage("speckeeper: refusing to send a plugin secret file as text")
        except (OSError, ValueError, AttributeError):  # no real fd (a test stream): nothing to inspect
            pass
        return sys.stdin.buffer.read(limit + 1)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError as e:
        raise _Usage(f"speckeeper: cannot open the {noun} ({e.strerror})") from None
    try:
        if _is_refused(fd, path):
            raise _Usage("speckeeper: refusing to send a plugin secret file as text")
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _Usage(f"speckeeper: the {noun} must be a regular file (or - for stdin)")
        chunks, got = [], 0
        while got <= limit:
            b = os.read(fd, min(1 << 20, limit + 1 - got))
            if not b:
                break
            chunks.append(b)
            got += len(b)
        return b"".join(chunks)
    except OSError as e:
        raise _Usage(f"speckeeper: cannot read the {noun} ({e.strerror})") from None
    finally:
        os.close(fd)


def _read_text(path: str) -> str:
    """Free text from a regular file, or stdin for ``-``: at most 16 KiB of UTF-8."""
    data = _read_bytes(path, MAX_TEXT_BYTES, "text file")
    if len(data) > MAX_TEXT_BYTES:
        raise _Usage(f"speckeeper: text longer than {MAX_TEXT_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _Usage("speckeeper: the text is not UTF-8") from None


def _read_doc(path: str) -> tuple[bytes, str]:
    """An import document: at most 4 MiB of UTF-8, returned as the raw bytes (sent as-is, never re-encoded) with its
    Content-Type. The rule: ``application/json`` when the text is a JSON object (first non-blank character ``{``
    and it parses to an object, i.e. a full-fidelity export document), else ``text/markdown`` (a SPEC.md)."""
    data = _read_bytes(path, MAX_DOC_BYTES, "import file")
    if len(data) > MAX_DOC_BYTES:
        raise _Usage(f"speckeeper: the import file is longer than {MAX_DOC_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _Usage("speckeeper: the import file is not UTF-8") from None
    # Exactly what the server's JSON parse accepts: at most ONE leading BOM, then JSON whitespace (whitespace
    # followed by a BOM is not JSON there, so it is markdown here).
    probe = (text[1:] if text.startswith("\ufeff") else text).lstrip(" \t\r\n")
    if probe.startswith("{"):
        try:
            if isinstance(json.loads(probe), dict):
                return data, "application/json"
        except ValueError:
            pass
    elif probe[:1] in ("[", '"', "-") or probe[:1].isdigit() or probe.startswith(("true", "false", "null")):
        try:
            json.loads(probe)  # valid JSON that is not an object: neither a SPEC.md nor an export document
        except ValueError:
            pass
        else:
            raise _Usage("speckeeper: the import file is neither a SPEC.md nor an export document (a JSON object)")
    return data, "text/markdown"


def _lacks_public_id(data: bytes) -> bool:
    """True when the JSON import document has a ``tasks[]`` entry with no ``public_id``: the server mints a new id
    for each such task, so re-running the import would duplicate them."""
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except ValueError:
        return False
    tasks = doc.get("tasks") if isinstance(doc, dict) else None
    return isinstance(tasks, list) and any(not (isinstance(t, dict) and t.get("public_id")) for t in tasks)


def _check_export_target(path: str) -> None:
    """``export -o PATH``: refuse a path that is not a writable file location, or that IS one of the plugin's secret
    files (same inode, or same real path when it does not exist yet)."""
    if os.path.isdir(path):
        raise _Usage("speckeeper: the export path is a directory")
    if not os.path.isdir(os.path.dirname(os.path.abspath(path))):
        raise _Usage("speckeeper: the export path's directory does not exist")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        fd = None
    if fd is not None:
        try:
            refused = _is_refused(fd, path)
        finally:
            os.close(fd)
    else:  # the landing spot, computed without opening: os.replace replaces the last component, never follows it
        real_dir = os.path.realpath(os.path.dirname(os.path.abspath(path)))
        name = os.path.basename(path)
        landing = os.path.join(real_dir, name)
        refused = landing in [os.path.realpath(p) for p in _refused_paths()]
        rule = _cred_rule()
        if rule is not None and not refused:
            try:
                ds = os.stat(real_dir)
                refused = (ds.st_dev, ds.st_ino) == (rule[0].st_dev, rule[0].st_ino) and rule[2](name)
            except OSError:
                pass
    if refused:
        raise _Usage("speckeeper: refusing to write over a plugin secret file")


def _write_atomic(path: str, data: bytes) -> None:
    """Temp file in the same directory, fsync, ``os.replace``: a reader never sees half a document, and a symlink
    at PATH is replaced, never followed. The mode is the umask's (a mirror, not a secret)."""
    d, base = os.path.split(os.path.abspath(path))
    tmp = os.path.join(d, f".{base}.{secrets.token_hex(6)}.tmp")
    fd = None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)  # O_EXCL: it is ours, or this raises
        with os.fdopen(fd, "wb") as f:
            fd = None  # the file object owns it now
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:  # best effort: make the rename itself durable
            dfd = os.open(d, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _mute_stdout() -> None:
    """After a failed stdout write, point fd 1 at /dev/null so Python's shutdown flush cannot turn exit 1 into 120."""
    try:
        fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(fd, sys.stdout.fileno())
        finally:
            os.close(fd)
    except (OSError, ValueError, AttributeError):  # no real stdout (a test stream): nothing to do
        pass


def _ctype(headers: dict) -> str:
    return next((v for k, v in headers.items() if k.lower() == "content-type"), "").split(";", 1)[0].strip().lower()


def _agent_or_none(args) -> str | None:
    a = getattr(args, "agent", None) or os.environ.get("SPECKEEPER_AGENT") or os.environ.get("AGENT_USERNAME")
    return a if a and _AGENT.fullmatch(a) else None


def _agent(args) -> str:
    a = _agent_or_none(args)
    if a is None:
        raise _Usage("speckeeper: --agent (or SPECKEEPER_AGENT) is required and must be a slug")
    return a


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="speckeeper", description="Spec Server task verbs for Claude Code agents.")
    p.add_argument("--agent", help="your agent slug (default: $SPECKEEPER_AGENT, then $AGENT_USERNAME)")
    sub = p.add_subparsers(dest="verb", required=True)
    sub.add_parser("version")
    w = sub.add_parser("whoami")
    w.add_argument("--verify", action="store_true", help="mint a token, GET the project (read-only), report role/access")
    sub.add_parser("ping", help="alias for whoami --verify")
    c = sub.add_parser("claim-next"); c.add_argument("--epic"); c.add_argument("--priority-max")
    c.add_argument("--sprint", help="only tasks in this sprint: a sprint key, backlog, active or none "
                                    "(needs a server with sprints, deployed in wave 28 or later)")
    c.add_argument("--lease-ttl", type=int)
    c.add_argument("--idempotency-key", help="re-send a claim that timed out or got 503 with the key it printed")
    r = sub.add_parser("renew"); r.add_argument("task"); r.add_argument("--lease-ttl", type=int)
    d = sub.add_parser("complete"); d.add_argument("task"); d.add_argument("--commit", required=True)
    d.add_argument("--tests-file"); d.add_argument("--proof-file"); d.add_argument("--repo")
    d.add_argument("--if-match")
    rl = sub.add_parser("release"); rl.add_argument("task"); rl.add_argument("--to", default="todo")
    rl.add_argument("--if-match")
    b = sub.add_parser("block"); b.add_argument("task"); b.add_argument("--note-file", required=True)
    n = sub.add_parser("note"); n.add_argument("task"); n.add_argument("--body-file", required=True)
    en = sub.add_parser("enrol", help="redeem an agent enrollment token into the default (or --credentials-file) credentials file")
    en.add_argument("invite", help="a file (or - for stdin) holding the enrollment URL or token; a URL is accepted "
                                   "but leaks the token to ps and shell history")
    en.add_argument("--allow-admin", action="store_true", help="accept a token that grants the admin role")
    en.add_argument("--credentials-file", help="absolute path to write instead of the default (per-repo credentials)")
    en.add_argument("--pin-origin", action="store_true", help="pin the client id for the origin, after you confirm "
                                                              "at the terminal")
    bd = sub.add_parser("bind"); bd.add_argument("task")
    rs = sub.add_parser("reserve"); rs.add_argument("namespace")
    rs.add_argument("--idempotency-key", help="re-send a reservation that timed out with the key it printed")
    im = sub.add_parser("import", help="import a SPEC.md or a JSON export document (re-running is safe for a SPEC.md or an "
                                                  "export --json document)")
    im.add_argument("file", help="the document (or - for stdin), at most 4 MiB")
    im.add_argument("--dry-run", action="store_true", help="compare a SPEC.md with the server (POST /export/diff) "
                                                           "and change nothing")
    ex = sub.add_parser("export", help="print the SPEC.md mirror (or the JSON document) of the project")
    ex.add_argument("--json", action="store_true", help="the full-fidelity JSON document instead of SPEC.md")
    ex.add_argument("-o", "--output", metavar="PATH", help="write atomically to PATH and print a summary line")
    lk = sub.add_parser("lock").add_subparsers(dest="lock_verb", required=True)
    la = lk.add_parser("acquire"); la.add_argument("resource"); la.add_argument("--ttl", type=int)
    la.add_argument("--note-file")
    lr = lk.add_parser("renew"); lr.add_argument("resource"); lr.add_argument("--fence", type=int, required=True)
    lr.add_argument("--ttl", type=int)
    lx = lk.add_parser("release"); lx.add_argument("resource"); lx.add_argument("--fence", type=int, required=True)
    from speckeeper import cmd_task_create  # ``task create`` (CCPLUGIN-80), in the shared ``task`` group (cmd_task.py)
    cmd_task_create.register(sub)
    from speckeeper import cmd_milestone, cmd_sprint  # ``milestone`` and ``sprint`` verbs (CCPLUGIN-68)
    cmd_milestone.register(sub)
    cmd_sprint.register(sub)
    return p


def _emit(obj, nonce=None) -> None:
    """One JSON line on stdout, then the nonce line on stdout. The nonce goes to stderr FIRST (it survives a
    stdout redirect, and a broken stdout must not lose it); each stream is written on its own and a broken pipe is
    tolerated (reliability gate)."""
    if nonce:
        try:
            sys.stderr.write(f"speckeeper-event: {nonce}\n")
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
    try:
        sys.stdout.write(json.dumps(obj, separators=(",", ":"), sort_keys=True) + "\n")
        if nonce:
            sys.stdout.write(f"speckeeper-event: {nonce}\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def _task_view(t) -> dict:
    """Only the fields an agent needs to act; never notes or commits (keeps output small and prose-free)."""
    if not isinstance(t, dict):
        return {}
    return {k: t.get(k) for k in ("public_id", "key", "title", "status", "owner", "version", "priority",
                                  "lease_expires_at", "epic_key") if k in t}


def _client():
    from speckeeper import api, auth
    from speckeeper.config import load_config
    cfg = load_config(os.environ.get("CLAUDE_PROJECT_DIR"), os.getcwd())
    if cfg is None:
        raise _Usage("speckeeper: no .claude/speckeeper.json found for this project")
    # A token goes only to an approved origin (CCPLUGIN-6). An unapproved loopback http API is the auth-off local
    # stack, used without a token; an unapproved https API is refused before anything is sent.
    if auth.approved_origin(cfg.api) is not None:
        tokens = auth.TokenProvider(auth.token_dir(), cfg.api)
    elif cfg.api.startswith("http://"):
        tokens = None
    else:
        raise _Usage("speckeeper: the API origin in .claude/speckeeper.json is not approved for tokens; add it "
                     "to ~/.config/speckeeper/origins.json if you trust it")
    try:
        return cfg, api.Client(cfg.api, cfg.project, tokens)
    except ValueError:
        raise _Usage("speckeeper: the project slug in .claude/speckeeper.json is invalid") from None


def _with_intent(key: str, t, event: str, project: str, agent: str, extra: dict | None = None,
                 more: dict | None = None) -> None:
    """Print a task verb's result with its nonce. The mutation already succeeded: if the intent cannot be written,
    say so in the output (``intent_error``) rather than crash, so the caller still sees what landed."""
    from speckeeper import binding
    from speckeeper.fsutil import data_dir
    view = _task_view(t)
    pid = view.get("public_id")
    try:
        if not isinstance(pid, str):
            raise ValueError("no task id in the response")
        nonce = binding.write_intent(data_dir(), event, pid, project, dict({"agent": agent}, **(extra or {})))
    except (OSError, ValueError) as e:
        _emit({key: view, "intent_error": type(e).__name__, **(more or {})})
        return EXIT["check"]  # applied on the server, but the binder will not learn of it
    _emit({key: view, **(more or {})}, nonce)
    return 0


_CLAIM_STR = re.compile(r"[A-Za-z0-9._@:+-]{1,128}")
_ROLES = (("spec-admins", "admin"), ("spec-writers", "writer"), ("spec-readers", "reader"))  # default group names


def _claim_str(v):
    return v if isinstance(v, str) and _CLAIM_STR.fullmatch(v) else None


def _identity(c, auth) -> dict:
    """username / groups / role from the cached token's UNVERIFIED claims. Never the token or any other claim;
    every value is charset-checked, anything else is dropped."""
    try:
        cl = auth._claims(c.tokens.token())
    except auth.AuthError:  # the GET already succeeded; do not lose the result to a failed re-mint
        return {"username": None, "groups": [], "role": None}
    user = _claim_str(cl.get("username")) or _claim_str(cl.get("cognito:username"))
    raw = cl.get("cognito:groups")
    groups = [g for g in (_claim_str(x) for x in raw[:32]) if g] if isinstance(raw, list) else []
    role = next((r for g, r in _ROLES if g in groups), None)
    return {"username": user, "groups": groups, "role": role}


def _verify(cfg, c, args, api, auth) -> int:
    """GET the project itself (read-only; needs read on it) and report what is knowable. This does not call
    ``GET .../members/me`` (not yet deployed; follow-up 7d352d0a), so 404 cannot tell not-a-member from
    no-such-project and no per-project role is reported."""
    out = {"project": cfg.project, "api": cfg.api, "agent": _agent_or_none(args)}
    status, perm = 200, "read"
    try:
        c.request("GET", "")
    except api.ApiError as e:
        if e.waf or e.status not in (403, 404):
            raise
        status, perm = e.status, ("forbidden" if e.status == 403 else "none")
    ident = _identity(c, auth) if c.tokens is not None else {"username": None, "groups": [], "role": None}
    member = {200: "readable", 404: "not_member_or_missing", 403: "group_denied"}[status]
    out["verify"] = {"auth": "token" if c.tokens is not None else "off", "status": status, "project_access": perm,
                     **ident, "membership": member}
    _emit(out)
    return 0 if status == 200 else EXIT["error"]


def run(argv: list[str]) -> int:
    from speckeeper import api, auth
    args = _parser().parse_args(argv)
    if args.verb == "version":
        sys.stdout.write(f"speckeeper {__version__}\n")
        return 0
    if args.verb == "enrol":
        from speckeeper import enrol
        return enrol.run(args)
    cfg, c = _client()
    try:
        if args.verb == "ping" or (args.verb == "whoami" and args.verify):
            return _verify(cfg, c, args, api, auth)
        if args.verb == "whoami":  # the agent the mutations would send (same resolution, never fatal)
            _emit({"project": cfg.project, "api": cfg.api, "agent": _agent_or_none(args)})
            return 0
        if args.verb == "import":
            data, ctype = _read_doc(args.file)
            if args.dry_run:
                if ctype != "text/markdown":
                    raise _Usage("speckeeper: --dry-run compares a SPEC.md only, not a JSON document")
                _emit({"dry_run": c.request("POST", "/export/diff", raw_body=data, content_type=ctype,
                                            read_only=True)[1]})  # writes nothing: a failure is never maybe_applied
                return 0
            unsafe_retry = ctype == "application/json" and _lacks_public_id(data)
            try:
                status, result, _ = c.request("POST", "/import", raw_body=data, content_type=ctype)
            except api.ApiError as e:
                if unsafe_retry:
                    e.retry_safe = False
                raise
            _emit({"imported": result, **({"partial": True} if status == 207 else {})})
            return 0
        if args.verb == "export":
            if args.output:
                _check_export_target(args.output)
            fmt = "json" if args.json else "markdown"
            _, doc, hdrs = c.request("GET", "/export", query={"format": "json"} if args.json else None,
                                     headers={"Accept": "application/json" if args.json else "text/markdown"},
                                     raw_response=True)
            ct = _ctype(hdrs)
            if not (("json" in ct) if args.json else ct in ("text/markdown", "text/plain")):
                raise api.ApiError(0, "bad_response", "the export answer was not the expected document type")
            if args.json:
                try:
                    ok = isinstance(json.loads(doc), dict)
                except ValueError:
                    ok = False
                if not ok:
                    raise api.ApiError(0, "bad_response", "the export answer was not a JSON object")
            if args.output:
                try:
                    _check_export_target(args.output)  # again: the path may have changed during the request
                    _write_atomic(args.output, doc)
                except OSError as e:
                    raise _Usage(f"speckeeper: cannot write the export ({e.strerror})") from None
                _emit({"exported": {"path": args.output, "format": fmt, "bytes": len(doc)}})
            else:
                try:
                    sys.stdout.buffer.write(doc)
                    sys.stdout.buffer.flush()
                except BrokenPipeError:
                    _mute_stdout()
                    return EXIT["error"]  # the reader went away; nothing useful to say
                except (OSError, ValueError):
                    _mute_stdout()
                    sys.stderr.write("speckeeper: could not write the export to stdout\n")
                    return EXIT["error"]
            return 0
        if getattr(args, "plan_run", None):  # milestone / sprint verbs (CCPLUGIN-68): no agent field is sent
            return args.plan_run(args, cfg, c)
        agent = _agent(args)
        if args.verb == "reserve":
            key = args.idempotency_key or secrets.token_hex(16)
            if not _IDEM.fullmatch(key):
                raise _Usage("speckeeper: --idempotency-key must be 8-128 letters, digits, - or _")
            try:
                r = c.reserve(args.namespace, agent, idempotency_key=key)
            except api.ApiError as e:
                e.idempotency_key = key
                raise
            _emit(dict(r, idempotency_key=key) if isinstance(r, dict) else {"reservation": r, "idempotency_key": key})
            return 0
        if args.verb == "lock":
            if args.lock_verb == "acquire":
                note = _read_text(args.note_file) if args.note_file else None
                _emit({"lock": c.lock_acquire(args.resource, agent, args.ttl, note)})
            elif args.lock_verb == "renew":
                _emit({"lock": c.lock_renew(args.resource, args.fence, agent, args.ttl)})
            else:
                c.lock_release(args.resource, args.fence, agent)
                _emit({"released": {"resource": args.resource, "fence": args.fence}})
            return 0
        if args.verb == "claim-next":
            key = args.idempotency_key or secrets.token_hex(16)
            if not _IDEM.fullmatch(key):
                raise _Usage("speckeeper: --idempotency-key must be 8-128 letters, digits, - or _")
            try:
                t = c.claim_next(agent, args.epic, args.priority_max, args.lease_ttl, idempotency_key=key,
                                 sprint=args.sprint)
            except api.ApiError as e:
                e.idempotency_key = key  # printed with the error: re-send with it after a timeout or a 503
                raise
            if t is None:
                _emit({"claimed": None, "idempotency_key": key})
                return EXIT["empty"]
            lease = t.get("lease_expires_at") if isinstance(t, dict) else None
            return _with_intent("claimed", t, "started", cfg.project, agent,
                                {"lease_expires_at": lease if isinstance(lease, str) and len(lease) <= 64 else None},
                                {"idempotency_key": key})
        if args.verb == "task":  # a cmd_task_*.py verb (cmd_task.py)
            return args.task_run(args, cfg, c)
        task = args.task
        if args.verb == "renew":
            _emit({"renewed": _task_view(c.renew(task, agent, args.lease_ttl))})
            return 0
        if args.verb == "bind":
            return _with_intent("bound", c.get_task(task), "bound", cfg.project, agent)
        if args.verb == "complete":
            tests = _read_text(args.tests_file) if args.tests_file else None
            proof = _read_text(args.proof_file) if args.proof_file else None
            try:
                t, more = c.complete(task, agent, args.commit, tests, proof, args.repo, args.if_match), None
            except api.ApiError as e:
                # A re-run of a complete that already landed (its answer was lost): 409 already_complete. AGENTS_API
                # says to treat that as success for your own retry; confirm the task is done before saying so.
                # 409 already_complete, or 412 when the retry carried --if-match (the landed write bumped the version;
                # If-Match is checked first on both backends).
                if not ((e.status == 409 and e.code == "already_complete") or e.status == 412):
                    raise
                t = c.get_task(task)
                commits = t.get("commits") if isinstance(t, dict) else None
                ours = isinstance(commits, list) and any(isinstance(x, dict) and x.get("sha") == args.commit
                                                         for x in commits)
                if not (isinstance(t, dict) and t.get("status") == "done" and ours):
                    raise  # finished, but not with OUR commit: a conflict, never a "replay" of ours
                more = {"replayed": True}
            return _with_intent("completed", t, "completed", cfg.project, agent, more=more)
        if args.verb == "release":
            return _with_intent("released", c.release(task, agent, args.to, args.if_match), "released", cfg.project,
                                agent)
        if args.verb == "block":
            return _with_intent("blocked", c.set_status(task, "blocked", agent, _read_text(args.note_file)),
                                "blocked", cfg.project, agent)
        if args.verb == "note":
            n = c.note(task, _read_text(args.body_file), agent)
            _emit({"noted": {"id": n.get("id") if isinstance(n, dict) else None}})
            return 0
    except auth.AuthError as e:  # its message never carries a password or token
        _emit({"error": {"status": None, "code": "auth", "message": str(e), "retry_after": None}})
        return EXIT["error"]
    except api.ApiError as e:
        err = {"status": e.status, "code": e.code, "message": e.message, "retry_after": e.retry_after}
        if getattr(e, "retry_safe", True) is False and (e.status == 503 or e.code == "maybe_applied"):
            err["retry_safe"] = False
            err["hint"] = ("re-running may duplicate tasks that have no public_id; check the backlog before "
                           "re-running")
        _emit({"error": err, **({"idempotency_key": e.idempotency_key} if getattr(e, "idempotency_key", None)
                                else {})})
        if e.waf:
            return EXIT["waf"]
        if e.status in (409, 412):
            return EXIT["conflict"]
        if e.status == 503:
            return EXIT["unavailable"]
        if e.code == "maybe_applied":
            return EXIT["check"]
        return EXIT["error"]
    except ValueError as e:  # an invalid task reference or resource name, an unexpected response shape
        _emit({"error": {"status": None, "code": "invalid", "message": str(e)[:200], "retry_after": None}})
        return EXIT["usage"]
    except (TypeError, KeyError, AttributeError):
        _emit({"error": {"status": None, "code": "bad_response", "message": "unexpected response from the server",
                         "retry_after": None}})
        return EXIT["error"]
    return EXIT["usage"]


def main(argv: list[str]) -> int:
    if argv[:1] == ["hook"]:
        from speckeeper import hooks
        return hooks.main(argv[1:])
    if argv[:1] == ["spool-send"]:  # the detached telemetry sender a hook starts (spool.kick); never prints
        from speckeeper import spool
        return spool.sender_main()
    if argv[:1] in (["version"], ["--version"]):
        sys.stdout.write(f"speckeeper {__version__}\n")  # the CCPLUGIN-5 contract: one plain line
        return 0
    from speckeeper import cmd_task_read  # task list|show, notes list (CCPLUGIN-81): read-only, no agent needed
    if cmd_task_read.handles(argv):
        return cmd_task_read.main(argv)
    try:
        return run(argv)
    except _Usage as e:
        sys.stderr.write(str(e) + "\n")
        return EXIT["usage"]
    except SystemExit as e:  # argparse
        return EXIT["usage"] if e.code not in (0, None) else 0
