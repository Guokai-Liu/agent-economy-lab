"""Agent Economy Lab · V2 智能补货与供应链决策工作台（离线合成数据）。

Run from the repository root:
    python -m streamlit run supply_app.py

The original app.py stays a read-only replay viewer.  This page is the
business-facing workbench: V2.0 imported ledger, V2.1 policy comparison,
V2.2 procurement sandbox and a deterministic read-only analysis assistant.
It never calls a model/API; all processing is local.
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from html import escape
from pathlib import Path
from typing import Any, Iterable, Sequence

import pandas as pd
import streamlit as st

from economy.models import ObservationSnapshot
from supply import analytics
from supply.analytics import (
    SimFilter,
    catalog_map,
    imported_daily_check,
    imported_handcalc,
    imported_overview,
    imported_product_metrics,
    imported_purchase_status,
    sim_daily,
    sim_episode_comparison,
    sim_filter_options,
    sim_overview_metrics,
    sim_plans,
    sim_product_metrics,
    sim_shortage_events,
    sim_strategy_overview,
    sim_day_detail,
)
from supply.assistant import ANSWER_MODE_LABEL, answer_question
from supply.db import connect, now_iso, table_counts
from supply.demo import ensure_demo_loaded, seed_demo_database
from supply.exceptions import list_exceptions
from supply.experiments import (
    DAYS, RUN_LABEL, SCENARIOS, SEEDS, STRATEGY_CODES, episode_id_for, run_v2_development,
)
from supply.importer import (
    ImportLoadError,
    commit_import,
    load_csv_bundle,
    load_csv_directory,
    load_xlsx_bundle,
    record_import_issues,
    validate_import,
)
from supply.sample_data import TABLE_COLUMNS, TABLE_ORDER, valid_bundle
from supply.sandbox import (
    OverReceiptError,
    SandboxError,
    add_sandbox_receipt,
    advance_sandbox_day,
    cash_balance,
    confirm_sandbox_order,
    create_sandbox,
    get_order,
    get_receipts,
    get_sandbox,
    get_suggestion,
    inventory_lots,
    inventory_summary,
    order_line_status,
    sandbox_events,
)
from supply.strategies import STRATEGY_SPECS

ROOT = Path(__file__).resolve().parent
TEMPLATES_DIR = ROOT / "templates" / "v2"
DEFAULT_DB = ROOT / ".supply_data" / "workbench.sqlite3"
DB_PATH = Path(os.environ.get("SUPPLY_DB_PATH") or DEFAULT_DB).expanduser()
APP_TITLE = "智能补货与供应链决策工作台"

PAGE_OVERVIEW = "经营概览"
PAGE_DECISION = "补货决策"
PAGE_PROCUREMENT = "采购与收货"
PAGE_ASSISTANT = "分析助手"
PAGE_IMPORT = "数据导入与检查"
PAGES = [PAGE_OVERVIEW, PAGE_DECISION, PAGE_PROCUREMENT, PAGE_ASSISTANT, PAGE_IMPORT]
_QUERY_PAGE_ALIASES = {
    "overview": PAGE_OVERVIEW, "decision": PAGE_DECISION, "procurement": PAGE_PROCUREMENT,
    "assistant": PAGE_ASSISTANT, "import": PAGE_IMPORT,
}

_STYLE = """
<style>
.block-container {padding-top: 1.2rem; padding-bottom: 3rem; max-width: 1500px;}
section[data-testid="stSidebar"] {background: #f3f8f5;}
.wb-hero {background: linear-gradient(112deg,#0b3437 0%,#15594f 58%,#247466 100%);
          border-radius: 20px; padding: 24px 28px 20px 28px; color: #fff; margin-bottom: 18px;}
.wb-eyebrow {font-size: .76rem; letter-spacing: .14em; font-weight: 700; color: #9de0cf;}
.wb-title {font-size: 2.02rem; line-height: 1.2; letter-spacing: -.6px; font-weight: 730;
           margin: 7px 0 5px 0;}
.wb-sub {font-size: .95rem; color: #d3e9e3; max-width: 1100px;}
.wb-chips {margin-top: 14px; display: flex; flex-wrap: wrap; gap: 7px;}
.wb-chip {background: rgba(255,255,255,.12); border: 1px solid rgba(255,255,255,.2);
          border-radius: 999px; padding: 4px 10px; font-size: .78rem;}
.wb-kicker {font-size: .78rem; font-weight: 700; color: #50736d; letter-spacing: .06em; text-transform: uppercase;}
div[data-testid="stMetric"] {background: #f6faf8; border: 1px solid #dcebe5;
                            border-radius: 14px; padding: 12px 14px 8px 14px;}
div[data-testid="stMetric"] label {color: #52716b;}
.wb-panel {background: #f6faf8; border: 1px solid #dcebe5; border-radius: 14px; padding: 13px 16px;}
.wb-muted {color: #58716c; font-size: .86rem;}
.wb-strong {color: #123e39;}
.wb-source {background: #eef7f2; border-left: 4px solid #2c8b79; padding: 9px 12px;
            border-radius: 4px 12px 12px 4px; margin: 6px 0 12px 0; font-size: .86rem;}
.wb-section {font-size: 1.2rem; font-weight: 720; color: #153f3b; margin-top: 10px;}
button[kind="primary"] {font-weight: 650;}
</style>
"""


# ---------------------------------------------------------------- small helpers
def _pct(x: float | None) -> str:
    return "不可计算" if x is None else f"{x * 100:.2f}%"


def _yuan(cents: int | float | None) -> str:
    return "不可计算" if cents is None else f"¥{float(cents) / 100:,.2f}"


def _num(x: Any, digits: int = 2) -> str:
    if x is None:
        return "不适用"
    try:
        return f"{float(x):,.{digits}f}"
    except (TypeError, ValueError):
        return str(x)


def _flash(kind: str, message: str) -> None:
    st.session_state["_wb_flash"] = (kind, message)


def _show_flash() -> None:
    item = st.session_state.pop("_wb_flash", None)
    if not item:
        return
    kind, message = item
    getattr(st, kind, st.info)(message)


def _nav(page: str, sandbox_id: str | None = None) -> None:
    st.session_state["nav_page"] = page
    if sandbox_id:
        st.session_state["sb_choice"] = sandbox_id


def _set_question(question: str) -> None:
    st.session_state["assistant_question"] = question


def _hero(eyebrow: str, title: str, subtitle: str, chips: Sequence[str] = ()) -> None:
    chip_html = "".join(f'<span class="wb-chip">{escape(str(x))}</span>' for x in chips)
    st.markdown(
        f'<div class="wb-hero"><div class="wb-eyebrow">{escape(eyebrow)}</div>'
        f'<div class="wb-title">{escape(title)}</div>'
        f'<div class="wb-sub">{escape(subtitle)}</div>'
        f'<div class="wb-chips">{chip_html}</div></div>',
        unsafe_allow_html=True,
    )


def _source_line(flt: SimFilter | None, extra: str = "") -> None:
    if flt is None:
        st.caption(extra or "尚未选择仿真筛选。")
        return
    text = (
        f"筛选：{flt.run_label} · {flt.scenario} · seed {flt.seed} · {flt.strategy} · "
        f"{flt.sku or '全部商品'} · D{flt.day_from}–D{flt.day_to}"
    )
    st.markdown(f'<div class="wb-source">{escape(text)}{(" · " + escape(extra)) if extra else ""}</div>',
                unsafe_allow_html=True)


def _df(rows: Sequence[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(list(rows))


def _show_df(rows: Sequence[dict[str, Any]], *, empty: str = "当前筛选没有记录。") -> None:
    if not rows:
        st.info(empty)
    else:
        st.dataframe(_df(rows), hide_index=True, width="stretch")


def _csv_bytes(rows: Sequence[dict[str, Any]] | pd.DataFrame) -> bytes:
    df = rows if isinstance(rows, pd.DataFrame) else pd.DataFrame(list(rows))
    return df.to_csv(index=False).encode("utf-8-sig")


def _zip_dir(path: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(path.glob("*.csv")):
            zf.writestr(p.name, p.read_bytes())
    return buf.getvalue()


def _ensure_choice(key: str, options: Sequence[Any], preferred: Any) -> Any:
    if key not in st.session_state or st.session_state[key] not in options:
        st.session_state[key] = preferred if preferred in options else (options[0] if options else None)
    return st.session_state.get(key)


def _sandbox_rows(conn) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT sandbox_id, title, source_sku, current_day, status, created_at, source_strategy_code, "
        "source_day, suggestion_version, source_scenario, source_seed, source_episode_id, opening_cash_cents "
        "FROM sandboxes ORDER BY created_at DESC, sandbox_id DESC"
    ).fetchall()]


# ------------------------------------------------------------------- sidebar
def _sidebar(conn, options: dict[str, Any], sandbox_rows: list[dict[str, Any]]) -> tuple[str, SimFilter | None, str | None]:
    st.sidebar.markdown("### 补货与供应链工作台")
    st.sidebar.caption("校园便利店 · 合成数据 · 本地离线")
    if "nav_page" not in st.session_state:
        st.session_state["nav_page"] = PAGE_OVERVIEW
    page = st.sidebar.radio("页面", PAGES, key="nav_page", label_visibility="collapsed")
    st.sidebar.divider()

    flt: SimFilter | None = None
    if options["run_labels"]:
        cat_names = catalog_map(conn)
        st.sidebar.markdown("**经营筛选**")
        run = st.sidebar.selectbox("运行", options["run_labels"], key="flt_run")
        _ensure_choice("flt_scenario", options["scenarios"], "steady")
        scenario = st.sidebar.selectbox("情景", options["scenarios"], key="flt_scenario")
        seed = st.sidebar.selectbox("种子", options["seeds"], key="flt_seed")
        strat_rows = options["strategies"]
        strat_codes = [r["strategy_code"] for r in strat_rows]
        strat_labels = {r["strategy_code"]: r["strategy_name"] for r in strat_rows}
        _ensure_choice("flt_strategy", strat_codes, "ses_ss")
        strategy = st.sidebar.selectbox(
            "策略", strat_codes, key="flt_strategy", format_func=lambda c: strat_labels.get(c, c)
        )
        sku_choices = ["全部商品"] + list(options["skus"])
        _ensure_choice("flt_sku", sku_choices, "全部商品")
        sku_pick = st.sidebar.selectbox(
            "商品", sku_choices, key="flt_sku",
            format_func=lambda s: s if s == "全部商品" else f"{s} · {cat_names.get(s, {}).get('name_zh', s)}",
        )
        if "flt_days" not in st.session_state:
            st.session_state["flt_days"] = (1, int(options["day_max"]))
        day_from, day_to = st.sidebar.slider(
            "日期范围（仿真日）", 1, int(options["day_max"]), key="flt_days"
        )
        flt = SimFilter(
            run_label=str(run), scenario=str(scenario), seed=int(seed), strategy=str(strategy),
            sku=None if sku_pick == "全部商品" else sku_pick,
            day_from=int(day_from), day_to=int(day_to),
        )
        st.sidebar.caption("同一筛选贯穿经营概览、补货决策与分析助手。")
    else:
        st.sidebar.info("当前数据库没有 V2.1 仿真结果。可先在“数据导入与检查”载入演示。")

    sid: str | None = None
    if sandbox_rows:
        st.sidebar.divider()
        st.sidebar.markdown("**当前采购沙盒**")
        sb_by_id = {r["sandbox_id"]: r for r in sandbox_rows}
        sb_ids = [r["sandbox_id"] for r in sandbox_rows]
        pending_sb = st.session_state.pop("_pending_sb_choice", None)
        if pending_sb in sb_ids:
            st.session_state["sb_choice"] = pending_sb
        _ensure_choice("sb_choice", sb_ids, sb_ids[0])
        sid = st.sidebar.selectbox(
            "沙盒", sb_ids, key="sb_choice",
            format_func=lambda x: f"{x} · {sb_by_id[x]['source_sku']} · D{sb_by_id[x]['current_day']} · {sb_by_id[x]['title'][:28]}",
        )
        st.sidebar.caption("沙盒是独立的模拟采购副本，不会改动仿真或导入账本。")
    else:
        st.sidebar.caption("尚无采购沙盒；到“采购与收货”从快照新建。")

    st.sidebar.divider()
    st.sidebar.markdown("**演示数据**")
    st.sidebar.caption(f"本地数据库：`{DB_PATH.name}`（可用环境变量 SUPPLY_DB_PATH 指定）")
    if st.sidebar.button("载入/恢复合成演示数据", key="btn_seed_demo", width="stretch",
                         help="会清空当前本地 SQLite 中的演示数据并重新生成；不触碰原仓库、不调用外部服务。"):
        try:
            result = seed_demo_database(conn, force=True)
            for key in ("import_validation", "assistant_question", "decision_day", "decision_sku"):
                st.session_state.pop(key, None)
            _flash("success", "已重新载入合成演示数据：V2.0 账本 + V2.1 六策略对照 + V2.2 演示沙盒。")
        except Exception as exc:  # pragma: no cover - UI feedback
            st.sidebar.error(str(exc))
        st.rerun()
    st.sidebar.caption("⚠ 全为合成数据；不是实际企业订单、库存或收益。")
    return page, flt, sid


# ------------------------------------------------------------------ exceptions
def _exceptions_block(conn, sid: str | None, key_prefix: str) -> None:
    exceptions = list_exceptions(conn, sid)
    if not exceptions:
        st.success("当前没有待处理的缺货风险、到期/逾期或导入差异。")
        return
    rows = [{
        "类型": e["kind"], "优先级": e["severity"], "对象": e["target"],
        "触发依据": e["trigger"], "可采取的动作": e["action"], "处理结果": e["result"],
    } for e in exceptions]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    ids = [e["exception_id"] for e in exceptions]
    key = f"{key_prefix}_exception_pick"
    _ensure_choice(key, ids, ids[0])
    chosen = st.selectbox("选择一条异常查看依据并下钻", ids, key=key,
                          format_func=lambda x: next(f"{e['kind']} · {e['target']}" for e in exceptions if e["exception_id"] == x))
    e = next(x for x in exceptions if x["exception_id"] == chosen)
    st.markdown(f"**{e['kind']} · {e['target']}**")
    st.write(f"触发依据：{e['trigger']}")
    st.write(f"建议动作：{e['action']}")
    st.write(f"处理结果：{e['result']}")
    st.json(e["detail"])
    target_page = PAGE_IMPORT if e["kind"] == "导入差异" else PAGE_PROCUREMENT
    target_sid = e.get("detail", {}).get("sandbox_id") or sid
    st.button("前往处理 →", key=f"{key_prefix}_goto", on_click=_nav, args=(target_page, target_sid))


# -------------------------------------------------------------------- page 1
def page_overview(conn, flt: SimFilter | None, sid: str | None, options: dict[str, Any]) -> None:
    _hero(
        "V2.0 · V2.1 · V2.2　/　经营概览",
        "从一张补货单，看到明天的库存风险",
        "同一批合成数据串起需求、补货建议、采购、收货、异常与复盘。当前页面只展示已保存数据，不发起模型或网络请求。",
        ("合成数据", "离线", "V2 开发快照"),
    )
    if flt is None:
        st.info("暂无 V2.1 仿真数据。请在“数据导入与检查”页点击载入演示数据。")
        return
    rows = sim_daily(conn, flt)
    if not rows:
        st.info("当前筛选没有数据，请在上方收窄或更换筛选。")
        return
    _source_line(flt)
    m = sim_overview_metrics(conn, flt)
    fmetrics = m["forecast"]
    c = st.columns(6)
    c[0].metric("缺货率", _pct(m["unmet_rate"]), help="合计未满足量 / 合计需求量；先按日汇总再相除。")
    c[1].metric("缺货件数", f"{m['unmet']:,}", help=f"未满足量（所选筛选需求 {m['demand']:,} 件）")
    c[2].metric("到期报废率", _pct(m["expired_rate"]), help="合计过期量 / 合计到货量。")
    c[3].metric("毛利率", _pct(m["gross_margin_rate"]), help="(Σ销量×公开售价 − Σ销量×公开进价) / 销售收入。")
    c[4].metric("库存周转（天）", f"{m['turnover_days']:.2f}" if m["turnover_days"] is not None else "不可计算",
                help="日初到货后 available×单位成本 的平均 / 平均日销售成本；日内清空的短保品会使该近似偏低。")
    c[5].metric("预测误差 WAPE", _pct(fmetrics["wape"]) if fmetrics["samples"] else "不适用",
                help=f"Σ|预测−事后真实需求| / Σ事后真实需求；{fmetrics['samples']} 个决策日×SKU 样本。预测输入仅为当时可见销量；固定量/C 无显式预测。")
    st.caption("跨日期/跨商品筛选只汇总流量指标；整局净收益单独列示，不做分摊或混算。"
               "若日期起点晚于 D1，起点库存由窗口前经营形成，筛选期的缺货/报废不是完整局比率。"
               "库存周转取样为每日日初到货后的 available 成本均值 / 平均日销售成本（仅仿真有此字段）。")

    left, right = st.columns([1.45, 1])
    with left:
        st.markdown("#### 每日需求、销量与缺货")
        df = pd.DataFrame(rows)
        by_day = df.groupby("day", as_index=False).agg(需求=("demand", "sum"), 销量=("sold", "sum"), 缺货=("unmet", "sum"))
        st.line_chart(by_day.set_index("day")[["需求", "销量", "缺货"]], height=260)
    with right:
        st.markdown("#### 商品对比（当前筛选）")
        pm = sim_product_metrics(conn, flt)
        pm_df = pd.DataFrame([{
            "商品": r["name_zh"], "需求": r["demand"], "缺货率": _pct(r["unmet_rate"]),
            "报废率": _pct(r["expired_rate"]), "毛利率": _pct(r["gross_margin_rate"]),
            "周转天": _num(r["turnover_days"], 2),
        } for r in pm])
        st.dataframe(pm_df, hide_index=True, width="stretch")
        st.caption("周转天用日初到货后 available 成本均值近似；完整商品对比列可下载 CSV。")

    st.markdown("#### 整局净收益 · 只按完整局比较")
    eps = sim_episode_comparison(conn, flt.run_label, flt.scenario, flt.seed)
    ep_df = pd.DataFrame([{
        "策略": r["strategy_name"], "整局净收益(元)": _yuan(r["net_profit_cents"]),
        "需求": r["demand_units"], "缺货率": _pct(r["unmet_rate"]), "报废率": _pct(r["expired_rate"]),
        "预测MAE": _num(r["forecast_mae"], 2), "请求": r["total_requests"] if r["total_requests"] is not None else "—",
        "回退天": r["fallback_days"] if r["fallback_days"] is not None else "—",
        "模型": "真实模型" if int(r["is_real_model"]) else "规则 / 离线 Mock",
    } for r in eps])
    st.dataframe(ep_df, hide_index=True, width="stretch")
    st.caption(f"该表是同一运行 {flt.run_label} / {flt.scenario} / seed {flt.seed} 的完整 30 天整局结果，"
               "不随策略、商品或日期筛选变化。净收益=期末现金−初始现金；不能把筛选子期的流量相加代替它。")

    st.markdown("#### 缺货日下钻（事后评估）")
    events = sim_shortage_events(conn, flt)
    if not events:
        st.info("当前筛选下没有出现未满足需求的“日×SKU”。")
    else:
        labels = [
            f"第{e['day']}天 · {e['sku']} · 缺 {e['unmet']} 件（需求 {e['demand']}）"
            for e in events
        ]
        _ensure_choice("overview_shortage_pick", list(range(len(events))), 0)
        idx = st.selectbox("选择一条缺货记录", list(range(len(events))), key="overview_shortage_pick",
                           format_func=lambda i: labels[i])
        e = events[idx]
        detail = sim_day_detail(conn, e["episode_id"], int(e["day"]))
        c1, c2 = st.columns([1, 1.25])
        with c1:
            st.markdown("**当天库存（事后）**")
            ddf = pd.DataFrame([{
                "SKU": r.get("name_zh", r["sku"]), "真实需求(事后)": r["demand"], "可用": r["available"],
                "销量": r["sold"], "缺货": r["unmet"], "到货": r["received"], "过期": r["expired"],
                "期末": r["closing_units"], "末日清理": r["terminal_units"],
            } for r in detail["daily"]])
            st.dataframe(ddf, hide_index=True, width="stretch")
        with c2:
            st.markdown("**当天补货决策（下单前可见）**")
            pdd = pd.DataFrame([{
                "SKU": r["sku"], "预测": _num(r["forecast_units"], 2), "预计结转": r["projected_leftover"],
                "安全库存": r["safety_stock"], "再订货点": r["reorder_point"], "初始建议": r["initial_need"],
                "上限后": r["after_cap"], "最终建议": r["final_qty"], "上限裁剪": bool(r["cap_applied"]),
                "资金裁剪": bool(r["budget_scaled"]),
            } for r in detail["plans"]])
            st.dataframe(pdd, hide_index=True, width="stretch")
        st.caption("真实需求与事后销量只用于评估；补货决策的输入来自当天可见快照。")
        st.button("在补货决策中查看这一天的计划 →", key="overview_to_decision",
                  on_click=_nav, args=(PAGE_DECISION, None))

    st.markdown("#### 异常中心 · 缺货风险 / 即将过期 / 到期未收齐 / 导入差异")
    _exceptions_block(conn, sid, "overview")

    with st.expander("V2.0 导入账本 · 日库存核对、采购未交与手算（点击展开）", expanded=False):
        info = imported_overview(conn)
        a, b, c3, d = st.columns(4)
        a.metric("已入账来源批次", info["counts"]["import_batches"])
        b.metric("库存核对不平行", info["reconciliation_failures"])
        c3.metric("待处理导入差异", info["counts"]["import_issues"])
        d.metric("流水最大仿真日", info["as_of_day"])
        chk = imported_daily_check(conn)
        if flt.sku:
            chk = [r for r in chk if r["sku"] == flt.sku]
        chk = [r for r in chk if flt.day_from <= int(r["day"]) <= flt.day_to]
        st.markdown("**日库存核对**（期初 + 入库 + 调整 − 销售 − 过期 − 末日清理 = 期末；次日期初衔接）")
        _show_df(chk, empty="所选日期/商品在导入账本中没有记录（导入样例仅覆盖 D1–D3）。")
        h = imported_handcalc(conn)
        if h:
            st.info(
                f"独立手算 · 饭团 D2：期初 {h['opening_qty']} + 入库 {h['receipt_qty']} − 销售 {h['sold_qty']} "
                f"− 过期 {h['expired_qty']} − 末日清理 {h['terminal_qty']} = 期末 {h['closing_qty']}。"
            )
        st.markdown("**采购未交及逾期明细（截至流水最大日）**")
        pur = imported_purchase_status(conn)
        _show_df(pur["rows"], empty="没有导入采购订单行。")
        st.caption("导入账本没有真实需求/未满足量：缺货率、预测误差 N/A；sold_out 只是缺货标记，不能替代需求。")
        st.code(analytics.sql_text("daily_inventory_check.sql"), language="sql")

    st.markdown("#### 导出当前筛选")
    e1, e2 = st.columns(2)
    with e1:
        st.download_button("下载当前筛选每日明细 CSV", _csv_bytes(rows),
                           file_name="v2_filtered_daily.csv", mime="text/csv", key="ov_dl_daily")
    with e2:
        st.download_button("下载当前筛选商品对比 CSV", _csv_bytes(pm),
                           file_name="v2_filtered_product_metrics.csv", mime="text/csv", key="ov_dl_product")


# -------------------------------------------------------------------- page 2
def page_decision(conn, flt: SimFilter | None, sid: str | None, options: dict[str, Any]) -> None:
    _hero(
        "V2.1 · 补货决策",
        "把预测、结转和裁剪拆开看",
        "逐 SKU 查看历史销量、预测、预计结转、缓冲、再订货点、初始建议与上限/资金裁剪，再用同一天的六策略结果对照。",
        ("固定参数", "配对仿真", "不读取未来"),
    )
    if flt is None:
        st.info("暂无 V2.1 仿真数据。")
        return
    max_plan_day = min(int(flt.day_to), int(options["day_max"]) - 1)
    plan_days = list(range(int(flt.day_from), max_plan_day + 1))
    if not plan_days:
        st.info("当前日期范围没有可下单的决策日（最后一天不下单）。请把筛选范围放宽到 D1–D29。")
        return
    _source_line(flt)
    cat_names = catalog_map(conn)
    _ensure_choice("decision_day", plan_days, 18 if 18 in plan_days else plan_days[-1])
    day = st.selectbox("查看决策日", plan_days, key="decision_day",
                       format_func=lambda d: f"第 {d} 天 → 目标第 {d + 1} 天")
    skus = list(options["skus"])
    if flt.sku:
        focus_sku = flt.sku
        st.caption(f"当前筛选已锁定单品：{focus_sku}")
    else:
        _ensure_choice("decision_sku", skus, "bread" if "bread" in skus else skus[0])
        focus_sku = st.selectbox("查看单品", skus, key="decision_sku",
                                 format_func=lambda s: f"{cat_names.get(s, {}).get('name_zh', s)} · {s}")

    day_plans = sim_plans(conn, flt.with_days(day, day))
    plan_for_sku = next((p for p in day_plans if p["sku"] == focus_sku), None)
    if plan_for_sku is None:
        st.info("该天/单品没有计划记录。")
        return

    left, right = st.columns([1.15, 1])
    with left:
        st.markdown(f"#### 第 {day} 天计划 · {focus_sku}")
        ep_id = episode_id_for(flt.scenario, flt.seed, flt.strategy, flt.run_label)
        snap_row = conn.execute(
            "SELECT snapshot_json FROM sim_snapshots WHERE episode_id=? AND day=?", (ep_id, day)
        ).fetchone()
        upper_remaining = None
        if snap_row:
            snap = ObservationSnapshot.model_validate_json(snap_row["snapshot_json"])
            upper_remaining = sum(
                b.units for b in snap.inventory if b.sku == focus_sku and b.expiry_day > day
            )
        st.dataframe(pd.DataFrame([{
            "预测(件)": _num(plan_for_sku["forecast_units"], 2),
            "预测方法": plan_for_sku["forecast_method"] or "不适用",
            "今天一件没卖时最多剩": upper_remaining if upper_remaining is not None else "不适用",
            "预计结转": plan_for_sku["projected_leftover"] if plan_for_sku["projected_leftover"] is not None else "不适用",
        }]), hide_index=True, width="stretch")
        st.dataframe(pd.DataFrame([{
            "安全库存": plan_for_sku["safety_stock"] if plan_for_sku["safety_stock"] is not None else "不适用",
            "再订货点": plan_for_sku["reorder_point"] if plan_for_sku["reorder_point"] is not None else "不适用",
            "初始建议": plan_for_sku["initial_need"] if plan_for_sku["initial_need"] is not None else "不适用",
            "最终建议": plan_for_sku["final_qty"],
            "裁剪": (
                f"上限 {'是' if plan_for_sku['cap_applied'] else '否'}（{plan_for_sku['initial_need']}→{plan_for_sku['after_cap']}）；"
                f"资金 {'是' if plan_for_sku['budget_scaled'] else '否'}（→{plan_for_sku['final_qty']}）"
            ),
        }]), hide_index=True, width="stretch")
        st.caption(
            f"策略：{plan_for_sku.get('strategy_name', flt.strategy)} · 计划版本 {plan_for_sku['plan_version']} · "
            "目标日 = 决策日 + 1；上限 80 件/单品，资金不足按比例向下取整。"
        )
        st.info(
            f"两个库存口径不同：**今天一件没卖时最多剩 {upper_remaining if upper_remaining is not None else '不适用'} 件**"
            f"（不扣今日销量），**按公开规则预计明早结转 {plan_for_sku['projected_leftover'] if plan_for_sku['projected_leftover'] is not None else '不适用'} 件**"
            "（扣今日预计销量并剔除今晚到期品）。补货用的是后者，不能用前者代替。"
        )
    with right:
        st.markdown("#### 历史已观察销量（截止决策日前一日）")
        hist = sim_daily(conn, flt.with_days(1, max(1, day - 1), sku=focus_sku)) if day > 1 else []
        if hist:
            hdf = pd.DataFrame([{"日": r["day"], "已售": r["sold"], "可用": r["available"]} for r in hist])
            st.line_chart(hdf.set_index("日"), height=170)
            st.caption("仅用已发生的公开销量/库存；真实 demand 与未满足量留待事后评估。")
        else:
            st.info("第 1 天没有历史销量，冷启动使用公开先验 20/15/25。")

    st.markdown("#### 同一快照下的六种策略（同一天、同一 SKU）")
    all_rows = []
    for spec in options["strategies"]:
        p = next((x for x in sim_plans(conn, SimFilter(
            flt.run_label, flt.scenario, flt.seed, spec["strategy_code"], focus_sku, day, day
        )) if x["sku"] == focus_sku), None)
        if p:
            all_rows.append({
                "策略": spec["strategy_name"], "预测": _num(p["forecast_units"], 2),
                "预计结转": p["projected_leftover"] if p["projected_leftover"] is not None else "不适用",
                "安全库存": p["safety_stock"] if p["safety_stock"] is not None else "不适用",
                "再订货点": p["reorder_point"] if p["reorder_point"] is not None else "不适用",
                "初始建议": p["initial_need"] if p["initial_need"] is not None else "不适用",
                "上限后": p["after_cap"] if p["after_cap"] is not None else "不适用",
                "最终": p["final_qty"], "上限裁剪": bool(p["cap_applied"]), "资金裁剪": bool(p["budget_scaled"]),
            })
    st.dataframe(pd.DataFrame(all_rows), hide_index=True, width="stretch")
    st.caption("所有策略在同一情景/种子的同一不可变 World 上独立经营；C Mock 采用 c-v2 valid Mock，只说明流程可执行。")

    # Actual target-day result — post-hoc, clearly separated.
    target = conn.execute(
        "SELECT d.*, e.strategy_name, c.name_zh FROM sim_daily d JOIN sim_episodes e ON e.episode_id=d.episode_id "
        "LEFT JOIN catalog c ON c.sku=d.sku WHERE e.run_label=? AND e.scenario=? AND e.seed=? AND e.strategy_code=? "
        "AND d.day=? AND d.sku=?",
        (flt.run_label, flt.scenario, flt.seed, flt.strategy, day + 1, focus_sku),
    ).fetchone()
    if target:
        target = dict(target)
        st.caption(
            f"事后评估（不参与下线决策）：目标日第 {day + 1} 天真实需求 {target['demand']} 件，销量 {target['sold']}，"
            f"缺货 {target['unmet']}，报废 {target['expired']}。"
        )

    st.markdown("#### 策略总览（V2 开发集，3 情景 × 2 新种子 × 30 天）")
    so = sim_strategy_overview(conn, flt.run_label)
    so_df = pd.DataFrame([{
        "策略": r["strategy_name"], "局数": r["episodes"], "整局净收益均值(元)": _yuan(r["net_profit_mean_cents"]),
        "缺货率": _pct(r["unmet_rate"]), "报废率": _pct(r["expired_rate"]),
        "毛利率": _pct(r["gross_margin_rate"]), "预测MAE": _num(r["forecast_mae_weighted"], 2),
        "预测样本": r["forecast_samples"],
    } for r in so])
    st.dataframe(so_df, hide_index=True, width="stretch")
    st.caption("每行是 6 个完整局（3 情景 × seed 301/302）合计或均值，口径为整局，不与上方按日期/SKU筛选混算。")
    by_code = {r["strategy_code"]: r for r in so}
    fx, ses, ss, cm, bb = (by_code.get(k) for k in ("fixed", "ses", "ses_ss", "C_mock", "B"))
    if fx and ses and ss and cm and bb:
        st.caption(
            f"本批离线结果：固定量缺货 {fx['unmet_units']}/{fx['demand_units']}（{_pct(fx['unmet_rate'])}），"
            f"SES→SES+SS 缺货率 {_pct(ses['unmet_rate'])}→{_pct(ss['unmet_rate'])}，"
            f"固定量净收益均值 {_yuan(fx['net_profit_mean_cents'])}、SES+SS {_yuan(ss['net_profit_mean_cents'])}。"
            f"C Mock 缺货 {cm['unmet_units']} 与 B {bb['unmet_units']} 相同——这是离线脚本，不代表真实模型能力。"
            "取舍仅基于本轮合成数据，不是现实经营承诺。"
        )

    with st.expander("策略口径（参数事先固定，不按本轮结果挑参）", expanded=False):
        st.markdown(
            "- **固定量**：每天 20/15/25 件（公开先验），无需求预测；仍按 80 件上限与现金缩放。\n"
            "- **A**：近 ≤7 日平均销量；**B**：A 的基线 × 已发布公告的公开经验倍率。\n"
            "- **SES**：α=0.30，冷启动取 20/15/25；按时间顺序用全部历史销量递推 level，目标日预测=level。\n"
            "- **SES+安全库存**：与 SES 共用同一预测；安全库存=ceil(0.5×近7日销量总体标准差)，"
            "饭团保质期1天=0缓冲，面包（2天）最多 ceil(0.25×预测)。再订货点=ceil(level)+安全库存；"
            "预计结转 < 再订货点则补到目标量，初始建议=max(0,再订货点−预计结转)。\n"
            "- **提前期/取整**：今日下单、次晨到货；每日最多一次；数量向上取整，上限80件、资金不足按比例向下取整。"
            "A/B/SES/SS 的预测只来自当时可见历史和公告，不用真实需求。\n"
        )
    st.download_button("下载当前策略与日期范围计划 CSV", _csv_bytes(day_plans),
                       file_name=f"v2_plan_{flt.strategy}_d{day}.csv", mime="text/csv", key="decision_dl_plan")


# -------------------------------------------------------------------- page 3
def _new_sandbox_form(conn, flt: SimFilter, sid: str | None) -> None:
    with st.container(border=True):
        st.markdown("**新建独立演示副本**")
        st.caption("从指定可见快照取一条策略建议，只写独立 sandbox_* 表；不会回写仿真、导入账本或历史指标。")
        if flt is None:
            st.info("需要 V2.1 仿真快照才能创建沙盒。")
            return
        cat_names = catalog_map(conn)
        rows = _sandbox_rows(conn)
        if rows and sid:
            sb_now = next((r for r in rows if r["sandbox_id"] == sid), None)
            if sb_now:
                if st.button(
                    f"基于当前沙盒来源复制一份新副本（{sb_now['source_episode_id'].split(':')[-1]} / D{sb_now['source_day']} / {sb_now['source_sku']}）",
                    key="copy_sandbox_source", width="stretch",
                ):
                    try:
                        new_id = create_sandbox(
                            conn, episode_id=sb_now["source_episode_id"], day=int(sb_now["source_day"]),
                            sku=sb_now["source_sku"],
                            title=f"副本 · {sb_now['title']}",
                        )
                        st.session_state["_pending_sb_choice"] = new_id
                        _flash("success", f"已复制为新沙盒 {new_id}；来源快照、建议版本与数量保留，原沙盒不受影响。")
                        st.rerun()
                    except SandboxError as exc:
                        st.error(str(exc))
        sc = st.columns(4)
        _ensure_choice("new_sb_strategy", list(STRATEGY_CODES), "fixed")
        code = sc[0].selectbox("来源策略", list(STRATEGY_CODES), key="new_sb_strategy",
                               format_func=lambda c: next(s.label for s in STRATEGY_SPECS if s.code == c))
        plan_days = list(range(1, max(2, int(flt.day_to or 30))))
        _ensure_choice("new_sb_day", plan_days, 1)
        day = sc[1].selectbox("来源决策日", plan_days, key="new_sb_day")
        skus = list(catalog_map(conn).keys())
        _ensure_choice("new_sb_sku", skus, "onigiri")
        sku = sc[2].selectbox("来源 SKU", skus, key="new_sb_sku",
                              format_func=lambda s: f"{s} · {cat_names.get(s, {}).get('name_zh', s)}")
        if sc[3].button("新建独立沙盒副本", type="primary", key="new_sandbox", width="stretch"):
            try:
                new_id = create_sandbox(
                    conn, episode_id=episode_id_for(flt.scenario, flt.seed, code, flt.run_label),
                    day=int(day), sku=sku,
                    title=f"{flt.scenario} seed {flt.seed} · {code} · D{day} · {sku}（新副本）",
                )
                st.session_state["_pending_sb_choice"] = new_id
                _flash("success", f"已创建独立沙盒副本 {new_id}；来源：{code} / D{day} / {sku}。")
                st.rerun()
            except SandboxError as exc:
                st.error(str(exc))


def page_procurement(conn, flt: SimFilter | None, sid: str | None, options: dict[str, Any]) -> None:
    _hero(
        "V2.2 · 采购与收货",
        "先看建议，再确认，再跟着货走",
        "建议、确认量、询价、模拟采购单、分批收货、到期与逾期都落在可复核的单据上；这是采购沙盒，不是实际对外采购。",
        ("单机单用户", "模拟采购", "幂等确认", "业务日手动推进"),
    )
    if flt is None:
        st.info("需要 V2.1 仿真快照才能创建采购沙盒。")
        return
    _source_line(flt)
    _new_sandbox_form(conn, flt, sid)
    if not sid:
        st.info("还没有沙盒。请在上方点击“新建独立沙盒副本”。")
        return
    try:
        sb = get_sandbox(conn, sid)
    except SandboxError as exc:
        st.error(str(exc))
        return
    sug = get_suggestion(conn, sid) or {}
    order = get_order(conn, sid)
    status = order_line_status(conn, sid)
    summary = status["summary"]
    lines = status["lines"]
    receipts = get_receipts(conn, sid)
    cash = cash_balance(conn, sid)
    info = st.columns(5)
    info[0].metric("当前业务日", f"D{sb['current_day']}")
    info[1].metric("可用现金", _yuan(cash))
    info[2].metric("来源 SKU", sb["source_sku"])
    info[3].metric("确认数量", str(lines[0]["confirmed_qty"]) if lines else "未确认")
    info[4].metric("已收数量", str(sum(r["received_qty"] for r in receipts)))
    st.caption(
        f"来源运行 {sb['source_run_label']} · 情景 {sb['source_scenario']} · seed {sb['source_seed']} · "
        f"策略 {sb['source_strategy_code']} · 快照日 D{sb['source_day']} · SKU {sb['source_sku']} · "
        f"建议版本 {sb['suggestion_version']} · 快照 {sb['snapshot_sha256'][:12]}…"
    )
    st.markdown("#### 建议单（由来源快照生成，不代表真实采购承诺）")
    sg = pd.DataFrame([{
        "建议版本": sug.get("suggestion_version", "—"), "预测(件)": _num(sug.get("forecast_units"), 2),
        "预测方法": sug.get("forecast_method") or "不适用",
        "预计结转": sug.get("projected_leftover") if sug.get("projected_leftover") is not None else "不适用",
        "安全库存": sug.get("safety_stock") if sug.get("safety_stock") is not None else "不适用",
        "再订货点": sug.get("reorder_point") if sug.get("reorder_point") is not None else "不适用",
        "初始建议": sug.get("initial_need") if sug.get("initial_need") is not None else "不适用",
        "上限后": sug.get("after_cap") if sug.get("after_cap") is not None else "不适用",
        "建议数量": sug.get("suggested_qty", "—"),
        "单位成本(元)": _yuan(sug.get("unit_cost_cents")),
    }])
    st.dataframe(sg, hide_index=True, width="stretch")

    if not order:
        st.markdown("#### 人工确认")
        st.caption("确认时复核：来源快照哈希、数量整数、单品上限、现金余额与订单状态；同一建议重复确认只留一张单且只扣一次款。")
        maxq = int(sug.get("max_units_per_sku", 80))
        default_qty = int(sug.get("suggested_qty", 0))
        qty = st.number_input("确认数量（件）", min_value=1, max_value=maxq,
                              value=max(1, default_qty), step=1, key=f"confirm_qty_{sid}")
        reason = st.text_input("调整理由（与建议数量不同时必填）", key=f"confirm_reason_{sid}")
        if st.button("确认并生成模拟采购单", type="primary", key=f"confirm_btn_{sid}"):
            try:
                res = confirm_sandbox_order(conn, sid, int(qty), reason)
                _flash("success", res["message"])
                st.rerun()
            except SandboxError as exc:
                st.error(str(exc))
    else:
        st.markdown("#### 模拟采购单（已确认）")
        line = lines[0]
        st.caption(
            f"{order['order_id']} · 下单 D{order['order_day']} → 预计 D{order['expected_day']} 到货 · "
            f"建议 {line['suggested_qty']} / 确认 {line['confirmed_qty']} 件 · 总成本 {_yuan(order['total_cost_cents'])} · "
            f"调整理由：{order['adjustment_reason'] or '无（按建议确认）'} · 状态 {order['status']}"
        )
        odf = pd.DataFrame([{
            "订单": order["order_id"], "SKU": line["sku"], "建议量": line["suggested_qty"],
            "确认量": line["confirmed_qty"], "差额": line["confirmed_qty"] - line["suggested_qty"],
            "已收": line["received_qty"], "待交": line["open_qty"], "预计到货": f"D{line['expected_day']}",
            "到期前累计": line["received_by_due"], "当前状态": line["status"], "按期达标": bool(line["on_time_complete"]),
            "逾期补齐(历史未达标)": bool(line["late_complete"]), "确认时间": order["created_at"],
        }])
        st.dataframe(odf, hide_index=True, width="stretch")
        st.metric("按期足量率", _pct(summary["on_time_rate"]),
                  help="到期日前含当日累计收齐的到期订单行 / 已到期订单行；未到期不入分母。")
        st.caption(
            f"已到期 {summary['due_lines']} 行 · 按期 {summary['on_time_lines']} · 逾期补齐 {summary['late_complete_lines']} · "
            f"逾期未齐 {summary['overdue_open_lines']}（到期日未收行也进已到期分母）。"
        )
        if st.button("按同一数量重复确认（幂等复验）", key=f"reconfirm_{sid}"):
            try:
                res = confirm_sandbox_order(conn, sid, int(line["confirmed_qty"]), order["adjustment_reason"] or "")
                _flash("success", res["message"])
                st.rerun()
            except SandboxError as exc:
                st.error(str(exc))
        if st.button("推进业务日 +1（仅手动，刷新不会自动推进）", key=f"advance_{sid}"):
            new_day = advance_sandbox_day(conn, sid)
            _flash("success", f"业务日推进到 D{new_day}；没有自动销售/库存增减，只改变到期与逾期判断日期。")
            st.rerun()

        st.markdown("#### 按订单行收货（仅按实际收货增加库存）")
        pending = sum(l["open_qty"] for l in lines)
        if pending <= 0:
            st.success("订单行已收齐。到期日前累计收齐与逾期补齐是两次不同的历史事实。")
        else:
            remaining = int(line["open_qty"])
            c = st.columns([1, 1.4, 1.6])
            rq = c[0].number_input("本次实收（件）", min_value=1, max_value=int(line["confirmed_qty"]),
                                   value=min(remaining, int(line["confirmed_qty"])), step=1,
                                   key=f"receipt_qty_{sid}_{summary['current_day']}_{remaining}")
            rid = c[1].text_input("收货单号（留空自动生成）", key=f"receipt_id_{sid}_{summary['current_day']}_{remaining}")
            rnote = c[2].text_input("处理记录/备注", key=f"receipt_note_{sid}_{summary['current_day']}_{remaining}")
            bcols = st.columns(2)
            if bcols[0].button("登记本批收货", type="primary", key=f"receipt_btn_{sid}"):
                try:
                    res = add_sandbox_receipt(conn, sid, int(rq), receipt_id=rid or None, note=rnote)
                    _flash("success", res["message"])
                    st.rerun()
                except OverReceiptError as exc:
                    st.error(str(exc))
                except SandboxError as exc:
                    st.error(str(exc))
            if receipts and bcols[1].button("重复提交上一张收货单（幂等演示）", key=f"dup_receipt_{sid}"):
                last = receipts[-1]
                try:
                    res = add_sandbox_receipt(conn, sid, int(last["received_qty"]), receipt_id=last["receipt_id"],
                                              note=last["note"] or "")
                    _flash("success", res["message"])
                    st.rerun()
                except SandboxError as exc:
                    st.error(str(exc))
            st.caption("可把实收改为大于待交数量以验证“超收拒绝”；到货日只能是当前业务日。逐批收货会保留批次到期日。")
        if receipts:
            st.dataframe(pd.DataFrame([{
                "收货单": r["receipt_id"], "到货日": f"D{r['received_day']}", "数量": r["received_qty"],
                "到期日": f"D{r['expiry_day']}", "备注": r["note"], "创建时间": r["created_at"],
            } for r in receipts]), hide_index=True, width="stretch")

        st.markdown("#### 复盘：建议 → 人工确认 → 实际收货")
        st.info(
            f"建议 {line['suggested_qty']} → 确认 {line['confirmed_qty']}"
            f"（差额 {line['confirmed_qty'] - line['suggested_qty']:+d}，理由：{order['adjustment_reason'] or '按建议'}）"
            f" → 已收 {line['received_qty']}；到期日前累计 {line['received_by_due']}；"
            f"当前“{line['status']}”。 未重新做同条件仿真，不能宣称调整提升了收益。"
        )
        with st.expander("事件记录（创建 / 确认 / 业务日 / 收货）", expanded=False):
            ev = sandbox_events(conn, sid)
            st.dataframe(pd.DataFrame([{"日": e["day"], "事件": e["event_type"], "详情": e["detail_json"],
                                        "时间": e["created_at"]} for e in ev]), hide_index=True, width="stretch")

    st.markdown("#### 当前沙盒异常")
    _exceptions_block(conn, sid, "proc")

    with st.expander("V2.0 导入采购订单 · 未交与逾期（只读）", expanded=False):
        pur = imported_purchase_status(conn)
        st.caption(f"截至 D{pur['as_of_day']}；先按订单行聚合收货，避免多次收货重复算订单量。")
        _show_df(pur["rows"], empty="没有导入采购订单行。")

    st.download_button("下载当前沙盒复盘 JSON", json.dumps({
        "sandbox": sb, "suggestion": sug, "order": order, "lines": lines, "receipts": receipts,
        "cash_cents": cash, "events": sandbox_events(conn, sid),
    }, ensure_ascii=False, default=str, indent=2).encode("utf-8"),
                       file_name=f"{sid}_review.json", mime="application/json", key="proc_dl_review")


# -------------------------------------------------------------------- page 4
def page_assistant(conn, flt: SimFilter | None, sid: str | None, options: dict[str, Any]) -> None:
    _hero(
        "V2.2 · 分析助手",
        "每个答案，都能追到一条明细",
        "离线确定性规则路由（不是大模型）＋白名单只读查询；给筛选、对照期、数字、来源、观察、建议与限制。",
        ("离线规则路由", "只读", "无任意 SQL", "非大模型"),
    )
    st.warning("实现模式：离线确定性关键词路由 + 白名单只读工具调用；不调用任何大模型或外部 API，不执行任意 SQL，也不创建采购单或改库存。")
    if flt is None:
        st.info("暂无 V2.1 仿真数据。")
        return
    st.caption(ANSWER_MODE_LABEL)
    st.markdown("#### 当前问题")
    bcols = st.columns(4)
    bcols[0].button("最近7天缺货有什么变化？", key="asq_short", on_click=_set_question,
                    args=("最近7天缺货有什么变化？",), width="stretch")
    bcols[1].button("解释这条补货建议", key="asq_sug", on_click=_set_question,
                    args=("解释这条补货建议",), width="stretch")
    bcols[2].button("追查逾期订单", key="asq_over", on_click=_set_question,
                    args=("追查逾期订单",), width="stretch")
    bcols[3].button("生成本周库存周报", key="asq_week", on_click=_set_question,
                    args=("生成本周库存周报",), width="stretch")
    if "assistant_question" not in st.session_state:
        st.session_state["assistant_question"] = "最近7天缺货有什么变化？"
    question = st.text_input("也可直接输入问题（支持预设问句/关键词路由）", key="assistant_question")
    use_sandbox = st.checkbox(
        "解释建议时优先使用当前沙盒建议（否则按当前仿真筛选）", value=False, key="assistant_use_sandbox"
    )
    _source_line(flt, f"当前沙盒 {sid or '无'}")
    answer = answer_question(conn, question, flt, sandbox_id=sid if use_sandbox else None)

    st.markdown(f"### {dict(shortage_change='缺货变化', explain_suggestion='解释补货建议', overdue_orders='追查逾期订单', weekly_report='库存周报', unsupported='暂不支持').get(answer['intent'], answer['intent'])}")
    st.caption(f"意图：{answer['intent']} · 模式：{answer['mode_label']}")
    st.markdown("**当前筛选**")
    st.json(answer.get("filters", {}))
    if answer.get("comparison_period"):
        st.markdown("**对照期**")
        st.json(answer["comparison_period"])
    if answer.get("source_context"):
        st.markdown("**解释对象**")
        st.json(answer["source_context"])
    if answer.get("sandbox_context"):
        st.markdown("**当前沙盒**")
        st.json(answer["sandbox_context"])
    if answer["key_numbers"]:
        st.markdown("**关键数字**")
        k = st.columns(min(4, max(1, len(answer["key_numbers"]))))
        for i, item in enumerate(answer["key_numbers"]):
            k[i % len(k)].metric(str(item["label"]), str(item["value"]))
    if answer["observations"]:
        st.markdown("**可核对的观察**")
        for x in answer["observations"]:
            st.markdown(f"- {x}")
    if answer.get("report_markdown"):
        st.markdown("**库存周报（动态，可下载）**")
        st.download_button("下载库存周报 Markdown", answer["report_markdown"].encode("utf-8"),
                           file_name="inventory_weekly_report.md", mime="text/markdown", key="assistant_dl_week")
        st.markdown(answer["report_markdown"])
    if answer["detail"]:
        if answer["intent"] == "shortage_change":
            st.markdown("**分 SKU 缺货变化明细**")
            rows = answer["detail"].get("sku_breakdown", [])
            if rows:
                st.dataframe(pd.DataFrame([{
                    "SKU": r["name_zh"], "本期缺货": r["current_unmet"], "本期缺货率": _pct(r["current_rate"]),
                    "上期缺货": r["previous_unmet"], "上期缺货率": _pct(r["previous_rate"]),
                    "缺货变化": r["delta_unmet"],
                } for r in rows]), hide_index=True, width="stretch")
        elif answer["intent"] == "explain_suggestion":
            st.markdown("**建议字段**")
            st.json(answer["detail"].get("plan", {}))
        elif answer["intent"] == "overdue_orders":
            st.markdown("**订单行与收货（只读）**")
            lrows = answer["detail"].get("lines", [])
            if lrows:
                st.dataframe(pd.DataFrame(lrows), hide_index=True, width="stretch")
            rc = answer["detail"].get("receipts", [])
            if rc:
                st.dataframe(pd.DataFrame(rc), hide_index=True, width="stretch")
        elif answer["intent"] == "weekly_report":
            rows = answer["detail"].get("sku_current", [])
            if rows:
                st.dataframe(pd.DataFrame([{
                    "SKU": r["name_zh"], "需求": r["demand"], "销量": r["sold"], "缺货": r["unmet"],
                    "缺货率": _pct(r["unmet_rate"]), "报废率": _pct(r["expired_rate"]),
                } for r in rows]), hide_index=True, width="stretch")
    if answer["suggestions"]:
        st.markdown("**建议**")
        for x in answer["suggestions"]:
            st.markdown(f"- {x}")
    if answer["limits"]:
        with st.expander("口径限制与待核实项（必须读）", expanded=True):
            for x in answer["limits"]:
                st.markdown(f"- {x}")
            st.markdown("- 未在数据中体现的原因一律待核实；本助手不编造原因。")
    with st.expander("只读工具调用与明细来源"):
        st.json(answer["tool_calls"])
        for x in answer["sources"]:
            st.markdown(f"- {x}")
    target = answer.get("navigate", {}).get("page", PAGE_OVERVIEW)
    st.button("前往相关明细 →", key="assistant_goto", on_click=_nav, args=(target, sid))


# -------------------------------------------------------------------- page 5
def _import_preview(conn, validation, source_name: str, source_kind: str) -> None:
    ok = validation.can_commit
    if ok:
        st.success(
            f"校验通过：{validation.total_rows} 行、0 个错误行；已存在且完全相同的行"
            f" {len(validation.identical_rows)}（重导不会重复记账）。"
        )
    else:
        st.error(
            f"校验未通过：{validation.total_rows} 行中有 {validation.error_rows} 个错误行 / {len(validation.issues)} 条问题。"
            "含错批次不会入账。"
        )
    summary_rows = []
    for table in TABLE_ORDER:
        errs = sum(1 for i in validation.issues if i["table"] == table and i["row_no"] is not None)
        summary_rows.append({
            "表": table, "总行数": validation.row_totals[table],
            "通过行": validation.passed_for(table), "错误行": errs,
            "已存在可跳过": sum(1 for t, _ in validation.identical_rows if t == table),
        })
    st.dataframe(pd.DataFrame(summary_rows), hide_index=True, width="stretch")
    if validation.issues:
        errs = [{
            "表": i["table"], "行号": i["row_no"] if i["row_no"] is not None else "表级",
            "业务键": i["business_key"], "字段": i["field"], "代码": i["code"],
            "原因": i["message"], "修正建议": i["suggestion"],
        } for i in validation.issues]
        st.dataframe(pd.DataFrame(errs), hide_index=True, width="stretch")
        st.download_button("下载异常表 CSV", _csv_bytes(errs), file_name="import_errors.csv",
                           mime="text/csv", key="import_dl_errors")
        if st.button("保存异常到待办（仅留痕，不写入业务表）", key="import_save_issues"):
            res = record_import_issues(conn, validation, source_name=source_name)
            _flash("success", f"已记录 {res['issues_inserted']} 条待处理异常（跳过重复 {res['issues_skipped']}）；业务账本未写入。")
            st.rerun()
    else:
        if st.button("确认并原子入库", type="primary", key="import_commit"):
            try:
                res = commit_import(conn, validation, source_name=source_name, source_kind=source_kind)
            except Exception as exc:  # keep the UI alive, no partial commit
                st.error(str(exc))
            else:
                st.session_state.pop("import_validation", None)
                _flash("success",
                       f"导入完成：{res['inserted_rows']} 行新入账，{res['skipped_existing']} 行按业务键识别为已存在而跳过；"
                       f"批次 #{res['import_id']} 状态 {res['status']}。")
                st.rerun()
    if validation.bundle:
        with st.expander("查看已通过/将入库的行样例", expanded=False):
            for table in TABLE_ORDER:
                rows = validation.bundle.get(table, [])[:8]
                if rows:
                    st.markdown(f"**{table}**")
                    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def page_import(conn, flt: SimFilter | None, sid: str | None, options: dict[str, Any]) -> None:
    _hero(
        "V2.0 · 数据导入与检查",
        "先把数据看明白，再让它进账",
        "CSV 或真正的 Excel 工作簿先预览校验；错误行不入账。业务键重导幂等，同键不同值提示冲突；SQLite 持久化。",
        ("CSV", "真实 XLSX", "预览校验", "原子入账"),
    )
    info = imported_overview(conn)
    cols = st.columns(5)
    cols[0].metric("导入来源批次", info["counts"]["import_batches"])
    cols[1].metric("商品", info["counts"]["catalog"])
    cols[2].metric("采购订单 / 行", f"{info['counts']['purchase_orders']} / {info['counts']['purchase_order_lines']}")
    cols[3].metric("收货 / 销售", f"{info['counts']['receipt_batches']} / {info['counts']['sales']}")
    cols[4].metric("库存流水", info["counts"]["inventory_moves"])

    st.markdown("#### 1. 模板与样例（全部为本仓库生成的真实 .xlsx）")
    dlcols = st.columns(5)
    for i, (label, rel, key) in enumerate([
        ("空白 Excel 模板", "excel/supply_template.xlsx", "dl_tpl_xlsx"),
        ("正常 Excel 样例", "excel/supply_valid.xlsx", "dl_valid_xlsx"),
        ("含错 Excel 样例", "excel/supply_invalid.xlsx", "dl_invalid_xlsx"),
    ]):
        p = TEMPLATES_DIR / rel
        if p.exists():
            dlcols[i].download_button(label, p.read_bytes(), file_name=p.name,
                                      mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key=key)
    for i, (label, rel, key) in enumerate([
        ("CSV 模板 ZIP", "csv/template", "dl_tpl_csv"),
        ("CSV 正常样例 ZIP", "csv/valid", "dl_valid_csv"),
        ("CSV 含错样例 ZIP", "csv/invalid", "dl_invalid_csv"),
    ]):
        p = TEMPLATES_DIR / rel
        if p.exists():
            dlcols[2 + i].download_button(label, _zip_dir(p), file_name=f"{p.name}_csv.zip",
                                          mime="application/zip", key=key)
    st.caption("模板为六表：catalog / purchase_orders / purchase_order_lines / receipt_batches / sales / inventory_moves。"
               "金额均为整数分；日期为仿真日。")

    st.markdown("#### 2. 选择数据并预览校验")
    sources = [
        "仓库 · Excel 正常样例",
        "仓库 · Excel 含错样例",
        "仓库 · CSV 正常样例",
        "仓库 · CSV 含错样例",
        "上传 Excel（.xlsx）",
        "上传 CSV（可多选）",
    ]
    source = st.radio("导入来源", sources, key="import_source")
    bundle = None
    source_name = ""
    source_kind = "import"
    if source.startswith("仓库"):
        if st.button("读取并校验仓库样例", key="import_validate_repo"):
            try:
                if "Excel" in source:
                    file_name = "supply_valid.xlsx" if "正常" in source else "supply_invalid.xlsx"
                    bundle = load_xlsx_bundle((TEMPLATES_DIR / "excel" / file_name).read_bytes())
                    source_name = f"{file_name}（仓库样例）"
                else:
                    dir_name = "valid" if "正常" in source else "invalid"
                    bundle = load_csv_directory(TEMPLATES_DIR / "csv" / dir_name)
                    source_name = f"csv/{dir_name}（仓库样例）"
                validation = validate_import(conn, bundle, source_name)
                st.session_state["import_validation"] = validation
            except ImportLoadError as exc:
                st.error(str(exc))
    elif "Excel" in source:
        up = st.file_uploader("上传 Excel 工作簿", type=["xlsx"], key="import_xlsx_upload")
        if st.button("解析并校验上传 Excel", key="import_validate_xlsx"):
            if up is None:
                st.warning("请先选择一个 .xlsx 文件")
            else:
                try:
                    bundle = load_xlsx_bundle(up.getvalue())
                    validation = validate_import(conn, bundle, up.name)
                    st.session_state["import_validation"] = validation
                except ImportLoadError as exc:
                    st.error(str(exc))
    else:
        ups = st.file_uploader("上传六个 CSV（可多选）", type=["csv"], accept_multiple_files=True,
                               key="import_csv_upload")
        if st.button("解析并校验上传 CSV", key="import_validate_csv"):
            if not ups:
                st.warning("请先选择 CSV 文件")
            else:
                try:
                    bundle = load_csv_bundle({u.name: u.getvalue() for u in ups})
                    validation = validate_import(conn, bundle, "上传 CSV：" + ", ".join(u.name for u in ups))
                    st.session_state["import_validation"] = validation
                except ImportLoadError as exc:
                    st.error(str(exc))
    validation = st.session_state.get("import_validation")
    if validation is not None:
        st.markdown("#### 3. 预览校验结果")
        _import_preview(conn, validation, validation.source_name, "csv_upload" if "CSV" in validation.source_name else "xlsx_upload")
        if st.button("清除当前校验结果", key="import_clear"):
            st.session_state.pop("import_validation", None)
            st.rerun()

    st.markdown("#### 4. 已入账数据核对（导入流水，不含真实需求）")
    chk = imported_daily_check(conn)
    if flt is not None and flt.sku:
        chk = [r for r in chk if r["sku"] == flt.sku]
    _show_df(chk, empty="尚无导入流水。")
    pm = imported_product_metrics(conn)
    if pm:
        st.markdown("**商品指标汇总（仅销售额与公开成本口径）**")
        st.dataframe(pd.DataFrame([{
            "SKU": r["name_zh"], "销量": r["units_sold"], "销售收入(元)": _yuan(r["revenue_cents"]),
            "COGS(元)": _yuan(r["cogs_cents"]), "毛利(元)": _yuan(r["gross_margin_cents"]),
            "毛利率": _pct(r["gross_margin_rate"]), "销售日数": r["sales_days"],
        } for r in pm]), hide_index=True, width="stretch")
    h = imported_handcalc(conn)
    if h:
        st.info(f"手算核对 · 饭团 D2：期初 {h['opening_qty']} + 入库 {h['receipt_qty']} − 销售 {h['sold_qty']} − 过期 {h['expired_qty']} "
                f"− 末日清理 {h['terminal_qty']} = 期末 {h['closing_qty']}。")

    st.markdown("#### 5. 导入历史与待处理差异")
    hist = [dict(r) for r in conn.execute(
        "SELECT id, source_name, source_kind, status, total_rows, inserted_rows, skipped_existing, error_rows, created_at "
        "FROM import_batches ORDER BY id DESC LIMIT 20"
    ).fetchall()]
    _show_df(hist, empty="尚无导入批次记录。")
    issues = [dict(r) for r in conn.execute(
        "SELECT id, source_name, table_name, row_no, field, code, message, suggestion, status, created_at "
        "FROM import_issues WHERE status='待修正' ORDER BY id DESC LIMIT 20"
    ).fetchall()]
    _show_df(issues, empty="没有待处理导入差异。")


# ---------------------------------------------------------------------- main
def main() -> None:
    st.set_page_config(page_title=APP_TITLE, page_icon="📦", layout="wide")
    st.markdown(_STYLE, unsafe_allow_html=True)
    query_page = st.query_params.get("page")
    if isinstance(query_page, list):
        query_page = query_page[0] if query_page else None
    query_page = _QUERY_PAGE_ALIASES.get(query_page, query_page)
    if query_page and query_page in PAGES and st.session_state.get("_query_page") != query_page:
        st.session_state["nav_page"] = query_page
        st.session_state["_query_page"] = query_page
    conn = connect(DB_PATH)
    try:
        ensure_demo_loaded(conn)
        options = sim_filter_options(conn)
        sandbox_rows = _sandbox_rows(conn)
        page, flt, sid = _sidebar(conn, options, sandbox_rows)
        _show_flash()
        if page == PAGE_OVERVIEW:
            page_overview(conn, flt, sid, options)
        elif page == PAGE_DECISION:
            page_decision(conn, flt, sid, options)
        elif page == PAGE_PROCUREMENT:
            page_procurement(conn, flt, sid, options)
        elif page == PAGE_ASSISTANT:
            page_assistant(conn, flt, sid, options)
        else:
            page_import(conn, flt, sid, options)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
