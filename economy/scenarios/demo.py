"""Hand-written demo storyline (days 7-10).

  day 7   N001  announces a sports meet on day 10
  day 8   N002  announces the east canteen is closed on days 9-10
  day 9   N003  RETRACTS the sports meet (retracts_id=N001); canteen closure stays

Ground truth (private): closure multiplies onigiri & bread demand by 1.5; the
sports meet would multiply water by 1.8 and onigiri by 1.2.  Because the meet is
retracted on day 9, day-10 onigiri demand is 1.5x (NOT 1.5 x 1.2 = 1.8x).

The public texts below are the ONLY thing a strategy ever sees of this story.
"""

from __future__ import annotations

from economy.models import Announcement
from economy.scenarios.base import build_world
from economy.world import PrivateEvent, World

ANNOUNCEMENTS: tuple[Announcement, ...] = (
    Announcement(
        id="N001",
        published_day=7,
        title="关于第10天举办秋季运动会的通知",
        body="学校定于第10天（周三）举办秋季运动会，全天校内活动，请同学们提前做好准备。",
    ),
    Announcement(
        id="N002",
        published_day=8,
        title="关于东区食堂临时停业的通知",
        body="因设备检修，东区食堂将于第9—10天临时停业。恢复营业时间另行通知。",
    ),
    Announcement(
        id="N003",
        published_day=9,
        title="关于取消第10天秋季运动会的通知",
        body="因天气原因，原定第10天的秋季运动会取消。东区食堂第9—10天临时停业安排不变。",
        retracts_id="N001",
    ),
)

EVENTS: tuple[PrivateEvent, ...] = (
    PrivateEvent(
        event_id="EV-SPORTS",
        kind="sports_meet",
        start_day=10,
        end_day=10,
        multipliers={"water": "1.8", "onigiri": "1.2"},
        announced_by="N001",
        retracted_by="N003",
    ),
    PrivateEvent(
        event_id="EV-CANTEEN",
        kind="canteen_closure",
        start_day=9,
        end_day=10,
        multipliers={"onigiri": "1.5", "bread": "1.5"},
        announced_by="N002",
    ),
)


def build(seed: int, days: int) -> World:
    return build_world("demo", seed, days, EVENTS, ANNOUNCEMENTS)
