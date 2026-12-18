"""M3: day-by-day attribution for ONE finished episode (``python -m economy inspect-diff``).

Reads only the files a run already wrote (``daily.csv`` + ``replay.jsonl``) and
compares two strategies (``target`` against ``base``) day by day:

    announcement  ->  tool returns  ->  order  ->  same-day / next-day outcome

All differences are ``target - base``; for cash flow a NEGATIVE number is bad for
the target.  Money stays in integer cents.  The per-day net cash flows
(revenue - purchases) of days 1..N sum EXACTLY to the final net-profit
difference, because the day-0 public order is identical for every strategy;
``reconciled`` reports this check.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from economy.config import SKU_IDS
from economy.money import fmt_yuan
from economy.reporting import _tool_summary, load_replay

DEFAULT_TOP = 5
_DIFF_ZH = {"onigiri": "饭团", "bread": "面包", "water": "瓶装水"}
_DIFF_KEYS = ("revenue_cents", "order_cost_cents", "net_cashflow_cents", "unmet_units", "expired_units", "cash_close_cents")


class DiffError(ValueError):
    """Bad input (missing files, unknown strategy, inconsistent files)."""


def _diff_trim(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _diff_load_daily(path: Path) -> dict[str, dict[int, dict[str, str]]]:
    rows: dict[str, dict[int, dict[str, str]]] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            rows.setdefault(r["strategy"], {})[int(r["day"])] = r
    return rows


def _diff_metrics(row: dict[str, str]) -> dict[str, Any]:
    revenue, cost = int(row["revenue_cents"]), int(row["order_cost_cents"])
    return {
        "revenue_cents": revenue,
        "order_cost_cents": cost,
        "net_cashflow_cents": revenue - cost,
        "unmet_units": sum(int(row[f"{s}_unmet"]) for s in SKU_IDS),
        "expired_units": sum(int(row[f"{s}_expired"]) for s in SKU_IDS),
        "cash_close_cents": int(row["cash_close_cents"]),
        "order": {s: int(row[f"{s}_ordered_for_next_day"]) for s in SKU_IDS},
    }


def _diff_subtract(a: dict[str, Any], b: dict[str, Any]) -> dict[str, int]:
    return {k: a[k] - b[k] for k in _DIFF_KEYS}


def _diff_agent_info(decision: dict[str, Any] | None) -> dict[str, Any] | None:
    trace = (((decision or {}).get("proposal")) or {}).get("trace") or {}
    if not trace.get("agent"):
        return None
    return {
        "agent_mode": trace["agent_mode"],
        "is_real_model": trace["is_real_model"],
        "fallback": trace["fallback"],
        "fallback_reason": trace["fallback_reason"],
        "correction_used": trace["correction_used"],
        "requests_used_today": trace["requests_used_today"],
        "final_source": trace["final_order"]["source"],
        "tool_calls": [{"name": c["name"], "summary": _tool_summary(c)} for c in trace["tool_calls"]],
        "validation_failures": [
            {"request_index": v["request_index"], "error_type": v["error_type"], "reasons": v["reasons"], "detail": v["detail"]}
            for v in trace["validation_attempts"] if not v["ok"]
        ],
        "transport_errors": [r["outcome"] for r in trace["requests"] if r.get("outcome") in ("timeout", "api_error")],
    }


def _diff_decision_view(decision: dict[str, Any] | None) -> dict[str, Any]:
    proposal = (decision or {}).get("proposal")
    return {
        "has_decision": decision is not None,
        "rationale": proposal["rationale"] if proposal else None,
        "cited_announcement_ids": list(proposal["cited_announcement_ids"]) if proposal else [],
        "order_accepted": ((decision or {}).get("order_result") or {}).get("accepted"),
        "agent": _diff_agent_info(decision),
    }


def _compute(episode_dir: str | Path, base: str, target: str, top: int) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    d = Path(episode_dir)
    daily_path, replay_path = d / "daily.csv", d / "replay.jsonl"
    for p in (daily_path, replay_path):
        if not p.exists():
            raise DiffError(f"{p} not found (expected an episode directory written by `run` or `eval`)")
    if base == target:
        raise DiffError("--base and --target must be different strategies")
    if top < 1:
        raise DiffError("--top must be >= 1")

    rows = _diff_load_daily(daily_path)
    for name in (base, target):
        if name not in rows:
            raise DiffError(f"strategy '{name}' not found in {daily_path}; available: {', '.join(sorted(rows))}")
    events = load_replay(replay_path)
    meta = next((e for e in events if e["type"] == "run_meta"), {})
    decisions = {(e["strategy"], e["day"]): e for e in events if e["type"] == "decision"}
    results = {(e["strategy"], e["day"]): e["result"] for e in events if e["type"] == "day_result"}
    summaries = {e["strategy"]: e["summary"] for e in events if e["type"] == "summary"}
    announcements: dict[int, list[dict[str, Any]]] = {}
    for e in events:
        if e["type"] == "announcement":
            announcements.setdefault(e["day"], []).append(e["announcement"])
    for name in (base, target):
        if name not in summaries:
            raise DiffError(f"replay.jsonl has no summary for strategy '{name}'")

    days = sorted(rows[base])
    if sorted(rows[target]) != days:
        raise DiffError("the two strategies cover different days")

    metrics: dict[str, dict[int, dict[str, Any]]] = {base: {}, target: {}}
    for name in (base, target):
        for day in days:
            m = _diff_metrics(rows[name][day])
            res = results.get((name, day))
            if res is not None and (res["revenue_cents"] != m["revenue_cents"] or res["order_cost_cents"] != m["order_cost_cents"]
                                    or res["cash_close_cents"] != m["cash_close_cents"]):
                raise DiffError(f"daily.csv and replay.jsonl disagree on strategy {name}, day {day}")
            metrics[name][day] = m

    per_day: dict[int, dict[str, Any]] = {}
    for day in days:
        diff = _diff_subtract(metrics[target][day], metrics[base][day])
        ob, ot = metrics[base][day]["order"], metrics[target][day]["order"]
        tgt_dec, base_dec = decisions.get((target, day)), decisions.get((base, day))
        snap_ids = [a["id"] for a in ((tgt_dec or base_dec or {}).get("snapshot") or {}).get("announcements", [])]
        per_day[day] = {
            "day": day,
            "weekday": rows[base][day]["weekday"],
            "base": {k: metrics[base][day][k] for k in _DIFF_KEYS},
            "target": {k: metrics[target][day][k] for k in _DIFF_KEYS},
            "diff": diff,
            "order_base": ob,
            "order_target": ot,
            "order_diff": {s: ot[s] - ob[s] for s in SKU_IDS},
            "order_differs": ob != ot,
            "new_announcements": [
                {"id": a["id"], "title": a["title"], "retracts_id": a.get("retracts_id")} for a in announcements.get(day, [])
            ],
            "visible_announcement_ids": snap_ids,
            "base_decision": _diff_decision_view(base_dec),
            "target_decision": _diff_decision_view(tgt_dec),
        }
    for day in days:
        nxt = per_day.get(day + 1)
        per_day[day]["next_day"] = (
            None if nxt is None else {"day": day + 1, **{k: nxt["diff"][k] for k in ("revenue_cents", "order_cost_cents", "net_cashflow_cents", "unmet_units", "expired_units")}}
        )

    net_base, net_target = summaries[base]["net_profit_cents"], summaries[target]["net_profit_cents"]
    sum_cf = sum(per_day[day]["diff"]["net_cashflow_cents"] for day in days)
    adverse = sorted((day for day in days if per_day[day]["diff"]["net_cashflow_cents"] < 0),
                     key=lambda day: (per_day[day]["diff"]["net_cashflow_cents"], day))
    tgt_agent = (meta.get("agent") or {}).get(target)
    result = {
        "episode_dir": str(d),
        "scenario": meta.get("scenario"),
        "seed": meta.get("seed"),
        "days": len(days),
        "base": base,
        "target": target,
        "agent_mode": None if tgt_agent is None else tgt_agent["agent_mode"],
        "is_real_model": None if tgt_agent is None else tgt_agent["is_real_model"],
        "base_net_profit_cents": net_base,
        "target_net_profit_cents": net_target,
        "net_profit_diff_cents": net_target - net_base,
        "sum_daily_net_cashflow_diff_cents": sum_cf,
        "reconciled": sum_cf == net_target - net_base,
        "totals_diff": {
            "revenue_cents": sum(per_day[x]["diff"]["revenue_cents"] for x in days),
            "order_cost_cents": sum(per_day[x]["diff"]["order_cost_cents"] for x in days),
            "unmet_units": sum(per_day[x]["diff"]["unmet_units"] for x in days),
            "expired_units": sum(per_day[x]["diff"]["expired_units"] for x in days),
        },
        "order_diff_days": [x for x in days if per_day[x]["order_differs"]],
        "target_fallback_days": [x for x in days if (per_day[x]["target_decision"]["agent"] or {}).get("fallback")],
        "target_correction_days": [x for x in days if (per_day[x]["target_decision"]["agent"] or {}).get("correction_used")],
        "adverse_day_count": len(adverse),
        "top": top,
        "top_days": [per_day[x] for x in adverse[:top]],
    }
    return result, per_day


def compute_diff(episode_dir: str | Path, base: str = "B", target: str = "C", top: int = DEFAULT_TOP) -> dict[str, Any]:
    """Header + Top-N most adverse days (``target - base``)."""
    return _compute(episode_dir, base, target, top)[0]


def compute_day_records(episode_dir: str | Path, base: str = "B", target: str = "C") -> dict[int, dict[str, Any]]:
    """The same per-day record that ``top_days`` contains, for EVERY day (used by the UI)."""
    return _compute(episode_dir, base, target, DEFAULT_TOP)[1]


# ------------------------------------------------------------------ rendering
def _diff_syuan(cents: int) -> str:
    if cents == 0:
        return fmt_yuan(0)
    return ("+" if cents > 0 else "-") + fmt_yuan(abs(cents))


def _diff_sint(n: int) -> str:
    return f"{n:+d}" if n else "0"


def _diff_order(order: dict[str, int]) -> str:
    return " / ".join(f"{_DIFF_ZH.get(s, s)} {order[s]}" for s in order)


def _diff_order_delta(delta: dict[str, int]) -> str:
    parts = [f"{_DIFF_ZH.get(s, s)}{_diff_sint(v)}" for s, v in delta.items() if v]
    return " ".join(parts) if parts else "无差异"


def render_day_block(rec: dict[str, Any], base: str, target: str, rank: int | None = None) -> list[str]:
    diff = rec["diff"]
    head = f"#{rank} " if rank else ""
    lines = [
        f"{head}第 {rec['day']} 天 {rec['weekday']}  净现金流差 {_diff_syuan(diff['net_cashflow_cents'])} "
        f"(收入差 {_diff_syuan(diff['revenue_cents'])}, 采购差 {_diff_syuan(diff['order_cost_cents'])})  "
        f"缺货差 {_diff_sint(diff['unmet_units'])} 件  报废差 {_diff_sint(diff['expired_units'])} 件"
    ]
    new = rec["new_announcements"]
    if new:
        lines.append("   公告(当日新发布): " + "; ".join(
            f"{a['id']}《{a['title']}》" + (f"[撤回 {a['retracts_id']}]" if a["retracts_id"] else "") for a in new))
    lines.append(f"   公告(决策时可见): {','.join(rec['visible_announcement_ids']) or '无'}")
    for label, name, order, dec in (("base", base, rec["order_base"], rec["base_decision"]),
                                    ("target", target, rec["order_target"], rec["target_decision"])):
        if not dec["has_decision"]:
            lines.append(f"   {label} {name}: 当日无决策(最后一天不下单)")
            continue
        lines.append(f"   {label} {name} 下单: {_diff_order(order)}   依据: {_diff_trim(dec['rationale'] or '', 200)}")
    lines.append(f"   下单差异(target−base): {_diff_order_delta(rec['order_diff'])}")
    agent = rec["target_decision"]["agent"] or rec["base_decision"]["agent"]
    if agent is not None:
        who = target if rec["target_decision"]["agent"] else base
        for call in agent["tool_calls"]:
            lines.append(f"   {who} 工具 {call['name']} → {_diff_trim(call['summary'], 170)}")
        for v in agent["validation_failures"]:
            lines.append(f"   {who} 校验失败[{v['error_type']}]: {v['reasons'] or v['detail']}")
        for e in agent["transport_errors"]:
            lines.append(f"   {who} 请求失败: {e}")
        lines.append(
            f"   {who} 状态: 纠错={'是' if agent['correction_used'] else '否'} "
            f"回退到B={'是(' + str(agent['fallback_reason']) + ')' if agent['fallback'] else '否'} "
            f"请求{agent['requests_used_today']}次 终单来源={agent['final_source']}"
        )
    nxt = rec["next_day"]
    if nxt is not None:
        lines.append(
            f"   次日(第{nxt['day']}天)差: 收入 {_diff_syuan(nxt['revenue_cents'])}, 采购 {_diff_syuan(nxt['order_cost_cents'])}, "
            f"净现金流 {_diff_syuan(nxt['net_cashflow_cents'])}, 缺货 {_diff_sint(nxt['unmet_units'])} 件, 报废 {_diff_sint(nxt['expired_units'])} 件"
        )
    return lines


def render_diff(res: dict[str, Any]) -> str:
    base, target = res["base"], res["target"]
    out = [
        f"inspect-diff  {res['episode_dir']}   base={base}  target={target}",
        f"场景 {res['scenario']} seed={res['seed']} days={res['days']}",
    ]
    if res["is_real_model"] is False:
        out.append("⚠ 离线模拟响应，不计入真实模型成绩")
    elif res["is_real_model"] is True:
        out.append("ℹ target 为真实模型调用结果(单局仅作探索)")
    out += [
        f"净收益: {base} {fmt_yuan(res['base_net_profit_cents'])} | {target} {fmt_yuan(res['target_net_profit_cents'])} | "
        f"{target}−{base} {_diff_syuan(res['net_profit_diff_cents'])}",
        f"逐日净现金流差之和(第1..{res['days']}天): {_diff_syuan(res['sum_daily_net_cashflow_diff_cents'])}  "
        + ("✓ 等于期末净收益差" if res["reconciled"] else "✗ 与期末净收益差不一致!"),
        f"合计差(target−base): 收入 {_diff_syuan(res['totals_diff']['revenue_cents'])}, 采购 {_diff_syuan(res['totals_diff']['order_cost_cents'])}, "
        f"缺货 {_diff_sint(res['totals_diff']['unmet_units'])} 件, 报废 {_diff_sint(res['totals_diff']['expired_units'])} 件",
        f"下单有差异的日子 {len(res['order_diff_days'])} 天 {res['order_diff_days']}; "
        f"target 回退到B {len(res['target_fallback_days'])} 天 {res['target_fallback_days']}; "
        f"target 触发纠错 {len(res['target_correction_days'])} 天 {res['target_correction_days']}",
        "",
    ]
    if not res["top_days"]:
        out.append("没有 target 相对 base 现金流更差的日子(逐日净现金流差均 ≥ 0)。")
    else:
        out.append(f"Top {len(res['top_days'])} 最不利分歧日(按当日净现金流差 target−base 升序; 共 {res['adverse_day_count']} 个不利日):")
        out.append("")
        for i, rec in enumerate(res["top_days"], start=1):
            out += render_day_block(rec, base, target, rank=i)
            out.append("")
    return "\n".join(out).rstrip() + "\n"
