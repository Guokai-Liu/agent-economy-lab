"""c-v2-no-ref: the same c-v2 loop without a strategy-B reference order.

These tests lock the model-visible boundary: the new version gets the public
forecast signals and projected quotes, but not the reference quantities, cost
or final quantities.  c-v1/c-v2 stay byte-identical.
"""

from __future__ import annotations

import hashlib
import json

from economy.cli import main
from economy.compare_evals import compare_evaluations
from economy.llm import MockAdapter, RecordingAdapter, canonical_json
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.strategies import make_strategy
from economy.strategies.b_announcement import AnnouncementRuleStrategy
from economy.strategies.c_agent import (
    DEFAULT_PROMPT_VERSION,
    PROMPT_VERSIONS,
    ToolAgentStrategy,
    available_prompt_versions,
    get_system_prompt,
)
from economy.tools import (
    TOOL_DEFINITIONS,
    TOOL_DEFINITIONS_NO_REFERENCE,
    TOOL_NAMES,
    ToolBox,
    forecast_sales,
    quote_order,
)
from tests.helpers import day1_snapshot, mutate_future, user_payload

C_V1_SHA256 = "7abcbb47073ffd12b2e00cd1ce925cdb8d5b05960df344531e76fa0b0d478aad"
C_V2_SHA256 = "3baad5e128c70321a7d086f70b4014de8710e9fafd7b05deee48c18d7d362f2b"
C_V2_NO_REF_SHA256 = "c50ad84732add58b235363b8564c960e7790ed4ddca41f48cd086221d1a8f4ac"
OLD_TOOL_DEFINITIONS_SHA256 = "524756f07196656d259af68083e206a7d526d1ad320af02747534576bfa651bc"
ANSWER_TOKENS = ("reference_order", "参考订货量", "strategy_B_rules", "策略B")
PRIVATE_TOKENS = (
    "EV-SPORTS", "EV-CANTEEN", "start_day", "end_day", "retracted_by", "announced_by",
    "world_truth", "evaluator_only", "unmet_units", "sports_meet_true", "PrivateEvent",
    "x0.8", "×0.8",
)


def _digest(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _requests_by_day(rec: RecordingAdapter) -> dict[int, list]:
    by_day: dict[int, list] = {}
    for req in rec.requests:
        by_day.setdefault(user_payload(req)["day"], []).append(req)
    return by_day


def test_no_reference_version_is_registered_without_moving_c_v1_or_c_v2():
    assert DEFAULT_PROMPT_VERSION == "c-v1"
    assert available_prompt_versions() == ["c-v1", "c-v2", "c-v2-no-ref"]
    assert set(PROMPT_VERSIONS) == {"c-v1", "c-v2", "c-v2-no-ref"}
    for version, expected in (("c-v1", C_V1_SHA256), ("c-v2", C_V2_SHA256), ("c-v2-no-ref", C_V2_NO_REF_SHA256)):
        assert hashlib.sha256(get_system_prompt(version).encode("utf-8")).hexdigest() == expected

    prompt = get_system_prompt("c-v2-no-ref")
    for needle in (
        "早上在今日销售开始前为明天订货",
        "expected_sales_today",
        "projected_leftover_after_today_sales",
        "每天最多 3 次模型请求",
        "_turn_budget",
    ):
        assert needle in prompt
    for token in ANSWER_TOKENS:
        assert token not in prompt
    assert _digest(list(TOOL_DEFINITIONS)) == OLD_TOOL_DEFINITIONS_SHA256


def test_no_reference_forecast_keeps_public_signals_and_drops_the_reference_order():
    ep = run_episode(build_scenario("demo", 42, 30), make_strategy("B"))
    for dec in ep.decisions:
        full = forecast_sales(dec.snapshot)
        public = forecast_sales(dec.snapshot, include_reference=False)
        assert "reference_order" in full and "reference_order" not in public
        assert set(public) == set(full) - {"reference_order"}
        for key in public:
            if key != "per_sku":
                assert public[key] == full[key], key
        assert "reference_order" not in canonical_json(public)
        for sku, row in public["per_sku"].items():
            added = {"expected_sales_today", "projected_leftover_after_today_sales"}
            assert {k: v for k, v in row.items() if k not in added} == full["per_sku"][sku]
            reference = full["reference_order"]["per_sku"][sku]
            assert row["expected_sales_today"] == reference["expected_sales_today"]
            assert row["projected_leftover_after_today_sales"] == reference["projected_leftover"]
            assert not (set(row) & {"final", "need", "target_units", "quantities", "cost_cents"})
        assert "quantities" not in public and "cost_cents" not in public


def test_no_reference_toolbox_and_schema_are_public_only_but_quote_is_projected():
    snap = day1_snapshot()
    box = ToolBox(snap, preview_mode="projected", include_reference=False)
    forecast = box.call("forecast_sales", {})
    assert "reference_order" not in forecast
    assert "expected_sales_today" in forecast["per_sku"]["onigiri"]
    quote = box.call("quote_order", {"target_day": 2, "quantities": {"onigiri": 7, "bread": 3, "water": 1}})
    assert quote["valid"] is True
    assert quote["preview_note"].startswith("已按公开规则扣除今日预计销量")
    assert "projected_leftover_after_today_sales" in quote["tomorrow_stock_preview"]["onigiri"]
    assert "reference_order" not in canonical_json(quote)

    default_forecast = ToolBox(snap).call("forecast_sales", {})
    assert "reference_order" in default_forecast

    assert [t["function"]["name"] for t in TOOL_DEFINITIONS_NO_REFERENCE] == list(TOOL_NAMES)
    assert TOOL_DEFINITIONS_NO_REFERENCE[1] == TOOL_DEFINITIONS[1]
    assert "参考订货量" in canonical_json(TOOL_DEFINITIONS)
    for token in ANSWER_TOKENS:
        assert token not in canonical_json(TOOL_DEFINITIONS_NO_REFERENCE)


def test_no_reference_path_never_consults_the_b_strategy(monkeypatch):
    def boom(*args, **kwargs):  # the valid no-ref path must not need a B order
        raise AssertionError("strategy B reference was consulted")

    monkeypatch.setattr(AnnouncementRuleStrategy, "decide", boom)
    public = forecast_sales(day1_snapshot(), include_reference=False)
    assert "reference_order" not in public
    quote = quote_order(day1_snapshot(), 2, {"onigiri": 7, "bread": 3, "water": 1}, preview_mode="projected")
    assert quote["valid"] is True
    ep = run_episode(
        build_scenario("steady", 101, 4),
        ToolAgentStrategy(MockAdapter("valid"), prompt_version="c-v2-no-ref"),
    )
    assert ep.agent.fallback_days == 0


def test_valid_mock_sends_public_multiround_inputs_tools_and_never_falls_back():
    rec = RecordingAdapter(MockAdapter("valid"))
    ep = run_episode(
        build_scenario("demo", 42, 30),
        ToolAgentStrategy(rec, prompt_version="c-v2-no-ref"),
    )
    assert ep.agent.prompt_version == "c-v2-no-ref"
    assert ep.agent.fallback_days == 0
    assert ep.agent.total_requests == 87

    by_day = _requests_by_day(rec)
    assert sorted(by_day) == list(range(1, 30))
    for day, reqs in by_day.items():
        assert len(reqs) == 3, day
        for req in reqs:
            assert req.messages[0]["content"] == get_system_prompt("c-v2-no-ref")
            assert req.tools == TOOL_DEFINITIONS_NO_REFERENCE
            blob = canonical_json({"m": list(req.messages), "t": list(req.tools)})
            for token in ANSWER_TOKENS:
                assert token not in blob, (day, token)

        assert not any(m["role"] == "tool" for m in reqs[0].messages)
        forecast_messages = [m for m in reqs[1].messages if m["role"] == "tool"]
        assert len(forecast_messages) == 1
        forecast = json.loads(forecast_messages[0]["content"])
        assert "reference_order" not in forecast
        assert forecast["_turn_budget"]["requests_used_today"] == 1
        assert forecast["_turn_budget"]["next_turn_must_be_final_json"] is False
        for row in forecast["per_sku"].values():
            assert "expected_sales_today" in row and "projected_leftover_after_today_sales" in row

        tool_messages = [json.loads(m["content"]) for m in reqs[2].messages if m["role"] == "tool"]
        assert len(tool_messages) == 2
        assert "reference_order" not in tool_messages[0]
        quote = tool_messages[1]
        assert quote["valid"] is True
        assert quote["_turn_budget"]["requests_remaining_today"] == 1
        assert quote["_turn_budget"]["next_turn_must_be_final_json"] is True
        assert "projected_leftover_after_today_sales" in quote["tomorrow_stock_preview"]["onigiri"]

    for dec in ep.decisions:
        trace = dec.proposal.trace
        assert trace["prompt_version"] == "c-v2-no-ref"
        assert trace["fallback"] is False
        assert trace["validation_attempts"][-1]["ok"] is True
        assert "reference_order" not in canonical_json(trace)


def test_no_reference_version_does_not_see_future_information():
    world = build_scenario("demo", 42, 30)
    alt = mutate_future(world, 10)

    def run(w):
        rec = RecordingAdapter(MockAdapter("valid"))
        ep = run_episode(w, ToolAgentStrategy(rec, prompt_version="c-v2-no-ref"))
        return ep, _requests_by_day(rec)

    ep1, req1 = run(world)
    ep2, req2 = run(alt)
    for day in range(1, 11):
        assert req1[day] == req2[day], f"c-v2-no-ref model request differs on day {day}"
    for d1, d2 in zip(ep1.decisions, ep2.decisions):
        if d1.day <= 10:
            assert d1.snapshot == d2.snapshot
            assert d1.proposal == d2.proposal
            assert d1.result == d2.result
    assert req1[11] != req2[11]

    for reqs in req1.values():
        for req in reqs:
            blob = canonical_json({"m": list(req.messages), "t": list(req.tools)})
            for token in PRIVATE_TOKENS:
                assert token not in blob, token


def test_c_v1_and_c_v2_valid_mock_outputs_remain_frozen():
    expected = {
        "c-v1": "2a4f39a13bfc2706882505fd81abb586d382a95c32dff8eecdea3bec4ee68a78",
        "c-v2": "845e08b1c80c7d732f78091fe017db677086ddd264bead67f4437de60bd7d51f",
    }
    for version, digest in expected.items():
        rec = RecordingAdapter(MockAdapter("valid"))
        ep = run_episode(
            build_scenario("demo", 42, 30),
            ToolAgentStrategy(rec, prompt_version=version),
        )
        assert _digest([d.proposal.model_dump(mode="json") for d in ep.decisions]) == digest
        assert ep.agent.total_requests == 87 and ep.agent.fallback_days == 0
        assert all(req.tools == TOOL_DEFINITIONS for req in rec.requests)
        assert any('"reference_order"' in m["content"] for req in rec.requests for m in req.messages if m["role"] == "tool")


def test_run_eval_and_compare_cli_accept_no_reference_version(tmp_path, capsys):
    out_dir = tmp_path / "run"
    rc = main([
        "run", "--scenario", "steady", "--seed", "101", "--days", "4", "--strategies", "A", "B", "C",
        "--prompt-version", "c-v2-no-ref", "--out-dir", str(out_dir),
    ], env={})
    assert rc == 0
    capsys.readouterr()
    run_dir = out_dir / "steady_seed101_days4"
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["agent"]["C"]["prompt_version"] == "c-v2-no-ref"
    assert summary["agent"]["C"]["fallback_days"] == 0
    replay = [json.loads(line) for line in (run_dir / "replay.jsonl").read_text(encoding="utf-8").splitlines() if line]
    decisions = [e for e in replay if e["type"] == "decision" and e["strategy"] == "C"]
    assert decisions and all(d["proposal"]["trace"]["prompt_version"] == "c-v2-no-ref" for d in decisions)
    for dec in decisions:
        for call in dec["proposal"]["trace"]["tool_calls"]:
            for token in ANSWER_TOKENS:
                assert token not in canonical_json(call)
        assert any(
            "projected_leftover_after_today_sales" in call["result"].get("tomorrow_stock_preview", {}).get("onigiri", {})
            for call in dec["proposal"]["trace"]["tool_calls"] if call["name"] == "quote_order"
        )

    assert main(["replay", str(run_dir), "--days", "1", "3"], env={}) == 0
    assert "公开预计结转" in capsys.readouterr().out

    before, after = tmp_path / "eval_cv2", tmp_path / "eval_cv2_no_ref"
    for version, directory in (("c-v2", before), ("c-v2-no-ref", after)):
        rc = main([
            "eval", "--suite", "eval_v1", "--scenarios", "steady", "--seeds", "101", "--days", "4",
            "--prompt-version", version, "--run-tag", version, "--out-dir", str(directory),
        ], env={})
        assert rc == 0
        capsys.readouterr()
    before_summary = json.loads((before / "eval_summary.json").read_text(encoding="utf-8"))
    after_summary = json.loads((after / "eval_summary.json").read_text(encoding="utf-8"))
    assert (before_summary["prompt_version"], after_summary["prompt_version"]) == ("c-v2", "c-v2-no-ref")
    compared = compare_evaluations(before, after)
    assert (compared["before"]["prompt_version"], compared["after"]["prompt_version"]) == ("c-v2", "c-v2-no-ref")

    assert main(["compare", str(before), str(after)], env={}) == 0
    comparison_text = capsys.readouterr().out
    assert "prompt_version=c-v2" in comparison_text
    assert "prompt_version=c-v2-no-ref" in comparison_text
