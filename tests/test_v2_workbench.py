"""Compact offline end-to-end checks for the V2.0-V2.2 supply workbench."""

from __future__ import annotations

import copy
import ast
import json
import zipfile
from pathlib import Path

import pytest

from economy.scenarios import build_scenario
from economy.runner import run_episode
from supply.analytics import (
    SimFilter,
    imported_daily_check,
    imported_handcalc,
    imported_product_metrics,
    imported_purchase_status,
    sim_daily,
    sim_overview_metrics,
    sim_strategy_overview,
)
from supply.assistant import answer_question
from supply.artifacts import build_review_workbook
from supply.db import connect, init_schema, table_counts
from supply.demo import seed_demo_database
from supply.exceptions import latest_sandbox_id, list_exceptions
from supply.experiments import (
    DAYS, RUN_LABEL, SEEDS, STRATEGY_CODES, SCENARIOS, run_v2_development,
    strategy_summary_rows, write_v2_exports,
)
from supply.importer import (
    commit_import,
    load_xlsx_bundle,
    validate_import,
)
from supply.sample_data import invalid_bundle, valid_bundle
from supply.sandbox import (
    OverReceiptError,
    SandboxError,
    add_sandbox_receipt,
    advance_sandbox_day,
    cash_balance,
    confirm_sandbox_order,
    get_receipts,
    get_sandbox,
    get_suggestion,
    inventory_summary,
    order_line_status,
)
from supply.strategies import SESPolicyStrategy
from supply.xlsx import read_xlsx

ROOT = Path(__file__).resolve().parent.parent


def test_supply_core_never_imports_streamlit_or_network_clients():
    for path in sorted((ROOT / "supply").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split(".")[0])
        assert "streamlit" not in modules, path.name
        assert not (modules & {"requests", "openai", "httpx"}), path.name


@pytest.fixture
def seeded():
    conn = connect(":memory:")
    init_schema(conn)
    seed_demo_database(conn)
    try:
        yield conn
    finally:
        conn.close()


def test_import_preview_is_row_level_atomic_and_uses_business_key_idempotency():
    conn = connect(":memory:")
    init_schema(conn)
    valid = valid_bundle()
    good = validate_import(conn, valid, "valid")
    assert good.can_commit and good.total_rows == 45 and good.error_rows == 0
    bad = validate_import(conn, invalid_bundle(), "invalid")
    assert not bad.can_commit and bad.error_rows > 0
    codes = {i["code"] for i in bad.issues}
    assert {
        "missing_required", "unknown_sku", "duplicate_business_key", "invalid_date",
        "over_receipt", "revenue_mismatch", "sale_move_mismatch", "opening_mismatch",
    } <= codes
    assert all(i["field"] and i["message"] and i["suggestion"] for i in bad.issues)
    assert table_counts(conn)["sales"] == 0  # invalid preview never writes
    with pytest.raises(ValueError):
        commit_import(conn, bad)
    first = commit_import(conn, good, source_name="valid")
    assert first["inserted_rows"] == 45 and first["status"] == "committed"
    again = validate_import(conn, valid, "valid again")
    assert again.can_commit and len(again.identical_rows) == 45
    second = commit_import(conn, again, source_name="valid again")
    assert (second["inserted_rows"], second["skipped_existing"], second["status"]) == (0, 45, "noop")
    assert table_counts(conn)["sales"] == 9  # business-key dedupe, not filename dedupe

    changed = copy.deepcopy(valid)
    changed["purchase_orders"][0]["supplier"] = "另一个供应商"
    conflict = validate_import(conn, changed, "changed business value")
    assert not conflict.can_commit
    assert any(i["code"] == "existing_conflict" for i in conflict.issues)
    amount = copy.deepcopy(valid)
    amount["purchase_orders"].append({
        "order_id": "PO-AMT-BAD", "supplier": "样例供应商", "order_day": 1,
        "total_cents": 999, "note": "总额与行合计不符",
    })
    amount["purchase_order_lines"].append({
        "order_id": "PO-AMT-BAD", "line_no": 1, "sku": "onigiri", "ordered_qty": 2,
        "unit_cost_cents": 300, "expected_day": 2,
    })
    amount_check = validate_import(conn, amount, "order amount mismatch")
    assert any(i["code"] == "order_total_mismatch" for i in amount_check.issues)

    # The valid XLSX is a real multi-sheet OOXML workbook, not renamed CSV.
    xlsx = ROOT / "templates" / "v2" / "excel" / "supply_valid.xlsx"
    assert zipfile.is_zipfile(xlsx)
    xlsx_bundle = load_xlsx_bundle(xlsx.read_bytes())
    assert {t: len(v) for t, v in xlsx_bundle.items()} == {t: len(v) for t, v in valid.items()}
    xlsx_again = validate_import(conn, xlsx_bundle, "xlsx valid again")
    assert xlsx_again.can_commit and len(xlsx_again.identical_rows) == 45
    checks = imported_daily_check(conn)
    assert checks and all((r["reconciles_next"] in (0, 1, None)) and r["nonnegative"] == 1 for r in checks)
    assert not [r for r in checks if r["reconciles_next"] == 0]
    hand = imported_handcalc(conn)
    assert (hand["opening_qty"], hand["receipt_qty"], hand["sold_qty"], hand["expired_qty"],
            hand["terminal_qty"], hand["closing_qty"]) == (0, 15, 12, 3, 0, 0)
    assert imported_product_metrics(conn)[0]["units_sold"] == 28
    pur = imported_purchase_status(conn)
    assert any(r["order_id"] == "PO-1002" and r["status"] == "逾期未交" for r in pur["rows"])
    conn.close()


def test_v2_policies_are_paired_and_share_the_declared_forecast_contract(seeded, tmp_path):
    bundles = run_v2_development()
    assert len(bundles) == len(SCENARIOS) * len(SEEDS) * len(STRATEGY_CODES) == 36
    assert {b.strategy_code for b in bundles} == set(STRATEGY_CODES)
    by_key = {(b.scenario, b.seed): b for b in bundles}
    # Same exogenous demand for every policy at a scenario/seed; policies only see their own history.
    for scenario, seed in ((s, sd) for s in SCENARIOS for sd in SEEDS):
        group = [b for b in bundles if b.scenario == scenario and b.seed == seed]
        assert len(group) == 6
        demand_sets = {
            tuple((r["day"], r["sku"], r["demand"]) for r in sorted(b.sim_daily, key=lambda x: (x["day"], x["sku"])))
            for b in group
        }
        assert len(demand_sets) == 1
    for b in bundles:
        methods = {p["forecast_method"] for p in b.plans if p["forecast_method"]}
        if b.strategy_code in ("fixed", "C_mock"):
            assert all(p["forecast_units"] is None for p in b.plans)
            assert b.forecast_samples == 0
        else:
            assert methods and all("SES" in m for m in methods) or b.strategy_code in ("A", "B")
            assert b.forecast_samples > 0
        if b.strategy_code in ("ses", "ses_ss"):
            assert all((p["safety_stock"] or 0) >= 0 for p in b.plans)
        if b.strategy_code == "ses":
            assert all((p["safety_stock"] or 0) == 0 for p in b.plans)
        if b.strategy_code == "C_mock":
            assert (b.prompt_version, b.model_id, b.is_real_model) == ("c-v2", "mock-valid", False)
            assert b.episode.agent.fallback_days == 0
    # Same SES forecast arithmetic at day 1 (same cold-start snapshot) for buffered/unbuffered.
    ses = next(b for b in bundles if b.scenario == "steady" and b.seed == 301 and b.strategy_code == "ses")
    ss = next(b for b in bundles if b.scenario == "steady" and b.seed == 301 and b.strategy_code == "ses_ss")
    assert {p["sku"]: p["forecast_units"] for p in ses.plans if p["day"] == 1} == {
        p["sku"]: p["forecast_units"] for p in ss.plans if p["day"] == 1
    }
    # C Mock copies the reference order in the existing c-v2 Mock -> equals B.
    for key in ((s, sd) for s in SCENARIOS for sd in SEEDS):
        b = next(x for x in bundles if (x.scenario, x.seed) == key and x.strategy_code == "B")
        c = next(x for x in bundles if (x.scenario, x.seed) == key and x.strategy_code == "C_mock")
        assert b.episode.summary.net_profit_cents == c.episode.summary.net_profit_cents
    summary = strategy_summary_rows(bundles)
    assert len(summary) == 6 and sum(r["episodes"] for r in summary) == 36
    assert {r["strategy_code"]: r["forecast_method"] for r in summary}["fixed"].startswith("不适用")
    out = write_v2_exports(bundles, tmp_path / "v2_export")
    assert Path(out["strategy_summary"]).read_text(encoding="utf-8").count("\n") == 7


def test_new_policies_do_not_look_at_future_demand():
    from tests.helpers import mutate_future
    world = build_scenario("retraction_overlap", 301, 30)
    alt = mutate_future(world, 16)
    for factory in (
        lambda: SESPolicyStrategy(use_safety_stock=False),
        lambda: SESPolicyStrategy(use_safety_stock=True),
    ):
        base = run_episode(world, factory())
        changed = run_episode(alt, factory())
        for d1, d2 in zip(base.decisions, changed.decisions):
            if d1.day <= 16:
                assert d1.snapshot == d2.snapshot
                assert d1.proposal == d2.proposal
        assert base.decisions[16].proposal != changed.decisions[16].proposal or base.decisions[16].snapshot != changed.decisions[16].snapshot


def test_sandbox_20_15_duplicate_5_keeps_on_time_history_false_and_never_double_books(seeded):
    conn = seeded
    sid = latest_sandbox_id(conn)
    assert sid and get_suggestion(conn, sid)["suggested_qty"] == 20
    sim_before = [tuple(r) for r in conn.execute(
        "SELECT episode_id, net_profit_cents, unmet_units, forecast_mae FROM sim_episodes ORDER BY episode_id"
    ).fetchall()]
    snapshot_before = conn.execute("SELECT COUNT(*) FROM sim_snapshots").fetchone()[0]
    opening_cash = cash_balance(conn, sid)
    first = confirm_sandbox_order(conn, sid, 20, "演示：按固定量确认")
    assert first["created"] and cash_balance(conn, sid) == opening_cash - 20 * 300
    repeat = confirm_sandbox_order(conn, sid, 20, "演示：按固定量确认")
    assert not repeat["created"] and cash_balance(conn, sid) == opening_cash - 20 * 300
    with pytest.raises(SandboxError):
        confirm_sandbox_order(conn, sid, 19, "改单")
    advance_sandbox_day(conn, sid)  # D2, due day
    assert order_line_status(conn, sid)["lines"][0]["status"] == "到期日未齐"
    r1 = add_sandbox_receipt(conn, sid, 15, receipt_id="GR-DEMO-1", note="到期日只收15")
    assert r1["created"] and r1["remaining_after"] == 5
    moves_before = conn.execute("SELECT COUNT(*) FROM sandbox_inventory_moves").fetchone()[0]
    dup = add_sandbox_receipt(conn, sid, 15, receipt_id="GR-DEMO-1", note="到期日只收15")
    assert not dup["created"]
    assert conn.execute("SELECT COUNT(*) FROM sandbox_inventory_moves").fetchone()[0] == moves_before
    assert sum(r["units"] for r in inventory_summary(conn, sid) if r["sku"] == "onigiri") == 20 + 15
    advance_sandbox_day(conn, sid)  # D3: the remaining 5 is now overdue
    st = order_line_status(conn, sid)
    assert st["summary"]["due_lines"] == 1 and st["summary"]["on_time_lines"] == 0
    assert st["lines"][0]["open_qty"] == 5 and st["lines"][0]["overdue_open"] is True
    receipts_before = len(get_receipts(conn, sid))
    with pytest.raises(OverReceiptError):
        add_sandbox_receipt(conn, sid, 6, receipt_id="GR-OVER")
    assert len(get_receipts(conn, sid)) == receipts_before
    r2 = add_sandbox_receipt(conn, sid, 5, receipt_id="GR-DEMO-2", note="次日补齐5")
    assert r2["remaining_after"] == 0
    final = order_line_status(conn, sid)
    assert final["summary"]["due_lines"] == 1 and final["summary"]["on_time_lines"] == 0
    assert final["summary"]["late_complete_lines"] == 1 and final["summary"]["on_time_rate"] == 0.0
    assert final["lines"][0]["status"].startswith("逾期补齐")
    assert sum(r["units"] for r in inventory_summary(conn, sid) if r["sku"] == "onigiri") == 20 + 20
    kinds = {e["kind"] for e in list_exceptions(conn, sid)}
    assert {"缺货风险", "即将过期", "到期未收齐", "导入差异"} <= kinds
    assert all(e["trigger"] and e["action"] and e["result"] for e in list_exceptions(conn, sid))
    assert [tuple(r) for r in conn.execute(
        "SELECT episode_id, net_profit_cents, unmet_units, forecast_mae FROM sim_episodes ORDER BY episode_id"
    ).fetchall()] == sim_before
    assert conn.execute("SELECT COUNT(*) FROM sim_snapshots").fetchone()[0] == snapshot_before


def test_assistant_follows_filters_receipts_and_never_writes(seeded):
    conn = seeded
    flt = SimFilter(RUN_LABEL, "steady", 301, "ses_ss", None, 1, 30)
    before = table_counts(conn)
    a = answer_question(conn, "最近7天缺货有什么变化？", flt)
    assert a["intent"] == "shortage_change" and a["mode"] == "offline_rule_router"
    assert a["comparison_period"]["current"]["to"] == 30 and a["sources"] and a["limits"]
    b = answer_question(conn, "最近7天缺货有什么变化？", SimFilter(RUN_LABEL, "steady", 301, "B", "onigiri", 1, 20))
    assert (a["key_numbers"], a["comparison_period"]) != (b["key_numbers"], b["comparison_period"])
    weekly = answer_question(conn, "生成本周库存周报", flt)
    assert "库存周报" in weekly["report_markdown"] and "离线规则路由" in weekly["report_markdown"]
    assert "不能把销量直接当未受约束需求" in weekly["report_markdown"]
    for q in ("SELECT * FROM catalog; DROP TABLE catalog", "今天为什么缺货？", "帮我创建一个采购单"):
        u = answer_question(conn, q, flt)
        assert u["mode"] == "offline_rule_router"
    assert table_counts(conn) == before  # answers are read-only (no insert/update/delete)
    assert conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0] == 3

    sid = latest_sandbox_id(conn)
    assert "尚未确认" in " ".join(answer_question(conn, "追查逾期订单", flt, sandbox_id=sid)["observations"])
    confirm_sandbox_order(conn, sid, 20, "演示")
    advance_sandbox_day(conn, sid)
    add_sandbox_receipt(conn, sid, 15, receipt_id="GR-ASST-1")
    after = answer_question(conn, "追查逾期订单", flt, sandbox_id=sid)
    assert after["key_numbers"][0]["value"] == 1 and "到期日未齐" in " ".join(after["observations"])
    advance_sandbox_day(conn, sid)
    add_sandbox_receipt(conn, sid, 5, receipt_id="GR-ASST-2")
    final = answer_question(conn, "追查逾期订单", flt, sandbox_id=sid)
    assert any("逾期补齐" in x for x in final["observations"])
    assert "按期率" in json.dumps(final["key_numbers"], ensure_ascii=False) or final["key_numbers"][2]["value"] == "0.00%"


def test_review_workbook_and_apptest_walk_the_complete_demo_path(tmp_path, monkeypatch):
    # Workbook contract: real xlsx with an auditable SUMIFS sheet.
    bundles = run_v2_development()
    wb_path = tmp_path / "review.xlsx"
    build_review_workbook(wb_path, bundles)
    assert zipfile.is_zipfile(wb_path)
    with zipfile.ZipFile(wb_path) as zf:
        assert any(b"SUMIFS" in zf.read(n) for n in zf.namelist() if n.endswith(".xml"))
    sheets = read_xlsx(wb_path)
    assert {"策略汇总", "复核样例", "日库存核对", "库存流水", "指标字典"} <= set(sheets)
    assert any(r[:3] == ["饭团 D2 入库", 15, 15] for r in sheets["复核样例"])

    from streamlit.testing.v1 import AppTest

    db_path = tmp_path / "workbench.sqlite3"
    monkeypatch.setenv("SUPPLY_DB_PATH", str(db_path))
    at = AppTest.from_file(str(ROOT / "supply_app.py"), default_timeout=180).run()
    assert not at.exception, [e.value for e in at.exception]
    assert next(s for s in at.selectbox if s.label == "情景").value == "steady"
    next(r for r in at.radio if r.label == "页面").set_value("采购与收货").run()
    assert not at.exception, [e.value for e in at.exception]
    next(b for b in at.button if b.label == "确认并生成模拟采购单").click().run()
    assert next(m for m in at.metric if m.label == "可用现金").value == "¥795.00"
    next(b for b in at.button if b.label.startswith("推进业务日")).click().run()
    next(n for n in at.number_input if n.label == "本次实收（件）").set_value(15).run()
    next(b for b in at.button if b.label == "登记本批收货").click().run()
    assert next(m for m in at.metric if m.label == "已收数量").value == "15"
    next(b for b in at.button if b.label.startswith("重复提交上一张")).click().run()
    assert next(m for m in at.metric if m.label == "已收数量").value == "15"
    next(b for b in at.button if b.label.startswith("推进业务日")).click().run()
    next(n for n in at.number_input if n.label == "本次实收（件）").set_value(5).run()
    next(b for b in at.button if b.label == "登记本批收货").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert next(m for m in at.metric if m.label == "已收数量").value == "20"
    capsule = "\n".join(c.value for c in at.caption)
    assert "已到期 1 行" in capsule and "按期 0" in capsule and "逾期补齐 1" in capsule
    for page in ("经营概览", "补货决策", "分析助手", "数据导入与检查"):
        next(r for r in at.radio if r.label == "页面").set_value(page).run()
        assert not at.exception, (page, [e.value for e in at.exception])
