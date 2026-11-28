"""Every plugin test gets a private fallback data directory (CCPLUGIN-72).

``hooks.log`` and anything else that calls ``fsutil.data_dir()`` without ``CLAUDE_PLUGIN_DATA`` resolve the FALLBACK
(``$XDG_STATE_HOME/speckeeper``, else ``~/.local/state/speckeeper``). Tests that hand a store an explicit ``tmp_path``
still log through that resolution, so the corrupt-store tests wrote "binder store-reset" lines (and once a
``bindings/sess1.json``) into the developer's REAL fallback directory, which then read as a production symptom. And
since SessionStart now exports ``SPECKEEPER_DATA_DIR`` to Bash, a pytest started from Claude Code's Bash tool would
otherwise resolve the REAL plugin data directory. A test that wants a data directory sets one itself.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _private_fallback_data_dir(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("xdg-state")))
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.delenv("SPECKEEPER_DATA_DIR", raising=False)
