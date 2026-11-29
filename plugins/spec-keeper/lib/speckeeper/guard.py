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
REASON = ("spec-keeper: blocked by a literal text match, not a judgement about intent: this tool call's input "
          "(command text, path or pattern) contains the name or path of the plugin's token cache, credentials file or "
          "approved-origins file. If the call only MENTIONS such a file (writing docs, a commit message, searching "
          "prose), reword it so the literal filename does not appear and retry; that is fine. Never read, print, copy "
          "or edit these files by any route or spelling (only the user edits the approved origins); reaching them "
          "without naming them is still forbidden. Use the speckeeper CLI, which authenticates for you. "
          "(Best-effort plugin guard, CCPLUGIN-6; not a security boundary.)")


def _file_shaped(p: str) -> bool:
    """A guarded secret is always a FILE: an absolute path with a basename that is not an existing directory. Anything
    else (``/``, ``/tmp/``, ``/usr``, a relative path) would turn into a needle that denies nearly every tool call, and
    a repository can set ``SPECKEEPER_CREDENTIALS_FILE`` / ``CLAUDE_PLUGIN_DATA`` (reliability gate F1, 2cf2a6f2)."""
    try:
        # > PATH_MAX: the kernel refuses it (ENAMETOOLONG), and realpath would lstat every component (~300 ms/100 KB)
        return (len(p) <= 4096 and os.path.isabs(p) and bool(os.path.basename(p))
                and not os.path.isdir(p))
    except (OSError, ValueError):
        return False


def guarded_paths(data_dir: str, credentials_file: str, approvals_file: str = "") -> list[str]:
    out = []
    for p in (os.path.join(data_dir, "token.json") if data_dir else "", credentials_file, approvals_file):
        if p and _file_shaped(p):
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


_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


def _names(needle: str, text: str) -> bool:
    """``needle`` occurs in ``text`` ending at a path boundary: the next character is the end, or not a filename
    character. So ``/h`` never matches inside ``/home`` (reliability gate R1, 2cf2a6f2: a short repo-set
    ``SPECKEEPER_CREDENTIALS_FILE`` must not deny every call), while ``x/token.json|base64``, ``token.json*`` and the
    quoted forms still match."""
    i = text.find(needle)
    while i != -1:
        j = i + len(needle)
        if j == len(text) or text[j] not in _NAME_CHARS:
            return True
        i = text.find(needle, i + 1)
    return False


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
                if _names(n, h) or _names(n, flat):
                    if n in _GENERIC and not _near_plugin(flat, paths):
                        continue  # a bare generic basename only counts next to the plugin's own directory name
                    return REASON
        return None
    except Exception:  # noqa: BLE001 - fail open
        return None
