"""Scenario registry (D-05).

The simulation core knows nothing about specific storylines: a scenario is just
a function ``(seed, days) -> World``.  Registered here:

* ``demo``               hand-written storyline (days 7-10), seed 42
* ``steady``             M3 blind scenario: only unrelated notices
* ``sudden_closure``     M3 blind scenario: short-notice canteen closures
* ``retraction_overlap`` M3 blind scenario: overlapping events, one retracted

The frozen evaluation suites (seeds) live in ``economy.scenarios.suites``.
"""

from __future__ import annotations

from typing import Callable

from economy.world import World

ScenarioBuilder = Callable[[int, int], World]

_REGISTRY: dict[str, ScenarioBuilder] = {}


def register_scenario(name: str, builder: ScenarioBuilder) -> None:
    if name in _REGISTRY:
        raise ValueError(f"scenario '{name}' already registered")
    _REGISTRY[name] = builder


def available_scenarios() -> list[str]:
    return sorted(_REGISTRY)


def build_scenario(name: str, seed: int, days: int) -> World:
    try:
        builder = _REGISTRY[name]
    except KeyError:
        raise KeyError(
            f"unknown scenario '{name}'; available: {', '.join(available_scenarios())}"
        ) from None
    return builder(seed, days)


from economy.scenarios import demo as _demo  # noqa: E402  (registers 'demo')
from economy.scenarios.retraction_overlap import build_retraction_overlap  # noqa: E402
from economy.scenarios.steady import build_steady  # noqa: E402
from economy.scenarios.sudden_closure import build_sudden_closure  # noqa: E402

register_scenario("demo", _demo.build)
register_scenario("steady", build_steady)
register_scenario("sudden_closure", build_sudden_closure)
register_scenario("retraction_overlap", build_retraction_overlap)
