#!/usr/bin/env python3
"""Bump the spec-keeper plugin version everywhere it is declared (CCPLUGIN-5).

Claude Code's ``claude plugin update`` keys on the manifest ``version``, so a rebuild with an unchanged version may
never reach users (agent-bus lesson, CC_PLUGIN_DEEPDIVE §3). Every release therefore bumps:

* ``plugins/spec-keeper/.claude-plugin/plugin.json`` ``version``
* ``.claude-plugin/marketplace.json`` → the ``spec-keeper`` entry's ``version``
* ``plugins/spec-keeper/lib/speckeeper/__init__.py`` ``__version__``

Usage: ``scripts/plugin_release.py major|minor|patch`` (or ``--check`` to verify the three agree; exit 1 if not).
Writes are atomic per file. Prints only the old and new version.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_JSON = os.path.join(ROOT, "plugins", "spec-keeper", ".claude-plugin", "plugin.json")
MARKET_JSON = os.path.join(ROOT, ".claude-plugin", "marketplace.json")
INIT_PY = os.path.join(ROOT, "plugins", "spec-keeper", "lib", "speckeeper", "__init__.py")
_SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_INIT_RX = re.compile(r'^__version__ = "([^"]+)"$', re.M)


def _write(path: str, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def versions(root: str = ROOT) -> dict[str, str]:
    pj = json.loads(_read(os.path.join(root, os.path.relpath(PLUGIN_JSON, ROOT))))
    mj = json.loads(_read(os.path.join(root, os.path.relpath(MARKET_JSON, ROOT))))
    entry = [p for p in mj["plugins"] if p.get("name") == "spec-keeper"]
    init = _read(os.path.join(root, os.path.relpath(INIT_PY, ROOT)))
    m = _INIT_RX.search(init)
    return {"plugin.json": pj["version"], "marketplace.json": entry[0]["version"] if entry else "",
            "__init__.py": m.group(1) if m else ""}


def bump(part: str, root: str = ROOT) -> tuple[str, str]:
    vs = versions(root)
    if len(set(vs.values())) != 1:
        raise SystemExit("versions disagree; fix by hand first: " + ", ".join(f"{k}={v}" for k, v in vs.items()))
    old = vs["plugin.json"]
    m = _SEMVER.fullmatch(old)
    if not m:
        raise SystemExit(f"not a semver version: {old}")
    a, b, c = (int(x) for x in m.groups())
    new = {"major": f"{a + 1}.0.0", "minor": f"{a}.{b + 1}.0", "patch": f"{a}.{b}.{c + 1}"}[part]
    p = os.path.join(root, os.path.relpath(PLUGIN_JSON, ROOT))
    pj = json.loads(_read(p)); pj["version"] = new
    _write(p, json.dumps(pj, indent=2) + "\n")
    p = os.path.join(root, os.path.relpath(MARKET_JSON, ROOT))
    mj = json.loads(_read(p))
    for e in mj["plugins"]:
        if e.get("name") == "spec-keeper":
            e["version"] = new
    _write(p, json.dumps(mj, indent=2) + "\n")
    p = os.path.join(root, os.path.relpath(INIT_PY, ROOT))
    _write(p, _INIT_RX.sub(f'__version__ = "{new}"', _read(p), count=1))
    return old, new


def main(argv: list[str]) -> int:
    if argv == ["--check"]:
        vs = versions()
        ok = len(set(vs.values())) == 1
        print("plugin versions " + ("agree: " + vs["plugin.json"] if ok else "DISAGREE: " + str(vs)))
        return 0 if ok else 1
    if len(argv) != 1 or argv[0] not in ("major", "minor", "patch"):
        print(__doc__.strip().splitlines()[0] + "\nusage: plugin_release.py major|minor|patch|--check", file=sys.stderr)
        return 2
    old, new = bump(argv[0])
    print(f"spec-keeper plugin {old} -> {new}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
