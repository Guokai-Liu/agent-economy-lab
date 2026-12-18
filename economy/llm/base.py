"""Adapter contract: a request is (messages, tools); a response is one assistant
message plus token usage and latency.  Message format = OpenAI chat messages."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Protocol


class ModelError(Exception):
    """Any model-side failure.  ``reason`` is the structured fallback reason."""

    reason = "api_error"


class ModelTimeout(ModelError):
    reason = "timeout"


class ModelApiError(ModelError):
    reason = "api_error"


@dataclass(frozen=True)
class ChatRequest:
    messages: tuple[dict[str, Any], ...]
    tools: tuple[dict[str, Any], ...]
    timeout_s: float = 30.0


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int
    estimated: bool  # True = heuristic estimate (mock / API gave no usage)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass(frozen=True)
class ChatResponse:
    message: dict[str, Any]  # {"role": "assistant", "content": str|None, ["tool_calls": [...]]}
    usage: Usage
    latency_ms: int


class ModelAdapter(Protocol):
    agent_mode: str  # "mock" | "live"
    is_real_model: bool
    model_id: str

    def chat(self, request: ChatRequest) -> ChatResponse: ...

    def estimate_cost_usd(self, prompt_tokens: int, completion_tokens: int) -> float | None: ...


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def estimate_tokens(obj: Any) -> int:
    """Crude, deterministic ~4 chars/token estimate (only used for the mock)."""
    return max(1, math.ceil(len(canonical_json(obj)) / 4))


def request_fingerprint(request: ChatRequest) -> str:
    """Stable hash of everything the model is shown (messages + tool definitions)."""
    blob = canonical_json({"messages": list(request.messages), "tools": list(request.tools)})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
