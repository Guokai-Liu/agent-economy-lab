"""Small audit-friendly CSV/XLSX artifacts built from the same SQL results."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Sequence

from supply.analytics import imported_daily_check, imported_product_metrics
from supply.db import connect, init_schema
from supply.experiments import (
    EpisodeBundle, episode_summary_rows, forecast_detail_rows, sku_summary_rows,
    strategy_summary_rows,
)
from supply.importer import commit_import, validate_import
from supply.sample_data import valid_bundle
from supply.xlsx import XlsxFormula, write_xlsx


def _sheet(rows: Sequence[dict[str, Any]], columns: Sequence[str]) -> list[list[Any]]:
    return [list(columns)] + [[r.get(c, "") for c in columns] for r in rows]


def _imported_sql_views() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    conn = connect(":memory:")
    try:
        init_schema(conn)
        v = validate_import(conn, valid_bundle(), "artifact-valid")
        if not v.can_commit:  # pragma: no cover - static sample is tested separately
            raise RuntimeError("valid sample failed validation while building audit workbook")
        commit_import(conn, v)
        return imported_daily_check(conn), imported_product_metrics(conn)
    finally:
        conn.close()


def build_review_workbook(path: str | Path, bundles: Sequence[EpisodeBundle]) -> Path:
    """Write a real .xlsx for business review (SUMIFS sample + metric dictionary)."""
    checks, imported_metrics = _imported_sql_views()
    ep_rows = episode_summary_rows(bundles)
    sku_rows = sku_summary_rows(bundles)
    strat_rows = strategy_summary_rows(bundles)
    fc_rows = forecast_detail_rows(bundles)
    moves = valid_bundle()["inventory_moves"]
    check_key = next(r for r in checks if r["sku"] == "onigiri" and int(r["day"]) == 2)
    moves_header = ["move_id", "day", "sku", "move_type", "quantity", "source_ref", "note"]
    inv_sheet = _sheet(moves, moves_header)
    inv_sheet[0] = ["move_id", "day", "sku", "move_type", "quantity", "source_ref", "note"]
    # Excel is 1-based per sheet. Columns: A move_id, B day, C sku, D move_type, E quantity.
    def sumifs(move_type: str) -> str:
        return (
            "SUMIFS('库存流水'!$E:$E,'库存流水'!$B:$B,2,'库存流水'!$C:$C,\"onigiri\","
            f"'库存流水'!$D:$D,\"{move_type}\")"
        )
    signed_types = ("opening", "receipt", "sale", "expiry", "terminal", "adjustment")
    closing_formula = "=" + "+".join(sumifs(m) for m in signed_types)
    net_change_formula = "=" + "+".join(sumifs(m) for m in signed_types[1:])
    formula_rows: list[list[Any]] = [
        ["复核项", "Excel SUMIFS 公式", "期望值（独立 SQL/界面）", "说明"],
        ["饭团 D2 期初", f"={sumifs('opening')}", check_key["opening_qty"], "opening 流水绝对值"],
        ["饭团 D2 入库", f"={sumifs('receipt')}", check_key["receipt_qty"], "与 receipt_batches 的 RCT-1001-A=15 一致"],
        ["饭团 D2 销售出库（正数）", f"=-{sumifs('sale')}", check_key["sold_qty"], "sale 流水为负数"],
        ["饭团 D2 到期报废（正数）", f"=-{sumifs('expiry')}", check_key["expired_qty"], "expiry 与末日 terminal 分列"],
        ["饭团 D2 末日清理（正数）", f"=-{sumifs('terminal')}", check_key["terminal_qty"], "本例为 0；不可混入报废"],
        [
            "饭团 D2 期末", closing_formula,
            check_key["closing_qty"], "带符号的流水合计：期初+入库+销售(−)+过期(−)+末日清理(−)+调整",
        ],
        ["饭团 D2 全天净变动", net_change_formula,
         check_key["closing_qty"] - check_key["opening_qty"], "带符号流水合计但剔除期初；应等于期末−期初"],
    ]
    # Give the formulas a cached value so non-Excel readers also see the expected number.
    for r_i in range(1, len(formula_rows)):
        expected = formula_rows[r_i][2]
        ftext = str(formula_rows[r_i][1]).lstrip("=")
        formula_rows[r_i][1] = XlsxFormula(ftext, expected)
    formula_rows += [
        [],
        ["复核方法", "在 Excel 打开本工作簿 → 复核样例；修改/重算公式后，C 列期望值应与公式结果一致。C 列同时来自 SQL 的 daily_inventory_check.sql。"],
        ["手工算式", "饭团第2天：0 + 15 − 12 − 3 − 0 = 0（期初 + 入库 − 销售 − 过期 − 末日清理 = 期末）。"],
        ["边界", "最后一天未过期库存用 terminal 清理，不进入 expired/报废率；表内没有将 terminal 与 expiry 合并。"],
    ]
    sheets: dict[str, list[list[Any]]] = {
        "说明": [
            ["V2.2 供应链工作台 · 合成数据复核工作簿"],
            ["全部数据为确定性合成样例，不是企业真实账本。"],
            ["本工作簿由 supply.artifacts 生成；CSV 同级文件来自同一批 bundles。"],
            ["sheet 索引：策略汇总 / 逐局结果 / 分SKU结果 / 预测误差明细 / 库存流水 / 日库存核对 / 商品指标汇总 / 复核样例 / 指标字典。"],
        ],
        "策略汇总": _sheet(strat_rows, list(strat_rows[0].keys())),
        "逐局结果": _sheet(ep_rows, list(ep_rows[0].keys())),
        "分SKU结果": _sheet(sku_rows, list(sku_rows[0].keys())),
        "预测误差明细": _sheet(fc_rows, list(fc_rows[0].keys())),
        "库存流水": inv_sheet,
        "日库存核对": _sheet(checks, list(checks[0].keys())),
        "商品指标汇总": _sheet(imported_metrics, list(imported_metrics[0].keys())),
        "复核样例": formula_rows,
    }
    dict_rows = [
        ["指标", "定义/口径", "分母或样本", "零分母/缺失"],
        ["缺货率", "合计未满足量 / 合计需求量（先按日汇总）", "所选 episode×日期×SKU 的需求合计", "分母 0 → 不可计算"],
        ["报废率", "合计过期量 / 合计到货量（expired / received）", "所选 episode 的到货合计", "分母 0 → 不可计算"],
        ["毛利", "Σ已售量×(公开售价−公开进价)", "已售量", "无销量显示 0"],
        ["仿真净收益", "期末现金 − 初始现金；仅完整局；不能按日期/SKU 汇总", "整局", "筛选子期不显示净收益"],
        ["库存周转天数", "平均(日初到货后 available×单位成本) / 平均日销售成本", "所选日期×SKU 的观测日样本；仅仿真有 available", "无销售成本 → 不可计算"],
        ["预测误差 MAE", "平均|预测−事后真实需求|；目标日=预测生成日+1", "forecast 非空的策略×日×SKU", "固定量/C 无显式预测 → 不适用"],
        ["预测误差 WAPE", "Σ|预测−事后真实需求| / Σ事后真实需求", "同上", "分母 0 → 不可计算"],
        ["采购按期足量率", "到期日前含当日累计收齐的行 / 已到期订单行", "沙盒订单行；未到期不入分母", "尚无到期行 → N/A"],
        ["库存核对", "期初 + 入库 + 调整 − 销售 − 过期 − 末日清理 = 期末；次日期初衔接", "导入流水（V2.0）", "缺失/不平 → 0 并进异常"],
    ]
    sheets["指标字典"] = dict_rows
    return write_xlsx(path, sheets)


def write_artifacts(
    out_dir: str | Path, bundles: Sequence[EpisodeBundle], *,
    templates_dir: str | Path | None = None,
    review_path: str | Path | None = None,
) -> dict[str, str]:
    """CSV detail + real Excel review workbook; optional templates bundle."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    from supply.experiments import write_v2_exports
    from supply.sample_data import write_all_samples
    files = write_v2_exports(bundles, out)
    target = Path(review_path) if review_path is not None else out / "v2_review.xlsx"
    files["review_workbook"] = str(build_review_workbook(target, bundles))
    if templates_dir is not None:
        files.update(write_all_samples(templates_dir))
    return files
