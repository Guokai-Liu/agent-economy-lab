"""M3: batch evaluation (``python -m economy eval``).

For every (scenario, seed) of a frozen suite the SAME immutable World is built
once, then A / B / C each start from the same initial state.  One global request
budget (``max_requests``) is shared by every C episode of the batch, so a live
run can never exceed the budget the user set.

Outputs under ``<out_dir>``:
    episodes/<scenario>_seed<seed>_days<days>/{daily.csv, replay.jsonl, summary.json}
    eval_results.csv      one row per episode
    eval_summary.json     config + statistics (+ explicit disclaimer)
    eval_report.md        human-readable report with blank post-mortem sections

Nothing here is timestamped, so a rerun with identical inputs is byte-identical.
Model / API figures (requests, tokens, USD) are reported apart from the virtual
store cash.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from pydantic import BaseModel, ConfigDict

from economy import reporting
from economy.agent_report import latency_stats
from economy.config import DEFAULT_RULES
from economy.inspect_diff import DEFAULT_TOP, DiffError, compute_diff
from economy.llm import redact
from economy.money import fmt_yuan
from economy.runner import EpisodeResult, run_episode
from economy.scenarios import build_scenario
from economy.scenarios.suites import get_suite
from economy.strategies import make_strategy
from economy.strategies.c_agent import DEFAULT_PROMPT_VERSION, NO_REFERENCE_PROMPT_VERSIONS, RequestBudget

EVAL_DEFAULT_MAX_REQUESTS = 900  # 9 episodes x 29 decision days x 3 requests = 783, plus headroom
EVAL_SYSTEM_LABEL = "Agent+回退"
EVAL_MOCK_DISCLAIMER = "离线模拟响应，不计入真实模型成绩"
EVAL_SMALL_SAMPLE_DISCLAIMER = (
    "小样本(每情景仅少数种子)仅作探索性对照，不宣称统计显著；差值是同一不可变需求序列下的配对差，"
    "不代表真实商店收益。"
)
EVAL_COLUMNS = (
    "scenario", "seed", "days", "agent_mode", "is_real_model", "model_id", "prompt_version",
    "a_net_profit_cents", "b_net_profit_cents", "c_net_profit_cents", "c_minus_b_cents", "c_minus_a_cents",
    "a_unmet_rate", "b_unmet_rate", "c_unmet_rate", "a_expired_rate", "b_expired_rate", "c_expired_rate",
    "b_terminal_cost_cents", "c_terminal_cost_cents",
    "c_requests", "c_total_tokens",
    "c_latency_samples", "c_latency_total_ms", "c_latency_mean_ms", "c_latency_p50_ms",
    "c_latency_p95_ms", "c_latency_p99_ms", "c_latency_max_ms",
    "c_api_cost_usd", "c_fallback_days", "c_fallback_rate", "c_system_label",
)


class EvalSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    suite: str
    scenarios: tuple[str, ...]
    seeds: tuple[int, ...]
    days: int
    strategies: tuple[str, ...]
    agent_mode: str
    mock_profile: str | None = None
    fault_plan: dict[int, str] | None = None
    max_requests: int = EVAL_DEFAULT_MAX_REQUESTS
    request_timeout_s: float = 60.0
    prompt_version: str = DEFAULT_PROMPT_VERSION
    run_tag: str | None = None


@dataclass
class EvalOutcome:
    out_dir: Path
    rows: list[dict[str, Any]]
    summary: dict[str, Any]
    episode_dirs: list[Path]


def default_eval_out_dir(suite: str, agent_mode: str) -> Path:
    return Path("runs") / f"eval_{suite}_{agent_mode}"


def eval_episode_dir(out_dir: str | Path, scenario: str, seed: int, days: int) -> Path:
    return Path(out_dir) / "episodes" / f"{scenario}_seed{seed}_days{days}"


def is_frozen_suite_complete(settings: EvalSettings) -> bool:
    suite = get_suite(settings.suite)
    return (
        settings.scenarios == suite.scenarios and settings.seeds == suite.seeds and settings.days == 30
    )


# ------------------------------------------------------------------ one episode
def _eval_latency_fields(stats: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten a latency_stats() dict into the CSV/summary column names."""
    return {
        "c_latency_samples": stats["count"],
        "c_latency_total_ms": stats["total_ms"],
        "c_latency_mean_ms": stats["mean_ms"],
        "c_latency_p50_ms": stats["p50_ms"],
        "c_latency_p95_ms": stats["p95_ms"],
        "c_latency_p99_ms": stats["p99_ms"],
        "c_latency_max_ms": stats["max_ms"],
    }


def _eval_latency_samples_from_decisions(decisions: Sequence[Any]) -> list[int | None]:
    """Every recorded request latency for C, including None for untimed failures."""
    samples: list[int | None] = []
    for dec in decisions:
        proposal = getattr(dec, "proposal", None)
        trace = getattr(proposal, "trace", {}) if proposal is not None else {}
        if not trace.get("agent"):
            continue
        samples.extend(r.get("latency_ms") for r in trace.get("requests", []))
    return samples


def _eval_latency_samples_from_replay(path: Path) -> list[int | None]:
    """Same sample list, rebuilt from replay.jsonl (for --resume)."""
    try:
        events = reporting.load_replay(path)
    except (OSError, ValueError):
        return []
    samples: list[int | None] = []
    for e in events:
        if e.get("type") != "decision" or e.get("strategy") != "C":
            continue
        trace = ((e.get("proposal") or {}).get("trace") or {})
        if trace.get("agent"):
            samples.extend(r.get("latency_ms") for r in trace.get("requests", []))
    return samples


def _eval_row(world, eps: Mapping[str, EpisodeResult]) -> dict[str, Any]:
    a, b, c = eps.get("A"), eps["B"], eps["C"]
    rep = c.agent
    net = lambda ep: None if ep is None else ep.summary.net_profit_cents  # noqa: E731
    row = {
        "scenario": world.name,
        "seed": world.seed,
        "days": world.horizon_days,
        "agent_mode": rep.agent_mode,
        "is_real_model": rep.is_real_model,
        "model_id": rep.model_id,
        "prompt_version": rep.prompt_version,
        "a_net_profit_cents": net(a),
        "b_net_profit_cents": net(b),
        "c_net_profit_cents": net(c),
        "c_minus_b_cents": net(c) - net(b),
        "c_minus_a_cents": None if a is None else net(c) - net(a),
        "a_unmet_rate": None if a is None else a.summary.unmet_rate,
        "b_unmet_rate": b.summary.unmet_rate,
        "c_unmet_rate": c.summary.unmet_rate,
        "a_expired_rate": None if a is None else a.summary.expired_rate,
        "b_expired_rate": b.summary.expired_rate,
        "c_expired_rate": c.summary.expired_rate,
        "b_terminal_cost_cents": b.summary.terminal_inventory_cost_cents,
        "c_terminal_cost_cents": c.summary.terminal_inventory_cost_cents,
        "c_requests": rep.total_requests,
        "c_total_tokens": rep.total_tokens,
        "c_api_cost_usd": rep.estimated_api_cost_usd,
        "c_fallback_days": rep.fallback_days,
        "c_fallback_rate": rep.fallback_rate,
        "c_system_label": EVAL_SYSTEM_LABEL,
    }
    row.update(_eval_latency_fields(latency_stats(_eval_latency_samples_from_decisions(c.decisions))))
    return row


def _eval_cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _eval_write_csv(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(EVAL_COLUMNS)
        for r in rows:
            w.writerow([_eval_cell(r[c]) for c in EVAL_COLUMNS])


# ------------------------------------------------------------------ statistics
def _eval_wtl(diffs: Sequence[int]) -> dict[str, int]:
    return {
        "wins": sum(1 for x in diffs if x > 0),
        "ties": sum(1 for x in diffs if x == 0),
        "losses": sum(1 for x in diffs if x < 0),
    }


def _eval_mean(values: Sequence[int]) -> float | None:
    return None if not values else round(sum(values) / len(values), 2)


def _eval_window(day: int, days: int) -> tuple[int, int]:
    return max(1, day - 1), min(days, day + 1)


def build_summary(settings: EvalSettings, rows: list[dict[str, Any]], extras: list[dict[str, Any]],
                  budget: RequestBudget, out_dir: Path, adapter) -> dict[str, Any]:
    n = len(rows)
    diffs = [r["c_minus_b_cents"] for r in rows]
    a_diffs = [r["c_minus_a_cents"] for r in rows if r["c_minus_a_cents"] is not None]

    worst_i = min(range(n), key=lambda i: (diffs[i], i))
    wr = rows[worst_i]
    wdir = extras[worst_i]["episode_dir"]
    try:
        wdiff = compute_diff(wdir, "B", "C", top=DEFAULT_TOP)
        top_days = [{"day": rec["day"], "net_cashflow_diff_cents": rec["diff"]["net_cashflow_cents"]} for rec in wdiff["top_days"]]
        first = wdiff["top_days"][0]["day"] if wdiff["top_days"] else None
    except DiffError:  # pragma: no cover - the files were just written
        top_days, first = [], None
    lo, hi = _eval_window(first, wr["days"]) if first is not None else (1, min(3, wr["days"]))
    worst = {
        "scenario": wr["scenario"],
        "seed": wr["seed"],
        "c_minus_b_cents": wr["c_minus_b_cents"],
        "episode_dir": str(wdir),
        "top_divergence_days": top_days,
        "replay_command": f"python -m economy replay {wdir} --days {lo} {hi} --strategies B C",
        "inspect_command": f"python -m economy inspect-diff {wdir} --base B --target C",
    }

    by_scenario: dict[str, Any] = {}
    for sc in settings.scenarios:
        idx = [i for i, r in enumerate(rows) if r["scenario"] == sc]
        d = [diffs[i] for i in idx]
        w = min(idx, key=lambda i: (diffs[i], i))
        by_scenario[sc] = {
            "episodes": len(idx),
            "seeds": [rows[i]["seed"] for i in idx],
            "c_minus_b_all_cents": d,
            "c_minus_b_mean_cents": _eval_mean(d),
            **_eval_wtl(d),
            "worst_seed": rows[w]["seed"],
            "worst_c_minus_b_cents": diffs[w],
            "mean_net_profit_cents": {
                k: _eval_mean([rows[i][f"{k}_net_profit_cents"] for i in idx if rows[i][f"{k}_net_profit_cents"] is not None])
                for k in ("a", "b", "c")
            },
        }

    reasons: dict[str, int] = {}
    for e in extras:
        for k, v in e["fallback_reasons"].items():
            reasons[k] = reasons.get(k, 0) + v
    fb = sum(r["c_fallback_days"] for r in rows)
    decisions = sum(e["decision_days"] for e in extras)
    costs = [r["c_api_cost_usd"] for r in rows]
    total_cost = None if any(c is None for c in costs) else round(sum(costs), 6)
    total_attempts = sum(r["c_requests"] for r in rows)
    latency = latency_stats(v for e in extras for v in e.get("latency_samples_ms", []))
    latency.update({
        "request_attempts": total_attempts,
        "untimed_requests": total_attempts - latency["count"],
        "coverage_rate": None if total_attempts == 0 else round(latency["count"] / total_attempts, 6),
    })
    mock = not adapter.is_real_model
    disclaimer = EVAL_SMALL_SAMPLE_DISCLAIMER
    if mock:
        if settings.prompt_version in NO_REFERENCE_PROMPT_VERSIONS:
            disclaimer = (
                f"{EVAL_MOCK_DISCLAIMER}。此 prompt_version 不向模型提供参考订单；Mock 只按 forecast_sales 的公开字段"
                "独立计算订单(或回退到 B)。C−B 差值只反映无参考订单管线、故障注入与预算耗尽，不反映任何模型能力。"
                + disclaimer
            )
        else:
            disclaimer = (
                f"{EVAL_MOCK_DISCLAIMER}。Mock 下 C 复现 B 的参考订货量(或回退到 B)，C−B 差值只反映管线、故障注入与预算耗尽，"
                "不反映任何模型能力。" + disclaimer
            )
    suite = get_suite(settings.suite)
    return {
        "schema": "eval_summary/v1",
        "suite": settings.suite,
        "frozen_suite_complete": is_frozen_suite_complete(settings),
        "suite_scenarios": list(suite.scenarios),
        "suite_seeds": list(suite.seeds),
        "run_tag": settings.run_tag,
        "scenarios": list(settings.scenarios),
        "seeds": list(settings.seeds),
        "days": settings.days,
        "strategies": list(settings.strategies),
        "episodes": n,
        "agent_mode": adapter.agent_mode,
        "is_real_model": adapter.is_real_model,
        "model_id": adapter.model_id,
        "prompt_version": settings.prompt_version,
        "total_latency_ms": latency["total_ms"],
        "mean_latency_ms": latency["mean_ms"],
        "p95_latency_ms": latency["p95_ms"],
        "max_latency_ms": latency["max_ms"],
        "latency": latency,
        "latency_note": (
            "per-request adapter latency_ms (integer ms); None values are untimed requests "
            "(e.g. timeouts / API errors) and are excluded from percentiles"
        ),
        "config": {
            "mock_profile": settings.mock_profile,
            "fault_plan": None if settings.fault_plan is None else {str(k): v for k, v in sorted(settings.fault_plan.items())},
            "max_requests": settings.max_requests,
            "request_timeout_s": settings.request_timeout_s,
            "max_requests_per_day": 3,
            "out_dir": str(out_dir),
        },
        "c_system_label": EVAL_SYSTEM_LABEL,
        "c_minus_b_all_cents": diffs,
        "c_minus_b_mean_cents": _eval_mean(diffs),
        **_eval_wtl(diffs),
        "c_minus_a_all_cents": a_diffs if a_diffs else None,
        "c_minus_a_mean_cents": _eval_mean(a_diffs),
        "worst_episode": worst,
        "by_scenario": by_scenario,
        "model_api": {
            "note": "model/API figures are separate from the virtual store cash",
            "total_requests": sum(r["c_requests"] for r in rows),
            "max_requests": budget.limit,
            "budget_used": budget.used,
            "total_tokens": sum(r["c_total_tokens"] for r in rows),
            "tokens_estimated": any(e["tokens_estimated"] for e in extras),
            "total_api_cost_usd": total_cost,
            "latency": latency,
        },
        "total_requests": sum(r["c_requests"] for r in rows),
        "total_tokens": sum(r["c_total_tokens"] for r in rows),
        "total_api_cost_usd": total_cost,
        "decision_days": decisions,
        "fallback_days": fb,
        "overall_fallback_rate": None if decisions == 0 else round(fb / decisions, 6),
        "fallback_reasons": dict(sorted(reasons.items())),
        "corrections_used": sum(e["corrections_used"] for e in extras),
        "corrections_succeeded": sum(e["corrections_succeeded"] for e in extras),
        "disclaimer": disclaimer,
    }


# --------------------------------------------------------------------- report
def _eval_syuan(cents: int | None) -> str:
    if cents is None:
        return "—"
    if cents == 0:
        return fmt_yuan(0)
    return ("+" if cents > 0 else "-") + fmt_yuan(abs(cents))


def _eval_pct(x: float | None) -> str:
    return "N/A" if x is None else f"{x * 100:.2f}%"


def _eval_money(c: int | None) -> str:
    return "—" if c is None else fmt_yuan(c)


def render_report(settings: EvalSettings, rows: list[dict[str, Any]], summary: dict[str, Any], worst_diff: dict[str, Any] | None) -> str:
    mock = not summary["is_real_model"]
    L: list[str] = []
    tag = f" · {summary['run_tag']}" if summary["run_tag"] else ""
    L.append(f"# Agent Economy Lab · M3 评测报告 · {summary['suite']}{tag}")
    L.append("")
    if mock:
        if summary["prompt_version"] in NO_REFERENCE_PROMPT_VERSIONS:
            L.append(
                f"> ⚠ **{EVAL_MOCK_DISCLAIMER}**（`agent_mode: mock`，`is_real_model: false`）。"
                "此版本不向模型提供参考订单；Mock 只按公开字段独立计算，本报告只验证无参考订单管线，不是任何模型的成绩。"
            )
        else:
            L.append(f"> ⚠ **{EVAL_MOCK_DISCLAIMER}**（`agent_mode: mock`，`is_real_model: false`）。Mock 下 C 复现 B，本报告只验证评测基建，不是任何模型的成绩。")
    else:
        L.append(f"> ℹ 真实模型调用（`agent_mode: live`，`is_real_model: true`，`model_id: {summary['model_id']}`）。")
    L.append("> 合成数据，不代表真实商店收益。小样本仅作探索，不宣称统计显著；不在此处下任何主观结论。")
    if not summary["frozen_suite_complete"]:
        L.append("> ⚠ 这不是完整的冻结评测集（自定义情景/种子/天数子集），仅作试跑或成本核算。")
    L.append("")
    L.append("## 1. 配置与元信息")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    cfg = summary["config"]
    for k, v in (
        ("suite", summary["suite"]), ("frozen_suite_complete", str(summary["frozen_suite_complete"]).lower()),
        ("run_tag", summary["run_tag"] or "—"), ("scenarios", ", ".join(summary["scenarios"])),
        ("seeds", ", ".join(map(str, summary["seeds"]))), ("days", summary["days"]),
        ("strategies", " ".join(summary["strategies"])), ("agent_mode", summary["agent_mode"]),
        ("is_real_model", str(summary["is_real_model"]).lower()), ("model_id", summary["model_id"]),
        ("prompt_version", summary["prompt_version"]), ("mock_profile", cfg["mock_profile"] or "—"),
        ("fault_plan", json.dumps(cfg["fault_plan"], ensure_ascii=False) if cfg["fault_plan"] else "—"),
        ("max_requests(整批全局上限)", cfg["max_requests"]), ("request_timeout_s", cfg["request_timeout_s"]),
        ("C 系统标签", summary["c_system_label"]),
    ):
        L.append(f"| {k} | {v} |")
    L.append("")
    L.append("## 2. 全量明细（每局一行；净收益 = 期末现金 − 初始现金；金额单位元）")
    L.append("")
    L.append("| 情景 | 种子 | A 净收益 | B 净收益 | C 净收益 | C−B | C−A | 未满足率 A/B/C | 过期率 A/B/C | C 回退天数 | C 请求数 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        L.append(
            f"| {r['scenario']} | {r['seed']} | {_eval_money(r['a_net_profit_cents'])} | {_eval_money(r['b_net_profit_cents'])} | "
            f"{_eval_money(r['c_net_profit_cents'])} | {_eval_syuan(r['c_minus_b_cents'])} | {_eval_syuan(r['c_minus_a_cents'])} | "
            f"{_eval_pct(r['a_unmet_rate'])} / {_eval_pct(r['b_unmet_rate'])} / {_eval_pct(r['c_unmet_rate'])} | "
            f"{_eval_pct(r['a_expired_rate'])} / {_eval_pct(r['b_expired_rate'])} / {_eval_pct(r['c_expired_rate'])} | "
            f"{r['c_fallback_days']}/{r['days'] - 1} | {r['c_requests']} |"
        )
    L.append("")
    L.append("## 3. 按情景统计（C−B）")
    L.append("")
    L.append("| 情景 | 局数 | C−B 全部（元） | 均值 | 胜/平/负 | 最差种子 |")
    L.append("|---|---|---|---|---|---|")
    for sc, g in summary["by_scenario"].items():
        L.append(
            f"| {sc} | {g['episodes']} | {', '.join(_eval_syuan(x) for x in g['c_minus_b_all_cents'])} | "
            f"{_eval_syuan(None if g['c_minus_b_mean_cents'] is None else round(g['c_minus_b_mean_cents']))} | "
            f"{g['wins']}/{g['ties']}/{g['losses']} | {g['worst_seed']}（{_eval_syuan(g['worst_c_minus_b_cents'])}） |"
        )
    L.append("")
    L.append("## 4. C 对 B 总览（展示全部局，不挑赢的）")
    L.append("")
    L.append(f"- 全部 {summary['episodes']} 局 C−B（分）：`{summary['c_minus_b_all_cents']}`")
    L.append(f"- 均值：{summary['c_minus_b_mean_cents']} 分；胜/平/负 = {summary['wins']}/{summary['ties']}/{summary['losses']}（胜 = C 净收益 > B）")
    if summary["c_minus_a_mean_cents"] is not None:
        L.append(f"- C−A 均值：{summary['c_minus_a_mean_cents']} 分（A 与 C 信息量与决策方式都不同，主要比较是 B 与 C）")
    L.append(f"- 系统口径：{summary['c_system_label']}（回退日按 B 的订单计入 C 的成绩，回退率见第 6 节）")
    L.append("")
    w = summary["worst_episode"]
    L.append(f"## 5. 最差一局：{w['scenario']} seed={w['seed']}（C−B = {_eval_syuan(w['c_minus_b_cents'])}）")
    L.append("")
    L.append(f"- 目录：`{w['episode_dir']}`")
    L.append(f"- 回放：`{w['replay_command']}`")
    L.append(f"- 归因：`{w['inspect_command']}`")
    L.append("")
    if worst_diff is None or not worst_diff["top_days"]:
        L.append("该局没有 C 相对 B 现金流更差的日子（逐日净现金流差均 ≥ 0），无关键分歧日。")
    else:
        L.append(f"逐日关键分歧（按当日净现金流差 C−B 升序，Top {len(worst_diff['top_days'])}；负数 = C 更不利）：")
        L.append("")
        L.append("| 日 | 净现金流差 | 收入差 | 采购差 | 缺货差(件) | 报废差(件) | 下单差异 C−B | 纠错 | 回退 | 当日新公告 |")
        L.append("|---|---|---|---|---|---|---|---|---|---|")
        for rec in worst_diff["top_days"]:
            ag = rec["target_decision"]["agent"] or {}
            delta = " ".join(f"{s}{v:+d}" for s, v in rec["order_diff"].items() if v) or "无"
            ann = ",".join(a["id"] for a in rec["new_announcements"]) or "—"
            fb = ag.get("fallback_reason") if ag.get("fallback") else "—"
            d = rec["diff"]
            L.append(
                f"| {rec['day']} | {_eval_syuan(d['net_cashflow_cents'])} | {_eval_syuan(d['revenue_cents'])} | {_eval_syuan(d['order_cost_cents'])} | "
                f"{d['unmet_units']:+d} | {d['expired_units']:+d} | {delta} | {'是' if ag.get('correction_used') else '否'} | {fb} | {ann} |"
            )
    L.append("")
    api = summary["model_api"]
    L.append("## 6. 模型 / API 开销与请求延迟（与虚拟经营现金严格分列）")
    L.append("")
    cost = "null（未设置单价或为 Mock）" if api["total_api_cost_usd"] is None else f"${api['total_api_cost_usd']}"
    L.append(f"- total_requests：{api['total_requests']}（整批上限 {api['max_requests']}）")
    L.append(f"- total_tokens：{api['total_tokens']}{'（估算）' if api['tokens_estimated'] else ''}")
    lat = api.get("latency") or {}
    if lat.get("count"):
        L.append(
            f"- 请求延迟(ms)：已计时 {lat['count']}/{api['total_requests']} 次请求；"
            f"mean={lat['mean_ms']} p50={lat['p50_ms']} p95={lat['p95_ms']} p99={lat['p99_ms']} "
            f"min={lat['min_ms']} max={lat['max_ms']} total={lat['total_ms']}；"
            f"未计时失败请求 {lat.get('untimed_requests', 0)} 次（latency_ms=null，不计入分位数）"
        )
    else:
        L.append("- 请求延迟(ms)：无已计时记录（超时 / API 错误没有 latency_ms，不计入分位数）")
    L.append(f"- total_api_cost_usd：{cost}")
    L.append(f"- 回退：{summary['fallback_days']}/{summary['decision_days']} 个决策日（overall_fallback_rate = {_eval_pct(summary['overall_fallback_rate'])}）；原因：`{json.dumps(summary['fallback_reasons'], ensure_ascii=False)}`")
    L.append(f"- 纠错：使用 {summary['corrections_used']} 次，成功 {summary['corrections_succeeded']} 次")
    L.append("")
    L.append("## 7. 人工失败复盘与改进复测（留白，待人工填写）")
    L.append("")
    L.append("> 本节由生成器故意留空，不含任何主观结论。请基于**真实模型**最差一局的回放（第 5 节命令）填写。")
    L.append("")
    L.append("### 7.1 失败定位（公告 → 工具返回 → 下单 → 次日结果）")
    L.append("")
    L.append("（待人工填写）")
    L.append("")
    L.append("### 7.2 提出的一项改动（例如新增 prompt_version，不得改写已冻结版本）")
    L.append("")
    L.append("（待人工填写）")
    L.append("")
    L.append("### 7.3 在独立复测集上复测（retest_v1：种子 201/202/203，不与 eval_v1 混用）")
    L.append("")
    L.append("```")
    L.append("python -m economy eval --suite retest_v1 --prompt-version <新版本> --run-tag <标签> [--agent-mode live --max-requests <预算>]")
    L.append("```")
    L.append("")
    L.append("（待人工填写复测结果与对比）")
    L.append("")
    L.append("## 8. 免责声明")
    L.append("")
    L.append(summary["disclaimer"])
    L.append("")
    return "\n".join(L)


# ------------------------------------------------------------------- the batch
def _load_resumable_episode(
    edir: Path, scenario: str, seed: int, settings: EvalSettings, adapter
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    """If ``edir`` already holds a valid completed episode matching the current
    scenario/seed/days/strategies/adapter/prompt_version, return (row, extra, agent_rep)."""
    if not all((edir / f).is_file() and (edir / f).stat().st_size > 0 for f in ("daily.csv", "replay.jsonl", "summary.json")):
        return None
    try:
        data = json.loads((edir / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("scenario") != scenario or data.get("seed") != seed or data.get("days") != settings.days:
        return None
    strats = data.get("strategies") or {}
    if not all(name in strats for name in settings.strategies):
        return None
    rep = (data.get("agent") or {}).get("C")
    if not isinstance(rep, dict):
        return None
    if (
        rep.get("agent_mode") != adapter.agent_mode
        or rep.get("is_real_model") != adapter.is_real_model
        or rep.get("model_id") != adapter.model_id
        or rep.get("prompt_version") != settings.prompt_version
    ):
        return None
    a = strats.get("A") if "A" in settings.strategies else None
    b, c = strats["B"], strats["C"]
    row = {
        "scenario": scenario,
        "seed": seed,
        "days": settings.days,
        "agent_mode": rep["agent_mode"],
        "is_real_model": rep["is_real_model"],
        "model_id": rep["model_id"],
        "prompt_version": rep["prompt_version"],
        "a_net_profit_cents": None if a is None else a["net_profit_cents"],
        "b_net_profit_cents": b["net_profit_cents"],
        "c_net_profit_cents": c["net_profit_cents"],
        "c_minus_b_cents": c["net_profit_cents"] - b["net_profit_cents"],
        "c_minus_a_cents": None if a is None else c["net_profit_cents"] - a["net_profit_cents"],
        "a_unmet_rate": None if a is None else a["unmet_rate"],
        "b_unmet_rate": b["unmet_rate"],
        "c_unmet_rate": c["unmet_rate"],
        "a_expired_rate": None if a is None else a["expired_rate"],
        "b_expired_rate": b["expired_rate"],
        "c_expired_rate": c["expired_rate"],
        "b_terminal_cost_cents": b["terminal_inventory_cost_cents"],
        "c_terminal_cost_cents": c["terminal_inventory_cost_cents"],
        "c_requests": rep["total_requests"],
        "c_total_tokens": rep["total_tokens"],
        "c_api_cost_usd": rep["estimated_api_cost_usd"],
        "c_fallback_days": rep["fallback_days"],
        "c_fallback_rate": rep["fallback_rate"],
        "c_system_label": EVAL_SYSTEM_LABEL,
    }
    latency_samples = _eval_latency_samples_from_replay(edir / "replay.jsonl")
    row.update(_eval_latency_fields(latency_stats(latency_samples)))
    extra = {
        "episode_dir": edir,
        "fallback_reasons": dict(rep["fallback_reasons"]),
        "decision_days": rep["decision_days"],
        "tokens_estimated": rep["tokens_estimated"],
        "corrections_used": rep["corrections_used"],
        "corrections_succeeded": rep["corrections_succeeded"],
        "latency_samples_ms": latency_samples,
    }
    return row, extra, rep


def run_eval(
    settings: EvalSettings,
    adapter,
    out_dir: str | Path,
    *,
    resume: bool = False,
    progress: Callable[[str], None] | None = None,
) -> EvalOutcome:
    """Run the whole batch and write every output file.  ``adapter`` is the model
    adapter for strategy C (offline mock by default in the CLI)."""
    if "B" not in settings.strategies or "C" not in settings.strategies:
        raise ValueError("eval compares C against B: --strategies must include both B and C")
    out = Path(out_dir)
    (out / "episodes").mkdir(parents=True, exist_ok=True)
    budget = RequestBudget(settings.max_requests)
    rows: list[dict[str, Any]] = []
    extras: list[dict[str, Any]] = []
    dirs: list[Path] = []
    total = len(settings.scenarios) * len(settings.seeds)
    idx = 0
    for scenario in settings.scenarios:
        for seed in settings.seeds:
            idx += 1
            edir = eval_episode_dir(out, scenario, seed, settings.days)
            if resume:
                cached = _load_resumable_episode(edir, scenario, seed, settings, adapter)
                if cached is not None:
                    row, extra, rep = cached
                    budget.used += int(rep["total_requests"])
                    budget.prompt_tokens += int(rep["prompt_tokens"])
                    budget.completion_tokens += int(rep["completion_tokens"])
                    budget.estimated = budget.estimated or bool(rep["tokens_estimated"])
                    rows.append(row)
                    extras.append(extra)
                    dirs.append(edir)
                    if progress is not None:
                        progress(
                            f"[{idx}/{total}] 复用已完成局 {scenario} seed={seed} | "
                            f"C-B={_eval_syuan(row['c_minus_b_cents'])} | 请求={row['c_requests']} | "
                            f"回退={row['c_fallback_days']}天 | 累计预算={budget.used}/{budget.limit}"
                        )
                    continue
            if progress is not None:
                progress(f"[{idx}/{total}] 开始运行 {scenario} seed={seed} ({settings.days}天)...")
            world = build_scenario(scenario, seed, settings.days)  # immutable; shared by A/B/C
            eps: dict[str, EpisodeResult] = {}
            for name in settings.strategies:
                if name == "C":
                    strategy = make_strategy(
                        "C", adapter=adapter, max_requests=settings.max_requests,
                        request_timeout_s=settings.request_timeout_s,
                        prompt_version=settings.prompt_version, budget=budget,
                    )
                else:
                    strategy = make_strategy(name)
                eps[name] = run_episode(world, strategy, DEFAULT_RULES)
            ep_list = [eps[n] for n in settings.strategies]
            edir.mkdir(parents=True, exist_ok=True)
            reporting.write_daily_csv(edir / "daily.csv", world, ep_list, DEFAULT_RULES)
            reporting.write_replay_jsonl(edir / "replay.jsonl", world, ep_list)
            reporting.write_summary_json(edir / "summary.json", world, ep_list)
            rep = eps["C"].agent
            row = _eval_row(world, eps)
            rows.append(row)
            extras.append({
                "episode_dir": edir, "fallback_reasons": dict(rep.fallback_reasons), "decision_days": rep.decision_days,
                "tokens_estimated": rep.tokens_estimated, "corrections_used": rep.corrections_used,
                "corrections_succeeded": rep.corrections_succeeded,
                "latency_samples_ms": _eval_latency_samples_from_decisions(eps["C"].decisions),
            })
            dirs.append(edir)
            if progress is not None:
                progress(
                    f"[{idx}/{total}] 完成 {scenario} seed={seed} | "
                    f"B={fmt_yuan(row['b_net_profit_cents'])} C={fmt_yuan(row['c_net_profit_cents'])} "
                    f"C-B={_eval_syuan(row['c_minus_b_cents'])} | 请求={row['c_requests']} | "
                    f"回退={row['c_fallback_days']}天 | 累计预算={budget.used}/{budget.limit}"
                )

    _eval_write_csv(out / "eval_results.csv", rows)
    summary = build_summary(settings, rows, extras, budget, out, adapter)
    (out / "eval_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    worst_dir = summary["worst_episode"]["episode_dir"]
    try:
        worst_diff = compute_diff(worst_dir, "B", "C", top=DEFAULT_TOP)
    except DiffError:  # pragma: no cover
        worst_diff = None
    (out / "eval_report.md").write_text(render_report(settings, rows, summary, worst_diff), encoding="utf-8")
    return EvalOutcome(out_dir=out, rows=rows, summary=summary, episode_dirs=dirs)


# --------------------------------------------------------------- secret hygiene
def scan_tree(root: str | Path, secrets: Sequence[str]) -> list[str]:
    """Scrub (and report) any API key found in ANY text file below ``root``."""
    hits: list[str] = []
    base = Path(root)
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        cleaned = redact(text, secrets)
        if cleaned != text:
            path.write_text(cleaned, encoding="utf-8")
            hits.append(str(path.relative_to(base)))
    return hits
