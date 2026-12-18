"""v0.5 - c-v2: projected-quote preview + per-turn request budget visibility.

c-v1 is frozen (hash test); every c-v2 behaviour here must leave c-v1 untouched.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from economy.cli import main
from economy.llm import MockAdapter, RecordingAdapter, canonical_json
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.strategies import make_strategy
from economy.strategies.c_agent import (
    PROMPT_VERSIONS,
    SYSTEM_PROMPT,
    ToolAgentStrategy,
    build_messages,
    get_system_prompt,
)
from economy.tools import ToolBox, forecast_sales, quote_order
from tests.helpers import ScriptedAdapter, day1_snapshot, final_msg, tool_call_msg

PROJECTED_NOTE = "已按公开规则扣除今日预计销量与今晚到期品，实际销量揭晓前仍为估算"
PRIVATE_MULTIPLIER_STRINGS = (
    "0.8", "x0.8", "×0.8", "1.5", "1.8", "1.6", "1.4", "1.1", "1.15", "1.55", "1.45", "1.2",
)


# ------------------------------------------------------------- projected quote
def test_default_quote_order_keeps_the_frozen_c_v1_shape_and_note():
    out = quote_order(day1_snapshot(), 2, {"onigiri": 7, "bread": 3, "water": 1})
    assert out["preview_note"] == (
        "upper bound: today's sales are not deducted (unknown yet); expiring batches are removed"
    )
    assert out["tomorrow_stock_preview"] == {
        "onigiri": {"surviving_tonight_if_no_sales": 0, "incoming_tomorrow": 7, "max_available_tomorrow": 7},
        "bread": {"surviving_tonight_if_no_sales": 15, "incoming_tomorrow": 3, "max_available_tomorrow": 18},
        "water": {"surviving_tonight_if_no_sales": 25, "incoming_tomorrow": 1, "max_available_tomorrow": 26},
    }
    assert "projected_leftover_after_today_sales" not in json.dumps(out)


def test_projected_preview_deducts_public_expected_sales_and_tonights_expiry():
    snap = day1_snapshot()
    qty = {"onigiri": 7, "bread": 3, "water": 1}
    out = quote_order(snap, 2, qty, preview_mode="projected")
    assert out["preview_note"] == PROJECTED_NOTE
    assert out["tomorrow_stock_preview"] == {
        "onigiri": {"projected_leftover_after_today_sales": 0, "incoming_tomorrow": 7, "projected_available_tomorrow": 7},
        "bread": {"projected_leftover_after_today_sales": 0, "incoming_tomorrow": 3, "projected_available_tomorrow": 3},
        "water": {"projected_leftover_after_today_sales": 0, "incoming_tomorrow": 1, "projected_available_tomorrow": 1},
    }
    # No old upper-bound keys in projected mode.
    blob = json.dumps(out)
    assert "surviving_tonight_if_no_sales" not in blob and "max_available_tomorrow" not in blob

    # Every field except the preview/note is identical to the default mode.
    upper = quote_order(snap, 2, qty)
    for k in upper:
        if k not in ("tomorrow_stock_preview", "preview_note"):
            assert upper[k] == out[k], k
    assert snap.model_dump_json() == day1_snapshot().model_dump_json()


def test_projected_values_equal_forecast_sales_public_projected_leftover_every_demo_day():
    ep = run_episode(build_scenario("demo", 42, 30), make_strategy("B"))
    saw_difference = False
    for dec in ep.decisions:
        snap, qty = dec.snapshot, dec.proposal.quantities
        projected = quote_order(snap, snap.day + 1, qty, preview_mode="projected")["tomorrow_stock_preview"]
        upper = quote_order(snap, snap.day + 1, qty)["tomorrow_stock_preview"]
        reference = forecast_sales(snap)["reference_order"]["per_sku"]
        for sku in qty:
            assert projected[sku]["projected_leftover_after_today_sales"] == reference[sku]["projected_leftover"]
            assert projected[sku]["incoming_tomorrow"] == qty[sku]
            assert projected[sku]["projected_available_tomorrow"] == reference[sku]["projected_leftover"] + qty[sku]
            saw_difference = saw_difference or (
                projected[sku]["projected_leftover_after_today_sales"]
                != upper[sku]["surviving_tonight_if_no_sales"]
            )
    assert saw_difference  # day 1 bread/water: upper 15/25 vs projected 0/0


def test_toolbox_passes_preview_mode_and_default_is_unchanged():
    snap = day1_snapshot()
    args = {"target_day": 2, "quantities": {"onigiri": 7, "bread": 3, "water": 1}}
    assert ToolBox(snap).call("quote_order", args)["tomorrow_stock_preview"]["bread"]["surviving_tonight_if_no_sales"] == 15
    projected = ToolBox(snap, preview_mode="projected").call("quote_order", args)
    assert projected["tomorrow_stock_preview"]["bread"]["projected_leftover_after_today_sales"] == 0
    assert projected["preview_note"] == PROJECTED_NOTE
    with pytest.raises(ValueError):
        ToolBox(snap, preview_mode="not-a-mode")
    with pytest.raises(ValueError):
        quote_order(snap, 2, args["quantities"], preview_mode="not-a-mode")


# ------------------------------------------------------------------ c-v2 prompt
def test_c_v2_prompt_has_required_public_guidance_and_no_private_multipliers():
    prompt = get_system_prompt("c-v2")
    for needle in (
        "每天早上在今日销售开始前为明天订货",
        "不能把在库件数直接当作明早余货",
        "projected_leftover_after_today_sales",
        "饭团保质期仅 1 天",
        "卖 1 件赚 ¥2 但报废亏 ¥3",
        "面包（2 天，进 ¥4 售 ¥7）",
        "瓶装水（30 天，进 ¥1 售 ¥2）",
        "频繁 sold_out 应优先避免缺货",
        "每天最多 3 次模型请求",
        "requests_remaining_today == 1",
        "禁止再调用任何工具",
        "_turn_budget",
    ):
        assert needle in prompt, needle
    for private in PRIVATE_MULTIPLIER_STRINGS:
        assert private not in prompt, private
    # c-v1's exact hash must not move when c-v2 is added/edited.
    assert hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest() == (
        "7abcbb47073ffd12b2e00cd1ce925cdb8d5b05960df344531e76fa0b0d478aad"
    )
    assert PROMPT_VERSIONS["c-v1"] == SYSTEM_PROMPT


def test_c_v2_uses_projected_quotes_and_attaches_exact_turn_budget_to_every_tool_result():
    rec = RecordingAdapter(MockAdapter("valid"))
    ep = run_episode(build_scenario("demo", 42, 30), ToolAgentStrategy(rec, prompt_version="c-v2"))
    assert ep.agent.prompt_version == "c-v2" and ep.agent.fallback_days == 0
    for dec in ep.decisions:
        tr = dec.proposal.trace
        assert tr["prompt_version"] == "c-v2"
        quote_calls = [c for c in tr["tool_calls"] if c["name"] == "quote_order"]
        assert quote_calls
        for call in tr["tool_calls"]:
            budget = call["result"]["_turn_budget"]
            assert budget == {
                "requests_used_today": call["request_index"],
                "max_requests_per_day": 3,
                "requests_remaining_today": 3 - call["request_index"],
                "next_turn_must_be_final_json": call["request_index"] == 2,
            }
        assert "projected_leftover_after_today_sales" in quote_calls[0]["result"]["tomorrow_stock_preview"]["onigiri"]
    # The model actually saw the budget inside the tool message, not only in the trace.
    for req in rec.requests:
        for m in req.messages:
            if m.get("role") == "tool":
                assert "_turn_budget" in json.loads(m["content"])


def test_c_v1_has_no_turn_budget_and_still_gets_upper_bound_previews():
    rec = RecordingAdapter(MockAdapter("valid"))
    ep = run_episode(build_scenario("steady", 101, 4), ToolAgentStrategy(rec, prompt_version="c-v1"))
    for dec in ep.decisions:
        for call in dec.proposal.trace["tool_calls"]:
            assert "_turn_budget" not in call["result"]
            if call["name"] == "quote_order":
                assert "surviving_tonight_if_no_sales" in call["result"]["tomorrow_stock_preview"]["onigiri"]
    assert not any("_turn_budget" in json.dumps(r.messages, ensure_ascii=False) for r in rec.requests)
    assert build_messages(day1_snapshot(), "c-v1") == build_messages(day1_snapshot())


def test_c_v2_turn_budget_also_attaches_to_tool_error_results():
    agent = ToolAgentStrategy(
        ScriptedAdapter([tool_call_msg("place_order", {"day": 2}), final_msg({"onigiri": 10, "bread": 10, "water": 10})]),
        prompt_version="c-v2",
    )
    p = agent.decide(day1_snapshot())
    first = p.trace["tool_calls"][0]["result"]
    assert first["error"] == "unknown_tool" and first["_turn_budget"]["requests_remaining_today"] == 2
    assert p.trace["fallback"] is False


def test_c_v2_cli_run_accepts_the_new_prompt_version(tmp_path):
    out_dir = tmp_path / "out"
    rc = main([
        "run", "--scenario", "steady", "--seed", "101", "--days", "4", "--strategies", "A", "B", "C",
        "--prompt-version", "c-v2", "--out-dir", str(out_dir),
    ], env={})
    assert rc == 0
    summary = json.loads((out_dir / "steady_seed101_days4" / "summary.json").read_text(encoding="utf-8"))
    assert summary["agent"]["C"]["prompt_version"] == "c-v2"
    replay = [json.loads(line) for line in (out_dir / "steady_seed101_days4" / "replay.jsonl").read_text(encoding="utf-8").splitlines() if line]
    decisions = [e for e in replay if e["type"] == "decision" and e["strategy"] == "C"]
    assert decisions and all("_turn_budget" in c["result"] for e in decisions for c in e["proposal"]["trace"]["tool_calls"])
    assert "projected_leftover_after_today_sales" in canonical_json(decisions)
