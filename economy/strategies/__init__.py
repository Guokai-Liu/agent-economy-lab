"""Strategy registry.  Strategies see ONLY ``ObservationSnapshot``.

A, B : rule strategies (M1).
C    : tool-using agent (M2).  It is imported lazily because it depends on
       ``economy.tools`` / ``economy.llm``, which in turn reuse B's public rules;
       a top-level import here would create an import cycle.
       C is always built with an explicit model adapter (default: offline mock).
"""

from __future__ import annotations

from economy.models import Strategy
from economy.strategies.a_history import HistoryRuleStrategy
from economy.strategies.b_announcement import AnnouncementRuleStrategy

STRATEGY_FACTORIES = {
    "A": HistoryRuleStrategy,
    "B": AnnouncementRuleStrategy,
}
AGENT_STRATEGY_NAMES = ("C",)


def available_strategies() -> list[str]:
    return sorted([*STRATEGY_FACTORIES, *AGENT_STRATEGY_NAMES])


def make_strategy(name: str, **kwargs) -> Strategy:
    """``make_strategy("C", adapter=..., max_requests=...)`` builds the agent;
    A/B take no options."""
    if name == "C":
        from economy.strategies.c_agent import make_c_strategy

        return make_c_strategy(**kwargs)
    if kwargs:
        raise TypeError(f"strategy {name} takes no options (got {', '.join(kwargs)})")
    try:
        return STRATEGY_FACTORIES[name]()
    except KeyError:
        raise KeyError(f"unknown strategy '{name}'; available: {', '.join(available_strategies())}") from None
