"""Strategy A - history rule: the simplest possible replenishment baseline."""

from __future__ import annotations

from economy.models import ObservationSnapshot, OrderProposal
from economy.strategies.common import DEFAULT_PARAMS, StrategyParams, plan_order


class HistoryRuleStrategy:
    name = "A"

    def __init__(self, params: StrategyParams = DEFAULT_PARAMS):
        self._params = params

    def decide(self, snapshot: ObservationSnapshot) -> OrderProposal | None:
        return plan_order(snapshot, strategy_name=self.name, params=self._params)
