"""Targeted regressions for the three V2.2 review findings."""

from __future__ import annotations

import copy
import json
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from supply.analytics import imported_daily_check
from supply.db import connect, init_schema, table_counts
from supply.importer import commit_import, validate_import
from supply.sample_data import valid_bundle
from supply.xlsx import _workbook_sheets


def _committed_db():
    conn = connect(":memory:")
    init_schema(conn)
    v = validate_import(conn, valid_bundle(), "valid")
    assert v.can_commit
    commit_import(conn, v)
    return conn


def _source_move(bundle, source_ref: str, move_type: str = "receipt"):
    return next(
        row for row in bundle["inventory_moves"]
        if row["move_type"] == move_type and row["source_ref"] == source_ref
    )


def test_replaying_one_receipt_with_a_new_move_id_is_rejected_even_across_batches():
    conn = _committed_db()
    before = table_counts(conn)
    bundle = copy.deepcopy(valid_bundle())
    original = _source_move(bundle, "RCT-1001-C")
    duplicate = copy.deepcopy(original)
    duplicate["move_id"] = "NEW"
    duplicate["note"] = "same receipt, new move_id"
    bundle["inventory_moves"] = [duplicate]

    v = validate_import(conn, bundle, "duplicate receipt source")
    assert not v.can_commit
    assert any(
        i["table"] == "inventory_moves" and i["row_no"] == 2 and i["field"] == "source_ref"
        and i["code"] == "duplicate_source_move" and "RCT-1001-C" in i["message"]
        for i in v.issues
    )
    with pytest.raises(ValueError):
        commit_import(conn, v)
    assert table_counts(conn) == before

    # Sales must obey the same one-to-one source rule.
    bundle_sale = copy.deepcopy(valid_bundle())
    original_sale = _source_move(bundle_sale, "S-D1-ONIGIRI", "sale")
    duplicate_sale = copy.deepcopy(original_sale)
    duplicate_sale["move_id"] = "NEW-SALE"
    bundle_sale["inventory_moves"] = [duplicate_sale]
    sale_v = validate_import(conn, bundle_sale, "duplicate sale source")
    assert not sale_v.can_commit
    assert any(i["code"] == "duplicate_source_move" and i["table"] == "inventory_moves" for i in sale_v.issues)
    assert table_counts(conn) == before

    # A plain identical replay is still skipped by business key.
    replay = validate_import(conn, valid_bundle(), "replay")
    assert replay.can_commit and len(replay.identical_rows) == 45
    result = commit_import(conn, replay)
    assert (result["inserted_rows"], result["skipped_existing"], result["status"]) == (0, 45, "noop")


def test_duplicate_source_within_one_batch_is_rejected():
    conn = connect(":memory:")
    init_schema(conn)
    bundle = copy.deepcopy(valid_bundle())
    original = _source_move(bundle, "RCT-1001-C")
    duplicate = copy.deepcopy(original)
    duplicate["move_id"] = "NEW-IN-BATCH"
    bundle["inventory_moves"].append(duplicate)
    v = validate_import(conn, bundle, "duplicate in same batch")
    assert not v.can_commit
    assert len([i for i in v.issues if i["code"] == "duplicate_source_move"]) == 2
    assert table_counts(conn)["inventory_moves"] == 0


def test_a_different_legitimate_receipt_can_still_be_added_in_a_second_batch():
    conn = _committed_db()
    bundle = copy.deepcopy(valid_bundle())
    bundle["receipt_batches"].append({
        "receipt_id": "RCT-1002-A", "order_id": "PO-1003", "line_no": 1, "sku": "water",
        "received_qty": 5, "received_day": 4, "expiry_day": 33, "note": "合法分批收货",
    })
    bundle["inventory_moves"].append({
        "move_id": "MV-RCT-1002-A", "day": 4, "sku": "water", "move_type": "receipt",
        "quantity": 5, "source_ref": "RCT-1002-A", "note": "合法分批收货",
    })
    v = validate_import(conn, bundle, "legitimate second receipt")
    assert v.can_commit and v.error_rows == 0
    result = commit_import(conn, v)
    assert result["inserted_rows"] == 2 and result["skipped_existing"] == 45
    days = {(r["day"], r["sku"]): r for r in imported_daily_check(conn)}
    assert days[(4, "water")]["receipt_qty"] == 5 and days[(4, "water")]["closing_qty"] == 5


def test_adjustment_opening_conflict_is_attributed_to_the_new_batch_row_and_blocks_write():
    conn = _committed_db()
    before = table_counts(conn)
    bundle = copy.deepcopy(valid_bundle())
    original = _source_move(bundle, "RCT-1001-C")
    adjustment = copy.deepcopy(original)
    adjustment.update({
        "move_id": "NEW", "day": 2, "move_type": "adjustment", "quantity": 1,
        "source_ref": "", "note": "D2 adjustment",
    })
    bundle["inventory_moves"] = [adjustment]
    v = validate_import(conn, bundle, "D2 adjustment")
    assert not v.can_commit
    assert len(v.issues) == 1, v.issues
    issue = v.issues[0]
    assert (issue["table"], issue["row_no"], issue["field"], issue["code"]) == (
        "inventory_moves", 2, "opening", "opening_mismatch"
    )
    assert "第3天期初 0" in issue["message"] and "上日期末 1" in issue["message"]
    with pytest.raises(ValueError):
        commit_import(conn, v)
    assert table_counts(conn) == before
    days = {(r["day"], r["sku"]): r for r in imported_daily_check(conn) if r["sku"] == "onigiri"}
    assert days[(2, "onigiri")]["closing_qty"] == 0
    assert days[(3, "onigiri")]["opening_qty"] == 0


@pytest.mark.parametrize(
    ("table", "field"),
    [
        ("purchase_orders", "order_day"),
        ("receipt_batches", "line_no"),
        ("receipt_batches", "received_qty"),
        ("receipt_batches", "received_day"),
        ("sales", "units_sold"),
    ],
)
def test_invalid_integer_values_are_reported_not_raised(table, field):
    conn = connect(":memory:")
    init_schema(conn)
    bundle = copy.deepcopy(valid_bundle())
    bundle[table][0][field] = "abc"
    before = table_counts(conn)
    v = validate_import(conn, bundle, f"bad {field}")
    assert not v.can_commit
    assert len(v.issues) == 1, v.issues
    issue = v.issues[0]
    assert issue["table"] == table and issue["row_no"] == 2 and issue["field"] == field
    assert issue["code"] == "invalid_integer"
    assert "abc" in issue["message"] and "不是整数" in issue["message"]
    assert issue["suggestion"]
    with pytest.raises(ValueError):
        commit_import(conn, v)
    assert table_counts(conn) == before


def _formula_cells(path, sheet_name: str) -> dict[str, str]:
    with zipfile.ZipFile(path) as zf:
        target = next(path_ for name, path_ in _workbook_sheets(zf) if name == sheet_name)
        root = ET.fromstring(zf.read(target))
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    out = {}
    for cell in root.findall(".//m:c", ns):
        f = cell.find("m:f", ns)
        if f is not None:
            out[cell.attrib["r"]] = f.text or ""
    return out


def _split_args(expr: str) -> list[str]:
    parts: list[str] = []
    cur = ""
    quoted = False
    for ch in expr:
        if ch == '"':
            quoted = not quoted
            cur += ch
        elif ch == "," and not quoted:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    parts.append(cur.strip())
    return parts


def _sumifs_formula_result(formula: str, rows: list[dict[str, object]]) -> int:
    """Evaluate only the simple SUMIFS(...) + SUMIFS(...) audit formula grammar."""
    total = 0
    for term in formula.lstrip("=").split("+"):
        match = re.fullmatch(r"SUMIFS\((.*)\)", term.strip())
        if match is None:
            raise AssertionError(f"unsupported audit formula term: {term!r}")
        args = _split_args(match.group(1))
        sum_col = re.search(r"'库存流水'!\$([A-Z]+):\$[A-Z]+", args[0]).group(1)
        criteria: list[tuple[str, object]] = []
        for pos in range(1, len(args), 2):
            col = re.search(r"'库存流水'!\$([A-Z]+):\$[A-Z]+", args[pos]).group(1)
            raw = args[pos + 1]
            criteria.append((col, json.loads(raw) if raw.startswith('"') else float(raw)))
        for row in rows:
            if all(row.get(col) == wanted for col, wanted in criteria):
                total += int(row[sum_col])
    return total


def test_review_workbook_formulas_recalculate_nonzero_opening_and_adjustment():
    workbook = Path(__file__).resolve().parent.parent / "docs" / "v2_supply_review.xlsx"
    formulas = _formula_cells(workbook, "复核样例")
    b7, b8 = formulas["B7"], formulas["B8"]
    assert ")SUMIFS" not in b7.replace(" ", "")
    assert b7.count("SUMIFS(") == 6 and b8.count("SUMIFS(") == 5
    assert "adjustment" in b7 and "adjustment" in b8
    assert "SUMIFS" in b8 and "opening" not in b8
    rows = [
        {"B": 2, "C": "onigiri", "D": "opening", "E": 3},
        {"B": 2, "C": "onigiri", "D": "receipt", "E": 15},
        {"B": 2, "C": "onigiri", "D": "sale", "E": -12},
        {"B": 2, "C": "onigiri", "D": "expiry", "E": -3},
        {"B": 2, "C": "onigiri", "D": "terminal", "E": -1},
        {"B": 2, "C": "onigiri", "D": "adjustment", "E": 2},
        {"B": 2, "C": "bread", "D": "adjustment", "E": 99},
        {"B": 3, "C": "onigiri", "D": "adjustment", "E": 99},
    ]
    # 3 + 15 - 12 - 3 - 1 + 2 = 4; net change (without opening) = 1.
    assert _sumifs_formula_result(b7, rows) == 4
    assert _sumifs_formula_result(b8, rows) == 1
