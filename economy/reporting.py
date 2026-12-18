"""Output writers (daily CSV, replay JSONL, summary JSON), console table and
the day-range replay viewer.  Output is fully deterministic: no timestamps, no
absolute paths, stable key order."""

from __future__ import annotations

import csv
import json
import unicodedata
from pathlib import Path
from typing import Sequence

from economy.agent_report import latency_stats
from economy.config import WEEKDAY_NAMES, StoreRules
from economy.money import fmt_yuan
from economy.runner import EpisodeResult
from economy.world import World


# ----------------------------------------------------------------- daily CSV
def _csv_header(rules: StoreRules) -> list[str]:
    head = [
        "scenario", "seed", "strategy", "day", "weekday", "is_weekend",
        "cash_open_cents", "order_status", "order_cost_cents", "revenue_cents", "cash_close_cents",
        "cash_check",
    ]
    for s in rules.sku_ids:
        head += [f"{s}_{c}" for c in (
            "demand", "available", "sold", "unmet", "received", "expired",
            "ordered_for_next_day", "closing", "terminal",
        )]
    head += ["expired_cost_cents", "terminal_cost_cents"]
    return head


def write_daily_csv(path: Path, world: World, episodes: Sequence[EpisodeResult], rules: StoreRules) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(_csv_header(rules))
        for ep in episodes:
            for d in ep.days:
                if not d.order_attempts:
                    status = "none"
                elif all(a.accepted for a in d.order_attempts):
                    status = "accepted"
                else:
                    status = "rejected:" + "|".join(r for a in d.order_attempts for r in a.reasons)
                row = [
                    world.name, world.seed, ep.strategy, d.day, WEEKDAY_NAMES[d.weekday], int(d.is_weekend),
                    d.cash_open_cents, status, d.order_cost_cents, d.revenue_cents, d.cash_close_cents,
                    # engine raises InvariantError if this identity fails, so a written row is a passed row
                    "ok" if d.cash_close_cents == d.cash_open_cents - d.order_cost_cents + d.revenue_cents else "FAIL",
                ]
                for s in rules.sku_ids:
                    r = d.per_sku[s]
                    row += [r.demand, r.available, r.sold, r.unmet, r.received, r.expired,
                            r.ordered_units, r.closing_units, r.terminal_units]
                row += [
                    sum(r.expired_cost_cents for r in d.per_sku.values()),
                    sum(r.terminal_cost_cents for r in d.per_sku.values()),
                ]
                w.writerow(row)


# --------------------------------------------------------------- replay JSONL
def _dump(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def write_replay_jsonl(path: Path, world: World, episodes: Sequence[EpisodeResult]) -> None:
    by_strategy = {ep.strategy: ep for ep in episodes}
    meta: dict = {
        "type": "run_meta", "scenario": world.name, "seed": world.seed,
        "days": world.horizon_days, "strategies": [ep.strategy for ep in episodes],
        "note": "synthetic data; amounts in integer cents",
    }
    agents = {ep.strategy: ep.agent.model_dump(mode="json") for ep in episodes if ep.agent is not None}
    if agents:  # M2: explicit mock/live labelling, kept out of A/B-only runs so their format is unchanged
        meta["agent"] = agents
    lines: list[str] = [
        _dump(meta),
        _dump({
            "type": "world_truth", "visibility": "evaluator_only",
            "note": "ground truth kept private from strategies (D-01); shown here for post-hoc review only",
            "events": [e.model_dump(mode="json") for e in world.events],
        }),
    ]
    for day in range(1, world.horizon_days + 1):
        for a in world.announcements:
            if a.published_day == day:
                lines.append(_dump({"type": "announcement", "day": day, "announcement": a.model_dump(mode="json")}))
        for name, ep in by_strategy.items():
            for dec in ep.decisions:
                if dec.day == day:
                    event = {
                        "type": "decision", "day": day, "strategy": name,
                        "snapshot": dec.snapshot.model_dump(mode="json"),
                        "proposal": dec.proposal.model_dump(mode="json") if dec.proposal else None,
                        "order_result": dec.result.model_dump(mode="json") if dec.result else None,
                    }
                    tr = dec.proposal.trace if dec.proposal else {}
                    if tr.get("agent"):
                        event.update(
                            agent_mode=tr["agent_mode"], is_real_model=tr["is_real_model"],
                            fallback=tr["fallback"], fallback_reason=tr["fallback_reason"],
                        )
                    lines.append(_dump(event))
            res = ep.days[day - 1]
            lines.append(_dump({
                "type": "day_result", "day": day, "strategy": name,
                "visibility": "evaluator_only", "result": res.model_dump(mode="json"),
            }))
    for name, ep in by_strategy.items():
        lines.append(_dump({"type": "summary", "strategy": name, "summary": ep.summary.model_dump(mode="json")}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_summary_json(path: Path, world: World, episodes: Sequence[EpisodeResult]) -> None:
    obj = {
        "scenario": world.name, "seed": world.seed, "days": world.horizon_days,
        "net_profit_definition": "final cash - initial cash (all purchases already inside; nothing deducted twice)",
        "strategies": {ep.strategy: ep.summary.model_dump(mode="json") for ep in episodes},
    }
    agents = {ep.strategy: ep.agent.model_dump(mode="json") for ep in episodes if ep.agent is not None}
    if agents:
        # model/API figures live apart from the virtual store cash on purpose
        obj["agent"] = agents
        obj["not_applicable_to_rule_strategies"] = {
            "strategies": [ep.strategy for ep in episodes if ep.agent is None],
            "fields": ["model_api_cost", "fallback_rate"],
        }
    else:
        obj["not_applicable_in_m1"] = ["model_api_cost", "fallback_rate"]
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- console view
def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _pad(s: str, w: int) -> str:
    return s + " " * max(0, w - _width(s))


def _pct(x: float | None) -> str:
    return "N/A" if x is None else f"{x * 100:.2f}%"


def _header(ep: EpisodeResult) -> str:
    return f"策略 {ep.strategy}" if ep.agent is None else f"策略 {ep.strategy}({ep.agent.agent_mode})"


def _model_cell(ep: EpisodeResult, mixed: bool) -> str:
    if ep.agent is None:
        return "N/A(规则策略)" if mixed else "N/A(M1无模型)"
    a = ep.agent
    cost = "null" if a.estimated_api_cost_usd is None else f"${a.estimated_api_cost_usd:g}"
    return f"{cost} / {_pct(a.fallback_rate)}"


def format_agent_block(episodes: Sequence[EpisodeResult]) -> str:
    """Prominent mock/live labelling for every agent strategy in the run."""
    out: list[str] = []
    for ep in episodes:
        a = ep.agent
        if a is None:
            continue
        cost = "null" if a.estimated_api_cost_usd is None else f"{a.estimated_api_cost_usd:g}"
        est = "(估算)" if a.tokens_estimated else ""
        out.append(f"策略 {ep.strategy} 智能体信息 —— 与虚拟经营现金分列:")
        out.append(f"  agent_mode={a.agent_mode} | is_real_model={str(a.is_real_model).lower()} | model_id={a.model_id} | prompt_version={a.prompt_version}")
        out.append(f"  total_requests={a.total_requests}/{a.max_requests}(每日上限{a.max_requests_per_day}) | total_tokens={a.total_tokens}{est} | estimated_api_cost_usd={cost}")
        samples = [
            r.get("latency_ms")
            for d in ep.decisions
            if d.proposal is not None
            for r in d.proposal.trace.get("requests", [])
        ]
        lat = latency_stats(samples)
        if lat["count"]:
            out.append(
                f"  latency_ms: timed={lat['count']}/{a.total_requests} mean={lat['mean_ms']} "
                f"p50={lat['p50_ms']} p95={lat['p95_ms']} p99={lat['p99_ms']} max={lat['max_ms']} "
                f"total={lat['total_ms']} (null latency excluded)"
            )
        else:
            out.append("  latency_ms: no timed requests (null latency excluded)")
        out.append(f"  fallback_days={a.fallback_days}/{a.decision_days} | fallback_rate={_pct(a.fallback_rate)} | fallback_reasons={json.dumps(a.fallback_reasons, ensure_ascii=False)}")
        out.append(f"  纠错使用 {a.corrections_used} 次, 成功 {a.corrections_succeeded} 次")
        out.append(("⚠ " if not a.is_real_model else "ℹ ") + a.notice)
    return "\n".join(out)


def format_summary_table(episodes: Sequence[EpisodeResult]) -> str:
    sums = [ep.summary for ep in episodes]
    mixed = any(ep.agent is not None for ep in episodes)
    rows: list[tuple[str, list[str]]] = [
        ("模拟经营净收益(期末现金-初始现金)", [fmt_yuan(s.net_profit_cents) for s in sums]),
        ("期末现金", [fmt_yuan(s.final_cash_cents) for s in sums]),
        ("销售收入", [fmt_yuan(s.revenue_cents) for s in sums]),
        ("采购支出(含第0天)", [fmt_yuan(s.purchases_cents) for s in sums]),
        ("总需求(件)", [str(s.demand_units) for s in sums]),
        ("未满足(件)", [str(s.unmet_units) for s in sums]),
        ("未满足率(未满足/总需求)", [_pct(s.unmet_rate) for s in sums]),
        ("到货(件)", [str(s.received_units) for s in sums]),
        ("过期报废(件)expired_units", [str(s.expired_units) for s in sums]),
        ("过期率(过期/到货)", [_pct(s.expired_rate) for s in sums]),
        ("过期报废成本(已含于采购)", [fmt_yuan(s.expired_cost_cents) for s in sums]),
        ("期末剩余 terminal_inventory_units", [str(s.terminal_inventory_units) for s in sums]),
        ("期末剩余 terminal_inventory_cost", [fmt_yuan(s.terminal_inventory_cost_cents) for s in sums]),
        ("被拒订单数", [str(s.rejected_orders) for s in sums]),
        ("模型调用成本 / 回退率", [_model_cell(ep, mixed) for ep in episodes]),
    ]
    w0 = max(_width(r[0]) for r in rows) + 2
    wc = 18
    out = [_pad("指标", w0) + "".join(_pad(_header(ep), wc) for ep in episodes)]
    out.append("-" * (w0 + wc * len(sums)))
    for label, vals in rows:
        out.append(_pad(label, w0) + "".join(_pad(v, wc) for v in vals))
    return "\n".join(out)


# ------------------------------------------------------------ replay viewer
def load_replay(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _short(obj: object, limit: int = 160) -> str:
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _tool_summary(call: dict) -> str:
    res = call["result"]
    if "error" in res:
        return f"工具错误 {res['error']}: {res.get('detail', '')}"
    if call["name"] == "forecast_sales":
        eff = ",".join(f"{e['announcement_id']}({e['kind']}第{min(e['days'])}-{max(e['days'])}天)" for e in res["announcement_hints"]["effects"]) or "无"
        retracted = res["announcement_hints"]["retracted_announcement_ids"]
        extra = f"; 已撤回 {','.join(retracted)}" if retracted else ""
        if "reference_order" in res:
            return f"参考订货量 {_short(res['reference_order']['quantities'])}; 公告效应 {eff}{extra}"
        leftovers = {
            sku: row.get("projected_leftover_after_today_sales")
            for sku, row in res.get("per_sku", {}).items()
        }
        return f"公开预计结转 {_short(leftovers)}; 公告效应 {eff}{extra}"
    if call["name"] == "quote_order":
        reasons = f" reasons={res['reasons']}" if res["reasons"] else ""
        return f"valid={res['valid']}{reasons} 总成本 ¥{res['total_cost_yuan']} 剩余现金 ¥{res['cash_after_yuan']}"
    return _short(res)


def _render_agent(trace: dict, order_result: dict | None) -> list[str]:
    """Tool calls, validation failures / correction and fallback of strategy C."""
    mode = trace["agent_mode"]
    tokens = sum((r.get("usage") or {}).get("total_tokens", 0) for r in trace["requests"])
    est = any((r.get("usage") or {}).get("estimated") for r in trace["requests"])
    lines = [
        f"      [Agent] mode={mode} is_real_model={str(trace['is_real_model']).lower()} model={trace['model_id']} "
        f"prompt={trace['prompt_version']} 请求{trace['requests_used_today']}次 tokens={tokens}{'(估算)' if est else ''}"
        + ("  ⚠ 离线模拟响应,不计入真实模型成绩" if not trace["is_real_model"] else "")
    ]
    calls_by_req: dict[int, list[dict]] = {}
    for c in trace["tool_calls"]:
        calls_by_req.setdefault(c["request_index"], []).append(c)
    val_by_req = {v["request_index"]: v for v in trace["validation_attempts"]}
    for req in trace["requests"]:
        i = req["index"]
        lat = "-" if req.get("latency_ms") is None else f"{req['latency_ms']}ms"
        head = f"        请求{i} ({lat})"
        if req.get("outcome") in ("timeout", "api_error"):
            lines.append(f"{head}: ✗ {req['outcome']}: {req.get('error', '')}")
        elif req["outcome"] == "tool_calls":
            for c in calls_by_req.get(i, []):
                lines.append(f"{head}: 调用 {c['name']}({_short(c['arguments'], 100)}) → {_tool_summary(c)}")
        else:
            v = val_by_req.get(i)
            content = req["assistant"]["content"]
            lines.append(f"{head}: 最终回复 {_short(content, 140) if content else '(空)'}")
            if v and v["ok"]:
                lines.append("            ✓ 校验通过" + ("(纠错后修复)" if v["correction_attempt"] else ""))
            elif v:
                what = v["reasons"] or v["detail"]
                lines.append(f"            ✗ 校验失败[{v['error_type']}]: {what}"
                             + ("  → 纠错后仍不合规" if v["correction_attempt"] else "  → 发送纠错请求(仅此一次)"))
    if trace["fallback"]:
        fb = trace["final_order"]["quantities"]
        lines.append(f"        ⚠ 已回退到策略 B: fallback=true fallback_reason={trace['fallback_reason']}; 实际执行 B 订单 {_short(fb)}")
    else:
        lines.append(f"        ✓ 采用模型订单 fallback=false; 实际执行 {_short(trace['final_order']['quantities'])}")
    return lines


def render_replay(events: list[dict], first_day: int, last_day: int, strategies: Sequence[str] | None = None) -> str:
    names = {e["strategy"] for e in events if e["type"] == "decision"}
    wanted = [s for s in sorted(names) if not strategies or s in strategies]
    sku_zh = {"onigiri": "饭团", "bread": "面包", "water": "瓶装水"}
    out: list[str] = []
    for day in range(first_day, last_day + 1):
        wk = None
        for e in events:
            if e["type"] == "day_result" and e["day"] == day:
                wk = WEEKDAY_NAMES[e["result"]["weekday"]]
                break
        out.append(f"===== 第 {day} 天 {wk or ''} =====")
        for e in events:
            if e["type"] == "announcement" and e["day"] == day:
                a = e["announcement"]
                tail = f" [撤回 {a['retracts_id']}]" if a.get("retracts_id") else ""
                out.append(f"  [当日发布公告 {a['id']}]{tail} {a['title']} —— {a['body']}")
        for name in wanted:
            for e in events:
                if e["type"] == "decision" and e["day"] == day and e["strategy"] == name:
                    snap = e["snapshot"]
                    stock: dict[str, int] = {}
                    for b in snap["inventory"]:
                        stock[b["sku"]] = stock.get(b["sku"], 0) + b["units"]
                    stock_s = " ".join(f"{sku_zh.get(k, k)}{v}" for k, v in stock.items()) or "无"
                    ids = ",".join(a["id"] for a in snap["announcements"]) or "无"
                    out.append(f"  [策略 {name}] 当时所知: 现金 {fmt_yuan(snap['cash_cents'])}; 库存 {stock_s}; 可见公告 {ids}; 历史 {len(snap['sales_history'])} 天")
                    p, r = e["proposal"], e["order_result"]
                    if p is None:
                        out.append("      下单: 无")
                    else:
                        q = " / ".join(f"{sku_zh.get(k, k)} {v}" for k, v in p["quantities"].items())
                        ok = "已接受" if r and r["accepted"] else f"被拒 {r['reasons'] if r else ''}"
                        cost = fmt_yuan(r["total_cost_cents"]) if r else "-"
                        out.append(f"      下单(目标第{p['target_day']}天): {q}; 花费 {cost}; {ok}")
                        out.append(f"      依据: {p['rationale']}")
                        if p.get("trace", {}).get("agent"):
                            out.extend(_render_agent(p["trace"], r))
            for e in events:
                if e["type"] == "day_result" and e["day"] == day and e["strategy"] == name:
                    r = e["result"]
                    cells = []
                    for sku, v in r["per_sku"].items():
                        cells.append(
                            f"{sku_zh.get(sku, sku)}[需求{v['demand']} 售{v['sold']} 缺{v['unmet']} 报废{v['expired']} 余{v['closing_units']}]"
                        )
                    out.append(
                        f"      当日结果(评测端): {' '.join(cells)}; 收入 {fmt_yuan(r['revenue_cents'])}; 日终现金 {fmt_yuan(r['cash_close_cents'])}"
                    )
        out.append("")
    return "\n".join(out)
