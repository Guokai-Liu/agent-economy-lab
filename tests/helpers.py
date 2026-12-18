"""Small helpers shared by the tests (no business logic here)."""

from __future__ import annotations

from economy.config import SKU_IDS
from economy.models import Announcement, ObservationSnapshot, OrderProposal
from economy.world import World


def order(day: int, onigiri: int = 0, bread: int = 0, water: int = 0) -> OrderProposal:
    """Proposal placed on ``day`` for delivery on ``day + 1``."""
    return OrderProposal(
        target_day=day + 1,
        quantities={"onigiri": onigiri, "bread": bread, "water": water},
    )


def batches(engine, sku: str) -> list[tuple[int, int, int]]:
    """Live batches of one SKU as (units, received_day, expiry_day)."""
    return [
        (b.units, b.received_day, b.expiry_day)
        for b in engine.inventory_batches()
        if b.sku == sku
    ]


def units_by_sku(snapshot: ObservationSnapshot) -> dict[str, int]:
    out: dict[str, int] = {}
    for b in snapshot.inventory:
        out[b.sku] = out.get(b.sku, 0) + b.units
    return out


class ScriptedStrategy:
    """Orders fixed quantities on fixed days (anything else: no order)."""

    name = "S"

    def __init__(self, plan: dict[int, tuple[int, int, int]]):
        self._plan = plan

    def decide(self, snapshot: ObservationSnapshot) -> OrderProposal | None:
        q = self._plan.get(snapshot.day)
        return None if q is None else order(snapshot.day, *q)


def fixed_world(demand: dict[int, dict[str, int]], horizon_days: int) -> World:
    return World.fixed(demand, horizon_days)


def mutate_future(world, t):
    """Same world up to (and including) the morning of day t; different afterwards:
    demand of days >= t is altered, announcements published after t are replaced
    (a new sports meet, a new closure, and a retraction of the real closure)."""
    demand = {d: dict(row) for d, row in world.demand.items()}
    for d in range(t, world.horizon_days + 1):
        for i, sku in enumerate(SKU_IDS):
            demand[d][sku] += 7 + (d + i) % 5
    kept = tuple(a for a in world.announcements if a.published_day <= t)
    extra = ()
    if t + 1 <= world.horizon_days:
        extra = (
            Announcement(id="X901", published_day=t + 1, title=f"关于第{t + 3}天举办运动会的通知", body=f"第{t + 3}天全天举行。"),
            Announcement(id="X902", published_day=t + 1, title="食堂临时停业通知", body=f"东区食堂第{t + 2}-{t + 3}天停业。"),
            Announcement(id="X903", published_day=t + 1, title="撤回通知", body="见公告 N002。", retracts_id="N002"),
        )
    return world.model_copy(update={"demand": demand, "announcements": kept + extra})


# ----------------------------------------------------------------------------- M2
import json as _json

from economy.engine import StoreEngine
from economy.llm.base import ChatRequest, ChatResponse, Usage
from economy.llm.mock import MockAdapter


def day1_snapshot() -> ObservationSnapshot:
    """Morning of day 1: cash 855 yuan, stock 20/15/25, no history, no announcements."""
    eng = StoreEngine(World.fixed({}, horizon_days=5))
    eng.begin_day()
    return eng.snapshot()


def tool_call_msg(name: str, args: dict | None = None, call_id: str = "c1") -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": _json.dumps(args or {})}}
        ],
    }


def final_msg(quantities: dict, target_day: int = 2, cited: list | None = None, rationale: str = "测试依据") -> dict:
    body = {"target_day": target_day, "quantities": quantities, "cited_announcement_ids": cited or [], "rationale": rationale}
    return {"role": "assistant", "content": _json.dumps(body, ensure_ascii=False)}


def text_msg(text: str) -> dict:
    return {"role": "assistant", "content": text}


class ScriptedAdapter:
    """Replays a fixed list of assistant messages / exceptions (one per request)."""

    agent_mode = "mock"
    is_real_model = False
    model_id = "scripted"

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests = []

    def chat(self, request):
        self.requests.append(request)
        if not self.steps:
            raise AssertionError("ScriptedAdapter ran out of steps")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return ChatResponse(message=step, usage=Usage(10, 5, True), latency_ms=7)

    def estimate_cost_usd(self, prompt_tokens, completion_tokens):
        return None


def user_payload(request) -> dict:
    return _json.loads(request.messages[1]["content"])


FAKE_KEY = "sk-test-FAKE-0123456789abcdef"  # never a real credential
LIVE_ENV = {"LLM_API_KEY": FAKE_KEY, "LLM_MODEL": "test-model", "LLM_BASE_URL": "https://llm.example.test/v1/"}


def openai_response(message: dict, prompt_tokens: int = 1000, completion_tokens: int = 50) -> tuple[int, bytes]:
    body = {"choices": [{"message": message}], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}}
    return 200, _json.dumps(body).encode("utf-8")


def fake_llm_transport(fail_days=(), fail_status: int = 500, echo: str = "", brain=None):
    """An in-process 'OpenAI server' for the live adapter: behaves like a well-behaved model
    (tool round, quote round, final order) and fails with ``fail_status`` on ``fail_days``;
    the error body echoes ``echo`` (e.g. the API key) to prove the adapter scrubs it."""
    brain = brain if brain is not None else MockAdapter("valid")
    calls: list[dict] = []

    def transport(url, headers, body, timeout_s):
        data = _json.loads(body.decode("utf-8"))
        calls.append({"url": url, "headers": dict(headers), "data": data, "timeout_s": timeout_s})
        day = int(_json.loads(data["messages"][1]["content"])["day"])
        if day in fail_days:
            return fail_status, f"upstream failure for key {echo}".encode("utf-8")
        reply = brain.chat(ChatRequest(messages=tuple(data["messages"]), tools=tuple(data["tools"])))
        return openai_response(dict(reply.message))

    transport.calls = calls
    return transport


# ----------------------------------------------------------------------------- M3
class BiasedMockAdapter:
    """Offline mock model that DEVIATES from strategy B so evaluation statistics are
    non-trivial: every final order is scaled by ``pct``/100 (floored, capped at 80)
    on the selected decision days.  Orders stay valid (no fault), so C != B only
    through the model's own choice - exactly what the eval/inspect-diff tests need."""

    agent_mode = "mock"
    is_real_model = False
    model_id = "mock-biased"

    def __init__(self, pct: int = 130, days=None):
        self._inner = MockAdapter("valid")
        self._pct = pct
        self._days = None if days is None else set(days)

    def estimate_cost_usd(self, prompt_tokens, completion_tokens):
        return None

    def chat(self, request):
        resp = self._inner.chat(request)
        msg = resp.message
        if msg.get("content") and not msg.get("tool_calls"):
            body = _json.loads(msg["content"])
            if self._days is None or (body["target_day"] - 1) in self._days:
                body["quantities"] = {k: min(80, v * self._pct // 100) for k, v in body["quantities"].items()}
                body["rationale"] = "[mock-biased] 按 forecast_sales 参考量缩放后下单"
                msg = {"role": "assistant", "content": _json.dumps(body, ensure_ascii=False)}
        return ChatResponse(message=msg, usage=resp.usage, latency_ms=0)


# keys that may appear anywhere inside a serialised ObservationSnapshot (D-01 whitelist)
ALLOWED_SNAPSHOT_KEYS = {
    "day", "cash_cents", "inventory", "announcements", "sales_history", "catalog", "max_units_per_sku_per_order",
    "sku", "units", "received_day", "expiry_day",
    "id", "published_day", "title", "body", "retracts_id",
    "units_sold", "sold_out",
    "name_zh", "unit_cost_cents", "unit_price_cents", "shelf_life_days",
} | set(SKU_IDS)


def snapshot_keys(obj):
    """Every dict key found anywhere inside a nested json-like object."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from snapshot_keys(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from snapshot_keys(v)

