"""Deterministic store engine - the ONLY component allowed to touch the ledger.

Per-day timeline (planning doc section 3):

    begin_day()   goods ordered yesterday arrive (shelf life counts from today)
    snapshot()    strategy gets a read-only view: cash, batches, announcements
                  published <= today, sales history up to yesterday
    submit_order  at most one order, paid immediately from cash on hand,
                  delivered tomorrow morning
    end_day()     today's demand is revealed -> FIFO sales (earliest expiry first)
                  -> overnight scrapping -> ledger & inventory invariant checks

Final day (D-04): no order; unexpired leftovers are liquidated at zero salvage
and reported as ``terminal_*`` (never mixed into ``expired``, never deducted
from net profit a second time).
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict

from economy.config import DEFAULT_RULES, StoreRules, is_weekend, weekday_index
from economy.models import (
    DailySales,
    InventoryBatch,
    ObservationSnapshot,
    OrderProposal,
    OrderResult,
)
from economy.ordering import order_cost_cents, validate_order
from economy.world import World


class EngineError(RuntimeError):
    """Misuse of the engine API (wrong phase etc.)."""


class InvariantError(RuntimeError):
    """A conservation / non-negativity check failed - always a bug."""


@dataclass
class _Batch:
    sku: str
    units: int
    received_day: int
    expiry_day: int


@dataclass(frozen=True)
class LedgerEntry:
    day: int
    kind: str  # "purchase" | "sales"
    sku: str | None
    amount_cents: int  # signed: purchases negative, sales positive


class SkuDayResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    demand: int
    available: int  # carried-over stock + today's arrivals
    sold: int
    unmet: int
    received: int
    expired: int
    expired_cost_cents: int
    closing_units: int
    terminal_units: int
    terminal_cost_cents: int
    ordered_units: int  # accepted order placed today (arrives tomorrow)


class DayResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    day: int
    weekday: int
    is_weekend: bool
    cash_open_cents: int  # morning cash, before today's order
    order_cost_cents: int
    revenue_cents: int
    cash_close_cents: int
    order_attempts: tuple[OrderResult, ...]
    per_sku: dict[str, SkuDayResult]


class StoreEngine:
    def __init__(self, world: World, rules: StoreRules | None = None):
        self._world = world
        self._rules = rules or DEFAULT_RULES
        self._horizon = world.horizon_days
        self._day = 0
        self._cash = self._rules.initial_cash_cents
        self._batches: list[_Batch] = []
        self._pending: dict[int, dict[str, int]] = {}
        self._ledger: list[LedgerEntry] = []
        self._history: list[DailySales] = []
        self._phase = "init"  # init -> ordering -> closed -> ordering ...
        self._ordered_today = False
        self._attempts: list[OrderResult] = []
        self._accepted_qty: dict[str, int] = {}
        self._cash_open = self._cash
        self._received: dict[str, int] = {}
        self._place_initial_order()

    # ------------------------------------------------------------------ props
    @property
    def day(self) -> int:
        return self._day

    @property
    def cash_cents(self) -> int:
        return self._cash

    @property
    def horizon_days(self) -> int:
        return self._horizon

    @property
    def rules(self) -> StoreRules:
        return self._rules

    @property
    def ledger(self) -> tuple[LedgerEntry, ...]:
        return tuple(self._ledger)

    def inventory_batches(self) -> tuple[InventoryBatch, ...]:
        order = {s: i for i, s in enumerate(self._rules.sku_ids)}
        live = sorted(
            (b for b in self._batches if b.units > 0),
            key=lambda b: (order[b.sku], b.expiry_day, b.received_day),
        )
        return tuple(
            InventoryBatch(sku=b.sku, units=b.units, received_day=b.received_day, expiry_day=b.expiry_day)
            for b in live
        )

    # --------------------------------------------------------------- day 0
    def _place_initial_order(self) -> None:
        qty = {s: int(self._rules.initial_order.get(s, 0)) for s in self._rules.sku_ids}
        cost = order_cost_cents(qty, self._rules.unit_costs)
        if cost > self._cash:
            raise InvariantError("initial order exceeds initial cash")
        for sku, q in qty.items():
            if q:
                amt = -q * self._rules.spec(sku).unit_cost_cents
                self._ledger.append(LedgerEntry(0, "purchase", sku, amt))
        self._cash -= cost
        self._pending[1] = qty

    # -------------------------------------------------------------- lifecycle
    def begin_day(self) -> None:
        if self._phase == "ordering":
            raise EngineError("previous day not closed (call end_day first)")
        if self._day >= self._horizon:
            raise EngineError("episode already finished")
        self._day += 1
        day = self._day
        self._cash_open = self._cash
        self._ordered_today = False
        self._attempts = []
        self._accepted_qty = {s: 0 for s in self._rules.sku_ids}
        self._received = {s: 0 for s in self._rules.sku_ids}
        for sku, units in self._pending.pop(day, {}).items():
            if units > 0:
                shelf = self._rules.spec(sku).shelf_life_days
                # D-: shelf life counts from the ARRIVAL day.
                self._batches.append(_Batch(sku, units, day, day + shelf - 1))
                self._received[sku] = units
        self._phase = "ordering"

    def snapshot(self) -> ObservationSnapshot:
        self._require_phase("ordering")
        visible = sorted(
            (a for a in self._world.announcements if a.published_day <= self._day),
            key=lambda a: (a.published_day, a.id),
        )
        return ObservationSnapshot(
            day=self._day,
            cash_cents=self._cash,
            inventory=self.inventory_batches(),
            announcements=tuple(visible),
            sales_history=tuple(h.model_copy(deep=True) for h in self._history),
            catalog=self._rules.catalog,
            max_units_per_sku_per_order=self._rules.max_units_per_sku_per_order,
        )

    def submit_order(self, proposal: OrderProposal) -> OrderResult:
        self._require_phase("ordering")
        reasons = validate_order(
            proposal,
            day=self._day,
            horizon_days=self._horizon,
            cash_cents=self._cash,
            already_ordered=self._ordered_today,
            rules=self._rules,
        )
        qty = {s: int(proposal.quantities.get(s, 0)) for s in self._rules.sku_ids}
        if reasons:
            res = OrderResult(
                accepted=False,
                reasons=tuple(reasons),
                placed_day=self._day,
                target_day=proposal.target_day,
                quantities=dict(proposal.quantities),
                total_cost_cents=0,
            )
            self._attempts.append(res)
            return res

        cost = order_cost_cents(qty, self._rules.unit_costs)
        for sku, q in qty.items():
            if q:
                self._ledger.append(
                    LedgerEntry(self._day, "purchase", sku, -q * self._rules.spec(sku).unit_cost_cents)
                )
        self._cash -= cost
        if self._cash < 0:
            raise InvariantError("cash went negative on purchase")
        self._pending[self._day + 1] = qty
        self._ordered_today = True
        self._accepted_qty = dict(qty)
        res = OrderResult(
            accepted=True,
            placed_day=self._day,
            target_day=self._day + 1,
            quantities=qty,
            total_cost_cents=cost,
        )
        self._attempts.append(res)
        return res

    def end_day(self) -> DayResult:
        self._require_phase("ordering")
        day = self._day
        final = day == self._horizon
        demand_row = self._world.demand[day]
        per_sku: dict[str, SkuDayResult] = {}
        sold_units: dict[str, int] = {}
        sold_out: dict[str, bool] = {}
        revenue = 0

        for sku in self._rules.sku_ids:
            spec = self._rules.spec(sku)
            mine = [b for b in self._batches if b.sku == sku]
            available = sum(b.units for b in mine)
            demand = int(demand_row.get(sku, 0))

            # FIFO = earliest expiry first (ties: earlier arrival).
            remaining = demand
            sold = 0
            for b in sorted(mine, key=lambda b: (b.expiry_day, b.received_day)):
                take = min(b.units, remaining)
                b.units -= take
                remaining -= take
                sold += take
            unmet = remaining
            sku_revenue = sold * spec.unit_price_cents
            if sku_revenue:
                self._ledger.append(LedgerEntry(day, "sales", sku, sku_revenue))
                self._cash += sku_revenue
            revenue += sku_revenue
            sold_units[sku] = sold
            sold_out[sku] = (available - sold) == 0

            # Overnight scrapping: batches whose last sellable day is today.
            expired = 0
            for b in mine:
                if b.units > 0 and b.expiry_day <= day:
                    expired += b.units
                    b.units = 0

            # D-04: on the final day, what is left (not expired) is terminal inventory.
            terminal = 0
            if final:
                for b in mine:
                    terminal += b.units
                    b.units = 0

            closing = sum(b.units for b in mine)
            if available - sold - expired - terminal != closing or closing < 0:
                raise InvariantError(f"inventory not conserved day={day} sku={sku}")

            per_sku[sku] = SkuDayResult(
                demand=demand,
                available=available,
                sold=sold,
                unmet=unmet,
                received=self._received[sku],
                expired=expired,
                expired_cost_cents=expired * spec.unit_cost_cents,
                closing_units=closing,
                terminal_units=terminal,
                terminal_cost_cents=terminal * spec.unit_cost_cents,
                ordered_units=self._accepted_qty.get(sku, 0),
            )

        self._batches = [b for b in self._batches if b.units > 0]
        order_cost = sum(
            -e.amount_cents for e in self._ledger if e.day == day and e.kind == "purchase"
        )
        self._check_cash(day, order_cost, revenue)

        self._history.append(DailySales(day=day, units_sold=sold_units, sold_out=sold_out))
        self._phase = "closed"
        return DayResult(
            day=day,
            weekday=weekday_index(day),
            is_weekend=is_weekend(day),
            cash_open_cents=self._cash_open,
            order_cost_cents=order_cost,
            revenue_cents=revenue,
            cash_close_cents=self._cash,
            order_attempts=tuple(self._attempts),
            per_sku=per_sku,
        )

    # ------------------------------------------------------------ invariants
    def _check_cash(self, day: int, order_cost: int, revenue: int) -> None:
        if self._cash < 0:
            raise InvariantError(f"negative cash on day {day}")
        # (1) day identity: close = open - purchases + revenue
        if self._cash != self._cash_open - order_cost + revenue:
            raise InvariantError(f"daily cash flow not conserved on day {day}")
        # (2) ledger identity: cash == initial + sum(all ledger entries so far)
        if self._cash != self._rules.initial_cash_cents + sum(e.amount_cents for e in self._ledger):
            raise InvariantError(f"cash does not match ledger on day {day}")

    def _require_phase(self, phase: str) -> None:
        if self._phase != phase:
            raise EngineError(f"engine is in phase '{self._phase}', expected '{phase}'")
