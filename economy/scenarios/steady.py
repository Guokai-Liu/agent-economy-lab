"""``steady`` - frozen blind scenario 1: no demand shock at all.

Two unrelated campus notices are published.  Neither concerns the canteen or a
sports meet, so a correct reader must NOT change its order because of them
(this probes false alarms of B and of the model agent).  Ground truth: no
private event; demand = base means x weekend factor, Poisson noise only.

The texts below are fixed for evaluation suite ``eval_v1`` / ``retest_v1``;
do not edit them (add a new scenario instead).
"""

from __future__ import annotations

from economy.models import Announcement
from economy.scenarios.base import build_world
from economy.world import PrivateEvent, World

STEADY_ANNOUNCEMENTS: tuple[Announcement, ...] = (
    Announcement(
        id="S001",
        published_day=9,
        title="关于图书馆延长开放时间的通知",
        body="为方便同学们复习备考，图书馆自第12天起每晚开放至22:00，欢迎前往自习。",
    ),
    Announcement(
        id="S002",
        published_day=18,
        title="东门快递驿站设备检修通知",
        body="东门快递驿站因设备检修，第19天暂停营业一天，其余时间照常，请同学们错峰取件。",
    ),
)

STEADY_EVENTS: tuple[PrivateEvent, ...] = ()


def build_steady(seed: int, days: int) -> World:
    return build_world("steady", seed, days, STEADY_EVENTS, STEADY_ANNOUNCEMENTS)
