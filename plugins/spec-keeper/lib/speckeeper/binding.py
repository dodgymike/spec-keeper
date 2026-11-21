"""Task-binding intents (CCPLUGIN-7 writes them; the CCPLUGIN-8 binder claims them).

The CLI is the actor and the hook is the binder (CC_PLUGIN_DEEPDIVE §4.3). After a successful task verb the CLI
writes ``<data dir>/pending/<nonce>.json`` (0600, atomically) and prints ``speckeeper-event: <nonce>``. The nonce is
``secrets.token_hex(16)``: 128 random bits, so it cannot be guessed to claim or forge someone else's intent.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time

#: Anchored to a whole line: a server-controlled field printed on the JSON line (a task title) cannot plant a decoy
#: (json.dumps escapes newlines, so it can never start a line of its own; security gate, CCPLUGIN-7).
NONCE_RX = re.compile(r"^speckeeper-event: ([0-9a-f]{32})$", re.MULTILINE)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", re.ASCII)
OPENING = {"started", "bound"}
CLOSING = {"completed", "released"}
KEEPING = {"blocked", "unblocked", "note"}
EVENTS = OPENING | CLOSING | KEEPING


def new_nonce() -> str:
    return secrets.token_hex(16)


def write_intent(data_dir: str, event: str, task: str, project: str, extra: dict | None = None) -> str:
    """Called by the CLI after a successful task verb. Returns the nonce to print."""
    from speckeeper.fsutil import atomic_write
    if event not in EVENTS or not _ID.fullmatch(task) or not _ID.fullmatch(project):
        raise ValueError("bad intent")
    nonce = new_nonce()
    d = os.path.join(data_dir, "pending")
    os.makedirs(d, mode=0o700, exist_ok=True)
    rec = {"event": event, "task": task, "project": project, "at": time.time(), **(extra or {})}
    sid = os.environ.get("SPECKEEPER_SESSION_ID")  # exported to Bash by the SessionStart hook
    if sid and _ID.fullmatch(sid):
        rec["session"] = sid
    atomic_write(os.path.join(d, nonce + ".json"), json.dumps(rec).encode())
    return nonce
