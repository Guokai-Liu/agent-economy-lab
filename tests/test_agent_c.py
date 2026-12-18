"""M2 - strategy C: tool-use trace, validation + single correction, fallback to B,
request budgets, stateless days, mock/live separation."""

from __future__ import annotations

import json

import pytest

from economy.llm import (
    DEFAULT_FAULT_PLAN,
    ChatRequest,
    FAULT_KINDS,
    MockAdapter,
    ModelApiError,
    ModelTimeout,
    RecordingAdapter,
    canonical_json,
    parse_fault_plan,
)
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.strategies import make_strategy
from economy.strategies.c_agent import (
    MOCK_NOTICE,
    PROMPT_VERSION,
    ToolAgentStrategy,
    build_messages,
    parse_final,
)
from economy.tools import TOOL_DEFINITIONS
from tests.helpers import (
    ScriptedAdapter,
    day1_snapshot,
    final_msg,
    text_msg,
    tool_call_msg,
    user_payload,
)

GOOD = {"onigiri": 10, "bread": 10, "water": 10}
BAD = {"onigiri": 500, "bread": 500, "water": 500}
BAD_REASONS = ["exceeds_max_units:onigiri", "exceeds_max_units:bread", "exceeds_max_units:water", "insufficient_cash"]
QUOTE_GOOD = tool_call_msg("quote_order", {"target_day": 2, "quantities": GOOD}, "c2")


def _agent(steps, max_requests=90):
    adapter = ScriptedAdapter(steps)
    return ToolAgentStrategy(adapter, max_requests), adapter


def _b_quantities(snapshot):
    return make_strategy("B").decide(snapshot).quantities


def _decisions(strategy, seed=42, days=30):
    ep = run_episode(build_scenario("demo", seed, days), strategy)
    return ep, {d.day: d for d in ep.decisions}


# ------------------------------------------------- valid orders and full trajectory
def test_mock_valid_day_calls_both_tools_and_submits_a_valid_order():
    ep, dec = _decisions(make_strategy("C"))
    d8 = dec[8]
    tr = d8.proposal.trace

    assert [c["name"] for c in tr["tool_calls"]] == ["forecast_sales", "quote_order"]
    assert tr["requests_used_today"] == 3 and [r["index"] for r in tr["requests"]] == [1, 2, 3]
    assert [r["outcome"] for r in tr["requests"]] == ["tool_calls", "tool_calls", "final"]
    assert (tr["agent_mode"], tr["is_real_model"], tr["model_id"], tr["prompt_version"]) == (
        "mock", False, "mock-valid", PROMPT_VERSION,
    )
    assert tr["fallback"] is False and tr["fallback_reason"] is None and tr["correction_used"] is False
    for r in tr["requests"]:
        assert r["latency_ms"] == 0 and r["usage"]["total_tokens"] > 0 and len(r["request_sha256"]) == 64

    quote = tr["tool_calls"][1]
    assert quote["arguments"]["target_day"] == 9 and quote["result"]["valid"] is True
    assert d8.result.accepted
    assert tr["final_order"] == {"source": "model", "quantities": d8.proposal.quantities}
    assert d8.proposal.quantities == d8.result.quantities
    assert d8.proposal.cited_announcement_ids == ("N002",)
    assert d8.proposal.rationale
    json.dumps(d8.proposal.model_dump(mode="json"))  # fully serialisable -> replayable


def test_mock_valid_c_reproduces_strategy_b_exactly():
    world = build_scenario("demo", 42, 30)
    b = run_episode(world, make_strategy("B"))
    c = run_episode(world, make_strategy("C"))
    assert c.days == b.days
    assert [d.proposal.quantities for d in c.decisions] == [d.proposal.quantities for d in b.decisions]
    assert c.summary.model_copy(update={"strategy": "B"}) == b.summary
    rep = c.agent
    assert (rep.decision_days, rep.total_requests, rep.fallback_days, rep.fallback_rate) == (29, 87, 0, 0.0)
    assert b.agent is None  # rule strategies carry no agent report


def test_mock_run_is_labelled_as_not_real_everywhere():
    c = run_episode(build_scenario("demo", 42, 30), make_strategy("C"))
    rep = c.agent
    assert (rep.agent_mode, rep.is_real_model, rep.model_id, rep.prompt_version) == ("mock", False, "mock-valid", PROMPT_VERSION)
    assert rep.estimated_api_cost_usd is None and rep.tokens_estimated is True and rep.total_tokens > 0
    assert rep.notice == MOCK_NOTICE == "离线模拟响应，不计入真实模型成绩"
    assert all(d.proposal.trace["is_real_model"] is False for d in c.decisions)


def test_make_strategy_c_defaults_to_the_offline_mock():
    c = make_strategy("C")
    rep = c.agent_report()
    assert (rep.agent_mode, rep.is_real_model, rep.decision_days, rep.fallback_rate) == ("mock", False, 0, None)
    with pytest.raises(TypeError):
        make_strategy("B", adapter=MockAdapter())


# ----------------------------------------------------------- stateless per day
def test_every_day_is_rebuilt_from_that_days_snapshot_only():
    rec = RecordingAdapter(MockAdapter("valid"))
    ep = run_episode(build_scenario("demo", 42, 30), ToolAgentStrategy(rec))
    by_day: dict[int, list] = {}
    for req in rec.requests:
        by_day.setdefault(user_payload(req)["day"], []).append(req)
    assert sorted(by_day) == list(range(1, 30)) and all(len(v) == 3 for v in by_day.values())

    snapshots = {d.day: d.snapshot for d in ep.decisions}
    for day, reqs in by_day.items():
        base = build_messages(snapshots[day])
        payload = user_payload(reqs[0])
        assert [h["day"] for h in payload["recent_history"]] == list(range(max(1, day - 7), day))
        assert [a["id"] for a in payload["announcements"]] == [a.id for a in snapshots[day].announcements]
        for n, req in enumerate(reqs):
            assert list(req.messages[:2]) == base  # system + today's user message, nothing from other days
            assert len(req.messages) == 2 + 2 * n  # + (assistant, tool) per tool round; never a growing history
            assert req.tools == TOOL_DEFINITIONS


# ------------------------------------------- invalid order -> all reasons -> 1 fix
def test_first_invalid_order_gets_every_reason_and_one_correction_repairs_it():
    snap = day1_snapshot()
    agent, adapter = _agent([tool_call_msg("forecast_sales"), final_msg(BAD), final_msg(GOOD)])
    p = agent.decide(snap)

    assert len(adapter.requests) == 3
    last = adapter.requests[2].messages[-1]
    assert last["role"] == "user"
    feedback = json.loads(last["content"])
    assert feedback["validation_failed"] is True and feedback["error_type"] == "business"
    assert feedback["reasons"] == BAD_REASONS  # ALL violations in one message (cap + budget together)

    tr = p.trace
    assert p.quantities == GOOD and tr["fallback"] is False and tr["correction_used"] is True
    assert [(v["ok"], v["error_type"]) for v in tr["validation_attempts"]] == [(False, "business"), (True, None)]
    assert tr["validation_attempts"][0]["reasons"] == BAD_REASONS
    rep = agent.agent_report()
    assert (rep.corrections_used, rep.corrections_succeeded, rep.fallback_days) == (1, 1, 0)


def test_invalid_after_the_single_correction_falls_back_to_b():
    snap = day1_snapshot()
    agent, adapter = _agent([tool_call_msg("forecast_sales"), final_msg(BAD), final_msg(BAD)])
    p = agent.decide(snap)

    assert len(adapter.requests) == 3
    assert p.quantities == _b_quantities(snap)
    tr = p.trace
    assert tr["fallback"] is True and tr["fallback_reason"] == "validation_failed_after_retry"
    assert tr["final_order"]["source"] == "strategy_B_fallback" and tr["fallback_b_trace"]["strategy"] == "B"
    assert [v["ok"] for v in tr["validation_attempts"]] == [False, False]
    assert p.rationale.startswith("C回退到B(validation_failed_after_retry)")
    rep = agent.agent_report()
    assert rep.fallback_reasons == {"validation_failed_after_retry": 1}
    assert (rep.corrections_used, rep.corrections_succeeded) == (1, 0)


def test_no_second_correction_is_ever_offered():
    agent, adapter = _agent([tool_call_msg("forecast_sales"), final_msg(BAD), final_msg(BAD), final_msg(GOOD)])
    agent.decide(day1_snapshot())
    assert len(adapter.requests) == 3 and len(adapter.steps) == 1  # the 4th scripted reply was never requested


# ----------------------------------------------------- json / schema failures
def test_invalid_json_then_fixed_and_invalid_json_unfixed():
    snap = day1_snapshot()
    agent, adapter = _agent([tool_call_msg("forecast_sales"), text_msg("订单: {onigiri: 20"), final_msg(GOOD)])
    p = agent.decide(snap)
    assert p.quantities == GOOD and p.trace["fallback"] is False
    assert json.loads(adapter.requests[2].messages[-1]["content"])["error_type"] == "invalid_json"

    agent, _ = _agent([tool_call_msg("forecast_sales"), text_msg("nope"), text_msg("still nope")])
    p = agent.decide(snap)
    assert (p.trace["fallback"], p.trace["fallback_reason"]) == (True, "invalid_json")
    assert p.quantities == _b_quantities(snap)


def test_schema_error_then_fixed_and_schema_error_unfixed():
    snap = day1_snapshot()
    fractional = text_msg(json.dumps({"target_day": 2, "quantities": {"onigiri": 12.5}, "rationale": "x"}))
    agent, adapter = _agent([tool_call_msg("forecast_sales"), fractional, final_msg(GOOD)])
    p = agent.decide(snap)
    assert p.quantities == GOOD
    assert json.loads(adapter.requests[2].messages[-1]["content"])["error_type"] == "schema_error"

    agent, _ = _agent([tool_call_msg("forecast_sales"), fractional, fractional])
    p = agent.decide(snap)
    assert (p.trace["fallback"], p.trace["fallback_reason"]) == (True, "schema_error")


@pytest.mark.parametrize(
    "content,error_type",
    [
        ("", "invalid_json"),
        (None, "invalid_json"),
        ("[1, 2]", "schema_error"),
        ('{"target_day": 2, "quantities": {"water": 1}}', "schema_error"),  # rationale missing
        ('{"target_day": 2, "quantities": {"water": true}, "rationale": "x"}', "schema_error"),  # bool is not an int
        ('{"target_day": "2", "quantities": {}, "rationale": "x"}', "schema_error"),
        ('{"target_day": 2, "quantities": {}, "rationale": "x", "price": 1}', "schema_error"),  # extra field
        ('{"target_day": 2, "quantities": {}, "rationale": "x", "cited_announcement_ids": ["N999"]}', "schema_error"),
    ],
)
def test_parse_final_rejects_malformed_answers(content, error_type):
    order, etype, detail = parse_final(content, {"N001"})
    assert order is None and etype == error_type and detail


def test_parse_final_accepts_plain_and_fenced_json():
    body = json.dumps({"target_day": 2, "quantities": GOOD, "cited_announcement_ids": ["N001"], "rationale": "ok"})
    for text in (body, "```json\n" + body + "\n```", "  " + body + "\n"):
        order, etype, _ = parse_final(text, {"N001"})
        assert etype is None and order.quantities == GOOD and order.cited_announcement_ids == ["N001"]


def test_unknown_sku_or_wrong_target_day_is_a_business_failure_with_reasons():
    snap = day1_snapshot()
    wrong = final_msg({"onigiri": 1, "beer": 2}, target_day=5)
    agent, adapter = _agent([tool_call_msg("forecast_sales"), wrong, final_msg(GOOD)])
    p = agent.decide(snap)
    assert json.loads(adapter.requests[2].messages[-1]["content"])["reasons"] == ["wrong_target_day", "unknown_sku:beer"]
    assert p.quantities == GOOD


# ----------------------------------------------- timeouts, API errors, turn limits
@pytest.mark.parametrize(
    "steps,reason,used",
    [
        ([tool_call_msg("forecast_sales"), ModelTimeout("no response within 30s")], "timeout", 2),
        ([ModelTimeout("slow")], "timeout", 1),
        ([tool_call_msg("forecast_sales"), ModelApiError("HTTP 500: boom")], "api_error", 2),
        ([ModelApiError("HTTP 429: rate limited")], "api_error", 1),
        ([RuntimeError("adapter bug with secret-ish text")], "api_error", 1),
    ],
)
def test_transport_failures_fall_back_to_b_immediately(steps, reason, used):
    snap = day1_snapshot()
    agent, adapter = _agent(steps)
    p = agent.decide(snap)
    assert len(adapter.requests) == used  # no retries
    assert (p.trace["fallback"], p.trace["fallback_reason"]) == (True, reason)
    assert p.quantities == _b_quantities(snap)
    assert p.trace["requests"][-1]["outcome"] == reason
    assert "secret-ish" not in json.dumps(p.trace, ensure_ascii=False)  # unknown exceptions are not echoed


def test_more_than_three_requests_a_day_falls_back_with_max_turns_exceeded():
    snap = day1_snapshot()
    agent, adapter = _agent([tool_call_msg("forecast_sales", call_id=f"c{i}") for i in range(5)])
    p = agent.decide(snap)
    assert len(adapter.requests) == 3
    assert (p.trace["fallback"], p.trace["fallback_reason"]) == (True, "max_turns_exceeded")
    assert p.trace["requests_used_today"] == 3 and p.quantities == _b_quantities(snap)


def test_an_invalid_third_reply_has_no_request_left_for_a_correction():
    snap = day1_snapshot()
    agent, adapter = _agent([tool_call_msg("forecast_sales"), QUOTE_GOOD, final_msg(BAD), final_msg(GOOD)])
    p = agent.decide(snap)
    assert len(adapter.requests) == 3
    assert (p.trace["fallback"], p.trace["fallback_reason"]) == (True, "max_turns_exceeded")
    assert [v["ok"] for v in p.trace["validation_attempts"]] == [False]  # the failure is still recorded


# ------------------------------------------------------- tool misuse is harmless
def test_bad_tool_calls_return_errors_and_never_touch_state():
    snap = day1_snapshot()
    raw_bad_args = {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c9", "type": "function", "function": {"name": "quote_order", "arguments": "{bad"}}],
    }
    steps = [
        tool_call_msg("quote_order", {"target_day": 2, "quantities": {"water": 1.5}}, "c1"),
        tool_call_msg("place_order", {"quantities": GOOD}, "c2"),
        final_msg(GOOD),
    ]
    agent, _ = _agent(steps)
    p = agent.decide(snap)
    results = [c["result"]["error"] for c in p.trace["tool_calls"]]
    assert results == ["invalid_arguments", "unknown_tool"]
    assert p.quantities == GOOD and p.trace["fallback"] is False

    agent, _ = _agent([raw_bad_args, final_msg(GOOD)])
    p = agent.decide(snap)
    assert p.trace["tool_calls"][0]["result"]["error"] == "invalid_arguments"


# ----------------------------------------------------- global request budget
def test_global_request_budget_exhaustion_falls_back_for_the_rest_of_the_run():
    world = build_scenario("demo", 42, 30)
    rec = RecordingAdapter(MockAdapter("valid"))
    c = run_episode(world, ToolAgentStrategy(rec, max_requests=4))
    b = run_episode(world, make_strategy("B"))
    rep = c.agent
    assert len(rec.requests) == rep.total_requests == 4  # never exceeds the cap
    assert rep.fallback_reasons == {"request_budget_exhausted": 28}  # day 1 ok; day 2 starts, then runs dry
    assert c.summary.rejected_orders == 0 and c.days == b.days  # fallback == B, books balanced
    assert all(d.result.accepted for d in c.decisions)


def test_budget_smaller_than_one_day_still_completes_safely():
    c, _ = _decisions(ToolAgentStrategy(MockAdapter("valid"), max_requests=1))
    assert c.agent.total_requests == 1
    assert c.agent.fallback_days == 29 and c.agent.fallback_rate == 1.0
    assert c.summary.rejected_orders == 0


def test_the_per_day_cap_is_checked_before_the_global_budget():
    snap = day1_snapshot()
    agent, _ = _agent([tool_call_msg("forecast_sales", call_id=f"c{i}") for i in range(3)], max_requests=3)
    assert agent.decide(snap).trace["fallback_reason"] == "max_turns_exceeded"


# ------------------------------------------------------------- mock fault profile
@pytest.mark.parametrize(
    "kind,fallback,reason,used",
    [
        ("invalid_order_fixed", False, None, 3),
        ("invalid_order_unfixed", True, "validation_failed_after_retry", 3),
        ("invalid_json_fixed", False, None, 3),
        ("invalid_json_unfixed", True, "invalid_json", 3),
        ("schema_error_fixed", False, None, 3),
        ("schema_error_unfixed", True, "schema_error", 3),
        ("timeout", True, "timeout", 2),
        ("api_error", True, "api_error", 2),
        ("max_turns", True, "max_turns_exceeded", 3),
    ],
)
def test_every_mock_fault_kind_ends_as_designed(kind, fallback, reason, used):
    assert kind in FAULT_KINDS
    snap = day1_snapshot()
    p = ToolAgentStrategy(MockAdapter("fault", {1: kind})).decide(snap)
    assert (p.trace["fallback"], p.trace["fallback_reason"], p.trace["requests_used_today"]) == (fallback, reason, used)
    assert p.target_day == 2
    if fallback:
        assert p.quantities == _b_quantities(snap)
    else:
        assert p.quantities == _b_quantities(snap) and p.trace["correction_used"] is True


def test_fault_kinds_are_all_covered_by_the_parametrised_test():
    assert len(FAULT_KINDS) == 9 and set(DEFAULT_FAULT_PLAN.values()) <= set(FAULT_KINDS)


def test_default_fault_profile_full_run_recovers_or_falls_back_and_books_still_balance():
    world = build_scenario("demo", 42, 30)
    c = run_episode(world, make_strategy("C", adapter=MockAdapter("fault")))
    b = run_episode(world, make_strategy("B"))
    rep = c.agent

    per_day = {d.day: (d.proposal.trace["fallback"], d.proposal.trace["fallback_reason"]) for d in c.decisions}
    assert {day: per_day[day] for day in range(1, 11)} == {
        1: (False, None), 2: (False, None), 3: (False, None),
        4: (True, "validation_failed_after_retry"), 5: (True, "timeout"), 6: (True, "api_error"),
        7: (True, "schema_error"), 8: (True, "invalid_json"), 9: (True, "max_turns_exceeded"),
        10: (False, None),
    }
    assert rep.fallback_reasons == {
        "api_error": 1, "invalid_json": 1, "max_turns_exceeded": 1,
        "schema_error": 1, "timeout": 1, "validation_failed_after_retry": 1,
    }
    assert (rep.fallback_days, rep.decision_days) == (6, 29) and rep.fallback_rate == round(6 / 29, 6)
    assert (rep.corrections_used, rep.corrections_succeeded) == (5, 2)
    assert rep.total_requests == 85 and rep.total_requests <= rep.max_requests

    assert c.summary.rejected_orders == 0 and all(d.result.accepted for d in c.decisions)  # no illegal order ever reached the ledger
    assert c.summary.final_cash_cents >= 0 and c.days == b.days  # recovered/fallback days all equal B


def test_corrected_day_records_the_failed_attempt_and_the_repair():
    c, dec = _decisions(make_strategy("C", adapter=MockAdapter("fault")), days=12)
    tr = dec[2].proposal.trace
    assert [(v["ok"], v["error_type"]) for v in tr["validation_attempts"]] == [(False, "business"), (True, None)]
    assert tr["validation_attempts"][0]["reasons"][-1] == "insufficient_cash"
    assert tr["correction_used"] is True and tr["fallback"] is False
    tr3 = dec[3].proposal.trace
    assert tr3["validation_attempts"][0]["error_type"] == "invalid_json" and tr3["validation_attempts"][1]["ok"]


# -------------------------------------------------------------- mock plumbing
def test_mock_adapter_input_validation_and_fault_plan_parsing():
    assert MockAdapter("valid").is_real_model is False and MockAdapter("fault").model_id == "mock-fault"
    with pytest.raises(ValueError):
        MockAdapter("valid", {2: "timeout"})
    with pytest.raises(ValueError):
        MockAdapter("chaos")
    assert parse_fault_plan("2:timeout, 5:invalid_order_fixed") == {2: "timeout", 5: "invalid_order_fixed"}
    for bad in ("", "2", "x:timeout", "0:timeout", "2:explode"):
        with pytest.raises(ValueError):
            parse_fault_plan(bad)


def test_mock_is_a_pure_function_of_the_messages():
    request = ChatRequest(messages=tuple(build_messages(day1_snapshot())), tools=TOOL_DEFINITIONS)
    r1, r2 = MockAdapter("valid").chat(request), MockAdapter("valid").chat(request)
    assert r1 == r2 and r1.latency_ms == 0
    assert canonical_json(r1.message) == canonical_json(r2.message)
    assert r1.message["tool_calls"][0]["function"]["name"] == "forecast_sales"  # first move of every day
