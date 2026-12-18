"""M2 - anti-leakage for the tool-using agent (counterfactual + content scan)."""

from __future__ import annotations

import pytest

from economy.llm import MockAdapter, RecordingAdapter, canonical_json
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.strategies.c_agent import ToolAgentStrategy
from tests.helpers import mutate_future, user_payload

# field names / ids that exist only in the simulator's private world or evaluator-side records
PRIVATE_TOKENS = (
    "EV-SPORTS", "EV-CANTEEN", "start_day", "end_day", "retracted_by", "announced_by",
    "world_truth", "evaluator_only", "unmet_units", "unmet", "sports_meet_true", "PrivateEvent",
    "x0.8", "×0.8",
)


def _run(world, profile, prompt_version="c-v1"):
    rec = RecordingAdapter(MockAdapter(profile))
    ep = run_episode(world, ToolAgentStrategy(rec, prompt_version=prompt_version))
    by_day: dict[int, list] = {}
    for req in rec.requests:
        by_day.setdefault(user_payload(req)["day"], []).append(req)
    return ep, by_day


@pytest.mark.parametrize("profile", ["valid", "fault"])
@pytest.mark.parametrize("t", [1, 5, 7, 8, 9, 10, 20, 28])
def test_changing_the_future_does_not_change_anything_the_model_was_shown(profile, t):
    world = build_scenario("demo", 42, 30)
    alt = mutate_future(world, t)
    assert alt.demand != world.demand

    ep1, req1 = _run(world, profile)
    ep2, req2 = _run(alt, profile)

    for day in range(1, min(t, 29) + 1):
        assert req1[day] == req2[day], f"model request differs on day {day}"  # system/user prompt, tool defs, tool returns
    for d1, d2 in zip(ep1.decisions, ep2.decisions):
        if d1.day <= t:
            assert d1.snapshot == d2.snapshot
            assert d1.proposal == d2.proposal  # includes the whole trace: tool calls, hashes, fallback flags
            assert d1.result == d2.result
    # non-vacuous: the day after t is built from different (changed) history
    if t + 1 <= 29:
        assert req1[t + 1] != req2[t + 1]


def test_no_private_world_state_ever_appears_in_a_model_request():
    world = build_scenario("demo", 42, 30)
    _, by_day = _run(world, "valid")
    for day, reqs in by_day.items():
        for req in reqs:
            blob = canonical_json({"m": list(req.messages), "t": list(req.tools)})
            for token in PRIVATE_TOKENS:
                assert token not in blob, (day, token)


def test_tool_results_before_the_announcement_exist_do_not_mention_it():
    world = build_scenario("demo", 42, 30)
    ep, _ = _run(world, "valid")
    dec = {d.day: d for d in ep.decisions}
    for day in (7, 8):  # N002 is published on day 8, N003 on day 9
        forecast = dec[day].proposal.trace["tool_calls"][0]["result"]
        ids = {e["announcement_id"] for e in forecast["announcement_hints"]["effects"]}
        assert ("N002" in ids) == (day >= 8) and "N003" not in ids
    assert dec[9].proposal.trace["tool_calls"][0]["result"]["announcement_hints"]["retracted_announcement_ids"] == ["N001"]
    assert dec[8].proposal.trace["tool_calls"][0]["result"]["announcement_hints"]["retracted_announcement_ids"] == []


def test_c_v2_changing_the_future_does_not_change_anything_the_model_was_shown():
    world = build_scenario("demo", 42, 30)
    alt = mutate_future(world, 10)
    ep1, req1 = _run(world, "valid", "c-v2")
    ep2, req2 = _run(alt, "valid", "c-v2")
    for day in range(1, 11):
        assert req1[day] == req2[day], f"c-v2 model request differs on day {day}"
    for d1, d2 in zip(ep1.decisions, ep2.decisions):
        if d1.day <= 10:
            assert d1.snapshot == d2.snapshot
            assert d1.proposal == d2.proposal
            assert d1.result == d2.result
    assert req1[11] != req2[11]


def test_c_v2_no_private_world_state_ever_appears_in_a_model_request():
    world = build_scenario("demo", 42, 30)
    _, by_day = _run(world, "valid", "c-v2")
    for day, reqs in by_day.items():
        for req in reqs:
            blob = canonical_json({"m": list(req.messages), "t": list(req.tools)})
            for token in PRIVATE_TOKENS:
                assert token not in blob, (day, token)
