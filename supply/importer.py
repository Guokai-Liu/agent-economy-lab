"""CSV / real-XLSX preview-validation and atomic SQLite import (V2.0).

Validation is complete before any business row is written.  Re-import is
idempotent by business key (not by filename); an existing key with different
values is reported as a conflict and never overwritten.  The preview returns
row-level field, key, date, amount and cross-table issues with fix suggestions.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from supply.db import now_iso
from supply.sample_data import TABLE_COLUMNS, TABLE_ORDER
from supply.xlsx import read_xlsx_bytes

INT_FIELDS: dict[str, set[str]] = {
    "catalog": {"unit_cost_cents", "unit_price_cents", "shelf_life_days"},
    "purchase_orders": {"order_day", "total_cents"},
    "purchase_order_lines": {"line_no", "ordered_qty", "unit_cost_cents", "expected_day"},
    "receipt_batches": {"line_no", "received_qty", "received_day", "expiry_day"},
    "sales": {"day", "units_sold", "sold_out", "revenue_cents"},
    "inventory_moves": {"day", "quantity"},
}
OPTIONAL_TEXT: dict[str, set[str]] = {
    "purchase_orders": {"note"},
    "receipt_batches": {"note"},
    "inventory_moves": {"source_ref", "note"},
}
KEY_COLUMNS: dict[str, tuple[str, ...]] = {
    "catalog": ("sku",),
    "purchase_orders": ("order_id",),
    "purchase_order_lines": ("order_id", "line_no"),
    "receipt_batches": ("receipt_id",),
    "sales": ("sale_id",),
    "inventory_moves": ("move_id",),
}
MOVE_TYPES = {"opening", "receipt", "sale", "expiry", "terminal", "adjustment"}


class ImportLoadError(ValueError):
    """The uploaded file/bundle cannot be read as the V2 template."""


@dataclass
class ImportValidation:
    source_name: str
    bundle: dict[str, list[dict[str, Any]]]
    typed: dict[str, list[dict[str, Any]]]
    issues: list[dict[str, Any]]
    row_totals: dict[str, int]
    bad_rows: set[tuple[str, int]] = field(default_factory=set)
    identical_rows: set[tuple[str, int]] = field(default_factory=set)
    sha256: str = ""

    @property
    def can_commit(self) -> bool:
        return not self.issues

    @property
    def error_rows(self) -> int:
        return len(self.bad_rows)

    @property
    def total_rows(self) -> int:
        return sum(self.row_totals.values())

    @property
    def passed_rows(self) -> int:
        return self.total_rows - self.error_rows

    def passed_for(self, table: str) -> int:
        return self.row_totals.get(table, 0) - sum(1 for t, _ in self.bad_rows if t == table)


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _headers_ok(table: str, headers: Sequence[str]) -> list[str]:
    missing = [c for c in TABLE_COLUMNS[table] if c not in headers]
    if missing:
        raise ImportLoadError(f"{table} 缺少必填列: {', '.join(missing)}")
    return list(TABLE_COLUMNS[table])


def _csv_bundle(files: Mapping[str, bytes]) -> dict[str, list[dict[str, str]]]:
    bundle: dict[str, list[dict[str, str]]] = {}
    for filename, raw in files.items():
        stem = Path(str(filename)).stem
        if stem not in TABLE_COLUMNS:
            continue
        text: str
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gb18030")
        reader = csv.reader(io.StringIO(text))
        try:
            header = [h.strip() for h in next(reader)]
        except StopIteration:
            raise ImportLoadError(f"{filename} 是空文件，缺少表头") from None
        cols = _headers_ok(stem, header)
        rows: list[dict[str, str]] = []
        for raw_row in reader:
            if not any(str(v).strip() for v in raw_row):
                continue
            padded = list(raw_row) + [""] * max(0, len(header) - len(raw_row))
            record = dict(zip(header, padded))
            rows.append({c: str(record.get(c, "")).strip() for c in cols})
        bundle[stem] = rows
    return bundle


def load_csv_bundle(files: Mapping[str, bytes]) -> dict[str, list[dict[str, str]]]:
    if not files:
        raise ImportLoadError("没有可读取的 CSV 文件")
    bundle = _csv_bundle(files)
    if not bundle:
        raise ImportLoadError(f"文件名须为: {', '.join(t + '.csv' for t in TABLE_ORDER)}")
    return bundle


def load_csv_directory(directory: str | Path) -> dict[str, list[dict[str, str]]]:
    root = Path(directory)
    files = {p.name: p.read_bytes() for p in sorted(root.glob("*.csv"))}
    return load_csv_bundle(files)


def load_xlsx_bundle(data: bytes) -> dict[str, list[dict[str, str]]]:
    try:
        sheets = read_xlsx_bytes(data)
    except Exception as exc:  # corrupted zip / unsupported xlsx
        raise ImportLoadError(f"无法读取 Excel 工作簿: {exc}") from None
    bundle: dict[str, list[dict[str, str]]] = {}
    for name, rows in sheets.items():
        if name not in TABLE_COLUMNS:
            continue  # the template's "说明" sheet and any unrelated sheet
        if not rows:
            bundle[name] = []
            continue
        header = [_cell_text(x) for x in rows[0]]
        cols = _headers_ok(name, header)
        out: list[dict[str, str]] = []
        for raw_row in rows[1:]:
            vals = list(raw_row) + [None] * max(0, len(header) - len(raw_row))
            record = dict(zip(header, vals))
            if not any(_cell_text(record.get(c, "")) for c in cols):
                continue
            out.append({c: _cell_text(record.get(c, "")) for c in cols})
        bundle[name] = out
    if not bundle:
        raise ImportLoadError("工作簿中没有 V2 表（catalog / purchase_orders / ...）")
    return bundle


def load_xlsx_path(path: str | Path) -> dict[str, list[dict[str, str]]]:
    return load_xlsx_bundle(Path(path).read_bytes())


def _key_token(table: str, row: Mapping[str, Any]) -> str:
    vals = []
    for col in KEY_COLUMNS[table]:
        v = row.get(col)
        if v is None or v == "":
            return ""
        vals.append(str(v))
    return "|".join(vals)


def _canonical_existing(table: str, row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in TABLE_COLUMNS[table]:
        value = row[col]
        if value is None:
            value = ""
        out[col] = value
    return out


def _db_rows(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    cols = ", ".join(TABLE_COLUMNS[table])
    return [_canonical_existing(table, r) for r in conn.execute(f"SELECT {cols} FROM {table}").fetchall()]


def _has_ints(row: Mapping[str, Any], fields: Sequence[str]) -> bool:
    """Guard cross-table arithmetic from None/str values left by field errors."""
    return all(isinstance(row.get(f), int) and not isinstance(row.get(f), bool) for f in fields)


def validate_import(conn: sqlite3.Connection, bundle: Mapping[str, Sequence[Mapping[str, Any]]], source_name: str) -> ImportValidation:
    """Return a full preview; nothing is written here."""
    normalized: dict[str, list[dict[str, Any]]] = {
        t: [dict(row) for row in bundle.get(t, [])] for t in TABLE_ORDER
    }
    typed: dict[str, list[dict[str, Any]]] = {t: [] for t in TABLE_ORDER}
    issues: list[dict[str, Any]] = []
    bad_rows: set[tuple[str, int]] = set()
    row_totals = {t: len(normalized[t]) for t in TABLE_ORDER}

    def add(table: str, idx: int | None, field_name: str, code: str, message: str, suggestion: str = "") -> None:
        row_no = None if idx is None else idx + 2  # header is row 1
        key = ""
        if idx is not None and idx < len(typed.get(table, [])):
            key = _key_token(table, typed[table][idx])
        if idx is not None and not key and idx < len(normalized.get(table, [])):
            key = _key_token(table, normalized[table][idx])
        issues.append({
            "table": table, "row_no": row_no, "business_key": key or field_name,
            "field": field_name, "code": code, "message": message, "suggestion": suggestion,
        })
        if idx is not None:
            bad_rows.add((table, idx))

    # Missing / empty tables and missing columns are structural preview errors.
    for table in TABLE_ORDER:
        rows = normalized[table]
        if table not in bundle:
            add(table, None, "table", "missing_table", f"缺少表 {table}", "请使用 templates/v2 的六表模板")
        elif not rows:
            add(table, None, "table", "empty_table", f"表 {table} 没有数据行", "请至少提供一行有效业务数据")
        if rows:
            present = set().union(*(row.keys() for row in rows))
            missing_cols = [c for c in TABLE_COLUMNS[table] if c not in present]
            if missing_cols:
                add(table, None, "column", "missing_column",
                    f"表 {table} 缺少列: {', '.join(missing_cols)}", "按模板表头补齐字段")

    # Field-level parsing and type/business-format checks.
    for table in TABLE_ORDER:
        for idx, raw in enumerate(normalized[table]):
            row: dict[str, Any] = {}
            row_errors = 0
            for col in TABLE_COLUMNS[table]:
                val = raw.get(col, "")
                if col in INT_FIELDS[table]:
                    text = _cell_text(val)
                    if text == "":
                        add(table, idx, col, "missing_required", f"{col} 必填", "请填写整数")
                        row_errors += 1
                        row[col] = None
                    else:
                        try:
                            row[col] = int(text)
                        except ValueError:
                            add(table, idx, col, "invalid_integer", f"{col}={text!r} 不是整数", "请填写不含小数的整数")
                            row_errors += 1
                            row[col] = None
                else:
                    text = _cell_text(val)
                    row[col] = text
                    if not text and col not in OPTIONAL_TEXT.get(table, set()):
                        add(table, idx, col, "missing_required", f"{col} 必填", "请填写")
                        row_errors += 1
            typed[table].append(row)

            # Per-table checks; only run when the needed typed fields parsed.
            if row_errors:
                continue
            if table == "catalog":
                if row["unit_cost_cents"] < 0 or row["unit_price_cents"] < 0:
                    add(table, idx, "unit_cost_cents", "negative_money", "金额不能为负（金额单位：整数分）", "请用非负整数分")
                if row["shelf_life_days"] < 1:
                    add(table, idx, "shelf_life_days", "invalid_shelf_life", "保质期至少 1 天", "请填写 >= 1 的整数")
            elif table == "purchase_orders":
                if row["order_day"] < 0 or row["total_cents"] < 0:
                    add(table, idx, "order_day", "negative_value", "日期/金额不能为负", "请检查仿真日与整数分")
            elif table == "purchase_order_lines":
                if row["line_no"] < 1 or row["ordered_qty"] <= 0:
                    add(table, idx, "ordered_qty", "invalid_quantity", "line_no 至少 1，ordered_qty 必须大于 0", "请修改行号或数量")
                if row["unit_cost_cents"] < 0 or row["expected_day"] < 0:
                    add(table, idx, "expected_day", "negative_value", "单价/预计到货日不能为负", "请检查")
            elif table == "receipt_batches":
                if row["line_no"] < 1 or row["received_qty"] <= 0:
                    add(table, idx, "received_qty", "invalid_quantity", "line_no 至少 1，received_qty 必须大于 0", "请修改行号或实收数量")
                if row["received_day"] < 0 or row["expiry_day"] < row["received_day"]:
                    add(table, idx, "expiry_day", "invalid_date", "到期日必须不早于实际到货日", "请检查 received_day / expiry_day")
            elif table == "sales":
                if row["day"] < 0 or row["units_sold"] < 0 or row["revenue_cents"] < 0:
                    add(table, idx, "units_sold", "negative_value", "日期/销量/收入不能为负", "请检查")
                if row["sold_out"] not in (0, 1):
                    add(table, idx, "sold_out", "invalid_flag", "sold_out 只能是 0 或 1", "请填 0/1")
            elif table == "inventory_moves":
                if row["day"] < 0:
                    add(table, idx, "day", "negative_value", "仿真日不能为负", "请检查")
                if row["move_type"] not in MOVE_TYPES:
                    add(table, idx, "move_type", "invalid_move_type",
                        f"move_type={row['move_type']!r} 不支持", f"可选: {', '.join(sorted(MOVE_TYPES))}")
                qty, mt = row["quantity"], row["move_type"]
                if mt in ("opening", "receipt") and qty < 0:
                    add(table, idx, "quantity", "invalid_sign", f"{mt} 数量必须为正/零", "入库记正数")
                if mt == "receipt" and qty <= 0:
                    add(table, idx, "quantity", "invalid_quantity", "receipt 数量必须大于 0", "请检查实收")
                if mt in ("sale", "expiry", "terminal") and qty >= 0:
                    add(table, idx, "quantity", "invalid_sign", f"{mt} 数量必须为负数", "出库/报废记负数")
                if mt == "adjustment" and qty == 0:
                    add(table, idx, "quantity", "invalid_quantity", "adjustment 不能为 0", "请填写非零调整量")

    # Duplicate business keys inside this bundle.
    for table in TABLE_ORDER:
        seen: set[str] = set()
        for idx, row in enumerate(typed[table]):
            key = _key_token(table, row)
            if not key:
                continue
            if key in seen:
                add(table, idx, "business_key", "duplicate_business_key",
                    f"业务键重复: {key}", "同一业务键只能出现一次；请保留一行或换新键")
            seen.add(key)

    # Existing DB rows: identical => skip; different => conflict (never overwrite).
    existing: dict[str, list[dict[str, Any]]] = {t: _db_rows(conn, t) for t in TABLE_ORDER}
    existing_by_key: dict[str, dict[str, dict[str, Any]]] = {
        t: {_key_token(t, r): r for r in existing[t] if _key_token(t, r)} for t in TABLE_ORDER
    }
    identical_rows: set[tuple[str, int]] = set()
    for table in TABLE_ORDER:
        for idx, row in enumerate(typed[table]):
            if (table, idx) in bad_rows:
                continue
            key = _key_token(table, row)
            old = existing_by_key[table].get(key) if key else None
            if old is None:
                continue
            if all(str(old[c]) == str(row.get(c, "")) for c in TABLE_COLUMNS[table]):
                identical_rows.add((table, idx))
            else:
                diffs = [c for c in TABLE_COLUMNS[table] if str(old[c]) != str(row.get(c, ""))]
                add(table, idx, "business_key", "existing_conflict",
                    f"业务键 {key} 已存在且字段不同: {', '.join(diffs)}",
                    "系统不覆盖已入账数据；请使用新业务键，或在原批次中修正后再导入")

    # Build the would-be state: existing rows + first incoming row per new key.
    merged: dict[str, list[dict[str, Any]]] = {}
    for table in TABLE_ORDER:
        rows = [dict(r) for r in existing_by_key[table].values()]
        keys = set(existing_by_key[table])
        seen: set[str] = set()
        for idx, row in enumerate(typed[table]):
            key = _key_token(table, row)
            if not key or key in seen:
                continue
            seen.add(key)
            if key not in keys:
                rows.append(dict(row))
                keys.add(key)
        merged[table] = rows

    catalogs = {r["sku"]: r for r in merged["catalog"] if r.get("sku")}
    orders = {r["order_id"]: r for r in merged["purchase_orders"] if r.get("order_id")}
    lines = {(r["order_id"], r["line_no"]): r for r in merged["purchase_order_lines"] if r.get("order_id") is not None}
    receipts = {r["receipt_id"]: r for r in merged["receipt_batches"] if r.get("receipt_id")}
    sales = {r["sale_id"]: r for r in merged["sales"] if r.get("sale_id")}
    moves = {r["move_id"]: r for r in merged["inventory_moves"] if r.get("move_id")}
    invalid_receipt_ids = {
        typed["receipt_batches"][idx].get("receipt_id")
        for table, idx in bad_rows if table == "receipt_batches"
    }
    invalid_sale_ids = {
        typed["sales"][idx].get("sale_id")
        for table, idx in bad_rows if table == "sales"
    }
    over_receipt_ids: set[str] = set()
    receipt_groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for receipt in receipts.values():
        if (receipt.get("receipt_id") in invalid_receipt_ids
                or not _has_ints(receipt, ("line_no", "received_qty", "received_day"))):
            continue
        receipt_groups.setdefault((receipt["order_id"], int(receipt["line_no"])), []).append(receipt)
    for (order_id, line_no), group in receipt_groups.items():
        line = lines.get((order_id, line_no))
        if line is None or not isinstance(line.get("ordered_qty"), int):
            continue
        running = 0
        for receipt in sorted(group, key=lambda r: (int(r["received_day"]), r["receipt_id"])):
            running += int(receipt["received_qty"])
            if running > line["ordered_qty"]:
                over_receipt_ids.add(receipt["receipt_id"])

    # Cross-table checks on rows that passed field-level checks.
    for idx, row in enumerate(typed["purchase_orders"]):
        if ("purchase_orders", idx) in bad_rows:
            continue
        lines_for_order = [l for l in merged["purchase_order_lines"] if l.get("order_id") == row["order_id"]]
        expected_total = sum(
            int(l["ordered_qty"]) * int(l["unit_cost_cents"])
            for l in lines_for_order
            if isinstance(l.get("ordered_qty"), int) and isinstance(l.get("unit_cost_cents"), int)
        )
        if row["total_cents"] != expected_total:
            add("purchase_orders", idx, "total_cents", "order_total_mismatch",
                f"订单总额 {row['total_cents']} 分 ≠ 订单行合计 {expected_total} 分",
                "请让 total_cents 等于 Σ(ordered_qty × unit_cost_cents)")

    for idx, row in enumerate(typed["purchase_order_lines"]):
        if ("purchase_order_lines", idx) in bad_rows:
            continue
        order = orders.get(row["order_id"])
        if order is None:
            add("purchase_order_lines", idx, "order_id", "missing_order",
                f"订单 {row['order_id']} 不存在", "请先补采购订单主表或用已有 order_id")
        if row["sku"] not in catalogs:
            add("purchase_order_lines", idx, "sku", "unknown_sku",
                f"未知商品 {row['sku']}（商品主表没有）", "请在 catalog 增加商品或改成已登记 SKU")
        if (order is not None and isinstance(order.get("order_day"), int)
                and row["expected_day"] < int(order["order_day"])):
            add("purchase_order_lines", idx, "expected_day", "expected_before_order",
                "预计到货日早于下单日", "请检查 order_day / expected_day")

    for idx, row in enumerate(typed["receipt_batches"]):
        if ("receipt_batches", idx) in bad_rows:
            continue
        line = lines.get((row["order_id"], row["line_no"]))
        if line is None:
            add("receipt_batches", idx, "order_id", "missing_order_line",
                f"收货引用的订单行不存在: {row['order_id']}/{row['line_no']}", "请引用已存在的订单行")
        elif line.get("sku") != row["sku"]:
            add("receipt_batches", idx, "sku", "receipt_sku_mismatch",
                f"收货 SKU={row['sku']} 与订单行 SKU={line.get('sku')} 不一致", "请按订单行 SKU 收货")
        order = orders.get(row["order_id"])
        if (order is not None and isinstance(order.get("order_day"), int)
                and row["received_day"] < int(order["order_day"])):
            add("receipt_batches", idx, "received_day", "receipt_before_order",
                "实际到货日早于下单日", "请检查收到日期")
        cat = catalogs.get(row["sku"])
        if cat is not None and isinstance(cat.get("shelf_life_days"), int):
            if row["expiry_day"] - row["received_day"] + 1 > cat["shelf_life_days"]:
                add("receipt_batches", idx, "expiry_day", "expiry_exceeds_shelf_life",
                    f"保质期 {cat['shelf_life_days']} 天，但批次到期日超出到货日+保质期",
                    "请核对到货日/到期日与 catalog 保质期")
        if line is not None and isinstance(line.get("ordered_qty"), int):
            if row["receipt_id"] in over_receipt_ids:
                already = sum(
                    int(r["received_qty"]) for r in receipts.values()
                    if r.get("order_id") == row["order_id"] and r.get("line_no") == row["line_no"]
                    and isinstance(r.get("received_qty"), int)
                )
                add("receipt_batches", idx, "received_qty", "over_receipt",
                    f"订单行 {row['order_id']}/{row['line_no']} 订购 {line['ordered_qty']} 件，累计实收 {already} 件（超收）",
                    "实收不能超过订单行数量；请拆分/修正收货单")

    for idx, row in enumerate(typed["sales"]):
        if ("sales", idx) in bad_rows:
            continue
        cat = catalogs.get(row["sku"])
        if cat is None:
            add("sales", idx, "sku", "unknown_sku", f"未知商品 {row['sku']}", "请在 catalog 增加 SKU")
        elif isinstance(cat.get("unit_price_cents"), int):
            expected_revenue = row["units_sold"] * cat["unit_price_cents"]
            if row["revenue_cents"] != expected_revenue:
                add("sales", idx, "revenue_cents", "revenue_mismatch",
                    f"销售收入 {row['revenue_cents']} 分 ≠ {row['units_sold']} × {cat['unit_price_cents']} = {expected_revenue} 分",
                    "请按 catalog 公开售价复核；金额用整数分")

    # Inventory receipts/sales must be represented by a matching ledger move.
    for idx, row in enumerate(typed["receipt_batches"]):
        if ("receipt_batches", idx) in bad_rows:
            continue
        related = [m for m in moves.values() if m.get("move_type") == "receipt" and m.get("source_ref") == row["receipt_id"]]
        exact = [m for m in related if m.get("day") == row["received_day"] and m.get("sku") == row["sku"]
                 and m.get("quantity") == row["received_qty"]]
        if not related:
            add("receipt_batches", idx, "receipt_id", "missing_receipt_move",
                f"收货单 {row['receipt_id']} 没有对应 inventory_moves(receipt)", "请补一条同单号、同 SKU、同数量的入库流水")
        elif not exact:
            add("receipt_batches", idx, "receipt_id", "receipt_move_mismatch",
                "收货单与库存入库流水的日期/SKU/数量不一致", "请让 inventory_moves.source_ref=receipt_id 且字段一致")

    for idx, row in enumerate(typed["sales"]):
        if ("sales", idx) in bad_rows:
            continue
        related = [m for m in moves.values() if m.get("move_type") == "sale" and m.get("source_ref") == row["sale_id"]]
        exact = [m for m in related if m.get("day") == row["day"] and m.get("sku") == row["sku"]
                 and m.get("quantity") == -row["units_sold"]]
        if not related:
            add("sales", idx, "sale_id", "missing_sale_move",
                f"销售单 {row['sale_id']} 没有对应 inventory_moves(sale)", "请补一条同单号、相反数量的销售出库流水")
        elif not exact:
            add("sales", idx, "sale_id", "sale_move_mismatch",
                "销售单与库存出库流水的日期/SKU/数量不一致", "请让 inventory_moves.source_ref=sale_id 且 quantity=-units_sold")

    for idx, row in enumerate(typed["inventory_moves"]):
        if ("inventory_moves", idx) in bad_rows:
            continue
        if row["sku"] not in catalogs:
            add("inventory_moves", idx, "sku", "unknown_sku", f"未知商品 {row['sku']}", "请在 catalog 增加 SKU")
        mt = row["move_type"]
        ref = row.get("source_ref", "")
        source_move_count = 1
        if mt == "receipt":
            receipt = receipts.get(ref)
            if receipt is None:
                add("inventory_moves", idx, "source_ref", "orphan_receipt_move",
                    f"receipt 流水引用不存在的收货单 {ref!r}", "请让 source_ref 指向 receipt_batches.receipt_id")
            elif (receipt.get("receipt_id") not in invalid_receipt_ids
                    and _has_ints(receipt, ("line_no", "received_qty", "received_day"))
                    and not (row["day"] == receipt["received_day"] and row["sku"] == receipt["sku"]
                             and row["quantity"] == receipt["received_qty"])):
                add("inventory_moves", idx, "source_ref", "receipt_move_mismatch",
                    "入库流水与收货单的日期/SKU/数量不一致", "请核对同一条收货记录")
        elif mt == "sale":
            sale = sales.get(ref)
            if sale is None:
                add("inventory_moves", idx, "source_ref", "orphan_sale_move",
                    f"sale 流水引用不存在的销售单 {ref!r}", "请让 source_ref 指向 sales.sale_id")
            elif (sale.get("sale_id") not in invalid_sale_ids
                    and _has_ints(sale, ("day", "units_sold"))
                    and not (row["day"] == sale["day"] and row["sku"] == sale["sku"]
                             and row["quantity"] == -sale["units_sold"])):
                add("inventory_moves", idx, "source_ref", "sale_move_mismatch",
                    "销售出库流水与销售单的日期/SKU/数量不一致", "请核对同一条销售记录")
        if mt in ("receipt", "sale"):
            source_move_count = sum(
                1 for m in moves.values()
                if m.get("move_type") == mt and m.get("source_ref") == ref
            )
            if source_move_count > 1:
                other_ids = sorted(
                    m["move_id"] for m in moves.values()
                    if m.get("move_type") == mt and m.get("source_ref") == ref and m.get("move_id") != row["move_id"]
                )
                label = "收货" if mt == "receipt" else "销售"
                add("inventory_moves", idx, "source_ref", "duplicate_source_move",
                    f"{label}来源 {ref!r} 对应 {source_move_count} 条 {mt} 流水，必须一一对应；"
                    f"同一来源的其他流水: {', '.join(other_ids) or '—'}",
                    "同一来源业务单只能有一条流水；相同业务键重放请保留原 move_id；"
                    "不同合法收货单使用不同 receipt_id")

    # Daily stock equation + opening/wrap continuity across the merged ledger.
    by_sku_day: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for m in moves.values():
        if isinstance(m.get("day"), int):
            by_sku_day.setdefault((m["sku"], m["day"]), []).append(m)
    imported_move_index: dict[str, int] = {
        r["move_id"]: i for i, r in enumerate(typed["inventory_moves"]) if r.get("move_id")
    }
    for sku in sorted({k[0] for k in by_sku_day}):
        day_keys = sorted(d for (s, d) in by_sku_day if s == sku)
        previous_closing: int | None = None
        for day_pos, day in enumerate(day_keys):
            group = by_sku_day[(sku, day)]
            def qty(mt: str) -> int:
                return sum(int(m["quantity"]) for m in group if m.get("move_type") == mt and isinstance(m.get("quantity"), int))

            opening = qty("opening")
            receipt = qty("receipt")
            sold = -qty("sale")
            expired = -qty("expiry")
            terminal = -qty("terminal")
            adjustment = qty("adjustment")
            closing = opening + receipt + adjustment - sold - expired - terminal
            target_idx = next((imported_move_index[m["move_id"]] for m in group if m.get("move_id") in imported_move_index), None)
            if target_idx is None and (opening != previous_closing if previous_closing is not None else False):
                # The bad successor opening often has no imported row. Attribute the
                # conflict to the nearest preceding batch row that changed the wrap.
                for earlier_day in reversed(day_keys[:day_pos]):
                    target_idx = next(
                        (imported_move_index[m["move_id"]] for m in by_sku_day[(sku, earlier_day)]
                         if m.get("move_id") in imported_move_index),
                        None,
                    )
                    if target_idx is not None:
                        break
            if previous_closing is not None and opening != previous_closing and target_idx is not None:
                add("inventory_moves", target_idx, "opening", "opening_mismatch",
                    f"{sku} 第{day}天期初 {opening} ≠ 上日期末 {previous_closing}（合并后相邻日复查，受本批流水影响）",
                    "请用上日期末补今天的 opening，或修正出入库流水")
            if closing < 0 and target_idx is not None:
                add("inventory_moves", target_idx, "quantity", "negative_closing",
                    f"{sku} 第{day}天期末库存为负: {closing}", "请检查销售/过期/清理数量是否超过可售库存")
            previous_closing = closing

    sha = hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    # stable issue ordering for deterministic previews/tables
    order_idx = {t: i for i, t in enumerate(TABLE_ORDER)}
    issues.sort(key=lambda x: (order_idx.get(x["table"], 99), x["row_no"] or 0, x["field"], x["code"]))
    return ImportValidation(
        source_name=source_name, bundle=normalized, typed=typed, issues=issues,
        row_totals=row_totals, bad_rows=bad_rows, identical_rows=identical_rows, sha256=sha,
    )


def _insert_sql(table: str, with_import_id: bool) -> str:
    cols = list(TABLE_COLUMNS[table])
    if with_import_id:
        cols.append("import_id")
    placeholders = ", ".join("?" for _ in cols)
    return f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})"


def commit_import(
    conn: sqlite3.Connection,
    validation: ImportValidation,
    *,
    source_name: str | None = None,
    source_kind: str = "import",
    note: str | None = None,
) -> dict[str, Any]:
    """Atomically write a fully valid preview. No partial batch is ever booked."""
    if not validation.can_commit:
        raise ValueError("cannot commit an import with validation errors")
    source = source_name or validation.source_name
    with conn:
        cur = conn.execute(
            "INSERT INTO import_batches "
            "(source_name, source_kind, status, source_sha256, total_rows, inserted_rows, skipped_existing, error_rows, note, created_at) "
            "VALUES (?, ?, 'committed', ?, ?, 0, 0, 0, ?, ?)",
            (source, source_kind, validation.sha256, validation.total_rows, note, now_iso()),
        )
        import_id = int(cur.lastrowid)
        inserted = 0
        skipped = 0
        for table in TABLE_ORDER:
            with_import = "import_id" in TABLE_COLUMNS[table] or table in (
                "catalog", "purchase_orders", "receipt_batches", "sales", "inventory_moves"
            )
            sql = _insert_sql(table, with_import)
            for idx, row in enumerate(validation.typed[table]):
                if (table, idx) in validation.identical_rows:
                    skipped += 1
                    continue
                values = [row[c] for c in TABLE_COLUMNS[table]]
                if with_import:
                    values.append(import_id)
                conn.execute(sql, values)
                inserted += 1
        status = "committed" if inserted else "noop"
        conn.execute(
            "UPDATE import_batches SET status=?, inserted_rows=?, skipped_existing=? WHERE id=?",
            (status, inserted, skipped, import_id),
        )
    return {
        "import_id": import_id, "status": status, "total_rows": validation.total_rows,
        "inserted_rows": inserted, "skipped_existing": skipped, "error_rows": 0,
    }


def record_import_issues(
    conn: sqlite3.Connection,
    validation: ImportValidation,
    *,
    source_name: str | None = None,
    source_kind: str = "validation_audit",
) -> dict[str, Any]:
    """Persist invalid-preview findings for the exception center; never book rows."""
    source = source_name or validation.source_name
    inserted = 0
    skipped = 0
    with conn:
        cur = conn.execute(
            "INSERT INTO import_batches "
            "(source_name, source_kind, status, source_sha256, total_rows, inserted_rows, skipped_existing, error_rows, note, created_at) "
            "VALUES (?, ?, 'rejected', ?, ?, 0, 0, ?, ?, ?)",
            (source, source_kind, validation.sha256, validation.total_rows, validation.error_rows,
             "仅校验留痕；业务表未写入任何错误批次行", now_iso()),
        )
        batch_id = int(cur.lastrowid)
        for issue in validation.issues:
            exists = conn.execute(
                "SELECT 1 FROM import_issues WHERE source_name=? AND table_name=? AND COALESCE(row_no,-1)=COALESCE(?, -1) "
                "AND field=? AND code=? AND status='待修正' LIMIT 1",
                (source, issue["table"], issue["row_no"], issue["field"], issue["code"]),
            ).fetchone()
            if exists:
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO import_issues "
                "(source_name, table_name, row_no, business_key, field, code, message, suggestion, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '待修正', ?)",
                (source, issue["table"], issue["row_no"], issue["business_key"], issue["field"],
                 issue["code"], issue["message"], issue["suggestion"], now_iso()),
            )
            inserted += 1
        if inserted == 0:
            conn.execute("UPDATE import_batches SET status='noop' WHERE id=?", (batch_id,))
    return {"import_id": batch_id, "issues_inserted": inserted, "issues_skipped": skipped}
