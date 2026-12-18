"""Model adapters (M2).

Two interchangeable back-ends behind one tiny interface:

* ``MockAdapter``  - offline, deterministic, no network, never a "real model".
* ``LiveAdapter``  - OpenAI-compatible Chat Completions over stdlib ``urllib``;
                     must be switched on explicitly and needs an API key from
                     the environment.

This package is strategy-side code: it never imports the engine, the world,
scenarios, the runner, reporting or the CLI (checked by ``tests/test_no_leakage.py``).
"""

from economy.llm.base import (
    ChatRequest,
    ChatResponse,
    ModelAdapter,
    ModelApiError,
    ModelError,
    ModelTimeout,
    Usage,
    canonical_json,
    estimate_tokens,
    request_fingerprint,
)
from economy.llm.factory import make_adapter
from economy.llm.live import ConfigError, LiveAdapter, LiveConfig, load_live_config
from economy.llm.mock import DEFAULT_FAULT_PLAN, FAULT_KINDS, MockAdapter, parse_fault_plan
from economy.llm.recording import RecordingAdapter
from economy.llm.redact import collect_secrets, redact

__all__ = [
    "ChatRequest", "ChatResponse", "ModelAdapter", "ModelApiError", "ModelError", "ModelTimeout",
    "Usage", "canonical_json", "estimate_tokens", "request_fingerprint", "make_adapter",
    "ConfigError", "LiveAdapter", "LiveConfig", "load_live_config", "DEFAULT_FAULT_PLAN",
    "FAULT_KINDS", "MockAdapter", "parse_fault_plan", "RecordingAdapter", "collect_secrets", "redact",
]
