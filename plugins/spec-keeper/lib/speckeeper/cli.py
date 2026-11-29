"""The ``speckeeper`` command line (CCPLUGIN-5 skeleton + CCPLUGIN-7 task verbs).

    speckeeper hook <Event>                        (Claude Code hooks; never fails, never prints)
    speckeeper spool-send                          (the detached telemetry sender a hook starts; never prints)
    speckeeper version
    speckeeper whoami
    speckeeper claim-next [--epic E] [--sprint active|backlog|none|KEY] [--priority-max P1] [--lease-ttl S]
    speckeeper renew <task> [--lease-ttl S]
    speckeeper complete <task> --commit SHA [--tests-file F] [--proof-file F] [--repo R]
    speckeeper release <task> [--to todo]
    speckeeper block <task> --note-file F
    speckeeper note <task> --body-file F           (F may be "-" for stdin)
    speckeeper reserve <namespace>
    speckeeper enrol <invite-file|-|enrollment-url> [--allow-admin]   (CCPLUGIN-59; see enrol.py)
    speckeeper lock acquire <resource> [--ttl S] [--note-file F]
    speckeeper lock renew <resource> --fence N [--ttl S]
    speckeeper lock release <resource> --fence N

* ``--agent`` (or ``$SPECKEEPER_AGENT``, else ``$AGENT_USERNAME``) is ALWAYS sent, on every task mutation
  (claim-next, renew, complete, release, status): on the deployed server the verified identity is a namespaced alias,
  never the slug, and an owned task refuses a change that names no agent (409 ``lease_not_held``).
* Free text comes from a file or stdin, never from a shell-quoted argument.
* Output: one JSON object on stdout, plus, for task-scoped verbs, a final machine line
  ``speckeeper-event: <nonce>`` on stdout AND stderr for the binder (CCPLUGIN-8; stderr survives a stdout
  redirect, DECISIONS CCPLUGIN-2 row 5). Exit codes: 0 ok, 3 nothing to claim (204), 4 conflict (409/412),
  5 WAF block, 6 unavailable (503), 1 any other error, 2 usage.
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


def _is_refused(fd: int, path: str) -> bool:
    """The opened file IS one of the plugin's secret files: same device and inode (a hard link or a symlink swapped in
    after a path check cannot slip past), or the same real path."""
    try:
        st = os.fstat(fd)
    except OSError:
        return True
    try:
        from speckeeper import paths
        cred = paths.trusted_credentials_file()
        cdir = os.stat(os.path.dirname(cred)) if cred else None
    except Exception:  # noqa: BLE001
        cdir = None
    if cdir is not None:  # enrol's ``.<hex>.<basename>`` recovery file (NOT every file in that directory)
        base = os.path.basename(cred)

        def _is_cred_name(n: str) -> bool:
            return n == base or (n.startswith(".") and n.endswith("." + base))
        try:
            pst = os.stat(os.path.dirname(os.path.realpath(path)))
            if (pst.st_dev, pst.st_ino) == (cdir.st_dev, cdir.st_ino) and _is_cred_name(
                    os.path.basename(os.path.realpath(path))):
                return True
        except OSError:
            pass
        try:  # a hard link to such a file, placed elsewhere, is the same inode
            with os.scandir(os.path.dirname(cred)) as it:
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


def _read_text(path: str) -> str:
    """Free text from a regular file, or stdin for ``-``: at most 16 KiB of UTF-8. A FIFO or device never blocks,
    a symlink is followed only to a regular file, and the plugin's secret files are refused."""
    if path == "-":
        data = sys.stdin.buffer.read(MAX_TEXT_BYTES + 1)
    else:
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        except OSError as e:
            raise _Usage(f"speckeeper: cannot open the text file ({e.strerror})") from None
        try:
            if _is_refused(fd, path):
                raise _Usage("speckeeper: refusing to send a plugin secret file as text")
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _Usage("speckeeper: the text file must be a regular file (or - for stdin)")
            data = os.read(fd, MAX_TEXT_BYTES + 1)
        except OSError as e:
            raise _Usage(f"speckeeper: cannot read the text file ({e.strerror})") from None
        finally:
            os.close(fd)
    if len(data) > MAX_TEXT_BYTES:
        raise _Usage(f"speckeeper: text longer than {MAX_TEXT_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _Usage("speckeeper: the text is not UTF-8") from None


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
    sub.add_parser("whoami")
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
    en = sub.add_parser("enrol", help="redeem an agent enrollment token into the default credentials file")
    en.add_argument("invite", help="a file (or - for stdin) holding the enrollment URL or token; a URL is accepted "
                                   "but leaks the token to ps and shell history")
    en.add_argument("--allow-admin", action="store_true", help="accept a token that grants the admin role")
    bd = sub.add_parser("bind"); bd.add_argument("task")
    rs = sub.add_parser("reserve"); rs.add_argument("namespace")
    rs.add_argument("--idempotency-key", help="re-send a reservation that timed out with the key it printed")
    lk = sub.add_parser("lock").add_subparsers(dest="lock_verb", required=True)
    la = lk.add_parser("acquire"); la.add_argument("resource"); la.add_argument("--ttl", type=int)
    la.add_argument("--note-file")
    lr = lk.add_parser("renew"); lr.add_argument("resource"); lr.add_argument("--fence", type=int, required=True)
    lr.add_argument("--ttl", type=int)
    lx = lk.add_parser("release"); lx.add_argument("resource"); lx.add_argument("--fence", type=int, required=True)
    from speckeeper import cmd_task_create  # ``task create`` (CCPLUGIN-80), in the shared ``task`` group (cmd_task.py)
    cmd_task_create.register(sub)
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
        if args.verb == "whoami":  # the agent the mutations would send (same resolution, never fatal)
            _emit({"project": cfg.project, "api": cfg.api, "agent": _agent_or_none(args)})
            return 0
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
    try:
        return run(argv)
    except _Usage as e:
        sys.stderr.write(str(e) + "\n")
        return EXIT["usage"]
    except SystemExit as e:  # argparse
        return EXIT["usage"] if e.code not in (0, None) else 0
