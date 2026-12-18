"""``sudden_closure`` - frozen blind scenario 2: two short-notice canteen closures.

Different from ``demo``: other canteens (West / South), other dates (12-13 and
23-24), relative-date wording ("明后天", "明天、后天"), and an explicit
re-opening hint ("第14天恢复正常营业") that must NOT be read as a closure day.

Ground truth (private; never shown to strategies):
  K001  West canteen closed on days 12-13:  onigiri x1.6, bread x1.4, water x1.1
  K002  South canteen closed on days 23-24: onigiri x1.5, bread x1.6
Real multipliers differ from strategy B's public heuristic table on purpose.

The texts below are fixed for evaluation suites ``eval_v1`` / ``retest_v1``;
do not edit them (add a new scenario instead).
"""

from __future__ import annotations

from economy.models import Announcement
from economy.scenarios.base import build_world
from economy.world import PrivateEvent, World

SUDDEN_ANNOUNCEMENTS: tuple[Announcement, ...] = (
    Announcement(
        id="K001",
        published_day=11,
        title="后勤通知：西区食堂设备检修，明后天暂停营业",
        body="因燃气管道紧急检修，西区食堂明后天暂停营业，第14天恢复正常营业，请同学们错峰用餐。",
    ),
    Announcement(
        id="K002",
        published_day=22,
        title="南区食堂临时停业提醒",
        body="南区食堂因消防检查，明天、后天停业，第25天恢复正常营业。",
    ),
)

SUDDEN_EVENTS: tuple[PrivateEvent, ...] = (
    PrivateEvent(
        event_id="EV-WEST-CLOSURE",
        kind="canteen_closure",
        start_day=12,
        end_day=13,
        multipliers={"onigiri": "1.6", "bread": "1.4", "water": "1.1"},
        announced_by="K001",
    ),
    PrivateEvent(
        event_id="EV-SOUTH-CLOSURE",
        kind="canteen_closure",
        start_day=23,
        end_day=24,
        multipliers={"onigiri": "1.5", "bread": "1.6"},
        announced_by="K002",
    ),
)


def build_sudden_closure(seed: int, days: int) -> World:
    return build_world("sudden_closure", seed, days, SUDDEN_EVENTS, SUDDEN_ANNOUNCEMENTS)
