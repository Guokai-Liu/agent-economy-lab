"""Strategy B - announcement rule: A + keyword/date parsing + retraction tracking.

Reads ONLY the snapshot (public announcements + own history).  Never imports
the engine, the world or any scenario module.
"""

from __future__ import annotations

from economy.models import ObservationSnapshot, OrderProposal
from economy.strategies.common import DEFAULT_PARAMS, StrategyParams, plan_order
from economy.strategies.parser import multiplier, resolve_effects


class AnnouncementRuleStrategy:
    name = "B"

    def __init__(self, params: StrategyParams = DEFAULT_PARAMS):
        self._params = params

    def decide(self, snapshot: ObservationSnapshot) -> OrderProposal | None:
        resolved = resolve_effects(snapshot.announcements)
        effects = resolved.effects
        day, target_day = snapshot.day, snapshot.day + 1

        def mult(d: int, sku: str):
            return multiplier(effects, d, sku)

        relevant = tuple(e for e in effects if day in e.days or target_day in e.days)
        cited = tuple(sorted({e.announcement_id for e in relevant}))
        effects_trace = [
            {
                "announcement_id": e.announcement_id,
                "kind": e.kind,
                "days": sorted(e.days),
                "relevant_to_today_or_target": e in relevant,
            }
            for e in effects
        ]
        return plan_order(
            snapshot,
            strategy_name=self.name,
            params=self._params,
            multiplier_fn=mult,
            cited_ids=cited,
            effects_trace=effects_trace,
            retracted_ids=resolved.retracted_ids,
        )
