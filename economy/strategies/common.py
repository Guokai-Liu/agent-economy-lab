"""Shared A/B planning logic (pure functions of the snapshot).

    baseline_i   = mean units sold over the last <=7 sales days (no weekend fix, D-02);
                   no history -> public prior (20/15/25)
    expected_i(d)= ceil(baseline_i * m_i(d))        today's expected sales
    leftover_i   = stock after simulating FIFO sales of expected_i(d) and scrapping
                   whatever expires tonight
    target_i     = baseline_i * m_i(d+1)            tomorrow's target
    need_i       = max(0, ceil(target_i - leftover_i))
    order_i      = min(need_i, 80), then scaled down proportionally (floor) to cash

A uses m == 1.  B uses the product of empirical factors of announced effects that
are active on that date (D-03) - for BOTH today's expected sales and tomorrow's
target.
"""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Callable, Iterable

from pydantic import BaseModel, ConfigDict

from economy.models import InventoryBatch, ObservationSnapshot, OrderProposal
from economy.ordering import apply_cap, fit_to_budget, order_cost_cents

ONE = Fraction(1)
MultiplierFn = Callable[[int, str], Fraction]  # (day, sku) -> multiplier


class StrategyParams(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    window_days: int = 7
    # Public prior used when there is no sales history yet (planning doc: "无历史用基础值").
    prior_daily_demand: dict[str, int] = {"onigiri": 20, "bread": 15, "water": 25}


DEFAULT_PARAMS = StrategyParams()


def fmt(x: Fraction | int) -> str:
    """Display only (never used in logic)."""
    f = Fraction(x)
    return str(f.numerator) if f.denominator == 1 else f"{float(f):.4f}"


def history_baseline(snapshot: ObservationSnapshot, sku: str, params: StrategyParams) -> Fraction:
    recent = sorted(snapshot.sales_history, key=lambda h: h.day)[-params.window_days :]
    if not recent:
        return Fraction(params.prior_daily_demand[sku])
    return Fraction(sum(h.units_sold.get(sku, 0) for h in recent), len(recent))


def project_leftover(batches: Iterable[InventoryBatch], expected_sales: int, day: int) -> int:
    """FIFO-sell ``expected_sales`` (earliest expiry first), scrap what expires
    tonight, return the units still sellable tomorrow."""
    remaining = expected_sales
    left = 0
    for b in sorted(batches, key=lambda b: (b.expiry_day, b.received_day)):
        take = min(b.units, remaining)
        remaining -= take
        if b.expiry_day > day:
            left += b.units - take
    return left


def plan_order(
    snapshot: ObservationSnapshot,
    *,
    strategy_name: str,
    params: StrategyParams = DEFAULT_PARAMS,
    multiplier_fn: MultiplierFn | None = None,
    cited_ids: tuple[str, ...] = (),
    effects_trace: list[dict] | None = None,
    retracted_ids: tuple[str, ...] = (),
) -> OrderProposal:
    mult = multiplier_fn or (lambda day, sku: ONE)
    day = snapshot.day
    target_day = day + 1
    skus = [s.sku for s in snapshot.catalog]
    names = {s.sku: s.name_zh for s in snapshot.catalog}
    unit_costs = {s.sku: s.unit_cost_cents for s in snapshot.catalog}

    per_sku: dict[str, dict] = {}
    need: dict[str, int] = {}
    for sku in skus:
        base = history_baseline(snapshot, sku, params)
        m_today = mult(day, sku)
        m_target = mult(target_day, sku)
        expected_today = math.ceil(base * m_today)
        batches = [b for b in snapshot.inventory if b.sku == sku]
        leftover = project_leftover(batches, expected_today, day)
        target = base * m_target
        raw = max(0, math.ceil(target - leftover))
        need[sku] = raw
        per_sku[sku] = {
            "baseline": fmt(base),
            "today_multiplier": fmt(m_today),
            "expected_sales_today": expected_today,
            "stock_now": sum(b.units for b in batches),
            "projected_leftover": leftover,
            "target_multiplier": fmt(m_target),
            "target_units": fmt(target),
            "need": raw,
        }

    capped = apply_cap(need, snapshot.max_units_per_sku_per_order)
    fitted = fit_to_budget(capped, unit_costs, snapshot.cash_cents)
    cost_before = order_cost_cents(capped, unit_costs)
    cost_after = order_cost_cents(fitted, unit_costs)
    for sku in skus:
        per_sku[sku]["after_cap"] = capped[sku]
        per_sku[sku]["final"] = fitted[sku]

    trace = {
        "strategy": strategy_name,
        "day": day,
        "target_day": target_day,
        "cash_cents": snapshot.cash_cents,
        "visible_announcement_ids": [a.id for a in snapshot.announcements],
        "active_effects": effects_trace or [],
        "retracted_announcement_ids": list(retracted_ids),
        "per_sku": per_sku,
        "budget": {
            "cost_before_scaling_cents": cost_before,
            "cost_after_scaling_cents": cost_after,
            "scaled_down": fitted != capped,
            "capped_skus": [s for s in skus if capped[s] < need[s]],
        },
    }

    parts = []
    for sku in skus:
        p = per_sku[sku]
        piece = (
            f"{names[sku]}:目标{p['target_units']}(基线{p['baseline']}×{p['target_multiplier']})"
            f"-余货{p['projected_leftover']}(今日预计售{p['expected_sales_today']},库存{p['stock_now']})"
            f"→订{p['final']}"
        )
        if p["after_cap"] < p["need"]:
            piece += f"[触80上限,原需{p['need']}]"
        if p["final"] < p["after_cap"]:
            piece += f"[超预算缩至{p['final']}]"
        parts.append(piece)
    rationale = f"{strategy_name}@第{day}天→第{target_day}天: " + "; ".join(parts)
    if cited_ids:
        rationale += f"; 引用公告 {','.join(cited_ids)}"

    return OrderProposal(
        target_day=target_day,
        quantities=fitted,
        cited_announcement_ids=cited_ids,
        rationale=rationale,
        trace=trace,
    )
