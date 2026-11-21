"""Small filesystem helpers shared by the hooks, the binder and the spool (CCPLUGIN-5).

* ``atomic_write`` (H-5): temp file in the same directory, fsync, then ``os.replace``, so a reader sees the old
  or the new content and never a torn file. Mode 0600.
* ``locked``: an exclusive ``flock`` on a sidecar lock file. Hooks run concurrently and unordered (DECISIONS.md,
  CCPLUGIN-2 row 10), so every shared store is read-modified-written under it.
* ``data_dir``: ``$CLAUDE_PLUGIN_DATA`` (set for every hook on 2.1.329; CCPLUGIN-2 row 9), falling back to
  ``$XDG_STATE_HOME/speckeeper`` or ``~/.local/state/speckeeper``. Created 0700.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import tempfile


def data_dir() -> str:
    base = os.environ.get("CLAUDE_PLUGIN_DATA")
    if not base or not os.path.isabs(base):
        state = os.environ.get("XDG_STATE_HOME")
        if not state or not os.path.isabs(state):
            state = os.path.join(os.path.expanduser("~"), ".local", "state")
        base = os.path.join(state, "speckeeper")
    os.makedirs(base, mode=0o700, exist_ok=True)
    st = os.stat(base)
    if st.st_uid == os.getuid() and st.st_mode & 0o077:
        os.chmod(base, 0o700)  # an existing directory created looser: tighten it before it holds tokens or spool
    return base


def atomic_write(path: str, data: bytes, mode: int = 0o600) -> None:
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
