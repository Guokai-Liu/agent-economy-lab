"""Test 1 - hand-calculated acceptance with INJECTED demand (planning doc section 3)."""

from __future__ import annotations

from economy.engine import StoreEngine
from economy.world import World
from tests.helpers import units_by_sku


def test_day0_order_costs_145_yuan_and_leaves_855():
    eng = StoreEngine(World.fixed({}, horizon_days=2))
    # 20*3 + 15*4 + 25*1 = 145 yuan = 14_500 cents
    assert sorted(e.amount_cents for e in eng.ledger) == [-6000, -6000, -2500]
    assert all(e.day == 0 and e.kind == "purchase" for e in eng.ledger)
    assert eng.cash_cents == 85_500  # 855 yuan


def test_day1_without_new_order_and_demand_22_10_25():
    world = World.fixed({1: {"onigiri": 22, "bread": 10, "water": 25}}, horizon_days=3)
    eng = StoreEngine(world)
    eng.begin_day()

    snap = eng.snapshot()
    assert snap.day == 1
    assert snap.cash_cents == 85_500
    assert units_by_sku(snap) == {"onigiri": 20, "bread": 15, "water": 25}
    assert snap.sales_history == ()  # nothing observable yet

    res = eng.end_day()  # the store places NO new order on day 1

    assert res.order_attempts == ()
    assert res.order_cost_cents == 0
    assert res.revenue_cents == 22_000  # 20*5 + 10*7 + 25*2 = 220 yuan
    assert res.cash_close_cents == 107_500  # 1075 yuan
    assert eng.cash_cents == 107_500

    onigiri, bread, water = res.per_sku["onigiri"], res.per_sku["bread"], res.per_sku["water"]
    assert (onigiri.demand, onigiri.sold, onigiri.unmet) == (22, 20, 2)  # short by 2
    assert onigiri.expired == 0 and onigiri.closing_units == 0
    assert (bread.demand, bread.sold, bread.unmet) == (10, 10, 0)
    assert bread.closing_units == 5 and bread.expired == 0  # 5 left, none scrapped
    assert (water.sold, water.unmet, water.closing_units) == (25, 0, 0)
    assert sum(r.expired for r in res.per_sku.values()) == 0


def test_money_is_always_int():
    world = World.fixed({1: {"onigiri": 22, "bread": 10, "water": 25}}, horizon_days=3)
    eng = StoreEngine(world)
    eng.begin_day()
    res = eng.end_day()
    assert type(eng.cash_cents) is int
    assert all(type(e.amount_cents) is int for e in eng.ledger)
    assert type(res.revenue_cents) is int and type(res.cash_close_cents) is int
