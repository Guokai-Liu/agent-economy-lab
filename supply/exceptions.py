"""One exception list for the workbench: shortage risk, expiry, overdue, import.

Every item has a trigger (numbers from DB), a target (SKU/order/receipt),
a suggested action and a current outcome.  Late completion never rewrites the
historical on-time result.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from supply import sandbox
from supply.db import now_iso
from supply.sandbox import get_sandbox, get_suggestion, order_line_status


def latest_sandbox_id(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT sandbox_id FROM sandboxes ORDER BY created_at DESC, sandbox_id DESC LIMIT 1"
    ).fetchone()
    return row["sandbox_id"] if row else None


def _expiry_items(conn: sqlite3.Connection, sb: dict[str, Any]) -> list[dict[str, Any]]:
    current = int(sb["current_day"])
    rows = conn.execute(
        "SELECT l.*, c.name_zh FROM sandbox_lots l LEFT JOIN catalog c ON c.sku=l.sku "
        "WHERE l.sandbox_id=? AND l.expiry_day <= ? ORDER BY l.expiry_day, l.lot_id",
        (sb["sandbox_id"], current + 2),
    ).fetchall()
    out = []
    for r in rows:
        r = dict(r)
        expired = int(r["expiry_day"]) < current
        when = "已过期" if expired else (
            "今日到期" if int(r["expiry_day"]) == current else f"{int(r['expiry_day']) - current} 天后到期"
        )
        out.append({
            "exception_id": f"EXP:{r['lot_id']}", "kind": "即将过期" if not expired else "已过期",
            "severity": "高" if expired else "中",
            "target": f"{r['name_zh'] or r['sku']} / 批次 {r['lot_id']}",
            "target_type": "lot", "target_id": r["lot_id"], "sku": r["sku"],
            "trigger": f"当前业务日 D{current}，批次剩余 {r['units']} 件，到期日 D{r['expiry_day']}（{when}）",
            "action": "在“采购与收货”查看批次；按到期日安排优先销售/报损复核，不要把它当作新到货",
            "result": f"{when} · 沙盒未模拟销售，{r['units']} 件仍在账",
            "detail": {"lot_id": r["lot_id"], "sku": r["sku"], "units": r["units"],
                       "expiry_day": r["expiry_day"], "received_day": r["received_day"],
                       "source_type": r["source_type"], "source_ref": r["source_ref"]},
        })
    return out


def _risk_item(conn: sqlite3.Connection, sb: dict[str, Any]) -> list[dict[str, Any]]:
    sug = get_suggestion(conn, sb["sandbox_id"])
    if not sug:
        return []
    suggested = int(sug["suggested_qty"])
    if suggested <= 0:
        return []
    receipts = conn.execute(
        "SELECT COALESCE(SUM(received_qty), 0) AS q FROM sandbox_receipts WHERE sandbox_id=?",
        (sb["sandbox_id"],),
    ).fetchone()["q"]
    order = sandbox.get_order(conn, sb["sandbox_id"])
    if suggested and receipts >= suggested:
        result = f"已缓解：已收 {receipts}/{suggested} 件"
    elif receipts > 0:
        result = f"部分缓解：已收 {receipts}/{suggested} 件，仍差 {suggested - receipts}"
    elif order:
        result = "已确认采购单，等待到货"
    else:
        result = "待处理：尚未确认模拟采购单"
    if sug["reorder_point"] is not None and sug["projected_leftover"] is not None:
        trigger = (
            f"预计结转 {sug['projected_leftover']} < 再订货点 {sug['reorder_point']} "
            f"（安全库存 {sug['safety_stock'] or 0}），初始缺口 {sug['initial_need']}，建议 {suggested} 件"
        )
    else:
        trigger = f"该策略没有显式预测，建议补货 {suggested} 件（建议版本 {sb['suggestion_version']}）"
    return [{
        "exception_id": f"RISK:{sb['sandbox_id']}:{sb['source_sku']}", "kind": "缺货风险",
        "severity": "高" if receipts == 0 else "中",
        "target": f"{sb['source_sku']} / 沙盒 {sb['sandbox_id']}",
        "target_type": "sandbox", "target_id": sb["sandbox_id"], "sku": sb["source_sku"],
        "trigger": trigger, "action": "在“采购与收货”确认建议数量（可填调整理由），到货后逐批登记；若不足再新建副本",
        "result": result,
        "detail": {"sandbox_id": sb["sandbox_id"], "sku": sb["source_sku"],
                   "suggested_qty": suggested, "received_qty": int(receipts),
                   "suggestion_version": sb["suggestion_version"],
                   "forecast_units": sug["forecast_units"], "projected_leftover": sug["projected_leftover"],
                   "safety_stock": sug["safety_stock"], "reorder_point": sug["reorder_point"],
                   "initial_need": sug["initial_need"]},
    }]


def _overdue_items(conn: sqlite3.Connection, sb: dict[str, Any]) -> list[dict[str, Any]]:
    result = order_line_status(conn, sb["sandbox_id"])
    out = []
    for line in result["lines"]:
        if line["status"] == "未到期" or line["status"].startswith("未到期"):
            continue
        if line["on_time_complete"]:
            continue
        result_text = line["status"]
        if line["late_complete"]:
            result_text = f"已补齐 {line['received_qty']}/{line['confirmed_qty']}，但历史按期仍不达标"
        elif line["overdue_open"]:
            result_text = f"仍欠 {line['open_qty']} 件（已收 {line['received_qty']}/{line['confirmed_qty']}）"
        out.append({
            "exception_id": f"OVERDUE:{line['order_id']}:{line['line_no']}",
            "kind": "到期未收齐", "severity": "高" if line["overdue_open"] else "中",
            "target": f"订单 {line['order_id']} / {line['sku']}",
            "target_type": "order", "target_id": line["order_id"], "sku": line["sku"],
            "trigger": (
                f"预计 D{line['expected_day']} 到期；到期日前含当日累计实收 {line['received_by_due']}/"
                f"{line['confirmed_qty']} 件，当前 D{sb['current_day']} 已收 {line['received_qty']}"
            ),
            "action": "在“采购与收货”查看订单行并补录实际收货；已逾期补齐也不能改为按期足量",
            "result": result_text,
            "detail": {"sandbox_id": sb["sandbox_id"], "order_id": line["order_id"],
                       "line_no": line["line_no"], "sku": line["sku"],
                       "expected_day": line["expected_day"], "received_by_due": line["received_by_due"],
                       "received_qty": line["received_qty"], "confirmed_qty": line["confirmed_qty"],
                       "open_qty": line["open_qty"], "status": line["status"]},
        })
    return out


def _import_items(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM import_issues WHERE status='待修正' ORDER BY id DESC"
    ).fetchall()
    out = []
    for r in rows:
        r = dict(r)
        out.append({
            "exception_id": f"IMPORT:{r['id']}", "kind": "导入差异", "severity": "中",
            "target": f"{r['source_name']} / {r['table_name']} / 行 {r['row_no']} / {r['business_key']}",
            "target_type": "import", "target_id": str(r["id"]),
            "trigger": f"{r['field']}：{r['message']}",
            "action": (r["suggestion"] or "回到“数据导入”修正该字段并重新预览") + "；错误批次未写入业务表",
            "result": "待修正；未入账（异常留存仅用于核对）",
            "detail": {"issue_id": r["id"], "source_name": r["source_name"],
                       "table": r["table_name"], "row_no": r["row_no"], "field": r["field"],
                       "code": r["code"], "message": r["message"], "suggestion": r["suggestion"]},
        })
    return out


def list_exceptions(conn: sqlite3.Connection, sandbox_id: str | None = None) -> list[dict[str, Any]]:
    """All currently relevant workflow exceptions (read-only, live from state)."""
    sid = sandbox_id or latest_sandbox_id(conn)
    out: list[dict[str, Any]] = []
    if sid:
        try:
            sb = get_sandbox(conn, sid)
        except sandbox.SandboxError:
            sb = None
        if sb:
            out.extend(_risk_item(conn, sb))
            out.extend(_expiry_items(conn, sb))
            out.extend(_overdue_items(conn, sb))
    out.extend(_import_items(conn))
    order = {"缺货风险": 0, "已过期": 1, "即将过期": 2, "到期未收齐": 3, "导入差异": 4}
    return sorted(out, key=lambda x: (order.get(x["kind"], 9), 0 if x["severity"] == "高" else 1, x["exception_id"]))


def resolve_import_issue(conn: sqlite3.Connection, issue_id: int) -> None:
    """Mark a recorded validation finding as reviewed (audit only; never books rows)."""
    conn.execute("UPDATE import_issues SET status='已复核', resolved_at=? WHERE id=?", (now_iso(), issue_id))
    conn.commit()
