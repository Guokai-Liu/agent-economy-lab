"""v0.5: compare two saved evaluations (before / after a prompt-version change).

``python -m economy compare before_dir after_dir`` pairs every episode by
``(scenario, seed, days)`` and reports the paired ``C−B`` change.  It is a
read-only post-processing command: no model call, no network and no edits to
either input directory.

All money stays in integer cents.  A positive ``delta`` means the after run is
better (``after − before``).  This is a small paired comparison, not a
statistical significance claim.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from economy.money import fmt_yuan


class CompareError(ValueError):
    """Bad input (missing files, non-pairable evaluations, ...)."""


@dataclass(frozen=True)
class EvalRun:
    path: Path
    summary: dict[str, Any]
    rows: list[dict[str, str]]


def _read_eval(path: str | Path) -> EvalRun:
    p = Path(path)
    if p.is_file():
        p = p.parent  # allow passing eval_summary.json / eval_results.csv directly
    summary_path, csv_path = p / "eval_summary.json", p / "eval_results.csv"
    for f in (summary_path, csv_path):
        if not f.is_file():
            raise CompareError(f"{f} not found (expected an eval output directory)")
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        with csv_path.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
    except (OSError, ValueError) as exc:
        raise CompareError(f"cannot read {p}: {exc}") from None
    if not isinstance(summary, dict) or not rows:
        raise CompareError(f"{p} is not a comparable evaluation (empty summary or rows)")
    return EvalRun(path=p, summary=summary, rows=rows)


def _episode_key(row: dict[str, str]) -> tuple[str, int, int]:
    try:
        return (row["scenario"], int(row["seed"]), int(row["days"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise CompareError(f"eval_results.csv row has no usable scenario/seed/days: {exc}") from None


def _rows_by_key(run: EvalRun) -> dict[tuple[str, int, int], dict[str, str]]:
    out: dict[tuple[str, int, int], dict[str, str]] = {}
    for row in run.rows:
        key = _episode_key(row)
        if key in out:
            raise CompareError(f"{run.path} has a duplicate episode {key}")
        out[key] = row
    return out


def _int_cell(row: dict[str, str], name: str) -> int:
    try:
        return int(row[name])
    except (KeyError, TypeError, ValueError):
        raise CompareError(f"eval_results.csv is missing integer column '{name}'") from None


def _meta(run: EvalRun) -> dict[str, Any]:
    s = run.summary
    return {
        "dir": str(run.path),
        "suite": s.get("suite"),
        "run_tag": s.get("run_tag"),
        "prompt_version": s.get("prompt_version"),
        "agent_mode": s.get("agent_mode"),
        "is_real_model": s.get("is_real_model"),
        "model_id": s.get("model_id"),
        "episodes": len(run.rows),
        "days": sorted({int(r["days"]) for r in run.rows}),
    }


def compare_evaluations(before: str | Path, after: str | Path) -> dict[str, Any]:
    """Return the structured paired comparison of two saved evaluations."""
    b_run, a_run = _read_eval(before), _read_eval(after)
    b_rows, a_rows = _rows_by_key(b_run), _rows_by_key(a_run)
    if b_run.summary.get("suite") != a_run.summary.get("suite"):
        raise CompareError(
            f"different suites: {b_run.summary.get('suite')!r} vs {a_run.summary.get('suite')!r}; "
            "compare runs evaluated on the same frozen suite"
        )
    if set(b_rows) != set(a_rows):
        only_b = sorted(set(b_rows) - set(a_rows))
        only_a = sorted(set(a_rows) - set(b_rows))
        raise CompareError(
            "the two evaluations do not cover the same (scenario, seed, days) episodes; "
            f"only in before: {only_b[:5]}; only in after: {only_a[:5]}"
        )

    episodes: list[dict[str, Any]] = []
    for key, b_row in b_rows.items():
        a_row = a_rows[key]
        before_cb = _int_cell(b_row, "c_minus_b_cents")
        after_cb = _int_cell(a_row, "c_minus_b_cents")
        before_c = _int_cell(b_row, "c_net_profit_cents")
        after_c = _int_cell(a_row, "c_net_profit_cents")
        episodes.append({
            "scenario": key[0],
            "seed": key[1],
            "days": key[2],
            "before_c_minus_b_cents": before_cb,
            "after_c_minus_b_cents": after_cb,
            "delta_c_minus_b_cents": after_cb - before_cb,
            "before_c_net_profit_cents": before_c,
            "after_c_net_profit_cents": after_c,
            "delta_c_net_profit_cents": after_c - before_c,
            "before_c_requests": _int_cell(b_row, "c_requests"),
            "after_c_requests": _int_cell(a_row, "c_requests"),
            "before_c_fallback_days": _int_cell(b_row, "c_fallback_days"),
            "after_c_fallback_days": _int_cell(a_row, "c_fallback_days"),
        })

    b_mean = round(sum(e["before_c_minus_b_cents"] for e in episodes) / len(episodes), 2)
    a_mean = round(sum(e["after_c_minus_b_cents"] for e in episodes) / len(episodes), 2)
    deltas = [e["delta_c_minus_b_cents"] for e in episodes]

    # Not a significance test: just the paired sign and head-to-head record.
    before_wtl = {
        "wins": sum(e["before_c_minus_b_cents"] > 0 for e in episodes),
        "ties": sum(e["before_c_minus_b_cents"] == 0 for e in episodes),
        "losses": sum(e["before_c_minus_b_cents"] < 0 for e in episodes),
    }
    after_wtl = {
        "wins": sum(e["after_c_minus_b_cents"] > 0 for e in episodes),
        "ties": sum(e["after_c_minus_b_cents"] == 0 for e in episodes),
        "losses": sum(e["after_c_minus_b_cents"] < 0 for e in episodes),
    }

    def _total(run_rows, name: str) -> int:
        return sum(_int_cell(r, name) for r in run_rows.values())

    warnings: list[str] = []
    bm, am = _meta(b_run), _meta(a_run)
    if bm["agent_mode"] != am["agent_mode"] or bm["is_real_model"] != am["is_real_model"]:
        warnings.append(
            f"agent_mode/is_real_model differ: {bm['agent_mode']}/{bm['is_real_model']} vs "
            f"{am['agent_mode']}/{am['is_real_model']}; treat the delta as exploratory"
        )
    if bm["model_id"] != am["model_id"]:
        warnings.append(f"model_id differs: {bm['model_id']} vs {am['model_id']} (change is not prompt-only)")
    if bm["prompt_version"] == am["prompt_version"]:
        warnings.append(f"both runs use prompt_version {bm['prompt_version']!r}")

    return {
        "schema": "eval_compare/v1",
        "before": bm,
        "after": am,
        "episodes_compared": len(episodes),
        "episodes": episodes,
        "c_minus_b_mean_before_cents": b_mean,
        "c_minus_b_mean_after_cents": a_mean,
        "c_minus_b_mean_delta_cents": round(a_mean - b_mean, 2),
        "delta_c_minus_b_sum_cents": sum(deltas),
        "improved": sum(d > 0 for d in deltas),
        "flat": sum(d == 0 for d in deltas),
        "worse": sum(d < 0 for d in deltas),
        "before_vs_b": before_wtl,
        "after_vs_b": after_wtl,
        "before_total_requests": _total(b_rows, "c_requests"),
        "after_total_requests": _total(a_rows, "c_requests"),
        "before_fallback_days": _total(b_rows, "c_fallback_days"),
        "after_fallback_days": _total(a_rows, "c_fallback_days"),
        "before_total_tokens": _total(b_rows, "c_total_tokens"),
        "after_total_tokens": _total(a_rows, "c_total_tokens"),
        "warnings": warnings,
    }


def _syuan(cents: int | float | None) -> str:
    if cents is None:
        return "—"
    cents = int(round(cents))
    if cents == 0:
        return fmt_yuan(0)
    return ("+" if cents > 0 else "-") + fmt_yuan(abs(cents))


def render_compare(result: dict[str, Any]) -> str:
    """Human-readable before/after table (markdown-like plain text)."""
    b, a = result["before"], result["after"]
    L: list[str] = []
    L.append("eval compare · before → after（配对：同一 scenario/seed/days）")
    L.append(f"before: {b['dir']}")
    L.append(f"after : {a['dir']}")
    L.append(
        f"suite={b['suite']} | 配对局={result['episodes_compared']} | days="
        f"{','.join(map(str, b['days']))}"
    )
    L.append(
        f"before: prompt_version={b['prompt_version']} | run_tag={b['run_tag']} | "
        f"model_id={b['model_id']} | agent_mode={b['agent_mode']}"
    )
    L.append(
        f"after : prompt_version={a['prompt_version']} | run_tag={a['run_tag']} | "
        f"model_id={a['model_id']} | agent_mode={a['agent_mode']}"
    )
    L.append("")
    L.append("逐局配对（after − before；ΔC−B 为正 = 改善）：")
    L.append("| 情景 | 种子 | before C−B | after C−B | ΔC−B | before C | after C | ΔC | 请求 before→after | 回退 before→after |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    for e in result["episodes"]:
        L.append(
            f"| {e['scenario']} | {e['seed']} | {_syuan(e['before_c_minus_b_cents'])} | "
            f"{_syuan(e['after_c_minus_b_cents'])} | {_syuan(e['delta_c_minus_b_cents'])} | "
            f"{_syuan(e['before_c_net_profit_cents'])} | {_syuan(e['after_c_net_profit_cents'])} | "
            f"{_syuan(e['delta_c_net_profit_cents'])} | "
            f"{e['before_c_requests']}→{e['after_c_requests']} | "
            f"{e['before_c_fallback_days']}→{e['after_c_fallback_days']} |"
        )
    L.append("")
    L.append("汇总（全部配对局，未挑局）：")
    L.append(
        f"- C−B 均值：{_syuan(result['c_minus_b_mean_before_cents'])} → "
        f"{_syuan(result['c_minus_b_mean_after_cents'])}（Δ {_syuan(result['c_minus_b_mean_delta_cents'])}）"
    )
    L.append(
        f"- 逐局改善/持平/变差：{result['improved']}/{result['flat']}/{result['worse']}；"
        f"ΔC−B 合计 {_syuan(result['delta_c_minus_b_sum_cents'])}"
    )
    bv, av = result["before_vs_b"], result["after_vs_b"]
    L.append(
        f"- C 对 B 的胜/平/负：before {bv['wins']}/{bv['ties']}/{bv['losses']} → "
        f"after {av['wins']}/{av['ties']}/{av['losses']}"
    )
    L.append(
        f"- 请求总数：{result['before_total_requests']} → {result['after_total_requests']}；"
        f"回退决策日：{result['before_fallback_days']} → {result['after_fallback_days']}；"
        f"tokens：{result['before_total_tokens']} → {result['after_total_tokens']}"
    )
    for w in result["warnings"]:
        L.append(f"- ⚠ {w}")
    L.append("")
    L.append("小样本配对差仅作探索，不宣称统计显著；差值是同一不可变需求序列下的对照。")
    return "\n".join(L) + "\n"
