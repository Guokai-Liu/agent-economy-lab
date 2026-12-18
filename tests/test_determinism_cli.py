"""Test 6 - same seed => byte-identical outputs; CLI argument orders; replay view."""

from __future__ import annotations

import contextlib
import io

import pytest

from economy.cli import main, run_experiment

FILES = ("daily.csv", "replay.jsonl", "summary.json")


def _read(dirpath):
    return {n: (dirpath / n).read_bytes() for n in FILES}


def test_same_seed_gives_byte_identical_files(tmp_path):
    d1, ep1 = run_experiment("demo", 42, 30, ["A", "B"], tmp_path / "r1")
    d2, ep2 = run_experiment("demo", 42, 30, ["A", "B"], tmp_path / "r2")
    assert _read(d1) == _read(d2)
    assert [e.summary for e in ep1] == [e.summary for e in ep2]
    assert all(len(b) > 0 for b in _read(d1).values())


def test_different_seed_changes_the_outcome(tmp_path):
    d1, _ = run_experiment("demo", 42, 30, ["A", "B"], tmp_path / "r1")
    d2, _ = run_experiment("demo", 43, 30, ["A", "B"], tmp_path / "r2")
    assert (d1 / "daily.csv").read_bytes() != (d2 / "daily.csv").read_bytes()


def test_strategy_order_does_not_change_each_strategys_result(tmp_path):
    _, ab = run_experiment("demo", 42, 30, ["A", "B"], tmp_path / "ab")
    _, ba = run_experiment("demo", 42, 30, ["B", "A"], tmp_path / "ba")
    by = {e.strategy: e.summary for e in ab}
    assert {e.strategy: e.summary for e in ba} == by  # strategies start from identical initial state


def _run_cli(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = main(argv)
    return rc, buf.getvalue()


def test_cli_accepts_both_documented_argument_forms(tmp_path):
    rc1, out1 = _run_cli(["run", "--seed", "42", "--days", "30", "--strategies", "A", "B", "--out-dir", str(tmp_path / "x")])
    rc2, out2 = _run_cli(["run", "--scenario", "demo", "--seed", "42", "--days", "30", "--strategies", "A", "B", "--out-dir", str(tmp_path / "y")])
    assert rc1 == rc2 == 0
    assert _read(tmp_path / "x" / "demo_seed42_days30") == _read(tmp_path / "y" / "demo_seed42_days30")
    assert "模拟经营净收益" in out1 and "terminal_inventory_units" in out1 and "expired_units" in out1


def test_cli_rejects_unknown_scenario_strategy_and_bad_days(tmp_path):
    for argv in (
        ["run", "--scenario", "nope", "--out-dir", str(tmp_path)],
        ["run", "--strategies", "Z", "--out-dir", str(tmp_path)],
        ["run", "--days", "0", "--out-dir", str(tmp_path)],
    ):
        with pytest.raises(SystemExit) as exc:
            _run_cli(argv)
        assert exc.value.code == 2


def test_replay_viewer_shows_days_8_to_10_for_both_strategies(tmp_path):
    _run_cli(["run", "--seed", "42", "--days", "30", "--out-dir", str(tmp_path)])
    rc, out = _run_cli(["replay", str(tmp_path / "demo_seed42_days30"), "--days", "8", "10"])
    assert rc == 0
    for needle in ("第 8 天", "第 9 天", "第 10 天", "N002", "N003", "策略 A", "策略 B", "依据:"):
        assert needle in out, needle


def test_csv_has_one_row_per_strategy_per_day_and_json_lines_parse(tmp_path):
    import csv
    import json

    d, _ = run_experiment("demo", 42, 30, ["A", "B"], tmp_path)
    rows = list(csv.DictReader((d / "daily.csv").open(encoding="utf-8")))
    assert len(rows) == 60 and {r["cash_check"] for r in rows} == {"ok"}
    events = [json.loads(l) for l in (d / "replay.jsonl").read_text(encoding="utf-8").splitlines()]
    types = {e["type"] for e in events}
    assert {"run_meta", "world_truth", "announcement", "decision", "day_result", "summary"} <= types
    assert [e["announcement"]["id"] for e in events if e["type"] == "announcement"] == ["N001", "N002", "N003"]
    # strategy-visible records never carry ground truth; evaluator-only records are labelled
    assert all(e.get("visibility") == "evaluator_only" for e in events if e["type"] in ("world_truth", "day_result"))
    assert not any("event" in k for e in events if e["type"] == "decision" for k in e["snapshot"])
