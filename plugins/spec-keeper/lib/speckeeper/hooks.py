"""Hook entry points: ``speckeeper hook <event>`` (CCPLUGIN-5).

Hard rules (CC_PLUGIN_DEEPDIVE §4.5); each one has a test in tests/plugin/test_hooks_contract.py:

* **H-1, always exit 0.** No config, no credentials, bad stdin, an exception, or the deadline: all exit 0. Trouble
  goes to the local log, never to the exit code. The ONE planned exception is the PreToolUse credential guard
  (CCPLUGIN-6): a deny exits 2 with its reason on stderr, as agent-bus ``store-guard.sh`` does. A parse error in
  the guard still exits 0. The guard runs in every project, opted in or not (2cf2a6f2); every other handler runs
  only in an opted-in project (H-P9).
* **H-2, never write to stdout.** stdout and stderr are pointed at /dev/null before anything else runs, because
  hook stdout becomes model context.
* **H-3, never read a TTY.** stdin is read only if it is not a terminal, with a size cap and a short wait.
* **H-4, stay inside the 5 s timeout.** A watchdog alarm ends the hook at ``DEADLINE_SECONDS`` (3 s), and it still
  exits 0. Network work (later tasks) is spooled for a detached sender, never awaited here.
* **H-5, atomic writes and locking.** See ``fsutil``.
* **H-6, send nothing private.** The skeleton sends nothing at all. The log records the event name and an error
  class, never a path, a command, a payload or a message.
"""
from __future__ import annotations

import json
import os
import re
import select
import signal
import stat
import sys
import time

DEADLINE_SECONDS = 3.0
#: ONE process-wide budget, armed first thing in main(): stdin read + dispatch + final log, inside the 5 s hook
#: timeout with margin for interpreter start-up (reliability gate F3). A blocking syscall in uninterruptible sleep
#: (e.g. a hard-mounted NFS home) cannot be bounded in-process.
PROCESS_BUDGET_SECONDS = 3.5
MAX_ENV_FILE_BYTES = 64 * 1024
MAX_STDIN_BYTES = 1024 * 1024
STDIN_WAIT_SECONDS = 1.0
_EVENT = re.compile(r"[A-Za-z]{1,32}")
_SESSION = re.compile(r"[A-Za-z0-9-]{1,64}")
#: A data-dir path that is safe inside ``'...'`` in a sourced shell file: printable ASCII, no quote (CCPLUGIN-72).
_SAFE_PATH = re.compile(r"/[\x20-\x26\x28-\x7e]{0,1023}", re.ASCII)
LOG_NAME = "log"
MAX_LOG_BYTES = 256 * 1024


#: When this hook's watchdog fires, on the ``time.monotonic()`` clock (set by ``run``): the ``deadline_at`` the metric
#: hooks hand to ``transcript.update_state`` (CCPLUGIN-27/28 contract).
_deadline_at = 0.0


class _Deadline(BaseException):
    """Raised by the watchdog; a BaseException so a broad ``except Exception`` in a handler cannot swallow it."""


def _silence() -> None:
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    os.close(devnull)
    sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - process-lifetime handle
    sys.stderr = sys.stdout


def read_payload(stream=None, limit: int = MAX_STDIN_BYTES, wait: float = STDIN_WAIT_SECONDS) -> dict:
    """The hook's JSON payload, or {} when stdin is a TTY, empty, too big, slow, or not a JSON object."""
    stream = stream if stream is not None else sys.stdin
    try:
        fd = stream.fileno()
        if os.isatty(fd):
            return {}
        chunks, total, end = [], 0, time.monotonic() + wait
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return {}
            r, _, _ = select.select([fd], [], [], left)
            if not r:
                return {}
            b = os.read(fd, 65536)
            if not b:
                break
            total += len(b)
            if total > limit:
                return {}
            chunks.append(b)
        d = json.loads(b"".join(chunks) or b"null")
    except (OSError, ValueError, AttributeError):
        return {}
    return d if isinstance(d, dict) else {}


def log(event: str, what: str) -> None:
    """Append one line to the local log: time, event name, a short code. Never a path, payload or message."""
    try:
        from speckeeper.fsutil import data_dir
        path = os.path.join(data_dir(), LOG_NAME)
        if os.path.exists(path) and os.path.getsize(path) > MAX_LOG_BYTES:
            os.replace(path, path + ".1")
        line = "%s %s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                               event if _EVENT.fullmatch(event or "") else "?", re.sub(r"[^A-Za-z0-9_.:-]", "", what)[:64])
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("ascii", "replace"))
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 - logging must never break a hook
        pass


# ---------------------------------------------------------------------------------------- handlers
def _exportable_data_dir() -> str | None:
    """This hook's ``$CLAUDE_PLUGIN_DATA`` for ``SPECKEEPER_DATA_DIR`` (CCPLUGIN-72), or None: an absolute path of
    printable ASCII with no single quote (so it is one shell word inside ``'...'``), and a trusted directory once
    ``fsutil.data_dir()`` has created it (ours, not a symlink, not group/world-writable)."""
    from speckeeper import fsutil
    base = os.environ.get("CLAUDE_PLUGIN_DATA")
    if not base or not os.path.isabs(base) or not _SAFE_PATH.fullmatch(base):
        return None
    try:
        fsutil.data_dir()
    except OSError:
        return None
    return base if fsutil.trusted_dir(base) else None


def on_session_start(payload: dict, cfg) -> None:
    """Export ``SPECKEEPER_SESSION_ID`` and ``SPECKEEPER_DATA_DIR`` to the session's Bash commands through
    ``$CLAUDE_ENV_FILE``. The data dir matters because a ``speckeeper`` CLI run from the Bash tool does NOT get
    ``CLAUDE_PLUGIN_DATA``: without it the CLI wrote its intents to the fallback directory, where no hook looked, so
    nothing was ever bound or sent (CCPLUGIN-72). It is exported only when ``_exportable_data_dir`` accepts it.

    Observed on Claude Code 2.1.329: each SessionStart hook gets its OWN env file (``.../sessionstart-hook-<n>.sh``),
    and the file does NOT exist yet when the hook runs; the hook creates it. So this function:

    * creates the file with ``O_CREAT|O_EXCL|O_NOFOLLOW`` (mode 0600) in its existing parent directory; or, if it
      already exists (a re-fired SessionStart: resume, compact, fork), appends to it only if it is a regular file
      owned by this user with a single link, opened ``O_NOFOLLOW`` and checked with ``fstat`` on that descriptor;
    * is idempotent per variable: a line is written only when the LAST ``export <NAME>=`` line for that variable does
      not already say it; a fork's new id is appended and, the file being sourced in order, wins;
    * writes its ``\n``-terminated lines in a single write, preceded by a newline if the file does not end in one;
      a short write (disk full) is truncated back so the sourced file never holds a torn line.
    Writes nothing when ``CLAUDE_ENV_FILE`` is unset or relative, or the session id is not id-shaped."""
    envfile = os.environ.get("CLAUDE_ENV_FILE")
    sid = payload.get("session_id")
    if not envfile or not os.path.isabs(envfile) or not (isinstance(sid, str) and _SESSION.fullmatch(sid)):
        return
    wanted = [("SPECKEEPER_SESSION_ID", sid)]  # id-shaped: no quote can occur
    dd = _exportable_data_dir()
    if dd is not None:
        wanted.append(("SPECKEEPER_DATA_DIR", dd))
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(envfile, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
    except FileExistsError:
        try:
            fd = os.open(envfile, os.O_RDWR | os.O_APPEND | nofollow | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            return  # a symlink (ELOOP), a directory, or unopenable: declined, not an error
    except OSError:
        return  # e.g. the parent directory is missing: nothing to export into
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            return
        existing = os.pread(fd, min(st.st_size, MAX_ENV_FILE_BYTES), max(0, st.st_size - MAX_ENV_FILE_BYTES))
        lines = b""
        for name, value in wanted:
            line = ("export %s='%s'\n" % (name, value)).encode("ascii")
            ours = [ln for ln in existing.split(b"\n") if ln.startswith(("export %s=" % name).encode("ascii"))]
            if not (ours and ours[-1] + b"\n" == line):
                lines += line
        if not lines:
            return
        buf = (b"\n" if existing and not existing.endswith(b"\n") else b"") + lines
        n = os.write(fd, buf)
        if n != len(buf):
            os.ftruncate(fd, st.st_size)  # never leave a torn line in a file Claude Code sources
    finally:
        os.close(fd)


def _session_of(payload: dict) -> str | None:
    sid = payload.get("session_id")
    return sid if isinstance(sid, str) and _SESSION.fullmatch(sid) else None


def _context_agent(binding, payload: dict, ctx: str) -> str | None:
    """The claiming context's agent: a subagent's ``agent_type``; for main (which carries none) the slug the CLI would
    send, ``$SPECKEEPER_AGENT`` else ``$AGENT_USERNAME``."""
    if ctx != binding.MAIN:
        return binding.agent_type_of(payload)
    a = os.environ.get("SPECKEEPER_AGENT") or os.environ.get("AGENT_USERNAME")
    return a if binding.is_agent(a) else None


def on_post_tool_use(payload: dict, cfg) -> None:
    """Binder (CCPLUGIN-8): a subagent context seen for the first time adopts a binding waiting for its type, then
    each CLI intent named by a nonce in this call's output is claimed and bound (see ``binding``)."""
    from speckeeper import binding
    from speckeeper.fsutil import data_dir, fallback_dir
    sid = _session_of(payload)
    if sid is None:
        return
    d = data_dir()
    store = binding.Bindings(d, sid)
    ctx = binding.context_of(payload)
    ctype = _context_agent(binding, payload, ctx)
    touched = []
    if ctx != binding.MAIN:
        # adopts only at this context's first sighting (normally SubagentStart got it); a stopped subagent seen again
        # is marked resumed, so its later work opens a new segment (CCPLUGIN-9)
        touched += store.adopt(ctx, ctype, note_active=True, start=False, first=_first_row(payload, sid, ctx),
                               first_after=_first_row_after(payload, sid, ctx))
    fb = False  # resolved at the first nonce miss only: most Bash calls print no nonce
    for n in binding.find_nonces(payload):
        rec = binding.claim_intent(d, n, sid)  # another session's intent is left pending, never consumed here
        if rec is None:
            # a CLI that got neither data-dir variable wrote to the fallback: only THIS session's intent (CCPLUGIN-72)
            fb = fallback_dir(d) if fb is False else fb
            rec = binding.claim_intent(fb, n, sid, fallback=True) if fb else None
        if rec is None or rec.get("session") not in (None, sid):
            continue
        # claim time, not the intent's own "at": a forged or stale value must not reorder the adoption queue
        touched += store.apply(ctx, rec, context_agent=ctype)
        binding.done_intent(rec.get("_claimed"))  # only now: a hook killed before this leaves it to recover
    if touched:  # a task event: its runs are posted now, unthrottled (CCPLUGIN-9)
        _report(payload, cfg, sid, event_runs={b["run_id"] for b in touched if b.get("run_id")}, force=True, ctx=ctx)


def on_subagent_start(payload: dict, cfg) -> None:
    """A new subagent is seen: it may adopt the single binding waiting for its type (CCPLUGIN-8)."""
    from speckeeper import binding
    from speckeeper.fsutil import data_dir
    sid = _session_of(payload)
    if sid is not None:
        ctx = binding.context_of(payload)
        made = binding.Bindings(data_dir(), sid).adopt(ctx, binding.agent_type_of(payload))
        if made:  # the worker took up a waiting claim: post its run's "started" (CCPLUGIN-9)
            _report(payload, cfg, sid, event_runs={b["run_id"] for b in made}, force=True, ctx=ctx)


def on_stop(payload: dict, cfg) -> None:
    """Stop: sweep this session's intents unclaimed for ``STOP_ORPHAN_AFTER_SECONDS`` (subagents may still be
    running). SessionEnd: the short sweep, and close bindings no worker adopted (CCPLUGIN-8)."""
    from speckeeper import binding
    from speckeeper.fsutil import data_dir, fallback_dir
    sid = _session_of(payload)
    if sid is None:
        return
    store = binding.Bindings(data_dir(), sid)
    end = payload.get("hook_event_name") == "SessionEnd"
    older = binding.ORPHAN_AFTER_SECONDS if end else binding.STOP_ORPHAN_AFTER_SECONDS
    # CCPLUGIN-72: this session's intents a CLI stranded in the fallback directory (it ran without either data-dir
    # variable, e.g. in a session started before SessionStart exported SPECKEEPER_DATA_DIR) are recovered too: the
    # fallback's claimed/ leftovers first (they predate the data dir's), then ONE write-ordered sweep of both
    fb = fallback_dir(data_dir())
    got = binding.recover_claimed(fb, store, fallback=True) if fb is not None else 0
    binding.recover_claimed(data_dir(), store)
    got += binding.sweep_orphans(data_dir(), store, older_than=older, also_fallback=fb)
    if fb is not None and got:
        log(payload.get("hook_event_name") if isinstance(payload.get("hook_event_name"), str) else "Stop",
            "swept:%d" % got)  # a count only, never a path
    if end:
        store.close_unadopted()
        # final parse; every run still open is posted aborted (Bindings.abort_open inside metrics.report)
        _report(payload, cfg, sid, force=True, final=True, unthrottled=True)
    else:
        # throttled per run, except when nothing is left running in the background (DECISIONS.md, CCPLUGIN-2 row 11)
        bg = payload.get("background_tasks")
        _report(payload, cfg, sid, unthrottled=isinstance(bg, list) and not bg)


def on_subagent_stop(payload: dict, cfg) -> None:
    """SubagentStop (CCPLUGIN-9): record the stop, then post the subagent's runs from its own transcript, unthrottled
    (a child run ends at its subagent's stop). The compaction agent
    (``agent_type`` empty, no SubagentStart, its transcript path does not exist) is skipped, never treated as a
    subagent end. The run file is ``agent_transcript_path`` normalised to the spelling the session listing builds."""
    from speckeeper import binding, metrics
    from speckeeper.fsutil import data_dir
    sid = _session_of(payload)
    ctx = binding.context_of(payload)
    if sid is None or ctx == binding.MAIN or payload.get("agent_type") in (None, ""):
        return
    main = metrics.main_transcript(payload, sid)
    if main is None:
        return
    if metrics.normalise_agent_transcript(main, ctx, payload.get("agent_transcript_path")) is None:
        log("SubagentStop", "transcript-path")  # not this session's file for agent_id: summarised by its listing
    # its runs end here (not at SessionEnd), so later prompts in main no longer change them. It never ADOPTS a waiting
    # claim: a finished subagent must not take a claim meant for the next worker (reviewer gate P2-2)
    binding.Bindings(data_dir(), sid).mark_stopped(ctx, first=_first_row(payload, sid, ctx),
                                                   size=_file_size(payload, sid, ctx),
                                                   first_after=_first_row_after(payload, sid, ctx))
    _report(payload, cfg, sid, contexts={ctx}, ctx=ctx)


def _first_row(payload: dict, sid: str, ctx: str):
    """A callable giving the subagent transcript's first-row time: read only when a context is first seen late (a
    missed SubagentStart), so the metric hooks can bound its start (reliability gate round 3)."""
    def first():
        from speckeeper import metrics
        main = metrics.main_transcript(payload, sid)
        return metrics.first_row_ts(metrics.context_file(main, ctx)) if main else None
    return first


def _first_row_after(payload: dict, sid: str, ctx: str):
    """``offset -> time of the first row after it`` in the subagent's transcript: the measured start of a resumed
    segment (CCPLUGIN-9, round 4)."""
    def first_after(offset):
        from speckeeper import metrics
        main = metrics.main_transcript(payload, sid)
        return metrics.first_row_ts(metrics.context_file(main, ctx), offset) if main else None
    return first_after


def _file_size(payload: dict, sid: str, ctx: str):
    from speckeeper import metrics
    main = metrics.main_transcript(payload, sid)
    if main is None:
        return None
    try:
        return os.lstat(metrics.context_file(main, ctx)).st_size
    except OSError:
        return None


def _report(payload: dict, cfg, sid: str, ctx: str | None = None, **kw) -> None:
    """Hand the session's runs to ``metrics.report`` with this hook's watchdog time and its own run file first in
    ``priority``. A payload without this session's transcript path reports nothing."""
    from speckeeper import binding, metrics
    main = metrics.main_transcript(payload, sid)
    if main is None:
        return
    own = metrics.context_file(main, ctx or binding.MAIN)
    event = payload.get("hook_event_name") if isinstance(payload.get("hook_event_name"), str) else "hook"
    metrics.report(event if _EVENT.fullmatch(event) else "hook", sid, main, cfg, _deadline_at,
                   priority=[own] if own == main else [own, main], **kw)


def on_session_start_all(payload: dict, cfg) -> None:
    """SessionStart, for every ``source`` (startup, resume, clear, compact, fork, or one not seen yet): export the
    session id, then honour ``SPECKEEPER_TASK`` (a headless run's explicit binding), once: a re-fired SessionStart
    (resume, compact) never reopens it. On ``resume``, main's tasks that the last SessionEnd aborted are bound again
    (a new run each: the aborted one is frozen). Then the spool is flushed and other sessions killed without a
    SessionEnd are re-parsed (CCPLUGIN-9)."""
    on_session_start(payload, cfg)
    task = os.environ.get("SPECKEEPER_TASK")
    sid = _session_of(payload)
    if sid and payload.get("source") == "resume":
        from speckeeper import binding
        from speckeeper.fsutil import data_dir
        try:
            binding.Bindings(data_dir(), sid).reopen_aborted()
        except OSError as e:  # never let it skip the explicit bind, the spool flush and the sweep below
            log("SessionStart", "reopen:" + type(e).__name__)
    if task and sid:
        from speckeeper import binding
        from speckeeper.fsutil import data_dir
        if binding.is_id(task):
            store = binding.Bindings(data_dir(), sid)
            # the durable per-context counter survives trimming, unlike the binding list
            if not store.counts().get(f"{binding.MAIN}|{task}") and not any(
                    b["context"] == binding.MAIN and b["task"] == task for b in store.all()):
                store.apply(binding.MAIN, {"event": "bound", "task": task}, source="explicit")
    _flush_spool()
    from speckeeper import metrics
    try:
        metrics.sweep(sid or "", _deadline_at)
    except (OSError, TimeoutError, ValueError, OverflowError) as e:
        log("SessionStart", "sweep:" + type(e).__name__)


def _flush_spool() -> None:
    """Start the detached telemetry sender when the spool holds runs (CCPLUGIN-10). It never waits for the network:
    the sender runs in its own session with its stdio on /dev/null, so this hook returns at once (H-4)."""
    from speckeeper import spool
    try:
        spool.kick()
    except (OSError, TimeoutError) as e:
        log("SessionStart", "spool:" + type(e).__name__)


HANDLERS = {"SessionStart": on_session_start_all, "PostToolUse": on_post_tool_use,
            "PostToolUseFailure": on_post_tool_use, "SubagentStart": on_subagent_start, "Stop": on_stop,
            "SubagentStop": on_subagent_stop, "SessionEnd": on_stop}


def run(event: str, payload: dict, deadline: float = DEADLINE_SECONDS) -> None:
    """Dispatch one hook event under the watchdog. Never raises. ``deadline`` bounds this dispatch; ``main`` passes
    what is left of the process budget."""
    from speckeeper.config import load_config

    def _alarm(signum, frame):
        raise _Deadline()

    global _deadline_at
    old = signal.signal(signal.SIGALRM, _alarm)
    _deadline_at = time.monotonic() + max(0.01, deadline)
    signal.setitimer(signal.ITIMER_REAL, max(0.01, deadline))
    try:
        cfg = load_config(os.environ.get("CLAUDE_PROJECT_DIR"),
                          payload.get("cwd") if isinstance(payload.get("cwd"), str) else None)
        if cfg is None:
            return  # not opted in: silent no-op
        handler = HANDLERS.get(event)
        if handler is not None:
            handler(payload, cfg)
    except _Deadline:
        log(event, "deadline")
    except Exception as e:  # noqa: BLE001 - H-1: nothing escapes
        log(event, "error:" + type(e).__name__)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _plugin_data_path() -> str:
    """``fsutil.data_dir()``'s location without creating or chmod-ing it."""
    base = os.environ.get("CLAUDE_PLUGIN_DATA")
    if base and os.path.isabs(base):
        return base
    state = os.environ.get("XDG_STATE_HOME")
    if not state or not os.path.isabs(state):
        state = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "speckeeper")


def guard_reason(payload: dict, deadline: float = DEADLINE_SECONDS) -> str | None:
    """PreToolUse credential guard (CCPLUGIN-6): the reason to deny, or None to allow. Runs under the same watchdog
    as ``run``; a deadline or an exception allows. Never raises.

    It runs in EVERY project, opted in or not (human decision 2026-11-22, task 2cf2a6f2): a user-scope install is
    present in every repository, and a hostile one is exactly the repository that will not opt in. It reads no
    project config, so a repository cannot switch it off by omitting or breaking ``.claude/speckeeper.json``. Every
    other hook stays opt-in (H-P9). It imports only ``guard`` and ``paths`` (``os``/``pwd``): never ``auth``,
    ``config`` or the network stack, so the per-call cost stays inside the ~25 ms budget."""
    def _alarm(signum, frame):
        raise _Deadline()

    old = signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, max(0.01, deadline))
    try:
        from speckeeper import guard, paths

        def _collect(sources) -> list[str]:
            # Each source on its own: one that cannot be resolved drops only its own path, never the whole guard, and
            # nothing here creates a file or directory (reliability gate, CCPLUGIN-6).
            out: list[str] = []
            for source in sources:
                try:
                    out += source()
                except Exception:  # noqa: BLE001
                    continue
            return out

        # The password-database paths FIRST, and checked on their own, before any path a repository can steer through
        # the environment is resolved: a hung mount behind SPECKEEPER_CREDENTIALS_FILE / CLAUDE_PLUGIN_DATA can then
        # only time out the env-derived half, never let a call naming the real token cache through (perf gate).
        trusted = _collect((lambda: guard.guarded_paths(paths.token_dir_path(), "", ""),
                            lambda: guard.guarded_paths("", paths.trusted_credentials_file(), ""),
                            lambda: guard.guarded_paths("", "", paths.default_approvals_file())))
        reason = guard.check(payload, trusted)
        if reason:
            return reason
        return guard.check(payload, trusted + _collect((
            lambda: guard.guarded_paths(_plugin_data_path(), "", ""),
            lambda: guard.guarded_paths("", paths.default_credentials_file(), ""))))
    except BaseException:  # noqa: BLE001 - fail open, including the watchdog
        return None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def main(argv: list[str]) -> int:
    """Always 0, with ONE exception: a PreToolUse guard deny exits 2 with its reason on the ORIGINAL stderr, as
    agent-bus store-guard.sh does (Claude Code blocks the call and shows the reason to the model). The exit 2 does
    not depend on that write: a deny whose reason cannot be written (EPIPE, ENOSPC, closed fd) still exits 2."""
    start = time.monotonic()
    err_fd = None
    try:
        try:
            # the ORIGINAL stderr, for the one guard deny, at fd >= 3 so _silence() can never overwrite it (fd 1 may be
            # closed at start-up); if fd 2 itself is closed there is simply no reason to write
            import fcntl
            err_fd = fcntl.fcntl(2, fcntl.F_DUPFD_CLOEXEC, 3)
        except OSError:
            err_fd = None
        _silence()
        event = argv[0] if argv and _EVENT.fullmatch(argv[0]) else ""
        payload = read_payload(wait=min(STDIN_WAIT_SECONDS, PROCESS_BUDGET_SECONDS / 3))
        if event:
            left = PROCESS_BUDGET_SECONDS - (time.monotonic() - start)
            if left > 0.05 and event == "PreToolUse":
                reason = guard_reason(payload, deadline=min(DEADLINE_SECONDS, left))
                if reason:
                    if err_fd is not None:
                        # the exit code IS the deny: a failed write (EPIPE, ENOSPC, EBADF...) must not reach the
                        # fail-open handler below and turn it into an allow (95c1c84e)
                        try:
                            os.write(err_fd, reason.encode("utf-8", "replace") + b"\n")
                        except OSError:
                            pass
                    return 2
            elif left > 0.05:
                run(event, payload, deadline=min(DEADLINE_SECONDS, left))
    except BaseException:  # noqa: BLE001 - H-1: exit 0 on every path, including KeyboardInterrupt
        pass
    finally:
        if err_fd is not None:
            try:
                os.close(err_fd)
            except OSError:
                pass
    return 0
