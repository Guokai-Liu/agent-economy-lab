"""Public, strategy-visible data contracts.

D-01: the public ``Announcement`` carries ONLY ``id``, ``published_day``,
``title``, ``body`` and an optional ``retracts_id``.  Event type, true
effective-day range and true multipliers never appear in any model in this
module; they live in ``economy.world`` (simulator-private).

All models are frozen and forbid extra fields, so a stray private field cannot
be smuggled into a snapshot by accident.
"""

from __future__ import annotations

from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from economy.config import SkuSpec


class _Public(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Announcement(_Public):
    id: str
    published_day: int
    title: str
    body: str
    retracts_id: str | None = None


class InventoryBatch(_Public):
    """A live stock batch.  ``expiry_day`` is the LAST day it can be sold; it is
    scrapped on the night of that day."""

    sku: str
    units: int
    received_day: int
    expiry_day: int


class DailySales(_Public):
    """What a store owner can observe about a past day: units sold and whether
    the shelf was empty afterwards.  Unmet demand is NOT included (it stays on
    the evaluator side)."""

    day: int
    units_sold: dict[str, int]
    sold_out: dict[str, bool]


class ObservationSnapshot(_Public):
    """Read-only view handed to a strategy on the morning of ``day``."""

    day: int
    cash_cents: int
    inventory: tuple[InventoryBatch, ...]
    announcements: tuple[Announcement, ...]  # published_day <= day only
    sales_history: tuple[DailySales, ...]  # days 1 .. day-1 only
    catalog: tuple[SkuSpec, ...]
    max_units_per_sku_per_order: int


class OrderProposal(_Public):
    """A strategy's (or, in M2, a model's) purchase proposal for ``target_day``.

    Only integers are accepted for quantities; validation of the *business*
    rules (cap, budget, duplicates ...) is done by the engine so that every
    rejection has a machine-readable reason."""

    target_day: int
    quantities: dict[str, StrictInt]
    cited_announcement_ids: tuple[str, ...] = ()
    rationale: str = ""
    trace: dict[str, Any] = Field(default_factory=dict)


class OrderResult(_Public):
    accepted: bool
    reasons: tuple[str, ...] = ()
    placed_day: int
    target_day: int | None = None
    quantities: dict[str, int] = Field(default_factory=dict)
    total_cost_cents: int = 0


class Strategy(Protocol):
    """Minimal strategy interface (kept identical for the M2 tool-using agent).

    A strategy sees ONLY the snapshot.  Returning ``None`` means "no order"."""

    name: str

    def decide(self, snapshot: ObservationSnapshot) -> OrderProposal | None: ...
