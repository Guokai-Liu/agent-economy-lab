"""Frozen empirical multiplier table used by strategy B (and, in M2, shown to C).

This is the PUBLIC heuristic table from the planning doc: it is deliberately NOT
the generator's private truth (closure 1.5 / sports water 1.8 / sports onigiri
1.2).  The mismatch is intentional - B's job is to read announcements with
reasonable priors, not to know the answer.  It is a heuristic, not an optimal
inventory model.

D-03: when several effects hit the same SKU on the same day the multipliers
MULTIPLY (e.g. onigiri 1.3 x 1.1 = 1.43).

Treat the table as read-only: nothing in the code base mutates it, and
``tests/test_strategy_b_demo.py`` pins its values.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Mapping

EMPIRICAL_MULTIPLIERS: Mapping[str, Mapping[str, Fraction]] = {
    # canteen closed: food +30%
    "canteen_closure": {"onigiri": Fraction(13, 10), "bread": Fraction(13, 10)},
    # sports meet: water +50%, onigiri +10%
    "sports_meet": {"water": Fraction(3, 2), "onigiri": Fraction(11, 10)},
}
