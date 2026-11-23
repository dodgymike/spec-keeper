"""Tests for the spec-keeper Claude Code plugin (epic CCPLUGIN). No database, no network."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PLUGIN_LIB = REPO / "plugins" / "spec-keeper" / "lib"
FIXTURES = Path(__file__).parent / "fixtures"


def load_speckeeper(name: str):
    """Import ``speckeeper.<name>`` from the plugin's lib directory, the way the plugin's CLI shim does."""
    if str(PLUGIN_LIB) not in sys.path:
        sys.path.insert(0, str(PLUGIN_LIB))
    return importlib.import_module(f"speckeeper.{name}")
