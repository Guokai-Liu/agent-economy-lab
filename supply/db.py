"""SQLite schema and connection helpers for the V2 supply workbench.

Money is always integer cents.  The imported ledger, the simulation results and
the interactive sandbox are three separate table families so a sandbox click can
never mutate a completed simulation or an imported accounting record.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- V2.0 imported ledger -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_name TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    source_sha256 TEXT,
    total_rows INTEGER NOT NULL DEFAULT 0,
    inserted_rows INTEGER NOT NULL DEFAULT 0,
    skipped_existing INTEGER NOT NULL DEFAULT 0,
    error_rows INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog (
    sku TEXT PRIMARY KEY,
    name_zh TEXT NOT NULL,
    unit_cost_cents INTEGER NOT NULL CHECK (unit_cost_cents >= 0),
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents >= 0),
    shelf_life_days INTEGER NOT NULL CHECK (shelf_life_days >= 1),
    import_id INTEGER REFERENCES import_batches(id)
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    order_id TEXT PRIMARY KEY,
    supplier TEXT NOT NULL,
    order_day INTEGER NOT NULL CHECK (order_day >= 0),
    total_cents INTEGER NOT NULL CHECK (total_cents >= 0),
    note TEXT,
    import_id INTEGER REFERENCES import_batches(id)
);

CREATE TABLE IF NOT EXISTS purchase_order_lines (
    order_id TEXT NOT NULL REFERENCES purchase_orders(order_id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL CHECK (line_no >= 1),
    sku TEXT NOT NULL REFERENCES catalog(sku),
    ordered_qty INTEGER NOT NULL CHECK (ordered_qty > 0),
    unit_cost_cents INTEGER NOT NULL CHECK (unit_cost_cents >= 0),
    expected_day INTEGER NOT NULL CHECK (expected_day >= 0),
    PRIMARY KEY (order_id, line_no)
);

CREATE TABLE IF NOT EXISTS receipt_batches (
    receipt_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    sku TEXT NOT NULL REFERENCES catalog(sku),
    received_qty INTEGER NOT NULL CHECK (received_qty > 0),
    received_day INTEGER NOT NULL CHECK (received_day >= 0),
    expiry_day INTEGER NOT NULL CHECK (expiry_day >= received_day),
    note TEXT,
    import_id INTEGER REFERENCES import_batches(id),
    FOREIGN KEY (order_id, line_no) REFERENCES purchase_order_lines(order_id, line_no)
);

CREATE TABLE IF NOT EXISTS sales (
    sale_id TEXT PRIMARY KEY,
    day INTEGER NOT NULL CHECK (day >= 0),
    sku TEXT NOT NULL REFERENCES catalog(sku),
    units_sold INTEGER NOT NULL CHECK (units_sold >= 0),
    sold_out INTEGER NOT NULL CHECK (sold_out IN (0, 1)),
    revenue_cents INTEGER NOT NULL CHECK (revenue_cents >= 0),
    import_id INTEGER REFERENCES import_batches(id)
);

CREATE TABLE IF NOT EXISTS inventory_moves (
    move_id TEXT PRIMARY KEY,
    day INTEGER NOT NULL CHECK (day >= 0),
    sku TEXT NOT NULL REFERENCES catalog(sku),
    move_type TEXT NOT NULL CHECK (move_type IN ('opening','receipt','sale','expiry','terminal','adjustment')),
    quantity INTEGER NOT NULL,
    source_ref TEXT,
    note TEXT,
    import_id INTEGER REFERENCES import_batches(id)
);

CREATE TABLE IF NOT EXISTS import_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_name TEXT NOT NULL,
    table_name TEXT NOT NULL,
    row_no INTEGER,
    business_key TEXT,
    field TEXT,
    code TEXT NOT NULL,
    message TEXT NOT NULL,
    suggestion TEXT,
    status TEXT NOT NULL DEFAULT '待修正',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

-- V2.1 paired simulation results ----------------------------------------------------
CREATE TABLE IF NOT EXISTS sim_runs (
    run_label TEXT PRIMARY KEY,
    suite TEXT NOT NULL,
    scenarios TEXT NOT NULL,
    seeds TEXT NOT NULL,
    days INTEGER NOT NULL,
    description TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sim_episodes (
    episode_id TEXT PRIMARY KEY,
    run_label TEXT NOT NULL REFERENCES sim_runs(run_label) ON DELETE CASCADE,
    suite TEXT NOT NULL,
    scenario TEXT NOT NULL,
    seed INTEGER NOT NULL,
    days INTEGER NOT NULL,
    strategy_code TEXT NOT NULL,
    strategy_name TEXT NOT NULL,
    prompt_version TEXT,
    model_id TEXT,
    is_real_model INTEGER NOT NULL DEFAULT 0,
    net_profit_cents INTEGER NOT NULL,
    revenue_cents INTEGER NOT NULL,
    purchases_cents INTEGER NOT NULL,
    demand_units INTEGER NOT NULL,
    unmet_units INTEGER NOT NULL,
    received_units INTEGER NOT NULL,
    expired_units INTEGER NOT NULL,
    terminal_units INTEGER NOT NULL,
    terminal_cost_cents INTEGER NOT NULL,
    unmet_rate REAL,
    expired_rate REAL,
    forecast_mae REAL,
    forecast_wape REAL,
    forecast_samples INTEGER NOT NULL DEFAULT 0,
    gross_margin_cents INTEGER NOT NULL,
    total_requests INTEGER,
    fallback_days INTEGER,
    notes TEXT,
    UNIQUE (run_label, scenario, seed, strategy_code)
);

CREATE TABLE IF NOT EXISTS sim_days (
    episode_id TEXT NOT NULL REFERENCES sim_episodes(episode_id) ON DELETE CASCADE,
    day INTEGER NOT NULL,
    weekday INTEGER,
    is_weekend INTEGER,
    cash_open_cents INTEGER,
    order_cost_cents INTEGER,
    revenue_cents INTEGER,
    cash_close_cents INTEGER,
    PRIMARY KEY (episode_id, day)
);

CREATE TABLE IF NOT EXISTS sim_daily (
    episode_id TEXT NOT NULL REFERENCES sim_episodes(episode_id) ON DELETE CASCADE,
    day INTEGER NOT NULL,
    sku TEXT NOT NULL,
    demand INTEGER NOT NULL,
    available INTEGER NOT NULL,
    sold INTEGER NOT NULL,
    unmet INTEGER NOT NULL,
    received INTEGER NOT NULL,
    expired INTEGER NOT NULL,
    closing_units INTEGER NOT NULL,
    terminal_units INTEGER NOT NULL,
    ordered_units INTEGER NOT NULL,
    PRIMARY KEY (episode_id, day, sku)
);

CREATE TABLE IF NOT EXISTS sim_plans (
    episode_id TEXT NOT NULL REFERENCES sim_episodes(episode_id) ON DELETE CASCADE,
    day INTEGER NOT NULL,
    sku TEXT NOT NULL,
    forecast_units REAL,
    forecast_method TEXT,
    projected_leftover INTEGER,
    safety_stock INTEGER,
    reorder_point INTEGER,
    initial_need INTEGER,
    after_cap INTEGER,
    final_qty INTEGER NOT NULL,
    unit_cost_cents INTEGER NOT NULL,
    cap_applied INTEGER NOT NULL DEFAULT 0,
    budget_scaled INTEGER NOT NULL DEFAULT 0,
    plan_version TEXT,
    detail_json TEXT,
    PRIMARY KEY (episode_id, day, sku)
);

CREATE TABLE IF NOT EXISTS sim_snapshots (
    episode_id TEXT NOT NULL REFERENCES sim_episodes(episode_id) ON DELETE CASCADE,
    day INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL,
    PRIMARY KEY (episode_id, day)
);

-- V2.2 interactive procurement sandbox ---------------------------------------------
CREATE TABLE IF NOT EXISTS sandboxes (
    sandbox_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source_episode_id TEXT NOT NULL REFERENCES sim_episodes(episode_id),
    source_run_label TEXT,
    source_strategy_code TEXT,
    source_scenario TEXT,
    source_seed INTEGER,
    source_day INTEGER NOT NULL,
    source_sku TEXT NOT NULL,
    suggestion_version TEXT NOT NULL,
    opening_cash_cents INTEGER NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    current_day INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'created',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sandbox_suggestions (
    sandbox_id TEXT NOT NULL REFERENCES sandboxes(sandbox_id) ON DELETE CASCADE,
    suggestion_version TEXT NOT NULL,
    sku TEXT NOT NULL,
    forecast_units REAL,
    forecast_method TEXT,
    projected_leftover INTEGER,
    safety_stock INTEGER,
    reorder_point INTEGER,
    initial_need INTEGER,
    after_cap INTEGER,
    suggested_qty INTEGER NOT NULL,
    unit_cost_cents INTEGER NOT NULL,
    max_units_per_sku INTEGER NOT NULL,
    cap_applied INTEGER,
    budget_scaled INTEGER,
    detail_json TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (sandbox_id, suggestion_version, sku)
);

CREATE TABLE IF NOT EXISTS sandbox_orders (
    order_id TEXT PRIMARY KEY,
    sandbox_id TEXT NOT NULL REFERENCES sandboxes(sandbox_id) ON DELETE CASCADE,
    suggestion_version TEXT NOT NULL,
    order_day INTEGER NOT NULL,
    expected_day INTEGER NOT NULL,
    status TEXT NOT NULL,
    total_cost_cents INTEGER NOT NULL CHECK (total_cost_cents >= 0),
    adjustment_reason TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (sandbox_id, suggestion_version)
);

CREATE TABLE IF NOT EXISTS sandbox_order_lines (
    order_id TEXT NOT NULL REFERENCES sandbox_orders(order_id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL,
    sku TEXT NOT NULL,
    suggested_qty INTEGER NOT NULL,
    confirmed_qty INTEGER NOT NULL CHECK (confirmed_qty > 0),
    unit_cost_cents INTEGER NOT NULL,
    expected_day INTEGER NOT NULL,
    original_expected_day INTEGER NOT NULL,
    PRIMARY KEY (order_id, line_no)
);

CREATE TABLE IF NOT EXISTS sandbox_receipts (
    receipt_id TEXT PRIMARY KEY,
    sandbox_id TEXT NOT NULL REFERENCES sandboxes(sandbox_id) ON DELETE CASCADE,
    order_id TEXT NOT NULL REFERENCES sandbox_orders(order_id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL,
    sku TEXT NOT NULL,
    received_qty INTEGER NOT NULL CHECK (received_qty > 0),
    received_day INTEGER NOT NULL,
    expiry_day INTEGER NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (order_id, line_no) REFERENCES sandbox_order_lines(order_id, line_no)
);

CREATE TABLE IF NOT EXISTS sandbox_inventory_moves (
    move_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sandbox_id TEXT NOT NULL REFERENCES sandboxes(sandbox_id) ON DELETE CASCADE,
    day INTEGER NOT NULL,
    sku TEXT NOT NULL,
    move_type TEXT NOT NULL CHECK (move_type IN ('opening','receipt')),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    ref_type TEXT,
    ref_id TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sandbox_lots (
    lot_id TEXT PRIMARY KEY,
    sandbox_id TEXT NOT NULL REFERENCES sandboxes(sandbox_id) ON DELETE CASCADE,
    sku TEXT NOT NULL,
    units INTEGER NOT NULL CHECK (units > 0),
    received_day INTEGER NOT NULL,
    expiry_day INTEGER NOT NULL,
    source_type TEXT NOT NULL,
    source_ref TEXT,
    note TEXT
);

CREATE TABLE IF NOT EXISTS sandbox_cash_moves (
    move_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sandbox_id TEXT NOT NULL REFERENCES sandboxes(sandbox_id) ON DELETE CASCADE,
    day INTEGER NOT NULL,
    amount_cents INTEGER NOT NULL,
    kind TEXT NOT NULL,
    ref_id TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sandbox_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sandbox_id TEXT NOT NULL REFERENCES sandboxes(sandbox_id) ON DELETE CASCADE,
    day INTEGER,
    event_type TEXT NOT NULL,
    detail_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_sim_episodes_key ON sim_episodes(run_label, scenario, seed, strategy_code);
CREATE INDEX IF NOT EXISTS ix_sim_daily_day ON sim_daily(episode_id, day, sku);
CREATE INDEX IF NOT EXISTS ix_moves_sku_day ON inventory_moves(sku, day);
CREATE INDEX IF NOT EXISTS ix_sandbox_order_lines_order ON sandbox_order_lines(order_id, line_no);
CREATE INDEX IF NOT EXISTS ix_sandbox_receipts_order ON sandbox_receipts(order_id, line_no);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the local workbench database (create its parent directory)."""
    text = str(path)
    if text != ":memory:":
        Path(text).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(text, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO app_meta(key, value) VALUES ('schema_version', '2.2') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    conn.commit()


def reset_schema(conn: sqlite3.Connection) -> None:
    """Drop every table in this database, then recreate the current schema."""
    conn.execute("PRAGMA foreign_keys = OFF")
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    for row in rows:
        name = row["name"].replace('"', '""')
        kind = conn.execute(
            "SELECT type FROM sqlite_master WHERE name=?", (row["name"],)
        ).fetchone()["type"]
        statement = "DROP VIEW" if kind == "view" else "DROP TABLE"
        conn.execute(f'{statement} IF EXISTS "{name}"')
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    init_schema(conn)


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [
        "catalog", "purchase_orders", "purchase_order_lines", "receipt_batches", "sales",
        "inventory_moves", "import_batches", "import_issues", "sim_episodes", "sim_daily",
        "sim_plans", "sim_snapshots", "sandboxes", "sandbox_orders", "sandbox_receipts",
        "sandbox_inventory_moves", "sandbox_events",
    ]
    return {name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in names}
