"""Public store rules, catalog and calendar.

Everything here is *public knowledge*: strategies may see it (it ships inside
the observation snapshot).  Generator-private parameters (base demand means,
event multipliers) live in ``economy.scenarios`` and are NOT imported here.

All money is integer cents.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def weekday_index(day: int) -> int:
    """D-02: day 1 is a Monday.  0 = Monday ... 6 = Sunday."""
    if day < 1:
        raise ValueError(f"sales days start at 1, got {day}")
    return (day - 1) % 7


def is_weekend(day: int) -> bool:
    """Days 6/7, 13/14, 20/21, 27/28 ... are weekends."""
    return weekday_index(day) >= 5


class SkuSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sku: str
    name_zh: str
    unit_cost_cents: int
    unit_price_cents: int
    # Number of sellable days *including the arrival day*.
    # shelf_life_days=1 -> sellable only on the arrival day, scrapped that night.
    shelf_life_days: int


DEFAULT_CATALOG: tuple[SkuSpec, ...] = (
    SkuSpec(sku="onigiri", name_zh="饭团", unit_cost_cents=300, unit_price_cents=500, shelf_life_days=1),
    SkuSpec(sku="bread", name_zh="面包", unit_cost_cents=400, unit_price_cents=700, shelf_life_days=2),
    SkuSpec(sku="water", name_zh="瓶装水", unit_cost_cents=100, unit_price_cents=200, shelf_life_days=30),
)

SKU_IDS: tuple[str, ...] = tuple(s.sku for s in DEFAULT_CATALOG)


class StoreRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    catalog: tuple[SkuSpec, ...] = DEFAULT_CATALOG
    initial_cash_cents: int = 100_000  # 1000 yuan
    # Public day-0 order, delivered on the morning of day 1 and paid on day 0.
    initial_order: dict[str, int] = Field(
        default_factory=lambda: {"onigiri": 20, "bread": 15, "water": 25}
    )
    max_units_per_sku_per_order: int = 80
    default_horizon_days: int = 30

    @property
    def sku_ids(self) -> tuple[str, ...]:
        return tuple(s.sku for s in self.catalog)

    def spec(self, sku: str) -> SkuSpec:
        for s in self.catalog:
            if s.sku == sku:
                return s
        raise KeyError(sku)

    @property
    def unit_costs(self) -> dict[str, int]:
        return {s.sku: s.unit_cost_cents for s in self.catalog}


DEFAULT_RULES = StoreRules()
