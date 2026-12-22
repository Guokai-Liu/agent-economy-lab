"""V2.1 public development pairing: six policies on frozen synthetic worlds.

Suite ``v2_development``: steady / sudden_closure / retraction_overlap,
new seeds 301 and 302, 30 days.  It is separate from frozen eval_v1 and
retest_v1.  Every policy gets the same immutable World for a (scenario, seed);
each policy's own engine produces its own visible history.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from economy.config import DEFAULT_RULES
from economy.llm.mock import MockAdapter
from economy.models import ObservationSnapshot
from economy.runner import StrategySummary, run_episode
from economy.scenarios import build_scenario
from economy.strategies.a_history import HistoryRuleStrategy
from economy.strategies.b_announcement import AnnouncementRuleStrategy
from economy.strategies.c_agent import ToolAgentStrategy

from supply.strategies import (
    PLAN_VERSION,
    SPEC_BY_CODE,
    STRATEGY_CODES,
    STRATEGY_SPECS,
    FixedOrderStrategy,
    SESPolicyStrategy,
)

RUN_LABEL = "v2_development_301_302"
SUITE = "v2_development"
SCENARIOS = ("steady", "sudden_closure", "retraction_overlap")
SEEDS = (301, 302)
DAYS = 30
MOCK_PROMPT_VERSION = "c-v2"
MOCK_MODEL_ID = "mock-valid"


def _catalog() -> dict[str, dict[str, int]]:
    return {
        s.sku: {
            "unit_cost_cents": s.unit_cost_cents,
            "unit_price_cents": s.unit_price_cents,
            "shelf_life_days": s.shelf_life_days,
        }
        for s in DEFAULT_RULES.catalog
    }


def episode_id_for(scenario: str, seed: int, strategy_code: str, run_label: str = RUN_LABEL) -> str:
    return f"{run_label}:{scenario}:s{seed}:{strategy_code}"


def make_v2_strategy(code: str):
    """New strategy object per episode; C uses the existing offline Mock chain."""
    if code == "fixed":
        return FixedOrderStrategy()
    if code == "A":
        return HistoryRuleStrategy()
    if code == "B":
        return AnnouncementRuleStrategy()
    if code == "ses":
        return SESPolicyStrategy(use_safety_stock=False)
    if code == "ses_ss":
        return SESPolicyStrategy(use_safety_stock=True)
    if code == "C_mock":
        return ToolAgentStrategy(MockAdapter("valid"), prompt_version=MOCK_PROMPT_VERSION)
    raise ValueError(f"unknown V2 strategy {code!r}; choose from {', '.join(STRATEGY_CODES)}")


def _num_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _plan_from_trace(code: str, day: int, snapshot: ObservationSnapshot, proposal) -> list[dict[str, Any]]:
    """Flatten one day's decision into per-SKU plan rows (decision-time only)."""
    spec = SPEC_BY_CODE[code]
    trace = proposal.trace or {}
    per = trace.get("per_sku") or {}
    catalog = {s.sku: s for s in snapshot.catalog}
    rows: list[dict[str, Any]] = []
    for sku, row in per.items():
        forecast = _num_or_none(row.get("forecast_units"))
        if forecast is None and code in ("A", "B"):
            forecast = _num_or_none(row.get("target_units"))
        projected = _int_or_none(row.get("projected_leftover"))
        safety = _int_or_none(row.get("safety_stock"))
        reorder = _int_or_none(row.get("reorder_point"))
        initial = _int_or_none(row.get("initial_need", row.get("need")))
        after_cap = _int_or_none(row.get("after_cap"))
        final = _int_or_none(row.get("final", proposal.quantities.get(sku, 0))) or 0
        if code in ("A", "B"):
            forecast = _num_or_none(row.get("target_units"))
            safety = 0
            reorder = math.ceil(forecast) if forecast is not None else None
        if code == "fixed":
            forecast, projected, safety, reorder = None, None, None, None
        rows.append({
            "day": day, "sku": sku, "forecast_units": forecast,
            "forecast_method": spec.forecast_method if forecast is not None else None,
            "projected_leftover": projected, "safety_stock": safety,
            "reorder_point": reorder, "initial_need": initial, "after_cap": after_cap,
            "final_qty": final, "unit_cost_cents": catalog[sku].unit_cost_cents,
            "cap_applied": int(after_cap is not None and initial is not None and after_cap < initial),
            "budget_scaled": int(after_cap is not None and final < after_cap),
            "plan_version": trace.get("plan_version", PLAN_VERSION),
            "detail_json": json.dumps(row, ensure_ascii=False, sort_keys=True),
        })
    if not per:
        # C Mock does not expose a planning forecast; record its order only.
        for sku in sorted(proposal.quantities):
            rows.append({
                "day": day, "sku": sku, "forecast_units": None, "forecast_method": None,
                "projected_leftover": None, "safety_stock": None, "reorder_point": None,
                "initial_need": None, "after_cap": None,
                "final_qty": int(proposal.quantities.get(sku, 0)),
                "unit_cost_cents": catalog[sku].unit_cost_cents,
                "cap_applied": 0, "budget_scaled": 0,
                "plan_version": trace.get("prompt_version", PLAN_VERSION),
                "detail_json": json.dumps(
                    {"rationale": proposal.rationale, "fallback": trace.get("fallback")},
                    ensure_ascii=False, sort_keys=True,
                ),
            })
    return rows


@dataclass
class EpisodeBundle:
    episode_id: str
    run_label: str
    suite: str
    scenario: str
    seed: int
    days: int
    strategy_code: str
    strategy_name: str
    prompt_version: str | None
    model_id: str | None
    is_real_model: bool
    episode: Any
    sim_days: list[dict[str, Any]]
    sim_daily: list[dict[str, Any]]
    plans: list[dict[str, Any]]
    snapshots: dict[int, str]
    forecast_samples: int
    forecast_abs_error_sum: float
    forecast_actual_sum: int
    forecast_mae: float | None
    forecast_wape: float | None
    gross_margin_cents: int

    @property
    def strategy_spec(self):
        return SPEC_BY_CODE[self.strategy_code]


def _summarise_bundle(
    scenario: str, seed: int, days: int, code: str, episode,
    sim_days: list[dict[str, Any]], sim_daily: list[dict[str, Any]],
    plans: list[dict[str, Any]], snapshots: dict[int, str],
) -> EpisodeBundle:
    spec = SPEC_BY_CODE[code]
    catalog = _catalog()
    by_day_sku = {(r["day"], r["sku"]): r for r in sim_daily}
    abs_sum = 0.0
    actual_sum = 0
    n = 0
    for plan in plans:
        if plan["forecast_units"] is None:
            continue
        actual_row = by_day_sku.get((plan["day"] + 1, plan["sku"]))
        if actual_row is None:
            continue
        actual = actual_row["demand"]
        abs_sum += abs(plan["forecast_units"] - actual)
        actual_sum += actual
        n += 1
    mae = round(abs_sum / n, 4) if n else None
    wape = round(abs_sum / actual_sum, 6) if actual_sum else None
    gross = 0
    for row in sim_daily:
        cat = catalog[row["sku"]]
        gross += row["sold"] * (cat["unit_price_cents"] - cat["unit_cost_cents"])
    rep = episode.agent
    return EpisodeBundle(
        episode_id=episode_id_for(scenario, seed, code),
        run_label=RUN_LABEL, suite=SUITE, scenario=scenario, seed=seed, days=days,
        strategy_code=code, strategy_name=spec.label,
        prompt_version=(getattr(rep, "prompt_version", None) if rep else None),
        model_id=(getattr(rep, "model_id", None) if rep else None),
        is_real_model=bool(getattr(rep, "is_real_model", False) if rep else False),
        episode=episode, sim_days=sim_days, sim_daily=sim_daily, plans=plans, snapshots=snapshots,
        forecast_samples=n, forecast_abs_error_sum=abs_sum, forecast_actual_sum=actual_sum,
        forecast_mae=mae, forecast_wape=wape, gross_margin_cents=gross,
    )


def run_v2_development(progress: Callable[[str], None] | None = None) -> list[EpisodeBundle]:
    """Run all six policies on the three-scenario, two-seed V2 dev suite."""
    bundles: list[EpisodeBundle] = []
    total = len(SCENARIOS) * len(SEEDS)
    n = 0
    for scenario in SCENARIOS:
        for seed in SEEDS:
            n += 1
            world = build_scenario(scenario, seed, DAYS)
            for code in STRATEGY_CODES:
                if progress:
                    progress(f"[{n}/{total}] {scenario} seed={seed} {code} ...")
                strategy = make_v2_strategy(code)
                episode = run_episode(world, strategy, DEFAULT_RULES)
                sim_days: list[dict[str, Any]] = []
                sim_daily: list[dict[str, Any]] = []
                for d in episode.days:
                    sim_days.append({
                        "day": d.day, "weekday": d.weekday, "is_weekend": int(d.is_weekend),
                        "cash_open_cents": d.cash_open_cents, "order_cost_cents": d.order_cost_cents,
                        "revenue_cents": d.revenue_cents, "cash_close_cents": d.cash_close_cents,
                    })
                    for sku, r in d.per_sku.items():
                        sim_daily.append({
                            "day": d.day, "sku": sku, "demand": r.demand, "available": r.available,
                            "sold": r.sold, "unmet": r.unmet, "received": r.received,
                            "expired": r.expired, "closing_units": r.closing_units,
                            "terminal_units": r.terminal_units, "ordered_units": r.ordered_units,
                        })
                plans: list[dict[str, Any]] = []
                snapshots: dict[int, str] = {}
                for dec in episode.decisions:
                    snapshots[dec.day] = dec.snapshot.model_dump_json()
                    if dec.proposal is not None:
                        plans.extend(_plan_from_trace(code, dec.day, dec.snapshot, dec.proposal))
                bundles.append(_summarise_bundle(
                    scenario, seed, DAYS, code, episode, sim_days, sim_daily, plans, snapshots,
                ))
    return bundles


def _num(x: float | None) -> float | None:
    return None if x is None else round(float(x), 4)


def episode_summary_rows(bundles: Sequence[EpisodeBundle]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for b in bundles:
        s: StrategySummary = b.episode.summary
        rep = b.episode.agent
        rows.append({
            "run_label": b.run_label, "suite": b.suite, "scenario": b.scenario, "seed": b.seed,
            "days": b.days, "strategy_code": b.strategy_code, "strategy_name": b.strategy_name,
            "prompt_version": b.prompt_version or "N/A", "model_id": b.model_id or "N/A",
            "is_real_model": int(b.is_real_model), "is_mock": int(rep.agent_mode == "mock") if rep else 0,
            "net_profit_cents": s.net_profit_cents, "revenue_cents": s.revenue_cents,
            "purchases_cents": s.purchases_cents, "demand_units": s.demand_units,
            "unmet_units": s.unmet_units, "unmet_rate": _num(s.unmet_rate),
            "received_units": s.received_units, "expired_units": s.expired_units,
            "expired_rate": _num(s.expired_rate), "terminal_units": s.terminal_inventory_units,
            "terminal_cost_cents": s.terminal_inventory_cost_cents,
            "gross_margin_cents": b.gross_margin_cents,
            "forecast_samples": b.forecast_samples if b.strategy_spec.has_forecast else 0,
            "forecast_mae": b.forecast_mae if b.strategy_spec.has_forecast else None,
            "forecast_wape": b.forecast_wape if b.strategy_spec.has_forecast else None,
            "total_requests": getattr(rep, "total_requests", None) if rep else None,
            "fallback_days": getattr(rep, "fallback_days", None) if rep else None,
            "notes": "synthetic; Mock 仅验证流程" if b.strategy_code == "C_mock" else "synthetic",
        })
    return rows


def sku_summary_rows(bundles: Sequence[EpisodeBundle]) -> list[dict[str, Any]]:
    catalog = _catalog()
    rows: list[dict[str, Any]] = []
    for b in bundles:
        for sku, s in sorted(b.episode.summary.per_sku.items()):
            cat = catalog[sku]
            sold = s.demand_units - s.unmet_units
            revenue = sold * cat["unit_price_cents"]
            cogs = sold * cat["unit_cost_cents"]
            rows.append({
                "scenario": b.scenario, "seed": b.seed, "strategy_code": b.strategy_code,
                "strategy_name": b.strategy_name, "sku": sku, "demand_units": s.demand_units,
                "sold_units": sold, "unmet_units": s.unmet_units,
                "unmet_rate": round(s.unmet_units / s.demand_units, 6) if s.demand_units else None,
                "received_units": s.received_units, "expired_units": s.expired_units,
                "expired_rate": round(s.expired_units / s.received_units, 6) if s.received_units else None,
                "terminal_units": s.terminal_inventory_units,
                "terminal_cost_cents": s.terminal_inventory_cost_cents,
                "revenue_cents": revenue, "cogs_cents": cogs, "gross_margin_cents": revenue - cogs,
            })
    return rows


def strategy_summary_rows(bundles: Sequence[EpisodeBundle]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for spec in STRATEGY_SPECS:
        subset = [b for b in bundles if b.strategy_code == spec.code]
        if not subset:
            continue
        demand = sum(b.episode.summary.demand_units for b in subset)
        unmet = sum(b.episode.summary.unmet_units for b in subset)
        received = sum(b.episode.summary.received_units for b in subset)
        expired = sum(b.episode.summary.expired_units for b in subset)
        revenue = sum(b.episode.summary.revenue_cents for b in subset)
        # COGS from SKU rows is exact: demand - unmet = sold, times public unit cost.
        cogs = sum(r["cogs_cents"] for r in sku_summary_rows(subset))
        gross = revenue - cogs
        samples = sum(b.forecast_samples for b in subset) if spec.has_forecast else 0
        abs_sum = sum(b.forecast_abs_error_sum for b in subset) if spec.has_forecast else 0
        actual_sum = sum(b.forecast_actual_sum for b in subset) if spec.has_forecast else 0
        net = [b.episode.summary.net_profit_cents for b in subset]
        rows.append({
            "strategy_code": spec.code, "strategy_name": spec.label, "episodes": len(subset),
            "demand_units": demand, "unmet_units": unmet,
            "unmet_rate": round(unmet / demand, 6) if demand else None,
            "received_units": received, "expired_units": expired,
            "expired_rate": round(expired / received, 6) if received else None,
            "revenue_cents": revenue, "cogs_cents": cogs, "gross_margin_cents": gross,
            "gross_margin_rate": round(gross / revenue, 6) if revenue else None,
            "net_profit_mean_cents": round(sum(net) / len(net), 2) if net else None,
            "net_profit_total_cents": sum(net),
            "forecast_samples": samples,
            "forecast_mae": round(abs_sum / samples, 4) if samples else None,
            "forecast_wape": round(abs_sum / actual_sum, 6) if actual_sum else None,
            "forecast_method": spec.forecast_method or "不适用（无显式预测）",
            "note": "C Mock valid (c-v2) 直接采用参考订单，等于 B；不是真实模型成绩" if spec.code == "C_mock"
                    else ("固定量不产生预测；N/A" if spec.code == "fixed" else "synthetic; paired world"),
        })
    return rows


def forecast_detail_rows(bundles: Sequence[EpisodeBundle]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for b in bundles:
        if not b.strategy_spec.has_forecast:
            continue
        by_day_sku = {(r["day"], r["sku"]): r for r in b.sim_daily}
        for p in b.plans:
            if p["forecast_units"] is None:
                continue
            actual = by_day_sku.get((p["day"] + 1, p["sku"]))
            if actual is None:
                continue
            rows.append({
                "scenario": b.scenario, "seed": b.seed, "strategy_code": b.strategy_code,
                "decision_day": p["day"], "target_day": p["day"] + 1, "sku": p["sku"],
                "forecast_units": p["forecast_units"], "forecast_method": p["forecast_method"],
                "actual_demand": actual["demand"],
                "abs_error": round(abs(p["forecast_units"] - actual["demand"]), 4),
            })
    return rows


def plan_detail_rows(bundles: Sequence[EpisodeBundle]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for b in bundles:
        for p in b.plans:
            rows.append({
                "scenario": b.scenario, "seed": b.seed, "strategy_code": b.strategy_code,
                **{k: (json.dumps(v, ensure_ascii=False, sort_keys=True) if k == "detail_json" else v)
                   for k, v in p.items()},
            })
    return rows


def daily_detail_rows(bundles: Sequence[EpisodeBundle]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    day_lookup = {}
    for b in bundles:
        day_lookup = {(b.episode_id, d["day"]): d for d in b.sim_days}
        for r in b.sim_daily:
            extra = day_lookup.get((b.episode_id, r["day"]), {})
            rows.append({
                "scenario": b.scenario, "seed": b.seed, "strategy_code": b.strategy_code,
                **r,
                "revenue_cents": extra.get("revenue_cents"),
                "order_cost_cents": extra.get("order_cost_cents"),
                "cash_close_cents": extra.get("cash_close_cents"),
            })
    return rows


def write_csv(path: str | Path, rows: Sequence[dict[str, Any]]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        p.write_text("", encoding="utf-8")
        return p
    with p.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    return p


def write_v2_exports(bundles: Sequence[EpisodeBundle], out_dir: str | Path) -> dict[str, str]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "episode_summary": write_csv(out / "v2_episode_summary.csv", episode_summary_rows(bundles)),
        "sku_summary": write_csv(out / "v2_sku_summary.csv", sku_summary_rows(bundles)),
        "strategy_summary": write_csv(out / "v2_strategy_summary.csv", strategy_summary_rows(bundles)),
        "forecast_errors": write_csv(out / "v2_forecast_errors.csv", forecast_detail_rows(bundles)),
        "plan_detail": write_csv(out / "v2_decision_detail.csv", plan_detail_rows(bundles)),
        "daily_detail": write_csv(out / "v2_daily_detail.csv", daily_detail_rows(bundles)),
    }
    return {k: str(v) for k, v in files.items()}


def insert_sim_experiment(conn, bundles: Sequence[EpisodeBundle], *, replace: bool = True) -> int:
    """Persist V2.1 bundles; replaces only this run_label's simulation rows."""
    if not bundles:
        return 0
    from supply.db import now_iso
    run_label = bundles[0].run_label
    with conn:
        if replace:
            for table in ("sim_daily", "sim_days", "sim_plans", "sim_snapshots"):
                conn.execute(
                    f"DELETE FROM {table} WHERE episode_id IN "
                    "(SELECT episode_id FROM sim_episodes WHERE run_label=?)",
                    (run_label,),
                )
            conn.execute("DELETE FROM sim_episodes WHERE run_label=?", (run_label,))
            conn.execute("DELETE FROM sim_runs WHERE run_label=?", (run_label,))
        conn.execute(
            "INSERT INTO sim_runs(run_label, suite, scenarios, seeds, days, description, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run_label, SUITE, json.dumps(list(SCENARIOS)), json.dumps(list(SEEDS)), DAYS,
             "V2.1 公开开发配对：3 情景 × 2 新种子 × 6 策略；合成需求，C 为离线 Mock",
             now_iso()),
        )
        for b in bundles:
            s = b.episode.summary
            rep = b.episode.agent
            conn.execute(
                "INSERT INTO sim_episodes "
                "(episode_id, run_label, suite, scenario, seed, days, strategy_code, strategy_name, prompt_version, model_id, is_real_model, "
                " net_profit_cents, revenue_cents, purchases_cents, demand_units, unmet_units, received_units, expired_units, "
                " terminal_units, terminal_cost_cents, unmet_rate, expired_rate, forecast_mae, forecast_wape, forecast_samples, "
                " gross_margin_cents, total_requests, fallback_days, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    b.episode_id, b.run_label, b.suite, b.scenario, b.seed, b.days,
                    b.strategy_code, b.strategy_name, b.prompt_version, b.model_id,
                    int(b.is_real_model), s.net_profit_cents, s.revenue_cents, s.purchases_cents,
                    s.demand_units, s.unmet_units, s.received_units, s.expired_units,
                    s.terminal_inventory_units, s.terminal_inventory_cost_cents,
                    s.unmet_rate, s.expired_rate,
                    b.forecast_mae if b.strategy_spec.has_forecast else None,
                    b.forecast_wape if b.strategy_spec.has_forecast else None,
                    b.forecast_samples if b.strategy_spec.has_forecast else 0,
                    b.gross_margin_cents, getattr(rep, "total_requests", None) if rep else None,
                    getattr(rep, "fallback_days", None) if rep else None,
                    "synthetic; C is offline Mock" if b.strategy_code == "C_mock" else "synthetic",
                ),
            )
            for d in b.sim_days:
                conn.execute(
                    "INSERT INTO sim_days(episode_id, day, weekday, is_weekend, cash_open_cents, order_cost_cents, revenue_cents, cash_close_cents) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (b.episode_id, d["day"], d.get("weekday"), d.get("is_weekend"), d.get("cash_open_cents"),
                     d.get("order_cost_cents"), d.get("revenue_cents"), d.get("cash_close_cents")),
                )
            conn.executemany(
                "INSERT INTO sim_daily(episode_id, day, sku, demand, available, sold, unmet, received, expired, closing_units, terminal_units, ordered_units) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (b.episode_id, d["day"], d["sku"], d["demand"], d["available"], d["sold"],
                     d["unmet"], d["received"], d["expired"], d["closing_units"],
                     d["terminal_units"], d["ordered_units"])
                    for d in b.sim_daily
                ],
            )
            conn.executemany(
                "INSERT INTO sim_plans(episode_id, day, sku, forecast_units, forecast_method, projected_leftover, safety_stock, "
                "reorder_point, initial_need, after_cap, final_qty, unit_cost_cents, cap_applied, budget_scaled, plan_version, detail_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (b.episode_id, p["day"], p["sku"], p["forecast_units"], p["forecast_method"],
                     p["projected_leftover"], p["safety_stock"], p["reorder_point"], p["initial_need"],
                     p["after_cap"], p["final_qty"], p["unit_cost_cents"], p["cap_applied"],
                     p["budget_scaled"], p["plan_version"], p["detail_json"])
                    for p in b.plans
                ],
            )
            conn.executemany(
                "INSERT INTO sim_snapshots(episode_id, day, snapshot_json) VALUES (?, ?, ?)",
                [(b.episode_id, day, js) for day, js in sorted(b.snapshots.items())],
            )
    return len(bundles)
