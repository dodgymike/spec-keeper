"""Durable local outbox for agent-run telemetry, and its batched, detached sender (CCPLUGIN-10).

A hook never talks to the network. It ``put``s the run's CURRENT cumulative summary (agent-run v1, a SET, never a
delta) into the spool and ``kick``s the sender, which runs detached and posts batches to
``POST /projects/{slug}/agent-runs/batch``.

**Layout.** ``<data dir>/spool/`` (``fsutil.data_dir()``: ``$CLAUDE_PLUGIN_DATA``, else a trusted
``$SPECKEEPER_DATA_DIR``, else ``$XDG_STATE_HOME/speckeeper`` or ``~/.local/state/speckeeper``), mode 0700:

* ``<run_id>.json``: ONE file per run, holding only the newest state of that run (``{"v", "api", "project",
  "seq", "terminal", "body"}``). Written with ``fsutil.atomic_write`` (temp file, fsync, rename), so a reader sees
  the old state or the new one, never a torn file. Its mtime is the time of the newest state (the "age" used by the
  size cap).
* ``state.json``: the per-run retry schedule ``[attempts, next_at, seq]`` (a backoff belongs to one ``seq``), the
  highest ``seq`` the server acknowledged per run (``acked``), the ``dropped`` counter and the paused targets.
  Written BEFORE any entry file is removed (write-ahead), so a crash between the two never lets a lower ``seq`` in.
* ``.lock`` (the store) and ``.sender.lock`` (one sender at a time, holding its pid).

**Invariants.**

* *Seq only goes up.* ``put`` keeps a state only if its ``seq`` is higher than both the queued one and the highest
  acknowledged one. An equal ``seq`` is the same state (a re-fired hook) and changes nothing.
* *Retries never double-count.* Every post carries the whole cumulative state; the server keeps the highest
  ``seq`` and treats an equal or lower one as a no-op 200. After a send, a file is removed only if it still holds
  the ``seq`` that was sent: a newer state written meanwhile is kept and sent next.
* *A crash loses nothing.* A state is on disk (fsynced) before ``put`` returns, and it is removed only after the
  server answered for it. A sender killed between the two re-sends it, harmlessly.
* *Size cap.* At most ``MAX_ENTRIES`` runs. A new run past the cap drops the oldest NON-terminal run; only when every
  queued run is terminal does a terminal run go (the oldest), and a new non-terminal run is then dropped instead.
  Each drop adds one to ``dropped`` (reported as ``errors.spool_dropped`` by the hooks).
* *Locks are bounded.* The detached sender runs outside the hook watchdog, so every lock here is a non-blocking poll
  with a timeout, opened without following a symlink (this overlaps CCPLUGIN-31, which may lift it into ``fsutil``).

**The sender** (``speckeeper spool-send``, started by ``kick``): a new session (``setsid``), stdin, stdout and
stderr on ``/dev/null``, every other descriptor closed, working directory ``/``. So the hook that started it
returns at once: Claude Code waits for a hook's stdout and stderr to close, and a child that inherited them would
hold the hook open for its full timeout (agent-bus review). It sends due runs, terminal first, in batches of at most
``MAX_BATCH_RUNS`` runs and ``MAX_BATCH_BYTES`` bytes, grouped by (API, project), for at most ``SENDER_BUDGET_SECONDS``.
What each answer means is the "spool table" in AGENTS_API.md → "Report agent-run telemetry":

* 200/201 for a run (``applied`` true or false): drained;
* network failure, 429, 5xx, a per-run 503: retried with jittered exponential backoff (``Retry-After`` honoured);
* a per-run 404, 409, 413 or 422, a per-run 500 ``internal``, and a whole-request 4xx other than those below:
  dropped (counted, logged by code only);
* a whole-request 404: retried slowly (``BACKOFF_MAX_SECONDS``), because a gone project and a server without the
  route look alike; a gone project's runs expire after ``MAX_AGE_SECONDS`` (counted);
* a whole-request 413: on more than one run the batch is split and resent (the sender's own sizing fault); on one
  run it is retried slowly, because only an edge in front of the server can refuse a run ``put`` accepted;
* a Cloudflare WAF page (task 5582e608): retried with backoff, never a pause;
* 401 (after one re-mint), 403, or no usable credentials: that (API, project) pauses for ``PAUSE_SECONDS``, others
  keep sending, and the spool is kept.

A token goes only to an approved origin (``auth.approved_origin``), exactly as for the CLI; an unapproved loopback
``http`` API is the auth-off local stack and is used without one; any other API is not sent to (kept, backed off).
The local log gets codes and counts only, never a path, body or message.

**Trust.** The spool is in the user's private data directory, but the model runs as the same user and can write it.
A planted entry can only make the sender post a run body to an approved origin's ``agent-runs/batch`` route as this
agent, which the agent could do anyway; telemetry is attribution, never authorization.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import random
import re
import stat
import time
import uuid

SPOOL_DIRNAME = "spool"
STATE_NAME = "state.json"
LOCK_NAME = ".lock"
SENDER_LOCK_NAME = ".sender.lock"
CONTRACT = "agent-run/1"
TERMINAL = frozenset({"completed", "released", "aborted"})
MAX_ENTRIES = 512
MAX_RUN_BYTES = 64 * 1024            # the server's per-run cap (app/storage/agent_runs.py MAX_RUN_BYTES)
MAX_ENTRY_FILE_BYTES = MAX_RUN_BYTES + 4096
MAX_STATE_BYTES = 1024 * 1024
MAX_BATCH_RUNS = 25                  # the server's MAX_BATCH_RUNS
MAX_BATCH_BYTES = 240 * 1024         # under the server's 256 KiB body cap, with room for the envelope
MAX_ACKED = 1024                     # acknowledged-seq memory, oldest forgotten first
MAX_AGE_SECONDS = 7 * 24 * 3600      # a run unsent for a week is dropped (counted)
BACKOFF_BASE_SECONDS = 5.0
BACKOFF_MAX_SECONDS = 900.0
RETRY_AFTER_MAX_SECONDS = 3600.0
PAUSE_SECONDS = 600.0
SENDER_BUDGET_SECONDS = 120.0
SENDER_ROUNDS = 3
HARD_CAP_GRACE_SECONDS = 60
HOOK_LOCK_TIMEOUT = 1.0
SENDER_LOCK_TIMEOUT = 5.0
TMP_SWEEP_AGE_SECONDS = 600.0
_RUN_FILE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.json", re.ASCII)


def _log(what: str) -> None:
    from speckeeper.hooks import log
    log("spool", what)


def canonical_run_id(v) -> bool:
    try:
        return isinstance(v, str) and str(uuid.UUID(v)) == v
    except (ValueError, AttributeError, TypeError):
        return False


def _seq_ok(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 2 ** 53 - 1


def _compact(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")


@contextlib.contextmanager
def bounded_lock(path: str, timeout: float, nonblocking: bool = False):
    """An exclusive ``flock`` on ``path``, waited for at most ``timeout`` seconds (``TimeoutError`` after), or not at
    all with ``nonblocking`` (``BlockingIOError``). The file is opened without following a symlink and must be a
    regular file owned by this user. Yields the descriptor. The lock file is never unlinked."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise OSError(errno.EPERM, "lock file is not a regular file of this user")
        end = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if nonblocking:
                    raise
                if time.monotonic() >= end:
                    raise TimeoutError("spool lock busy") from None
                time.sleep(0.01)
        yield fd
    finally:
        os.close(fd)  # releases the lock


def _read_capped(path: str, cap: int) -> bytes | None:
    """A regular file's bytes (no symlink followed), or None if absent; ``ValueError`` if not regular or too big."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            raise ValueError("not a regular file, or too big")
        data = os.read(fd, cap + 1)
        if len(data) > cap:
            raise ValueError("too big")
        return data
    finally:
        os.close(fd)


class Entry:
    __slots__ = ("run_id", "api", "project", "seq", "terminal", "body", "mtime")

    def __init__(self, run_id, api, project, seq, terminal, body, mtime=0.0):
        self.run_id, self.api, self.project, self.seq = run_id, api, project, seq
        self.terminal, self.body, self.mtime = terminal, body, mtime


def _valid_target(api, project) -> bool:
    from speckeeper.config import _API, _SLUG
    return isinstance(api, str) and bool(_API.fullmatch(api)) and isinstance(project, str) \
        and bool(_SLUG.fullmatch(project))


class Spool:
    def __init__(self, root: str | None = None, clock=time.time):
        if root is None:
            from speckeeper.fsutil import data_dir
            root = os.path.join(data_dir(), SPOOL_DIRNAME)
        os.makedirs(root, mode=0o700, exist_ok=True)
        st = os.lstat(root)  # a real directory of this user, never a symlink to somewhere else (security gate)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise OSError(errno.EPERM, "spool root is not a private directory of this user")
        if st.st_mode & 0o077:
            os.chmod(root, 0o700)
        self.root, self.clock = root, clock

    # ------------------------------------------------------------------------------------------ files
    def _path(self, run_id: str) -> str:
        return os.path.join(self.root, run_id + ".json")

    def _lock(self, timeout: float = HOOK_LOCK_TIMEOUT):
        return bounded_lock(os.path.join(self.root, LOCK_NAME), timeout)

    def _read(self, run_id: str) -> Entry | None:
        """The queued entry of a run, or None. A malformed file (tampered: writes are atomic) is removed; every caller
        holds the store lock, so a concurrent ``put`` can never be the file removed."""
        path = self._path(run_id)
        try:
            raw = _read_capped(path, MAX_ENTRY_FILE_BYTES)
            if raw is None:
                return None
            d = json.loads(raw)
            body = d["body"]
            if not (isinstance(d, dict) and d.get("v") == 1 and isinstance(body, dict)
                    and body.get("run_id") == run_id and _seq_ok(d.get("seq")) and body.get("seq") == d["seq"]
                    and _valid_target(d.get("api"), d.get("project"))):
                raise ValueError("bad entry")
            mtime = os.stat(path, follow_symlinks=False).st_mtime
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            with contextlib.suppress(OSError):
                os.unlink(path)
            _log("bad_entry")
            return None
        return Entry(run_id, d["api"], d["project"], d["seq"], body.get("status") in TERMINAL, body, mtime)

    def run_ids(self) -> list[str]:
        """Ids of the queued runs: regular files named ``<canonical uuid>.json`` only (a directory or a symlink
        under that name is never listed, so it can never keep a sender polling; reviewer P2)."""
        out = []
        try:
            with os.scandir(self.root) as it:
                for d in it:
                    m = _RUN_FILE.fullmatch(d.name)
                    if m and d.is_file(follow_symlinks=False):
                        out.append(m.group(1))
        except FileNotFoundError:
            return []
        return out

    def _state(self) -> dict:
        try:
            raw = _read_capped(os.path.join(self.root, STATE_NAME), MAX_STATE_BYTES)
            d = json.loads(raw) if raw else {}
        except (OSError, ValueError, RecursionError):
            d = {}
        if not isinstance(d, dict):
            d = {}
        out = {"dropped": 0, "paused": {}, "retry": {}, "acked": {}}
        if _seq_ok(d.get("dropped")):
            out["dropped"] = d["dropped"]
        for k in ("retry", "acked", "paused"):
            if isinstance(d.get(k), dict):
                out[k] = d[k]
        out["paused"] = {t: float(u) for t, u in out["paused"].items() if isinstance(t, str) and _num(u)}
        out["acked"] = {r: s for r, s in out["acked"].items() if canonical_run_id(r) and _seq_ok(s)}
        out["retry"] = {r: x for r, x in out["retry"].items() if canonical_run_id(r) and isinstance(x, list)
                        and len(x) == 3 and _seq_ok(x[0]) and _num(x[1]) and _seq_ok(x[2])}
        return out

    def _save_state(self, st: dict) -> None:
        from speckeeper.fsutil import atomic_write
        acked = st["acked"]
        if len(acked) > MAX_ACKED:  # dicts keep insertion order: forget the oldest acknowledgements
            st["acked"] = dict(list(acked.items())[-MAX_ACKED:])
        now = self.clock()
        st["paused"] = {t: u for t, u in st["paused"].items() if u > now}
        atomic_write(os.path.join(self.root, STATE_NAME), _compact(st))

    def _unlink(self, run_ids) -> None:
        for rid in run_ids:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self._path(rid))

    # --------------------------------------------------------------------------------------- producer
    def put(self, api: str, project: str, body: dict, lock_timeout: float = HOOK_LOCK_TIMEOUT) -> bool:
        """Queue ``body`` (one agent-run v1 summary) as the newest state of its run. True when the spool holds this
        state, or the server already acknowledged it (an equal ``seq``: the same state); False when it was refused
        (a lower ``seq``, invalid, too big, or dropped by the cap). Raises ``OSError`` / ``TimeoutError`` only when the
        store itself cannot be written; the caller must then NOT mark the state reported. Callers ``kick`` after a
        True (``put_and_kick``)."""
        if not isinstance(body, dict) or body.get("contract") != CONTRACT:
            return False
        rid, seq = body.get("run_id"), body.get("seq")
        if not canonical_run_id(rid) or not _seq_ok(seq) or not _valid_target(api, project):
            return False
        try:
            size = len(json.dumps(body, separators=(",", ":")).encode("utf-8"))  # the server's own measure
        except (TypeError, ValueError, RecursionError):
            return False
        terminal = body.get("status") in TERMINAL
        with self._lock(lock_timeout):
            st = self._state()
            if size > MAX_RUN_BYTES:
                self._drop_count(st, 1, "too_large")
                return False
            if st["acked"].get(rid, -1) >= seq:
                return st["acked"][rid] == seq
            cur = self._read(rid)
            if cur is not None and cur.seq >= seq:
                return cur.seq == seq
            if cur is None and not self._make_room(st, terminal):
                return False
            if st["retry"].pop(rid, None) is not None:
                # a newer state never waits out an older one's backoff, so kick/next_due_at see it as due at once
                # (reliability round 2, N1). Saved first: a crash before the entry write only resends early.
                self._save_state(st)
            from speckeeper.fsutil import atomic_write
            atomic_write(self._path(rid), _compact({"v": 1, "api": api, "project": project, "seq": seq,
                                                    "terminal": terminal, "body": body}), sync_dir=False)
            _fsync_dir(self.root)  # a newly created entry survives a power cut, not only a kill (reliability P2)
        return True

    def _drop_count(self, st: dict, n: int, code: str) -> None:
        st["dropped"] = st["dropped"] + n
        self._save_state(st)
        _log("drop:" + code)

    def _make_room(self, st: dict, incoming_terminal: bool) -> bool:
        """Under the store lock, before a NEW run is added: keep the count under ``MAX_ENTRIES``. False when the
        incoming run itself is the one dropped (it is non-terminal and every queued run is terminal). The drop is
        counted (state saved) BEFORE any file is removed, so a crash never under-counts."""
        ids = self.run_ids()
        if len(ids) < MAX_ENTRIES:
            return True
        need = len(ids) - MAX_ENTRIES + 1
        aged = []
        for rid in ids:
            try:
                aged.append((os.stat(self._path(rid), follow_symlinks=False).st_mtime, rid))
            except OSError:
                need -= 1  # vanished: one fewer to drop
        aged.sort()
        victims, oldest_terminal = [], []
        for _, rid in aged:
            if len(victims) >= need:
                break
            e = self._read(rid)
            if e is None:
                need -= 1
            elif not e.terminal:
                victims.append(rid)
            else:
                oldest_terminal.append(rid)
        if len(victims) < need:
            if not incoming_terminal:
                self._drop_count(st, 1, "cap")
                return False
            victims += oldest_terminal[:need - len(victims)]
        if victims:
            for rid in victims:
                st["retry"].pop(rid, None)
            self._drop_count(st, len(victims), "cap")
            self._unlink(victims)
        return True

    def dropped(self) -> int:
        return self._state()["dropped"]

    def pending(self) -> int:
        return len(self.run_ids())

    def paused(self, api: str, project: str) -> bool:
        return self._state()["paused"].get(_target(api, project), 0.0) > self.clock()

    def anything_due(self) -> bool:
        """Cheap (one listdir, one small read): is any queued run due now? ``kick``'s precondition."""
        ids = self.run_ids()
        if not ids:
            return False
        retry, now = self._state()["retry"], self.clock()
        return any(rid not in retry or retry[rid][1] <= now for rid in ids)

    # ----------------------------------------------------------------------------------------- sender
    def sweep_tmp(self) -> int:
        """Remove temp files a killed writer left (``.tmp-*`` older than ``TMP_SWEEP_AGE_SECONDS``)."""
        n, now = 0, self.clock()
        for name in os.listdir(self.root):
            if name.startswith(".tmp-"):
                p = os.path.join(self.root, name)
                with contextlib.suppress(OSError):
                    st = os.stat(p, follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode) and now - st.st_mtime > TMP_SWEEP_AGE_SECONDS:
                        os.unlink(p)
                        n += 1
        return n

    def due(self) -> list[Entry]:
        """Queued runs due now, terminal first, then oldest first. Under the store lock it also: removes runs the
        server already acknowledged (a sender killed between saving ``acked`` and removing the file), drops runs older
        than ``MAX_AGE_SECONDS`` (counted), forgets a backoff that belonged to an older state of the run, and parks a
        paused target's runs until its pause ends. The state is saved before any file is removed."""
        now = self.clock()
        with self._lock(SENDER_LOCK_TIMEOUT):
            st = self._state()
            out, gone, expired, changed = [], [], [], False
            live = set()
            for rid in self.run_ids():
                e = self._read(rid)
                if e is None:
                    continue
                live.add(rid)
                if st["acked"].get(rid, -1) >= e.seq:
                    gone.append(rid)
                    continue
                if now - e.mtime > MAX_AGE_SECONDS:
                    expired.append(rid)
                    continue
                r = st["retry"].get(rid)
                if r is not None and r[2] != e.seq:
                    st["retry"].pop(rid)  # a newer state: never inherits the old one's backoff
                    r, changed = None, True
                until = st["paused"].get(_target(e.api, e.project), 0.0)
                if until > now:
                    if r is None or r[1] < until:
                        st["retry"][rid] = [r[0] if r else 0, until, e.seq]
                        changed = True
                    continue
                if r is None or r[1] <= now:
                    out.append(e)
            stale = [r for r in st["retry"] if r not in live or r in gone or r in expired]
            for r in stale:
                st["retry"].pop(r, None)
            if expired:
                self._drop_count(st, len(expired), "expired")
            elif changed or stale:
                self._save_state(st)
            self._unlink(gone + expired)
        out.sort(key=lambda e: (not e.terminal, e.mtime, e.run_id))
        return out

    def next_due_at(self) -> float | None:
        ids = self.run_ids()
        if not ids:
            return None
        retry = self._state()["retry"]
        return min(retry[r][1] if r in retry else 0.0 for r in ids)

    @staticmethod
    def batches(entries: list[Entry]) -> list[list[Entry]]:
        """Group by (api, project), keeping order, into batches of at most MAX_BATCH_RUNS runs and MAX_BATCH_BYTES,
        measured with the SAME serialiser ``api.Client`` sends with (reviewer P1: a compact measure under-counts the
        wire body by ~13 %). Batches holding a terminal run come first, across groups."""
        groups: dict = {}
        for e in entries:
            groups.setdefault((e.api, e.project), []).append(e)
        out = []
        for es in groups.values():
            cur, size = [], _ENVELOPE_BYTES
            for e in es:
                n = _wire_len(e.body) + 2  # ", " between runs
                if cur and (len(cur) >= MAX_BATCH_RUNS or size + n > MAX_BATCH_BYTES):
                    out.append(cur)
                    cur, size = [], _ENVELOPE_BYTES
                cur.append(e)
                size += n
            if cur:
                out.append(cur)
        out.sort(key=lambda b: not any(e.terminal for e in b))  # stable: order within each kind is kept
        return out

    def settle(self, outcomes: list[tuple[Entry, str, float | None]], pause: tuple | None = None) -> None:
        """Record what the server said. ``outcomes``: (entry sent, "ok" | "retry" | "drop", minimum delay seconds).
        ``pause``: a target ``(api, project)`` whose sending pauses for ``PAUSE_SECONDS``.

        Write-ahead (reliability P1): ``acked``, the drop count and the backoff are saved FIRST, and only then are
        the files removed, and a file is removed only if it still holds the ``seq`` that was sent. A crash in between
        leaves a file whose ``seq`` is already acknowledged, which ``due`` removes and ``put`` never lets back below."""
        now = self.clock()
        with self._lock(SENDER_LOCK_TIMEOUT):
            st = self._state()
            remove, dropped = [], 0
            if pause is not None:
                st["paused"][_target(*pause)] = now + PAUSE_SECONDS
            for e, what, delay in outcomes:
                cur = self._read(e.run_id)
                same = cur is not None and cur.seq == e.seq
                if what == "ok":
                    if st["acked"].get(e.run_id, -1) < e.seq:
                        st["acked"].pop(e.run_id, None)
                        st["acked"][e.run_id] = e.seq
                    if same or cur is None:
                        st["retry"].pop(e.run_id, None)
                    if same:
                        remove.append(e.run_id)
                elif what == "drop":
                    if same:
                        st["retry"].pop(e.run_id, None)
                        remove.append(e.run_id)
                        dropped += 1
                elif same:
                    prev = st["retry"].get(e.run_id)
                    attempts = (prev[0] if prev and prev[2] == e.seq else 0) + 1
                    d = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2 ** min(attempts - 1, 16))
                    d *= 0.5 + random.random() / 2
                    if delay is not None:
                        d = max(d, min(RETRY_AFTER_MAX_SECONDS, delay))
                    st["retry"][e.run_id] = [attempts, now + d, e.seq]
            st["dropped"] += dropped
            self._save_state(st)
            self._unlink(remove)

    def send_batch(self, batch: list[Entry], client) -> tuple[list, bool]:
        """POST one batch. Returns (outcomes for ``settle``, pause this target). Never raises for a server or network
        answer. A whole-request 413 on more than one run is the sender's own sizing fault: the batch is split and
        each half sent, never dropped."""
        from speckeeper import api, auth
        try:
            _status, data, _headers = client.request("POST", "/agent-runs/batch",
                                                     {"runs": [e.body for e in batch]})
        except auth.AuthError:
            _log("pause:auth")
            return [(e, "retry", None) for e in batch], True
        except api.ApiError as err:
            ra = _retry_after(err.retry_after)
            if err.waf:  # a Cloudflare page (task 5582e608), not the server's refusal: back off, do not pause
                _log("retry:waf")
                return [(e, "retry", ra) for e in batch], False
            if err.status in (401, 403):
                _log("pause:%d" % err.status)
                return [(e, "retry", None) for e in batch], True
            if err.status == 413 and len(batch) > 1:
                _log("split:413")
                half = len(batch) // 2
                a, pa = self.send_batch(batch[:half], client)
                if pa:
                    return a + [(e, "retry", None) for e in batch[half:]], True
                b, pb = self.send_batch(batch[half:], client)
                return a + b, pb
            if err.status == 413:
                # one run ``put`` accepted (<= 64 KiB, the server's own per-run cap) can only draw a whole-request 413
                # from something in front of the server: retry slowly, never drop (reliability round 2, N2)
                _log("retry:413")
                return [(e, "retry", BACKOFF_MAX_SECONDS) for e in batch], False
            if err.status == 404:
                # the project is gone, OR this server/edge has no such route yet (a plugin newer than the deploy):
                # the two look alike, so retry slowly; a gone project's runs expire after MAX_AGE_SECONDS (counted)
                _log("retry:404")
                return [(e, "retry", BACKOFF_MAX_SECONDS) for e in batch], False
            if 400 <= err.status < 500 and err.status not in (408, 429):
                _log("drop:%d" % err.status)
                return [(e, "drop", None) for e in batch], False
            _log("retry:%s" % (err.status or err.code or "net"))
            return [(e, "retry", ra) for e in batch], False
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            _log("retry:bad_response")
            return [(e, "retry", None) for e in batch], False
        by_index = {r.get("index"): r for r in results if isinstance(r, dict)}
        out, codes = [], {}
        for i, e in enumerate(batch):
            r = by_index.get(i)
            sc = r.get("status_code") if isinstance(r, dict) else None
            if not isinstance(sc, int) or (r.get("run_id") not in (None, e.run_id)):
                what = "retry"
            elif sc in (200, 201):
                what = "ok"
            elif sc == 409 and r.get("code") == "run_frozen" and e.terminal:
                # a terminal state re-queued after the server froze the run (a hook killed between its spool write
                # and its own record, CCPLUGIN-9): the run is already closed there, so it is drained, not a drop
                what = "frozen"
            elif sc in (404, 409, 413, 422) or (sc == 500 and r.get("code") == "internal"):
                what = "drop"
            else:
                what = "retry"
            codes[what] = codes.get(what, 0) + 1
            out.append((e, "ok" if what == "frozen" else what, 5.0 if what == "retry" and sc == 503 else None))
        _log("sent:" + ",".join("%s=%d" % kv for kv in sorted(codes.items())))
        return out, False

    def send_due(self, client_for=None, deadline_at: float | None = None) -> tuple[int, int]:
        """Send every due run, batch by batch, until none is due or ``deadline_at`` (a ``time.monotonic()``
        value) has passed. A pause stops only its own target. Returns (runs acknowledged, runs attempted)."""
        client_for = client_for or default_client
        acked = attempted = 0
        clients: dict = {}
        paused: set = set()
        for batch in self.batches(self.due()):
            if deadline_at is not None and time.monotonic() >= deadline_at:
                break
            key = (batch[0].api, batch[0].project)
            if key in paused:
                continue
            if key not in clients:
                try:
                    clients[key] = client_for(*key)
                except ValueError:
                    clients[key] = None
            c = clients[key]
            if c is None:  # not an origin a token or telemetry may go to: keep it, back it off
                _log("skip:origin")
                self.settle([(e, "retry", None) for e in batch])
                continue
            attempted += len(batch)
            outcomes, pause = self.send_batch(batch, c)
            self.settle(outcomes, key if pause else None)
            acked += sum(1 for _, w, _ in outcomes if w == "ok")
            if pause:
                paused.add(key)
        return acked, attempted


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) < 1e12


def _target(api: str, project: str) -> str:
    return "%s|%s" % (api, project)


_ENVELOPE_BYTES = len(b'{"runs": []}')


def _wire_len(body) -> int:
    """Bytes of ``body`` as ``api.Client`` serialises it (``json.dumps`` defaults)."""
    return len(json.dumps(body).encode("utf-8"))


def _fsync_dir(path: str) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _retry_after(v) -> float | None:
    if isinstance(v, str) and v.isdigit():
        return float(v)
    return None


def _no_proxy_opener():
    """The API client's opener (redirects refused) WITHOUT environment proxies: the spool is global, so it may be
    drained under another repository's environment, whose ``HTTP(S)_PROXY`` must not see a loopback run body or an
    http token (security gate P2)."""
    import urllib.request
    from speckeeper import api
    return urllib.request.build_opener(api._NoRedirect, urllib.request.ProxyHandler({})).open


def default_client(api_base: str, project: str):
    """An ``api.Client`` for the spool, or None when telemetry may not go to ``api_base``: a token only to an
    approved origin; an unapproved loopback ``http`` API (the auth-off local stack) without one; nothing else. The
    loopback test is made here (``auth.origin_of`` keeps http only for a loopback host), not left to the caller."""
    from speckeeper import api, auth
    origin = auth.origin_of(api_base)
    if origin is None:
        return None
    if auth.approved_origin(api_base) is not None:
        return api.Client(api_base, project, auth.TokenProvider(auth.token_dir(), api_base),
                          opener=_no_proxy_opener())
    if origin.startswith("http://"):
        return api.Client(api_base, project, None, opener=_no_proxy_opener())
    return None


# --------------------------------------------------------------------------------------- detached sender
def _main_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "__main__.py")


def sender_running(root: str) -> bool:
    try:
        with bounded_lock(os.path.join(root, SENDER_LOCK_NAME), 0, nonblocking=True):
            return False
    except BlockingIOError:
        return True
    except (OSError, TimeoutError):
        return True  # cannot tell: do not pile up senders


def kick(spool: Spool | None = None, popen=None) -> bool:
    """Start the detached sender if a queued run is due now (not backed off, not parked by a pause) and no sender is
    running. Returns whether one was started. Never waits for it. Fast enough for a hook (no network, one fork+exec)."""
    import subprocess
    import sys
    sp = spool or Spool()
    if not sp.anything_due() or sender_running(sp.root):
        return False
    (popen or subprocess.Popen)(
        [sys.executable, "-I", "-B", _main_path(), "spool-send"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, start_new_session=True, cwd="/")
    return True


def put_and_kick(api: str, project: str, body: dict, spool: Spool | None = None) -> bool:
    """What a hook calls: ``put`` then, when it was queued, ``kick``, in the same hook, so a terminal state queued
    at ``Stop``/``SessionEnd`` is sent now rather than at the next session (reliability gate). A failure to start
    the sender is logged, never raised: the state is durable and the next kick sends it. ``put``'s own
    ``OSError``/``TimeoutError`` propagate (the caller must not mark the state reported)."""
    sp = spool or Spool()
    queued = sp.put(api, project, body)
    if queued:
        try:
            kick(sp)
        except (OSError, TimeoutError, ValueError) as e:
            _log("kick:" + type(e).__name__)
    return queued


def _hard_exit(signum, frame):  # noqa: ARG001
    os._exit(0)  # settle is idempotent and a post is a SET: being cut anywhere is safe


def sender_main(budget: float = SENDER_BUDGET_SECONDS, root: str | None = None) -> int:
    """``speckeeper spool-send``: the detached sender. One at a time (a non-blocking lock it holds for its life, its
    pid written in it). Sends due runs; while runs will be due before its budget ends it waits for them; after
    releasing its lock it checks once more, so a run queued while it was finishing is not left waiting. A round that
    attempts nothing ends it (no polling). The budget is checked between batches, and a hard ``SIGALRM`` at
    ``budget + HARD_CAP_GRACE_SECONDS`` ends it even inside a slow request. Always 0."""
    import signal
    try:
        signal.signal(signal.SIGALRM, _hard_exit)
        signal.alarm(int(budget + HARD_CAP_GRACE_SECONDS))
        os.umask(0o077)
        sp = Spool(root)  # the hook's own data dir: the child inherits CLAUDE_PLUGIN_DATA
        end = time.monotonic() + budget
        for _ in range(SENDER_ROUNDS):
            try:
                with bounded_lock(os.path.join(sp.root, SENDER_LOCK_NAME), 0, nonblocking=True) as fd:
                    os.ftruncate(fd, 0)
                    os.pwrite(fd, b"%d\n" % os.getpid(), 0)
                    sp.sweep_tmp()
                    while time.monotonic() < end:
                        _acked, attempted = sp.send_due(deadline_at=end)
                        nxt = sp.next_due_at()
                        if nxt is None:
                            break
                        wait = nxt - sp.clock()
                        if wait <= 0 and attempted == 0:
                            break  # due but nothing could be attempted: never spin on it
                        if wait > end - time.monotonic():
                            break
                        time.sleep(max(0.05, wait))
            except BlockingIOError:
                return 0  # another sender holds it
            if time.monotonic() >= end or not sp.anything_due():
                return 0
    except BaseException as e:  # noqa: BLE001 - detached, but still never noisy
        with contextlib.suppress(Exception):
            _log("sender_error:" + type(e).__name__)
    finally:
        with contextlib.suppress(Exception):
            signal.alarm(0)
    return 0
