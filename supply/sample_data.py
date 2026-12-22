"""Deterministic synthetic V2 import samples and Excel/CSV template writers.

The valid sample is a small 3-day campus store ledger.  It is deliberately
small enough to hand-check: onigiri day 2 has opening 0 + receipt 15 - sold 12
- expired 3 - terminal 0 = closing 0.  All rows are synthetic.
"""

from __future__ import annotations

import copy
import csv
from pathlib import Path
from typing import Any, Mapping, Sequence

from supply.xlsx import write_xlsx

SKUS = ("onigiri", "bread", "water")
SKU_NAMES = {"onigiri": "饭团", "bread": "面包", "water": "瓶装水"}

TABLE_ORDER: tuple[str, ...] = (
    "catalog",
    "purchase_orders",
    "purchase_order_lines",
    "receipt_batches",
    "sales",
    "inventory_moves",
)

TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "catalog": ("sku", "name_zh", "unit_cost_cents", "unit_price_cents", "shelf_life_days"),
    "purchase_orders": ("order_id", "supplier", "order_day", "total_cents", "note"),
    "purchase_order_lines": ("order_id", "line_no", "sku", "ordered_qty", "unit_cost_cents", "expected_day"),
    "receipt_batches": (
        "receipt_id", "order_id", "line_no", "sku", "received_qty",
        "received_day", "expiry_day", "note",
    ),
    "sales": ("sale_id", "day", "sku", "units_sold", "sold_out", "revenue_cents"),
    "inventory_moves": ("move_id", "day", "sku", "move_type", "quantity", "source_ref", "note"),
}

_CATALOG = (
    {"sku": "onigiri", "name_zh": "饭团", "unit_cost_cents": 300, "unit_price_cents": 500, "shelf_life_days": 1},
    {"sku": "bread", "name_zh": "面包", "unit_cost_cents": 400, "unit_price_cents": 700, "shelf_life_days": 2},
    {"sku": "water", "name_zh": "瓶装水", "unit_cost_cents": 100, "unit_price_cents": 200, "shelf_life_days": 30},
)

_ORDERS = (
    {"order_id": "PO-1001", "supplier": "校园便利店配送中心", "order_day": 1, "total_cents": 10000,
     "note": "第2天到期；饭团分批到货"},
    {"order_id": "PO-1002", "supplier": "校外饮品供应商", "order_day": 1, "total_cents": 1000,
     "note": "截至第3天未交，属逾期未齐"},
    {"order_id": "PO-1003", "supplier": "校外饮品供应商", "order_day": 3, "total_cents": 1500,
     "note": "第5天到期，尚未到期"},
)

_LINES = (
    {"order_id": "PO-1001", "line_no": 1, "sku": "onigiri", "ordered_qty": 20, "unit_cost_cents": 300, "expected_day": 2},
    {"order_id": "PO-1001", "line_no": 2, "sku": "bread", "ordered_qty": 10, "unit_cost_cents": 400, "expected_day": 2},
    {"order_id": "PO-1002", "line_no": 1, "sku": "water", "ordered_qty": 10, "unit_cost_cents": 100, "expected_day": 2},
    {"order_id": "PO-1003", "line_no": 1, "sku": "water", "ordered_qty": 15, "unit_cost_cents": 100, "expected_day": 5},
)

_RECEIPTS = (
    {"receipt_id": "RCT-1001-A", "order_id": "PO-1001", "line_no": 1, "sku": "onigiri",
     "received_qty": 15, "received_day": 2, "expiry_day": 2, "note": "到期日只收15，余5未交"},
    {"receipt_id": "RCT-1001-B", "order_id": "PO-1001", "line_no": 2, "sku": "bread",
     "received_qty": 10, "received_day": 2, "expiry_day": 3, "note": "按期足量"},
    {"receipt_id": "RCT-1001-C", "order_id": "PO-1001", "line_no": 1, "sku": "onigiri",
     "received_qty": 5, "received_day": 3, "expiry_day": 3, "note": "次日补齐5件，但历史按期结果仍未达标"},
)

_SALES_ROWS = (
    (1, "onigiri", 8), (1, "bread", 12), (1, "water", 20),
    (2, "onigiri", 12), (2, "bread", 10), (2, "water", 6),
    (3, "onigiri", 4), (3, "bread", 6), (3, "water", 4),
)

_EXPIRY = {(1, "onigiri"): 2, (2, "onigiri"): 3, (3, "onigiri"): 1}
_TERMINAL = {(3, "bread"): 2}


def _catalog_price() -> dict[str, tuple[int, int]]:
    return {r["sku"]: (int(r["unit_cost_cents"]), int(r["unit_price_cents"])) for r in _CATALOG}


def valid_bundle() -> dict[str, list[dict[str, Any]]]:
    """A small balanced 3-day ledger; all values are synthetic."""
    prices = _catalog_price()
    sales: list[dict[str, Any]] = []
    sales_by_day_sku: dict[tuple[int, str], int] = {}
    for day, sku, units in _SALES_ROWS:
        _, price = prices[sku]
        sold_out = 1 if (day == 3 and sku == "water") else 0  # available was exactly 4 that day
        sale_id = f"S-D{day}-{sku.upper()}"
        sales.append(
            {
                "sale_id": sale_id, "day": day, "sku": sku, "units_sold": units,
                "sold_out": sold_out, "revenue_cents": units * price,
            }
        )
        sales_by_day_sku[(day, sku)] = units
    receipts = [dict(row) for row in _RECEIPTS]
    receipt_by_day_sku: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for row in receipts:
        receipt_by_day_sku.setdefault((row["received_day"], row["sku"]), []).append(row)

    moves: list[dict[str, Any]] = []
    current = {"onigiri": 10, "bread": 20, "water": 30}  # day-1 opening balances
    for day in range(1, 4):
        for sku in SKUS:
            opening = current[sku]
            if opening > 0:
                moves.append({
                    "move_id": f"MV-OPEN-D{day}-{sku.upper()}", "day": day, "sku": sku,
                    "move_type": "opening", "quantity": opening, "source_ref": "",
                    "note": "期初（第1天为导入期初，其后为上日期末结转）",
                })
            for row in sorted(receipt_by_day_sku.get((day, sku), []), key=lambda r: r["receipt_id"]):
                moves.append({
                    "move_id": f"MV-{row['receipt_id']}", "day": day, "sku": sku,
                    "move_type": "receipt", "quantity": row["received_qty"], "source_ref": row["receipt_id"],
                    "note": row["note"],
                })
            sold = sales_by_day_sku.get((day, sku), 0)
            if sold:
                moves.append({
                    "move_id": f"MV-S-D{day}-{sku.upper()}", "day": day, "sku": sku,
                    "move_type": "sale", "quantity": -sold, "source_ref": f"S-D{day}-{sku.upper()}",
                    "note": "销售出库",
                })
            expired = _EXPIRY.get((day, sku), 0)
            if expired:
                moves.append({
                    "move_id": f"MV-EXP-D{day}-{sku.upper()}", "day": day, "sku": sku,
                    "move_type": "expiry", "quantity": -expired, "source_ref": "",
                    "note": "到期报废（不等于末日清理）",
                })
            terminal = _TERMINAL.get((day, sku), 0)
            if terminal:
                moves.append({
                    "move_id": f"MV-TERM-D{day}-{sku.upper()}", "day": day, "sku": sku,
                    "move_type": "terminal", "quantity": -terminal, "source_ref": "",
                    "note": "末日未过期清理（不计报废）",
                })
            current[sku] = opening + sum(
                r["received_qty"] for r in receipt_by_day_sku.get((day, sku), [])
            ) - sold - expired - terminal
    if any(current.values()):
        raise AssertionError(f"sample ledger not balanced at day 3: {current}")
    return {
        "catalog": [dict(r) for r in _CATALOG],
        "purchase_orders": [dict(r) for r in _ORDERS],
        "purchase_order_lines": [dict(r) for r in _LINES],
        "receipt_batches": receipts,
        "sales": sales,
        "inventory_moves": moves,
    }


def invalid_bundle() -> dict[str, list[dict[str, Any]]]:
    """A copy of the valid sample with deliberate, explainable mistakes."""
    b = copy.deepcopy(valid_bundle())

    # Required field missing + unknown SKU under a separate order.
    b["purchase_orders"].append({
        "order_id": "PO-BAD-1", "supplier": "", "order_day": 1, "total_cents": 2900, "note": "含错样例：供应商缺失、总额不符",
    })
    b["purchase_order_lines"].append({
        "order_id": "PO-BAD-1", "line_no": 1, "sku": "sandwich", "ordered_qty": 10,
        "unit_cost_cents": 300, "expected_day": 2,
    })
    # Duplicate business key (PO-1003, line 1 already exists).
    b["purchase_order_lines"].append({
        "order_id": "PO-1003", "line_no": 1, "sku": "water", "ordered_qty": 16,
        "unit_cost_cents": 100, "expected_day": 5,
    })
    # Over-receipt: line ordered 20, already received 15 + 5, now another 10.
    b["receipt_batches"].append({
        "receipt_id": "RCT-BAD-OVER", "order_id": "PO-1001", "line_no": 1, "sku": "onigiri",
        "received_qty": 10, "received_day": 3, "expiry_day": 3, "note": "含错样例：超收",
    })
    # Date anomaly: expiry before receipt.
    b["receipt_batches"].append({
        "receipt_id": "RCT-BAD-DATE", "order_id": "PO-1003", "line_no": 1, "sku": "water",
        "received_qty": 1, "received_day": 3, "expiry_day": 2, "note": "含错样例：到期早于到货",
    })
    # Amount inconsistency: revenue <> units * public price.
    for row in b["sales"]:
        if row["sale_id"] == "S-D2-BREAD":
            row["revenue_cents"] = 7001
            break
    # Duplicate sale primary key.
    b["sales"].append({
        "sale_id": "S-D1-WATER", "day": 1, "sku": "water", "units_sold": 19,
        "sold_out": 0, "revenue_cents": 3800,
    })
    # Ledger disagrees with the sales row quantity (-12 vs -11).
    for row in b["inventory_moves"]:
        if row["move_id"] == "MV-S-D2-ONIGIRI":
            row["quantity"] = -11
            break
    return b


def _row_values(table: str, row: Mapping[str, Any]) -> list[Any]:
    return [row.get(col, "") for col in TABLE_COLUMNS[table]]


def write_csv_bundle(directory: str | Path, bundle: Mapping[str, Sequence[Mapping[str, Any]]], *, template: bool = False) -> list[Path]:
    out_dir = Path(directory)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for table in TABLE_ORDER:
        path = out_dir / f"{table}.csv"
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh, lineterminator="\n")
            writer.writerow(TABLE_COLUMNS[table])
            if not template:
                for row in bundle.get(table, []):
                    writer.writerow(_row_values(table, row))
        written.append(path)
    return written


def write_excel_bundle(path: str | Path, bundle: Mapping[str, Sequence[Mapping[str, Any]]], *, template: bool = False) -> Path:
    sheets: dict[str, list[list[Any]]] = {}
    if template:
        sheets["说明"] = [
            ["V2 供应链工作台导入模板"],
            ["一张工作簿六个工作表；表头不可改名。日期均为仿真日整数，金额单位均为整数分。"],
            ["导出含错样例可在“数据导入”页预览：错误行不会入账，可在异常表或异常中心查看。"],
            ["字段含义见各表表头；inventory_moves 的 quantity 带符号（销售/过期/末日清理为负）。"],
        ]
    for table in TABLE_ORDER:
        rows: list[list[Any]] = [list(TABLE_COLUMNS[table])]
        if not template:
            rows += [_row_values(table, row) for row in bundle.get(table, [])]
        sheets[table] = rows
    return write_xlsx(path, sheets)


def write_all_samples(templates_dir: str | Path) -> dict[str, str]:
    """Write CSV template/valid/invalid folders and three real .xlsx files."""
    root = Path(templates_dir)
    valid, invalid = valid_bundle(), invalid_bundle()
    write_csv_bundle(root / "csv" / "template", {}, template=True)
    write_csv_bundle(root / "csv" / "valid", valid)
    write_csv_bundle(root / "csv" / "invalid", invalid)
    write_excel_bundle(root / "excel" / "supply_template.xlsx", valid, template=True)
    write_excel_bundle(root / "excel" / "supply_valid.xlsx", valid)
    write_excel_bundle(root / "excel" / "supply_invalid.xlsx", invalid)
    return {
        "csv_template_dir": str(root / "csv" / "template"),
        "csv_valid_dir": str(root / "csv" / "valid"),
        "csv_invalid_dir": str(root / "csv" / "invalid"),
        "excel_template": str(root / "excel" / "supply_template.xlsx"),
        "excel_valid": str(root / "excel" / "supply_valid.xlsx"),
        "excel_invalid": str(root / "excel" / "supply_invalid.xlsx"),
    }
