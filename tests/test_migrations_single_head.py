"""The Alembic chain must have exactly ONE head.

The suite builds its schema with ``create_all()``, so it never runs the migration
chain. Without this check, two migrations sharing a ``down_revision`` would merge
green and break ``alembic upgrade head`` at deploy time (the ``f0mergeheads``
failure). Added with ACCESS-4.
"""
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parent.parent


def test_alembic_has_a_single_head():
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, f"multiple alembic heads: {heads}"
