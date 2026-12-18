"""Test 4 - strategy B on the demo storyline (days 7/8/9/10): date parsing,
overlap multiplication (D-03), retracting the sports meet while keeping the
canteen closure.  Also unit tests of the announcement parser."""

from __future__ import annotations

from fractions import Fraction

from economy.models import Announcement
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.scenarios.demo import ANNOUNCEMENTS
from economy.strategies import make_strategy
from economy.strategies.empirical import EMPIRICAL_MULTIPLIERS
from economy.strategies.parser import extract_days, multiplier, parse_announcement, resolve_effects

N001, N002, N003 = ANNOUNCEMENTS
F = Fraction


def _mults(visible, day):
    eff = resolve_effects(visible).effects
    return {s: multiplier(eff, day, s) for s in ("onigiri", "bread", "water")}


def _ann(text_title, body="", published_day=5, id="T1", retracts_id=None):
    return Announcement(id=id, published_day=published_day, title=text_title, body=body, retracts_id=retracts_id)


# ------------------------------------------------------------- frozen table
def test_empirical_table_is_the_frozen_public_one():
    assert EMPIRICAL_MULTIPLIERS["canteen_closure"] == {"onigiri": F(13, 10), "bread": F(13, 10)}
    assert EMPIRICAL_MULTIPLIERS["sports_meet"] == {"water": F(3, 2), "onigiri": F(11, 10)}


# --------------------------------------------------------------- the 3 demo texts
def test_demo_announcements_are_parsed_from_text_only():
    (e1,) = parse_announcement(N001)
    assert (e1.kind, sorted(e1.days)) == ("sports_meet", [10])
    (e2,) = parse_announcement(N002)
    assert (e2.kind, sorted(e2.days)) == ("canteen_closure", [9, 10])
    assert parse_announcement(N003) == []  # a retraction is never an event itself


def test_day7_sports_meet_known_but_not_affecting_days_7_or_8():
    m8 = _mults([N001], 8)
    assert m8 == {"onigiri": 1, "bread": 1, "water": 1}
    m10 = _mults([N001], 10)
    assert m10 == {"onigiri": F(11, 10), "bread": 1, "water": F(3, 2)}


def test_day8_closure_applies_to_day9_and_overlap_multiplies_on_day10():
    vis = [N001, N002]
    assert _mults(vis, 8) == {"onigiri": 1, "bread": 1, "water": 1}  # published != effective
    assert _mults(vis, 9) == {"onigiri": F(13, 10), "bread": F(13, 10), "water": 1}
    m10 = _mults(vis, 10)
    assert m10["onigiri"] == F(13, 10) * F(11, 10) == F(143, 100)  # D-03: multiply, not add
    assert m10["bread"] == F(13, 10)
    assert m10["water"] == F(3, 2)


def test_day9_retraction_cancels_sports_meet_but_keeps_canteen_closure():
    vis = [N001, N002, N003]
    resolved = resolve_effects(vis)
    assert resolved.retracted_ids == ("N001",)
    assert [e.kind for e in resolved.effects] == ["canteen_closure"]
    m10 = _mults(vis, 10)
    assert m10 == {"onigiri": F(13, 10), "bread": F(13, 10), "water": 1}  # NOT 1.43 / 1.5 any more
    assert _mults(vis, 9)["bread"] == F(13, 10)


def test_day10_closure_still_active_today_but_over_tomorrow():
    vis = [N001, N002, N003]
    assert _mults(vis, 10)["onigiri"] == F(13, 10)  # today (day 10)
    assert _mults(vis, 11) == {"onigiri": 1, "bread": 1, "water": 1}  # tomorrow (day 11)


def test_retraction_body_that_repeats_closure_is_not_double_counted():
    # N003's body mentions the closure again; it must not create a second closure effect.
    eff = resolve_effects([N002, N003]).effects
    assert len(eff) == 1 and multiplier(eff, 9, "bread") == F(13, 10)


# ----------------------------------------------- B's actual decisions on seed 42
def _decisions(strategy, seed=42):
    ep = run_episode(build_scenario("demo", seed, 30), make_strategy(strategy))
    return {d.day: d for d in ep.decisions}


def test_b_trace_on_days_7_to_10_uses_the_right_multipliers_and_citations():
    d = _decisions("B")
    t7, t8, t9, t10 = (d[k].proposal.trace for k in (7, 8, 9, 10))

    # day 7: only the sports meet (day 10) is known -> nothing affects days 7/8
    assert [e["announcement_id"] for e in t7["active_effects"]] == ["N001"]
    assert d[7].proposal.cited_announcement_ids == ()
    assert all(v["target_multiplier"] == "1" for v in t7["per_sku"].values())

    # day 8: closure announced for days 9-10 -> target day 9 is x1.3 for food
    assert d[8].proposal.cited_announcement_ids == ("N002",)
    assert t8["per_sku"]["onigiri"]["target_multiplier"] == "1.3000"
    assert t8["per_sku"]["bread"]["target_multiplier"] == "1.3000"
    assert t8["per_sku"]["water"]["target_multiplier"] == "1"
    assert t8["per_sku"]["onigiri"]["today_multiplier"] == "1"

    # day 9: sports meet retracted, closure kept; today (day 9) and target (day 10) both x1.3
    assert t9["retracted_announcement_ids"] == ["N001"]
    assert d[9].proposal.cited_announcement_ids == ("N002",)
    assert t9["per_sku"]["onigiri"]["today_multiplier"] == "1.3000"
    assert t9["per_sku"]["onigiri"]["target_multiplier"] == "1.3000"
    assert t9["per_sku"]["water"]["target_multiplier"] == "1"

    # day 10: closure still on today (x1.3), over tomorrow (x1)
    assert t10["per_sku"]["bread"]["today_multiplier"] == "1.3000"
    assert t10["per_sku"]["bread"]["target_multiplier"] == "1"


def test_without_the_retraction_b_would_expect_the_sports_meet_on_day_10():
    d = _decisions("B")
    snap = d[9].snapshot
    no_retraction = snap.model_copy(update={"announcements": tuple(a for a in snap.announcements if a.id != "N003")})
    t = make_strategy("B").decide(no_retraction).trace
    assert t["per_sku"]["onigiri"]["target_multiplier"] == "1.4300"  # 1.3 x 1.1
    assert t["per_sku"]["water"]["target_multiplier"] == "1.5000"
    real = d[9].proposal.trace
    assert real["per_sku"]["onigiri"]["target_multiplier"] == "1.3000"
    assert real["per_sku"]["water"]["target_multiplier"] == "1"


def test_a_and_b_agree_until_the_closure_becomes_relevant_on_day_8():
    a, b = _decisions("A"), _decisions("B")
    for day in range(1, 8):
        assert a[day].proposal.quantities == b[day].proposal.quantities, day
    assert a[8].proposal.quantities["bread"] <= b[8].proposal.quantities["bread"]
    assert a[8].proposal.quantities["onigiri"] <= b[8].proposal.quantities["onigiri"]
    assert sum(b[8].proposal.quantities.values()) > sum(a[8].proposal.quantities.values())
    assert a[8].proposal.cited_announcement_ids == ()


# ------------------------------------------------------------------ parser unit tests
def test_date_range_formats():
    for text in ("第9—10天", "第9-10天", "第9至10天", "第9天至第10天", "第9到第10天", "第９—１０天", "第9～10天"):
        assert extract_days(text, 1) == {9, 10}, text
    assert extract_days("第10天", 1) == {10}
    assert extract_days("明天", 5) == {6}
    assert extract_days("后天", 5) == {7}
    assert extract_days("明后天", 5) == {6, 7}


def test_closure_phrasing_variants_and_resumption_day_is_not_a_closure_day():
    (e,) = parse_announcement(_ann("通知", "东区食堂第9—10天暂停营业，第11天恢复营业。"))
    assert sorted(e.days) == [9, 10]
    (e,) = parse_announcement(_ann("东区食堂临时停业通知", "时间：第3天至第4天。"))  # date only in another sentence
    assert sorted(e.days) == [3, 4]
    (e,) = parse_announcement(_ann("食堂明天关闭", "请同学们另行安排用餐。", published_day=12))
    assert sorted(e.days) == [13]


def test_negation_cancellation_and_irrelevant_texts_create_no_effect():
    assert parse_announcement(_ann("通知", "第9天食堂照常营业。")) == []
    assert parse_announcement(_ann("通知", "食堂第9-10天不停业。")) == []
    assert parse_announcement(_ann("图书馆延长开放时间", "第4天起图书馆开放至22:00。")) == []
    assert parse_announcement(_ann("通知", "原定第10天的运动会取消。")) == []  # no retracts_id -> cannot retract anything
    assert parse_announcement(_ann("食堂停业", "")) == []  # kind known, no date -> nothing to apply


def test_identical_effects_from_two_announcements_count_once():
    a = _ann("食堂停业通知", "第9-10天停业。", id="T1")
    b = _ann("再次提醒", "东区食堂第9-10天停业。", id="T2", published_day=6)
    eff = resolve_effects([a, b]).effects
    assert len(eff) == 1 and multiplier(eff, 9, "bread") == F(13, 10)


def test_unknown_retracts_id_is_harmless():
    eff = resolve_effects([N002, _ann("撤回", "无", id="T9", retracts_id="NOPE")]).effects
    assert [e.kind for e in eff] == ["canteen_closure"]
