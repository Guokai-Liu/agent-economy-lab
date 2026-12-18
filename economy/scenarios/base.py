"""Generic demand generator shared by all scenarios.

Private parameters (base means, weekend factor) live here, NOT in public config.

lambda(day, sku) = base[sku] * (4/5 if weekend) * prod(multipliers of events
active that day for that sku)          # D-02 / D-03: overlapping events MULTIPLY

Demand is then sampled from a Poisson distribution using an independent,
deterministic RNG stream per (seed, day, sku), so changing one day's inputs can
never shift another day's random draws.
"""

from __future__ import annotations

import hashlib
import math
import random
from fractions import Fraction
from typing import Mapping, Sequence

from economy.config import SKU_IDS, is_weekend
from economy.models import Announcement
from economy.world import PrivateEvent, World

BASE_DAILY_DEMAND: dict[str, int] = {"onigiri": 20, "bread": 15, "water": 25}
WEEKEND_FACTOR = Fraction(4, 5)  # D-02


def stream_rng(seed: int, day: int, sku: str) -> random.Random:
    digest = hashlib.sha256(f"{seed}|{day}|{sku}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def sample_poisson(lam: float, rng: random.Random) -> int:
    """Inversion sampling; deterministic given the RNG stream."""
    if lam <= 0:
        return 0
    u = rng.random()
    p = math.exp(-lam)
    cdf = p
    k = 0
    while u > cdf:
        k += 1
        p *= lam / k
        cdf += p
        if k > lam and p < 1e-18:  # numerical tail guard
            break
    return k


def event_active(event: PrivateEvent, day: int, announced_day: Mapping[str, int]) -> bool:
    """Active inside [start, end] unless retracted on or before ``day``."""
    if not (event.start_day <= day <= event.end_day):
        return False
    if event.retracted_by is not None and day >= announced_day[event.retracted_by]:
        return False
    return True


def expected_demand(
    day: int,
    sku: str,
    events: Sequence[PrivateEvent],
    announced_day: Mapping[str, int],
    base: Mapping[str, int] = BASE_DAILY_DEMAND,
) -> Fraction:
    lam = Fraction(base[sku])
    if is_weekend(day):
        lam *= WEEKEND_FACTOR
    for ev in events:
        if event_active(ev, day, announced_day):
            lam *= ev.multiplier_for(sku)  # multiplicative stacking
    return lam


def validate_story(events: Sequence[PrivateEvent], announcements: Sequence[Announcement]) -> None:
    """Logical consistency between the PUBLIC announcements and the PRIVATE truth.

    * a retraction (``retracts_id``) must point at an earlier, existing announcement;
    * an event is announced (by a non-retraction) strictly BEFORE its first day;
    * an event's retraction arrives after its announcement and no later than the
      event's first day (it is cancelled before / on the morning it would start);
    * public and private views agree: an event whose announcement is retracted
      must be marked ``retracted_by`` that very announcement, and vice versa.
    """
    by_id = {a.id: a for a in announcements}
    retractors: dict[str, list[str]] = {}
    for a in announcements:
        if a.retracts_id is None:
            continue
        target = by_id.get(a.retracts_id)
        if target is None:
            raise ValueError(f"announcement {a.id}: retracts unknown announcement {a.retracts_id}")
        if target.published_day >= a.published_day:
            raise ValueError(f"announcement {a.id}: must be published after the announcement it retracts ({a.retracts_id})")
        retractors.setdefault(a.retracts_id, []).append(a.id)
    for ev in events:
        ann = by_id[ev.announced_by]
        if ann.retracts_id is not None:
            raise ValueError(f"event {ev.event_id}: cannot be announced by a retraction ({ann.id})")
        if ev.start_day > ev.end_day:
            raise ValueError(f"event {ev.event_id}: start_day {ev.start_day} > end_day {ev.end_day}")
        if not ann.published_day < ev.start_day:
            raise ValueError(
                f"event {ev.event_id}: announced on day {ann.published_day} but starts on day {ev.start_day}; "
                "an event must be announced before it starts"
            )
        found = retractors.get(ev.announced_by, [])
        if ev.retracted_by is None:
            if found:
                raise ValueError(f"event {ev.event_id}: announcement {ev.announced_by} is retracted by {found} but the event is not marked retracted")
        else:
            if found != [ev.retracted_by]:
                raise ValueError(f"event {ev.event_id}: retracted_by={ev.retracted_by} does not match the public retraction(s) {found}")
            if by_id[ev.retracted_by].published_day > ev.start_day:
                raise ValueError(f"event {ev.event_id}: retraction arrives on day {by_id[ev.retracted_by].published_day}, after the event starts on day {ev.start_day}")


def build_world(
    name: str,
    seed: int,
    days: int,
    events: Sequence[PrivateEvent],
    announcements: Sequence[Announcement],
    base: Mapping[str, int] = BASE_DAILY_DEMAND,
) -> World:
    announced_day = {a.id: a.published_day for a in announcements}
    for ev in events:
        if ev.announced_by not in announced_day:
            raise ValueError(f"event {ev.event_id}: unknown announcement {ev.announced_by}")
        if ev.retracted_by is not None and ev.retracted_by not in announced_day:
            raise ValueError(f"event {ev.event_id}: unknown retraction {ev.retracted_by}")
    validate_story(events, announcements)
    demand: dict[int, dict[str, int]] = {}
    for day in range(1, days + 1):
        demand[day] = {
            sku: sample_poisson(
                float(expected_demand(day, sku, events, announced_day, base)),
                stream_rng(seed, day, sku),
            )
            for sku in SKU_IDS
        }
    return World(
        name=name,
        seed=seed,
        horizon_days=days,
        demand=demand,
        announcements=tuple(announcements),
        events=tuple(events),
    )
