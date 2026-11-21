"""The ``speckeeper`` command line (CCPLUGIN-5 skeleton).

Only ``hook <event>`` and ``version`` exist so far. The task verbs (claim-next, complete, …) arrive in CCPLUGIN-7.
``hook`` never fails and never writes to stdout (H-1, H-2); see ``hooks.py``.
"""
from __future__ import annotations

import sys

from speckeeper import __version__


def main(argv: list[str]) -> int:
    if argv[:1] == ["hook"]:
        from speckeeper import hooks
        return hooks.main(argv[1:])
    if argv[:1] in (["version"], ["--version"]):
        sys.stdout.write(f"speckeeper {__version__}\n")
        return 0
    sys.stderr.write("usage: speckeeper hook <event> | speckeeper version\n")
    return 2
