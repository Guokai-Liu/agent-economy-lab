"""Strategy C - the tool-using agent (M2).

Per-day contract
----------------
* STATELESS ACROSS DAYS: every morning the conversation is rebuilt from scratch
  from that day's ObservationSnapshot and the public frozen table.  Nothing from
  earlier days is carried over, so context can never grow.
* At most ``MAX_REQUESTS_PER_DAY`` (3) model requests per day, including tool
  rounds and at most ONE correction after a failed validation; a global budget
  (``--max-requests``) caps the whole run.
* The final answer is one JSON object (target_day, quantities, cited ids,
  rationale).  Parse errors -> ``invalid_json``; schema errors -> ``schema_error``;
  business-rule errors come from the SAME ``validate_order`` the engine uses.
* ANY failure that cannot be repaired falls back to strategy B on the same
  snapshot and is logged with ``fallback: true`` + ``fallback_reason``.
  The model never writes the ledger: only the engine does.

This module only depends on public contracts (models, ordering, tools, llm,
strategy B); it never touches the engine / world / scenarios.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from economy.agent_report import AgentReport
from economy.config import WEEKDAY_NAMES, StoreRules, weekday_index
from economy.llm.base import (
    ChatRequest,
    ModelError,
    ModelTimeout,
    Usage,
    canonical_json,
    request_fingerprint,
)
from economy.llm.mock import MockAdapter
from economy.models import ObservationSnapshot, OrderProposal
from economy.money import fmt_yuan
from economy.ordering import validate_order
from economy.strategies.b_announcement import AnnouncementRuleStrategy
from economy.strategies.empirical import EMPIRICAL_MULTIPLIERS
from economy.tools import TOOL_DEFINITIONS, TOOL_DEFINITIONS_NO_REFERENCE, ToolBox

DEFAULT_PROMPT_VERSION = "c-v1"
PROMPT_VERSION = DEFAULT_PROMPT_VERSION  # kept for M2 callers
MAX_REQUESTS_PER_DAY = 3
DEFAULT_MAX_REQUESTS = 90
MAX_TOOL_CALLS_PER_RESPONSE = 4
RECENT_HISTORY_DAYS = 7

MOCK_NOTICE = "离线模拟响应，不计入真实模型成绩"
LIVE_NOTICE = "真实模型调用；单局单种子结果仅作探索，不代表统计显著"

SYSTEM_PROMPT = """你是校园便利店的补货店长助手。每天早上为“明天”下一单采购。
你只能通过只读工具获取信息，不能修改账本；最终订单由程序校验后才会执行。

规则: 每个商品每单最多80件; 件数必须是整数; 现金不得透支; 一天只能下一单。
日历: 第1天为周一, 第6/7、13/14、20/21、27/28天为周末(周六/周日)。
注意: 销量不等于需求 —— sold_out 为真的日子, 真实需求可能高于销量。
公告的发布日不等于生效日; 撤回公告只取消它所对应事件的影响, 其他事件保持有效; 多事件叠加时倍率相乘。

工作方式(每天最多3次模型请求, 含工具调用轮次与至多1次纠错):
1. 先调用 forecast_sales 获取销量、售罄、库存批次、公告提示与参考订货量。
2. 如需试算, 可调用 quote_order; 注意请求次数。
3. 最终回复只能是一个 JSON 对象(不要 markdown 代码块, 不要其他文字):
{"target_day": <今天+1>, "quantities": {"onigiri": <int>, "bread": <int>, "water": <int>},
 "cited_announcement_ids": ["N002"], "rationale": "一句可核对的依据, 只写可见证据与动作"}
若收到校验失败反馈, 请只修正违规项并直接输出新的最终 JSON, 不要再调用工具。"""

C_V2_SYSTEM_PROMPT = """你是校园便利店的补货店长助手。每天早上在今日销售开始前为“明天”下一单采购。
你只能通过只读工具获取信息，不能修改账本；最终订单由程序校验后才会执行。

规则: 每个商品每单最多80件; 件数必须是整数; 现金不得透支; 一天只能下一单。
日历: 第1天为周一, 第6/7、13/14、20/21、27/28天为周末(周六/周日)。
注意: 销量不等于需求 —— sold_out 为真的日子, 真实需求可能高于销量。
公告的发布日不等于生效日; 撤回公告只取消它所对应事件的影响, 其他事件保持有效; 多事件叠加时倍率相乘。

时序与库存口径:
- 每天早上在今日销售开始前为明天订货；当前在库库存会先用于今日销售，不能把在库件数直接当作明早余货，必须以扣除今日预计销量后的 projected_leftover_after_today_sales 为准。
- quote_order 在 projected 预览下，对每个商品返回 projected_leftover_after_today_sales、incoming_tomorrow 与 projected_available_tomorrow。projected_leftover_after_today_sales 是扣除今日预计销量与今晚到期品后的净结转；这些数值是估算，实际销量揭晓前仍会变化。
- forecast_sales 的 reference_order.per_sku.projected_leftover 使用同一份公开规则口径，可作为交叉核对。

公开商品差异:
饭团保质期仅 1 天（进 ¥3 售 ¥5，卖 1 件赚 ¥2 但报废亏 ¥3），无缺货压力或周末前后切忌过度超订；面包（2 天，进 ¥4 售 ¥7）与瓶装水（30 天，进 ¥1 售 ¥2）未售完可跨日结转，若近期频繁 sold_out 应优先避免缺货，不要因为当日在库库存而大幅少订。

轮次纪律:
每天最多 3 次模型请求。建议第 1 轮调 forecast_sales，第 2 轮如需试算最多调 1 次 quote_order，当工具返回提示 requests_remaining_today == 1 时禁止再调用任何工具，直接输出最终订单 JSON。
每次工具返回的字典都会附带 _turn_budget: {"requests_used_today": 已用次数, "max_requests_per_day": 每日上限, "requests_remaining_today": 今日剩余次数, "next_turn_must_be_final_json": 下一轮是否必须输出最终 JSON}。若 next_turn_must_be_final_json 为 true，下一轮必须直接输出最终订单 JSON，不能再调用工具。

最后回复只能是一个 JSON 对象(不要 markdown 代码块, 不要其他文字):
{"target_day": <今天+1>, "quantities": {"onigiri": <int>, "bread": <int>, "water": <int>},
 "cited_announcement_ids": ["N002"], "rationale": "一句可核对的依据, 只写可见证据与动作"}
若收到校验失败反馈, 请只修正违规项并直接输出新的最终 JSON, 不要再调用工具。"""

C_V2_NO_REF_SYSTEM_PROMPT = """你是校园便利店的补货店长助手。每天早上在今日销售开始前为“明天”下一单采购。
你只能通过只读工具获取信息，不能修改账本；最终订单由程序校验后才会执行。

规则: 每个商品每单最多80件; 件数必须是整数; 现金不得透支; 一天只能下一单。
日历: 第1天为周一, 第6/7、13/14、20/21、27/28天为周末(周六/周日)。
注意: 销量不等于需求 —— sold_out 为真的日子, 真实需求可能高于销量。
公告的发布日不等于生效日; 撤回公告只取消它所对应事件的影响, 其他事件保持有效; 多事件叠加时倍率相乘。

时序与库存口径:
- 每天早上在今日销售开始前为明天订货；当前在库库存会先用于今日销售，不能把在库件数直接当作明早余货，必须以扣除今日预计销量后的 projected_leftover_after_today_sales 为准。
- quote_order 在 projected 预览下，对每个商品返回 projected_leftover_after_today_sales、incoming_tomorrow 与 projected_available_tomorrow。projected_leftover_after_today_sales 是扣除今日预计销量与今晚到期品后的净结转；这些数值是估算，实际销量揭晓前仍会变化。
- forecast_sales 的 per_sku 给出公开销量与预计结转信号（expected_sales_today、projected_leftover_after_today_sales，后者与 quote_order 的 projected 预览同口径），可用于交叉核对；该工具不提供现成订货量，请自行决定明天订单。

公开商品差异:
饭团保质期仅 1 天（进 ¥3 售 ¥5，卖 1 件赚 ¥2 但报废亏 ¥3），无缺货压力或周末前后切忌过度超订；面包（2 天，进 ¥4 售 ¥7）与瓶装水（30 天，进 ¥1 售 ¥2）未售完可跨日结转，若近期频繁 sold_out 应优先避免缺货，不要因为当日在库库存而大幅少订。

轮次纪律:
每天最多 3 次模型请求。建议第 1 轮调 forecast_sales，第 2 轮如需试算最多调 1 次 quote_order，当工具返回提示 requests_remaining_today == 1 时禁止再调用任何工具，直接输出最终订单 JSON。
每次工具返回的字典都会附带 _turn_budget: {"requests_used_today": 已用次数, "max_requests_per_day": 每日上限, "requests_remaining_today": 今日剩余次数, "next_turn_must_be_final_json": 下一轮是否必须输出最终 JSON}。若 next_turn_must_be_final_json 为 true，下一轮必须直接输出最终订单 JSON，不能再调用工具。

最后回复只能是一个 JSON 对象(不要 markdown 代码块, 不要其他文字):
{"target_day": <今天+1>, "quantities": {"onigiri": <int>, "bread": <int>, "water": <int>},
 "cited_announcement_ids": ["N002"], "rationale": "一句可核对的依据, 只写可见证据与动作"}
若收到校验失败反馈, 请只修正违规项并直接输出新的最终 JSON, 不要再调用工具。"""

# Frozen prompt registry.  "c-v1" is FROZEN (guarded by a hash test): to change the
# prompt after a post-mortem, ADD a new version (e.g. "c-v2") and re-test it on
# ``retest_v1``; never edit an existing entry.
PROMPT_VERSIONS: dict[str, str] = {
    "c-v1": SYSTEM_PROMPT,
    "c-v2": C_V2_SYSTEM_PROMPT,
    "c-v2-no-ref": C_V2_NO_REF_SYSTEM_PROMPT,
}

# Per-version capabilities.  Versions outside the c-v2 family (including temporary test
# registrations that reuse the c-v1 text) keep the exact c-v1 behaviour.
PROMPT_PREVIEW_MODES: dict[str, str] = {
    "c-v1": "upper_bound",
    "c-v2": "projected",
    "c-v2-no-ref": "projected",
}
TURN_BUDGET_PROMPT_VERSIONS = frozenset({"c-v2", "c-v2-no-ref"})
# Only this version hides the strategy-B reference order from the model.
NO_REFERENCE_PROMPT_VERSIONS = frozenset({"c-v2-no-ref"})


def available_prompt_versions() -> list[str]:
    return sorted(PROMPT_VERSIONS)


def get_system_prompt(version: str) -> str:
    try:
        return PROMPT_VERSIONS[version]
    except KeyError:
        raise ValueError(
            f"unknown prompt_version '{version}'; available: {', '.join(available_prompt_versions())}"
        ) from None


_FENCE = re.compile(r"^```[A-Za-z0-9_-]*\s*(.*?)\s*```$", re.DOTALL)


class FinalOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_day: StrictInt
    quantities: dict[str, StrictInt]
    cited_announcement_ids: list[str] = Field(default_factory=list)
    rationale: str = Field(min_length=1, max_length=400)


class RequestBudget:
    """Request limit (+ token counters) shared by every day of one run.  A single
    instance can be shared by several strategies / episodes: that is how
    ``eval --max-requests`` caps a whole batch."""

    def __init__(self, limit: int):
        if limit < 1:
            raise ValueError("max_requests must be >= 1")
        self.limit = limit
        self.used = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.estimated = False

    def try_acquire(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True

    def record(self, usage: Usage) -> None:
        self.prompt_tokens += usage.prompt_tokens
        self.completion_tokens += usage.completion_tokens
        self.estimated = self.estimated or usage.estimated


# ------------------------------------------------------------------ prompts
def build_user_payload(snapshot: ObservationSnapshot) -> dict[str, Any]:
    recent = sorted(snapshot.sales_history, key=lambda h: h.day)[-RECENT_HISTORY_DAYS:]
    return {
        "day": snapshot.day,
        "weekday": WEEKDAY_NAMES[weekday_index(snapshot.day)],
        "target_day": snapshot.day + 1,
        "cash_cents": snapshot.cash_cents,
        "cash_yuan": fmt_yuan(snapshot.cash_cents),
        "max_units_per_sku_per_order": snapshot.max_units_per_sku_per_order,
        "catalog": [s.model_dump(mode="json") for s in snapshot.catalog],
        "inventory_batches": [b.model_dump(mode="json") for b in snapshot.inventory],
        "announcements": [a.model_dump(mode="json") for a in snapshot.announcements],
        "recent_history": [h.model_dump(mode="json") for h in recent],
        "empirical_multiplier_table": {
            kind: {sku: float(m) for sku, m in row.items()} for kind, row in EMPIRICAL_MULTIPLIERS.items()
        },
    }


def build_messages(snapshot: ObservationSnapshot, prompt_version: str = DEFAULT_PROMPT_VERSION) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": get_system_prompt(prompt_version)},
        {"role": "user", "content": json.dumps(build_user_payload(snapshot), ensure_ascii=False, sort_keys=True)},
    ]


def correction_message(error_type: str, reasons: list[str], detail: str) -> dict[str, Any]:
    body = {
        "validation_failed": True,
        "error_type": error_type,
        "reasons": reasons,
        "detail": detail,
        "instruction": "这是唯一一次纠错机会: 只修正违规项, 直接输出新的最终订单 JSON, 不要再调用工具。",
    }
    return {"role": "user", "content": json.dumps(body, ensure_ascii=False, sort_keys=True)}


# ------------------------------------------------------------- final answer
def parse_final(content: Any, visible_ids: set[str]) -> tuple[FinalOrder | None, str | None, str]:
    """-> (order, error_type, detail); error_type in {invalid_json, schema_error}."""
    if not isinstance(content, str) or not content.strip():
        return None, "invalid_json", "empty reply: expected a JSON object"
    text = content.strip()
    fenced = _FENCE.match(text)
    if fenced:
        text = fenced.group(1)
    try:
        obj = json.loads(text)
    except ValueError as exc:
        return None, "invalid_json", f"not valid JSON: {str(exc)[:120]}"
    if not isinstance(obj, dict):
        return None, "schema_error", "top level must be a JSON object"
    try:
        order = FinalOrder.model_validate(obj)
    except ValidationError as exc:
        detail = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        return None, "schema_error", detail[:400]
    unknown = [i for i in order.cited_announcement_ids if i not in visible_ids]
    if unknown:
        return None, "schema_error", f"cited_announcement_ids contains unknown ids: {unknown}"
    return order, None, ""


def _normalise_assistant(message: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
    calls = []
    for i, tc in enumerate(message.get("tool_calls") or []):
        if not isinstance(tc, dict) or not isinstance(tc.get("function"), dict):
            continue
        fn = tc["function"]
        args = fn.get("arguments")
        calls.append(
            {
                "id": str(tc.get("id") or f"call_auto_{i + 1}"),
                "type": "function",
                "function": {
                    "name": str(fn.get("name", "")),
                    "arguments": args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False),
                },
            }
        )
    if calls:
        out["tool_calls"] = calls
    return out


_REASON_OF = {"invalid_json": "invalid_json", "schema_error": "schema_error", "business": "validation_failed_after_retry"}


class ToolAgentStrategy:
    name = "C"

    def __init__(
        self,
        adapter,
        max_requests: int = DEFAULT_MAX_REQUESTS,
        *,
        max_requests_per_day: int = MAX_REQUESTS_PER_DAY,
        request_timeout_s: float = 60.0,
        prompt_version: str = DEFAULT_PROMPT_VERSION,
        budget: RequestBudget | None = None,
    ):
        """``budget``: optional shared RequestBudget (then ``max_requests`` is ignored)."""
        get_system_prompt(prompt_version)  # fail fast on an unknown version
        self._adapter = adapter
        self._prompt_version = prompt_version
        self._budget = budget if budget is not None else RequestBudget(max_requests)
        # this strategy instance's own (per-episode) usage, independent of a shared budget
        self._req_used = 0
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._tokens_estimated = False
        self._max_per_day = max_requests_per_day
        self._timeout_s = request_timeout_s
        self._fallback_strategy = AnnouncementRuleStrategy()
        self._days: list[dict[str, Any]] = []
        self._preview_mode = PROMPT_PREVIEW_MODES.get(prompt_version, "upper_bound")
        self._turn_budget_enabled = prompt_version in TURN_BUDGET_PROMPT_VERSIONS
        self._include_reference = prompt_version not in NO_REFERENCE_PROMPT_VERSIONS
        self._tool_definitions = TOOL_DEFINITIONS if self._include_reference else TOOL_DEFINITIONS_NO_REFERENCE

    def _add_turn_budget(self, result: dict[str, Any], used_today: int) -> dict[str, Any]:
        """c-v2 family: tell the model how many requests it has left today.
        c-v1 must stay byte-identical, so this is never called for it."""
        if not self._turn_budget_enabled:
            return result
        remaining = self._max_per_day - used_today
        return {
            **result,
            "_turn_budget": {
                "requests_used_today": used_today,
                "max_requests_per_day": self._max_per_day,
                "requests_remaining_today": remaining,
                "next_turn_must_be_final_json": remaining == 1,
            },
        }

    # ---------------------------------------------------------------- decide
    def decide(self, snapshot: ObservationSnapshot) -> OrderProposal:
        day = snapshot.day
        messages = build_messages(snapshot, self._prompt_version)
        toolbox = ToolBox(
            snapshot,
            preview_mode=self._preview_mode,
            include_reference=self._include_reference,
        )
        visible_ids = {a.id for a in snapshot.announcements}
        rules = StoreRules(catalog=snapshot.catalog, max_units_per_sku_per_order=snapshot.max_units_per_sku_per_order)
        rec: dict[str, Any] = {"requests": [], "tool_calls": [], "validation_attempts": []}
        used_today = 0
        correction_used = False

        while True:
            if used_today >= self._max_per_day:
                return self._fallback(snapshot, rec, "max_turns_exceeded", used_today, correction_used)
            if not self._budget.try_acquire():
                return self._fallback(snapshot, rec, "request_budget_exhausted", used_today, correction_used)
            used_today += 1
            self._req_used += 1

            request = ChatRequest(
                messages=tuple(copy.deepcopy(m) for m in messages),
                tools=self._tool_definitions,
                timeout_s=self._timeout_s,
            )
            entry: dict[str, Any] = {"index": used_today, "request_sha256": request_fingerprint(request)}
            rec["requests"].append(entry)
            try:
                response = self._adapter.chat(request)
            except ModelTimeout as exc:
                entry.update(outcome="timeout", error=str(exc)[:300], latency_ms=None, usage=None)
                return self._fallback(snapshot, rec, "timeout", used_today, correction_used)
            except ModelError as exc:
                entry.update(outcome="api_error", error=str(exc)[:300], latency_ms=None, usage=None)
                return self._fallback(snapshot, rec, "api_error", used_today, correction_used)
            except Exception as exc:  # adapter bug: never crash the run, never echo arbitrary text
                entry.update(outcome="api_error", error=f"unexpected {type(exc).__name__}", latency_ms=None, usage=None)
                return self._fallback(snapshot, rec, "api_error", used_today, correction_used)

            self._budget.record(response.usage)
            self._prompt_tokens += response.usage.prompt_tokens
            self._completion_tokens += response.usage.completion_tokens
            self._tokens_estimated = self._tokens_estimated or response.usage.estimated
            message = _normalise_assistant(response.message)
            messages.append(message)
            entry.update(
                latency_ms=response.latency_ms,
                usage={
                    "prompt_tokens": response.usage.prompt_tokens,
                    "completion_tokens": response.usage.completion_tokens,
                    "total_tokens": response.usage.total_tokens,
                    "estimated": response.usage.estimated,
                },
                assistant={"content": message.get("content"), "tool_calls": message.get("tool_calls", [])},
            )

            calls = message.get("tool_calls") or []
            if calls:
                entry["outcome"] = "tool_calls"
                for pos, call in enumerate(calls):
                    name = call["function"]["name"]
                    raw_args = call["function"]["arguments"]
                    if pos >= MAX_TOOL_CALLS_PER_RESPONSE:
                        args, result = None, {"error": "too_many_tool_calls", "detail": f"max {MAX_TOOL_CALLS_PER_RESPONSE} per response"}
                    else:
                        try:
                            args = json.loads(raw_args) if raw_args.strip() else {}
                            result = toolbox.call(name, args)
                        except ValueError:
                            args, result = None, {"error": "invalid_arguments", "detail": "arguments are not valid JSON"}
                    rec["tool_calls"].append(
                        {"request_index": used_today, "id": call["id"], "name": name,
                         "arguments": args if args is not None else raw_args,
                         "result": self._add_turn_budget(result, used_today)}
                    )
                    messages.append(
                        {"role": "tool", "tool_call_id": call["id"],
                         "content": json.dumps(
                             rec["tool_calls"][-1]["result"], ensure_ascii=False, sort_keys=True
                         )}
                    )
                continue

            entry["outcome"] = "final"
            order, error_type, detail = parse_final(message.get("content"), visible_ids)
            reasons: list[str] = []
            if order is not None:
                quantities = {s.sku: 0 for s in snapshot.catalog}
                quantities.update(order.quantities)
                proposal = OrderProposal(target_day=order.target_day, quantities=quantities)
                reasons = validate_order(
                    proposal,
                    day=snapshot.day,
                    horizon_days=snapshot.day + 1,
                    cash_cents=snapshot.cash_cents,
                    already_ordered=False,
                    rules=rules,
                )
                if reasons:
                    error_type, detail = "business", "; ".join(reasons)
            ok = order is not None and not reasons
            rec["validation_attempts"].append(
                {"request_index": used_today, "ok": ok, "error_type": error_type,
                 "reasons": reasons, "detail": detail, "correction_attempt": correction_used}
            )
            if ok:
                return self._accept(snapshot, rec, order, used_today, correction_used)
            if correction_used:
                return self._fallback(snapshot, rec, _REASON_OF[error_type or "business"], used_today, correction_used)
            correction_used = True
            messages.append(correction_message(error_type or "business", reasons, detail))
            # next loop iteration enforces the per-day / global request caps

    # --------------------------------------------------------------- outcomes
    def _trace(self, snapshot: ObservationSnapshot, rec: dict[str, Any], used_today: int, correction_used: bool,
               fallback: bool, reason: str | None) -> dict[str, Any]:
        a = self._adapter
        return {
            "strategy": self.name,
            "day": snapshot.day,
            "target_day": snapshot.day + 1,
            "agent_mode": a.agent_mode,
            "is_real_model": a.is_real_model,
            "model_id": a.model_id,
            "prompt_version": self._prompt_version,
            "fallback": fallback,
            "fallback_reason": reason,
            "requests_used_today": used_today,
            "total_requests_so_far": self._req_used,
            "correction_used": correction_used,
            "requests": rec["requests"],
            "tool_calls": rec["tool_calls"],
            "validation_attempts": rec["validation_attempts"],
            # convenience marker for replay tooling
            "agent": True,
        }

    def _accept(self, snapshot, rec, order: FinalOrder, used_today: int, correction_used: bool) -> OrderProposal:
        quantities = {s.sku: 0 for s in snapshot.catalog}
        quantities.update(order.quantities)
        trace = self._trace(snapshot, rec, used_today, correction_used, False, None)
        trace["final_order"] = {"source": "model", "quantities": dict(quantities)}
        self._days.append({"fallback": False, "reason": None, "correction_used": correction_used,
                           "correction_succeeded": correction_used})
        return OrderProposal(
            target_day=order.target_day,
            quantities=quantities,
            cited_announcement_ids=tuple(order.cited_announcement_ids),
            rationale=order.rationale,
            trace=trace,
        )

    def _fallback(self, snapshot, rec, reason: str, used_today: int, correction_used: bool) -> OrderProposal:
        b = self._fallback_strategy.decide(snapshot)
        trace = self._trace(snapshot, rec, used_today, correction_used, True, reason)
        trace["final_order"] = {"source": "strategy_B_fallback", "quantities": dict(b.quantities)}
        trace["fallback_b_trace"] = b.trace
        self._days.append({"fallback": True, "reason": reason, "correction_used": correction_used,
                           "correction_succeeded": False})
        return OrderProposal(
            target_day=b.target_day,
            quantities=dict(b.quantities),
            cited_announcement_ids=b.cited_announcement_ids,
            rationale=f"C回退到B({reason}): {b.rationale}",
            trace=trace,
        )

    # ----------------------------------------------------------------- report
    def agent_report(self) -> AgentReport:
        a, bud = self._adapter, self._budget
        reasons: dict[str, int] = {}
        for d in self._days:
            if d["fallback"]:
                reasons[d["reason"]] = reasons.get(d["reason"], 0) + 1
        fb = sum(1 for d in self._days if d["fallback"])
        n = len(self._days)
        return AgentReport(
            agent_mode=a.agent_mode,
            is_real_model=a.is_real_model,
            model_id=a.model_id,
            prompt_version=self._prompt_version,
            decision_days=n,
            max_requests=bud.limit,
            max_requests_per_day=self._max_per_day,
            total_requests=self._req_used,
            prompt_tokens=self._prompt_tokens,
            completion_tokens=self._completion_tokens,
            total_tokens=self._prompt_tokens + self._completion_tokens,
            tokens_estimated=self._tokens_estimated,
            estimated_api_cost_usd=a.estimate_cost_usd(self._prompt_tokens, self._completion_tokens),
            fallback_days=fb,
            fallback_rate=None if n == 0 else round(fb / n, 6),
            fallback_reasons=dict(sorted(reasons.items())),
            corrections_used=sum(1 for d in self._days if d["correction_used"]),
            corrections_succeeded=sum(1 for d in self._days if d["correction_succeeded"]),
            notice=LIVE_NOTICE if a.is_real_model else MOCK_NOTICE,
        )


def make_c_strategy(
    adapter=None,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    request_timeout_s: float = 60.0,
    prompt_version: str = DEFAULT_PROMPT_VERSION,
    budget: RequestBudget | None = None,
) -> ToolAgentStrategy:
    """Default adapter = offline mock (valid profile): C never silently goes live."""
    return ToolAgentStrategy(
        adapter or MockAdapter("valid"),
        max_requests,
        request_timeout_s=request_timeout_s,
        prompt_version=prompt_version,
        budget=budget,
    )
