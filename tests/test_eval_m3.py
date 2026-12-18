"""M3 - batch evaluation (`python -m economy eval`): outputs, statistics, global request
budget, mock/live separation and secret hygiene.  No test touches the network."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import shutil
import tempfile
from pathlib import Path

import pytest

from economy.cli import main, run_experiment
from economy.evaluation import EVAL_COLUMNS, EvalSettings, default_eval_out_dir, run_eval, scan_tree
from economy.llm import MockAdapter
from economy.strategies.c_agent import DEFAULT_PROMPT_VERSION
from tests.helpers import FAKE_KEY, LIVE_ENV, BiasedMockAdapter, fake_llm_transport

SCENARIO_ORDER = ["steady", "sudden_closure", "retraction_overlap"]
_CACHE: dict[str, Path] = {}
_TMP_DIRS: list[str] = []


def _cleanup():
    for d in _TMP_DIRS:
        shutil.rmtree(d, ignore_errors=True)


try:  # best effort: remove the cached full-eval directories when the test process ends
    import atexit

    atexit.register(_cleanup)
except Exception:  # pragma: no cover
    pass


def _cli(argv, env=None, transport=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(argv, {} if env is None else env, transport=transport)
    return rc, out.getvalue(), err.getvalue()


def _cli_fails(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    with pytest.raises(SystemExit) as exc:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main(argv, {} if env is None else env)
    assert exc.value.code == 2
    return err.getvalue()


def _full_eval(kind: str) -> Path:
    """One full 9-episode eval per profile, cached for the whole test session (read-only)."""
    if kind not in _CACHE:
        base = tempfile.mkdtemp(prefix=f"eval_{kind}_")
        _TMP_DIRS.append(base)
        out = Path(base) / "out"
        argv = ["eval", "--out-dir", str(out), "--run-tag", f"test-{kind}"]
        if kind == "fault":
            argv += ["--mock-profile", "fault"]
        rc, _, _ = _cli(argv)
        assert rc == 0
        _CACHE[kind] = out
    return _CACHE[kind]


def _read_csv(path: Path):
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _summary(out: Path):
    return json.loads((out / "eval_summary.json").read_text(encoding="utf-8"))


def _files_text(root: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(root.rglob("*")) if p.is_file())


# --------------------------------------------------------------- full mock/valid eval
def test_full_mock_valid_eval_writes_every_artifact():
    out = _full_eval("valid")
    for name in ("eval_results.csv", "eval_summary.json", "eval_report.md"):
        assert (out / name).stat().st_size > 0, name
    rows = _read_csv(out / "eval_results.csv")
    assert list(rows[0].keys()) == list(EVAL_COLUMNS)
    assert [(r["scenario"], r["seed"]) for r in rows] == [(sc, str(sd)) for sc in SCENARIO_ORDER for sd in (101, 102, 103)]
    assert {r["days"] for r in rows} == {"30"}
    assert {(r["agent_mode"], r["is_real_model"], r["model_id"], r["prompt_version"]) for r in rows} == {("mock", "false", "mock-valid", "c-v1")}
    assert {r["c_system_label"] for r in rows} == {"Agent+回退"}

    dirs = sorted(p.name for p in (out / "episodes").iterdir())
    assert dirs == sorted(f"{sc}_seed{sd}_days30" for sc in SCENARIO_ORDER for sd in (101, 102, 103))
    for d in dirs:
        for f in ("daily.csv", "replay.jsonl", "summary.json"):
            assert (out / "episodes" / d / f).stat().st_size > 0


def test_eval_results_csv_is_consistent_with_each_episode_summary():
    out = _full_eval("valid")
    for r in _read_csv(out / "eval_results.csv"):
        ep = json.loads((out / "episodes" / f"{r['scenario']}_seed{r['seed']}_days30" / "summary.json").read_text(encoding="utf-8"))
        s = ep["strategies"]
        for k in ("a", "b", "c"):
            assert int(r[f"{k}_net_profit_cents"]) == s[k.upper()]["net_profit_cents"]
            assert float(r[f"{k}_unmet_rate"]) == s[k.upper()]["unmet_rate"]
            assert float(r[f"{k}_expired_rate"]) == s[k.upper()]["expired_rate"]
        assert int(r["c_minus_b_cents"]) == s["C"]["net_profit_cents"] - s["B"]["net_profit_cents"]
        assert int(r["c_minus_a_cents"]) == s["C"]["net_profit_cents"] - s["A"]["net_profit_cents"]
        assert int(r["b_terminal_cost_cents"]) == s["B"]["terminal_inventory_cost_cents"]
        assert int(r["c_requests"]) == ep["agent"]["C"]["total_requests"] == 87
        assert int(r["c_total_tokens"]) == ep["agent"]["C"]["total_tokens"] and r["c_api_cost_usd"] == ""
        assert (int(r["c_fallback_days"]), float(r["c_fallback_rate"])) == (0, 0.0)


def test_summary_statistics_cover_every_episode_and_the_worst_one_is_exact():
    out = _full_eval("valid")
    s, rows = _summary(out), _read_csv(out / "eval_results.csv")
    diffs = [int(r["c_minus_b_cents"]) for r in rows]
    assert s["c_minus_b_all_cents"] == diffs and len(diffs) == s["episodes"] == 9
    assert s["wins"] + s["ties"] + s["losses"] == 9
    assert (s["wins"], s["ties"], s["losses"]) == (sum(d > 0 for d in diffs), sum(d == 0 for d in diffs), sum(d < 0 for d in diffs))
    assert s["c_minus_b_mean_cents"] == round(sum(diffs) / 9, 2)
    w = s["worst_episode"]
    i = diffs.index(min(diffs))
    assert (w["scenario"], w["seed"], w["c_minus_b_cents"]) == (rows[i]["scenario"], int(rows[i]["seed"]), min(diffs))
    assert w["episode_dir"].endswith(f"episodes/{rows[i]['scenario']}_seed{rows[i]['seed']}_days30")
    assert w["replay_command"].startswith("python -m economy replay ") and w["inspect_command"].endswith("--base B --target C")
    assert set(s["by_scenario"]) == set(SCENARIO_ORDER)
    for sc, g in s["by_scenario"].items():
        assert g["episodes"] == 3 and len(g["c_minus_b_all_cents"]) == 3 and g["wins"] + g["ties"] + g["losses"] == 3
        assert g["seeds"] == [101, 102, 103]


def test_mock_valid_c_equals_b_and_every_c_decision_day_is_labelled():
    out = _full_eval("valid")
    s = _summary(out)
    assert set(s["c_minus_b_all_cents"]) == {0} and (s["wins"], s["ties"], s["losses"]) == (0, 9, 0)
    assert (s["total_requests"], s["total_tokens"], s["total_api_cost_usd"]) == (9 * 87, s["model_api"]["total_tokens"], None)
    assert s["model_api"]["max_requests"] == 900 and s["model_api"]["budget_used"] == 783
    assert (s["fallback_days"], s["decision_days"], s["overall_fallback_rate"], s["fallback_reasons"]) == (0, 261, 0.0, {})
    assert s["agent_mode"] == "mock" and s["is_real_model"] is False and s["model_id"] == "mock-valid"
    assert s["run_tag"] == "test-valid" and s["frozen_suite_complete"] is True and s["suite"] == "eval_v1"
    assert "离线模拟响应，不计入真实模型成绩" in s["disclaimer"] and "不宣称统计显著" in s["disclaimer"]


def test_every_episode_replay_file_is_replayable_with_the_existing_command():
    out = _full_eval("valid")
    ep = out / "episodes" / "retraction_overlap_seed101_days30"
    rc, text, _ = _cli(["replay", str(ep), "--days", "17", "20", "--strategies", "B", "C"])
    assert rc == 0
    for needle in ("第 18 天", "R001", "R002", "R003", "撤回 R001", "调用 forecast_sales", "fallback=false"):
        assert needle in text, needle


def test_report_markdown_has_all_sections_and_leaves_the_postmortem_blank():
    text = (_full_eval("valid") / "eval_report.md").read_text(encoding="utf-8")
    for needle in ("# Agent Economy Lab · M3 评测报告 · eval_v1 · test-valid", "离线模拟响应，不计入真实模型成绩", "is_real_model: false",
                   "## 1. 配置与元信息", "## 2. 全量明细", "## 3. 按情景统计", "## 4. C 对 B 总览", "## 5. 最差一局",
                   "## 6. 模型 / API 开销", "## 7. 人工失败复盘与改进复测", "## 8. 免责声明", "retest_v1",
                   "python -m economy inspect-diff", "python -m economy replay", "Agent+回退", "不宣称统计显著"):
        assert needle in text, needle
    assert text.count("（待人工填写") >= 3  # blank placeholders, no invented conclusions
    for sc in SCENARIO_ORDER:
        for seed in (101, 102, 103):
            assert f"| {sc} | {seed} |" in text
    assert text.count("\n| ") >= 9 + 3  # detail rows + per-scenario rows


# ------------------------------------------------------------------- mock/fault
def test_full_mock_fault_eval_recovers_or_falls_back_and_books_still_balance():
    out = _full_eval("fault")
    s, rows = _summary(out), _read_csv(out / "eval_results.csv")
    assert len(rows) == 9 and s["config"]["mock_profile"] == "fault" and s["model_id"] == "mock-fault"
    assert {r["c_fallback_days"] for r in rows} == {"6"} and (s["fallback_days"], s["decision_days"]) == (54, 261)
    assert s["overall_fallback_rate"] == round(54 / 261, 6)
    assert s["fallback_reasons"] == {k: 9 for k in ("api_error", "invalid_json", "max_turns_exceeded", "schema_error", "timeout", "validation_failed_after_retry")}
    assert (s["corrections_used"], s["corrections_succeeded"]) == (45, 18)
    assert s["total_requests"] == 9 * 85 <= 900
    assert set(s["c_minus_b_all_cents"]) == {0}  # every repaired or fallen-back day equals B
    for r in rows:
        ep = json.loads((out / "episodes" / f"{r['scenario']}_seed{r['seed']}_days30" / "summary.json").read_text(encoding="utf-8"))
        assert all(v["rejected_orders"] == 0 for v in ep["strategies"].values())  # no illegal order reached the ledger
        assert ep["strategies"]["C"]["final_cash_cents"] >= 0
    assert "离线模拟响应，不计入真实模型成绩" in s["disclaimer"]


# --------------------------------------------------- non-trivial C != B (biased model)
def _settings(**kw):
    base = dict(suite="eval_v1", scenarios=("steady", "sudden_closure", "retraction_overlap"), seeds=(101, 102, 103), days=30,
                strategies=("A", "B", "C"), agent_mode="mock", max_requests=900)
    base.update(kw)
    return EvalSettings(**base)


def test_biased_model_gives_nontrivial_stats_and_the_worst_episode_is_the_true_minimum(tmp_path):
    out = run_eval(_settings(days=14), BiasedMockAdapter(pct=135), tmp_path / "o")
    diffs = [r["c_minus_b_cents"] for r in out.rows]
    assert len(set(diffs)) > 1 and any(d != 0 for d in diffs)
    s = out.summary
    assert s["c_minus_b_all_cents"] == diffs and s["wins"] + s["ties"] + s["losses"] == 9
    assert (s["wins"], s["losses"]) == (sum(d > 0 for d in diffs), sum(d < 0 for d in diffs))
    w = s["worst_episode"]
    assert w["c_minus_b_cents"] == min(diffs)
    idx = diffs.index(min(diffs))
    assert (w["scenario"], w["seed"]) == (out.rows[idx]["scenario"], out.rows[idx]["seed"])
    for r in out.rows:  # C - B in the csv is exactly the difference of the per-episode summaries
        assert r["c_minus_b_cents"] == r["c_net_profit_cents"] - r["b_net_profit_cents"]
        assert r["c_minus_a_cents"] == r["c_net_profit_cents"] - r["a_net_profit_cents"]
    assert s["model_id"] == "mock-biased" and s["is_real_model"] is False
    if min(diffs) < 0:
        assert w["top_divergence_days"] and w["top_divergence_days"][0]["net_cashflow_diff_cents"] < 0
    for g in s["by_scenario"].values():
        assert g["c_minus_b_mean_cents"] == round(sum(g["c_minus_b_all_cents"]) / 3, 2)
        assert g["worst_c_minus_b_cents"] == min(g["c_minus_b_all_cents"])
    report = (tmp_path / "o" / "eval_report.md").read_text(encoding="utf-8")
    assert f"## 5. 最差一局：{w['scenario']} seed={w['seed']}" in report


def test_eval_is_byte_reproducible_in_the_same_directory(tmp_path):
    out = tmp_path / "o"
    settings = _settings(scenarios=("steady", "retraction_overlap"), seeds=(101,), days=10)

    def snapshot():
        return {str(p.relative_to(out)): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()}

    run_eval(settings, MockAdapter("valid"), out)
    first = snapshot()
    run_eval(settings, MockAdapter("valid"), out)
    assert snapshot() == first and len(first) == 3 + 2 * 3


def test_eval_episodes_match_a_standalone_run_of_the_same_scenario_and_seed(tmp_path):
    run_eval(_settings(scenarios=("sudden_closure",), seeds=(102,), days=14), MockAdapter("valid"), tmp_path / "e")
    d, _ = run_experiment("sudden_closure", 102, 14, ["A", "B", "C"], tmp_path / "r")
    ev = tmp_path / "e" / "episodes" / "sudden_closure_seed102_days14"
    assert (ev / "daily.csv").read_bytes() == (d / "daily.csv").read_bytes()  # same world, same initial state, same books


# --------------------------------------------------------- global request budget
def test_global_max_requests_is_shared_across_episodes_and_exhaustion_falls_back_to_b(tmp_path):
    rc, text, _ = _cli(["eval", "--max-requests", "100", "--out-dir", str(tmp_path)])
    assert rc == 0
    s, rows = _summary(tmp_path), _read_csv(tmp_path / "eval_results.csv")
    reqs = [int(r["c_requests"]) for r in rows]
    assert sum(reqs) == s["total_requests"] == s["model_api"]["budget_used"] == 100  # never above the cap
    assert reqs[0] == 87 and reqs[1] == 13 and set(reqs[2:]) == {0}  # the budget is consumed across games
    assert s["fallback_reasons"] == {"request_budget_exhausted": 228} and s["fallback_days"] == 228
    assert set(s["c_minus_b_all_cents"]) == {0}  # after exhaustion C is exactly B
    for r in rows:
        ep = json.loads((tmp_path / "episodes" / f"{r['scenario']}_seed{r['seed']}_days30" / "summary.json").read_text(encoding="utf-8"))
        assert ep["strategies"]["C"]["rejected_orders"] == 0 and ep["agent"]["C"]["max_requests"] == 100
    assert "total_requests=100/100" in text


def test_a_tiny_global_budget_still_completes_all_episodes(tmp_path):
    rc, _, _ = _cli(["eval", "--max-requests", "1", "--days", "6", "--out-dir", str(tmp_path)])
    s = _summary(tmp_path)
    assert rc == 0 and s["total_requests"] == 1 and s["episodes"] == 9
    assert s["fallback_reasons"] == {"request_budget_exhausted": 9 * 5}


# --------------------------------------------------- suites, overrides, validation
def test_short_trial_run_is_flagged_as_a_non_frozen_subset(tmp_path):
    rc, text, _ = _cli(["eval", "--scenarios", "steady", "--seeds", "101", "--days", "10", "--out-dir", str(tmp_path)])
    s = _summary(tmp_path)
    assert rc == 0 and s["episodes"] == 1 and s["frozen_suite_complete"] is False and s["days"] == 10
    assert "自定义子集" in text and "不是完整的冻结评测集" in (tmp_path / "eval_report.md").read_text(encoding="utf-8")
    assert [p.name for p in (tmp_path / "episodes").iterdir()] == ["steady_seed101_days10"]


def test_retest_suite_uses_its_own_seeds_and_default_out_dir_naming(tmp_path):
    rc, text, _ = _cli(["eval", "--suite", "retest_v1", "--days", "6", "--out-dir", str(tmp_path / "x"), "--run-tag", "after"])
    s = _summary(tmp_path / "x")
    assert rc == 0 and s["suite"] == "retest_v1" and s["seeds"] == [201, 202, 203] and s["run_tag"] == "after"
    assert {r["seed"] for r in _read_csv(tmp_path / "x" / "eval_results.csv")} == {"201", "202", "203"}


def test_default_output_directory_is_runs_eval_suite_mode():
    assert default_eval_out_dir("eval_v1", "mock") == Path("runs/eval_eval_v1_mock")
    assert default_eval_out_dir("retest_v1", "live") == Path("runs/eval_retest_v1_live")


def test_seed_sets_are_not_mixed_and_bad_arguments_are_rejected(tmp_path):
    o = ["--out-dir", str(tmp_path)]
    assert "reserved for 'retest_v1'" in _cli_fails(["eval", "--seeds", "201", *o])
    assert "reserved for 'eval_v1'" in _cli_fails(["eval", "--suite", "retest_v1", "--seeds", "101", *o])
    assert "reserved for 'demo'" in _cli_fails(["eval", "--seeds", "42", *o])
    assert "unknown scenario" in _cli_fails(["eval", "--scenarios", "nope", *o])
    assert "both B and C" in _cli_fails(["eval", "--strategies", "A", "B", *o])
    assert "both B and C" in _cli_fails(["eval", "--strategies", "C", *o])
    assert "--max-requests" in _cli_fails(["eval", "--max-requests", "0", *o])
    assert "--request-timeout" in _cli_fails(["eval", "--request-timeout", "0", *o])
    assert "--days" in _cli_fails(["eval", "--days", "1", *o])
    assert "unknown fault kind" in _cli_fails(["eval", "--mock-profile", "fault", "--fault-plan", "2:boom", *o])
    assert "--mock-profile fault" in _cli_fails(["eval", "--fault-plan", "2:timeout", *o])
    assert "invalid choice" in _cli_fails(["eval", "--suite", "eval_v2", *o])
    assert list(tmp_path.iterdir()) == []  # nothing was run or written


# --------------------------------------------------------------- prompt version
def test_prompt_version_defaults_to_the_frozen_c_v1_and_unknown_versions_are_rejected(tmp_path):
    assert DEFAULT_PROMPT_VERSION == "c-v1"
    assert "invalid choice" in _cli_fails(["eval", "--prompt-version", "c-v9", "--out-dir", str(tmp_path)])


# ------------------------------------------------------------------ live gating
def test_live_without_key_errors_out_before_anything_runs(tmp_path):
    err = _cli_fails(["eval", "--agent-mode", "live", "--out-dir", str(tmp_path)])
    assert "LLM_API_KEY" in err and "LLM_MODEL" in err
    assert list(tmp_path.iterdir()) == []
    err = _cli_fails(["eval", "--agent-mode", "live", "--out-dir", str(tmp_path)], env={"LLM_API_KEY": FAKE_KEY})
    assert "LLM_MODEL" in err and FAKE_KEY not in err
    assert "only apply to --agent-mode mock" in _cli_fails(["eval", "--agent-mode", "live", "--mock-profile", "fault", "--out-dir", str(tmp_path)], LIVE_ENV)


def test_live_eval_with_an_injected_transport_is_labelled_real_and_leaks_no_key_anywhere(tmp_path):
    transport = fake_llm_transport(fail_days=(3,), echo=FAKE_KEY, brain=BiasedMockAdapter(pct=130))
    rc, out, err = _cli(
        ["eval", "--agent-mode", "live", "--scenarios", "steady", "sudden_closure", "--seeds", "101", "--days", "8",
         "--max-requests", "60", "--request-timeout", "9", "--run-tag", "live-test", "--out-dir", str(tmp_path)],
        env={**LIVE_ENV, "LLM_PRICE_INPUT_PER_1M": "2", "LLM_PRICE_OUTPUT_PER_1M": "8"}, transport=transport,
    )
    assert rc == 0
    s = _summary(tmp_path)
    assert (s["agent_mode"], s["is_real_model"], s["model_id"], s["run_tag"]) == ("live", True, "test-model", "live-test")
    assert "离线模拟响应" not in s["disclaimer"] and "不宣称统计显著" in s["disclaimer"]
    assert s["total_requests"] == len(transport.calls) <= 60 and all(c["timeout_s"] == 9 for c in transport.calls)
    assert s["fallback_reasons"] == {"api_error": 2}  # day 3 of both episodes
    assert s["total_api_cost_usd"] is not None and s["total_api_cost_usd"] > 0 and s["model_api"]["tokens_estimated"] is False
    assert "密钥泄漏扫描(全部产物): 未发现密钥" in out and "agent_mode=live" in out and "is_real_model=true" in out
    assert any(r["c_minus_b_cents"] != 0 for r in run_rows(tmp_path))  # a real (here: scripted) model can differ from B
    blob = out + err + _files_text(tmp_path)
    assert FAKE_KEY not in blob and "REDACTED" in blob
    assert "ℹ" in out and "离线模拟响应" not in (tmp_path / "eval_report.md").read_text(encoding="utf-8")


def run_rows(root: Path):
    return [{k: (int(v) if k.endswith("_cents") and v != "" else v) for k, v in r.items()} for r in _read_csv(root / "eval_results.csv")]


def test_scan_tree_redacts_a_key_anywhere_in_the_output_tree(tmp_path):
    (tmp_path / "episodes" / "x").mkdir(parents=True)
    (tmp_path / "episodes" / "x" / "replay.jsonl").write_text(f'{{"e": "Bearer {FAKE_KEY}"}}\n', encoding="utf-8")
    (tmp_path / "eval_report.md").write_text(f"key={FAKE_KEY}\n", encoding="utf-8")
    (tmp_path / "eval_results.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    assert scan_tree(tmp_path, [FAKE_KEY]) == ["episodes/x/replay.jsonl", "eval_report.md"]
    assert FAKE_KEY not in _files_text(tmp_path)
    assert scan_tree(tmp_path, [FAKE_KEY]) == []


def test_mock_eval_never_contains_environment_secrets(tmp_path):
    env = {"LLM_API_KEY": FAKE_KEY, "OPENAI_API_KEY": "sk-other-FAKE-9876543210"}
    rc, out, err = _cli(["eval", "--scenarios", "steady", "--seeds", "101", "--days", "8", "--mock-profile", "fault",
                         "--out-dir", str(tmp_path)], env=env)
    assert rc == 0
    blob = out + err + _files_text(tmp_path)
    assert FAKE_KEY not in blob and "sk-other-FAKE" not in blob


def test_resume_reuses_completed_episodes_and_only_runs_missing_ones(tmp_path):
    transport1 = fake_llm_transport(brain=BiasedMockAdapter(pct=120))
    rc1, _, _ = _cli(
        ["eval", "--agent-mode", "live", "--scenarios", "steady", "--seeds", "101", "--days", "6",
         "--max-requests", "60", "--out-dir", str(tmp_path)],
        env=LIVE_ENV, transport=transport1,
    )
    assert rc1 == 0
    first_calls = len(transport1.calls)
    assert first_calls > 0

    transport2 = fake_llm_transport(brain=BiasedMockAdapter(pct=120))
    rc2, _, err2 = _cli(
        ["eval", "--agent-mode", "live", "--scenarios", "steady", "--seeds", "101", "102", "--days", "6",
         "--max-requests", "60", "--resume", "--out-dir", str(tmp_path)],
        env=LIVE_ENV, transport=transport2,
    )
    assert rc2 == 0
    assert "复用已完成局 steady seed=101" in err2
    assert len(transport2.calls) == first_calls  # only seed=102 called the transport
    s = _summary(tmp_path)
    assert s["episodes"] == 2 and s["total_requests"] == 2 * first_calls
    assert s["model_api"]["budget_used"] == 2 * first_calls


def test_resume_does_not_reuse_episode_from_different_model(tmp_path):
    transport1 = fake_llm_transport()
    rc1, _, _ = _cli(
        ["eval", "--agent-mode", "live", "--scenarios", "steady", "--seeds", "101", "--days", "5",
         "--max-requests", "30", "--out-dir", str(tmp_path)],
        env={**LIVE_ENV, "LLM_MODEL": "model-a"}, transport=transport1,
    )
    assert rc1 == 0
    transport2 = fake_llm_transport()
    rc2, _, err2 = _cli(
        ["eval", "--agent-mode", "live", "--scenarios", "steady", "--seeds", "101", "--days", "5",
         "--max-requests", "30", "--resume", "--out-dir", str(tmp_path)],
        env={**LIVE_ENV, "LLM_MODEL": "model-b"}, transport=transport2,
    )
    assert rc2 == 0
    assert "复用已完成局" not in err2
    assert len(transport2.calls) > 0
    assert _summary(tmp_path)["model_id"] == "model-b"
