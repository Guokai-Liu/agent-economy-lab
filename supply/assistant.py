"""Traceable offline analysis assistant (V2.2).

Implementation mode is a deterministic keyword router + whitelisted read-only
tool calls.  It is NOT a large language model and never pretends to reason.
No tool accepts raw SQL, creates orders, or changes inventory.  Unknown
questions and unsupported SQL are refused with a clear limitation.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import replace
from typing import Any

from supply import analytics
from supply.analytics import SimFilter, sim_overview_metrics, sim_daily, sim_product_metrics
from supply.exceptions import latest_sandbox_id, list_exceptions
from supply.sandbox import (
    cash_balance, get_order, get_receipts, get_sandbox, get_suggestion,
    order_line_status, sandbox_review,
)

ANSWER_MODE = "offline_rule_router"
ANSWER_MODE_LABEL = "离线规则路由（非大模型；本地白名单只读查询，无外部 API）"
INTENTS = ("shortage_change", "explain_suggestion", "overdue_orders", "weekly_report")
INTENT_LABELS = {
    "shortage_change": "查询缺货变化", "explain_suggestion": "解释补货建议",
    "overdue_orders": "追查逾期订单", "weekly_report": "生成库存周报",
    "unsupported": "不支持/无法回答",
}
SUPPORTED_TEXT = "可问：最近7天缺货有什么变化？解释这条补货建议；追查逾期订单；生成本周库存周报。"


def _pct(v: float | None) -> str:
    return "不可计算" if v is None else f"{v * 100:.2f}%"


def _yuan(cents: int | float | None) -> str:
    return "不可计算" if cents is None else f"¥{float(cents) / 100:.2f}"


def route_question(question: str) -> str:
    q = question or ""
    if re.search(r"\b(SELECT|INSERT|UPDATE|DELETE|DROP|ALTER|ATTACH|PRAGMA|WITH|REPLACE)\b", q, re.I):
        return "unsupported"
    if any(k in q for k in ("库存周报", "周报", "库存报告")):
        return "weekly_report"
    if "缺货" in q:
        return "shortage_change"
    if any(k in q for k in ("逾期", "未收齐", "到货", "订单")):
        return "overdue_orders"
    if "建议" in q or "补货" in q:
        return "explain_suggestion"
    return "unsupported"


def _base(question: str, flt: SimFilter, intent: str) -> dict[str, Any]:
    return {
        "mode": ANSWER_MODE, "mode_label": ANSWER_MODE_LABEL, "intent": intent,
        "question": question, "filters": flt.context(),
        "comparison_period": None, "key_numbers": [], "observations": [],
        "suggestions": [], "limits": [], "sources": [], "tool_calls": [],
        "detail": {}, "report_markdown": None, "navigate": {"page": "经营概览"},
    }


def _unsupported(question: str, flt: SimFilter, why: str = "") -> dict[str, Any]:
    a = _base(question, flt, "unsupported")
    a["observations"] = [why or "当前问题无法从当前数据证明或不在支持范围。"]
    a["limits"] = [SUPPORTED_TEXT, "不支持任意 SQL、因果推断、预测原因或修改业务的请求。"]
    a["sources"] = ["无（未调用查询）"]
    a["suggestions"] = ["请使用页面按钮选择一个预设问题，并明确当前筛选条件。"]
    return a


def _sku_breakdown(conn: sqlite3.Connection, flt: SimFilter, cur_p, prev_p) -> list[dict[str, Any]]:
    cur_rows = sim_daily(conn, flt.with_days(cur_p["from"], cur_p["to"]))
    prev_rows = sim_daily(conn, flt.with_days(prev_p["from"], prev_p["to"])) if prev_p else []
    out = []
    for sku in sorted({r["sku"] for r in cur_rows} | {r["sku"] for r in prev_rows}):
        c = [r for r in cur_rows if r["sku"] == sku]
        p = [r for r in prev_rows if r["sku"] == sku]
        cdem = sum(r["demand"] for r in c)
        cunmet = sum(r["unmet"] for r in c)
        pdem = sum(r["demand"] for r in p)
        punmet = sum(r["unmet"] for r in p)
        out.append({
            "sku": sku, "name_zh": c[0].get("name_zh", sku) if c else (p[0].get("name_zh", sku) if p else sku),
            "current_unmet": cunmet, "current_demand": cdem,
            "current_rate": cunmet / cdem if cdem else None,
            "previous_unmet": punmet, "previous_demand": pdem,
            "previous_rate": punmet / pdem if pdem else None,
            "delta_unmet": cunmet - punmet,
        })
    return sorted(out, key=lambda r: (-r["current_unmet"], r["sku"]))


def _answer_shortage(conn: sqlite3.Connection, question: str, flt: SimFilter) -> dict[str, Any]:
    a = _base(question, flt, "shortage_change")
    change = analytics.shortage_change(conn, flt)
    a["comparison_period"] = {
        "current": change["current_period"], "previous": change["previous_period"],
        "window_days": change["window_days"],
    }
    a["tool_calls"] = [{"tool": "analytics.shortage_change", "args": flt.context(), "readonly": True}]
    cur, prev = change["current"], change["previous"]
    a["key_numbers"] = [
        {"label": "本期需求", "value": cur["demand"]},
        {"label": "本期缺货", "value": cur["unmet"]},
        {"label": "本期缺货率", "value": _pct(cur["unmet_rate"])},
        {"label": "上期缺货", "value": prev["unmet"] if change["has_previous"] else "无对照"},
        {"label": "上期缺货率", "value": _pct(prev["unmet_rate"]) if change["has_previous"] else "无对照"},
        {"label": "缺货件数变化", "value": change["delta_unmet_units"] if change["has_previous"] else "无对照"},
    ]
    p = change["current_period"]
    pp = change["previous_period"]
    if cur["demand"] == 0:
        a["observations"].append(f"当前窗口 D{p['from']}–D{p['to']} 当前筛选无需求数据，不能计算缺货率。")
    else:
        a["observations"].append(
            f"当前窗口 D{p['from']}–D{p['to']}：缺货 {cur['unmet']} / 需求 {cur['demand']} 件 = {_pct(cur['unmet_rate'])}。"
        )
    if change["has_previous"] and pp:
        if change["delta_unmet_units"] == 0:
            verb = "持平"
        elif change["delta_unmet_units"] > 0:
            verb = f"增加 {change['delta_unmet_units']} 件"
        else:
            verb = f"减少 {abs(change['delta_unmet_units'])} 件"
        a["observations"].append(
            f"对比前一等长窗口 D{pp['from']}–D{pp['to']}：缺货 {prev['unmet']}→{cur['unmet']} 件（{verb}）；"
            f"缺货率 {_pct(prev['unmet_rate'])}→{_pct(cur['unmet_rate'])}。"
        )
    else:
        a["observations"].append("没有足够的前一窗口记录，不能给出环比；只有当前期数字。")

    breakdown = _sku_breakdown(conn, flt, p, pp) if cur["demand"] else []
    a["detail"] = {"sku_breakdown": breakdown, "current": cur, "previous": prev}
    if breakdown and breakdown[0]["current_unmet"] > 0:
        top = breakdown[0]
        a["observations"].append(
            f"本期缺货件数最多的 SKU 是 {top['name_zh']}（{top['current_unmet']} 件，"
            f"缺货率 {_pct(top['current_rate'])}）；这只是相关排序，不能证明原因。"
        )
    a["sources"] = [
        "sim_daily（当前筛选的 episode_id/day/sku，字段 demand, sold, unmet, available）",
        "sim_plans（同日同 SKU 的 forecast_units, projected_leftover, initial_need, final_qty）",
        "明细来源筛选：" + str(flt.context()),
    ]
    a["suggestions"] = [
        "在“经营概览”勾选缺货日并下钻；至少核对当天可用库存、预测、预计结转和最终订单量。",
        "若要调整策略或补货参数，需要重新做同条件配对仿真后才能说是否改善；本回答不倒推原因。",
    ]
    a["limits"] = [
        "缺货率口径 = 合计未满足量 / 合计需求量（按日汇总后相除，不是日比率平均）。",
        "销量受库存截断，不能直接等同未受约束需求；缺货的具体经营原因待核实，本回答不推断外部原因。",
        "当前筛选仅一个运行/情景/种子/策略；没有跨策略混算。",
    ]
    a["navigate"] = {"page": "经营概览", "filters": flt.context(), "open_shortage": True}
    return a


def _explain_fields(conn: sqlite3.Connection, flt: SimFilter, sandbox_id: str | None) -> tuple[
    dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]
]:
    """Return (source_context, suggestion_fields, meta)."""
    if sandbox_id:
        try:
            sb = get_sandbox(conn, sandbox_id)
        except Exception:
            sb = None
        if sb:
            sug = get_suggestion(conn, sandbox_id)
            if not sug:
                return None, None, {"error": "沙盒没有建议"}
            fields = dict(sug)
            fields["final_qty"] = sug["suggested_qty"]
            meta = {
                "sandbox_id": sandbox_id, "sku": sb["source_sku"], "day": int(sb["source_day"]),
                "episode_id": sb["source_episode_id"], "strategy_code": sb["source_strategy_code"],
                "strategy_name": sb["source_episode_id"].split(":")[-1], "source": "sandbox",
                "suggestion_version": sb["suggestion_version"], "cash_cents": cash_balance(conn, sandbox_id),
            }
            return sb, fields, meta
    sku = flt.sku or "onigiri"
    row = conn.execute(
        "SELECT p.*, e.strategy_name, e.strategy_code, e.episode_id, e.scenario, e.seed, e.prompt_version "
        "FROM sim_plans p JOIN sim_episodes e ON e.episode_id=p.episode_id "
        "WHERE e.run_label=? AND e.scenario=? AND e.seed=? AND e.strategy_code=? AND p.sku=? "
        "AND p.day BETWEEN ? AND ? ORDER BY p.day DESC LIMIT 1",
        (flt.run_label, flt.scenario, flt.seed, flt.strategy, sku, flt.day_from, flt.day_to),
    ).fetchone()
    if row is None and flt.sku is None:
        row = conn.execute(
            "SELECT p.*, e.strategy_name, e.strategy_code, e.episode_id, e.scenario, e.seed, e.prompt_version "
            "FROM sim_plans p JOIN sim_episodes e ON e.episode_id=p.episode_id "
            "WHERE e.run_label=? AND e.scenario=? AND e.seed=? AND e.strategy_code=? "
            "AND p.day BETWEEN ? AND ? ORDER BY p.day DESC, p.sku LIMIT 1",
            (flt.run_label, flt.scenario, flt.seed, flt.strategy, flt.day_from, flt.day_to),
        ).fetchone()
    if row is None:
        return None, None, {"error": "当前筛选没有可解释的补货计划"}
    fields = dict(row)
    fields["final_qty"] = row["final_qty"]
    meta = {
        "sku": row["sku"], "day": row["day"], "episode_id": row["episode_id"],
        "strategy_code": row["strategy_code"], "strategy_name": row["strategy_name"],
        "source": "sim_plan", "prompt_version": row["prompt_version"],
    }
    return None, fields, meta


def _answer_explain(conn: sqlite3.Connection, question: str, flt: SimFilter, sandbox_id: str | None) -> dict[str, Any]:
    a = _base(question, flt, "explain_suggestion")
    sb, fields, meta = _explain_fields(conn, flt, sandbox_id)
    if fields is None:
        a["observations"].append(meta.get("error", "当前筛选没有补货建议"))
        a["limits"] = ["请先在“采购与收货”创建沙盒，或在筛选里选择一个有计划的策略/日期。"]
        return a
    a["source_context"] = meta
    a["tool_calls"] = [{"tool": "sandbox.get_suggestion" if meta.get("source") == "sandbox" else "analytics.sim_plans",
                        "args": {"filters": flt.context(), "sandbox_id": sandbox_id}, "readonly": True}]
    def maybe(v: Any) -> Any:
        return "不适用" if v is None else v
    a["key_numbers"] = [
        {"label": "预测需求（件）", "value": maybe(fields.get("forecast_units"))},
        {"label": "预计可用结转（件）", "value": maybe(fields.get("projected_leftover"))},
        {"label": "安全库存（件）", "value": maybe(fields.get("safety_stock"))},
        {"label": "再订货点/目标（件）", "value": maybe(fields.get("reorder_point"))},
        {"label": "初始建议（件）", "value": maybe(fields.get("initial_need"))},
        {"label": "最终建议（件）", "value": fields.get("final_qty")},
    ]
    forecast = fields.get("forecast_units")
    if forecast is None:
        a["observations"].append("该策略没有显式预测输出（固定量/Agent Mock 的订单量不能当作预测量）；预测误差显示为不适用。")
    else:
        a["observations"].append(
            f"预测口径：{fields.get('forecast_method') or '未知'}；目标日预测 {forecast} 件。"
        )
    if fields.get("projected_leftover") is not None:
        a["observations"].append(
            f"预计结转 {fields.get('projected_leftover')} 件，安全库存 {maybe(fields.get('safety_stock'))} 件，"
            f"再订货点 {maybe(fields.get('reorder_point'))} 件，初始建议 {maybe(fields.get('initial_need'))} 件。"
        )
    elif fields.get("initial_need") is not None:
        a["observations"].append(f"该策略不做结转预测；初始建议 {fields.get('initial_need')} 件。")
    else:
        a["observations"].append("这个策略只给出订单量，没有逐字段的预测/缓冲/结转建议可解释。")
    if fields.get("initial_need") is not None:
        a["observations"].append(
            f"单品上限裁剪：{bool(fields.get('cap_applied'))}（初始→上限 {maybe(fields.get('initial_need'))}→{maybe(fields.get('after_cap'))}）；"
            f"资金裁剪：{bool(fields.get('budget_scaled'))}（上限→最终 {maybe(fields.get('after_cap'))}→{fields.get('final_qty')}）。"
        )
    if meta.get("source") == "sandbox":
        a["observations"].append(f"沙盒可用现金约 {_yuan(meta.get('cash_cents'))}；最终建议来自 {meta.get('suggestion_version')}。")
    a["sources"] = [
        "sim_plans（day, sku, forecast_units, forecast_method, projected_leftover, safety_stock, reorder_point, initial_need, after_cap, final_qty, cap_applied, budget_scaled, unit_cost_cents）",
        "sim_snapshots（当前日可见快照；只有历史销量、库存与已发布公告）",
        "明细筛选：" + str(flt.context()),
    ]
    a["suggestions"] = [
        "在“补货决策”逐日查看预测、预计结转、缓冲和裁剪；需要改数量请在“采购与收货”确认前填写调整理由。",
        "若人工调整后想判断收益，必须重新做同条件仿真；没有重仿不能宣称提升收益。",
    ]
    a["limits"] = [
        "解释来自字段与既定策略公式；供应商、天气等外部原因待核实，不编造。",
        "SES 使用历史已观察销量（受缺货截断）作代理；预测误差不能当作未受约束需求误差。",
        "当前仅为离线合成数据。",
    ]
    a["detail"] = {"plan": {k: fields.get(k) for k in (
        "forecast_units", "forecast_method", "projected_leftover", "safety_stock", "reorder_point",
        "initial_need", "after_cap", "final_qty", "unit_cost_cents", "cap_applied", "budget_scaled",
    )}, "meta": meta}
    a["navigate"] = {"page": "补货决策", "filters": flt.context(), "day": meta.get("day"), "sku": meta.get("sku"),
                     "sandbox_id": sandbox_id}
    return a


def _answer_overdue(conn: sqlite3.Connection, question: str, flt: SimFilter, sandbox_id: str | None) -> dict[str, Any]:
    a = _base(question, flt, "overdue_orders")
    sid = sandbox_id or latest_sandbox_id(conn)
    a["tool_calls"] = [{"tool": "sandbox.order_line_status", "args": {"sandbox_id": sid}, "readonly": True}]
    if not sid:
        a["observations"].append("当前没有采购沙盒，也没有可追查的逾期订单。")
        a["limits"] = ["请先在“采购与收货”从仿真快照创建沙盒并确认模拟采购单。"]
        a["sources"] = ["sandbox_*（空）"]
        return a
    try:
        sb = get_sandbox(conn, sid)
    except Exception:
        a["observations"].append("沙盒不存在，不能追查逾期订单。")
        a["limits"] = ["请重新创建沙盒。"]
        return a
    status = order_line_status(conn, sid)
    summary = status["summary"]
    a["sandbox_id"] = sid
    a["sandbox_context"] = {
        "sandbox_id": sid, "current_day": summary["current_day"], "source_sku": sb["source_sku"],
        "status": sb["status"], "suggestion_version": sb["suggestion_version"],
        "source_episode_id": sb["source_episode_id"],
    }
    a["key_numbers"] = [
        {"label": "已到期订单行（分母）", "value": summary["due_lines"]},
        {"label": "按期足量行", "value": summary["on_time_lines"]},
        {"label": "按期足量率", "value": _pct(summary["on_time_rate"])},
        {"label": "逾期未齐行", "value": summary["overdue_open_lines"]},
        {"label": "逾期补齐行（历史未达标）", "value": summary["late_complete_lines"]},
    ]
    lines = status["lines"]
    if not lines:
        a["observations"].append("当前沙盒尚未确认模拟采购单，没有订单行可追查。")
    elif not any(l["is_due"] for l in lines):
        a["observations"].append("订单行尚未到期，未到期行不进入按期足量率分母。")
    else:
        a["observations"].append(
            f"当前业务日 D{summary['current_day']}：已到期 {summary['due_lines']} 行，"
            f"按期足量 {summary['on_time_lines']} 行；按期足量率 {_pct(summary['on_time_rate'])}。"
        )
    for line in lines:
        if line["is_due"]:
            a["observations"].append(
                f"订单 {line['order_id']} / {line['sku']} 预计 D{line['expected_day']} 到期：到期日前含当日累计实收 "
                f"{line['received_by_due']}/{line['confirmed_qty']}，当前已收 {line['received_qty']}，"
                f"状态“{line['status']}”。"
            )
    receipts = get_receipts(conn, sid)
    a["detail"] = {"lines": [
        {k: l.get(k) for k in ("order_id", "line_no", "sku", "confirmed_qty", "expected_day", "received_qty",
                               "received_by_due", "open_qty", "status", "on_time_complete", "late_complete")}
        for l in lines
    ], "receipts": receipts}
    a["sources"] = ["sandbox_orders / sandbox_order_lines / sandbox_receipts（当前沙盒订单及收货流水）",
                    "order_line_status 口径：到期日前含当日累计收齐"]
    a["suggestions"] = [
        "在“采购与收货”查看订单行并补录实际收货；未到期不欠交的行不要提前算进分母。",
        "逾期补齐后仍保留“历史未按期”的结论；不要用后续收货改写按期率。",
    ]
    a["limits"] = [
        "只追查当前本地沙盒的模拟订单，不是真实采购；未模拟销售/收益。",
        "退款、审批、供应商责任等没有数据，不能推断。",
    ]
    a["navigate"] = {"page": "采购与收货", "sandbox_id": sid}
    return a


def _answer_weekly(conn: sqlite3.Connection, question: str, flt: SimFilter, sandbox_id: str | None) -> dict[str, Any]:
    a = _base(question, flt, "weekly_report")
    report = build_inventory_weekly_report(conn, flt, sandbox_id=sandbox_id)
    a["report_markdown"] = report["markdown"]
    a["comparison_period"] = report["comparison_period"]
    a["key_numbers"] = report["key_numbers"]
    a["observations"] = report["observations"]
    a["suggestions"] = report["suggestions"]
    a["limits"] = report["limits"]
    a["sources"] = report["sources"]
    a["tool_calls"] = report["tool_calls"]
    a["detail"] = report["detail"]
    a["navigate"] = {"page": "经营概览", "filters": flt.context()}
    return a


def answer_question(
    conn: sqlite3.Connection, question: str, flt: SimFilter, *,
    intent: str | None = None, sandbox_id: str | None = None,
) -> dict[str, Any]:
    """Deterministic route to one of four whitelisted read-only answers."""
    chosen = intent or route_question(question)
    if chosen not in INTENTS:
        if chosen == "unsupported" and re.search(
            r"\b(SELECT|INSERT|UPDATE|DELETE|DROP|ALTER|ATTACH|PRAGMA|WITH|REPLACE)\b", question or "", re.I
        ):
            return _unsupported(question, flt, "检测到 SQL/变更关键词：助手不执行任意 SQL，也不写入业务表。")
        return _unsupported(question, flt)
    if chosen == "shortage_change":
        return _answer_shortage(conn, question, flt)
    if chosen == "explain_suggestion":
        return _answer_explain(conn, question, flt, sandbox_id)
    if chosen == "overdue_orders":
        return _answer_overdue(conn, question, flt, sandbox_id)
    return _answer_weekly(conn, question, flt, sandbox_id)


def build_inventory_weekly_report(
    conn: sqlite3.Connection, flt: SimFilter, *, sandbox_id: str | None = None
) -> dict[str, Any]:
    """Dynamic Markdown weekly inventory report from current DB state."""
    change = analytics.shortage_change(conn, flt)
    cur_p, prev_p = change["current_period"], change["previous_period"]
    cur_m = sim_overview_metrics(conn, flt.with_days(cur_p["from"], cur_p["to"]))
    prev_m = sim_overview_metrics(conn, flt.with_days(prev_p["from"], prev_p["to"])) if prev_p else sim_overview_metrics(conn, replace(flt, day_from=1, day_to=0))
    sku_cur = sim_product_metrics(conn, flt.with_days(cur_p["from"], cur_p["to"])) if cur_m["rows"] else []
    exc = list_exceptions(conn, sandbox_id or latest_sandbox_id(conn))
    sid = sandbox_id or latest_sandbox_id(conn)
    sandbox_line = "（无当前沙盒）"
    sandbox_note = ""
    if sid:
        try:
            sb = get_sandbox(conn, sid)
            st = order_line_status(conn, sid)["summary"]
            sandbox_line = (
                f"{sid}：当前业务日 D{st['current_day']}，SKU {sb['source_sku']}，已到期 {st['due_lines']} 行，"
                f"按期足量 {st['on_time_lines']} 行，按期率 {_pct(st['on_time_rate'])}。"
            )
            sandbox_note = "沙盒不模拟销售，不能从其库存直接计算经营收益。"
        except Exception:
            pass
    cur, prev = change["current"], change["previous"]
    key_numbers = [
        {"label": "本期需求", "value": cur["demand"]},
        {"label": "本期缺货", "value": cur["unmet"]},
        {"label": "本期缺货率", "value": _pct(cur["unmet_rate"])},
        {"label": "上期缺货", "value": prev["unmet"] if change["has_previous"] else "无对照"},
        {"label": "上期缺货率", "value": _pct(prev["unmet_rate"]) if change["has_previous"] else "无对照"},
        {"label": "本期到期报废率", "value": _pct(cur_m["expired_rate"])},
        {"label": "本期毛利率", "value": _pct(cur_m["gross_margin_rate"])},
        {"label": "库存周转天数（近似）", "value": None if cur_m["turnover_days"] is None else round(cur_m["turnover_days"], 2)},
    ]
    obs = []
    if cur_m["rows"] == 0:
        obs.append("当前筛选的周报窗口没有仿真数据，以下仅列限制与来源；不编造指标。")
    else:
        obs.append(
            f"本期 D{cur_p['from']}–D{cur_p['to']}：缺货 {cur['unmet']} 件，需求 {cur['demand']} 件，"
            f"缺货率 {_pct(cur['unmet_rate'])}；到期报废率 {_pct(cur_m['expired_rate'])}；毛利率 {_pct(cur_m['gross_margin_rate'])}。"
        )
    if change["has_previous"] and prev_p:
        obs.append(
            f"对比 D{prev_p['from']}–D{prev_p['to']}：缺货 {prev['unmet']}→{cur['unmet']} 件，"
            f"缺货率 {_pct(prev['unmet_rate'])}→{_pct(cur['unmet_rate'])}。"
        )
    elif cur_m["rows"]:
        obs.append("没有足够上一窗口记录，无法给环比。")
    if sku_cur:
        tops = sorted(sku_cur, key=lambda r: (-r["unmet"], r["sku"]))[:2]
        obs.append("本期缺货最多的 SKU：" + "、".join(
            f"{r['name_zh']} {r['unmet']} 件（{_pct(r['unmet_rate'])}）" for r in tops
        ) + "。")
    exc_kinds: dict[str, int] = {}
    for e in exc:
        exc_kinds[e["kind"]] = exc_kinds.get(e["kind"], 0) + 1
    suggestions = [
        "先用“经营概览”查看缺货日和对应补货决策，再判断是否调整。",
        "同一策略参数若改动，请用同样情景/种子重新配对复跑后再比较，不使用本轮数据临时挑参。",
        "若当前只是沙盒收货，不要把沙盒变化写成经营收益改善。",
    ]
    limits = [
        "周报是当前数据库的离线合成数据汇总；没有真实企业数据。",
        "缺货率=合计未满足量/合计需求量；报废率=合计过期量/合计到货量；毛利率按已售商品法定成本（catalog）计算。",
        "库存周转天数 = 平均日初到货后可用库存成本(available×单位成本) / 平均日销售成本；日内清空的短保品会让晚库存低估占用的风险。",
        "销量受缺货截断；不能把销量直接当未受约束需求或证明缺货原因。",
        "本轮没有重新仿真就不能宣称任何调整提升收益。",
    ]
    sources = [
        "sim_daily / sim_plans / sim_episodes（当前筛选窗口）",
        "supply/sql/daily_inventory_check.sql（V2.0 日库存核对）",
        "sandbox_*（当前沙盒订单与收货，若有）",
    ]
    L = [
        "# 库存周报（离线合成）",
        "",
        f"- 实现模式：{ANSWER_MODE_LABEL}",
        f"- 运行：{flt.run_label}；情景：{flt.scenario}；种子：{flt.seed}；策略：{flt.strategy}；SKU：{flt.sku or '全部商品'}",
        f"- 本期窗口：D{cur_p['from']}–D{cur_p['to']}；对照期：" + (f"D{prev_p['from']}–D{prev_p['to']}" if prev_p else "无"),
        "",
        "## 关键指标",
        "| 指标 | 本期 | 上期 |",
        "|---|---:|---:|",
        f"| 需求（件） | {cur['demand']} | {prev['demand'] if change['has_previous'] else '无对照'} |",
        f"| 缺货（件） | {cur['unmet']} | {prev['unmet'] if change['has_previous'] else '无对照'} |",
        f"| 缺货率 | {_pct(cur['unmet_rate'])} | {_pct(prev['unmet_rate']) if change['has_previous'] else '无对照'} |",
        f"| 到期报废率 | {_pct(cur_m['expired_rate'])} | {_pct(prev_m['expired_rate']) if prev_m['rows'] else '无对照'} |",
        f"| 毛利率 | {_pct(cur_m['gross_margin_rate'])} | {_pct(prev_m['gross_margin_rate']) if prev_m['rows'] else '无对照'} |",
        f"| 库存周转天数（近似） | {key_numbers[-1]['value'] if key_numbers[-1]['value'] is not None else '不可计算'} | - |",
        "",
        "## 分 SKU（本期）",
        "| SKU | 需求 | 销量 | 缺货 | 缺货率 | 到货 | 过期 | 毛利率 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sku_cur:
        L.append(
            f"| {r['name_zh']} | {r['demand']} | {r['sold']} | {r['unmet']} | {_pct(r['unmet_rate'])} | "
            f"{r['received']} | {r['expired']} | {_pct(r['gross_margin_rate'])} |"
        )
    if not sku_cur:
        L.append("| 当前筛选无可计算数据 | - | - | - | - | - | - | - |")
    L += [
        "",
        "## 交互沙盒与异常",
        f"- {sandbox_line}",
        f"- 待处理/需关注异常：{', '.join(f'{k} {v}' for k, v in exc_kinds.items()) or '无'}",
        "",
        "## 观察与建议",
        *[f"- {x}" for x in obs],
        *[f"- {x}" for x in suggestions],
        "",
        "## 口径与限制",
        *[f"- {x}" for x in limits],
        "",
        "## 明细来源",
        *[f"- {x}" for x in sources],
    ]
    return {
        "markdown": "\n".join(L) + "\n", "comparison_period": {
            "current": cur_p, "previous": prev_p, "window_days": change["window_days"],
        }, "key_numbers": key_numbers, "observations": obs, "suggestions": suggestions,
        "limits": limits, "sources": sources, "detail": {"sku_current": sku_cur, "exceptions": exc[:10]},
        "tool_calls": [
            {"tool": "analytics.shortage_change", "args": flt.context(), "readonly": True},
            {"tool": "analytics.sim_overview_metrics", "args": flt.context(), "readonly": True},
            {"tool": "analytics.sim_product_metrics", "args": flt.context(), "readonly": True},
            {"tool": "exceptions.list_exceptions", "args": {"sandbox_id": sandbox_id}, "readonly": True},
        ],
    }
