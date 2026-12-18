"""Tool ``forecast_sales`` (read-only).

Inputs: today's ObservationSnapshot only.  It reuses strategy B's public rules
(announcement parser + frozen empirical multiplier table) to produce hints and a
*reference order*; it never sees demand, true multipliers or true event days.
``include_reference=False`` (c-v2-no-ref) omits that reference order and returns
only public forecast/projection fields.
"""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Any

from economy.models import ObservationSnapshot
from economy.ordering import order_cost_cents
from economy.strategies.b_announcement import AnnouncementRuleStrategy
from economy.strategies.common import DEFAULT_PARAMS, history_baseline, project_leftover
from economy.strategies.empirical import EMPIRICAL_MULTIPLIERS
from economy.strategies.parser import multiplier, resolve_effects

RECENT_DAYS = 7


def _f(x: Fraction | int) -> float:
    return round(float(Fraction(x)), 4)


def forecast_sales(snapshot: ObservationSnapshot, include_reference: bool = True) -> dict[str, Any]:
    """Public sales forecast for the current snapshot.

    ``include_reference=False`` (the c-v2-no-ref tool profile) omits the
    strategy-B reference order entirely.  Instead, each SKU gets the public
    pieces of that calculation: today's expected sales and the projected
    leftover after those sales and tonight's expiry.  No recommendation is
    computed or returned in that mode.
    """
    day, target = snapshot.day, snapshot.day + 1
    recent = sorted(snapshot.sales_history, key=lambda h: h.day)[-RECENT_DAYS:]
    resolved = resolve_effects(snapshot.announcements)
    unit_costs = {s.sku: s.unit_cost_cents for s in snapshot.catalog}

    per_sku: dict[str, Any] = {}
    for spec in snapshot.catalog:
        sku = spec.sku
        units = [h.units_sold.get(sku, 0) for h in recent]
        sold_out = [bool(h.sold_out.get(sku, False)) for h in recent]
        batches = [
            {"units": b.units, "received_day": b.received_day, "expiry_day": b.expiry_day}
            for b in snapshot.inventory
            if b.sku == sku
        ]
        per_sku[sku] = {
            "name_zh": spec.name_zh,
            "history_days_used": len(recent),
            "avg_units_sold_last7": _f(Fraction(sum(units), len(units))) if units else None,
            "baseline_used_by_rules": _f(history_baseline(snapshot, sku, DEFAULT_PARAMS)),
            "recent_days": [h.day for h in recent],
            "recent_units_sold": units,
            "recent_sold_out": sold_out,
            "sold_out_days_last7": sum(sold_out),
            "sold_out_yesterday": sold_out[-1] if sold_out else None,
            "stock_batches": batches,
            "stock_total": sum(b["units"] for b in batches),
        }
        if not include_reference:
            expected_today = math.ceil(history_baseline(snapshot, sku, DEFAULT_PARAMS)
                                       * multiplier(resolved.effects, day, sku))
            per_sku[sku]["expected_sales_today"] = expected_today
            per_sku[sku]["projected_leftover_after_today_sales"] = project_leftover(
                [b for b in snapshot.inventory if b.sku == sku], expected_today, day
            )

    effects = [
        {
            "announcement_id": e.announcement_id,
            "kind": e.kind,
            "days": sorted(e.days),
            "active_today": day in e.days,
            "active_target_day": target in e.days,
        }
        for e in resolved.effects
    ]
    skus = [s.sku for s in snapshot.catalog]
    hints = {
        "effects": effects,
        "retracted_announcement_ids": list(resolved.retracted_ids),
        "multipliers": {
            "today": {s: _f(multiplier(resolved.effects, day, s)) for s in skus},
            "target_day": {s: _f(multiplier(resolved.effects, target, s)) for s in skus},
        },
        "frozen_empirical_table": {
            kind: {s: _f(m) for s, m in row.items()} for kind, row in EMPIRICAL_MULTIPLIERS.items()
        },
        "note": "multiple effects on the same SKU and day MULTIPLY; a retracted announcement's effect is removed",
    }

    result: dict[str, Any] = {
        "day": day,
        "target_day": target,
        "cash_cents": snapshot.cash_cents,
        "per_sku": per_sku,
        "announcement_hints": hints,
    }
    if include_reference:
        reference = AnnouncementRuleStrategy().decide(snapshot)  # B rules on the same snapshot
        ref_trace = reference.trace["per_sku"]
        result["reference_order"] = {
            "method": "strategy_B_rules",
            "quantities": dict(reference.quantities),
            "cited_announcement_ids": list(reference.cited_announcement_ids),
            "cost_cents": order_cost_cents(reference.quantities, unit_costs),
            "per_sku": {
                s: {
                    "target_units": ref_trace[s]["target_units"],
                    "expected_sales_today": ref_trace[s]["expected_sales_today"],
                    "projected_leftover": ref_trace[s]["projected_leftover"],
                    "final": ref_trace[s]["final"],
                }
                for s in skus
            },
        }
    result["caveat"] = "units_sold is censored by stock: on sold_out days true demand may be higher"
    return result
