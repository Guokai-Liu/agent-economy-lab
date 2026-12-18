"""Simulator-PRIVATE world: pre-generated demand and ground-truth events.

Nothing in this module may be imported by ``economy.strategies`` (enforced by
``tests/test_no_leakage.py``).  A ``World`` is immutable input: it is generated
once, then every strategy runs against the same copy from the same initial state.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Mapping, Sequence

from pydantic import BaseModel, ConfigDict, model_validator

from economy.config import SKU_IDS
from economy.models import Announcement


class PrivateEvent(BaseModel):
    """Ground truth behind an announcement.  Never shown to strategies (D-01)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: str
    kind: str
    start_day: int
    end_day: int
    # Real multipliers, as decimal strings so they convert to exact Fractions.
    multipliers: dict[str, str]
    announced_by: str
    retracted_by: str | None = None  # id of the retracting announcement

    def multiplier_for(self, sku: str) -> Fraction:
        return Fraction(self.multipliers.get(sku, "1"))


class World(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    seed: int
    horizon_days: int
    demand: dict[int, dict[str, int]]  # day -> sku -> units  (PRIVATE)
    announcements: tuple[Announcement, ...]  # public once published
    events: tuple[PrivateEvent, ...] = ()  # PRIVATE ground truth

    @model_validator(mode="after")
    def _check(self) -> "World":
        for d in range(1, self.horizon_days + 1):
            row = self.demand.get(d)
            if row is None:
                raise ValueError(f"demand missing for day {d}")
            for sku, q in row.items():
                if q < 0:
                    raise ValueError(f"negative demand day={d} sku={sku}")
        ids = [a.id for a in self.announcements]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate announcement ids")
        return self

    @classmethod
    def fixed(
        cls,
        demand: Mapping[int, Mapping[str, int]],
        horizon_days: int,
        announcements: Sequence[Announcement] = (),
        events: Sequence[PrivateEvent] = (),
        name: str = "fixed",
        seed: int = 0,
        skus: Sequence[str] = SKU_IDS,
    ) -> "World":
        """Inject hand-written demand (missing days / SKUs default to 0)."""
        full = {
            d: {s: int(demand.get(d, {}).get(s, 0)) for s in skus}
            for d in range(1, horizon_days + 1)
        }
        return cls(
            name=name,
            seed=seed,
            horizon_days=horizon_days,
            demand=full,
            announcements=tuple(announcements),
            events=tuple(events),
        )
