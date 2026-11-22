"""``speckeeper`` entry point, run by ``bin/speckeeper`` as ``python3 -I <this file> ...``.

Isolated mode (-I) puts neither this directory nor the current directory on ``sys.path``, so a ``json.py`` planted
in the project can never shadow the standard library. The plugin's own ``lib`` directory is added explicitly.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from speckeeper.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
