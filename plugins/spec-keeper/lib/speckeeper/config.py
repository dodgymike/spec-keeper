"""Project configuration discovery (CCPLUGIN-5).

A project opts in to the plugin with a TRACKED file ``.claude/speckeeper.json``::

    {"project": "spec-server", "api": "https://api.spec.elasticninja.com"}

It holds the project slug and the API base only: no ids and no secrets (CC_PLUGIN_DEEPDIVE §4.1). With no file,
or an invalid one, ``load_config`` returns None and every hook exits 0 silently, except the PreToolUse credential
guard, which reads no config and runs in every project (2cf2a6f2). That matters because a user-scope install runs
in every project.

The file is looked up in ``$CLAUDE_PROJECT_DIR`` first, then in the hook payload's ``cwd`` and its ancestors up to
the project dir, a git root or ``$HOME`` (see ``candidate_dirs``). It and its ``.claude`` directory must be owned by
this user, never world-writable, and group-writable only for the user's own primary group.

**Security note for the network tasks (CCPLUGIN-6/7, security gate on CCPLUGIN-5):** the repo chooses ``api``.
Before any token or telemetry is sent, the destination must be an origin the USER approved in user scope (a
built-in allowlist holding the deployed API, plus explicit user additions); a bearer token is never sent to the
loopback ``http`` exception unless the user added it.
"""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass

CONFIG_RELPATH = os.path.join(".claude", "speckeeper.json")
MAX_CONFIG_BYTES = 4096
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# https anywhere; plain http only for a loopback host (the local docker compose stack on :8080).
_API = re.compile(r"https://[A-Za-z0-9.-]{1,253}(?::\d{1,5})?(?:/[A-Za-z0-9._~/-]*)?"
                  r"|http://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?(?:/[A-Za-z0-9._~/-]*)?")


@dataclass(frozen=True)
class Config:
    project: str
    api: str
    path: str  # where it was found (local only; never sent anywhere)


def _private_enough(st) -> bool:
    """Owned by this user (or root), never world-writable, and group-writable only for the user's OWN primary group
    (a per-user private group under umask 002, the default on many Linux systems): another local user cannot plant it."""
    if st.st_uid not in (os.getuid(), 0) or st.st_mode & 0o002:
        return False
    return not (st.st_mode & 0o020) or st.st_gid == os.getgid()


def _read(path: str) -> Config | None:
    try:
        if not _private_enough(os.stat(os.path.dirname(path))):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or not _private_enough(st) or st.st_size > MAX_CONFIG_BYTES:
                return None
            raw = fh.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            return None
        d = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(d, dict):
        return None
    project, api = d.get("project"), d.get("api")
    if not (isinstance(project, str) and _SLUG.fullmatch(project)):
        return None
    if not (isinstance(api, str) and _API.fullmatch(api)):
        return None
    return Config(project=project, api=api.rstrip("/"), path=path)


def candidate_dirs(project_dir: str | None, cwd: str | None, max_depth: int = 32) -> list[str]:
    """``$CLAUDE_PROJECT_DIR``, then ``cwd`` and its parents, STOPPING at the project dir, a git root (a directory
    holding ``.git``) or ``$HOME``, whichever comes first, so a config planted in a shared parent (``/tmp``) or the
    user's own ``~/.claude`` never opts a whole tree in."""
    out: list[str] = []
    proj = os.path.normpath(project_dir) if project_dir and os.path.isabs(project_dir) else None
    if proj:
        out.append(proj)
    home = os.path.normpath(os.path.expanduser("~"))
    if cwd and os.path.isabs(cwd):
        d = os.path.normpath(cwd)
        for _ in range(max_depth):
            if d == home:
                break  # never above (or at) the home directory
            if d not in out:
                out.append(d)
            if d == proj or os.path.exists(os.path.join(d, ".git")):
                break
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    return out


def load_config(project_dir: str | None = None, cwd: str | None = None) -> Config | None:
    """The first valid ``.claude/speckeeper.json`` among ``candidate_dirs``, else None."""
    for d in candidate_dirs(project_dir, cwd):
        cfg = _read(os.path.join(d, CONFIG_RELPATH))
        if cfg is not None:
            return cfg
        if os.path.isfile(os.path.join(d, CONFIG_RELPATH)):
            return None  # present but invalid: do not keep walking up into a parent project's config
    return None
