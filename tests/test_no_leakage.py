"""Test 5 - anti-leakage: structural (what a snapshot can contain) and
counterfactual (changing the future never changes what was visible/decided)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from pydantic import ValidationError

from economy.config import SKU_IDS
from economy.models import Announcement, ObservationSnapshot
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.strategies import make_strategy
from economy.strategies.a_history import HistoryRuleStrategy
from tests.helpers import mutate_future

ROOT = Path(__file__).resolve().parent.parent
STRATEGY_DIR = ROOT / "economy" / "strategies"
TOOLS_DIR = ROOT / "economy" / "tools"
LLM_DIR = ROOT / "economy" / "llm"
# everything a strategy / model may touch must stay on the strategy side of the wall
STRATEGY_SIDE_DIRS = (STRATEGY_DIR, TOOLS_DIR, LLM_DIR)

PRIVATE_MODULES = {
    "economy.engine", "economy.world", "economy.scenarios", "economy.runner",
    "economy.reporting", "economy.cli",
}
ALLOWED_SNAPSHOT_KEYS = {
    "day", "cash_cents", "inventory", "announcements", "sales_history", "catalog",
    "max_units_per_sku_per_order",
    "sku", "units", "received_day", "expiry_day",                      # InventoryBatch
    "id", "published_day", "title", "body", "retracts_id",            # Announcement (D-01)
    "units_sold", "sold_out",                                         # DailySales
    "name_zh", "unit_cost_cents", "unit_price_cents", "shelf_life_days",  # SkuSpec
} | set(SKU_IDS)


def _all_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _all_keys(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _all_keys(v)


# ------------------------------------------------------------------ structural
def test_d01_public_announcement_has_exactly_five_fields():
    assert set(Announcement.model_fields) == {"id", "published_day", "title", "body", "retracts_id"}
    with pytest.raises(ValidationError):
        Announcement(id="x", published_day=1, title="t", body="b", event_type="canteen_closure")
    with pytest.raises(ValidationError):
        Announcement(id="x", published_day=1, title="t", body="b", multiplier=1.5)


def test_snapshot_dump_contains_only_whitelisted_keys():
    ep = run_episode(build_scenario("demo", 42, 30), make_strategy("B"))
    for dec in ep.decisions:
        keys = set(_all_keys(dec.snapshot.model_dump(mode="json")))
        assert keys <= ALLOWED_SNAPSHOT_KEYS, keys - ALLOWED_SNAPSHOT_KEYS
    assert set(ObservationSnapshot.model_fields) == {
        "day", "cash_cents", "inventory", "announcements", "sales_history", "catalog",
        "max_units_per_sku_per_order",
    }


def test_snapshot_only_contains_past_and_present():
    world = build_scenario("demo", 42, 30)
    ep = run_episode(world, make_strategy("A"))
    for dec in ep.decisions:
        s = dec.snapshot
        assert all(a.published_day <= s.day for a in s.announcements)
        assert [h.day for h in s.sales_history] == list(range(1, s.day))
    day7 = {d.day: d for d in ep.decisions}[7].snapshot
    assert [a.id for a in day7.announcements] == ["N001"]  # N002 (day 8) / N003 (day 9) not yet visible


def test_strategy_modules_never_import_private_simulator_modules():
    """M2: also covers economy/tools/ (read-only tools), economy/llm/ (model adapters)
    and strategy C (strategies/c_agent.py)."""
    files = sorted(f for d in STRATEGY_SIDE_DIRS for f in d.glob("*.py"))
    names = {f.name for f in files}
    assert {"a_history.py", "b_announcement.py", "c_agent.py", "parser.py"} <= names
    assert {"forecast.py", "quote.py", "registry.py"} <= names  # economy/tools
    assert {"mock.py", "live.py", "base.py", "factory.py"} <= names  # economy/llm
    assert len(files) >= 17
    for f in files:
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
                if node.module == "economy":
                    names += [f"economy.{a.name}" for a in node.names]
            elif isinstance(node, ast.Import):
                names += [a.name for a in node.names]
            for n in names:
                assert not any(n == p or n.startswith(p + ".") for p in PRIVATE_MODULES), (f.name, n)


def test_world_is_not_modified_by_running_strategies():
    world = build_scenario("demo", 42, 30)
    before = world.model_dump_json()
    for name in ("A", "B"):
        run_episode(world, make_strategy(name))
    assert world.model_dump_json() == before


def test_a_strategy_scribbling_on_its_snapshot_cannot_change_the_run():
    class Vandal(HistoryRuleStrategy):
        name = "A"

        def decide(self, snapshot):
            proposal = super().decide(snapshot)
            for h in snapshot.sales_history:  # corrupt the (copied) history after deciding
                h.units_sold["water"] = 999
            return proposal

    world = build_scenario("demo", 42, 30)
    clean = run_episode(world, HistoryRuleStrategy())
    dirty = run_episode(world, Vandal())
    assert clean.days == dirty.days
    assert [d.snapshot for d in clean.decisions] == [d.snapshot for d in dirty.decisions]


# ---------------------------------------------------------------- counterfactual
@pytest.mark.parametrize("name", ["A", "B"])
@pytest.mark.parametrize("t", [1, 5, 7, 8, 9, 10, 20, 28])
def test_changing_the_future_does_not_change_what_was_visible_or_ordered(name, t):
    world = build_scenario("demo", 42, 30)
    alt = mutate_future(world, t)
    assert alt.demand != world.demand  # the counterfactual really differs

    base = run_episode(world, make_strategy(name))
    cf = run_episode(alt, make_strategy(name))

    seen = 0
    for d1, d2 in zip(base.decisions, cf.decisions):
        if d1.day <= t:
            seen += 1
            assert d1.snapshot == d2.snapshot, f"snapshot differs on day {d1.day}"
            assert d1.proposal == d2.proposal, f"order differs on day {d1.day}"  # incl. trace & rationale
            assert d1.result == d2.result
    assert seen == min(t, 29)
    for r1, r2 in zip(base.days, cf.days):
        if r1.day < t:
            assert r1 == r2  # realised outcomes before t are identical too
    # non-vacuous: from day t on, the evaluator-side outcome DOES differ
    assert base.days[t - 1] != cf.days[t - 1]
    if t + 1 <= 29:
        assert base.decisions[t].snapshot != cf.decisions[t].snapshot  # day t+1 sees different history
