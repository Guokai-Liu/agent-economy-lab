"""M4: pure-Python data layer behind the Streamlit demo (``app.py``).

* Discovers saved experiments (single-episode directories written by ``run`` and
  batch directories written by ``eval``) under ``examples/`` and ``runs/``.
* Turns the files into plain dicts / lists the UI can render directly - so every
  piece of the page logic is unit-testable WITHOUT Streamlit (this module must
  never import it; a test enforces that).
* READ-ONLY: it only reads files that already exist.  It never builds a model
  adapter, never touches an API key, never runs a simulation.

Honesty rule: a result is shown as a *real model* result only when the saved
files say so consistently (``agent_mode == "live"`` and ``is_real_model is true``).
Anything else - mock, contradictory or missing fields - is never presented as a
real score.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from economy.config import SKU_IDS
from economy.inspect_diff import DiffError, compute_day_records, compute_diff
from economy.money import fmt_yuan
from economy.reporting import _tool_summary, load_replay

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROOTS: tuple[Path, ...] = (REPO_ROOT / "examples", REPO_ROOT / "runs")

STRATEGY_ORDER = ("A", "B", "C")
STRATEGY_LABELS = {"A": "A 历史规则", "B": "B 公告规则", "C": "C 工具型 Agent(+回退)"}
SKU_ZH = {"onigiri": "饭团", "bread": "面包", "water": "瓶装水"}

SYNTHETIC_NOTICE = "全部为合成数据，不代表真实商店收益；没有企业委托或赛事背书。"
MOCK_NOTICE = "离线模拟响应，不计入真实模型成绩"
LIVE_NOTICE = "真实模型调用；单局单种子结果仅作探索，不代表统计显著"

_STR_COLUMNS = {"scenario", "strategy", "weekday", "order_status", "cash_check"}
_SKIP_DIRS = {"__pycache__", "node_modules"}


class UiDataError(ValueError):
    """A saved experiment directory is missing files or cannot be parsed."""


# ------------------------------------------------------------------- discovery
@dataclass(frozen=True)
class ExperimentRef:
    kind: str  # "episode" | "eval"
    group: str  # name of the root directory it was found under ("examples" / "runs")
    name: str  # path relative to that root, "/"-separated
    path: Path

    @property
    def key(self) -> str:
        return f"{self.group}/{self.name}"

    @property
    def kind_label(self) -> str:
        return "单局回放" if self.kind == "episode" else "批量评测"


def is_episode_dir(p: Path) -> bool:
    return all((p / f).is_file() for f in ("daily.csv", "replay.jsonl", "summary.json"))


def is_eval_dir(p: Path) -> bool:
    return (p / "eval_summary.json").is_file() and (p / "eval_results.csv").is_file() and (p / "episodes").is_dir()


def _scan(root: Path, group: str, rel: str, depth: int, max_depth: int, out: list[ExperimentRef]) -> None:
    try:
        children = sorted(c for c in root.iterdir() if c.is_dir())
    except OSError:
        return
    for child in children:
        if child.name.startswith((".", "_")) or child.name in _SKIP_DIRS:
            continue
        name = f"{rel}/{child.name}" if rel else child.name
        if is_eval_dir(child):
            out.append(ExperimentRef("eval", group, name, child))
        elif is_episode_dir(child):
            out.append(ExperimentRef("episode", group, name, child))
        elif depth < max_depth:
            _scan(child, group, name, depth + 1, max_depth, out)


def discover_experiments(roots: Sequence[str | Path] | None = None, max_depth: int = 3) -> list[ExperimentRef]:
    """Saved experiments under each root, roots in the given order (default
    ``examples/`` then ``runs/``), names sorted inside a root.  Episode folders that
    live INSIDE an eval directory are not listed separately: open them via the eval."""
    found: list[ExperimentRef] = []
    for root in (DEFAULT_ROOTS if roots is None else [Path(r) for r in roots]):
        root = Path(root)
        if root.is_dir():
            _scan(root, root.name, "", 1, max_depth, found)
    return found


def group_experiments(refs: Sequence[ExperimentRef]) -> dict[str, list[ExperimentRef]]:
    groups: dict[str, list[ExperimentRef]] = {}
    for r in refs:
        groups.setdefault(r.group, []).append(r)
    return groups


def display_path(p: str | Path, root: Path = REPO_ROOT) -> str:
    """Path as shown to a visitor: relative to the repository when possible."""
    p = Path(p)
    try:
        return p.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return p.as_posix()


def path_signature(p: str | Path) -> tuple[int, ...]:
    """Cheap change detector for cache keys (mtimes of the files that matter)."""
    p = Path(p)
    names = ("daily.csv", "replay.jsonl", "summary.json", "eval_summary.json", "eval_results.csv")
    return tuple((p / n).stat().st_mtime_ns for n in names if (p / n).is_file())


# ------------------------------------------------------------------ mode badge
@dataclass(frozen=True)
class ModeBadge:
    kind: str  # "real" | "mock" | "rules_only" | "unknown"
    headline: str
    detail: str
    agent_mode: str | None = None
    is_real_model: bool | None = None
    model_id: str | None = None
    prompt_version: str | None = None

    @property
    def is_real(self) -> bool:
        return self.kind == "real"


def badge_from_agent(agent: dict[str, Any] | None) -> ModeBadge:
    """``agent`` = the saved agent block of strategy C (or None for rule-only runs)."""
    if not agent:
        return ModeBadge("rules_only", "仅规则策略(A/B)：本实验没有模型调用", "没有真实模型成绩；这里展示的是确定性规则策略的仿真结果。")
    mode, real = agent.get("agent_mode"), agent.get("is_real_model")
    model, prompt = agent.get("model_id"), agent.get("prompt_version")
    meta = dict(agent_mode=mode, is_real_model=real, model_id=model, prompt_version=prompt)
    if mode == "live" and real is True:
        return ModeBadge("real", f"真实模型调用 · model_id={model} · prompt={prompt}",
                         LIVE_NOTICE + "；回退日按策略 B 的订单计入 C 的成绩（系统口径 Agent+回退）。", **meta)
    if mode == "mock" and real is False:
        if prompt == "c-v2-no-ref":
            detail = (
                "Mock 模型是由消息决定的确定性脚本：valid 配置下只按 forecast_sales 的公开字段独立计算订单，"
                "不读取参考订单；fault 配置下按计划注入故障。它只验证无参考订单管线、校验与回退，不衡量任何模型能力。"
            )
            return ModeBadge("mock", f"{MOCK_NOTICE}（model_id={model} · prompt={prompt}）", detail, **meta)
        return ModeBadge("mock", f"{MOCK_NOTICE}（model_id={model} · prompt={prompt}）",
                         "Mock 模型是由消息决定的确定性脚本：valid 配置下 C 复现 B 的参考订货量，fault 配置下按计划注入故障。"
                         "它只验证管线、校验与回退，不衡量任何模型能力。", **meta)
    return ModeBadge("unknown", "无法确认模型模式（字段缺失或相互矛盾）：按未验证处理，不当作真实成绩",
                     f"agent_mode={mode!r}, is_real_model={real!r}", **meta)


# --------------------------------------------------------------- episode loading
def _num(text: str) -> Any:
    try:
        return int(text)
    except (TypeError, ValueError):
        return text


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UiDataError(f"cannot read {path.name}: {exc}") from None


def _read_daily(path: Path) -> dict[str, dict[int, dict[str, Any]]]:
    rows: dict[str, dict[int, dict[str, Any]]] = {}
    try:
        with path.open(encoding="utf-8", newline="") as fh:
            for raw in csv.DictReader(fh):
                row = {k: (v if k in _STR_COLUMNS else _num(v)) for k, v in raw.items()}
                rows.setdefault(row["strategy"], {})[int(row["day"])] = row
    except (OSError, KeyError, ValueError) as exc:
        raise UiDataError(f"cannot read daily.csv: {exc}") from None
    return rows


@dataclass
class Episode:
    path: Path
    summary: dict[str, Any]
    meta: dict[str, Any]
    events: list[dict[str, Any]]
    rows: dict[str, dict[int, dict[str, Any]]]
    strategies: list[str]
    scenario: str
    seed: int
    days: int
    badge: ModeBadge
    announcements: list[dict[str, Any]]
    decisions: dict[tuple[str, int], dict[str, Any]] = field(repr=False)
    results: dict[tuple[str, int], dict[str, Any]] = field(repr=False)
    truth_events: list[dict[str, Any]] = field(default_factory=list)


def load_episode(path: str | Path) -> Episode:
    p = Path(path)
    if not is_episode_dir(p):
        raise UiDataError(f"{p} is not a saved episode (needs daily.csv, replay.jsonl, summary.json)")
    summary = _read_json(p / "summary.json")
    try:
        events = load_replay(p / "replay.jsonl")
    except (OSError, ValueError) as exc:
        raise UiDataError(f"cannot read replay.jsonl: {exc}") from None
    rows = _read_daily(p / "daily.csv")
    meta = next((e for e in events if e.get("type") == "run_meta"), {})
    names = [n for n in STRATEGY_ORDER if n in rows] + [n for n in sorted(rows) if n not in STRATEGY_ORDER]
    agent = (summary.get("agent") or {}).get("C") or next(iter((summary.get("agent") or {}).values()), None)
    truth = next((e for e in events if e.get("type") == "world_truth"), {})
    return Episode(
        path=p, summary=summary, meta=meta, events=events, rows=rows, strategies=names,
        scenario=str(summary.get("scenario", meta.get("scenario", "?"))), seed=int(summary.get("seed", meta.get("seed", 0))),
        days=int(summary.get("days", meta.get("days", 0))), badge=badge_from_agent(agent),
        announcements=[e["announcement"] for e in events if e.get("type") == "announcement"],
        decisions={(e["strategy"], e["day"]): e for e in events if e.get("type") == "decision"},
        results={(e["strategy"], e["day"]): e["result"] for e in events if e.get("type") == "day_result"},
        truth_events=list(truth.get("events", [])),
    )


def strategy_label(name: str) -> str:
    return STRATEGY_LABELS.get(name, name)


def default_day(ep: Episode) -> int:
    """Where the page opens: the first day strategy C was corrected / fell back (the
    interesting day of a fault run); else day 8 on the demo storyline; else the first
    day an announcement appeared; else day 1."""
    for d in range(1, ep.days + 1):
        tr = _trace(ep.decisions.get(("C", d)))
        if tr and (tr.get("fallback") or tr.get("correction_used")):
            return d
    if ep.scenario == "demo" and ep.days >= 8:
        return 8
    if ep.announcements:
        return min(max(1, ep.announcements[0]["published_day"]), max(1, ep.days))
    return 1


def quick_days(ep: Episode) -> list[int]:
    """Shortcut buttons: days 8/9/10 on the demo storyline, none elsewhere."""
    return [8, 9, 10] if ep.scenario == "demo" and ep.days >= 10 else []


# ------------------------------------------------------------------ summary table
def _ui_float(x: Any) -> float | None:
    return None if x is None else float(x)


def summary_rows(ep: Episode) -> list[dict[str, Any]]:
    """One row per strategy.  Virtual-store figures and model/API figures are separate
    keys (the latter are None for rule strategies)."""
    agents = ep.summary.get("agent") or {}
    out = []
    for name in ep.strategies:
        s = (ep.summary.get("strategies") or {}).get(name)
        if s is None:
            continue
        a = agents.get(name)
        out.append({
            "strategy": name, "label": strategy_label(name),
            # virtual store cash
            "net_profit_cents": s["net_profit_cents"], "final_cash_cents": s["final_cash_cents"],
            "revenue_cents": s["revenue_cents"], "purchases_cents": s["purchases_cents"],
            "unmet_units": s["unmet_units"], "demand_units": s["demand_units"], "unmet_rate": _ui_float(s["unmet_rate"]),
            "expired_units": s["expired_units"], "expired_rate": _ui_float(s["expired_rate"]),
            "terminal_inventory_units": s["terminal_inventory_units"],
            "terminal_inventory_cost_cents": s["terminal_inventory_cost_cents"],
            "rejected_orders": s["rejected_orders"],
            # model / API (kept apart from the cash above)
            "has_model": a is not None,
            "requests": None if a is None else a["total_requests"],
            "total_tokens": None if a is None else a["total_tokens"],
            "tokens_estimated": None if a is None else a["tokens_estimated"],
            "api_cost_usd": None if a is None else a["estimated_api_cost_usd"],
            "fallback_days": None if a is None else a["fallback_days"],
            "fallback_rate": None if a is None else _ui_float(a["fallback_rate"]),
            "fallback_reasons": None if a is None else dict(a["fallback_reasons"]),
        })
    return out


def timeline(ep: Episode, strategy: str) -> list[dict[str, Any]]:
    """Daily series (evaluator-side view) for one strategy, straight from daily.csv."""
    if strategy not in ep.rows:
        raise UiDataError(f"strategy {strategy} not in this episode (has: {', '.join(ep.strategies)})")
    out = []
    for day in sorted(ep.rows[strategy]):
        r = ep.rows[strategy][day]
        rec: dict[str, Any] = {
            "day": day, "weekday": r["weekday"], "is_weekend": bool(r["is_weekend"]),
            "cash_close_cents": r["cash_close_cents"], "revenue_cents": r["revenue_cents"], "order_cost_cents": r["order_cost_cents"],
            "unmet_units": sum(r[f"{s}_unmet"] for s in SKU_IDS), "expired_units": sum(r[f"{s}_expired"] for s in SKU_IDS),
        }
        for s in SKU_IDS:
            for col in ("demand", "sold", "unmet", "expired"):
                rec[f"{s}_{col}"] = r[f"{s}_{col}"]
        out.append(rec)
    return out


def cash_curves(ep: Episode, strategies: Sequence[str] | None = None) -> dict[str, list[tuple[int, int]]]:
    return {n: [(t["day"], t["cash_close_cents"]) for t in timeline(ep, n)] for n in (strategies or ep.strategies) if n in ep.rows}


# --------------------------------------------------------------- day detail
def _trace(decision: dict[str, Any] | None) -> dict[str, Any] | None:
    tr = (((decision or {}).get("proposal")) or {}).get("trace")
    return tr if tr and tr.get("agent") else None


def agent_steps(trace: dict[str, Any]) -> list[dict[str, Any]]:
    """Strategy C's day as an ordered list of steps ``{status, title, text}``:
    tool calls -> final reply -> validation / correction -> fallback or acceptance."""
    calls: dict[int, list[dict[str, Any]]] = {}
    for c in trace["tool_calls"]:
        calls.setdefault(c["request_index"], []).append(c)
    val = {v["request_index"]: v for v in trace["validation_attempts"]}
    steps: list[dict[str, Any]] = []
    for req in trace["requests"]:
        i, outcome = req["index"], req.get("outcome")
        lat = "-" if req.get("latency_ms") is None else f"{req['latency_ms']}ms"
        if outcome in ("timeout", "api_error"):
            steps.append({"status": "fail", "title": f"请求{i} ({lat}): {outcome}", "text": str(req.get("error", ""))})
        elif outcome == "tool_calls":
            for c in calls.get(i, []):
                bad = "error" in c["result"]
                steps.append({"status": "fail" if bad else "ok", "title": f"请求{i} ({lat}): 调用 {c['name']}",
                              "text": f"参数 {json.dumps(c['arguments'], ensure_ascii=False, sort_keys=True)} → {_tool_summary(c)}"})
        else:
            content = (req.get("assistant") or {}).get("content") or "(空)"
            steps.append({"status": "info", "title": f"请求{i} ({lat}): 最终回复", "text": content})
            v = val.get(i)
            if v is None:
                continue
            if v["ok"]:
                steps.append({"status": "ok", "title": "校验通过" + ("（纠错后修复）" if v["correction_attempt"] else ""), "text": ""})
            else:
                why = v["reasons"] or v["detail"]
                tail = "纠错后仍不合规" if v["correction_attempt"] else "发送纠错请求（仅此一次）"
                steps.append({"status": "fail", "title": f"校验失败 [{v['error_type']}] → {tail}", "text": json.dumps(why, ensure_ascii=False)})
    if trace["fallback"]:
        steps.append({"status": "fail", "title": f"已回退到策略 B：fallback_reason={trace['fallback_reason']}",
                      "text": "实际执行 B 订单 " + json.dumps(trace["final_order"]["quantities"], ensure_ascii=False)})
    else:
        steps.append({"status": "ok", "title": "采用模型订单（fallback=false）",
                      "text": "实际执行 " + json.dumps(trace["final_order"]["quantities"], ensure_ascii=False)})
    return steps


def _agent_view(trace: dict[str, Any] | None) -> dict[str, Any] | None:
    if trace is None:
        return None
    return {
        "agent_mode": trace["agent_mode"], "is_real_model": trace["is_real_model"], "model_id": trace["model_id"],
        "prompt_version": trace["prompt_version"], "fallback": trace["fallback"], "fallback_reason": trace["fallback_reason"],
        "correction_used": trace["correction_used"], "requests_used_today": trace["requests_used_today"],
        "final_source": trace["final_order"]["source"],
        "requests": [{"index": r["index"], "outcome": r.get("outcome"), "latency_ms": r.get("latency_ms"), "usage": r.get("usage"),
                      "error": r.get("error")} for r in trace["requests"]],
        "tool_calls": [{"request_index": c["request_index"], "name": c["name"], "arguments": c["arguments"], "result": c["result"],
                        "summary": _tool_summary(c)} for c in trace["tool_calls"]],
        "validation_attempts": list(trace["validation_attempts"]),
        "steps": agent_steps(trace),
    }


def load_day_records(path: str | Path, base: str = "B", target: str = "C") -> dict[int, dict[str, Any]]:
    """Per-day ``target - base`` comparison records (from ``inspect_diff``); {} if impossible."""
    try:
        return compute_day_records(path, base, target)
    except DiffError:
        return {}


def day_detail(ep: Episode, day: int, strategies: Sequence[str] | None = None, base: str = "B", target: str = "C",
               records: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Everything the UI shows for one day:
    announcements -> inventory -> each strategy's order / agent trace -> outcome -> base-vs-target diff."""
    if not 1 <= day <= ep.days:
        raise UiDataError(f"day {day} outside 1..{ep.days}")
    names = [n for n in (strategies or ep.strategies) if n in ep.rows]
    per: dict[str, Any] = {}
    visible: list[dict[str, Any]] | None = None
    for n in names:
        dec = ep.decisions.get((n, day))
        proposal = (dec or {}).get("proposal")
        snap = (dec or {}).get("snapshot")
        if snap is not None and visible is None:
            visible = list(snap["announcements"])
        res = ep.results.get((n, day))
        per[n] = {
            "label": strategy_label(n), "has_decision": dec is not None,
            "cash_before_cents": None if snap is None else snap["cash_cents"],
            "inventory": [] if snap is None else list(snap["inventory"]),
            "history_days": 0 if snap is None else len(snap["sales_history"]),
            "order": None if proposal is None else dict(proposal["quantities"]),
            "order_result": (dec or {}).get("order_result"),
            "rationale": None if proposal is None else proposal["rationale"],
            "cited_announcement_ids": [] if proposal is None else list(proposal["cited_announcement_ids"]),
            "agent": _agent_view(_trace(dec)),
            "outcome": None if res is None else {
                "revenue_cents": res["revenue_cents"], "order_cost_cents": res["order_cost_cents"], "cash_close_cents": res["cash_close_cents"],
                "per_sku": {s: {k: v[k] for k in ("demand", "sold", "unmet", "expired", "closing_units")} for s, v in res["per_sku"].items()},
            },
        }
    if visible is None:
        visible = [a for a in ep.announcements if a["published_day"] <= day]
    comparison, error = None, None
    if base in ep.rows and target in ep.rows and base != target:
        recs = records if records is not None else load_day_records(ep.path, base, target)
        comparison = recs.get(day)
        if comparison is None:
            error = "无法生成对比记录"
    return {
        "day": day, "weekday": ep.rows[names[0]][day]["weekday"] if names else "", "is_last_day": day == ep.days,
        "new_announcements": [a for a in ep.announcements if a["published_day"] == day],
        "visible_announcements": visible, "strategies": per,
        "base": base, "target": target, "comparison": comparison, "comparison_error": error,
    }


# --------------------------------------------------------------------- eval
@dataclass
class EvalData:
    path: Path
    summary: dict[str, Any]
    rows: list[dict[str, Any]]
    badge: ModeBadge


_FLOAT_COLUMNS = {"a_unmet_rate", "b_unmet_rate", "c_unmet_rate", "a_expired_rate", "b_expired_rate", "c_expired_rate",
                  "c_api_cost_usd", "c_fallback_rate", "c_latency_mean_ms"}
_STR_EVAL = {"scenario", "agent_mode", "model_id", "prompt_version", "c_system_label"}


def _ui_eval_cell(col: str, text: str) -> Any:
    if col == "is_real_model":
        return text == "true"
    if col in _STR_EVAL:
        return text
    if text == "":
        return None
    return float(text) if col in _FLOAT_COLUMNS else int(text)


def load_eval(path: str | Path) -> EvalData:
    p = Path(path)
    if not is_eval_dir(p):
        raise UiDataError(f"{p} is not a saved evaluation (needs eval_summary.json, eval_results.csv, episodes/)")
    summary = _read_json(p / "eval_summary.json")
    try:
        with (p / "eval_results.csv").open(encoding="utf-8", newline="") as fh:
            rows = [{k: _ui_eval_cell(k, v) for k, v in r.items()} for r in csv.DictReader(fh)]
    except (OSError, ValueError) as exc:
        raise UiDataError(f"cannot read eval_results.csv: {exc}") from None
    if not rows:
        raise UiDataError("eval_results.csv has no rows")
    agent = {"agent_mode": summary.get("agent_mode"), "is_real_model": summary.get("is_real_model"),
             "model_id": summary.get("model_id"), "prompt_version": summary.get("prompt_version")}
    return EvalData(path=p, summary=summary, rows=rows, badge=badge_from_agent(agent))


def eval_episode_path(ed: EvalData, row: dict[str, Any]) -> Path:
    return ed.path / "episodes" / f"{row['scenario']}_seed{row['seed']}_days{row['days']}"


def eval_episode_options(ed: EvalData) -> list[dict[str, Any]]:
    return [{"label": f"{r['scenario']} · seed {r['seed']} · C−B {fmt_signed(r['c_minus_b_cents'])}", "path": eval_episode_path(ed, r), "row": r}
            for r in ed.rows]


def fmt_signed(cents: int | None) -> str:
    if cents is None:
        return "—"
    if cents == 0:
        return fmt_yuan(0)
    return ("+" if cents > 0 else "-") + fmt_yuan(abs(cents))


def worst_row(ed: EvalData) -> dict[str, Any]:
    """The episode with the lowest C−B (first one on ties) - recomputed from the table."""
    return min(ed.rows, key=lambda r: r["c_minus_b_cents"])


def worst_target(ed: EvalData, top: int = 5) -> dict[str, Any]:
    """Where "jump to the worst episode" lands: that episode and its most adverse day
    (C vs B).  ``day`` is None when C was never worse than B on any day."""
    row = worst_row(ed)
    ep_path = eval_episode_path(ed, row)
    top_days: list[dict[str, Any]] = []
    try:
        top_days = compute_diff(ep_path, "B", "C", top=top)["top_days"]
    except DiffError:
        pass
    return {"row": row, "episode_path": ep_path, "top_days": top_days, "day": top_days[0]["day"] if top_days else None}


def eval_overview(ed: EvalData) -> dict[str, Any]:
    s, rows = ed.summary, ed.rows
    diffs = [r["c_minus_b_cents"] for r in rows]
    wt = worst_target(ed)
    scen = []
    for sc, g in (s.get("by_scenario") or {}).items():
        scen.append({"scenario": sc, "episodes": g["episodes"], "c_minus_b_all_cents": g["c_minus_b_all_cents"],
                     "c_minus_b_mean_cents": g["c_minus_b_mean_cents"], "wins": g["wins"], "ties": g["ties"], "losses": g["losses"],
                     "worst_seed": g["worst_seed"], "worst_c_minus_b_cents": g["worst_c_minus_b_cents"]})
    return {
        "badge": ed.badge, "suite": s.get("suite"), "run_tag": s.get("run_tag"), "frozen_suite_complete": s.get("frozen_suite_complete"),
        "episodes": len(rows), "days": s.get("days"), "disclaimer": s.get("disclaimer", ""),
        "rows": rows,  # every episode, losses included
        "c_minus_b_all_cents": diffs, "c_minus_b_mean_cents": s.get("c_minus_b_mean_cents"),
        "wins": sum(d > 0 for d in diffs), "ties": sum(d == 0 for d in diffs), "losses": sum(d < 0 for d in diffs),
        "by_scenario": scen, "worst": wt,
        "model_api": s.get("model_api", {}), "latency": s.get("latency", {}),
        "fallback_rate": s.get("overall_fallback_rate"),
        "fallback_reasons": s.get("fallback_reasons", {}), "fallback_days": s.get("fallback_days"), "decision_days": s.get("decision_days"),
        "worst_commands": {"replay": s.get("worst_episode", {}).get("replay_command"), "inspect": s.get("worst_episode", {}).get("inspect_command")},
    }
