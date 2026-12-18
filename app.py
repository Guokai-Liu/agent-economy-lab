"""Agent Economy Lab - single-page, READ-ONLY replay viewer (M4).

    pip install -e ".[dev,ui]"
    streamlit run app.py

The page only reads experiments that were already saved (``examples/`` and the
local ``runs/``).  It never starts a simulation, never builds a model adapter,
never reads an API key and cannot spend money: any visitor can open it with zero
configuration.  All data shaping lives in ``economy/ui_data.py`` (unit-tested
without Streamlit); this file only lays it out.
"""

from __future__ import annotations

from html import escape

import pandas as pd
import streamlit as st

from economy.ui_data import (
    SKU_ZH,
    SYNTHETIC_NOTICE,
    day_detail,
    default_day,
    discover_experiments,
    display_path,
    eval_episode_options,
    eval_overview,
    fmt_signed,
    fmt_yuan,
    group_experiments,
    load_day_records,
    load_episode,
    load_eval,
    path_signature,
    quick_days,
    summary_rows,
    timeline,
)

st.set_page_config(page_title="Agent Economy Lab", page_icon="🍙", layout="wide")

VIEW_OVERVIEW, VIEW_EPISODE = "批量评测总览", "单局逐日回放"
SKUS = ("onigiri", "bread", "water")


# ------------------------------------------------------------------ cached loads
@st.cache_data(show_spinner=False)
def _episode(path: str, sig: tuple):
    return load_episode(path)


@st.cache_data(show_spinner=False)
def _eval(path: str, sig: tuple):
    return load_eval(path)


@st.cache_data(show_spinner=False)
def _overview(path: str, sig: tuple):
    return eval_overview(load_eval(path))


@st.cache_data(show_spinner=False)
def _records(path: str, sig: tuple, base: str, target: str):
    return load_day_records(path, base, target)


def _ep(path):
    return _episode(str(path), path_signature(path))  # accepts a Path or a str


# --------------------------------------------------------------------- callbacks
def _set_day(day: int) -> None:
    st.session_state["day"] = day


def _go_episode(ep_key: str, idx: int, ep_path: str, day: int | None) -> None:
    """Jump from the batch overview into one episode (and optionally one day)."""
    st.session_state["view"] = VIEW_EPISODE
    st.session_state[ep_key] = idx
    st.session_state["_last_ep"] = ep_path
    st.session_state["day"] = day if day is not None else default_day(_ep(ep_path))


# ------------------------------------------------------------------- small helpers
def _pct(x) -> str:
    return "N/A" if x is None else f"{x * 100:.2f}%"


def _strat_key(prefix: str, names) -> str:
    return f"{prefix}_{''.join(names)}"


def _header(badge) -> None:
    st.markdown("""
<style>
.block-container {padding-top: 3.5rem;}
.lab-top {display:flex; align-items:center; gap:14px; flex-wrap:wrap;}
.lab-top strong {font-size:1.65rem; letter-spacing:-.8px;}
.lab-top span {color:#126257; background:#e3f4ee; padding:4px 11px;
               border-radius:6px; font-size:.82rem; font-weight:600;}
.lab-card {background:#102f34; color:#fff; padding:23px 27px; border-radius:16px;}
.lab-card small {font:600 .8rem monospace; letter-spacing:.05em; color:#9bdfcc;}
.lab-title {font-size:1.35rem; font-weight:650; margin:8px 0 4px;}
.lab-card .lab-sub {font-size:.9rem; color:#c2d9dc;}
.lab-nums {display:grid; grid-template-columns:repeat(auto-fit,minmax(145px,1fr));
           gap:16px; margin-top:18px; border-top:1px solid #486268; padding-top:16px;}
.lab-nums b {display:block; font-size:1.6rem; color:#f5d39d; font-variant-numeric:tabular-nums;}
.lab-nums span {font-size:.84rem; color:#e3eeee;}
</style>
<div class="lab-top"><strong>Agent Economy Lab</strong><span>校园便利店 · 补货回放</span></div>
""", unsafe_allow_html=True)
    if badge.kind == "unknown":
        st.error(badge.headline)
    else:
        st.markdown(f"**合成数据**　/　{badge.headline}")
    with st.expander("实验口径与数据来源"):
        st.write(SYNTHETIC_NOTICE)
        st.write(badge.detail)
        st.write("A 按历史销量补货，B 加入校园公告，C 通过工具调用提交订单。回放只读，模型下单时看不到次日结果。")


def _decision_summary(ep, day, base, target, detail) -> None:
    """Compare saved daily rows, including the outcomes unavailable at order time."""
    if base == target:
        st.info("选择两种不同策略，可对照订单与次日销售。")
        return
    if day == ep.days:
        st.info("今天是最后一个营业日，只结算销售，不再为明天订货。")
        return
    today = [ep.rows[n][day] for n in (base, target)]
    tomorrow = [ep.rows[n][day + 1] for n in (base, target)]

    def diff(rows, key):
        return rows[1][key] - rows[0][key]

    def change(key):
        return sum(diff(tomorrow, f"{sku}_{key}") for sku in SKUS)

    metrics = [
        ("今日采购支出", fmt_signed(diff(today, "order_cost_cents"))),
        ("次日销售收入", fmt_signed(diff(tomorrow, "revenue_cents"))),
        ("次日缺货", f"{change('unmet'):+d} 件"),
        ("次日报废", f"{change('expired'):+d} 件"),
    ]
    items = "".join(f"<div><span>{label}</span><b>{value}</b></div>" for label, value in metrics)
    titles = " · ".join(a["title"] for a in detail["new_announcements"])
    title = escape(titles or "今天没有新公告")
    st.markdown(f"""
<div class="lab-card">
<small>DAY {day:02d} → {day + 1:02d}　 /　 {escape(target)} − {escape(base)}</small>
<div class="lab-title">{title}</div>
<div class="lab-sub">第 {day} 天早晨下单，次日到货。以下差值均为策略 {escape(target)} 减去策略 {escape(base)}。</div>
<div class="lab-nums">{items}</div>
</div>""", unsafe_allow_html=True)
    st.caption("次日结果也受此前库存影响。采购和销售分属两个营业日，不能直接相减当作单笔利润。")
    order_rows = []
    for sku in SKUS:
        row = {"商品": SKU_ZH[sku]}
        for field, label, rows in [("ordered_for_next_day", "今日订货", today),
                                   ("sold", "次日售出", tomorrow), ("unmet", "次日缺货", tomorrow),
                                   ("expired", "次日报废", tomorrow)]:
            row[f"{label}  {base} / {target}"] = "  /  ".join(str(r[f"{sku}_{field}"]) for r in rows)
        order_rows.append(row)
    st.dataframe(pd.DataFrame(order_rows), hide_index=True, width="stretch")


# ------------------------------------------------------------------------ sidebar
def _sidebar():
    st.sidebar.header("选择实验")
    refs = discover_experiments()
    if not refs:
        st.sidebar.info("没有找到已保存的实验。请先运行 `python -m economy run ...` 或查看仓库自带的 `examples/`。")
        return None
    groups = group_experiments(refs)
    group = st.sidebar.radio("来源", list(groups), key="grp", help="examples/ 为仓库自带的离线样本；runs/ 为你本地跑出的结果")
    options = {r.key: r for r in groups[group]}
    keys = list(options)
    pref = next((i for i, k in enumerate(keys) if "demo_seed42_days30" in k), 0)
    key = st.sidebar.selectbox("已保存的实验", keys, index=pref, key=f"exp_{group}",
                               format_func=lambda k: f"{options[k].name}  ·  {options[k].kind_label}")
    ref = options[key]
    st.sidebar.caption(f"路径：`{display_path(ref.path)}`")

    sel: dict = {"ref": ref}
    if ref.kind == "eval":
        sig = path_signature(ref.path)
        ov = _overview(str(ref.path), sig)
        opts = eval_episode_options(_eval(str(ref.path), sig))
        view = st.sidebar.radio("视图", [VIEW_OVERVIEW, VIEW_EPISODE], key="view")
        wt = ov["worst"]
        ep_key = f"ep_idx::{ref.key}"
        worst_idx = opts.index(next(o for o in opts if o["row"] == wt["row"]))
        st.sidebar.button("🎯 一键定位最差一局", width="stretch", key="btn_worst", on_click=_go_episode,
                          args=(ep_key, worst_idx, str(wt["episode_path"]), wt["day"]),
                          help="按 C−B 最低定位；若 C 从未比 B 更差，则落在该局的默认日期")
        sel.update(ov=ov, opts=opts, view=view, ep_key=ep_key, worst_idx=worst_idx)
        if view == VIEW_OVERVIEW:
            sel["badge"] = ov["badge"]
            sel["mode"] = "overview"
            return sel
        idx = st.sidebar.selectbox("选择单局", list(range(len(opts))), key=ep_key, format_func=lambda i: opts[i]["label"])
        ep_path = opts[idx]["path"]
    else:
        ep_path = ref.path

    ep = _ep(ep_path)
    if st.session_state.get("_last_ep") != str(ep_path):
        st.session_state["_last_ep"] = str(ep_path)
        st.session_state["day"] = default_day(ep)
    st.session_state["day"] = min(max(1, int(st.session_state.get("day", 1))), max(1, ep.days))

    demo = ref.name == "demo_seed42_days30_mock"
    base_default, target_default = ("A", "B") if demo else ("B", "C")
    labels = {"A": "A　历史规则", "B": "B　公告规则", "C": "C　工具型 Agent"}

    def choose(label, default, fallback):
        return st.sidebar.selectbox(label, ep.strategies,
                                    index=ep.strategies.index(default) if default in ep.strategies else fallback,
                                    format_func=lambda name: labels.get(name, name), key=f"{label}::{ref.key}")

    base = choose("对比基准", base_default, 0)
    target = choose("对比对象", target_default, len(ep.strategies) - 1)
    names = st.sidebar.multiselect("详细回放展示策略", ep.strategies, default=ep.strategies,
                                   key=_strat_key("strats", ep.strategies)) or list(ep.strategies)

    if ep.days > 1:
        st.sidebar.slider("查看日期（第几天）", 1, ep.days, key="day")
    shortcuts = [2, 4] if ref.name == "demo_seed42_days10_fault" and ep.days >= 4 else quick_days(ep)
    if shortcuts:
        st.sidebar.caption("关键日期")
        for col, d in zip(st.sidebar.columns(len(shortcuts)), shortcuts):
            col.button(f"第{d}天", key=f"quick_{d}", on_click=_set_day, args=(d,), width="stretch")
    records = _records(str(ep_path), path_signature(ep_path), base, target) if base != target else {}
    adverse = {d: r["diff"]["net_cashflow_cents"] for d, r in records.items() if r["diff"]["net_cashflow_cents"] < 0}
    worst_day = min(adverse, key=lambda d: (adverse[d], d)) if adverse else None
    st.sidebar.button(f"📉 跳到 {target}−{base} 最不利分歧日", key="btn_worst_day", on_click=_set_day, args=(worst_day or 1,),
                      disabled=worst_day is None, width="stretch",
                      help="当日净现金流差(target−base)最小的一天；没有不利日时按钮不可用")
    st.sidebar.caption("🔒 只读回放：本页不会发起任何模型请求，无需密钥，不产生费用。")
    sel.update(mode="episode", ep=ep, ep_path=ep_path, names=names, base=base, target=target, records=records,
               day=st.session_state["day"], badge=ep.badge)
    return sel


# ------------------------------------------------------------------- tables / charts
def _store_table(rows) -> pd.DataFrame:
    return pd.DataFrame([{
        "策略": r["label"], "净收益(期末现金−初始现金)": fmt_yuan(r["net_profit_cents"]), "期末现金": fmt_yuan(r["final_cash_cents"]),
        "未满足率": _pct(r["unmet_rate"]), "过期率": _pct(r["expired_rate"]),
        "期末剩货": f"{r['terminal_inventory_units']} 件 / {fmt_yuan(r['terminal_inventory_cost_cents'])}", "被拒订单": str(r["rejected_orders"]),
    } for r in rows])


def _model_table(rows) -> pd.DataFrame:
    out = []
    for r in rows:
        if not r["has_model"]:
            out.append({"策略": r["label"], "请求数": "—", "tokens": "—", "API 成本(USD)": "—", "回退天数": "—", "回退率": "N/A（规则策略）"})
            continue
        cost = "null（未设置单价或为 Mock）" if r["api_cost_usd"] is None else f"${r['api_cost_usd']:g}"
        out.append({"策略": r["label"], "请求数": str(r["requests"]), "tokens": f"{r['total_tokens']}{'（估算）' if r['tokens_estimated'] else ''}",
                    "API 成本(USD)": cost, "回退天数": str(r["fallback_days"]), "回退率": _pct(r["fallback_rate"])})
    return pd.DataFrame(out)


def _series(ep, key: str, names, scale: float = 1.0) -> pd.DataFrame:
    data, days = {}, []
    for n in names:
        tl = timeline(ep, n)
        days = [t["day"] for t in tl]
        data[n] = [t[key] / scale for t in tl]
    return pd.DataFrame(data, index=pd.Index(days, name="day"))


# ------------------------------------------------------------------ episode view
def _episode_overview(ep, names) -> None:
    st.subheader(f"{ep.scenario} · seed {ep.seed} · {ep.days} 天")
    rows = [r for r in summary_rows(ep) if r["strategy"] in names]
    all_rows = {r["strategy"]: r for r in summary_rows(ep)}
    st.markdown("##### ① 核心 KPI（虚拟经营现金）")
    for col, r in zip(st.columns(len(rows)), rows):
        ref = all_rows.get("B")
        delta, color = None, "normal"
        if ref is not None and r["strategy"] != "B":
            diff = r["net_profit_cents"] - ref["net_profit_cents"]
            delta, color = (fmt_signed(diff), "normal") if diff else ("与 B 持平", "off")
        col.metric(r["label"], fmt_yuan(r["net_profit_cents"]), delta=delta, delta_color=color)
    st.caption("净收益 = 期末现金 − 初始现金（已含全部采购支出，报废与期末剩货不再二次扣减）。")
    st.dataframe(_store_table(rows), hide_index=True, width="stretch")
    st.markdown("**模型 / API 开销**（与虚拟经营现金严格分列；规则策略没有模型调用）")
    st.dataframe(_model_table(rows), hide_index=True, width="stretch")

    st.markdown("##### ② 趋势（评测端数据）")
    t_cash, t_unmet, t_exp = st.tabs(["现金（元）", "缺货（件/天）", "报废（件/天）"])
    with t_cash:
        st.line_chart(_series(ep, "cash_close_cents", names, 100.0))
    with t_unmet:
        st.line_chart(_series(ep, "unmet_units", names))
    with t_exp:
        st.line_chart(_series(ep, "expired_units", names))
    if len(names) > 1:
        st.caption("线条重合表示这些策略当天账面相同。")


def _inv_table(batches) -> pd.DataFrame:
    return pd.DataFrame([{"商品": SKU_ZH.get(b["sku"], b["sku"]), "件数": str(b["units"]), "到货日": str(b["received_day"]),
                          "最后可售日": str(b["expiry_day"])} for b in batches])


def _agent_panel(name: str, v: dict) -> None:
    a = v["agent"]
    state = "✅ 采用模型订单" if not a["fallback"] else f"⚠️ 回退到 B（{a['fallback_reason']}）"
    st.markdown(
        f"**策略 {name}** · `{a['agent_mode']}` · is_real_model=`{str(a['is_real_model']).lower()}` · model_id=`{a['model_id']}` · "
        f"prompt=`{a['prompt_version']}` · 请求 {a['requests_used_today']} 次 · 纠错={'是' if a['correction_used'] else '否'} · {state}"
    )
    if not a["is_real_model"]:
        st.caption("⚠ 离线模拟响应，不计入真实模型成绩")
    icons = {"ok": "✅", "fail": "❌", "info": "💬"}
    for s in a["steps"]:
        st.markdown(f"{icons.get(s['status'], '•')} **{s['title']}**")
        if s["text"]:
            st.text(s["text"])
    with st.expander(f"策略 {name}：工具调用原始参数与返回（JSON）"):
        if not a["tool_calls"]:
            st.caption("当天没有工具调用")
        for c in a["tool_calls"]:
            st.markdown(f"请求 {c['request_index']} · `{c['name']}` 参数")
            st.json(c["arguments"])
            st.markdown("返回")
            st.json(c["result"], expanded=False)


def _compare_panel(d: dict) -> None:
    base, target, c = d["base"], d["target"], d["comparison"]
    st.markdown(f"##### ⑤ 逐项差异（{target} − {base}）")
    if c is None:
        st.caption("所选的 base / target 没有可用的对比记录（需要两个不同的策略）。")
        return
    st.dataframe(pd.DataFrame([{
        "商品": SKU_ZH.get(s, s), f"{base} 下单": str(c["order_base"][s]), f"{target} 下单": str(c["order_target"][s]),
        "差异": f"{c['order_diff'][s]:+d}" if c["order_diff"][s] else "0",
    } for s in SKUS]), hide_index=True, width="stretch")
    diff = c["diff"]
    cols = st.columns(5)
    cols[0].metric("当日净现金流差", fmt_signed(diff["net_cashflow_cents"]))
    cols[1].metric("收入差", fmt_signed(diff["revenue_cents"]))
    cols[2].metric("采购差", fmt_signed(diff["order_cost_cents"]))
    cols[3].metric("缺货差(件)", f"{diff['unmet_units']:+d}" if diff["unmet_units"] else "0")
    cols[4].metric("报废差(件)", f"{diff['expired_units']:+d}" if diff["expired_units"] else "0")
    nxt = c["next_day"]
    if nxt is not None:
        st.markdown(
            f"**次日（第 {nxt['day']} 天）后果差**：收入 {fmt_signed(nxt['revenue_cents'])} · 采购 {fmt_signed(nxt['order_cost_cents'])} · "
            f"净现金流 {fmt_signed(nxt['net_cashflow_cents'])} · 缺货 {nxt['unmet_units']:+d} 件 · 报废 {nxt['expired_units']:+d} 件"
        )
    st.caption("当日净现金流同时受当日采购与前几日库存影响：多订货的那天常为负，卖出去的次日常为正——请连同次日差一起读。")


def _day_panel(day, names, d) -> None:
    st.subheader(f"第 {day} 天 {d['weekday']} · 决策回放")


    st.markdown("##### ① 当时可见的公告（只含 id / 发布日 / 标题 / 正文 / 撤回引用）")
    new_ids = {a["id"] for a in d["new_announcements"]}
    if not d["visible_announcements"]:
        st.caption("尚无已发布公告。")
    for a in d["visible_announcements"]:
        retr = f" · 撤回 `{a['retracts_id']}`" if a.get("retracts_id") else ""
        today = " · 🆕 今日发布" if a["id"] in new_ids else ""
        st.markdown(f"**{a['id']}** · 第 {a['published_day']} 天发布{retr}{today} · {a['title']}")
        st.caption(a["body"])

    st.markdown("##### ② 下单时的现金与库存批次")
    shown = [n for n in names if n in d["strategies"]]
    for col, n in zip(st.columns(len(shown)), shown):
        v = d["strategies"][n]
        with col:
            st.markdown(f"**{v['label']}**")
            if v["cash_before_cents"] is None:
                st.caption("当日无决策")
                continue
            st.caption(f"现金 {fmt_yuan(v['cash_before_cents'])} · 已有历史 {v['history_days']} 天")
            if v["inventory"]:
                st.dataframe(_inv_table(v["inventory"]), hide_index=True, width="stretch")
            else:
                st.caption("无库存")

    st.markdown("##### ③ 各策略的订单与依据（目标：明天）")
    orders = [n for n in shown if d["strategies"][n]["order"] is not None]
    if orders:
        table = [{"商品": SKU_ZH.get(s, s), **{n: str(d["strategies"][n]["order"][s]) for n in orders}} for s in SKUS]
        cost = {n: d["strategies"][n]["order_result"]["total_cost_cents"] if d["strategies"][n]["order_result"] else None for n in orders}
        table.append({"商品": "花费", **{n: "—" if cost[n] is None else fmt_yuan(cost[n]) for n in orders}})
        table.append({"商品": "是否被接受", **{n: "是" if (d["strategies"][n]["order_result"] or {}).get("accepted") else "否" for n in orders}})
        st.dataframe(pd.DataFrame(table), hide_index=True, width="stretch")
        for n in orders:
            v = d["strategies"][n]
            with st.expander(f"策略 {n} 的依据 / 引用公告：{', '.join(v['cited_announcement_ids']) or '无'}"):
                st.text(v["rationale"] or "")
    elif not d["is_last_day"]:
        st.caption("所选策略当天没有下单。")

    agents = [(n, d["strategies"][n]) for n in shown if d["strategies"][n]["agent"] is not None]
    if agents:
        st.markdown("##### ④ 策略 C 的工具调用 → 校验 → 纠错 / 回退")
        for n, v in agents:
            _agent_panel(n, v)

    _compare_panel(d)

    st.markdown("##### ⑥ 当日结果（评测端：揭晓后的真实需求与销售）")
    cols = st.columns(len(shown))
    for col, n in zip(cols, shown):
        v = d["strategies"][n]
        with col:
            st.markdown(f"**{v['label']}**")
            o = v["outcome"]
            if o is None:
                st.caption("无记录")
                continue
            st.dataframe(pd.DataFrame([{
                "商品": SKU_ZH.get(s, s), "需求": str(x["demand"]), "售出": str(x["sold"]), "缺货": str(x["unmet"]),
                "报废": str(x["expired"]), "日终余": str(x["closing_units"]),
            } for s, x in o["per_sku"].items()]), hide_index=True, width="stretch")
            st.caption(f"收入 {fmt_yuan(o['revenue_cents'])} · 采购 {fmt_yuan(o['order_cost_cents'])} · 日终现金 {fmt_yuan(o['cash_close_cents'])}")


# -------------------------------------------------------------------- eval view
def _eval_overview(ov, sel) -> None:
    st.subheader(f"批量评测 · {ov['suite']}" + (f" · {ov['run_tag']}" if ov["run_tag"] else ""))
    if ov["frozen_suite_complete"] is False:
        st.warning("这不是完整的冻结评测集（自定义情景 / 种子 / 天数子集），仅作试跑或成本核算。")
    k = st.columns(4)
    k[0].metric("局数", ov["episodes"])
    mean = ov["c_minus_b_mean_cents"]
    k[1].metric("C−B 均值", "—" if mean is None else fmt_signed(round(mean)))
    k[2].metric("C 对 B 胜 / 平 / 负", f"{ov['wins']} / {ov['ties']} / {ov['losses']}")
    k[3].metric("整体回退率", _pct(ov["fallback_rate"]))
    st.caption("胜 = C 净收益 > B；系统口径为 **Agent+回退**（回退日按 B 的订单计入 C）。表中展示全部局，不隐藏输的局。")

    st.markdown("##### ① 全量明细（每局一行）")
    rows = ov["rows"]
    st.dataframe(pd.DataFrame([{
        "情景": r["scenario"], "种子": str(r["seed"]), "A 净收益": fmt_yuan(r["a_net_profit_cents"]) if r["a_net_profit_cents"] is not None else "—",
        "B 净收益": fmt_yuan(r["b_net_profit_cents"]), "C 净收益": fmt_yuan(r["c_net_profit_cents"]),
        "C−B": fmt_signed(r["c_minus_b_cents"]), "C−A": fmt_signed(r["c_minus_a_cents"]),
        "未满足率 A/B/C": f"{_pct(r['a_unmet_rate'])} / {_pct(r['b_unmet_rate'])} / {_pct(r['c_unmet_rate'])}",
        "过期率 A/B/C": f"{_pct(r['a_expired_rate'])} / {_pct(r['b_expired_rate'])} / {_pct(r['c_expired_rate'])}",
        "C 回退天数": str(r["c_fallback_days"]), "C 请求数": str(r["c_requests"]),
    } for r in rows]), hide_index=True, width="stretch")

    st.markdown("##### ② 按情景统计（C−B）")
    st.dataframe(pd.DataFrame([{
        "情景": g["scenario"], "局数": str(g["episodes"]), "C−B 全部": ", ".join(fmt_signed(x) for x in g["c_minus_b_all_cents"]),
        "均值": fmt_signed(round(g["c_minus_b_mean_cents"])) if g["c_minus_b_mean_cents"] is not None else "—",
        "胜/平/负": f"{g['wins']}/{g['ties']}/{g['losses']}", "最差种子": f"{g['worst_seed']}（{fmt_signed(g['worst_c_minus_b_cents'])}）",
    } for g in ov["by_scenario"]]), hide_index=True, width="stretch")

    st.markdown("##### ③ 每局 C−B（元）")
    labels = [f"{r['scenario']}·{r['seed']}" for r in rows]
    st.bar_chart(pd.DataFrame({"C−B（元）": [r["c_minus_b_cents"] / 100 for r in rows]}, index=pd.Index(labels, name="局")))
    st.text("C−B 全部（分）：" + str(ov["c_minus_b_all_cents"]))

    st.markdown("##### ④ 最差一局（按 C−B 最低）")
    wt = ov["worst"]
    w = wt["row"]
    st.markdown(f"**{w['scenario']} · seed {w['seed']}** · C−B = **{fmt_signed(w['c_minus_b_cents'])}**")
    if wt["top_days"]:
        st.dataframe(pd.DataFrame([{
            "日": str(r["day"]), "净现金流差": fmt_signed(r["diff"]["net_cashflow_cents"]), "收入差": fmt_signed(r["diff"]["revenue_cents"]),
            "采购差": fmt_signed(r["diff"]["order_cost_cents"]), "缺货差(件)": f"{r['diff']['unmet_units']:+d}", "报废差(件)": f"{r['diff']['expired_units']:+d}",
            "下单差异 C−B": " ".join(f"{SKU_ZH.get(s, s)}{v:+d}" for s, v in r["order_diff"].items() if v) or "无",
        } for r in wt["top_days"]]), hide_index=True, width="stretch")
    else:
        st.info("该局没有 C 相对 B 现金流更差的日子。")
    cmds = ov["worst_commands"]
    if cmds.get("replay"):
        st.code("\n".join(c for c in (cmds["replay"], cmds["inspect"]) if c), language="bash")
    st.button("➡️ 查看该局逐日回放与分歧表", key="btn_open_worst", on_click=_go_episode,
              args=(sel["ep_key"], sel["worst_idx"], str(wt["episode_path"]), wt["day"]))

    st.markdown("##### ⑤ 模型 / API 开销与回退（与虚拟现金分列）")
    api = ov["model_api"]
    cost = "null（未设置单价或为 Mock）" if api.get("total_api_cost_usd") is None else f"${api['total_api_cost_usd']:g}"
    lat = api.get("latency") or {}
    latency_text = (
        f"{lat['count']}/{api.get('total_requests')} 次请求已计时；均值 {lat['mean_ms']} ms，"
        f"p50 {lat['p50_ms']} ms，p95 {lat['p95_ms']} ms，最大 {lat['max_ms']} ms"
        if lat.get("count") else "无已计时记录（超时 / API 错误没有 latency_ms）"
    )
    st.markdown(
        f"- 请求数：{api.get('total_requests')}（整批上限 {api.get('max_requests')}）\n"
        f"- tokens：{api.get('total_tokens')}{'（估算）' if api.get('tokens_estimated') else ''}\n- API 成本(USD)：{cost}\n"
        f"- 请求延迟：{latency_text}\n"
        f"- 回退：{ov['fallback_days']}/{ov['decision_days']} 个决策日；原因 `{ov['fallback_reasons']}`"
    )
    st.caption(ov["disclaimer"])


# ------------------------------------------------------------------------ main
def main() -> None:
    sel = _sidebar()
    if sel is None:
        st.title("🍙 Agent Economy Lab")
        st.warning(f"**【合成数据声明】** {SYNTHETIC_NOTICE}")
        st.info("没有找到已保存的实验：请把实验目录放进 `examples/` 或先运行 `python -m economy run ...`。")
        st.stop()
    _header(sel["badge"])
    if sel["mode"] == "overview":
        _eval_overview(sel["ov"], sel)
        return
    ep = sel["ep"]
    day, base, target = sel["day"], sel["base"], sel["target"]
    detail = day_detail(ep, day, sel["names"], base, target, sel["records"])
    _decision_summary(ep, day, base, target, detail)
    with st.expander(f"整局收益、模型开销与趋势　·　{ep.scenario} / seed {ep.seed} / {ep.days} 天"):
        _episode_overview(ep, sel["names"])
    _day_panel(day, sel["names"], detail)
    st.divider()
    st.caption("只读回放 · 合成数据 · 不含任何密钥。图表与表格来自已保存的 daily.csv / replay.jsonl / summary.json。")


main()
