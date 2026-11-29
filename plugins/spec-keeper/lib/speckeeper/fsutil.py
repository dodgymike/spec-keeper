"""Small filesystem helpers shared by the hooks, the binder and the spool (CCPLUGIN-5).

* ``atomic_write`` (H-5): temp file in the same directory, fsync, then ``os.replace``, so a reader sees the old
  or the new content and never a torn file. Mode 0600. The parent directory is then fsynced so the rename survives
  a crash; a filesystem that refuses that is tolerated (the write has already taken effect).
* ``locked``: an exclusive ``flock`` on a sidecar lock file. Hooks run concurrently and unordered (DECISIONS.md,
  CCPLUGIN-2 row 10), so every shared store is read-modified-written under it.
* ``data_dir``: ``$CLAUDE_PLUGIN_DATA`` (set for every hook on 2.1.329; CCPLUGIN-2 row 9); else
  ``$SPECKEEPER_DATA_DIR``, which the SessionStart hook exports to the session's Bash commands so a ``speckeeper``
  CLI run from the Bash tool (where ``CLAUDE_PLUGIN_DATA`` is unset) writes where the hooks read (CCPLUGIN-72), and
  only if it is a trusted directory (``trusted_dir``); else the fallback ``$XDG_STATE_HOME/speckeeper`` or
  ``~/.local/state/speckeeper``. Created 0700.
* ``fallback_dir``: that fallback, for the binder and the sweep to look in for intents a CLI without either variable
  stranded there (CCPLUGIN-72 defence in depth), only when it is not the data dir itself and is trusted.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import stat
import tempfile

DATA_DIR_ENV = "SPECKEEPER_DATA_DIR"


def trusted_dir(path) -> bool:
    """An existing directory, not a symlink, owned by this user and not writable by group or others (CCPLUGIN-6 trust
    rules): a directory another account could plant files in is never read or written."""
    if not isinstance(path, str) or not os.path.isabs(path) or "\x00" in path:
        return False
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022


def fallback_path() -> str:
    """``$XDG_STATE_HOME/speckeeper`` or ``~/.local/state/speckeeper``: where a process with neither data-dir variable
    writes. Nothing is created."""
    state = os.environ.get("XDG_STATE_HOME")
    if not state or not os.path.isabs(state):
        state = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "speckeeper")


def data_dir_path() -> str:
    """``data_dir()``'s location without creating or chmod-ing it."""
    base = os.environ.get("CLAUDE_PLUGIN_DATA")
    if base and os.path.isabs(base):
        return base
    exported = os.environ.get(DATA_DIR_ENV)
    if exported and trusted_dir(exported):
        return exported
    return fallback_path()


def fallback_dir(primary: str) -> str | None:
    """The fallback directory when it is a DIFFERENT, trusted directory from ``primary``; else None. The binder and
    the sweep claim only THIS session's intents from its ``pending/`` (CCPLUGIN-72)."""
    fb = fallback_path()
    if not trusted_dir(fb):
        return None
    try:
        if os.path.realpath(fb) == os.path.realpath(primary):
            return None
    except (OSError, ValueError):
        return None
    return fb


def data_dir() -> str:
    base = data_dir_path()
    os.makedirs(base, mode=0o700, exist_ok=True)
    st = os.stat(base)
    if st.st_uid == os.getuid() and st.st_mode & 0o077:
        os.chmod(base, 0o700)  # an existing directory created looser: tighten it before it holds tokens or spool
    return base


def atomic_write(path: str, data: bytes, mode: int = 0o600, *, sync_dir: bool = True) -> None:
    """``sync_dir=False`` skips the directory fsync, for a hot path that batches its own."""
    d = os.path.dirname(path) or "."
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        raise
    # Durability of the rename itself. Outside the cleanup block above: after the replace `tmp` no longer exists, and
    # a refused directory fsync must neither unlink anything nor fail a write that already took effect.
    if not sync_dir:
        return
    dfd = None
    try:
        dfd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        if dfd is not None:
            with contextlib.suppress(OSError):
                os.close(dfd)


@contextlib.contextmanager
def locked(path: str):
    """Exclusive advisory lock on ``<path>.lock`` for the duration of the block.

    Never unlink a ``.lock`` file: the kernel releases a dead holder's ``flock``, and unlinking reintroduces the
    lock-unlink race. Inside a hook the SIGALRM watchdog bounds the wait (verified by the reliability gate)."""
    fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
