"""M4 - the pure-Python UI data layer (economy/ui_data.py), the committed ``examples/``
and structural guarantees about ``app.py`` (no Streamlit needed except one optional test)."""

from __future__ import annotations

import ast
import csv
import json
import re
import shutil
import tomllib
from pathlib import Path

import pytest

from economy.cli import run_experiment
from economy.evaluation import EvalSettings, run_eval
from economy.inspect_diff import compute_diff
from economy.llm import MockAdapter
from economy.ui_data import (
    MOCK_NOTICE,
    UiDataError,
    agent_steps,
    badge_from_agent,
    cash_curves,
    default_day,
    day_detail,
    discover_experiments,
    display_path,
    eval_episode_options,
    eval_episode_path,
    eval_overview,
    group_experiments,
    is_episode_dir,
    is_eval_dir,
    load_eval,
    load_episode,
    quick_days,
    summary_rows,
    timeline,
    worst_row,
    worst_target,
)
from tests.helpers import BiasedMockAdapter

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
DEMO = EXAMPLES / "demo_seed42_days30_mock"
FAULT = EXAMPLES / "demo_seed42_days10_fault"
EVAL = EXAMPLES / "eval_v1_mock"
SKUS = ("onigiri", "bread", "water")

SECRET_PATTERNS = {
    "openai-style key": re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
    "bearer token": re.compile(r"Bearer\s+[A-Za-z0-9._~+/=\-]{8,}", re.IGNORECASE),
    "aws access key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "key assignment": re.compile(r"(LLM_API_KEY|OPENAI_API_KEY|API_KEY)\s*[=:]\s*[\"']?[A-Za-z0-9_\-]{8,}"),
    "absolute user path": re.compile(r"/Users/|/home/[a-z]|C:\\\\Users"),
}


def _copy(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst)
    return dst


def _patch_json(path: Path, fn) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ------------------------------------------------------------------- discovery
def test_discovers_the_three_committed_examples():
    refs = discover_experiments([EXAMPLES])
    assert [(r.group, r.name, r.kind) for r in refs] == [
        ("examples", "demo_seed42_days10_fault", "episode"),
        ("examples", "demo_seed42_days30_mock", "episode"),
        ("examples", "eval_v1_mock", "eval"),
    ]
    assert [r.kind_label for r in refs] == ["单局回放", "单局回放", "批量评测"]
    assert all(is_episode_dir(r.path) for r in refs if r.kind == "episode")
    assert all(is_eval_dir(r.path) for r in refs if r.kind == "eval")
    assert refs[0].key == "examples/demo_seed42_days10_fault"


def test_default_roots_scan_examples_and_runs_and_group_them(tmp_path):
    examples, runs = tmp_path / "examples", tmp_path / "runs"
    _copy(FAULT, examples / "a_fault")
    _copy(FAULT, runs / "local_fault")
    _copy(FAULT, runs / "nested" / "deep_fault")  # found below an intermediate directory
    _copy(FAULT, runs / "_scratch")  # hidden / scratch directories are ignored
    (runs / "empty_dir").mkdir()
    refs = discover_experiments([examples, runs, tmp_path / "does_not_exist"])
    assert [r.key for r in refs] == ["examples/a_fault", "runs/local_fault", "runs/nested/deep_fault"]
    groups = group_experiments(refs)
    assert list(groups) == ["examples", "runs"] and len(groups["runs"]) == 2


def test_episodes_inside_an_eval_directory_are_not_listed_separately(tmp_path):
    out = tmp_path / "runs" / "my_eval"
    run_eval(_settings(scenarios=("steady",), seeds=(101,), days=6), MockAdapter("valid"), out)
    refs = discover_experiments([tmp_path / "runs"])
    assert [(r.name, r.kind) for r in refs] == [("my_eval", "eval")]
    ed = load_eval(out)
    assert [o["path"].name for o in eval_episode_options(ed)] == ["steady_seed101_days6"]
    assert is_episode_dir(eval_episode_path(ed, ed.rows[0]))


def test_loading_a_non_experiment_directory_is_a_clean_error(tmp_path):
    with pytest.raises(UiDataError):
        load_episode(tmp_path)
    with pytest.raises(UiDataError):
        load_eval(tmp_path)
    bad = _copy(FAULT, tmp_path / "bad")
    (bad / "summary.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(UiDataError, match="summary.json"):
        load_episode(bad)


def test_display_path_is_relative_to_the_repository():
    assert display_path(DEMO) == "examples/demo_seed42_days30_mock"
    assert display_path(Path("/somewhere/else/x")) == "/somewhere/else/x"


# ------------------------------------------------------------ mock vs live badge
def test_committed_examples_are_labelled_mock_never_real():
    for path in (DEMO, FAULT):
        b = load_episode(path).badge
        assert (b.kind, b.is_real_model, b.agent_mode, b.is_real) == ("mock", False, "mock", False)
        assert MOCK_NOTICE in b.headline and "离线模拟响应，不计入真实模型成绩" in b.headline
    assert load_episode(DEMO).badge.model_id == "mock-valid" and load_episode(FAULT).badge.model_id == "mock-fault"
    eb = load_eval(EVAL).badge
    assert (eb.kind, eb.is_real_model, eb.model_id, eb.prompt_version) == ("mock", False, "mock-valid", "c-v1")


def test_a_live_sample_is_recognised_as_real_and_a_mock_sample_is_not_confused_with_it(tmp_path):
    live = _copy(FAULT, tmp_path / "live_like")
    mock = _copy(FAULT, tmp_path / "mock_like")

    def to_live(d):
        d["agent"]["C"].update(agent_mode="live", is_real_model=True, model_id="deepseek-test", notice="真实模型调用")

    _patch_json(live / "summary.json", to_live)
    real, fake = load_episode(live).badge, load_episode(mock).badge
    assert (real.kind, real.is_real_model, real.model_id, real.is_real) == ("real", True, "deepseek-test", True)
    assert "真实模型调用" in real.headline and "离线模拟" not in real.headline
    assert (fake.kind, fake.is_real_model) == ("mock", False) and "离线模拟响应" in fake.headline
    refs = discover_experiments([tmp_path])
    kinds = {r.name: load_episode(r.path).badge.kind for r in refs}
    assert kinds == {"live_like": "real", "mock_like": "mock"}


def test_contradictory_or_missing_mode_fields_are_never_shown_as_real(tmp_path):
    for mode, real in (("live", False), ("mock", True), (None, True), ("live", None), ("live", "true")):
        b = badge_from_agent({"agent_mode": mode, "is_real_model": real, "model_id": "m", "prompt_version": "c-v1"})
        assert b.kind == "unknown" and not b.is_real, (mode, real)
    rules = _copy(FAULT, tmp_path / "rules")
    _patch_json(rules / "summary.json", lambda d: d.pop("agent"))
    assert load_episode(rules).badge.kind == "rules_only"
    assert badge_from_agent(None).kind == "rules_only" and "没有模型调用" in badge_from_agent(None).headline


def test_eval_badge_follows_the_saved_summary(tmp_path):
    out = tmp_path / "e"
    run_eval(_settings(scenarios=("steady",), seeds=(101,), days=6), MockAdapter("valid"), out)
    assert load_eval(out).badge.kind == "mock"
    _patch_json(out / "eval_summary.json", lambda d: d.update(agent_mode="live", is_real_model=True, model_id="qwen-test"))
    ov = eval_overview(load_eval(out))
    assert (ov["badge"].kind, ov["badge"].model_id) == ("real", "qwen-test")
    _patch_json(out / "eval_summary.json", lambda d: d.update(agent_mode="mock", is_real_model=True))
    assert load_eval(out).badge.kind == "unknown"


# ------------------------------------------------------- summary / timeline
def test_summary_rows_keep_store_cash_and_model_figures_apart():
    ep = load_episode(DEMO)
    rows = {r["strategy"]: r for r in summary_rows(ep)}
    assert list(rows) == ["A", "B", "C"]
    s = json.loads((DEMO / "summary.json").read_text(encoding="utf-8"))
    for name, r in rows.items():
        assert r["net_profit_cents"] == s["strategies"][name]["net_profit_cents"]
        assert r["net_profit_cents"] == r["final_cash_cents"] - 100_000
    assert (rows["A"]["net_profit_cents"], rows["B"]["net_profit_cents"], rows["C"]["net_profit_cents"]) == (256_500, 260_300, 260_300)
    assert rows["A"]["has_model"] is False and rows["A"]["requests"] is None and rows["A"]["api_cost_usd"] is None
    c = rows["C"]
    assert c["has_model"] and (c["requests"], c["fallback_days"], c["fallback_rate"], c["api_cost_usd"]) == (87, 0, 0.0, None)
    assert c["tokens_estimated"] is True and c["total_tokens"] > 0
    assert rows["B"]["unmet_rate"] < rows["A"]["unmet_rate"] and rows["C"]["rejected_orders"] == 0
    fault = {r["strategy"]: r for r in summary_rows(load_episode(FAULT))}
    assert fault["C"]["fallback_days"] == 6 and len(fault["C"]["fallback_reasons"]) == 6 and "A" not in fault


def test_timeline_and_cash_curves_match_the_daily_csv():
    ep = load_episode(DEMO)
    with (DEMO / "daily.csv").open(encoding="utf-8", newline="") as fh:
        raw = [r for r in csv.DictReader(fh) if r["strategy"] == "B"]
    tl = timeline(ep, "B")
    assert len(tl) == 30 and [t["day"] for t in tl] == list(range(1, 31))
    assert [t["cash_close_cents"] for t in tl] == [int(r["cash_close_cents"]) for r in raw]
    d8 = tl[7]
    assert (d8["weekday"], d8["is_weekend"]) == ("周一", False) and tl[5]["is_weekend"] and tl[6]["is_weekend"]
    assert d8["unmet_units"] == sum(d8[f"{s}_unmet"] for s in SKUS)
    curves = cash_curves(ep)
    assert set(curves) == {"A", "B", "C"} and curves["B"][-1] == (30, 360_300) and curves["C"] == curves["B"]
    assert cash_curves(ep, ["A"]).keys() == {"A"}
    with pytest.raises(UiDataError):
        timeline(ep, "Z")


# ------------------------------------------------------- demo days 8 / 9 / 10
def test_demo_day_8_announcement_then_closure_order_difference():
    ep = load_episode(DEMO)
    assert (default_day(ep), quick_days(ep)) == (8, [8, 9, 10])
    d = day_detail(ep, 8, base="A", target="B")
    assert (d["day"], d["weekday"], d["is_last_day"]) == (8, "周一", False)
    assert [a["id"] for a in d["new_announcements"]] == ["N002"] and "食堂" in d["new_announcements"][0]["title"]
    assert [a["id"] for a in d["visible_announcements"]] == ["N001", "N002"]
    s = d["strategies"]
    assert s["A"]["order"] == {"onigiri": 20, "bread": 10, "water": 22}
    assert s["B"]["order"] == s["C"]["order"] == {"onigiri": 26, "bread": 14, "water": 22}
    assert s["B"]["cited_announcement_ids"] == ["N002"] and s["A"]["cited_announcement_ids"] == []
    assert s["A"]["agent"] is None and s["B"]["agent"] is None
    assert s["A"]["cash_before_cents"] == 156_100 and all(b["expiry_day"] >= 8 for b in s["A"]["inventory"])
    cmp = d["comparison"]
    assert cmp["order_diff"] == {"onigiri": 6, "bread": 4, "water": 0} and cmp["order_differs"]
    assert cmp["next_day"]["day"] == 9 and cmp["diff"]["order_cost_cents"] == 6 * 300 + 4 * 400
    assert s["B"]["outcome"]["cash_close_cents"] == cmp["target"]["cash_close_cents"]


def test_demo_day_9_retraction_and_agent_trace_for_c():
    ep = load_episode(DEMO)
    d = day_detail(ep, 9)
    assert [a["id"] for a in d["new_announcements"]] == ["N003"]
    assert d["new_announcements"][0]["retracts_id"] == "N001"
    c = d["strategies"]["C"]["agent"]
    assert [t["name"] for t in c["tool_calls"]] == ["forecast_sales", "quote_order"]
    forecast = c["tool_calls"][0]["result"]["announcement_hints"]
    assert forecast["retracted_announcement_ids"] == ["N001"]  # sports meet retracted, closure kept
    assert [e["announcement_id"] for e in forecast["effects"]] == ["N002"]
    assert c["tool_calls"][1]["result"]["valid"] is True and c["fallback"] is False and c["final_source"] == "model"
    assert (c["agent_mode"], c["is_real_model"], c["prompt_version"], c["requests_used_today"]) == ("mock", False, "c-v1", 3)
    assert d["strategies"]["B"]["order"] == d["strategies"]["C"]["order"] == {"onigiri": 26, "bread": 14, "water": 24}
    assert d["strategies"]["A"]["order"] == {"onigiri": 20, "bread": 10, "water": 24}
    assert d["comparison"]["diff"]["net_cashflow_cents"] == 0  # mock C == B


def test_demo_day_10_and_the_last_day_and_bad_days():
    ep = load_episode(DEMO)
    d = day_detail(ep, 10)
    assert d["new_announcements"] == [] and d["weekday"] == "周三"
    assert d["strategies"]["A"]["order"] == {"onigiri": 20, "bread": 14, "water": 24}
    assert d["strategies"]["B"]["order"] == {"onigiri": 20, "bread": 14, "water": 24}
    last = day_detail(ep, 30)
    assert last["is_last_day"] and all(v["order"] is None and not v["has_decision"] for v in last["strategies"].values())
    assert last["strategies"]["B"]["outcome"] is not None
    for bad in (0, 31):
        with pytest.raises(UiDataError):
            day_detail(ep, bad)


def test_day_outcomes_match_the_daily_csv_for_every_strategy_and_sku():
    ep = load_episode(DEMO)
    for day in (3, 8, 10, 29):
        d = day_detail(ep, day)
        for name, v in d["strategies"].items():
            row = ep.rows[name][day]
            assert v["outcome"]["revenue_cents"] == row["revenue_cents"] and v["outcome"]["cash_close_cents"] == row["cash_close_cents"]
            for s in SKUS:
                assert v["outcome"]["per_sku"][s]["demand"] == row[f"{s}_demand"]
                assert v["outcome"]["per_sku"][s]["sold"] == row[f"{s}_sold"]


# ----------------------------------------------------------- fault example
def test_fault_day_2_shows_a_failed_check_then_a_repair():
    ep = load_episode(FAULT)
    assert default_day(ep) == 2 and quick_days(ep) == [8, 9, 10]  # opens on the first correction day; demo shortcuts stay
    a = day_detail(ep, 2)["strategies"]["C"]["agent"]
    assert (a["fallback"], a["fallback_reason"], a["correction_used"], a["requests_used_today"]) == (False, None, True, 3)
    status = [s["status"] for s in a["steps"]]
    titles = [s["title"] for s in a["steps"]]
    assert status == ["ok", "info", "fail", "info", "ok", "ok"]
    assert "校验失败 [business]" in titles[2] and "发送纠错请求" in titles[2] and "纠错后修复" in titles[4]
    assert "exceeds_max_units:onigiri" in a["steps"][2]["text"] and "insufficient_cash" in a["steps"][2]["text"]
    assert [v["ok"] for v in a["validation_attempts"]] == [False, True]
    order = day_detail(ep, 2)["strategies"]["C"]
    assert order["order"] == day_detail(ep, 2)["strategies"]["B"]["order"] and order["order_result"]["accepted"] is True


def test_fault_day_4_falls_back_to_b_and_the_other_days_have_their_reasons():
    ep = load_episode(FAULT)
    d = day_detail(ep, 4)
    c = d["strategies"]["C"]
    a = c["agent"]
    assert (a["fallback"], a["fallback_reason"], a["final_source"]) == (True, "validation_failed_after_retry", "strategy_B_fallback")
    assert c["order"] == d["strategies"]["B"]["order"] and c["rationale"].startswith("C回退到B(validation_failed_after_retry)")
    assert [s["status"] for s in a["steps"]][-1] == "fail" and "已回退到策略 B" in a["steps"][-1]["title"]
    assert "纠错后仍不合规" in a["steps"][4]["title"] and c["order_result"]["accepted"] is True
    expected = {5: "timeout", 6: "api_error", 7: "schema_error", 8: "invalid_json", 9: "max_turns_exceeded"}
    for day, reason in expected.items():
        assert day_detail(ep, day)["strategies"]["C"]["agent"]["fallback_reason"] == reason, day
    assert [s["status"] for s in day_detail(ep, 5)["strategies"]["C"]["agent"]["steps"]][1] == "fail"  # the timeout itself
    assert day_detail(ep, 10)["strategies"]["C"]["agent"] is None  # last day of a 10-day episode: no decision
    assert day_detail(ep, 3)["strategies"]["C"]["agent"]["correction_used"] is True  # invalid_json repaired


def test_agent_steps_are_pure_data_derived_from_the_trace():
    ep = load_episode(FAULT)
    trace = ep.decisions[("C", 4)]["proposal"]["trace"]
    steps = agent_steps(trace)
    assert steps == agent_steps(trace) and all(set(s) == {"status", "title", "text"} for s in steps)
    assert json.dumps(steps, ensure_ascii=False)


# --------------------------------------------------------------- eval overview
def test_eval_overview_lists_every_episode_and_the_worst_one_exactly():
    ed = load_eval(EVAL)
    ov = eval_overview(ed)
    assert ov["episodes"] == len(ov["rows"]) == 9 and ov["suite"] == "eval_v1" and ov["frozen_suite_complete"] is True
    assert [(r["scenario"], r["seed"]) for r in ov["rows"]] == [(sc, sd) for sc in ("steady", "sudden_closure", "retraction_overlap") for sd in (101, 102, 103)]
    assert ov["c_minus_b_all_cents"] == [r["c_minus_b_cents"] for r in ov["rows"]] == json.loads((EVAL / "eval_summary.json").read_text(encoding="utf-8"))["c_minus_b_all_cents"]
    assert (ov["wins"], ov["ties"], ov["losses"]) == (0, 9, 0) and ov["wins"] + ov["ties"] + ov["losses"] == 9
    assert ov["badge"].kind == "mock" and "不计入真实模型成绩" in ov["disclaimer"] and "不宣称统计显著" in ov["disclaimer"]
    assert {r["is_real_model"] for r in ov["rows"]} == {False} and {r["c_system_label"] for r in ov["rows"]} == {"Agent+回退"}
    assert [g["scenario"] for g in ov["by_scenario"]] == ["steady", "sudden_closure", "retraction_overlap"]
    assert all(g["episodes"] == 3 and len(g["c_minus_b_all_cents"]) == 3 for g in ov["by_scenario"])
    w = ov["worst"]
    assert w["row"] == worst_row(ed) and (w["row"]["scenario"], w["row"]["seed"]) == ("steady", 101)
    assert w["row"]["c_minus_b_cents"] == min(ov["c_minus_b_all_cents"]) == 0
    assert w["day"] is None and w["top_days"] == []  # mock C == B: no adverse day exists
    assert ov["worst_commands"]["inspect"].startswith("python -m economy inspect-diff examples/eval_v1_mock/episodes/steady_seed101_days30")
    assert ov["model_api"]["total_requests"] == 783 and ov["fallback_rate"] == 0.0 and ov["fallback_days"] == 0
    for opt in eval_episode_options(ed):
        assert is_episode_dir(opt["path"]) and load_episode(opt["path"]).badge.kind == "mock"


def _settings(**kw):
    base = dict(suite="eval_v1", scenarios=("steady", "sudden_closure", "retraction_overlap"), seeds=(101, 102, 103), days=30,
                strategies=("A", "B", "C"), agent_mode="mock", max_requests=900)
    base.update(kw)
    return EvalSettings(**base)


def test_worst_episode_and_its_most_adverse_day_for_a_nontrivial_evaluation(tmp_path):
    out = tmp_path / "biased"
    run_eval(_settings(days=14), BiasedMockAdapter(pct=135), out)
    ed = load_eval(out)
    ov = eval_overview(ed)
    diffs = ov["c_minus_b_all_cents"]
    assert len(set(diffs)) > 1 and ov["wins"] + ov["ties"] + ov["losses"] == 9
    assert (ov["wins"], ov["losses"]) == (sum(d > 0 for d in diffs), sum(d < 0 for d in diffs))
    wt = worst_target(ed)
    assert wt["row"]["c_minus_b_cents"] == min(diffs) and wt["row"] == worst_row(ed)
    direct = compute_diff(eval_episode_path(ed, wt["row"]), "B", "C", top=5)
    assert wt["top_days"] == direct["top_days"]
    if min(diffs) < 0:
        assert wt["day"] == direct["top_days"][0]["day"] and direct["top_days"][0]["diff"]["net_cashflow_cents"] < 0
        ep = load_episode(wt["episode_path"])
        d = day_detail(ep, wt["day"])
        assert d["comparison"]["diff"]["net_cashflow_cents"] == direct["top_days"][0]["diff"]["net_cashflow_cents"]
        assert d["strategies"]["C"]["agent"]["final_source"] == "model"
    # the table keeps the losing episodes: nothing is filtered out
    assert [r["c_minus_b_cents"] for r in ov["rows"]] == diffs and any(d < 0 for d in diffs) == (ov["losses"] > 0)
    assert (ov["badge"].kind, ov["badge"].model_id) == ("mock", "mock-biased")


# -------------------------------------------- examples are real, reproducible output
def test_examples_are_exactly_what_the_cli_produces(tmp_path):
    d1, _ = run_experiment("demo", 42, 30, ["A", "B", "C"], tmp_path / "a")
    d2, _ = run_experiment("demo", 42, 10, ["B", "C"], tmp_path / "b", adapter=MockAdapter("fault"))
    for fresh, saved in ((d1, DEMO), (d2, FAULT)):
        for name in ("daily.csv", "replay.jsonl", "summary.json"):
            assert (fresh / name).read_bytes() == (saved / name).read_bytes(), (saved.name, name)


def test_eval_example_matches_a_fresh_offline_evaluation(tmp_path):
    out = tmp_path / "e"
    run_eval(_settings(), MockAdapter("valid"), out)
    assert (out / "eval_results.csv").read_bytes() == (EVAL / "eval_results.csv").read_bytes()
    for ep in sorted((EVAL / "episodes").iterdir()):
        for name in ("daily.csv", "replay.jsonl", "summary.json"):
            assert (out / "episodes" / ep.name / name).read_bytes() == (ep / name).read_bytes(), (ep.name, name)


# --------------------------------------------------- examples hygiene (no secrets)
def test_examples_contain_no_secret_shaped_text_and_every_file_parses():
    files = sorted(p for p in EXAMPLES.rglob("*") if p.is_file())
    assert len(files) >= 3 * 3 + 3  # 2 episodes + 9 eval episodes (3 files each) + eval files
    for path in files:
        text = path.read_text(encoding="utf-8")
        for label, pat in SECRET_PATTERNS.items():
            assert not pat.search(text), f"{label} in {path.relative_to(ROOT)}"
        if path.suffix == ".json":
            json.loads(text)
        elif path.suffix == ".jsonl":
            lines = [l for l in text.splitlines() if l.strip()]
            assert lines and all(isinstance(json.loads(l), dict) for l in lines)
        elif path.suffix == ".csv":
            rows = list(csv.reader(text.splitlines()))
            assert len(rows) > 1 and {len(r) for r in rows} == {len(rows[0])}, path.name
    names = {p.name for p in files}
    assert {"eval_summary.json", "eval_results.csv", "eval_report.md", "daily.csv", "replay.jsonl", "summary.json"} <= names


def test_every_example_is_explicitly_an_offline_simulation():
    for d in (DEMO, FAULT):
        agent = json.loads((d / "summary.json").read_text(encoding="utf-8"))["agent"]["C"]
        assert (agent["agent_mode"], agent["is_real_model"], agent["notice"]) == ("mock", False, "离线模拟响应，不计入真实模型成绩")
    s = json.loads((EVAL / "eval_summary.json").read_text(encoding="utf-8"))
    assert (s["agent_mode"], s["is_real_model"]) == ("mock", False) and "离线模拟响应，不计入真实模型成绩" in s["disclaimer"]
    assert "离线模拟响应，不计入真实模型成绩" in (EVAL / "eval_report.md").read_text(encoding="utf-8")
    for ep in (EVAL / "episodes").iterdir():
        agent = json.loads((ep / "summary.json").read_text(encoding="utf-8"))["agent"]["C"]
        assert agent["is_real_model"] is False and agent["agent_mode"] == "mock"


# ---------------------------------------------------- structure: app.py / ui_data
def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_app_py_is_valid_python_and_ui_data_never_imports_streamlit():
    ast.parse((ROOT / "app.py").read_text(encoding="utf-8"), filename="app.py")
    assert not any(m.split(".")[0] == "streamlit" for m in _imports(ROOT / "economy" / "ui_data.py"))
    # no module of the core package depends on the UI
    for path in sorted((ROOT / "economy").rglob("*.py")):
        assert not any(m.split(".")[0] == "streamlit" for m in _imports(path)), path.relative_to(ROOT)


def test_app_is_a_read_only_viewer_with_no_simulation_model_network_or_storage_imports():
    mods = _imports(ROOT / "app.py")
    top = {m.split(".")[0] for m in mods}
    assert "streamlit" in top and "economy.ui_data" in mods
    forbidden_third_party = {"requests", "urllib", "http", "socket", "sqlite3", "subprocess", "openai", "boto3", "psycopg2", "sqlalchemy"}
    assert not (top & forbidden_third_party)
    forbidden_economy = {"economy.cli", "economy.evaluation", "economy.runner", "economy.engine", "economy.llm", "economy.world", "economy.scenarios", "economy.strategies"}
    assert not any(m == f or m.startswith(f + ".") for m in mods for f in forbidden_economy)
    text = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "os.environ" not in text and "getenv" not in text and "API_KEY" not in text  # the page never touches secrets


def test_pyproject_keeps_the_core_free_of_ui_dependencies():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert project["dependencies"] == ["pydantic>=2.5,<3"]
    extras = project["optional-dependencies"]
    assert "streamlit>=1.35" in extras["ui"] and extras["dev"] == ["pytest>=7.4"]
    assert not any("streamlit" in d for d in project["dependencies"] + extras["dev"])


def test_the_streamlit_page_renders_the_offline_examples_without_errors():
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=90).run()
    assert not at.exception, [e.value for e in at.exception]
    shown = [str(w.value) for w in at.warning] + [str(m.value) for m in at.markdown] + [str(i.value) for i in at.info]
    blob = "\n".join(shown)
    assert "合成数据" in blob and "离线模拟响应，不计入真实模型成绩" in blob
    # The offline story pairs today's procurement with tomorrow's outcomes.
    assert "DAY 08 → 09" in blob and "B − A" in blob
    for metric in ("+¥34.00", "+¥28.00", "-4 件", "+6 件"):
        assert metric in blob
    at.slider[0].set_value(30).run()
    assert not at.exception
    assert any("最后一个营业日" in item.value for item in at.info)
    assert not any('class="lab-card"' in item.value for item in at.markdown)
