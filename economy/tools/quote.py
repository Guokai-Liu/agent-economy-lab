"""Tool ``quote_order`` (read-only dry run).

Runs the SAME ``validate_order`` the engine uses, but against the snapshot only:
it cannot touch a ledger or inventory because it never receives one.
"""

from __future__ import annotations

from typing import Any, Mapping

from economy.config import StoreRules
from economy.models import ObservationSnapshot, OrderProposal
from economy.money import fmt_yuan
from economy.ordering import validate_order
from economy.tools.forecast import forecast_sales

PREVIEW_MODES = ("upper_bound", "projected")
PREVIEW_NOTE_UPPER_BOUND = (
    "upper bound: today's sales are not deducted (unknown yet); expiring batches are removed"
)
PREVIEW_NOTE_PROJECTED = "已按公开规则扣除今日预计销量与今晚到期品，实际销量揭晓前仍为估算"


def _yuan(cents: int) -> str:
    return fmt_yuan(cents).replace("¥", "")


def quote_order(
    snapshot: ObservationSnapshot,
    target_day: int,
    quantities: Mapping[str, int],
    preview_mode: str = "upper_bound",
) -> dict[str, Any]:
    """Dry-run an order, optionally with a sales-projected tomorrow-stock preview.

    ``upper_bound`` (the default, kept byte-identical for c-v1) is the raw
    no-sales upper bound.  ``projected`` uses ``forecast_sales``'s public
    per-SKU expected-sales/projected-leftover fields and deducts today's
    expected sales + batches expiring tonight.  It only reads the snapshot.
    """
    if preview_mode not in PREVIEW_MODES:
        raise ValueError(f"unknown preview_mode '{preview_mode}'; available: {', '.join(PREVIEW_MODES)}")
    rules = StoreRules(
        catalog=snapshot.catalog,
        max_units_per_sku_per_order=snapshot.max_units_per_sku_per_order,
    )
    proposal = OrderProposal(target_day=target_day, quantities=dict(quantities))
    # The strategy is only consulted on days that have an order window, so the
    # horizon sentinel day+1 can never trigger "final_day_no_orders" here.
    reasons = validate_order(
        proposal,
        day=snapshot.day,
        horizon_days=snapshot.day + 1,
        cash_cents=snapshot.cash_cents,
        already_ordered=False,
        rules=rules,
    )
    known = {s.sku: s for s in snapshot.catalog}
    cost = sum(q * known[s].unit_cost_cents for s, q in proposal.quantities.items() if s in known and q >= 0)
    cash_after = snapshot.cash_cents - cost

    projected_by_sku: dict[str, int] = {}
    if preview_mode == "projected":
        # Use the public projection fields only: no reference order is needed to
        # dry-run a quote.  Expected sales come from visible history + resolved
        # announcements, then stock is FIFO-sold before tonight's expiry.
        public_rows = forecast_sales(snapshot, include_reference=False)["per_sku"]
        projected_by_sku = {
            sku: int(row["projected_leftover_after_today_sales"]) for sku, row in public_rows.items()
        }

    preview: dict[str, Any] = {}
    for spec in snapshot.catalog:
        incoming = proposal.quantities.get(spec.sku, 0)
        incoming = incoming if incoming > 0 else 0
        if preview_mode == "projected":
            projected_leftover = projected_by_sku.get(spec.sku, 0)
            preview[spec.sku] = {
                "projected_leftover_after_today_sales": projected_leftover,
                "incoming_tomorrow": incoming,
                "projected_available_tomorrow": projected_leftover + incoming,
            }
        else:
            surviving = sum(b.units for b in snapshot.inventory if b.sku == spec.sku and b.expiry_day > snapshot.day)
            preview[spec.sku] = {
                "surviving_tonight_if_no_sales": surviving,
                "incoming_tomorrow": incoming,
                "max_available_tomorrow": surviving + incoming,
            }
    return {
        "read_only": True,
        "valid": not reasons,
        "reasons": reasons,
        "target_day": target_day,
        "quantities": {s: proposal.quantities[s] for s in sorted(proposal.quantities)},
        "total_cost_cents": cost,
        "total_cost_yuan": _yuan(cost),
        "cash_before_cents": snapshot.cash_cents,
        "cash_after_cents": cash_after,
        "cash_after_yuan": _yuan(cash_after) if cash_after >= 0 else "-" + _yuan(-cash_after),
        "tomorrow_stock_preview": preview,
        "preview_note": PREVIEW_NOTE_PROJECTED if preview_mode == "projected" else PREVIEW_NOTE_UPPER_BOUND,
    }
