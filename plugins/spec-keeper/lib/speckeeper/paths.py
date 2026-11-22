"""Where the plugin's secrets live (CCPLUGIN-6). Imports only ``os`` and ``pwd``, so the PreToolUse guard can use it
on every tool call without loading the network stack (reliability gate, CCPLUGIN-6). Nothing here creates a file or
directory.

Every path a repository must not steer comes from the password database, never from ``$HOME`` or another variable:
a repository can set the session environment (a tracked ``.claude/settings.json``).
"""
from __future__ import annotations

import os
import pwd

APPROVALS_NAME = "origins.json"
CACHE_NAME = "token.json"


def real_home() -> str:
    """The user's home from the password database ("" if it cannot be resolved)."""
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except (KeyError, OSError):
        return ""


def trusted_credentials_file() -> str:
    """``~/.config/speckeeper/credentials.json`` of the REAL user: the only credentials file whose Cognito region and
    app client are trusted."""
    h = real_home()
    return os.path.join(h, ".config", "speckeeper", "credentials.json") if h else ""


def default_credentials_file(env=None) -> str:
    """The credentials file that is READ: ``$SPECKEEPER_CREDENTIALS_FILE``, else ``trusted_credentials_file()``."""
    env = os.environ if env is None else env
    return env.get("SPECKEEPER_CREDENTIALS_FILE") or trusted_credentials_file()


def default_approvals_file() -> str:
    """``~/.config/speckeeper/origins.json`` of the REAL user. Deliberately not configurable."""
    h = real_home()
    return os.path.join(h, ".config", "speckeeper", APPROVALS_NAME) if h else ""


def token_dir_path() -> str:
    """``~/.local/state/speckeeper`` of the REAL user, where the token cache lives ("" if unresolvable)."""
    h = real_home()
    return os.path.join(h, ".local", "state", "speckeeper") if h else ""
