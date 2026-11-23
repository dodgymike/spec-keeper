"""``speckeeper`` entry point, run by ``bin/speckeeper`` as ``python3 -I <this file> ...``.

Isolated mode (-I) puts neither this directory nor the current directory on ``sys.path``, so a ``json.py`` planted
in the project can never shadow the standard library. The plugin's own ``lib`` directory is added explicitly.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if __name__ == "__main__":
    if sys.argv[1:2] == ["hook"]:
        # Hooks go straight to ``hooks`` without importing ``cli`` (argparse, secrets, hmac: ~half the hook's import
        # time). The PreToolUse guard runs on every tool call in every project (2cf2a6f2), so this is its hot path.
        try:
            from speckeeper import hooks  # noqa: E402
        except BaseException:  # noqa: BLE001 - H-1: a torn upgrade must not print a traceback on every tool call
            sys.exit(0)
        sys.exit(hooks.main(sys.argv[2:]))
    from speckeeper.cli import main  # noqa: E402
    sys.exit(main(sys.argv[1:]))
