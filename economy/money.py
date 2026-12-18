"""Money helpers.  Amounts are ints (cents); no float ever touches money."""

from __future__ import annotations


def fmt_yuan(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{sign}¥{c // 100:,}.{c % 100:02d}"
