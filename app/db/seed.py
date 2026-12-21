import json
from pathlib import Path

import yaml

from app.db.database import get_connection
from config.settings import PROJECT_ROOT


def seed_brands(db_path: Path | str | None = None) -> None:
    with (PROJECT_ROOT / "config/brands.yaml").open(encoding="utf-8") as source:
        policies = yaml.safe_load(source)
    entries = {"default": policies["default"], **policies["brands"]}
    with get_connection(db_path) as connection:
        if connection.execute("SELECT COUNT(*) FROM brand_configs").fetchone()[0]:
            return
        connection.executemany(
            "INSERT INTO brand_configs (brand_name, tone, allowed_actions_json, allowed_languages_json) VALUES (?, ?, ?, ?)",
            [
                (name, policy["tone"], json.dumps(policy["allowed_actions"]), json.dumps(policy["allowed_languages"]))
                for name, policy in entries.items()
            ],
        )
