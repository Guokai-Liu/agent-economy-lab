"""M2 - command line end to end: mock default, fault demo, live gating, secrets, replay view."""

from __future__ import annotations

import contextlib
import csv
import io
import json

import pytest

from economy.cli import _scan_outputs, main
from tests.helpers import FAKE_KEY, LIVE_ENV, fake_llm_transport

FILES = ("daily.csv", "replay.jsonl", "summary.json")


def _run_cli(argv, env=None, transport=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(argv, {} if env is None else env, transport=transport)
    return rc, out.getvalue(), err.getvalue()


def _fail_cli(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    with pytest.raises(SystemExit) as exc:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main(argv, {} if env is None else env)
    assert exc.value.code == 2
    return err.getvalue()


def _replay(run_dir, first, last, strategies=None):
    argv = ["replay", str(run_dir), "--days", str(first), str(last)]
    if strategies:
        argv += ["--strategies", *strategies]
    rc, out, _ = _run_cli(argv)
    assert rc == 0
    return out


def _summary(run_dir):
    return json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))


def _events(run_dir):
    return [json.loads(l) for l in (run_dir / "replay.jsonl").read_text(encoding="utf-8").splitlines()]


# ---------------------------------------------------------- default: offline mock
def test_default_run_with_c_is_offline_mock_and_clearly_labelled(tmp_path):
    rc, out, _ = _run_cli(["run", "--seed", "42", "--days", "30", "--strategies", "A", "B", "C", "--out-dir", str(tmp_path)])
    assert rc == 0
    for needle in ("agent_mode=mock", "is_real_model=false", "离线模拟响应，不计入真实模型成绩", "model_id=mock-valid",
                   "prompt_version=c-v1", "total_requests=87/90", "estimated_api_cost_usd=null", "fallback_days=0/29",
                   "策略 C(mock)", "fallback_rate=0.00%"):
        assert needle in out, needle

    run_dir = tmp_path / "demo_seed42_days30"
    c = _summary(run_dir)["agent"]["C"]
    assert (c["agent_mode"], c["is_real_model"], c["model_id"], c["prompt_version"]) == ("mock", False, "mock-valid", "c-v1")
    assert c["total_requests"] == 87 and c["total_tokens"] > 0 and c["tokens_estimated"] is True
    assert c["estimated_api_cost_usd"] is None
    assert (c["fallback_days"], c["fallback_rate"], c["fallback_reasons"]) == (0, 0.0, {})
    assert c["notice"] == "离线模拟响应，不计入真实模型成绩"

    events = _events(run_dir)
    meta = next(e for e in events if e["type"] == "run_meta")
    assert meta["agent"]["C"]["is_real_model"] is False
    decisions = [e for e in events if e["type"] == "decision" and e["strategy"] == "C"]
    assert len(decisions) == 29
    assert all(e["agent_mode"] == "mock" and e["is_real_model"] is False and e["fallback"] is False for e in decisions)
    tr = decisions[7]["proposal"]["trace"]  # day 8
    assert [t["name"] for t in tr["tool_calls"]] == ["forecast_sales", "quote_order"]
    rows = list(csv.DictReader((run_dir / "daily.csv").open(encoding="utf-8")))
    assert len(rows) == 90 and {r["cash_check"] for r in rows} == {"ok"}


def test_adding_c_does_not_change_a_or_b_results_or_formats(tmp_path):
    _run_cli(["run", "--seed", "42", "--days", "30", "--strategies", "A", "B", "--out-dir", str(tmp_path / "ab")])
    _run_cli(["run", "--seed", "42", "--days", "30", "--strategies", "A", "B", "C", "--out-dir", str(tmp_path / "abc")])
    ab, abc = tmp_path / "ab" / "demo_seed42_days30", tmp_path / "abc" / "demo_seed42_days30"

    s_ab, s_abc = _summary(ab), _summary(abc)
    assert s_ab["strategies"]["A"] == s_abc["strategies"]["A"] and s_ab["strategies"]["B"] == s_abc["strategies"]["B"]
    assert "agent" not in s_ab and "not_applicable_in_m1" in s_ab  # M1 format untouched for rule-only runs
    assert "agent" not in next(e for e in _events(ab) if e["type"] == "run_meta")

    def rows(d, keep):
        return [r for r in csv.DictReader((d / "daily.csv").open(encoding="utf-8")) if r["strategy"] in keep]

    assert rows(ab, "AB") == rows(abc, "AB")
    assert [e for e in _events(ab) if e.get("strategy") in ("A", "B") and e["type"] != "summary"] == \
           [e for e in _events(abc) if e.get("strategy") in ("A", "B") and e["type"] != "summary"]


def test_agent_runs_are_byte_reproducible(tmp_path):
    for profile in ("valid", "fault"):
        runs = []
        for tag in ("x", "y"):
            argv = ["run", "--seed", "42", "--days", "30", "--strategies", "B", "C", "--mock-profile", profile,
                    "--out-dir", str(tmp_path / f"{profile}{tag}")]
            assert _run_cli(argv)[0] == 0
            d = tmp_path / f"{profile}{tag}" / "demo_seed42_days30"
            runs.append({n: (d / n).read_bytes() for n in FILES})
        assert runs[0] == runs[1]


# ------------------------------------------------------------- fault demo + replay
def test_fault_demo_replay_shows_a_valid_order_and_an_illegal_fallback_order(tmp_path):
    rc, out, _ = _run_cli(["run", "--seed", "42", "--days", "10", "--strategies", "B", "C", "--mock-profile", "fault",
                           "--out-dir", str(tmp_path)])
    assert rc == 0 and "fallback_days=6/9" in out and "model_id=mock-fault" in out
    run_dir = tmp_path / "demo_seed42_days10"

    valid = _replay(run_dir, 1, 1, ["C"])
    assert "调用 forecast_sales" in valid and "调用 quote_order" in valid and "✓ 校验通过" in valid
    assert "fallback=false" in valid and "已接受" in valid

    fixed = _replay(run_dir, 2, 2, ["C"])
    assert "✗ 校验失败[business]" in fixed and "exceeds_max_units:onigiri" in fixed and "insufficient_cash" in fixed
    assert "校验通过(纠错后修复)" in fixed and "fallback=false" in fixed

    fallback = _replay(run_dir, 4, 4, ["C"])
    assert "纠错后仍不合规" in fallback and "已回退到策略 B" in fallback
    assert "fallback=true fallback_reason=validation_failed_after_retry" in fallback

    for day, reason in ((5, "timeout"), (6, "api_error"), (7, "schema_error"), (8, "invalid_json"), (9, "max_turns_exceeded")):
        assert f"fallback_reason={reason}" in _replay(run_dir, day, day, ["C"]), (day, reason)

    events = _events(run_dir)
    c_events = {e["day"]: e for e in events if e["type"] == "decision" and e["strategy"] == "C"}
    assert c_events[4]["fallback"] is True and c_events[4]["fallback_reason"] == "validation_failed_after_retry"
    assert c_events[4]["order_result"]["accepted"] is True  # the fallback (B) order is what reached the engine
    assert c_events[2]["fallback"] is False


def test_custom_fault_plan_and_budget_via_cli(tmp_path):
    rc, out, _ = _run_cli(["run", "--seed", "42", "--days", "6", "--strategies", "C", "--mock-profile", "fault",
                           "--fault-plan", "1:timeout,3:invalid_order_fixed", "--out-dir", str(tmp_path)])
    assert rc == 0
    c = _summary(tmp_path / "demo_seed42_days6")["agent"]["C"]
    assert c["fallback_reasons"] == {"timeout": 1} and (c["corrections_used"], c["corrections_succeeded"]) == (1, 1)

    rc, out, _ = _run_cli(["run", "--seed", "42", "--days", "6", "--strategies", "C", "--max-requests", "5",
                           "--out-dir", str(tmp_path / "cap")])
    c = _summary(tmp_path / "cap" / "demo_seed42_days6")["agent"]["C"]
    assert rc == 0 and c["total_requests"] == 5 and c["fallback_reasons"] == {"request_budget_exhausted": 4}
    assert "total_requests=5/5" in out


def test_replay_of_a_valid_run_shows_the_full_trajectory_for_days_8_to_10(tmp_path):
    _run_cli(["run", "--seed", "42", "--days", "30", "--strategies", "B", "C", "--out-dir", str(tmp_path)])
    out = _replay(tmp_path / "demo_seed42_days30", 8, 10, ["C"])
    assert out.count("调用 forecast_sales") == 3 and out.count("调用 quote_order") == 3
    assert "N002(canteen_closure第9-10天)" in out and "已撤回 N001" in out
    assert "离线模拟响应,不计入真实模型成绩" in out


# --------------------------------------------------------------- live is gated
def test_live_without_a_key_exits_with_an_error_and_never_runs(tmp_path):
    err = _fail_cli(["run", "--strategies", "B", "C", "--agent-mode", "live", "--out-dir", str(tmp_path)])
    assert "LLM_API_KEY" in err and "LLM_MODEL" in err
    assert list(tmp_path.iterdir()) == []  # nothing was simulated or written
    err = _fail_cli(["run", "--strategies", "C", "--agent-mode", "live", "--out-dir", str(tmp_path)],
                    env={"LLM_API_KEY": FAKE_KEY})
    assert "LLM_MODEL" in err and FAKE_KEY not in err


def test_invalid_agent_options_are_rejected(tmp_path):
    out = str(tmp_path)
    assert "only apply together with strategy C" in _fail_cli(["run", "--strategies", "A", "B", "--agent-mode", "live", "--out-dir", out], LIVE_ENV)
    assert "only apply" in _fail_cli(["run", "--strategies", "B", "--mock-profile", "fault", "--out-dir", out])
    assert "mock" in _fail_cli(["run", "--strategies", "C", "--agent-mode", "live", "--mock-profile", "fault", "--out-dir", out], LIVE_ENV)
    assert "--mock-profile fault" in _fail_cli(["run", "--strategies", "C", "--fault-plan", "2:timeout", "--out-dir", out])
    assert "unknown fault kind" in _fail_cli(["run", "--strategies", "C", "--mock-profile", "fault", "--fault-plan", "2:boom", "--out-dir", out])
    assert "--max-requests" in _fail_cli(["run", "--strategies", "C", "--max-requests", "0", "--out-dir", out])
    assert "--request-timeout" in _fail_cli(["run", "--strategies", "C", "--request-timeout", "0", "--out-dir", out])
    assert "unknown strategy" in _fail_cli(["run", "--strategies", "Z", "--out-dir", out])


def test_live_run_with_an_injected_transport_is_labelled_real_and_leaks_no_key(tmp_path):
    transport = fake_llm_transport(fail_days=(3,), echo=FAKE_KEY)
    rc, out, err = _run_cli(
        ["run", "--seed", "42", "--days", "8", "--strategies", "B", "C", "--agent-mode", "live",
         "--max-requests", "90", "--request-timeout", "7", "--out-dir", str(tmp_path)],
        env=LIVE_ENV, transport=transport,
    )
    assert rc == 0
    assert "agent_mode=live" in out and "is_real_model=true" in out and "model_id=test-model" in out
    assert "离线模拟响应" not in out and "真实模型调用" in out and "策略 C(live)" in out
    assert "密钥泄漏检查: 未发现密钥" in out and "fallback_reasons={\"api_error\": 1}" in out
    assert all(call["timeout_s"] == 7 for call in transport.calls)

    run_dir = tmp_path / "demo_seed42_days8"
    c = _summary(run_dir)["agent"]["C"]
    assert (c["agent_mode"], c["is_real_model"], c["model_id"]) == ("live", True, "test-model")
    assert c["tokens_estimated"] is False and c["fallback_days"] == 1 and c["total_requests"] == len(transport.calls)

    blobs = [out, err] + [(run_dir / n).read_text(encoding="utf-8") for n in FILES]
    for blob in blobs:
        assert FAKE_KEY not in blob
    assert "REDACTED" in (run_dir / "replay.jsonl").read_text(encoding="utf-8")


def test_live_request_cap_is_enforced(tmp_path):
    transport = fake_llm_transport()
    rc, out, _ = _run_cli(["run", "--seed", "42", "--days", "8", "--strategies", "C", "--agent-mode", "live",
                           "--max-requests", "5", "--out-dir", str(tmp_path)], env=LIVE_ENV, transport=transport)
    assert rc == 0 and len(transport.calls) == 5
    assert _summary(tmp_path / "demo_seed42_days8")["agent"]["C"]["fallback_reasons"] == {"request_budget_exhausted": 6}


def test_mock_runs_never_contain_environment_secrets(tmp_path):
    env = {"LLM_API_KEY": FAKE_KEY, "OPENAI_API_KEY": "sk-other-FAKE-9876543210"}
    rc, out, err = _run_cli(["run", "--seed", "42", "--days", "10", "--strategies", "B", "C", "--mock-profile", "fault",
                             "--out-dir", str(tmp_path)], env=env)
    assert rc == 0
    d = tmp_path / "demo_seed42_days10"
    text = out + err + "".join((d / n).read_text(encoding="utf-8") for n in FILES) + _replay(d, 1, 9)
    assert FAKE_KEY not in text and "sk-other-FAKE" not in text


def test_output_scan_redacts_a_key_that_slipped_into_a_file(tmp_path):
    (tmp_path / "daily.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (tmp_path / "summary.json").write_text("{}", encoding="utf-8")
    (tmp_path / "replay.jsonl").write_text(f'{{"x": "Bearer {FAKE_KEY}"}}\n', encoding="utf-8")
    assert _scan_outputs(tmp_path, [FAKE_KEY]) == ["replay.jsonl"]
    assert FAKE_KEY not in (tmp_path / "replay.jsonl").read_text(encoding="utf-8")
    assert _scan_outputs(tmp_path, [FAKE_KEY]) == []
