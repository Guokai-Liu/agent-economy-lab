"""Test 2 - shelf life (counted from the arrival day) and FIFO."""

from __future__ import annotations

from economy.engine import StoreEngine
from economy.world import World
from tests.helpers import batches, order


def test_onigiri_leftover_is_scrapped_the_night_it_arrives():
    world = World.fixed({1: {"onigiri": 5, "bread": 0, "water": 0}}, horizon_days=3)
    eng = StoreEngine(world)
    eng.begin_day()
    assert batches(eng, "onigiri") == [(20, 1, 1)]  # arrives day 1, last sellable day 1
    res = eng.end_day()
    o = res.per_sku["onigiri"]
    assert (o.sold, o.expired, o.closing_units) == (5, 15, 0)
    assert o.expired_cost_cents == 15 * 300
    assert batches(eng, "onigiri") == []


def test_bread_survives_one_night_and_is_scrapped_the_next():
    world = World.fixed(
        {1: {"bread": 5}, 2: {"bread": 4}}, horizon_days=4
    )
    eng = StoreEngine(world)

    eng.begin_day()
    assert batches(eng, "bread") == [(15, 1, 2)]  # shelf life 2 days: day 1 and day 2
    r1 = eng.end_day()
    assert (r1.per_sku["bread"].sold, r1.per_sku["bread"].expired) == (5, 0)
    assert batches(eng, "bread") == [(10, 1, 2)]  # still alive after the first night

    eng.begin_day()
    r2 = eng.end_day()
    b2 = r2.per_sku["bread"]
    assert (b2.available, b2.sold, b2.expired, b2.closing_units) == (10, 4, 6, 0)
    assert batches(eng, "bread") == []


def test_water_shelf_life_runs_30_days_from_arrival():
    eng = StoreEngine(World.fixed({}, horizon_days=3))
    eng.begin_day()
    assert batches(eng, "water") == [(25, 1, 30)]


def test_fifo_sells_older_batch_first_and_scraps_nothing_extra():
    world = World.fixed(
        {1: {"bread": 3}, 2: {"bread": 14}, 3: {"bread": 0}}, horizon_days=4
    )
    eng = StoreEngine(world)

    eng.begin_day()
    assert eng.submit_order(order(1, bread=10)).accepted  # arrives day 2
    eng.end_day()
    assert batches(eng, "bread") == [(12, 1, 2)]  # 15 - 3

    eng.begin_day()
    assert batches(eng, "bread") == [(12, 1, 2), (10, 2, 3)]  # oldest first
    r2 = eng.end_day()
    b = r2.per_sku["bread"]
    assert (b.available, b.sold, b.unmet, b.expired) == (22, 14, 0, 0)
    # FIFO: all 12 old units went first, only 2 came from the new batch
    assert batches(eng, "bread") == [(8, 2, 3)]

    eng.begin_day()
    r3 = eng.end_day()
    assert r3.per_sku["bread"].expired == 8  # the remaining batch dies on its last day
    assert batches(eng, "bread") == []
