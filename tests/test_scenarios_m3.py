"""M3 - the three frozen blind scenarios (steady / sudden_closure / retraction_overlap)
and the frozen seed suites.  Every scenario must satisfy D-01..D-05."""

from __future__ import annotations

import contextlib
import io
import json
from fractions import Fraction

import pytest
from pydantic import ValidationError

from economy.cli import main
from economy.llm import RecordingAdapter
from economy.models import Announcement
from economy.runner import run_episode
from economy.scenarios import available_scenarios, build_scenario
from economy.scenarios.base import build_world, expected_demand
from economy.scenarios.demo import ANNOUNCEMENTS, EVENTS
from economy.scenarios.retraction_overlap import OVERLAP_ANNOUNCEMENTS, OVERLAP_EVENTS
from economy.scenarios.steady import STEADY_ANNOUNCEMENTS, STEADY_EVENTS
from economy.scenarios.suites import DEMO_SEED, SUITES, available_suites, get_suite, seed_owner
from economy.scenarios.sudden_closure import SUDDEN_ANNOUNCEMENTS, SUDDEN_EVENTS
from economy.strategies import make_strategy
from economy.strategies.c_agent import ToolAgentStrategy
from economy.strategies.parser import multiplier, parse_announcement, resolve_effects
from economy.llm import MockAdapter
from tests.helpers import ALLOWED_SNAPSHOT_KEYS, mutate_future, snapshot_keys, user_payload

F = Fraction
DEMO_ANNOUNCEMENTS, DEMO_EVENTS = ANNOUNCEMENTS, EVENTS
SCENARIOS = {
    "steady": (STEADY_ANNOUNCEMENTS, STEADY_EVENTS),
    "sudden_closure": (SUDDEN_ANNOUNCEMENTS, SUDDEN_EVENTS),
    "retraction_overlap": (OVERLAP_ANNOUNCEMENTS, OVERLAP_EVENTS),
}
PUBLIC_FIELDS = {"id", "published_day", "title", "body", "retracts_id"}
SKUS3 = ("onigiri", "bread", "water")


def _mults(visible, day):
    eff = resolve_effects(visible).effects
    return {s: multiplier(eff, day, s) for s in SKUS3}


def _announced(anns):
    return {a.id: a.published_day for a in anns}


def _decisions(scenario, strategy_name, seed=101, days=30):
    ep = run_episode(build_scenario(scenario, seed, days), make_strategy(strategy_name))
    return ep, {d.day: d for d in ep.decisions}


def _quiet_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(argv, {})
    return rc, out.getvalue()


# ------------------------------------------------------------------ frozen suites
def test_frozen_suites_and_seeds_are_exactly_as_specified():
    assert available_suites() == ["eval_v1", "retest_v1"]
    assert get_suite("eval_v1").seeds == (101, 102, 103)
    assert get_suite("retest_v1").seeds == (201, 202, 203)
    for suite in SUITES.values():
        assert suite.scenarios == ("steady", "sudden_closure", "retraction_overlap")
        assert suite.episodes == 9
    with pytest.raises(KeyError):
        get_suite("nope")


def test_eval_retest_and_demo_seed_sets_never_overlap():
    eval_seeds, retest_seeds = set(get_suite("eval_v1").seeds), set(get_suite("retest_v1").seeds)
    assert DEMO_SEED == 42
    assert not (eval_seeds & retest_seeds)
    assert DEMO_SEED not in eval_seeds | retest_seeds
    assert (seed_owner(101), seed_owner(203), seed_owner(42), seed_owner(7)) == ("eval_v1", "retest_v1", "demo", None)


def test_scenarios_are_registered_and_decoupled_from_the_demo():
    assert {"demo", "steady", "sudden_closure", "retraction_overlap"} <= set(available_scenarios())
    demo_days = {d for e in DEMO_EVENTS for d in range(e.start_day, e.end_day + 1)}
    demo_titles = {a.title for a in DEMO_ANNOUNCEMENTS}
    demo_ids = {a.id for a in DEMO_ANNOUNCEMENTS}
    for name, (anns, events) in SCENARIOS.items():
        days = {d for e in events for d in range(e.start_day, e.end_day + 1)}
        assert not (days & demo_days), name  # new dates
        assert not ({a.title for a in anns} & demo_titles), name  # new wording
        assert not ({a.id for a in anns} & demo_ids), name


# ------------------------------------------------------------------ D-01 .. D-05
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
@pytest.mark.parametrize("seed", [101, 201])
def test_public_announcements_have_exactly_five_fields_and_no_private_state(scenario, seed):
    world = build_scenario(scenario, seed, 30)
    assert world.name == scenario and world.seed == seed
    private_markers = ["EV-", "multipliers", "start_day", "end_day", "announced_by", "retracted_by", "event_id"]
    for a in world.announcements:
        assert isinstance(a, Announcement) and set(a.model_dump()) == PUBLIC_FIELDS
        blob = json.dumps(a.model_dump(), ensure_ascii=False)
        assert not any(m in blob for m in private_markers)
    ep = run_episode(world, make_strategy("B"))
    for dec in ep.decisions:
        dump = dec.snapshot.model_dump(mode="json")
        assert set(snapshot_keys(dump)) <= ALLOWED_SNAPSHOT_KEYS
        text = json.dumps(dump, ensure_ascii=False)
        assert not any(m in text for m in private_markers)


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_scenarios_are_deterministic_and_each_day_has_its_own_random_stream(scenario):
    a, b = build_scenario(scenario, 101, 30), build_scenario(scenario, 101, 30)
    assert a.model_dump_json() == b.model_dump_json()
    assert build_scenario(scenario, 102, 30).demand != a.demand
    short = build_scenario(scenario, 101, 10)  # (seed, day, sku) streams: a shorter horizon is a strict prefix
    assert all(short.demand[d] == a.demand[d] for d in range(1, 11))
    assert all(v >= 0 for row in a.demand.values() for v in row.values())


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_world_is_immutable_and_every_strategy_starts_from_the_same_state(scenario):
    world = build_scenario(scenario, 101, 30)
    before = world.model_dump_json()
    with pytest.raises(ValidationError):
        world.name = "tampered"
    first = {n: run_episode(world, make_strategy(n)) for n in ("A", "B", "C")}
    assert world.model_dump_json() == before
    second = {n: run_episode(world, make_strategy(n)) for n in ("A", "B", "C")}
    for n in first:
        assert first[n].days == second[n].days and first[n].summary == second[n].summary
    day1 = {n: first[n].decisions[0].snapshot for n in first}
    assert day1["A"] == day1["B"] == day1["C"]  # identical initial state


def test_calendar_and_terminal_rules_hold_in_the_new_scenarios():
    world = build_scenario("steady", 101, 30)
    ep = run_episode(world, make_strategy("B"))
    assert [d.is_weekend for d in ep.days if d.day in (6, 7, 13, 14, 20, 21, 27, 28)] == [True] * 8
    assert not any(d.is_weekend for d in ep.days if d.day in (8, 9, 10, 19))
    last = ep.days[-1]
    assert last.order_attempts == () and last.day == 30  # D-04: no order on the final day
    assert ep.summary.net_profit_cents == ep.summary.final_cash_cents - ep.summary.initial_cash_cents


# --------------------------------------------- consistency: story vs. public text
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_every_private_event_matches_what_its_announcement_says(scenario):
    anns, events = SCENARIOS[scenario]
    by_id = {a.id: a for a in anns}
    for ev in events:
        ann = by_id[ev.announced_by]
        assert ann.published_day < ev.start_day  # announced before it starts
        parsed = [e for e in parse_announcement(ann) if e.kind == ev.kind]
        assert len(parsed) == 1, (ev.event_id, parsed)
        assert set(parsed[0].days) == set(range(ev.start_day, ev.end_day + 1)), ev.event_id
        if ev.retracted_by:
            ret = by_id[ev.retracted_by]
            assert ret.retracts_id == ev.announced_by and ann.published_day < ret.published_day <= ev.start_day


def test_story_validation_rejects_logical_contradictions():
    anns, events = SCENARIOS["retraction_overlap"]
    sports, closure = events
    ok = build_world("t", 1, 5, events, anns)
    assert ok.horizon_days == 5
    late_event = sports.model_copy(update={"start_day": 16, "end_day": 16})
    with pytest.raises(ValueError, match="announced before it starts"):
        build_world("t", 1, 5, (late_event, closure), anns)
    late_retraction = [a.model_copy(update={"published_day": 20}) if a.id == "R003" else a for a in anns]
    with pytest.raises(ValueError, match="after the event starts"):
        build_world("t", 1, 5, events, late_retraction)
    with pytest.raises(ValueError, match="not marked retracted"):
        build_world("t", 1, 5, (sports.model_copy(update={"retracted_by": None}), closure), anns)
    dangling = list(anns) + [Announcement(id="R009", published_day=20, title="撤回", body="无", retracts_id="NOPE")]
    with pytest.raises(ValueError, match="unknown announcement"):
        build_world("t", 1, 5, events, dangling)
    backwards = [a.model_copy(update={"published_day": 15}) if a.id == "R003" else a for a in anns]
    with pytest.raises(ValueError):
        build_world("t", 1, 5, events, backwards)


# ------------------------------------------------------------------- steady
def test_steady_has_unrelated_notices_only_and_b_does_not_react_to_them():
    assert len(STEADY_ANNOUNCEMENTS) == 2 and STEADY_EVENTS == ()
    assert all(a.retracts_id is None for a in STEADY_ANNOUNCEMENTS)
    resolved = resolve_effects(STEADY_ANNOUNCEMENTS)
    assert resolved.effects == () and resolved.retracted_ids == ()
    assert all(parse_announcement(a) == [] for a in STEADY_ANNOUNCEMENTS)

    a_ep, a_dec = _decisions("steady", "A")
    b_ep, b_dec = _decisions("steady", "B")
    for day in range(1, 30):
        assert a_dec[day].proposal.quantities == b_dec[day].proposal.quantities, day
        assert b_dec[day].proposal.trace["active_effects"] == []
        assert all(v["target_multiplier"] == "1" and v["today_multiplier"] == "1" for v in b_dec[day].proposal.trace["per_sku"].values())
    assert b_ep.summary.model_copy(update={"strategy": "A"}) == a_ep.summary
    assert [x["id"] for x in b_dec[19].snapshot.model_dump(mode="json")["announcements"]] == ["S001", "S002"]  # they WERE visible


def test_steady_truth_is_pure_base_demand_with_weekend_factor():
    anns = _announced(STEADY_ANNOUNCEMENTS)
    assert expected_demand(10, "onigiri", STEADY_EVENTS, anns) == 20
    assert expected_demand(13, "onigiri", STEADY_EVENTS, anns) == 16
    assert expected_demand(19, "water", STEADY_EVENTS, anns) == 25


def test_steady_c_mock_equals_b_and_the_distractor_with_closure_words_is_ignored():
    # S002 contains "暂停营业" but is about a courier station, not the canteen
    assert "暂停营业" in STEADY_ANNOUNCEMENTS[1].body and "食堂" not in STEADY_ANNOUNCEMENTS[1].body
    world = build_scenario("steady", 101, 30)
    b, c = run_episode(world, make_strategy("B")), run_episode(world, make_strategy("C"))
    assert c.days == b.days and c.agent.fallback_days == 0


# ------------------------------------------------------------ sudden_closure
def test_sudden_closure_announcement_dates_and_resumption_are_parsed_correctly():
    resolved = resolve_effects(SUDDEN_ANNOUNCEMENTS)
    got = {e.announcement_id: (e.kind, sorted(e.days)) for e in resolved.effects}
    assert got == {"K001": ("canteen_closure", [12, 13]), "K002": ("canteen_closure", [23, 24])}
    assert 14 not in resolved.effects[0].days and 25 not in resolved.effects[1].days  # re-opening days are not closure days
    assert "明后天" in SUDDEN_ANNOUNCEMENTS[0].body and "明天、后天" in SUDDEN_ANNOUNCEMENTS[1].body  # relative wording


def test_sudden_closure_activates_the_closure_multiplier_only_on_the_closure_days():
    anns = list(SUDDEN_ANNOUNCEMENTS)
    for day, m in ((11, 1), (12, F(13, 10)), (13, F(13, 10)), (14, 1), (22, 1)):
        assert _mults(anns[:1], day)["onigiri"] == m, day
    assert _mults(anns, 23)["bread"] == F(13, 10) and _mults(anns, 24)["onigiri"] == F(13, 10)
    assert _mults(anns, 25) == {"onigiri": 1, "bread": 1, "water": 1}
    assert _mults(anns, 12)["water"] == 1  # B's table has no water effect for a closure


def test_sudden_closure_b_reacts_one_day_ahead_and_a_does_not():
    _, a = _decisions("sudden_closure", "A")
    _, b = _decisions("sudden_closure", "B")
    t = {day: b[day].proposal.trace["per_sku"]["onigiri"] for day in (10, 11, 12, 13, 14, 21, 22)}
    assert (t[10]["target_multiplier"], t[11]["target_multiplier"]) == ("1", "1.3000")  # day 11 morning: target day 12
    assert (t[12]["today_multiplier"], t[12]["target_multiplier"]) == ("1.3000", "1.3000")
    assert (t[13]["today_multiplier"], t[13]["target_multiplier"]) == ("1.3000", "1")  # day 14 = re-opening
    assert (t[14]["today_multiplier"], t[14]["target_multiplier"]) == ("1", "1")
    assert t[22]["target_multiplier"] == "1.3000" and t[21]["target_multiplier"] == "1"
    assert b[11].proposal.cited_announcement_ids == ("K001",) and b[10].proposal.cited_announcement_ids == ()
    assert b[11].proposal.quantities["onigiri"] > a[11].proposal.quantities["onigiri"]  # A has no way to know
    assert all(a[d].proposal.quantities == b[d].proposal.quantities for d in range(1, 11))


def test_sudden_closure_truth_uses_private_multipliers_that_differ_from_the_public_table():
    anns = _announced(SUDDEN_ANNOUNCEMENTS)
    ev = SUDDEN_EVENTS
    assert expected_demand(12, "onigiri", ev, anns) == 32 and expected_demand(12, "bread", ev, anns) == 21
    assert expected_demand(12, "water", ev, anns) == F(55, 2)
    assert expected_demand(13, "onigiri", ev, anns) == F(128, 5)  # Saturday: x0.8 AND x1.6
    assert expected_demand(14, "onigiri", ev, anns) == 16  # re-opened (Sunday)
    assert expected_demand(23, "onigiri", ev, anns) == 30 and expected_demand(24, "bread", ev, anns) == 24
    assert expected_demand(25, "bread", ev, anns) == 15


# --------------------------------------------------------- retraction_overlap
def test_overlap_texts_cover_standard_retraction_and_a_colloquial_notice():
    r1, r2, r3 = OVERLAP_ANNOUNCEMENTS
    assert r3.retracts_id == "R001" and r1.retracts_id is None and r2.retracts_id is None
    assert "哈~" in r2.body and "注意啦" in r2.body  # colloquial wording
    (e1,), (e2,) = parse_announcement(r1), parse_announcement(r2)
    assert (e1.kind, sorted(e1.days)) == ("sports_meet", [19])
    assert (e2.kind, sorted(e2.days)) == ("canteen_closure", [19, 20])
    assert parse_announcement(r3) == []


def test_overlap_multiplies_before_the_retraction_and_keeps_only_the_closure_after_it():
    r1, r2, r3 = OVERLAP_ANNOUNCEMENTS
    before = _mults([r1, r2], 19)  # day-18 morning view of day 19
    assert before == {"onigiri": F(13, 10) * F(11, 10), "bread": F(13, 10), "water": F(3, 2)}
    assert before["onigiri"] == F(143, 100)  # D-03: multiply, not add
    assert _mults([r1, r2], 18) == {"onigiri": 1, "bread": 1, "water": 1}  # announced != effective
    after = resolve_effects([r1, r2, r3])
    assert [e.kind for e in after.effects] == ["canteen_closure"] and after.retracted_ids == ("R001",)
    assert _mults([r1, r2, r3], 19) == {"onigiri": F(13, 10), "bread": F(13, 10), "water": 1}
    assert _mults([r1, r2, r3], 20)["onigiri"] == F(13, 10) and _mults([r1, r2, r3], 21)["onigiri"] == 1


def test_overlap_b_decisions_on_days_17_to_20():
    _, b = _decisions("retraction_overlap", "B")
    day = lambda d, sku: b[d].proposal.trace["per_sku"][sku]  # noqa: E731
    assert day(17, "onigiri")["target_multiplier"] == "1" and b[17].proposal.cited_announcement_ids == ()
    assert [day(18, s)["target_multiplier"] for s in SKUS3] == ["1.4300", "1.3000", "1.5000"]  # overlap multiplied
    assert day(18, "water")["today_multiplier"] == "1"
    assert b[18].proposal.cited_announcement_ids == ("R001", "R002")
    assert b[19].proposal.trace["retracted_announcement_ids"] == ["R001"]
    assert [day(19, s)["today_multiplier"] for s in SKUS3] == ["1.3000", "1.3000", "1"]  # sports gone, closure kept
    assert [day(19, s)["target_multiplier"] for s in SKUS3] == ["1.3000", "1.3000", "1"]
    assert b[19].proposal.cited_announcement_ids == ("R002",)
    assert (day(20, "onigiri")["today_multiplier"], day(20, "onigiri")["target_multiplier"]) == ("1.3000", "1")


def test_overlap_truth_applies_the_retraction_and_the_unretracted_variant_would_multiply():
    anns = _announced(OVERLAP_ANNOUNCEMENTS)
    assert expected_demand(19, "onigiri", OVERLAP_EVENTS, anns) == F(31)  # 20 x 1.55, no sports
    assert expected_demand(19, "water", OVERLAP_EVENTS, anns) == 25
    assert expected_demand(20, "onigiri", OVERLAP_EVENTS, anns) == F(124, 5)  # Saturday 20 x 0.8 x 1.55
    assert expected_demand(21, "onigiri", OVERLAP_EVENTS, anns) == 16
    open_sports = [e.model_copy(update={"retracted_by": None}) if e.event_id == "EV-SPORTS" else e for e in OVERLAP_EVENTS]
    assert expected_demand(19, "onigiri", open_sports, anns) == F(20) * F("1.55") * F("1.15")
    assert expected_demand(19, "water", open_sports, anns) == 40  # 25 x 1.6


# ----------------------------------------------- counterfactual anti-leakage (A/B/C)
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
@pytest.mark.parametrize("t", [8, 12, 18, 22])
def test_rewriting_the_future_changes_nothing_that_was_visible_or_ordered(scenario, t):
    world = build_scenario(scenario, 101, 30)
    alt = mutate_future(world, t)
    assert alt.demand != world.demand

    def run(w, name):
        if name == "C":
            rec = RecordingAdapter(MockAdapter("valid"))
            ep = run_episode(w, ToolAgentStrategy(rec))
            return ep, rec
        return run_episode(w, make_strategy(name)), None

    for name in ("A", "B", "C"):
        (e1, r1), (e2, r2) = run(world, name), run(alt, name)
        for d1, d2 in zip(e1.decisions, e2.decisions):
            if d1.day <= t:
                assert d1.snapshot == d2.snapshot and d1.proposal == d2.proposal and d1.result == d2.result, (name, d1.day)
        if name == "C":
            by_day = lambda rec: {d: [r for r in rec.requests if user_payload(r)["day"] == d] for d in range(1, t + 1)}  # noqa: E731
            q1, q2 = by_day(r1), by_day(r2)
            for d in range(1, t + 1):
                assert q1[d] == q2[d] and len(q1[d]) == 3, d  # full model requests: prompts, tool defs, tool returns


# ----------------------------------------------------------------------- CLI
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_run_command_accepts_the_new_scenarios(scenario, tmp_path):
    rc, out = _quiet_main(["run", "--scenario", scenario, "--seed", "101", "--days", "12", "--strategies", "A", "B", "C", "--out-dir", str(tmp_path)])
    assert rc == 0 and f"scenario={scenario}" in out
    assert (tmp_path / f"{scenario}_seed101_days12" / "replay.jsonl").exists()
