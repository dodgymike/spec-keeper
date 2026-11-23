"""Best-effort PreToolUse guard for the plugin's secrets (CCPLUGIN-6).

It denies a model tool call (Bash, Read, Edit, MultiEdit, Write, NotebookEdit, Grep, Glob) whose input names the
token cache (``<data dir>/token.json``), the credentials file, or the user's approved-origins file
(``~/.config/speckeeper/origins.json``: editing it is how a prompt-injected model would add an attacker's API).

**This is NOT a security boundary.** It is the same accepted limit as agent-bus ``store-guard.sh`` (PLUGIN-21).
It matches literal paths and basenames in the tool input, so an indirection (a variable, an encoded path, a
script that reads the file, a glob) gets past it. It exists to stop the model from wandering into these files by
accident, or because a prompt or a message asked it to.

The contract is the one hook exception to H-1. A deny returns a reason, which ``hooks.main`` writes to the
ORIGINAL stderr before exiting 2: Claude Code blocks the call and shows the reason to the model. Everything else,
including any parse trouble, returns None, which allows the call (exit 0, no output). A broken guard therefore
fails open and never locks the user out.
"""
from __future__ import annotations

import os

_GENERIC = ("token.json", "credentials.json", "origins.json")  # basenames that count only next to the plugin's name
GUARDED_TOOLS = frozenset({"Bash", "Read", "Edit", "MultiEdit", "Write", "NotebookEdit", "Grep", "Glob"})
_INPUT_KEYS = ("command", "file_path", "notebook_path", "path", "pattern", "glob")
REASON = ("spec-keeper: this tool call names the plugin's token cache, credentials file or approved-origins file. "
          "Do not read, print, copy or edit them (only the user edits the approved origins); use the speckeeper CLI, which authenticates for you. (Best-effort plugin guard, "
          "CCPLUGIN-6; not a security boundary.)")


def guarded_paths(data_dir: str, credentials_file: str, approvals_file: str = "") -> list[str]:
    out = []
    for p in (os.path.join(data_dir, "token.json") if data_dir else "", credentials_file, approvals_file):
        if p:
            out.append(p)
            real = os.path.realpath(p)  # any symlinked component, not only the last (a hung mount stays a known limit)
            if real != p:
                out.append(real)
    return out


def _needles(paths: list[str]) -> list[str]:
    n = set()
    for p in paths:
        n.add(p)
        n.add(os.path.basename(p))
        home = os.path.expanduser("~")
        if p.startswith(home + os.sep):
            n.add("~" + p[len(home):])
            n.add("$HOME" + p[len(home):])
    # A bare basename that is too generic would block normal work; keep only distinctive ones.
    return sorted(x for x in n if x and (os.sep in x or x in _GENERIC))


def _near_plugin(text: str, paths: list[str]) -> bool:
    """True when ``text`` also names the plugin: its data or credentials directory, or either spelling."""
    if "speckeeper" in text or "spec-keeper" in text:
        return True
    return any(os.path.basename(os.path.dirname(p)) and os.path.basename(os.path.dirname(p)) in text for p in paths)


def check(payload: dict, paths: list[str]) -> str | None:
    """The deny reason if this PreToolUse payload names a guarded file, else None."""
    try:
        if payload.get("hook_event_name") != "PreToolUse" or payload.get("tool_name") not in GUARDED_TOOLS:
            return None
        ti = payload.get("tool_input")
        if not isinstance(ti, dict):
            return None
        hay = [ti[k] for k in _INPUT_KEYS if isinstance(ti.get(k), str)]
        if not hay:
            return None
        needles = _needles(paths)
        for h in hay:
            # Unquote the common shell forms so 'x' "x" and \x spellings match too.
            flat = h.replace("\\", "").replace("'", "").replace('"', "")
            for n in needles:
                if n in h or n in flat:
                    if n in _GENERIC and not _near_plugin(flat, paths):
                        continue  # a bare generic basename only counts next to the plugin's own directory name
                    return REASON
        return None
    except Exception:  # noqa: BLE001 - fail open
        return None
