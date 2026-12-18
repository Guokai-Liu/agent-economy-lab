"""Pure ordering rules shared by the engine (validation) and the strategies
(budget fitting).  Integer arithmetic only."""

from __future__ import annotations

from typing import Mapping

from economy.config import StoreRules
from economy.models import OrderProposal


def order_cost_cents(quantities: Mapping[str, int], unit_costs: Mapping[str, int]) -> int:
    return sum(q * unit_costs[s] for s, q in quantities.items())


def apply_cap(quantities: Mapping[str, int], cap: int) -> dict[str, int]:
    return {s: min(q, cap) for s, q in quantities.items()}


def fit_to_budget(
    quantities: Mapping[str, int], unit_costs: Mapping[str, int], budget_cents: int
) -> dict[str, int]:
    """Scale an over-budget order down proportionally, rounding DOWN.

    q_i' = floor(q_i * budget / total_cost).  Since each q_i' <= q_i*budget/total,
    the scaled cost is guaranteed <= budget.  Left-over cents are deliberately
    not re-spent (that would no longer be 'proportional').
    """
    total = order_cost_cents(quantities, unit_costs)
    if total <= budget_cents:
        return dict(quantities)
    if budget_cents <= 0:
        return {s: 0 for s in quantities}
    return {s: (q * budget_cents) // total for s, q in quantities.items()}


def validate_order(
    proposal: OrderProposal,
    *,
    day: int,
    horizon_days: int,
    cash_cents: int,
    already_ordered: bool,
    rules: StoreRules,
) -> list[str]:
    """Return machine-readable rejection reasons (empty list = valid)."""
    if day >= horizon_days:
        return ["final_day_no_orders"]
    if already_ordered:
        return ["duplicate_order"]

    reasons: list[str] = []
    if proposal.target_day != day + 1:
        reasons.append("wrong_target_day")

    known = set(rules.sku_ids)
    cost = 0
    cost_valid = True
    for sku, qty in proposal.quantities.items():
        if sku not in known:
            reasons.append(f"unknown_sku:{sku}")
            cost_valid = False
            continue
        if qty < 0:
            reasons.append(f"negative_quantity:{sku}")
            cost_valid = False
            continue
        if qty > rules.max_units_per_sku_per_order:
            reasons.append(f"exceeds_max_units:{sku}")
        cost += qty * rules.spec(sku).unit_cost_cents
    if cost_valid and cost > cash_cents:
        reasons.append("insufficient_cash")
    return reasons
