"""One-click deterministic demo bootstrap for the V2 workbench database.

Everything here is synthetic and local.  The V2 defaults are:
* valid 3-day ledger import (45 rows),
* V2.1 six-policy paired development results (36 episodes),
* one rejected-sample audit (no business rows booked),
* one actionable sandbox created from fixed-policy, steady seed 301, day 1, onigiri (20 pieces).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from supply.db import connect, init_schema, now_iso, reset_schema
from supply.experiments import (
    episode_id_for,
    insert_sim_experiment,
    run_v2_development,
)
from supply.importer import commit_import, record_import_issues, validate_import
from supply.sandbox import create_sandbox
from supply.sample_data import invalid_bundle, valid_bundle

DEMO_MARKER_KEY = "demo_seed_v1"
DEMO_SANDBOX_TITLE = "演示沙盒：固定量 20（饭团，steady seed 301 D1）"


def _has_user_data(conn: sqlite3.Connection) -> bool:
    for table in ("purchase_orders", "sales", "inventory_moves", "sim_episodes", "sandboxes"):
        if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            return True
    return False


def seed_demo_database(conn: sqlite3.Connection, *, force: bool = False) -> dict[str, Any]:
    """Load the deterministic demo into an empty DB (or reset when force=True)."""
    init_schema(conn)
    marker = conn.execute("SELECT value FROM app_meta WHERE key=?", (DEMO_MARKER_KEY,)).fetchone()
    if marker and not force:
        return {"seeded": False, "reason": "demo already loaded"}
    if _has_user_data(conn) and not force:
        return {"seeded": False, "reason": "database has existing business data"}
    if force:
        reset_schema(conn)
    valid = valid_bundle()
    vv = validate_import(conn, valid, "演示数据：3 天校园便利店账本")
    if not vv.can_commit:
        raise RuntimeError("演示导入数据未通过校验: " + "; ".join(i["message"] for i in vv.issues[:5]))
    receipt = commit_import(
        conn, vv, source_name="演示数据：3 天校园便利店账本", source_kind="demo_seed",
        note="合成演示；全部业务行由主数据模板生成",
    )
    bundles = run_v2_development()
    insert_sim_experiment(conn, bundles, replace=True)
    invalid_v = validate_import(conn, invalid_bundle(), "含错样例：supply_invalid.xlsx（仅校验）")
    audit = record_import_issues(
        conn, invalid_v, source_name="含错样例：supply_invalid.xlsx（仅校验）",
        source_kind="demo_invalid_sample",
    )
    sandbox_id = create_sandbox(
        conn,
        episode_id=episode_id_for("steady", 301, "fixed"),
        day=1, sku="onigiri", title=DEMO_SANDBOX_TITLE,
    )
    conn.execute(
        "INSERT INTO app_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (DEMO_MARKER_KEY, now_iso()),
    )
    conn.commit()
    return {
        "seeded": True, "import": receipt, "episodes": len(bundles),
        "import_issues": audit["issues_inserted"], "sandbox_id": sandbox_id,
    }


def ensure_demo_loaded(conn: sqlite3.Connection) -> bool:
    """App-start convenience: fill only a truly empty DB; never overwrite user data."""
    init_schema(conn)
    marker = conn.execute("SELECT 1 FROM app_meta WHERE key=?", (DEMO_MARKER_KEY,)).fetchone()
    if marker:
        return False
    if _has_user_data(conn):
        return False
    result = seed_demo_database(conn, force=False)
    return bool(result.get("seeded"))


def init_demo_database(db_path: str | Path, *, force: bool = False) -> dict[str, Any]:
    conn = connect(db_path)
    try:
        return seed_demo_database(conn, force=force)
    finally:
        conn.close()
