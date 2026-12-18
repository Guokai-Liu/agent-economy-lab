"""Episode runner: wires a strategy to a fresh engine over an immutable World,
collects decisions / day results and computes the summary metrics."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from economy.agent_report import AgentReport
from economy.config import DEFAULT_RULES, StoreRules
from economy.engine import DayResult, InvariantError, StoreEngine
from economy.models import ObservationSnapshot, OrderProposal, OrderResult, Strategy
from economy.world import World


class DecisionRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    day: int
    strategy: str
    snapshot: ObservationSnapshot  # exactly what the strategy was allowed to know
    proposal: OrderProposal | None
    result: OrderResult | None


class SkuSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    demand_units: int
    unmet_units: int
    received_units: int
    expired_units: int
    expired_cost_cents: int
    terminal_inventory_units: int
    terminal_inventory_cost_cents: int


class StrategySummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy: str
    initial_cash_cents: int
    final_cash_cents: int
    net_profit_cents: int  # == final cash - initial cash (D-04), nothing deducted twice
    revenue_cents: int
    purchases_cents: int  # includes the day-0 order
    demand_units: int
    unmet_units: int
    unmet_rate: float | None  # unmet / demand; None when demand == 0
    received_units: int
    expired_units: int  # shelf-life scrapping ONLY
    expired_rate: float | None  # expired / received; None when received == 0
    expired_cost_cents: int  # informational; already inside purchases
    terminal_inventory_units: int  # D-04: reported separately
    terminal_inventory_cost_cents: int  # D-04: informational; NOT deducted again
    rejected_orders: int
    per_sku: dict[str, SkuSummary]


class EpisodeResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy: str
    days: tuple[DayResult, ...]
    decisions: tuple[DecisionRecord, ...]
    summary: StrategySummary
    agent: AgentReport | None = None  # only strategies with a model behind them (C) fill this


def run_episode(world: World, strategy: Strategy, rules: StoreRules | None = None) -> EpisodeResult:
    rules = rules or DEFAULT_RULES
    engine = StoreEngine(world, rules)
    decisions: list[DecisionRecord] = []
    days: list[DayResult] = []
    while engine.day < world.horizon_days:
        engine.begin_day()
        if engine.day < world.horizon_days:  # D-04: no order on the final day
            snap = engine.snapshot()
            # The strategy gets a private deep copy; the recorded snapshot stays pristine.
            proposal = strategy.decide(snap.model_copy(deep=True))
            result = engine.submit_order(proposal) if proposal is not None else None
            decisions.append(
                DecisionRecord(
                    day=engine.day, strategy=strategy.name, snapshot=snap, proposal=proposal, result=result
                )
            )
        days.append(engine.end_day())
    summary = summarize(strategy.name, days, rules)
    report_fn = getattr(strategy, "agent_report", None)
    agent = report_fn() if callable(report_fn) else None
    return EpisodeResult(
        strategy=strategy.name, days=tuple(days), decisions=tuple(decisions), summary=summary, agent=agent
    )


def _rate(num: int, den: int) -> float | None:
    return None if den == 0 else round(num / den, 6)


def summarize(name: str, days: list[DayResult], rules: StoreRules) -> StrategySummary:
    skus = rules.sku_ids
    per: dict[str, dict[str, int]] = {
        s: dict(d=0, u=0, r=0, e=0, ec=0, t=0, tc=0) for s in skus
    }
    revenue = 0
    purchases = sum(q * rules.spec(s).unit_cost_cents for s, q in rules.initial_order.items())
    rejected = 0
    for d in days:
        revenue += d.revenue_cents
        purchases += d.order_cost_cents
        rejected += sum(1 for a in d.order_attempts if not a.accepted)
        for s in skus:
            r = d.per_sku[s]
            p = per[s]
            p["d"] += r.demand
            p["u"] += r.unmet
            p["r"] += r.received
            p["e"] += r.expired
            p["ec"] += r.expired_cost_cents
            p["t"] += r.terminal_units
            p["tc"] += r.terminal_cost_cents
    # day-0 delivery is received on day 1 and is already counted via per_sku[...].received
    final_cash = days[-1].cash_close_cents
    net = final_cash - rules.initial_cash_cents
    if net != revenue - purchases:
        raise InvariantError("net profit != revenue - purchases")
    demand = sum(p["d"] for p in per.values())
    unmet = sum(p["u"] for p in per.values())
    received = sum(p["r"] for p in per.values())
    expired = sum(p["e"] for p in per.values())
    return StrategySummary(
        strategy=name,
        initial_cash_cents=rules.initial_cash_cents,
        final_cash_cents=final_cash,
        net_profit_cents=net,
        revenue_cents=revenue,
        purchases_cents=purchases,
        demand_units=demand,
        unmet_units=unmet,
        unmet_rate=_rate(unmet, demand),
        received_units=received,
        expired_units=expired,
        expired_rate=_rate(expired, received),
        expired_cost_cents=sum(p["ec"] for p in per.values()),
        terminal_inventory_units=sum(p["t"] for p in per.values()),
        terminal_inventory_cost_cents=sum(p["tc"] for p in per.values()),
        rejected_orders=rejected,
        per_sku={
            s: SkuSummary(
                demand_units=p["d"],
                unmet_units=p["u"],
                received_units=p["r"],
                expired_units=p["e"],
                expired_cost_cents=p["ec"],
                terminal_inventory_units=p["t"],
                terminal_inventory_cost_cents=p["tc"],
            )
            for s, p in per.items()
        },
    )
