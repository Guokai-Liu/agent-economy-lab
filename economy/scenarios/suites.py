"""Frozen evaluation suites (M3).  Pure data - no strategy or engine import.

* ``eval_v1``   main blind evaluation : 3 scenarios x seeds (101, 102, 103) = 9 episodes
* ``retest_v1`` independent re-test   : 3 scenarios x seeds (201, 202, 203) = 9 episodes
                reserved for "failure review -> one change -> re-test on NEW seeds";
                it must never be mixed with ``eval_v1``.
* ``demo`` seed 42 belongs to the hand-written demo storyline only.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

DEMO_SEED = 42
SUITE_SCENARIOS: tuple[str, ...] = ("steady", "sudden_closure", "retraction_overlap")


class SuiteSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    scenarios: tuple[str, ...]
    seeds: tuple[int, ...]
    purpose: str

    @property
    def episodes(self) -> int:
        return len(self.scenarios) * len(self.seeds)


SUITES: dict[str, SuiteSpec] = {
    "eval_v1": SuiteSpec(
        name="eval_v1",
        scenarios=SUITE_SCENARIOS,
        seeds=(101, 102, 103),
        purpose="main blind evaluation (frozen)",
    ),
    "retest_v1": SuiteSpec(
        name="retest_v1",
        scenarios=SUITE_SCENARIOS,
        seeds=(201, 202, 203),
        purpose="independent re-test after a post-mortem change (frozen; never mix with eval_v1)",
    ),
}


def available_suites() -> list[str]:
    return sorted(SUITES)


def get_suite(name: str) -> SuiteSpec:
    try:
        return SUITES[name]
    except KeyError:
        raise KeyError(f"unknown suite '{name}'; available: {', '.join(available_suites())}") from None


def seed_owner(seed: int) -> str | None:
    """Which frozen set a seed is reserved for (``demo`` / suite name), else None."""
    if seed == DEMO_SEED:
        return "demo"
    for suite in SUITES.values():
        if seed in suite.seeds:
            return suite.name
    return None
