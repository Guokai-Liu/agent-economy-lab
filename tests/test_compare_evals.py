"""v0.5 - paired before/after comparison of two saved evaluations."""

from __future__ import annotations

import contextlib
import io
import json

import pytest

from economy.cli import main
from economy.compare_evals import CompareError, compare_evaluations, render_compare
from economy.evaluation import EvalSettings, run_eval
from tests.helpers import BiasedMockAdapter


def _settings(*, seeds=(101,), days=6, prompt_version="c-v1"):
    return EvalSettings(
        suite="eval_v1", scenarios=("steady",), seeds=tuple(seeds), days=days,
        strategies=("A", "B", "C"), agent_mode="mock", max_requests=900,
        prompt_version=prompt_version,
    )


def _run(out, *, pct=130, seeds=(101,), days=6, prompt_version="c-v1"):
    return run_eval(_settings(seeds=seeds, days=days, prompt_version=prompt_version), BiasedMockAdapter(pct=pct), out)


def test_compare_pairs_each_episode_and_reports_the_after_minus_before_delta(tmp_path):
    before = _run(tmp_path / "before", pct=85, prompt_version="c-v1")
    after = _run(tmp_path / "after", pct=140, prompt_version="c-v2")
    res = compare_evaluations(tmp_path / "before", tmp_path / "after")
    assert res["schema"] == "eval_compare/v1" and res["episodes_compared"] == 1
    assert (res["before"]["prompt_version"], res["after"]["prompt_version"]) == ("c-v1", "c-v2")
    e = res["episodes"][0]
    b_row, a_row = before.rows[0], after.rows[0]
    assert e["before_c_minus_b_cents"] == b_row["c_minus_b_cents"]
    assert e["after_c_minus_b_cents"] == a_row["c_minus_b_cents"]
    assert e["delta_c_minus_b_cents"] == a_row["c_minus_b_cents"] - b_row["c_minus_b_cents"]
    assert e["delta_c_net_profit_cents"] == a_row["c_net_profit_cents"] - b_row["c_net_profit_cents"]
    assert res["c_minus_b_mean_before_cents"] == round(b_row["c_minus_b_cents"], 2)
    assert res["c_minus_b_mean_after_cents"] == round(a_row["c_minus_b_cents"], 2)
    assert res["improved"] + res["flat"] + res["worse"] == 1
    assert (res["before_total_requests"], res["after_total_requests"]) == (b_row["c_requests"], a_row["c_requests"])
    assert res["before_fallback_days"] == b_row["c_fallback_days"]
    assert res["after_fallback_days"] == a_row["c_fallback_days"]
    assert res["warnings"] == []  # same mock mode/model, different prompt version

    text = render_compare(res)
    for needle in ("eval compare", "before", "after", "ΔC−B", "C−B 均值", "改善/持平/变差", "不宣称统计显著"):
        assert needle in text
    assert "c-v1" in text and "c-v2" in text


def test_compare_cli_accepts_positional_and_flag_forms_and_json(tmp_path, capsys):
    before = _run(tmp_path / "before", pct=100)
    after = _run(tmp_path / "after", pct=130)
    rc = main(["compare", str(tmp_path / "before"), str(tmp_path / "after")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "eval compare" in out and "C−B 均值" in out

    rc = main(["compare-evals", "--before", str(tmp_path / "before"), "--after", str(tmp_path / "after"), "--json"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["before"]["dir"] == str(tmp_path / "before")
    assert parsed["episodes_compared"] == 1

    out_file = tmp_path / "compare.md"
    rc = main(["compare", str(tmp_path / "before"), str(tmp_path / "after"), "--out", str(out_file)])
    assert rc == 0 and "eval compare" in out_file.read_text(encoding="utf-8")


def test_compare_rejects_unpaired_or_different_suite_evaluations(tmp_path):
    one = _run(tmp_path / "one", seeds=(101,), days=6)
    two = _run(tmp_path / "two", seeds=(101, 102), days=6)
    with pytest.raises(CompareError, match="same \\(scenario, seed, days\\)"):
        compare_evaluations(tmp_path / "one", tmp_path / "two")
    suite = run_eval(
        EvalSettings(
            suite="retest_v1", scenarios=("steady",), seeds=(101,), days=6,
            strategies=("A", "B", "C"), agent_mode="mock", max_requests=900,
        ),
        BiasedMockAdapter(pct=120), tmp_path / "suite",
    )
    with pytest.raises(CompareError, match="different suites"):
        compare_evaluations(tmp_path / "one", suite.out_dir)
    # Missing directory is a clean error, not a traceback.
    with pytest.raises(CompareError, match="not found"):
        compare_evaluations(tmp_path / "missing", tmp_path / "one")

    err = io.StringIO()
    with pytest.raises(SystemExit) as exc, contextlib.redirect_stderr(err):
        main(["compare", str(tmp_path / "one"), str(tmp_path / "two")])
    assert exc.value.code == 2 and "same (scenario, seed, days)" in err.getvalue()
    assert set(tmp_path.iterdir()) == {tmp_path / "one", tmp_path / "two", tmp_path / "suite"}


def test_compare_same_evaluation_is_all_zero_and_warns_same_prompt(tmp_path):
    _run(tmp_path / "o", pct=120)
    res = compare_evaluations(tmp_path / "o", tmp_path / "o")
    assert res["improved"] == res["worse"] == 0 and res["flat"] == res["episodes_compared"]
    assert res["c_minus_b_mean_delta_cents"] == 0 and res["delta_c_minus_b_sum_cents"] == 0
    assert any("both runs use prompt_version" in w for w in res["warnings"])


def test_compare_reports_missing_columns_and_duplicates_as_clean_errors(tmp_path):
    before = _run(tmp_path / "before", pct=100)
    after_dir = tmp_path / "after"
    after_dir.mkdir()
    for name in ("eval_summary.json", "eval_results.csv"):
        (after_dir / name).write_bytes((before.out_dir / name).read_bytes())
    csv_path = after_dir / "eval_results.csv"
    csv_path.write_text(csv_path.read_text(encoding="utf-8").replace("c_minus_b_cents", "x", 1), encoding="utf-8")
    with pytest.raises(CompareError, match="c_minus_b_cents"):
        compare_evaluations(tmp_path / "before", after_dir)
