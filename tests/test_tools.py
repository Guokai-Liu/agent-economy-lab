"""M2 - the two read-only tools (forecast_sales, quote_order)."""

from __future__ import annotations

import json

from economy.engine import StoreEngine
from economy.models import OrderProposal
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.strategies import make_strategy
from economy.strategies.empirical import EMPIRICAL_MULTIPLIERS
from economy.tools import TOOL_DEFINITIONS, TOOL_NAMES, ToolBox, forecast_sales, quote_order
from economy.world import World
from tests.helpers import day1_snapshot, order


def _b_decisions(seed=42):
    ep = run_episode(build_scenario("demo", seed, 30), make_strategy("B"))
    return {d.day: d for d in ep.decisions}


# ------------------------------------------------------------------ forecast_sales
def test_forecast_reports_history_sold_out_stock_and_hints_on_demo_day_8():
    dec = _b_decisions()[8]
    snap, out = dec.snapshot, forecast_sales(dec.snapshot)

    assert (out["day"], out["target_day"], out["cash_cents"]) == (8, 9, snap.cash_cents)
    for spec in snap.catalog:
        row = out["per_sku"][spec.sku]
        sold = [h.units_sold[spec.sku] for h in snap.sales_history[-7:]]
        assert row["recent_units_sold"] == sold and len(sold) == 7
        assert row["avg_units_sold_last7"] == round(sum(sold) / 7, 4)
        assert row["recent_sold_out"] == [h.sold_out[spec.sku] for h in snap.sales_history[-7:]]
        assert row["sold_out_days_last7"] == sum(row["recent_sold_out"])
        batches = [b for b in snap.inventory if b.sku == spec.sku]
        assert row["stock_total"] == sum(b.units for b in batches)
        assert row["stock_batches"] == [
            {"units": b.units, "received_day": b.received_day, "expiry_day": b.expiry_day} for b in batches
        ]


def test_forecast_hints_follow_strategy_b_rules_and_the_frozen_table():
    d = _b_decisions()
    h8 = forecast_sales(d[8].snapshot)["announcement_hints"]
    kinds = {e["announcement_id"]: (e["kind"], e["days"]) for e in h8["effects"]}
    assert kinds == {"N001": ("sports_meet", [10]), "N002": ("canteen_closure", [9, 10])}
    assert h8["multipliers"]["today"] == {"onigiri": 1.0, "bread": 1.0, "water": 1.0}
    assert h8["multipliers"]["target_day"] == {"onigiri": 1.3, "bread": 1.3, "water": 1.0}
    assert h8["frozen_empirical_table"] == {
        k: {s: float(m) for s, m in row.items()} for k, row in EMPIRICAL_MULTIPLIERS.items()
    }

    h9 = forecast_sales(d[9].snapshot)["announcement_hints"]  # the meet was retracted, the closure stays
    assert h9["retracted_announcement_ids"] == ["N001"]
    assert [e["announcement_id"] for e in h9["effects"]] == ["N002"]
    assert h9["multipliers"]["target_day"] == {"onigiri": 1.3, "bread": 1.3, "water": 1.0}
    assert [e["active_today"] for e in h9["effects"]] == [True]

    # without the retraction the overlap would multiply: 1.3 x 1.1 = 1.43 (D-03)
    snap = d[9].snapshot
    no_retraction = snap.model_copy(update={"announcements": tuple(a for a in snap.announcements if a.id != "N003")})
    assert forecast_sales(no_retraction)["announcement_hints"]["multipliers"]["target_day"]["onigiri"] == 1.43


def test_forecast_reference_order_is_exactly_strategy_b():
    for day, dec in _b_decisions().items():
        ref = forecast_sales(dec.snapshot)["reference_order"]
        assert ref["quantities"] == dec.proposal.quantities, day
        assert tuple(ref["cited_announcement_ids"]) == dec.proposal.cited_announcement_ids


def test_forecast_on_day_one_has_no_history_and_uses_the_public_prior():
    out = forecast_sales(day1_snapshot())
    row = out["per_sku"]["onigiri"]
    assert row["history_days_used"] == 0 and row["avg_units_sold_last7"] is None
    assert row["recent_units_sold"] == [] and row["sold_out_yesterday"] is None
    assert row["baseline_used_by_rules"] == 20.0
    assert out["announcement_hints"]["effects"] == []


def test_forecast_is_json_serialisable_and_deterministic():
    snap = _b_decisions()[10].snapshot
    a, b = forecast_sales(snap), forecast_sales(snap)
    assert a == b
    assert json.loads(json.dumps(a, ensure_ascii=False)) == a


# --------------------------------------------------------------------- quote_order
def test_quote_valid_order_costs_and_cash_after():
    out = quote_order(day1_snapshot(), 2, {"onigiri": 10, "bread": 10, "water": 10})
    assert out["valid"] is True and out["reasons"] == []
    assert out["total_cost_cents"] == 8_000 and out["total_cost_yuan"] == "80.00"
    assert out["cash_before_cents"] == 85_500 and out["cash_after_cents"] == 77_500
    assert out["cash_after_yuan"] == "775.00"
    assert out["read_only"] is True


def test_quote_reports_every_violation_at_once():
    out = quote_order(day1_snapshot(), 2, {"onigiri": 500, "bread": 0, "water": 0})
    assert out["valid"] is False
    assert out["reasons"] == ["exceeds_max_units:onigiri", "insufficient_cash"]
    assert out["total_cost_cents"] == 150_000 and out["cash_after_cents"] == 85_500 - 150_000
    assert out["cash_after_yuan"].startswith("-")

    wrong = quote_order(day1_snapshot(), 5, {"onigiri": -1, "beer": 3})
    assert wrong["reasons"] == ["wrong_target_day", "negative_quantity:onigiri", "unknown_sku:beer"]


def test_quote_matches_the_engine_validator_exactly():
    cases = [{"onigiri": 81}, {"bread": 999, "water": 500}, {"water": 80, "bread": 80, "onigiri": 80}, {}]
    for qty in cases:
        eng = StoreEngine(World.fixed({}, horizon_days=4))
        eng.begin_day()
        quote = quote_order(eng.snapshot(), 2, qty)
        res = eng.submit_order(OrderProposal(target_day=2, quantities=qty))
        assert res.accepted == quote["valid"]
        assert list(res.reasons) == quote["reasons"]
        if res.accepted:
            assert res.total_cost_cents == quote["total_cost_cents"]


def test_quote_previews_tomorrows_stock():
    out = quote_order(day1_snapshot(), 2, {"onigiri": 7, "bread": 3, "water": 1})["tomorrow_stock_preview"]
    # day 1: onigiri expires tonight (expiry_day 1), bread survives one night, water survives
    assert out["onigiri"] == {"surviving_tonight_if_no_sales": 0, "incoming_tomorrow": 7, "max_available_tomorrow": 7}
    assert out["bread"] == {"surviving_tonight_if_no_sales": 15, "incoming_tomorrow": 3, "max_available_tomorrow": 18}
    assert out["water"] == {"surviving_tonight_if_no_sales": 25, "incoming_tomorrow": 1, "max_available_tomorrow": 26}


# ------------------------------------------------------------------ read-only proof
def test_tools_never_mutate_the_snapshot_and_are_pure():
    snap = _b_decisions()[9].snapshot
    before = snap.model_dump_json()
    box = ToolBox(snap)
    first = (box.call("forecast_sales", {}), box.call("quote_order", {"target_day": 10, "quantities": {"water": 500}}))
    second = (box.call("forecast_sales", {}), box.call("quote_order", {"target_day": 10, "quantities": {"water": 500}}))
    assert first == second
    assert snap.model_dump_json() == before


def test_tools_cannot_reach_ledger_or_inventory_of_a_running_engine():
    world = build_scenario("demo", 42, 30)
    eng = StoreEngine(world)
    eng.begin_day()
    eng.end_day()
    eng.begin_day()
    snap = eng.snapshot()
    state = (eng.cash_cents, eng.ledger, eng.inventory_batches(), eng.day)
    box = ToolBox(snap)
    for _ in range(3):
        box.call("forecast_sales", {})
        box.call("quote_order", {"target_day": 3, "quantities": {"onigiri": 80, "bread": 80, "water": 80}})
    assert (eng.cash_cents, eng.ledger, eng.inventory_batches(), eng.day) == state
    assert eng.submit_order(order(2, onigiri=1)).accepted  # the day's single order slot is still free


# ------------------------------------------------------------ dispatcher + schemas
def test_toolbox_rejects_bad_arguments_and_unknown_tools_without_raising():
    box = ToolBox(day1_snapshot())
    assert box.call("quote_order", {"target_day": 2, "quantities": {"water": 1.5}})["error"] == "invalid_arguments"
    assert box.call("quote_order", {"target_day": "2", "quantities": {}})["error"] == "invalid_arguments"
    assert box.call("quote_order", {"target_day": True, "quantities": {}})["error"] == "invalid_arguments"
    assert box.call("quote_order", {"target_day": 2})["error"] == "invalid_arguments"
    assert box.call("quote_order", "oops")["error"] == "invalid_arguments"
    assert box.call("place_order", {})["error"] == "unknown_tool"
    assert box.call("delete_ledger", {"day": 1})["error"] == "unknown_tool"


def test_tool_definitions_are_exactly_the_two_read_only_tools():
    names = [t["function"]["name"] for t in TOOL_DEFINITIONS]
    assert names == list(TOOL_NAMES) == ["forecast_sales", "quote_order"]
    assert json.loads(json.dumps(TOOL_DEFINITIONS)) == json.loads(json.dumps(list(TOOL_DEFINITIONS)))
    quote = TOOL_DEFINITIONS[1]["function"]["parameters"]
    assert quote["required"] == ["target_day", "quantities"]
