"""D-02 calendar/baseline, D-03 generator overlap, D-04 terminal inventory."""

from __future__ import annotations

from fractions import Fraction

from economy.config import WEEKDAY_NAMES, is_weekend, weekday_index
from economy.engine import StoreEngine
from economy.models import DailySales, ObservationSnapshot
from economy.config import DEFAULT_CATALOG
from economy.runner import run_episode
from economy.scenarios.base import expected_demand
from economy.scenarios.demo import ANNOUNCEMENTS, EVENTS
from economy.strategies.common import DEFAULT_PARAMS, history_baseline
from economy.world import PrivateEvent, World
from tests.helpers import ScriptedStrategy, order

ANNOUNCED = {a.id: a.published_day for a in ANNOUNCEMENTS}


# ------------------------------------------------------------------- D-02
def test_d02_weekends_are_6_7_13_14_20_21_27_28():
    assert [d for d in range(1, 31) if is_weekend(d)] == [6, 7, 13, 14, 20, 21, 27, 28]
    assert [WEEKDAY_NAMES[weekday_index(d)] for d in (1, 8, 9, 10)] == ["周一", "周一", "周二", "周三"]


def test_d02_generator_weekend_factor_is_0_8():
    assert expected_demand(5, "onigiri", [], {}) == 20
    assert expected_demand(6, "onigiri", [], {}) == 16
    assert expected_demand(7, "water", [], {}) == 20
    assert expected_demand(13, "bread", [], {}) == 12


def _snap(sold_by_day, day):
    hist = tuple(
        DailySales(day=d, units_sold={"onigiri": n, "bread": 0, "water": 0}, sold_out={"onigiri": False, "bread": False, "water": False})
        for d, n in enumerate(sold_by_day, start=1)
    )
    return ObservationSnapshot(
        day=day, cash_cents=1, inventory=(), announcements=(), sales_history=hist,
        catalog=DEFAULT_CATALOG, max_units_per_sku_per_order=80,
    )


def test_d02_baseline_is_plain_7_day_mean_without_weekend_correction():
    weekdays_then_weekend = [20, 20, 20, 20, 20, 16, 16]  # days 6,7 are weekend and lower
    assert history_baseline(_snap(weekdays_then_weekend, 8), "onigiri", DEFAULT_PARAMS) == Fraction(132, 7)
    nine_days = [99, 99] + weekdays_then_weekend  # only the last 7 count
    assert history_baseline(_snap(nine_days, 10), "onigiri", DEFAULT_PARAMS) == Fraction(132, 7)
    assert history_baseline(_snap([10, 12], 3), "onigiri", DEFAULT_PARAMS) == 11  # fewer than 7 days
    assert history_baseline(_snap([], 1), "onigiri", DEFAULT_PARAMS) == 20  # no history -> public prior


# ------------------------------------------------------------------- D-03
def test_d03_generator_overlap_multiplies_and_retraction_removes_only_the_meet():
    sports_kept = [e.model_copy(update={"retracted_by": None}) if e.event_id == "EV-SPORTS" else e for e in EVENTS]
    # un-retracted: day 10 onigiri = 20 * 1.5 * 1.2 = 36  (1.8x, D-03 example)
    assert expected_demand(10, "onigiri", sports_kept, ANNOUNCED) == 36
    assert expected_demand(10, "water", sports_kept, ANNOUNCED) == 45  # 25 * 1.8
    # real demo: the meet is retracted on day 9 -> only the closure remains
    assert expected_demand(10, "onigiri", EVENTS, ANNOUNCED) == 30  # 20 * 1.5
    assert expected_demand(10, "water", EVENTS, ANNOUNCED) == 25
    assert expected_demand(9, "bread", EVENTS, ANNOUNCED) == Fraction(45, 2)
    assert expected_demand(11, "onigiri", EVENTS, ANNOUNCED) == 20  # closure over
    assert expected_demand(7, "onigiri", EVENTS, ANNOUNCED) == 16  # Sunday


def test_d03_ground_truth_is_private_to_the_world_not_to_announcements():
    ev = PrivateEvent(
        event_id="E", kind="k", start_day=1, end_day=1, multipliers={"water": "1.8"}, announced_by="N001"
    )
    assert ev.multiplier_for("water") == Fraction(9, 5) and ev.multiplier_for("bread") == 1
    assert not hasattr(ANNOUNCEMENTS[0], "kind") and not hasattr(ANNOUNCEMENTS[0], "multipliers")


# ------------------------------------------------------------------- D-04
def test_d04_terminal_inventory_is_reported_separately_and_not_deducted_again():
    demand = {
        1: {"onigiri": 20, "bread": 15, "water": 25},
        2: {"onigiri": 5, "bread": 1, "water": 3},
    }
    world = World.fixed(demand, horizon_days=2)
    ep = run_episode(world, ScriptedStrategy({1: (5, 4, 10)}))  # arrives day 2 (the final day)

    last = ep.days[-1]
    assert last.per_sku["onigiri"].terminal_units == 0 and last.per_sku["onigiri"].expired == 0
    assert last.per_sku["bread"].terminal_units == 3 and last.per_sku["bread"].expired == 0
    assert last.per_sku["water"].terminal_units == 7
    assert last.order_attempts == ()  # nobody orders on the final day

    s = ep.summary
    assert s.expired_units == 0  # terminal stock is NOT counted as expired
    assert s.terminal_inventory_units == 10
    assert s.terminal_inventory_cost_cents == 3 * 400 + 7 * 100 == 1_900
    # cash: 100000 -14500(day0) -4100(day1 order) +25500(day1 sales) +3800(day2 sales)
    assert s.final_cash_cents == 110_700
    assert s.net_profit_cents == s.final_cash_cents - s.initial_cash_cents == 10_700  # no 1_900 subtracted
    assert s.net_profit_cents == s.revenue_cents - s.purchases_cents == 29_300 - 18_600


def test_d04_batch_that_expires_on_the_final_night_counts_as_expired_not_terminal():
    world = World.fixed({1: {"bread": 5}, 2: {"bread": 2}}, horizon_days=2)
    ep = run_episode(world, ScriptedStrategy({}))
    bread = ep.days[-1].per_sku["bread"]
    assert (bread.available, bread.sold, bread.expired, bread.terminal_units) == (10, 2, 8, 0)
    assert ep.summary.per_sku["bread"].expired_units == 8
    assert ep.summary.terminal_inventory_units == 25  # only water (shelf life 30) is terminal


def test_d04_no_order_is_taken_on_the_last_day_of_a_short_game():
    for horizon in (1, 2, 5):
        ep = run_episode(World.fixed({}, horizon_days=horizon), ScriptedStrategy({d: (1, 1, 1) for d in range(1, horizon + 1)}))
        assert len(ep.decisions) == horizon - 1
        assert ep.days[-1].order_attempts == ()
        assert ep.days[-1].per_sku["water"].ordered_units == 0


def test_engine_cannot_start_a_day_twice_or_beyond_horizon():
    import pytest

    from economy.engine import EngineError

    eng = StoreEngine(World.fixed({}, horizon_days=1))
    eng.begin_day()
    with pytest.raises(EngineError):
        eng.begin_day()
    eng.end_day()
    with pytest.raises(EngineError):
        eng.begin_day()
    assert order(1).target_day == 2
