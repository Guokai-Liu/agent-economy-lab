"""Strictly read-only tools offered to the tool-using agent (strategy C).

Both tools are pure functions of the day's ``ObservationSnapshot`` (plus public
constants).  They never import the engine, the world, scenarios, the runner,
reporting or the CLI, and nothing they receive can be mutated (frozen models).
"""

from economy.tools.forecast import forecast_sales
from economy.tools.quote import quote_order
from economy.tools.registry import TOOL_DEFINITIONS, TOOL_DEFINITIONS_NO_REFERENCE, TOOL_NAMES, ToolBox

__all__ = [
    "forecast_sales",
    "quote_order",
    "TOOL_DEFINITIONS",
    "TOOL_DEFINITIONS_NO_REFERENCE",
    "TOOL_NAMES",
    "ToolBox",
]
