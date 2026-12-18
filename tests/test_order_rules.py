"""Test 3 - order rules: cap 80, proportional round-down, duplicates, budget,
non-negativity and conservation."""

from __future__ import annotations

import random

from economy.config import SKU_IDS, StoreRules
from economy.engine import StoreEngine
from economy.models import (
    DailySales,
    ObservationSnapshot,
    OrderProposal,
)
from economy.config import DEFAULT_CATALOG
from economy.ordering import fit_to_budget, order_cost_cents
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.strategies import make_strategy
from economy.world import World
from tests.helpers import order

COSTS = {"onigiri": 300, "bread": 400, "water": 100}


# ----------------------------------------------------------------- engine rules
def _engine(horizon=4, rules=None):
    eng = StoreEngine(World.fixed({}, horizon_days=horizon), rules)
    eng.begin_day()
    return eng


def test_per_sku_cap_80_is_enforced():
    eng = _engine()
    bad = eng.submit_order(order(1, water=81))
    assert not bad.accepted and bad.reasons == ("exceeds_max_units:water",)
    assert eng.cash_cents == 85_500  # nothing was charged
    ok = eng.submit_order(order(1, onigiri=80, bread=80, water=80))
    assert ok.accepted and ok.total_cost_cents == 80 * (300 + 400 + 100)
    assert eng.cash_cents == 85_500 - 64_000


def test_duplicate_order_same_day_is_rejected_and_not_charged_twice():
    eng = _engine()
    first = eng.submit_order(order(1, onigiri=10))
    second = eng.submit_order(order(1, bread=10))
    assert first.accepted
    assert not second.accepted and second.reasons == ("duplicate_order",)
    assert eng.cash_cents == 85_500 - 3_000
    purchases_today = [e for e in eng.ledger if e.day == 1 and e.kind == "purchase"]
    assert len(purchases_today) == 1  # the second order never touched the ledger


def test_rejects_unknown_negative_wrong_day_and_final_day_orders():
    eng = _engine(horizon=2)
    assert eng.submit_order(OrderProposal(target_day=2, quantities={"beer": 1})).reasons == ("unknown_sku:beer",)
    assert eng.submit_order(OrderProposal(target_day=2, quantities={"water": -1})).reasons == ("negative_quantity:water",)
    assert eng.submit_order(OrderProposal(target_day=5, quantities={"water": 1})).reasons == ("wrong_target_day",)
    assert eng.cash_cents == 85_500
    eng.end_day()
    eng.begin_day()  # day 2 == horizon: final day
    assert eng.submit_order(order(2, water=1)).reasons == ("final_day_no_orders",)


def test_engine_never_allows_overdraft():
    poor = StoreRules(initial_cash_cents=15_000)  # 150 yuan: 5 yuan left after the day-0 order
    eng = _engine(rules=poor)
    assert eng.cash_cents == 500
    res = eng.submit_order(order(1, onigiri=80))
    assert not res.accepted and res.reasons == ("insufficient_cash",)
    assert eng.cash_cents == 500
    assert eng.submit_order(order(1, water=5)).accepted  # exactly 500 cents
    assert eng.cash_cents == 0


def test_cap_and_budget_violations_are_both_reported_together():
    poor = StoreRules(initial_cash_cents=15_000)  # 500 cents left after day-0 order
    eng = _engine(rules=poor)
    res = eng.submit_order(order(1, onigiri=81))
    assert not res.accepted
    assert res.reasons == ("exceeds_max_units:onigiri", "insufficient_cash")
    assert eng.cash_cents == 500


def test_proposals_with_float_quantities_are_not_accepted_by_the_model():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        OrderProposal(target_day=2, quantities={"water": 1.5})


# -------------------------------------------------------- budget scaling (pure)
def test_fit_to_budget_rounds_down_proportionally():
    desired = {"onigiri": 80, "bread": 80, "water": 80}  # 64_000 cents
    out = fit_to_budget(desired, COSTS, 10_000)
    assert out == {"onigiri": 12, "bread": 12, "water": 12}  # floor(80*10000/64000)=floor(12.5)
    assert order_cost_cents(out, COSTS) == 9_600 <= 10_000

    out2 = fit_to_budget({"onigiri": 10, "bread": 3, "water": 7}, COSTS, 2_000)
    assert out2 == {"onigiri": 4, "bread": 1, "water": 2}
    assert order_cost_cents(out2, COSTS) == 1_800


def test_fit_to_budget_leaves_affordable_orders_untouched_and_handles_zero():
    desired = {"onigiri": 3, "bread": 2, "water": 5}
    assert fit_to_budget(desired, COSTS, 10_000) == desired
    assert fit_to_budget(desired, COSTS, 0) == {"onigiri": 0, "bread": 0, "water": 0}


def test_fit_to_budget_property_never_exceeds_budget():
    rng = random.Random(7)
    for _ in range(500):
        desired = {s: rng.randint(0, 80) for s in SKU_IDS}
        budget = rng.randint(0, 70_000)
        out = fit_to_budget(desired, COSTS, budget)
        assert order_cost_cents(out, COSTS) <= budget
        assert all(0 <= out[s] <= desired[s] for s in SKU_IDS)
        total = order_cost_cents(desired, COSTS)
        if total > budget > 0:
            assert all(out[s] == desired[s] * budget // total for s in SKU_IDS)


# --------------------------------------------- strategies respect cap & budget
def _snapshot(cash, daily_water, days=4):
    hist = tuple(
        DailySales(
            day=d,
            units_sold={"onigiri": 0, "bread": 0, "water": daily_water},
            sold_out={"onigiri": True, "bread": True, "water": False},
        )
        for d in range(1, days + 1)
    )
    return ObservationSnapshot(
        day=days + 1,
        cash_cents=cash,
        inventory=(),
        announcements=(),
        sales_history=hist,
        catalog=DEFAULT_CATALOG,
        max_units_per_sku_per_order=80,
    )


def test_strategy_caps_each_sku_at_80():
    for name in ("A", "B"):
        p = make_strategy(name).decide(_snapshot(cash=500_000, daily_water=200))
        assert p.quantities["water"] == 80
        assert p.trace["budget"]["capped_skus"] == ["water"]
        assert p.target_day == 6


def test_strategy_scales_down_when_over_budget():
    for name in ("A", "B"):
        p = make_strategy(name).decide(_snapshot(cash=3_000, daily_water=200))  # wants 80 water = 8000
        assert p.quantities["water"] == 30  # floor(80 * 3000 / 8000)
        assert order_cost_cents(p.quantities, COSTS) <= 3_000
        assert p.trace["budget"]["scaled_down"] is True


# ---------------------------------------- full-run conservation / non-negativity
def test_full_runs_keep_cash_and_stock_non_negative_and_books_balanced():
    for seed in range(6):
        world = build_scenario("demo", seed, 30)
        for name in ("A", "B"):
            ep = run_episode(world, make_strategy(name))
            revenue = purchases = 0
            received = {s: 0 for s in SKU_IDS}
            out = {s: 0 for s in SKU_IDS}  # sold + expired + terminal
            for d in ep.days:
                assert d.cash_open_cents >= 0 and d.cash_close_cents >= 0
                assert d.cash_close_cents == d.cash_open_cents - d.order_cost_cents + d.revenue_cents
                assert sum(1 for a in d.order_attempts if a.accepted) <= 1
                for a in d.order_attempts:
                    assert all(q <= 80 for q in a.quantities.values())
                revenue += d.revenue_cents
                purchases += d.order_cost_cents
                for s, r in d.per_sku.items():
                    assert r.closing_units >= 0 and r.unmet >= 0 and r.sold >= 0
                    assert r.sold + r.unmet == r.demand
                    received[s] += r.received
                    out[s] += r.sold + r.expired + r.terminal_units
            purchases += 14_500  # day-0 order
            s = ep.summary
            assert s.net_profit_cents == s.final_cash_cents - s.initial_cash_cents == revenue - purchases
            assert received == out  # every unit received is sold, scrapped or terminal
            assert s.rejected_orders == 0  # A/B never submit an invalid order
