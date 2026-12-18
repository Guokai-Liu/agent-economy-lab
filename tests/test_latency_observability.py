"""v0.5 - aggregate per-request latency is observable in eval outputs.

Per-request ``latency_ms`` already lived in the trace (needed for replay).  These
tests cover the aggregate layer: summary / CSV / report / console / UI data.
"""

from __future__ import annotations

import csv
import json

from economy.agent_report import latency_stats
from economy.evaluation import EvalSettings, run_eval
from economy.llm import ChatResponse, MockAdapter


def _settings(**kw):
    base = dict(
        suite="eval_v1", scenarios=("steady",), seeds=(101,), days=5,
        strategies=("A", "B", "C"), agent_mode="mock", max_requests=900,
    )
    base.update(kw)
    return EvalSettings(**base)


class LatencyMockAdapter(MockAdapter):
    """Deterministic offline adapter with a non-zero, fixed request latency."""

    def __init__(self, latency_ms: int = 13):
        super().__init__("valid")
        self.latency_ms = latency_ms
        self.calls = 0

    def chat(self, request):
        self.calls += 1
        resp = super().chat(request)
        return ChatResponse(message=resp.message, usage=resp.usage, latency_ms=self.latency_ms)


def test_latency_stats_use_nearest_rank_and_ignore_untimed_none_values():
    empty = latency_stats([])
    assert empty == {
        "count": 0, "total_ms": 0, "mean_ms": None, "p50_ms": None,
        "p95_ms": None, "p99_ms": None, "min_ms": None, "max_ms": None,
    }
    assert latency_stats([None, None]) == empty
    s = latency_stats([7, None, 3, 10])
    assert s == {
        "count": 3, "total_ms": 20, "mean_ms": 6.67, "p50_ms": 7,
        "p95_ms": 10, "p99_ms": 10, "min_ms": 3, "max_ms": 10,
    }


def test_eval_summary_csv_report_and_overview_include_latency(tmp_path):
    out = tmp_path / "latency_eval"
    adapter = LatencyMockAdapter(latency_ms=13)
    outcome = run_eval(_settings(), adapter, out)
    s = outcome.summary
    assert adapter.calls == s["total_requests"] == 12
    assert s["total_latency_ms"] == s["latency"]["total_ms"] == 156
    assert s["mean_latency_ms"] == s["latency"]["mean_ms"] == 13.0
    assert s["p95_latency_ms"] == s["latency"]["p95_ms"] == 13
    assert s["max_latency_ms"] == s["latency"]["max_ms"] == 13
    assert s["latency"] == {
        "count": 12, "total_ms": 156, "mean_ms": 13.0, "p50_ms": 13,
        "p95_ms": 13, "p99_ms": 13, "min_ms": 13, "max_ms": 13,
        "request_attempts": 12, "untimed_requests": 0, "coverage_rate": 1.0,
    }
    assert s["model_api"]["latency"] == s["latency"]

    with (out / "eval_results.csv").open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    row = rows[0]
    assert row["c_latency_samples"] == "12"
    assert row["c_latency_total_ms"] == "156"
    assert row["c_latency_mean_ms"] == "13.0"
    assert row["c_latency_p50_ms"] == "13"
    assert row["c_latency_p95_ms"] == "13"
    assert row["c_latency_p99_ms"] == "13"
    assert row["c_latency_max_ms"] == "13"

    report = (out / "eval_report.md").read_text(encoding="utf-8")
    assert "请求延迟(ms)" in report and "mean=13.0" in report and "p95=13" in report

    from economy.ui_data import eval_overview, load_eval

    ov = eval_overview(load_eval(out))
    assert ov["latency"]["total_ms"] == 156 and ov["latency"]["count"] == 12
    assert ov["rows"][0]["c_latency_mean_ms"] == 13.0
    assert ov["model_api"]["latency"]["p95_ms"] == 13


def test_untimed_timeout_requests_are_counted_but_excluded_from_percentiles(tmp_path):
    out = tmp_path / "latency_fault"
    outcome = run_eval(
        _settings(days=4, mock_profile="fault", fault_plan={2: "timeout"}),
        MockAdapter("fault", {2: "timeout"}), out,
    )
    s = outcome.summary
    assert s["fallback_reasons"] == {"timeout": 1}
    assert s["latency"]["request_attempts"] == s["total_requests"] == 8
    assert s["latency"]["count"] == 7
    assert s["latency"]["untimed_requests"] == 1
    assert s["latency"]["coverage_rate"] == round(7 / 8, 6)
    assert s["latency"]["total_ms"] == 0  # mock-timed request successes report 0 ms
    assert s["latency"]["mean_ms"] == 0.0
    assert "未计时失败请求 1 次" in (out / "eval_report.md").read_text(encoding="utf-8")
    with (out / "eval_results.csv").open(encoding="utf-8", newline="") as fh:
        row = next(csv.DictReader(fh))
    assert row["c_latency_samples"] == "7" and row["c_latency_total_ms"] == "0"


def test_resume_rebuilds_the_same_latency_summary_from_replay(tmp_path):
    out = tmp_path / "latency_resume"
    first = run_eval(_settings(), LatencyMockAdapter(13), out)
    before = first.summary["latency"]
    adapter = LatencyMockAdapter(99)
    second = run_eval(_settings(), adapter, out, resume=True)
    assert adapter.calls == 0  # all episodes reused
    assert second.summary["latency"] == before
    assert second.summary["total_latency_ms"] == 156


def test_run_console_agent_block_prints_latency(tmp_path):
    from economy.cli import run_experiment
    from economy.reporting import format_agent_block

    _, episodes = run_experiment(
        "steady", 101, 5, ["B", "C"], tmp_path / "run", adapter=LatencyMockAdapter(13),
    )
    block = format_agent_block(episodes)
    assert "latency_ms:" in block and "mean=13.0" in block and "p95=13" in block
