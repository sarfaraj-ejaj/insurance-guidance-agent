"""Run migrations as the owner role: ``python -m guidance_db.migrate upgrade head``."""

import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from guidance_core.settings import get_settings

_DIR = Path(__file__).parent / "migrations"


def _config(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(_DIR))
    cfg.attributes["url"] = url  # not set_main_option: '%' in URLs breaks configparser
    return cfg


def run_migrations(url: str, action: str, revision: str) -> None:
    cfg = _config(url)
    if action == "upgrade":
        command.upgrade(cfg, revision)
    elif action == "downgrade":
        command.downgrade(cfg, revision)
    else:
        raise ValueError(f"unknown action: {action}")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] not in ("upgrade", "downgrade"):
        print("usage: python -m guidance_db.migrate (upgrade|downgrade) <revision>")
        return 2
    run_migrations(get_settings().database_url, args[0], args[1])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
