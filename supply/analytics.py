"""Read-only queries and metric definitions for the V2 workbench.

All monetary values are integer cents.  Denominators are summed first (not an
average of per-day rates).  The simulation has true synthetic demand, while the
imported ledger only has observed sales -> imported stockout/forecast error is
explicitly N/A.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

SQL_DIR = Path(__file__).with_name("sql")


def sql_text(name: str) -> str:
    return (SQL_DIR / name).read_text(encoding="utf-8")


def _rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


@dataclass(frozen=True)
class SimFilter:
    run_label: str
    scenario: str
    seed: int
    strategy: str
    sku: str | None = None
    day_from: int = 1
    day_to: int = 30

    def with_days(self, day_from: int, day_to: int, sku: str | None = None) -> "SimFilter":
        return replace(self, day_from=day_from, day_to=day_to, sku=self.sku if sku is None else sku)

    def context(self) -> dict[str, Any]:
        return {
            "run_label": self.run_label, "scenario": self.scenario, "seed": self.seed,
            "strategy": self.strategy, "sku": self.sku or "全部商品",
            "day_from": self.day_from, "day_to": self.day_to,
        }


def sim_filter_options(conn: sqlite3.Connection) -> dict[str, Any]:
    ep_rows = _rows(conn, "SELECT DISTINCT run_label, scenario, seed, days FROM sim_episodes ORDER BY run_label, scenario, seed")
    strat_rows = _rows(conn, "SELECT DISTINCT strategy_code, strategy_name FROM sim_episodes")
    sku_rows = _rows(conn, "SELECT DISTINCT sku FROM sim_daily ORDER BY sku")
    run_labels = sorted({r["run_label"] for r in ep_rows})
    # Keep the public display order of policies, not alphabetical.
    order = {c: i for i, c in enumerate(("fixed", "A", "B", "ses", "ses_ss", "C_mock"))}
    strategies = sorted(strat_rows, key=lambda r: (order.get(r["strategy_code"], 99), r["strategy_code"]))
    return {
        "run_labels": run_labels,
        "scenarios": sorted({r["scenario"] for r in ep_rows}),
        "seeds": sorted({int(r["seed"]) for r in ep_rows}),
        "strategies": strategies, "skus": [r["sku"] for r in sku_rows],
        "day_min": 1,
        "day_max": max((int(r["days"]) for r in ep_rows), default=30),
        "episodes": ep_rows,
    }


def sim_daily(conn: sqlite3.Connection, flt: SimFilter) -> list[dict[str, Any]]:
    sql = (
        "SELECT e.run_label, e.suite, e.scenario, e.seed, e.strategy_code, e.strategy_name, "
        "e.prompt_version, e.model_id, e.is_real_model, e.episode_id, c.name_zh, "
        "d.day, d.sku, d.demand, d.available, d.sold, d.unmet, d.received, d.expired, "
        "d.closing_units, d.terminal_units, d.ordered_units, "
        "dd.cash_open_cents, dd.order_cost_cents AS day_order_cost_cents, "
        "dd.revenue_cents AS day_revenue_cents, dd.cash_close_cents "
        "FROM sim_daily d JOIN sim_episodes e ON e.episode_id = d.episode_id "
        "LEFT JOIN catalog c ON c.sku = d.sku "
        "LEFT JOIN sim_days dd ON dd.episode_id = d.episode_id AND dd.day = d.day "
        "WHERE e.run_label = ? AND e.scenario = ? AND e.seed = ? AND e.strategy_code = ? "
        "AND d.day BETWEEN ? AND ? "
    )
    params: list[Any] = [flt.run_label, flt.scenario, flt.seed, flt.strategy, flt.day_from, flt.day_to]
    if flt.sku:
        sql += "AND d.sku = ? "
        params.append(flt.sku)
    sql += "ORDER BY d.day, d.sku"
    return _rows(conn, sql, params)


def sim_plans(conn: sqlite3.Connection, flt: SimFilter) -> list[dict[str, Any]]:
    sql = (
        "SELECT e.run_label, e.suite, e.scenario, e.seed, e.strategy_code, e.strategy_name, e.episode_id, "
        "p.day, p.sku, p.forecast_units, p.forecast_method, p.projected_leftover, p.safety_stock, "
        "p.reorder_point, p.initial_need, p.after_cap, p.final_qty, p.unit_cost_cents, "
        "p.cap_applied, p.budget_scaled, p.plan_version, p.detail_json "
        "FROM sim_plans p JOIN sim_episodes e ON e.episode_id = p.episode_id "
        "WHERE e.run_label = ? AND e.scenario = ? AND e.seed = ? AND e.strategy_code = ? "
        "AND p.day BETWEEN ? AND ? "
    )
    params: list[Any] = [flt.run_label, flt.scenario, flt.seed, flt.strategy, flt.day_from, flt.day_to]
    if flt.sku:
        sql += "AND p.sku = ? "
        params.append(flt.sku)
    sql += "ORDER BY p.day, p.sku"
    return _rows(conn, sql, params)


def catalog_map(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {r["sku"]: dict(r) for r in _rows(conn, "SELECT sku, name_zh, unit_cost_cents, unit_price_cents, shelf_life_days FROM catalog")}


def _metrics(rows: Sequence[Mapping[str, Any]], catalog: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    demand = sum(int(r.get("demand", 0)) for r in rows)
    sold = sum(int(r.get("sold", 0)) for r in rows)
    unmet = sum(int(r.get("unmet", 0)) for r in rows)
    received = sum(int(r.get("received", 0)) for r in rows)
    expired = sum(int(r.get("expired", 0)) for r in rows)
    terminal = sum(int(r.get("terminal_units", 0)) for r in rows)
    revenue = 0
    cogs = 0
    inv_cost = 0
    for r in rows:
        cat = catalog.get(r.get("sku"))
        if cat is None:
            continue
        qty = int(r.get("sold", 0))
        revenue += qty * cat["unit_price_cents"]
        cogs += qty * cat["unit_cost_cents"]
        inv_cost += int(r.get("available", 0)) * cat["unit_cost_cents"]
    n = len(rows)
    avg_inv_cost = inv_cost / n if n else None
    avg_daily_cogs = cogs / n if n else None
    turnover_days = (avg_inv_cost / avg_daily_cogs) if avg_inv_cost is not None and avg_daily_cogs else None
    return {
        "rows": n, "units_observed": n,
        "demand": demand, "sold": sold, "unmet": unmet, "received": received,
        "expired": expired, "terminal_units": terminal,
        "unmet_rate": (unmet / demand) if demand else None,
        "expired_rate": (expired / received) if received else None,
        "revenue_cents": revenue, "cogs_cents": cogs, "gross_margin_cents": revenue - cogs,
        "gross_margin_rate": (revenue - cogs) / revenue if revenue else None,
        "avg_inventory_cost_cents": avg_inv_cost,
        "avg_daily_cogs_cents": avg_daily_cogs,
        "turnover_days": turnover_days,
    }


def sim_overview_metrics(conn: sqlite3.Connection, flt: SimFilter) -> dict[str, Any]:
    cat = catalog_map(conn)
    rows = sim_daily(conn, flt)
    m = _metrics(rows, cat)
    m["forecast"] = sim_forecast_accuracy(conn, flt)
    m["filter"] = flt.context()
    return m


def sim_forecast_accuracy(conn: sqlite3.Connection, flt: SimFilter) -> dict[str, Any]:
    sql = (
        "SELECT p.day AS decision_day, p.sku, p.forecast_units, d.demand AS actual_demand, p.forecast_method "
        "FROM sim_plans p JOIN sim_episodes e ON e.episode_id = p.episode_id "
        "JOIN sim_daily d ON d.episode_id = p.episode_id AND d.day = p.day + 1 AND d.sku = p.sku "
        "WHERE e.run_label = ? AND e.scenario = ? AND e.seed = ? AND e.strategy_code = ? "
        "AND p.day BETWEEN ? AND ? AND p.forecast_units IS NOT NULL "
    )
    params: list[Any] = [flt.run_label, flt.scenario, flt.seed, flt.strategy, flt.day_from, flt.day_to]
    if flt.sku:
        sql += "AND p.sku = ? "
        params.append(flt.sku)
    rows = _rows(conn, sql, params)
    n = len(rows)
    abs_sum = sum(abs(float(r["forecast_units"]) - int(r["actual_demand"])) for r in rows)
    actual_sum = sum(int(r["actual_demand"]) for r in rows)
    return {
        "samples": n, "mae": round(abs_sum / n, 4) if n else None,
        "wape": round(abs_sum / actual_sum, 6) if actual_sum else None,
        "demand_sum": actual_sum,
        "definition": "预报决策日 d 对目标日 d+1 的条件；MAE 单位件；WAPE=Σ|预测−事后真实需求|/Σ事后真实需求（预测输入仍是当时可见销量，受缺货截尾）",
    }


def sim_product_metrics(conn: sqlite3.Connection, flt: SimFilter) -> list[dict[str, Any]]:
    cat = catalog_map(conn)
    rows = sim_daily(conn, flt)
    skus = sorted(cat) if not flt.sku else [flt.sku]
    out = []
    for sku in skus:
        subset = [r for r in rows if r["sku"] == sku]
        m = _metrics(subset, cat)
        m["sku"] = sku
        m["name_zh"] = cat.get(sku, {}).get("name_zh", sku)
        m["forecast"] = sim_forecast_accuracy(conn, replace(flt, sku=sku))
        out.append(m)
    return out


def sim_episode_comparison(conn: sqlite3.Connection, run_label: str, scenario: str, seed: int) -> list[dict[str, Any]]:
    """Whole-episode net profit by policy — never aggregate this over date/SKU filters."""
    return _rows(
        conn,
        "SELECT episode_id, run_label, scenario, seed, days, strategy_code, strategy_name, "
        "prompt_version, model_id, is_real_model, net_profit_cents, revenue_cents, purchases_cents, "
        "demand_units, unmet_units, unmet_rate, expired_units, expired_rate, "
        "terminal_units, terminal_cost_cents, gross_margin_cents, forecast_mae, forecast_wape, "
        "forecast_samples, total_requests, fallback_days, notes "
        "FROM sim_episodes WHERE run_label=? AND scenario=? AND seed=? "
        "ORDER BY CASE strategy_code WHEN 'fixed' THEN 0 WHEN 'A' THEN 1 WHEN 'B' THEN 2 "
        "WHEN 'ses' THEN 3 WHEN 'ses_ss' THEN 4 WHEN 'C_mock' THEN 5 ELSE 9 END, strategy_code",
        (run_label, scenario, seed),
    )


def sim_strategy_overview(conn: sqlite3.Connection, run_label: str) -> list[dict[str, Any]]:
    """Whole-run aggregate per policy (clearly across complete episodes only)."""
    return _rows(
        conn,
        "SELECT strategy_code, strategy_name, COUNT(*) AS episodes, "
        "SUM(net_profit_cents) AS net_profit_total_cents, "
        "ROUND(AVG(net_profit_cents), 2) AS net_profit_mean_cents, "
        "SUM(demand_units) AS demand_units, SUM(unmet_units) AS unmet_units, "
        "CASE WHEN SUM(demand_units)=0 THEN NULL ELSE ROUND(SUM(unmet_units)*1.0/SUM(demand_units),6) END AS unmet_rate, "
        "SUM(received_units) AS received_units, SUM(expired_units) AS expired_units, "
        "CASE WHEN SUM(received_units)=0 THEN NULL ELSE ROUND(SUM(expired_units)*1.0/SUM(received_units),6) END AS expired_rate, "
        "SUM(revenue_cents) AS revenue_cents, SUM(gross_margin_cents) AS gross_margin_cents, "
        "CASE WHEN SUM(revenue_cents)=0 THEN NULL ELSE ROUND(SUM(gross_margin_cents)*1.0/SUM(revenue_cents),6) END AS gross_margin_rate, "
        "SUM(forecast_samples) AS forecast_samples, "
        "CASE WHEN SUM(forecast_samples)=0 THEN NULL ELSE ROUND(SUM(COALESCE(forecast_mae,0)*forecast_samples)*1.0/SUM(forecast_samples),4) END AS forecast_mae_weighted "
        "FROM sim_episodes WHERE run_label=? GROUP BY strategy_code, strategy_name "
        "ORDER BY CASE strategy_code WHEN 'fixed' THEN 0 WHEN 'A' THEN 1 WHEN 'B' THEN 2 "
        "WHEN 'ses' THEN 3 WHEN 'ses_ss' THEN 4 WHEN 'C_mock' THEN 5 ELSE 9 END, strategy_code",
        (run_label,),
    )


def sim_shortage_events(conn: sqlite3.Connection, flt: SimFilter) -> list[dict[str, Any]]:
    sql = (
        "SELECT d.day, d.sku, c.name_zh, d.demand, d.available, d.sold, d.unmet, d.received, "
        "d.expired, d.closing_units, d.terminal_units, d.ordered_units, "
        "p.forecast_units, p.projected_leftover, p.safety_stock, p.reorder_point, "
        "p.initial_need, p.after_cap, p.final_qty, e.episode_id, e.strategy_code, e.strategy_name "
        "FROM sim_daily d JOIN sim_episodes e ON e.episode_id = d.episode_id "
        "LEFT JOIN catalog c ON c.sku = d.sku "
        "LEFT JOIN sim_plans p ON p.episode_id = d.episode_id AND p.day = d.day AND p.sku = d.sku "
        "WHERE e.run_label = ? AND e.scenario = ? AND e.seed = ? AND e.strategy_code = ? "
        "AND d.day BETWEEN ? AND ? AND d.unmet > 0 "
    )
    params: list[Any] = [flt.run_label, flt.scenario, flt.seed, flt.strategy, flt.day_from, flt.day_to]
    if flt.sku:
        sql += "AND d.sku = ? "
        params.append(flt.sku)
    sql += "ORDER BY d.day ASC, d.unmet DESC, d.sku"
    return _rows(conn, sql, params)


def sim_day_detail(conn: sqlite3.Connection, episode_id: str, day: int) -> dict[str, Any]:
    daily = _rows(
        conn,
        "SELECT d.*, c.name_zh FROM sim_daily d LEFT JOIN catalog c ON c.sku = d.sku "
        "WHERE d.episode_id=? AND d.day=? ORDER BY d.sku", (episode_id, day),
    )
    plans = _rows(conn, "SELECT * FROM sim_plans WHERE episode_id=? AND day=? ORDER BY sku", (episode_id, day))
    day_row = _rows(conn, "SELECT * FROM sim_days WHERE episode_id=? AND day=?", (episode_id, day))
    ep = _rows(conn, "SELECT * FROM sim_episodes WHERE episode_id=?", (episode_id,))
    return {"episode": ep[0] if ep else None, "day": day_row[0] if day_row else None, "daily": daily, "plans": plans}


def shortage_change(conn: sqlite3.Connection, flt: SimFilter, *, window: int = 7, end_day: int | None = None) -> dict[str, Any]:
    """Paired trailing window vs the preceding equal-length window."""
    end = int(end_day if end_day is not None else flt.day_to)
    cur_from = max(1, end - window + 1)
    prev_to = cur_from - 1
    prev_from = max(1, prev_to - window + 1)
    current = _metrics(sim_daily(conn, flt.with_days(cur_from, end)), catalog_map(conn))
    prev = _metrics(sim_daily(conn, flt.with_days(prev_from, prev_to)), catalog_map(conn)) if prev_to >= 1 else _metrics([], catalog_map(conn))
    cur_rate, prev_rate = current["unmet_rate"], prev["unmet_rate"]
    return {
        "window_days": window,
        "current_period": {"from": cur_from, "to": end},
        "previous_period": {"from": prev_from, "to": prev_to} if prev_to >= 1 else None,
        "current": {"demand": current["demand"], "unmet": current["unmet"], "unmet_rate": cur_rate},
        "previous": {"demand": prev["demand"], "unmet": prev["unmet"], "unmet_rate": prev_rate},
        "delta_unmet_units": current["unmet"] - prev["unmet"],
        "delta_unmet_rate": (cur_rate - prev_rate) if cur_rate is not None and prev_rate is not None else None,
        "has_previous": bool(prev["rows"]),
    }


# ---------------------------------------------------------------- V2.0 imports
def imported_as_of_day(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT MAX(day) AS m FROM ("
        "SELECT day FROM sales UNION ALL SELECT day FROM inventory_moves UNION ALL "
        "SELECT received_day AS day FROM receipt_batches)"
    ).fetchone()
    return int(row["m"] or 0)


def imported_daily_check(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return _rows(conn, sql_text("daily_inventory_check.sql"))


def imported_product_metrics(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return _rows(conn, sql_text("product_metrics.sql"))


def imported_purchase_status(conn: sqlite3.Connection, as_of_day: int | None = None) -> dict[str, Any]:
    day = imported_as_of_day(conn) if as_of_day is None else int(as_of_day)
    rows = _rows(conn, sql_text("purchase_open_overdue.sql"), {"as_of_day": day})
    return {"as_of_day": day, "rows": rows}


def imported_handcalc(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = _rows(conn, sql_text("handcalc_onigiri_day2.sql"))
    return rows[0] if rows else {}


def imported_overview(conn: sqlite3.Connection) -> dict[str, Any]:
    counts = {
        "catalog": conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0],
        "purchase_orders": conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0],
        "purchase_order_lines": conn.execute("SELECT COUNT(*) FROM purchase_order_lines").fetchone()[0],
        "receipt_batches": conn.execute("SELECT COUNT(*) FROM receipt_batches").fetchone()[0],
        "sales": conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0],
        "inventory_moves": conn.execute("SELECT COUNT(*) FROM inventory_moves").fetchone()[0],
        "import_batches": conn.execute("SELECT COUNT(*) FROM import_batches").fetchone()[0],
        "import_issues": conn.execute("SELECT COUNT(*) FROM import_issues WHERE status='待修正'").fetchone()[0],
    }
    metrics = imported_product_metrics(conn)
    checks = imported_daily_check(conn)
    recon_fail = [r for r in checks if r["reconciles_next"] == 0 or r["nonnegative"] == 0]
    return {
        "counts": counts, "product_metrics": metrics, "as_of_day": imported_as_of_day(conn),
        "reconciliation_failures": len(recon_fail), "daily_check": checks,
    }


def sim_shortage_count(conn: sqlite3.Connection, flt: SimFilter) -> dict[str, int]:
    rows = sim_daily(conn, flt)
    return {
        "days_with_unmet": len({r["day"] for r in rows if r["unmet"] > 0}),
        "sku_days_with_unmet": sum(1 for r in rows if r["unmet"] > 0),
        "total_unmet_units": sum(r["unmet"] for r in rows),
    }
