"""``retraction_overlap`` - frozen blind scenario 3: overlap, then a partial retraction.

Timeline (day 1 = Monday; 19 = Friday, 20 = Saturday):
  day 16  R001  announces a campus fun sports meet on day 19
  day 17  R002  (colloquial wording) announces the North canteen closed on days 19 and 20
  day 19  R003  (standard retraction, ``retracts_id="R001"``) cancels the sports meet
                on the morning it would have taken place; the closure stays.

So on the morning of day 18 both announced effects overlap on day 19 (strategy B
multiplies them), and from day 19 only the closure remains.  Public and private
views are consistent: the sports meet is announced on 16 (< start 19), retracted
on 19 (<= start 19), the closure is announced on 17 (< start 19).

Ground truth (private; never shown to strategies):
  EV-SPORTS   day 19 (retracted by R003 -> never happens): water x1.6, onigiri x1.15
  EV-CLOSURE  days 19-20: onigiri x1.55, bread x1.45
Without the retraction the overlap would be multiplicative (onigiri 1.55 x 1.15).

The texts below are fixed for evaluation suites ``eval_v1`` / ``retest_v1``;
do not edit them (add a new scenario instead).
"""

from __future__ import annotations

from economy.models import Announcement
from economy.scenarios.base import build_world
from economy.world import PrivateEvent, World

OVERLAP_ANNOUNCEMENTS: tuple[Announcement, ...] = (
    Announcement(
        id="R001",
        published_day=16,
        title="关于举办校园趣味运动会的通知",
        body="校园趣味运动会定于第19天（周五）全天举行，欢迎同学们报名参加。",
    ),
    Announcement(
        id="R002",
        published_day=17,
        title="友情提醒：北区食堂这两天要停业",
        body="同学们注意啦！北区食堂第19天和第20天都要停业检修，大家提前备好吃的哈~",
    ),
    Announcement(
        id="R003",
        published_day=19,
        title="关于取消校园趣味运动会的通知",
        body="因天气原因，原定第19天的校园趣味运动会取消，北区食堂停业安排不变。",
        retracts_id="R001",
    ),
)

OVERLAP_EVENTS: tuple[PrivateEvent, ...] = (
    PrivateEvent(
        event_id="EV-SPORTS",
        kind="sports_meet",
        start_day=19,
        end_day=19,
        multipliers={"water": "1.6", "onigiri": "1.15"},
        announced_by="R001",
        retracted_by="R003",
    ),
    PrivateEvent(
        event_id="EV-CLOSURE",
        kind="canteen_closure",
        start_day=19,
        end_day=20,
        multipliers={"onigiri": "1.55", "bread": "1.45"},
        announced_by="R002",
    ),
)


def build_retraction_overlap(seed: int, days: int) -> World:
    return build_world("retraction_overlap", seed, days, OVERLAP_EVENTS, OVERLAP_ANNOUNCEMENTS)
