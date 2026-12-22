"""Fixed public V2.1 replenishment policies (all deterministic, offline).

All parameters below are fixed *before* looking at V2 results.  They use only
the current ObservationSnapshot: visible sales history, visible inventory,
public calendar and already-published announcements.

Policies
--------
fixed   order the public prior 20/15/25 every day (no demand forecast).
SES     exponential smoothing, alpha=0.30, no safety buffer.
SES+SS  the same SES forecast + safety stock derived from recent sold-unit
        dispersion; target/ROP = ceil(level) + safety_stock.

A, B and the existing C Mock are reused untouched from ``economy``.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass

from economy.models import ObservationSnapshot, OrderProposal
from economy.ordering import apply_cap, fit_to_budget
from economy.strategies.common import DEFAULT_PARAMS, project_leftover


PLAN_VERSION = "v2.1-policy-1"
SES_ALPHA = 0.30
SAFETY_Z = 0.50
SAFETY_RECENT_DAYS = 7
SAFETY_BREAD_CAP_RATIO = 0.25
FIXED_QUANTITIES = {"onigiri": 20, "bread": 15, "water": 25}  # public prior


@dataclass(frozen=True)
class StrategySpec:
    code: str
    label: str
    has_forecast: bool
    forecast_method: str | None
    description: str


STRATEGY_SPECS: tuple[StrategySpec, ...] = (
    StrategySpec("fixed", "固定量补货（公开先验）", False, None,
                 "每天固定 20/15/25，无需求预测；仍受 80 件上限与现金约束。"),
    StrategySpec("A", "A 历史 7 日均", True, "A：近7日平均销量",
                 "原策略 A：近7日移动平均，不做公告调整。"),
    StrategySpec("B", "B 公告调整", True, "B：近7日平均×公告倍率",
                 "原策略 B：在 A 的基础上乘公开经验公告倍率。"),
    StrategySpec("ses", "SES 指数平滑（无缓冲）", True, "SES α=0.30，无缓冲",
                 "简单指数平滑，α=0.30；无安全库存，补货到 forecast 目标。"),
    StrategySpec("ses_ss", "SES + 安全库存", True, "SES α=0.30 + 安全库存",
                 "与 SES 同一预测；按近7日销量波动设置缓冲并触发补至再订货点。"),
    StrategySpec("C_mock", "C Mock（c-v2）", False, None,
                 "原 C 的离线 valid Mock 工具调用链，prompt=c-v2；不是真实模型成绩。"),
)
SPEC_BY_CODE = {s.code: s for s in STRATEGY_SPECS}
STRATEGY_CODES = tuple(s.code for s in STRATEGY_SPECS)


class FixedOrderStrategy:
    """Fixed 20/15/25 every ordering day, then apply public cap/cash rules."""

    name = "fixed"

    def decide(self, snapshot: ObservationSnapshot) -> OrderProposal:
        day = snapshot.day
        skus = [s.sku for s in snapshot.catalog]
        spec_cost = {s.sku: s.unit_cost_cents for s in snapshot.catalog}
        initial = {s: FIXED_QUANTITIES.get(s, 0) for s in skus}
        after_cap = apply_cap(initial, snapshot.max_units_per_sku_per_order)
        final = fit_to_budget(after_cap, spec_cost, snapshot.cash_cents)
        per_sku = {}
        for sku in skus:
            per_sku[sku] = {
                "forecast_units": None,
                "forecast_method": None,
                "expected_sales_today": None,
                "stock_now": sum(b.units for b in snapshot.inventory if b.sku == sku),
                "projected_leftover": None,
                "safety_stock": None,
                "reorder_point": None,
                "initial_need": initial[sku],
                "need": initial[sku],
                "target_units": initial[sku],
                "after_cap": after_cap[sku],
                "final": final[sku],
                "unit_cost_cents": spec_cost[sku],
                "cap_applied": initial[sku] > after_cap[sku],
                "budget_scaled": final[sku] < after_cap[sku],
            }
        trace = {
            "strategy": "fixed", "day": day, "target_day": day + 1,
            "cash_cents": snapshot.cash_cents, "plan_version": PLAN_VERSION,
            "per_sku": per_sku,
        }
        parts = [f"{sku} {initial[sku]}→{final[sku]}" for sku in skus]
        return OrderProposal(
            target_day=day + 1,
            quantities=final,
            rationale=f"fixed@第{day}天→第{day + 1}天: " + "; ".join(parts),
            trace=trace,
        )


def ses_level(snapshot: ObservationSnapshot, sku: str) -> float:
    """SES level after observing yesterday; cold start = public prior."""
    level = float(DEFAULT_PARAMS.prior_daily_demand.get(sku, 0))
    for observed in sorted(snapshot.sales_history, key=lambda h: h.day):
        level = SES_ALPHA * observed.units_sold.get(sku, 0) + (1.0 - SES_ALPHA) * level
    return level


def safety_stock_units(snapshot: ObservationSnapshot, sku: str, level: float) -> int:
    """Simple transparent buffer: 0.5 × population std of last <=7 units sold.

    One-day shelf life gets zero buffer: an extra onigiri expires tonight and
    its spoilage cost (¥3) exceeds its unit margin (¥2).  Two-day bread is
    capped at 25% of forecast.  No observed variance => no buffer.
    """
    recent = sorted(snapshot.sales_history, key=lambda h: h.day)[-SAFETY_RECENT_DAYS:]
    values = [h.units_sold.get(sku, 0) for h in recent]
    if len(values) < 2:
        return 0
    raw = math.ceil(SAFETY_Z * statistics.pstdev(values))
    spec = next(s for s in snapshot.catalog if s.sku == sku)
    if spec.shelf_life_days <= 1:
        return 0
    if spec.shelf_life_days <= 2:
        raw = min(raw, math.ceil(SAFETY_BREAD_CAP_RATIO * max(0.0, level)))
    return max(0, raw)


class SESPolicyStrategy:
    """Same SES forecast with optionally a reorder-point safety buffer."""

    def __init__(self, *, use_safety_stock: bool = False):
        self.use_safety_stock = use_safety_stock
        self.name = "ses_ss" if use_safety_stock else "ses"

    def decide(self, snapshot: ObservationSnapshot) -> OrderProposal:
        day = snapshot.day
        skus = [s.sku for s in snapshot.catalog]
        costs = {s.sku: s.unit_cost_cents for s in snapshot.catalog}
        specs = {s.sku: s for s in snapshot.catalog}
        need: dict[str, int] = {}
        per_sku: dict[str, dict] = {}
        levels: dict[str, float] = {}
        for sku in skus:
            level = ses_level(snapshot, sku)
            levels[sku] = level
            expected_today = math.ceil(level)
            batches = [b for b in snapshot.inventory if b.sku == sku]
            leftover = project_leftover(batches, expected_today, day)
            safety = safety_stock_units(snapshot, sku, level) if self.use_safety_stock else 0
            reorder_point = math.ceil(level) + safety
            raw_need = max(0, reorder_point - leftover)
            need[sku] = raw_need
            per_sku[sku] = {
                "forecast_units": round(level, 6),
                "forecast_method": "SES α=0.30" + (" + 安全库存" if self.use_safety_stock else ""),
                "expected_sales_today": expected_today,
                "stock_now": sum(b.units for b in batches),
                "projected_leftover": leftover,
                "safety_stock": safety,
                "reorder_point": reorder_point,
                "initial_need": raw_need,
                "need": raw_need,
                "target_units": reorder_point,
                "unit_cost_cents": costs[sku],
                "shelf_life_days": specs[sku].shelf_life_days,
            }
        capped = apply_cap(need, snapshot.max_units_per_sku_per_order)
        fitted = fit_to_budget(capped, costs, snapshot.cash_cents)
        for sku in skus:
            p = per_sku[sku]
            p["after_cap"] = capped[sku]
            p["final"] = fitted[sku]
            p["cap_applied"] = capped[sku] < need[sku]
            p["budget_scaled"] = fitted[sku] < capped[sku]
        trace = {
            "strategy": self.name, "day": day, "target_day": day + 1,
            "cash_cents": snapshot.cash_cents, "plan_version": PLAN_VERSION,
            "per_sku": per_sku,
        }
        parts = []
        for sku in skus:
            p = per_sku[sku]
            parts.append(
                f"{sku}:预测{p['forecast_units']} 缓冲{p['safety_stock']} 结转{p['projected_leftover']} "
                f"初需{p['initial_need']}→上限{p['after_cap']}→最终{p['final']}"
            )
        return OrderProposal(
            target_day=day + 1,
            quantities=fitted,
            rationale=f"{self.name}@第{day}天→第{day + 1}天: " + "; ".join(parts),
            trace=trace,
        )
