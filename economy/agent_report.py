"""Run-level metadata of the tool-using agent (strategy C); pure data."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict


class AgentReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    agent_mode: str  # "mock" | "live"
    is_real_model: bool
    model_id: str
    prompt_version: str
    decision_days: int
    max_requests: int
    max_requests_per_day: int
    total_requests: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    tokens_estimated: bool
    estimated_api_cost_usd: float | None  # separate from the virtual store cash; null if unknown
    fallback_days: int
    fallback_rate: float | None  # fallback_days / decision_days; None when no decision day
    fallback_reasons: dict[str, int]
    corrections_used: int
    corrections_succeeded: int
    notice: str


def _nearest_rank(sorted_values: Sequence[int], percentile: float) -> int:
    """Nearest-rank percentile (1-based): smallest value with at least p% <= it."""
    rank = max(1, math.ceil(percentile * len(sorted_values)))
    return sorted_values[rank - 1]


def latency_stats(samples: Iterable[int | None]) -> dict[str, Any]:
    """Summarise per-request ``latency_ms`` values.

    ``None`` values (e.g. transport failures where no response was returned) are
    not timed and are ignored.  All values are integer milliseconds; aggregation
    is deterministic and uses the nearest-rank definition for percentiles.
    The returned keys are JSON-serialisable so they can be embedded in eval
    summaries and reports without extra dependencies.
    """
    values = sorted(int(v) for v in samples if v is not None)
    if not values:
        return {
            "count": 0,
            "total_ms": 0,
            "mean_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "min_ms": None,
            "max_ms": None,
        }
    total = sum(values)
    return {
        "count": len(values),
        "total_ms": total,
        "mean_ms": round(total / len(values), 2),
        "p50_ms": _nearest_rank(values, 0.50),
        "p95_ms": _nearest_rank(values, 0.95),
        "p99_ms": _nearest_rank(values, 0.99),
        "min_ms": values[0],
        "max_ms": values[-1],
    }
