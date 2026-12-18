"""M3 - `python -m economy inspect-diff`: day-by-day attribution of one episode."""

from __future__ import annotations

import contextlib
import csv
import io
import json

import pytest

from economy.cli import main, run_experiment
from economy.inspect_diff import DiffError, compute_diff, render_diff
from tests.helpers import BiasedMockAdapter

SKUS = ("onigiri", "bread", "water")


def _cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(argv, {})
    return rc, out.getvalue(), err.getvalue()


def _cli_fails(argv):
    out, err = io.StringIO(), io.StringIO()
    with pytest.raises(SystemExit) as exc:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main(argv, {})
    assert exc.value.code == 2
    return err.getvalue()


def _oracle(episode_dir, base, target):
    """Independent re-computation straight from daily.csv (no inspect_diff code)."""
    rows = {}
    with (episode_dir / "daily.csv").open(encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            rows[(r["strategy"], int(r["day"]))] = r
    out = {}
    for day in sorted({d for (_, d) in rows}):
        net = lambda name: int(rows[(name, day)]["revenue_cents"]) - int(rows[(name, day)]["order_cost_cents"])  # noqa: E731
        out[day] = net(target) - net(base)
    return out


def _summary_net(episode_dir, name):
    return json.loads((episode_dir / "summary.json").read_text(encoding="utf-8"))["strategies"][name]["net_profit_cents"]


# ------------------------------------------------------------ A vs B (demo, seed 42)
def test_a_vs_b_reconciles_with_the_final_net_profit_difference(tmp_path):
    d, _ = run_experiment("demo", 42, 30, ["A", "B", "C"], tmp_path)
    res = compute_diff(d, "A", "B", top=5)
    gap = _summary_net(d, "B") - _summary_net(d, "A")
    assert res["net_profit_diff_cents"] == gap and gap != 0
    assert res["sum_daily_net_cashflow_diff_cents"] == gap and res["reconciled"] is True
    oracle = _oracle(d, "A", "B")
    assert sum(oracle.values()) == gap  # the oracle agrees: per-day net cash flow differences sum to the profit gap
    assert (res["base"], res["target"], res["days"], res["scenario"], res["seed"]) == ("A", "B", 30, "demo", 42)
    assert res["is_real_model"] is None  # B is a rule strategy, no model behind it


def test_top_days_are_the_most_adverse_days_in_ascending_order(tmp_path):
    d, _ = run_experiment("demo", 42, 30, ["A", "B"], tmp_path)
    oracle = _oracle(d, "A", "B")
    expected = sorted((day for day, v in oracle.items() if v < 0), key=lambda day: (oracle[day], day))
    for top in (1, 3, 5, 40):
        res = compute_diff(d, "A", "B", top=top)
        got = [rec["day"] for rec in res["top_days"]]
        assert got == expected[:top]
        assert [rec["diff"]["net_cashflow_cents"] for rec in res["top_days"]] == [oracle[x] for x in got]
        assert all(v < 0 for v in (rec["diff"]["net_cashflow_cents"] for rec in res["top_days"]))
    assert res["adverse_day_count"] == len(expected)


def test_a_vs_b_chain_announcement_to_order_to_next_day_on_day_8(tmp_path):
    d, _ = run_experiment("demo", 42, 30, ["A", "B"], tmp_path)
    res = compute_diff(d, "A", "B", top=30)
    assert 8 in res["order_diff_days"]  # day 8: N002 (canteen closure) is announced; B reacts, A cannot
    day8 = next(r for r in res["top_days"] if r["day"] == 8)  # B buys more -> a negative purchase-day cash flow
    assert [a["id"] for a in day8["new_announcements"]] == ["N002"]
    assert day8["order_base"] == {"onigiri": 20, "bread": 10, "water": 22}
    assert day8["order_target"] == {"onigiri": 26, "bread": 14, "water": 22}
    assert day8["order_diff"] == {"onigiri": 6, "bread": 4, "water": 0}
    assert day8["target_decision"]["cited_announcement_ids"] == ["N002"] and day8["base_decision"]["cited_announcement_ids"] == []
    assert day8["diff"]["order_cost_cents"] == 6 * 300 + 4 * 400 and day8["diff"]["revenue_cents"] == 0
    assert day8["next_day"]["day"] == 9
    oracle = _oracle(d, "A", "B")
    assert day8["diff"]["net_cashflow_cents"] == oracle[8] and day8["next_day"]["net_cashflow_cents"] == oracle[9]


# -------------------------------------------------------------- B vs C (non-trivial)
def test_b_vs_c_with_a_deviating_model_reconciles_and_shows_agent_details(tmp_path):
    d, eps = run_experiment("sudden_closure", 101, 30, ["A", "B", "C"], tmp_path, adapter=BiasedMockAdapter(pct=135))
    res = compute_diff(d, "B", "C", top=5)
    gap = _summary_net(d, "C") - _summary_net(d, "B")
    assert gap != 0 and res["net_profit_diff_cents"] == gap
    assert res["sum_daily_net_cashflow_diff_cents"] == gap and res["reconciled"] is True
    oracle = _oracle(d, "B", "C")
    expected = sorted((day for day, v in oracle.items() if v < 0), key=lambda day: (oracle[day], day))
    assert [r["day"] for r in res["top_days"]] == expected[:5]
    assert (res["agent_mode"], res["is_real_model"]) == ("mock", False)
    assert len(res["order_diff_days"]) >= 20 and res["target_fallback_days"] == [] and res["target_correction_days"] == []
    top = res["top_days"][0]
    agent = top["target_decision"]["agent"]
    assert [c["name"] for c in agent["tool_calls"]] == ["forecast_sales", "quote_order"]
    assert agent["fallback"] is False and agent["final_source"] == "model" and agent["requests_used_today"] == 3
    assert top["diff"]["net_cashflow_cents"] == oracle[top["day"]] < 0
    assert top["base_decision"]["agent"] is None  # B has no model


def test_b_vs_c_when_c_equals_b_has_no_adverse_days_and_says_so(tmp_path):
    d, _ = run_experiment("steady", 101, 30, ["B", "C"], tmp_path)
    res = compute_diff(d, "B", "C")
    assert res["net_profit_diff_cents"] == 0 and res["reconciled"] and res["top_days"] == [] and res["adverse_day_count"] == 0
    assert res["order_diff_days"] == []
    text = render_diff(res)
    assert "没有 target 相对 base 现金流更差的日子" in text and "离线模拟响应，不计入真实模型成绩" in text


def test_fault_run_flags_fallback_and_correction_days(tmp_path):
    out = tmp_path / "f"
    rc, _, _ = _cli(["run", "--seed", "42", "--days", "12", "--strategies", "B", "C", "--mock-profile", "fault", "--out-dir", str(out)])
    assert rc == 0
    res = compute_diff(out / "demo_seed42_days12", "B", "C")
    assert res["target_fallback_days"] == [4, 5, 6, 7, 8, 9]
    assert res["target_correction_days"] == [2, 3, 4, 7, 8]
    assert res["net_profit_diff_cents"] == 0  # repaired / fallen-back days all equal B
    assert "回退到B 6 天 [4, 5, 6, 7, 8, 9]" in render_diff(res)


def test_a_model_that_overorders_on_chosen_days_is_attributed_to_the_first_such_day(tmp_path):
    d, _ = run_experiment("steady", 101, 30, ["B", "C"], tmp_path, adapter=BiasedMockAdapter(pct=160, days=[5, 15]))
    res = compute_diff(d, "B", "C", top=3)
    assert res["order_diff_days"][0] == 5 and 15 in res["order_diff_days"]  # identical until the first deviation
    assert all(_oracle(d, "B", "C")[day] == 0 for day in range(1, 5))
    first = res["top_days"][0]
    assert first["day"] in (5, 15)  # the day the extra purchase is paid
    assert first["order_diff"]["onigiri"] > 0 and first["diff"]["order_cost_cents"] > 0
    assert res["reconciled"]


# ------------------------------------------------------------------------- the CLI
def test_cli_text_and_json_output(tmp_path):
    d, _ = run_experiment("demo", 42, 30, ["A", "B", "C"], tmp_path)
    rc, text, _ = _cli(["inspect-diff", str(d), "--base", "A", "--target", "B", "--top", "3"])
    assert rc == 0
    for needle in ("base=A  target=B", "✓ 等于期末净收益差", "Top 3 最不利分歧日", "#1 第", "#3 第", "净现金流差", "次日(第", "下单差异(target−base)"):
        assert needle in text, needle
    assert "#4 第" not in text
    rc, raw, _ = _cli(["inspect-diff", str(d), "--base", "A", "--target", "B", "--top", "2", "--json"])
    data = json.loads(raw)
    assert rc == 0 and data["reconciled"] is True and len(data["top_days"]) == 2 and data["top"] == 2


def test_cli_defaults_are_base_b_target_c_and_top_5(tmp_path):
    d, _ = run_experiment("sudden_closure", 101, 30, ["B", "C"], tmp_path, adapter=BiasedMockAdapter(pct=135))
    rc, text, _ = _cli(["inspect-diff", str(d)])
    assert rc == 0 and "base=B  target=C" in text and "⚠ 离线模拟响应，不计入真实模型成绩" in text
    assert text.count("\n#") <= 5 and "工具 forecast_sales →" in text and "状态: 纠错=否 回退到B=否" in text


def test_cli_errors_are_clean(tmp_path):
    d, _ = run_experiment("demo", 42, 10, ["A", "B"], tmp_path)
    assert "not found" in _cli_fails(["inspect-diff", str(tmp_path / "nope")])
    assert "strategy 'C' not found" in _cli_fails(["inspect-diff", str(d)])  # default target C is absent here
    assert "must be different" in _cli_fails(["inspect-diff", str(d), "--base", "A", "--target", "A"])
    assert "--top" in _cli_fails(["inspect-diff", str(d), "--base", "A", "--target", "B", "--top", "0"])
    with pytest.raises(DiffError):
        compute_diff(d, "A", "Z")


def test_inconsistent_files_are_detected(tmp_path):
    d, _ = run_experiment("demo", 42, 10, ["A", "B"], tmp_path)
    path = d / "daily.csv"
    text = path.read_text(encoding="utf-8").splitlines()
    head = text[0].split(",")
    i = head.index("revenue_cents")
    cells = text[1].split(",")
    cells[i] = str(int(cells[i]) + 1)
    text[1] = ",".join(cells)
    path.write_text("\n".join(text) + "\n", encoding="utf-8")
    with pytest.raises(DiffError, match="disagree"):
        compute_diff(d, "A", "B")


def test_eval_episode_directories_work_with_inspect_diff(tmp_path):
    rc, _, _ = _cli(["eval", "--scenarios", "retraction_overlap", "--seeds", "101", "--days", "22", "--out-dir", str(tmp_path)])
    assert rc == 0
    ep = tmp_path / "episodes" / "retraction_overlap_seed101_days22"
    for base, target in (("A", "B"), ("B", "C"), ("A", "C")):
        res = compute_diff(ep, base, target)
        assert res["reconciled"] is True
        assert res["net_profit_diff_cents"] == _summary_net(ep, target) - _summary_net(ep, base)
    rc, text, _ = _cli(["inspect-diff", str(ep), "--base", "A", "--target", "B"])
    assert rc == 0 and "inspect-diff" in text and "✓ 等于期末净收益差" in text
