"""Tool definitions (OpenAI function-calling format) and the per-day dispatcher."""

from __future__ import annotations

import copy
from typing import Any

from pydantic import ValidationError

from economy.models import ObservationSnapshot
from economy.tools.forecast import forecast_sales
from economy.tools.quote import PREVIEW_MODES, quote_order

TOOL_NAMES = ("forecast_sales", "quote_order")

TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "forecast_sales",
            "description": (
                "只读。无参数。返回: 各商品近7日平均销量与逐日销量序列、sold_out(售罄)标志与天数、"
                "当前库存批次及过期日; 按策略B规则解析公告得到的生效效应/撤回/今日与明日乘数; "
                "以及参考订货量(策略B规则)。"
            ),
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "quote_order",
            "description": (
                "只读试算,不会下单。输入目标日与各商品整数件数,返回是否合规、完整违规原因列表(reasons)、"
                "总成本(分/元)、下单后剩余现金、明日库存预览。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_day": {"type": "integer", "description": "送货日 = 今天 + 1"},
                    "quantities": {
                        "type": "object",
                        "description": "商品ID -> 整数件数, 例如 {\"onigiri\": 20, \"bread\": 15, \"water\": 25}",
                        "additionalProperties": {"type": "integer"},
                    },
                },
                "required": ["target_day", "quantities"],
                "additionalProperties": False,
            },
        },
    },
)

# c-v2-no-ref: same two read-only tools, but no forecast description that
# advertises a reference order.  The result itself also omits `reference_order`.
TOOL_DEFINITIONS_NO_REFERENCE: tuple[dict[str, Any], ...] = copy.deepcopy(TOOL_DEFINITIONS)
TOOL_DEFINITIONS_NO_REFERENCE[0]["function"]["description"] = (
    "只读。无参数。返回: 各商品近7日平均销量与逐日销量序列、sold_out(售罄)标志与天数、"
    "当前库存批次及过期日; 按公开公告规则解析得到的生效效应/撤回/今日与明日乘数; "
    "per_sku.expected_sales_today(今日预计销量) 与 "
    "per_sku.projected_leftover_after_today_sales(扣除今日预计销量与今晚到期品后的预计结转)。"
)


def _strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


class ToolBox:
    """Bound to ONE day's snapshot; ``call`` is a pure function of (snapshot, name, args)."""

    def __init__(
        self,
        snapshot: ObservationSnapshot,
        *,
        preview_mode: str = "upper_bound",
        include_reference: bool = True,
    ):
        if preview_mode not in PREVIEW_MODES:
            raise ValueError(f"unknown preview_mode '{preview_mode}'; available: {', '.join(PREVIEW_MODES)}")
        self._snapshot = snapshot
        self._preview_mode = preview_mode
        self._include_reference = include_reference

    def call(self, name: str, arguments: Any) -> dict[str, Any]:
        if name == "forecast_sales":
            return forecast_sales(self._snapshot, include_reference=self._include_reference)
        if name == "quote_order":
            if not isinstance(arguments, dict):
                return {"error": "invalid_arguments", "detail": "arguments must be a JSON object"}
            target, qty = arguments.get("target_day"), arguments.get("quantities")
            if not _strict_int(target):
                return {"error": "invalid_arguments", "detail": "target_day must be an integer"}
            if not isinstance(qty, dict) or not all(isinstance(k, str) and _strict_int(v) for k, v in qty.items()):
                return {"error": "invalid_arguments", "detail": "quantities must map sku -> integer"}
            try:
                return quote_order(self._snapshot, target, qty, preview_mode=self._preview_mode)
            except ValidationError as exc:  # pragma: no cover - guarded above
                return {"error": "invalid_arguments", "detail": str(exc)[:200]}
        return {"error": "unknown_tool", "detail": f"available tools: {', '.join(TOOL_NAMES)}"}
