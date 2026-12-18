"""Offline mock model (``--agent-mode mock``).  Never a real model.

The mock sees only messages, never the snapshot, engine or world. Latency
is zero and tokens are estimates, so replays are byte-reproducible.

Profiles
--------
valid  forecast_sales -> quote_order -> final order. Legacy versions use
       the reference order. In c-v2-no-ref, compute the order from visible
       forecast signals, catalog and cash constraints instead.
fault  same as ``valid`` except on the days of a fault plan, where one of
       ``FAULT_KINDS`` is injected.
"""

from __future__ import annotations

import json
from decimal import Decimal, ROUND_CEILING
from typing import Any

from economy.llm.base import (
    ChatRequest,
    ChatResponse,
    ModelApiError,
    ModelTimeout,
    Usage,
    estimate_tokens,
)
from economy.ordering import fit_to_budget

FAULT_KINDS = (
    "invalid_order_fixed",    # over the 80 cap AND over budget; repaired by the correction
    "invalid_order_unfixed",  # still invalid after the correction -> fallback to B
    "invalid_json_fixed",
    "invalid_json_unfixed",
    "schema_error_fixed",     # fractional quantity -> schema error
    "schema_error_unfixed",
    "timeout",                # raised on the 2nd request of the day (after the tool round)
    "api_error",
    "max_turns",              # keeps calling tools -> exceeds the 3-requests-per-day cap
)

# Default plan of ``--mock-profile fault`` (decision days 2..9; later days are valid).
DEFAULT_FAULT_PLAN: dict[int, str] = {
    2: "invalid_order_fixed",
    3: "invalid_json_fixed",
    4: "invalid_order_unfixed",
    5: "timeout",
    6: "api_error",
    7: "schema_error_unfixed",
    8: "invalid_json_unfixed",
    9: "max_turns",
}


def parse_fault_plan(text: str) -> dict[int, str]:
    """``"2:timeout,5:invalid_order_fixed"`` -> ``{2: "timeout", 5: ...}``."""
    plan: dict[int, str] = {}
    for part in (p.strip() for p in text.split(",") if p.strip()):
        day_s, sep, kind = part.partition(":")
        if not sep or not day_s.strip().isdigit() or int(day_s) < 1:
            raise ValueError(f"bad fault-plan entry '{part}' (expected DAY:KIND)")
        kind = kind.strip()
        if kind not in FAULT_KINDS:
            raise ValueError(f"unknown fault kind '{kind}'; choose from: {', '.join(FAULT_KINDS)}")
        plan[int(day_s)] = kind
    if not plan:
        raise ValueError("empty fault plan")
    return plan


def _day_of(messages: list[dict[str, Any]]) -> int:
    return int(json.loads(messages[1]["content"])["day"])


def _user_payload(messages: list[dict[str, Any]]) -> dict[str, Any]:
    return json.loads(messages[1]["content"])


def _tool_results(messages: list[dict[str, Any]]) -> list[tuple[str | None, dict[str, Any]]]:
    names: dict[str, str] = {}
    out: list[tuple[str | None, dict[str, Any]]] = []
    for m in messages:
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                names[tc["id"]] = tc["function"]["name"]
        elif m.get("role") == "tool":
            out.append((names.get(m.get("tool_call_id")), json.loads(m["content"])))
    return out


def _tool_call_msg(day: int, n: int, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"call_{day}_{n + 1}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False, sort_keys=True)},
            }
        ],
    }


def _content_msg(content: str) -> dict[str, Any]:
    return {"role": "assistant", "content": content}


def _final(day: int, quantities: dict[str, int], cited: list[str], rationale: str) -> dict[str, Any]:
    body = {
        "target_day": day + 1,
        "quantities": quantities,
        "cited_announcement_ids": cited,
        "rationale": rationale,
    }
    return _content_msg(json.dumps(body, ensure_ascii=False))


def _bad_final(base: str, day: int) -> dict[str, Any]:
    if base == "invalid_order":
        return _final(
            day,
            {"onigiri": 500, "bread": 500, "water": 500},
            [],
            "[mock-fault] 故意超过单品上限且超预算的订单",
        )
    if base == "invalid_json":
        return _content_msg('订单如下: {"target_day": %d, "quantities": {onigiri: 20,' % (day + 1))
    # schema_error: a fractional quantity (valid JSON, wrong type)
    body = {
        "target_day": day + 1,
        "quantities": {"onigiri": 12.5, "bread": 10, "water": 10},
        "cited_announcement_ids": [],
        "rationale": "[mock-fault] 小数件数",
    }
    return _content_msg(json.dumps(body, ensure_ascii=False))


def _independent_order(
    forecast: dict[str, Any], messages: list[dict[str, Any]]
) -> tuple[dict[str, int], list[str]]:
    """Deterministic c-v2-no-ref plan from the tool result + visible user payload.

    It reads only public fields the model also received: the baseline, the
    target-day multiplier, the projected leftover and the catalog/cash/cap from
    the user message.  It never looks at an unavailable reference order.
    """
    payload = _user_payload(messages)
    specs = {row["sku"]: row for row in payload["catalog"]}
    cap = int(payload["max_units_per_sku_per_order"])
    target_multipliers = forecast["announcement_hints"]["multipliers"]["target_day"]
    desired: dict[str, int] = {}
    for sku, row in forecast["per_sku"].items():
        base = Decimal(str(row["baseline_used_by_rules"]))
        mult = Decimal(str(target_multipliers.get(sku, 1.0)))
        leftover = Decimal(str(row["projected_leftover_after_today_sales"]))
        need = (base * mult - leftover).to_integral_value(rounding=ROUND_CEILING)
        desired[sku] = min(cap, max(0, int(need)))
    unit_costs = {sku: int(specs[sku]["unit_cost_cents"]) for sku in desired}
    quantities = fit_to_budget(desired, unit_costs, int(forecast["cash_cents"]))
    cited = sorted(
        {
            effect["announcement_id"]
            for effect in forecast["announcement_hints"]["effects"]
            if effect.get("active_today") or effect.get("active_target_day")
        }
    )
    return quantities, cited


class MockAdapter:
    agent_mode = "mock"
    is_real_model = False

    def __init__(self, profile: str = "valid", fault_plan: dict[int, str] | None = None):
        if profile not in ("valid", "fault"):
            raise ValueError(f"unknown mock profile '{profile}' (valid | fault)")
        if profile == "valid" and fault_plan:
            raise ValueError("a fault plan needs --mock-profile fault")
        self.profile = profile
        self.model_id = f"mock-{profile}"
        self.fault_plan: dict[int, str] = (
            dict(DEFAULT_FAULT_PLAN if fault_plan is None else fault_plan) if profile == "fault" else {}
        )

    def estimate_cost_usd(self, prompt_tokens: int, completion_tokens: int) -> float | None:
        return None  # a mock has no price

    def chat(self, request: ChatRequest) -> ChatResponse:
        msgs = list(request.messages)
        day = _day_of(msgs)
        message = self._next_message(day, msgs)
        usage = Usage(estimate_tokens({"m": msgs, "t": request.tools}), estimate_tokens(message), True)
        return ChatResponse(message=message, usage=usage, latency_ms=0)

    def _next_message(self, day: int, msgs: list[dict[str, Any]]) -> dict[str, Any]:
        kind = self.fault_plan.get(day)
        n_assistant = sum(1 for m in msgs if m.get("role") == "assistant")
        results = _tool_results(msgs)
        forecast = next((r for name, r in results if name == "forecast_sales"), None)
        quote = next((r for name, r in reversed(results) if name == "quote_order"), None)

        if kind in ("timeout", "api_error") and n_assistant >= 1:
            if kind == "timeout":
                raise ModelTimeout(f"mock: injected timeout (day {day})")
            raise ModelApiError(f"mock: injected API error, HTTP 500 (day {day})")

        if n_assistant == 0:
            return _tool_call_msg(day, n_assistant, "forecast_sales", {})
        if forecast is None:
            return _content_msg("无法读取 forecast_sales 结果")

        if "reference_order" in forecast:
            ref = forecast["reference_order"]
            ref_q: dict[str, int] = dict(ref["quantities"])
            cited: list[str] = list(ref.get("cited_announcement_ids", []))
            order_basis = "采用 forecast_sales 参考订货量(策略B规则)"
            corrected_basis = "按校验反馈修正后采用 forecast_sales 参考订货量(策略B规则)"
        else:
            try:
                ref_q, cited = _independent_order(forecast, msgs)
            except (KeyError, TypeError, ValueError, ArithmeticError):
                return _content_msg("无法读取 forecast_sales 结果")
            order_basis = "根据 forecast_sales 公开字段独立计算订货量"
            corrected_basis = "按校验反馈修正后采用公开字段独立计算的订货量"
        target = day + 1

        if kind == "max_turns":
            if n_assistant == 1:
                return _tool_call_msg(day, n_assistant, "quote_order", {"target_day": target, "quantities": ref_q})
            return _tool_call_msg(day, n_assistant, "forecast_sales", {})

        if kind is not None:  # an order-shaped fault
            base, _, mode = kind.rpartition("_")  # e.g. invalid_order + fixed
            correcting = n_assistant >= 2 and msgs[-1].get("role") == "user"
            if n_assistant == 1 or (correcting and mode == "unfixed"):
                return _bad_final(base, day)
            return _final(day, ref_q, cited, f"[mock] {corrected_basis}")

        # profile "valid" (or a day without a fault)
        if n_assistant == 1:
            return _tool_call_msg(day, n_assistant, "quote_order", {"target_day": target, "quantities": ref_q})
        if quote is not None and quote.get("valid"):
            return _final(
                day,
                dict(quote["quantities"]),
                cited,
                f"[mock] {order_basis}, quote_order 试算通过, 成本 {quote['total_cost_yuan']} 元",
            )
        return _final(day, ref_q, cited, f"[mock] {order_basis}")
