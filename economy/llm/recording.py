"""Transparent wrapper that keeps a deep copy of every request an adapter saw
(used by the counterfactual anti-leakage tests)."""

from __future__ import annotations

import copy

from economy.llm.base import ChatRequest, ChatResponse


class RecordingAdapter:
    def __init__(self, inner):
        self._inner = inner
        self.requests: list[ChatRequest] = []
        self.agent_mode = inner.agent_mode
        self.is_real_model = inner.is_real_model
        self.model_id = inner.model_id

    def chat(self, request: ChatRequest) -> ChatResponse:
        self.requests.append(copy.deepcopy(request))
        return self._inner.chat(request)

    def estimate_cost_usd(self, prompt_tokens: int, completion_tokens: int):
        return self._inner.estimate_cost_usd(prompt_tokens, completion_tokens)
