"""Rule-based announcement reader for strategy B.

Input is ONLY the public ``Announcement`` (id, published_day, title, body,
retracts_id).  Method:

1. NFKC-normalise, split title+body into sentences (。！？；\\n).
2. Event kind by keywords, per sentence:
     canteen_closure : "食堂" + (停业|停止营业|暂停营业|休业|关闭|停餐|暂停供餐),
                       unless an explicit negation ("食堂…照常营业/不停业") or a
                       cancellation word is in the sentence.
     sports_meet     : "运动会" without a cancellation word.
3. Dates by regex: "第N天", "第N-M天 / 第N—M天 / 第N至M天 / 第N天至第M天",
   relative "今天/明天/后天/大后天/明后天" (relative to published_day).  Dates
   directly attached to a resumption cue ("第11天恢复营业") are dropped so a
   re-opening day is not mistaken for a closure day.
4. Retraction is purely structural: an announcement with ``retracts_id`` is NOT
   parsed for effects (its body may repeat unrelated facts); the referenced
   announcement's effects are removed.  A retraction is final (no un-retracting).
5. De-duplication: identical (kind, day-set) effects from different
   announcements count once (a repost is not a second event).

Known limits (documented in README): Arabic numerals only, no postponement
("延期/改期") semantics, a cancellation without ``retracts_id`` cannot cancel
anything, "食堂" is not distinguished by canteen name.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable, Sequence

from economy.models import Announcement
from economy.strategies.empirical import EMPIRICAL_MULTIPLIERS

_SENT_SPLIT = re.compile(r"[。！？!?；;\n]+")
_PUNCT_SPLIT = re.compile(r"[，,。；;！!？?:：\n]")
_DATE = re.compile(
    r"第\s*(?P<a>\d{1,3})\s*天?\s*[-~–—至到]+\s*第?\s*(?P<b>\d{1,3})\s*天"
    r"|第\s*(?P<s>\d{1,3})\s*天"
    r"|(?P<rel>大后天|明后天|后天|明天|今天)"
)
_REL_OFFSETS = {"今天": (0, 0), "明天": (1, 1), "后天": (2, 2), "大后天": (3, 3), "明后天": (1, 2)}
_RESUME = re.compile(r"恢复|重新营业|重新开放|重开|复课|复工")
_CANCEL = re.compile(r"取消|撤销|撤回|作废|不再举办|不再举行")
_CLOSURE_WORDS = re.compile(r"停业|停止营业|暂停营业|休业|关闭|停餐|暂停供餐")
_CANTEEN_NEGATION = re.compile(r"食堂[^，,。；;]{0,8}(?:不停业|不会停业|照常营业|照常开放|不关闭|不会关闭)")


@dataclass(frozen=True)
class ParsedEffect:
    announcement_id: str
    kind: str
    days: frozenset[int]


def _normalise(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _sentences(a: Announcement) -> list[str]:
    text = _normalise(f"{a.title}。{a.body}")
    return [s.strip() for s in _SENT_SPLIT.split(text) if s.strip()]


def _near_resume(sentence: str, m: re.Match[str]) -> bool:
    after = _PUNCT_SPLIT.split(sentence[m.end() : m.end() + 8])[0]
    before = _PUNCT_SPLIT.split(sentence[max(0, m.start() - 8) : m.start()])[-1]
    return bool(_RESUME.search(after) or _RESUME.search(before))


def extract_days(sentence: str, published_day: int) -> set[int]:
    sentence = _normalise(sentence)
    days: set[int] = set()
    for m in _DATE.finditer(sentence):
        if _near_resume(sentence, m):
            continue
        if m.group("rel"):
            lo, hi = _REL_OFFSETS[m.group("rel")]
            days.update(range(published_day + lo, published_day + hi + 1))
        elif m.group("a"):
            a, b = int(m.group("a")), int(m.group("b"))
            days.update(range(min(a, b), max(a, b) + 1))
        else:
            days.add(int(m.group("s")))
    return days


def _is_canteen_closure(s: str) -> bool:
    return (
        "食堂" in s
        and bool(_CLOSURE_WORDS.search(s))
        and not _CANTEEN_NEGATION.search(s)
        and not _CANCEL.search(s)
    )


def _is_sports_meet(s: str) -> bool:
    return "运动会" in s and not _CANCEL.search(s)


_KIND_TESTS = (
    ("canteen_closure", _is_canteen_closure),
    ("sports_meet", _is_sports_meet),
)


def parse_announcement(a: Announcement) -> list[ParsedEffect]:
    """Effects described by one (non-retraction) announcement."""
    if a.retracts_id is not None:
        return []
    sents = _sentences(a)
    effects: list[ParsedEffect] = []
    for kind, test in _KIND_TESTS:
        trig = [s for s in sents if test(s)]
        if not trig:
            continue
        days: set[int] = set()
        for s in trig:
            days |= extract_days(s, a.published_day)
        if not days:  # fall back to dates elsewhere in the announcement
            for s in sents:
                days |= extract_days(s, a.published_day)
        if days:
            effects.append(ParsedEffect(a.id, kind, frozenset(days)))
    return effects


@dataclass(frozen=True)
class ResolvedEffects:
    effects: tuple[ParsedEffect, ...]  # active, de-duplicated
    retracted_ids: tuple[str, ...]  # announcement ids retracted by a visible retraction


def resolve_effects(announcements: Iterable[Announcement]) -> ResolvedEffects:
    anns = sorted(announcements, key=lambda a: (a.published_day, a.id))
    retracted = {a.retracts_id for a in anns if a.retracts_id}
    seen: set[tuple[str, frozenset[int]]] = set()
    out: list[ParsedEffect] = []
    for a in anns:
        if a.id in retracted:
            continue
        for e in parse_announcement(a):
            key = (e.kind, e.days)
            if key in seen:
                continue
            seen.add(key)
            out.append(e)
    return ResolvedEffects(tuple(out), tuple(sorted(retracted)))


def multiplier(effects: Sequence[ParsedEffect], day: int, sku: str) -> Fraction:
    """Product of the frozen empirical factors of every effect active on ``day``."""
    m = Fraction(1)
    for e in effects:
        if day in e.days:
            m *= EMPIRICAL_MULTIPLIERS[e.kind].get(sku, Fraction(1))
    return m
