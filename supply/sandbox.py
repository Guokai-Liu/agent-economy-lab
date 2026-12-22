"""V2.2 interactive procurement sandbox (single-user, local, synthetic).

The sandbox only writes its own ``sandbox_*`` tables.  A confirmed order
deducts cash once; a receipt adds stock once and writes the inventory move in
the same transaction.  Duplicate receipt IDs are idempotent, over-receipts are
rejected.  Refresh never advances anything: the business day changes only when
``advance_sandbox_day`` is explicitly called.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from economy.models import ObservationSnapshot
from supply.db import now_iso


class SandboxError(ValueError):
    """A business-rule refusal. The transaction is unchanged."""


class OverReceiptError(SandboxError):
    """Received quantity would exceed the confirmed order line."""


def _row(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _next_sandbox_id(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT COALESCE(MAX(CAST(SUBSTR(sandbox_id, 4) AS INTEGER)), 0) + 1 AS n "
        "FROM sandboxes WHERE sandbox_id LIKE 'SB-%'"
    ).fetchone()
    return f"SB-{int(row['n']):04d}"


def source_episode(conn: sqlite3.Connection, episode_id: str) -> dict[str, Any]:
    row = _row(conn, "SELECT * FROM sim_episodes WHERE episode_id=?", (episode_id,))
    if not row:
        raise SandboxError(f"来源仿真局不存在: {episode_id}")
    return row


def create_sandbox(
    conn: sqlite3.Connection, *, episode_id: str, day: int, sku: str, title: str | None = None
) -> str:
    """Create an isolated demo copy from one visible simulation snapshot."""
    ep = source_episode(conn, episode_id)
    snap_row = _row(conn, "SELECT snapshot_json FROM sim_snapshots WHERE episode_id=? AND day=?", (episode_id, int(day)))
    plan = _row(conn, "SELECT * FROM sim_plans WHERE episode_id=? AND day=? AND sku=?", (episode_id, int(day), sku))
    if snap_row is None:
        raise SandboxError("该仿真局没有这一天的可见快照；请选择决策日 1..days-1")
    if plan is None:
        raise SandboxError("该快照没有这个 SKU 的补货建议")
    snapshot = ObservationSnapshot.model_validate_json(snap_row["snapshot_json"])
    if sku not in {s.sku for s in snapshot.catalog}:
        raise SandboxError(f"SKU 不在快照商品表中: {sku}")
    sandbox_id = _next_sandbox_id(conn)
    suggestion_version = f"{plan.get('plan_version') or ep['strategy_code']}:{sku}"
    title = title or f"{ep['scenario']} / seed {ep['seed']} / {ep['strategy_name']} / D{day} / {sku}"
    digest = hashlib.sha256(snap_row["snapshot_json"].encode("utf-8")).hexdigest()
    with conn:
        conn.execute(
            "INSERT INTO sandboxes(sandbox_id, title, source_episode_id, source_run_label, source_strategy_code, "
            "source_scenario, source_seed, source_day, source_sku, suggestion_version, opening_cash_cents, "
            "snapshot_sha256, current_day, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'created', ?)",
            (sandbox_id, title, episode_id, ep["run_label"], ep["strategy_code"], ep["scenario"],
             int(ep["seed"]), int(day), sku, suggestion_version, int(snapshot.cash_cents), digest,
             int(day), now_iso()),
        )
        conn.execute(
            "INSERT INTO sandbox_suggestions(sandbox_id, suggestion_version, sku, forecast_units, forecast_method, "
            "projected_leftover, safety_stock, reorder_point, initial_need, after_cap, suggested_qty, "
            "unit_cost_cents, max_units_per_sku, cap_applied, budget_scaled, detail_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sandbox_id, suggestion_version, sku, plan["forecast_units"], plan["forecast_method"],
             plan["projected_leftover"], plan["safety_stock"], plan["reorder_point"], plan["initial_need"],
             plan["after_cap"], int(plan["final_qty"]), int(plan["unit_cost_cents"]),
             int(snapshot.max_units_per_sku_per_order), plan["cap_applied"], plan["budget_scaled"],
             plan["detail_json"], now_iso()),
        )
        # Starting stock comes from the visible snapshot; these opening rows are provenance, not purchases.
        for i, batch in enumerate(snapshot.inventory):
            lot_id = f"{sandbox_id}-INIT-{i + 1}"
            conn.execute(
                "INSERT INTO sandbox_lots(lot_id, sandbox_id, sku, units, received_day, expiry_day, source_type, source_ref, note) "
                "VALUES (?, ?, ?, ?, ?, ?, 'snapshot', 'source_snapshot', '来源快照的在库批次')",
                (lot_id, sandbox_id, batch.sku, int(batch.units), int(batch.received_day), int(batch.expiry_day)),
            )
            conn.execute(
                "INSERT INTO sandbox_inventory_moves(sandbox_id, day, sku, move_type, quantity, ref_type, ref_id, note, created_at) "
                "VALUES (?, ?, ?, 'opening', ?, 'lot', ?, '来源快照期初', ?)",
                (sandbox_id, int(day), batch.sku, int(batch.units), lot_id, now_iso()),
            )
        conn.execute(
            "INSERT INTO sandbox_events(sandbox_id, day, event_type, detail_json, created_at) VALUES (?, ?, 'created', ?, ?)",
            (sandbox_id, int(day), json.dumps({"episode_id": episode_id, "sku": sku, "suggestion_version": suggestion_version}, ensure_ascii=False), now_iso()),
        )
    return sandbox_id


def get_sandbox(conn: sqlite3.Connection, sandbox_id: str) -> dict[str, Any]:
    row = _row(conn, "SELECT * FROM sandboxes WHERE sandbox_id=?", (sandbox_id,))
    if not row:
        raise SandboxError(f"沙盒不存在: {sandbox_id}")
    return row


def get_suggestion(conn: sqlite3.Connection, sandbox_id: str) -> dict[str, Any] | None:
    return _row(conn, "SELECT * FROM sandbox_suggestions WHERE sandbox_id=? ORDER BY rowid LIMIT 1", (sandbox_id,))


def get_order(conn: sqlite3.Connection, sandbox_id: str) -> dict[str, Any] | None:
    return _row(conn, "SELECT * FROM sandbox_orders WHERE sandbox_id=? ORDER BY rowid DESC LIMIT 1", (sandbox_id,))


def get_order_lines(conn: sqlite3.Connection, sandbox_id: str) -> list[dict[str, Any]]:
    return _rows(
        conn,
        "SELECT l.*, o.sandbox_id, o.order_day, o.status AS order_status, o.suggestion_version, "
        "o.adjustment_reason, o.total_cost_cents, o.created_at AS order_created_at "
        "FROM sandbox_order_lines l JOIN sandbox_orders o ON o.order_id = l.order_id "
        "WHERE o.sandbox_id=? ORDER BY l.line_no",
        (sandbox_id,),
    )


def get_receipts(conn: sqlite3.Connection, sandbox_id: str) -> list[dict[str, Any]]:
    return _rows(
        conn,
        "SELECT * FROM sandbox_receipts WHERE sandbox_id=? ORDER BY received_day, created_at, receipt_id",
        (sandbox_id,),
    )


def cash_balance(conn: sqlite3.Connection, sandbox_id: str) -> int:
    sb = get_sandbox(conn, sandbox_id)
    spent = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) AS s FROM sandbox_cash_moves WHERE sandbox_id=?",
        (sandbox_id,),
    ).fetchone()["s"]
    return int(sb["opening_cash_cents"]) + int(spent)


def inventory_summary(conn: sqlite3.Connection, sandbox_id: str) -> list[dict[str, Any]]:
    rows = _rows(
        conn,
        "SELECT l.sku, c.name_zh, COALESCE(SUM(l.units), 0) AS units, "
        "SUM(CASE WHEN l.expiry_day < ? THEN l.units ELSE 0 END) AS expired_units, "
        "SUM(CASE WHEN l.expiry_day >= ? AND l.expiry_day <= ? THEN l.units ELSE 0 END) AS expiring_units "
        "FROM sandbox_lots l LEFT JOIN catalog c ON c.sku=l.sku WHERE l.sandbox_id=? GROUP BY l.sku, c.name_zh ORDER BY l.sku",
        (get_sandbox(conn, sandbox_id)["current_day"],) * 2 + (get_sandbox(conn, sandbox_id)["current_day"] + 2, sandbox_id),
    )
    return rows


def inventory_lots(conn: sqlite3.Connection, sandbox_id: str, sku: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT l.*, c.name_zh FROM sandbox_lots l LEFT JOIN catalog c ON c.sku=l.sku WHERE l.sandbox_id=?"
    params: list[Any] = [sandbox_id]
    if sku:
        sql += " AND l.sku=?"
        params.append(sku)
    sql += " ORDER BY l.expiry_day, l.received_day, l.lot_id"
    return _rows(conn, sql, tuple(params))


def sandbox_events(conn: sqlite3.Connection, sandbox_id: str) -> list[dict[str, Any]]:
    return _rows(conn, "SELECT * FROM sandbox_events WHERE sandbox_id=? ORDER BY id", (sandbox_id,))


def confirm_sandbox_order(
    conn: sqlite3.Connection, sandbox_id: str, confirmed_qty: int, adjustment_reason: str = ""
) -> dict[str, Any]:
    """Confirm one simulated purchase order; repeated identical calls are no-ops."""
    if not isinstance(confirmed_qty, int) or isinstance(confirmed_qty, bool) or confirmed_qty <= 0:
        raise SandboxError("确认数量必须是正整数")
    sb = get_sandbox(conn, sandbox_id)
    suggestion = get_suggestion(conn, sandbox_id)
    if not suggestion:
        raise SandboxError("该沙盒没有补货建议")
    sku = sb["source_sku"]
    existing = _row(conn, "SELECT * FROM sandbox_orders WHERE sandbox_id=? AND suggestion_version=?",
                    (sandbox_id, sb["suggestion_version"]))
    if existing:
        lines = get_order_lines(conn, sandbox_id)
        old_qty = int(lines[0]["confirmed_qty"]) if lines else -1
        if old_qty == confirmed_qty:
            return {
                "order_id": existing["order_id"], "created": False,
                "total_cost_cents": int(existing["total_cost_cents"]),
                "cash_after_cents": cash_balance(conn, sandbox_id),
                "message": "相同建议已确认；幂等返回原单，不重复扣款",
            }
        raise SandboxError("该建议已确认，不能改单；请新建独立沙盒副本")
    if int(sb["current_day"]) != int(sb["source_day"]):
        raise SandboxError("业务日已推进，不能再用原库存快照确认；请新建沙盒")
    snap = _row(conn, "SELECT snapshot_json FROM sim_snapshots WHERE episode_id=? AND day=?",
                (sb["source_episode_id"], int(sb["source_day"])))
    if not snap or hashlib.sha256(snap["snapshot_json"].encode("utf-8")).hexdigest() != sb["snapshot_sha256"]:
        raise SandboxError("来源库存快照已变化，确认中止")
    if confirmed_qty > int(suggestion["max_units_per_sku"]):
        raise SandboxError(f"超过单品上限 {suggestion['max_units_per_sku']} 件")
    reason = str(adjustment_reason or "").strip()
    if confirmed_qty != int(suggestion["suggested_qty"]) and not reason:
        raise SandboxError("人工调整数量必须填写调整理由")
    total = confirmed_qty * int(suggestion["unit_cost_cents"])
    cash = cash_balance(conn, sandbox_id)
    if total > cash:
        raise SandboxError(f"现金不足：需 {total} 分，现有 {cash} 分")
    order_id = f"SO-{sandbox_id}-1"
    order_day = int(sb["current_day"])
    expected_day = order_day + 1
    with conn:
        conn.execute(
            "INSERT INTO sandbox_orders(order_id, sandbox_id, suggestion_version, order_day, expected_day, "
            "status, total_cost_cents, adjustment_reason, created_at) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?)",
            (order_id, sandbox_id, sb["suggestion_version"], order_day, expected_day, total, reason, now_iso()),
        )
        conn.execute(
            "INSERT INTO sandbox_order_lines(order_id, line_no, sku, suggested_qty, confirmed_qty, "
            "unit_cost_cents, expected_day, original_expected_day) VALUES (?, 1, ?, ?, ?, ?, ?, ?)",
            (order_id, sku, int(suggestion["suggested_qty"]), confirmed_qty,
             int(suggestion["unit_cost_cents"]), expected_day, expected_day),
        )
        conn.execute(
            "INSERT INTO sandbox_cash_moves(sandbox_id, day, amount_cents, kind, ref_id, note, created_at) "
            "VALUES (?, ?, ?, 'order_purchase', ?, '确认模拟采购单即扣款', ?)",
            (sandbox_id, order_day, -total, order_id, now_iso()),
        )
        conn.execute("UPDATE sandboxes SET status='ordered' WHERE sandbox_id=?", (sandbox_id,))
        conn.execute(
            "INSERT INTO sandbox_events(sandbox_id, day, event_type, detail_json, created_at) VALUES (?, ?, 'order_confirmed', ?, ?)",
            (sandbox_id, order_day, json.dumps(
                {"order_id": order_id, "suggested_qty": int(suggestion["suggested_qty"]),
                 "confirmed_qty": confirmed_qty, "reason": reason, "total_cost_cents": total},
                ensure_ascii=False), now_iso()),
        )
    return {
        "order_id": order_id, "created": True, "total_cost_cents": total,
        "cash_after_cents": cash - total, "message": "已生成一张模拟采购单并扣款一次",
    }


def advance_sandbox_day(conn: sqlite3.Connection, sandbox_id: str) -> int:
    """Explicit controlled demo action; a page refresh never calls this."""
    sb = get_sandbox(conn, sandbox_id)
    new_day = int(sb["current_day"]) + 1
    with conn:
        conn.execute("UPDATE sandboxes SET current_day=? WHERE sandbox_id=?", (new_day, sandbox_id))
        conn.execute(
            "INSERT INTO sandbox_events(sandbox_id, day, event_type, detail_json, created_at) VALUES (?, ?, 'day_advanced', ?, ?)",
            (sandbox_id, new_day, json.dumps({"from": sb["current_day"], "to": new_day}), now_iso()),
        )
    return new_day


def add_sandbox_receipt(
    conn: sqlite3.Connection,
    sandbox_id: str,
    received_qty: int,
    *,
    receipt_id: str | None = None,
    received_day: int | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Record one physical receipt; same receipt_id is idempotent, over-receipt refused."""
    if not isinstance(received_qty, int) or isinstance(received_qty, bool) or received_qty <= 0:
        raise SandboxError("实收数量必须是正整数")
    sb = get_sandbox(conn, sandbox_id)
    order = get_order(conn, sandbox_id)
    if not order:
        raise SandboxError("请先确认模拟采购单，再登记收货")
    lines = get_order_lines(conn, sandbox_id)
    if not lines:
        raise SandboxError("模拟采购单没有订单行")
    line = lines[0]
    day = int(sb["current_day"]) if received_day is None else int(received_day)
    if day != int(sb["current_day"]):
        raise SandboxError("实际到货日只能是当前模拟业务日")
    if day < int(order["order_day"]):
        raise SandboxError("到货日不能早于下单日")
    if receipt_id is None or not str(receipt_id).strip():
        count = conn.execute("SELECT COUNT(*) FROM sandbox_receipts WHERE sandbox_id=?", (sandbox_id,)).fetchone()[0]
        receipt_id = f"GR-{sandbox_id}-{int(count) + 1:02d}"
    receipt_id = str(receipt_id).strip()
    existing = _row(conn, "SELECT * FROM sandbox_receipts WHERE receipt_id=?", (receipt_id,))
    if existing:
        if (existing["sandbox_id"] == sandbox_id and existing["order_id"] == order["order_id"]
                and existing["line_no"] == line["line_no"] and int(existing["received_qty"]) == received_qty
                and int(existing["received_day"]) == day):
            return {
                "receipt_id": receipt_id, "created": False, "over_receipt": False,
                "message": "重复收货单号：幂等返回原记录，库存不重复增加",
            }
        raise SandboxError(f"收货单号 {receipt_id} 已存在但内容不同，拒绝重复入账")
    already = sum(int(r["received_qty"]) for r in get_receipts(conn, sandbox_id) if r["line_no"] == line["line_no"])
    remaining = int(line["confirmed_qty"]) - already
    if received_qty > remaining:
        raise OverReceiptError(f"超收：订单行确认 {line['confirmed_qty']}，已收 {already}，只剩 {remaining}，本次 {received_qty}")
    cat = _row(conn, "SELECT shelf_life_days FROM catalog WHERE sku=?", (line["sku"],))
    shelf = int(cat["shelf_life_days"]) if cat else 1
    expiry_day = day + shelf - 1
    lot_id = f"{receipt_id}-LOT"
    with conn:
        conn.execute(
            "INSERT INTO sandbox_receipts(receipt_id, sandbox_id, order_id, line_no, sku, received_qty, "
            "received_day, expiry_day, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (receipt_id, sandbox_id, order["order_id"], line["line_no"], line["sku"], received_qty,
             day, expiry_day, str(note or ""), now_iso()),
        )
        conn.execute(
            "INSERT INTO sandbox_inventory_moves(sandbox_id, day, sku, move_type, quantity, ref_type, ref_id, note, created_at) "
            "VALUES (?, ?, ?, 'receipt', ?, 'receipt', ?, ?, ?)",
            (sandbox_id, day, line["sku"], received_qty, receipt_id, str(note or ""), now_iso()),
        )
        conn.execute(
            "INSERT INTO sandbox_lots(lot_id, sandbox_id, sku, units, received_day, expiry_day, source_type, source_ref, note) "
            "VALUES (?, ?, ?, ?, ?, ?, 'receipt', ?, ?)",
            (lot_id, sandbox_id, line["sku"], received_qty, day, expiry_day, receipt_id, str(note or "")),
        )
        conn.execute(
            "INSERT INTO sandbox_events(sandbox_id, day, event_type, detail_json, created_at) VALUES (?, ?, 'receipt_recorded', ?, ?)",
            (sandbox_id, day, json.dumps(
                {"receipt_id": receipt_id, "sku": line["sku"], "qty": received_qty, "remaining_before": remaining},
                ensure_ascii=False), now_iso()),
        )
        conn.execute("UPDATE sandboxes SET status='partial_received' WHERE sandbox_id=?", (sandbox_id,))
    return {
        "receipt_id": receipt_id, "created": True, "over_receipt": False,
        "remaining_after": remaining - received_qty,
        "message": f"已登记实收 {received_qty} 件，库存与流水同事务写入",
    }


def order_line_status(conn: sqlite3.Connection, sandbox_id: str) -> dict[str, Any]:
    """Due-date performance: only due lines enter the denominator.

    On-time needs cumulative receipts by the expected day (inclusive).  Once a
    line is late, later completion still does not become on-time historically.
    """
    sb = get_sandbox(conn, sandbox_id)
    current = int(sb["current_day"])
    lines = get_order_lines(conn, sandbox_id)
    receipts = get_receipts(conn, sandbox_id)
    out: list[dict[str, Any]] = []
    due_count = 0
    on_time_count = 0
    late_complete_count = 0
    overdue_open_count = 0
    for line in lines:
        mine = [r for r in receipts if r["line_no"] == line["line_no"] and r["order_id"] == line["order_id"]]
        received = sum(int(r["received_qty"]) for r in mine)
        by_due = sum(int(r["received_qty"]) for r in mine if int(r["received_day"]) <= int(line["expected_day"]))
        due = current >= int(line["expected_day"])
        open_qty = max(0, int(line["confirmed_qty"]) - received)
        on_time = due and by_due >= int(line["confirmed_qty"])
        late_complete = due and received >= int(line["confirmed_qty"]) and not on_time
        overdue_open = due and received < int(line["confirmed_qty"])
        if due:
            due_count += 1
            on_time_count += int(on_time)
            late_complete_count += int(late_complete)
            overdue_open_count += int(overdue_open)
        if not due:
            status = "未到期已收齐" if received >= int(line["confirmed_qty"]) else (
                "未到期部分收货" if received > 0 else "未到期"
            )
        elif on_time:
            status = "按期足量"
        elif late_complete:
            status = "逾期补齐（历史未按期）"
        elif current == int(line["expected_day"]):
            status = "到期日未齐"
        else:
            status = "逾期未齐" if received > 0 else "逾期未交"
        item = dict(line)
        item.update({
            "received_qty": received, "received_by_due": by_due, "open_qty": open_qty,
            "is_due": due, "on_time_complete": on_time, "late_complete": late_complete,
            "overdue_open": overdue_open, "status": status,
            "last_received_day": max((int(r["received_day"]) for r in mine), default=None),
        })
        out.append(item)
    return {
        "lines": out,
        "summary": {
            "current_day": current, "due_lines": due_count, "on_time_lines": on_time_count,
            "late_complete_lines": late_complete_count, "overdue_open_lines": overdue_open_count,
            "on_time_rate": (on_time_count / due_count) if due_count else None,
        },
    }


def sandbox_review(conn: sqlite3.Connection, sandbox_id: str) -> dict[str, Any]:
    """One-screen suggestion -> adjustment -> receipt -> difference review."""
    sb = get_sandbox(conn, sandbox_id)
    suggestion = get_suggestion(conn, sandbox_id) or {}
    order = get_order(conn, sandbox_id)
    lines = order_line_status(conn, sandbox_id)["lines"]
    receipt_rows = get_receipts(conn, sandbox_id)
    return {
        "sandbox": sb, "suggestion": suggestion, "order": order,
        "lines": lines, "receipts": receipt_rows, "cash_cents": cash_balance(conn, sandbox_id),
    }
