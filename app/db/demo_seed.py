from pathlib import Path

from app.db.database import get_connection

_DEMO_TABLES = ("shipments", "conversations", "messages", "timeline_events",
                "tms_write_audit", "llm_call_audit", "brand_configs")


def seed_demo_if_empty(database_path: Path, seed_path: Path) -> None:
    source = seed_path.resolve()
    if not source.is_file() or source == database_path.resolve():
        return

    with get_connection(database_path) as conn:
        conn.execute("ATTACH DATABASE ? AS demo", (f"{source.as_uri()}?mode=ro",))
        # Keep the emptiness check and the copy in one transaction across startup workers.
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM main.shipments LIMIT 1").fetchone():
            return
        if not conn.execute("SELECT 1 FROM demo.shipments LIMIT 1").fetchone():
            return

        for table in _DEMO_TABLES:
            source_columns = {row["name"] for row in conn.execute(f"PRAGMA demo.table_info({table})")}
            columns = [row["name"] for row in conn.execute(f"PRAGMA main.table_info({table})")
                       if row["name"] in source_columns]
            if table in {"llm_call_audit", "tms_write_audit"} and "id" in columns:
                columns.remove("id")
            if not columns:
                continue
            names = ", ".join(f'"{name}"' for name in columns)
            conflict = " OR IGNORE" if table == "brand_configs" else ""
            conn.execute(f"INSERT{conflict} INTO main.{table} ({names}) SELECT {names} FROM demo.{table}")
