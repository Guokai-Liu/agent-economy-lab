"""Live adapter: OpenAI-compatible Chat Completions via the standard library.

* Zero third-party dependencies (``urllib.request`` is imported lazily, only by
  the default transport).
* The key comes from the environment only (``LLM_API_KEY`` or, as a fallback,
  ``OPENAI_API_KEY``), is never logged, and is scrubbed from every error text.
* ``transport`` is injectable so tests never touch the network.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from economy.llm.base import (
    ChatRequest,
    ChatResponse,
    ModelApiError,
    ModelTimeout,
    Usage,
    estimate_tokens,
)
from economy.llm.redact import redact

DEFAULT_BASE_URL = "https://api.openai.com/v1"

# (url, headers, body, timeout_s) -> (http_status, response_bytes);
# raises TimeoutError on timeout, OSError/ConnectionError otherwise.
Transport = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]


class ConfigError(ValueError):
    """Live mode cannot start (missing key / model, bad numbers)."""


@dataclass(frozen=True)
class LiveConfig:
    api_key: str = field(repr=False)  # repr=False: never printed
    model: str
    base_url: str = DEFAULT_BASE_URL
    timeout_s: float = 60.0
    price_in_per_1m_usd: float | None = None
    price_out_per_1m_usd: float | None = None


def _price(env: Mapping[str, str], name: str) -> float | None:
    raw = (env.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number (USD per 1M tokens)") from None
    if value < 0:
        raise ConfigError(f"{name} must be >= 0")
    return value


def load_live_config(env: Mapping[str, str], timeout_s: float = 60.0) -> LiveConfig:
    key = (env.get("LLM_API_KEY") or env.get("OPENAI_API_KEY") or "").strip()
    model = (env.get("LLM_MODEL") or "").strip()
    missing = []
    if not key:
        missing.append("LLM_API_KEY (or OPENAI_API_KEY)")
    if not model:
        missing.append("LLM_MODEL")
    if missing:
        raise ConfigError(
            "live mode needs these environment variables: " + ", ".join(missing)
            + ". Use --agent-mode mock for the offline simulation (see .env.example)."
        )
    if timeout_s <= 0:
        raise ConfigError("--request-timeout must be > 0")
    return LiveConfig(
        api_key=key,
        model=model,
        base_url=(env.get("LLM_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/"),
        timeout_s=timeout_s,
        price_in_per_1m_usd=_price(env, "LLM_PRICE_INPUT_PER_1M"),
        price_out_per_1m_usd=_price(env, "LLM_PRICE_OUTPUT_PER_1M"),
    )


def urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout_s: float) -> tuple[int, bytes]:
    import socket
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise TimeoutError("request timed out") from None
        raise ConnectionError(str(exc.reason)) from None
    except (socket.timeout, TimeoutError):
        raise TimeoutError("request timed out") from None


class LiveAdapter:
    agent_mode = "live"
    is_real_model = True

    def __init__(self, config: LiveConfig, transport: Transport | None = None):
        self._config = config
        self._transport: Transport = transport or urllib_transport
        self.model_id = config.model

    def estimate_cost_usd(self, prompt_tokens: int, completion_tokens: int) -> float | None:
        c = self._config
        if c.price_in_per_1m_usd is None or c.price_out_per_1m_usd is None:
            return None
        usd = (prompt_tokens * c.price_in_per_1m_usd + completion_tokens * c.price_out_per_1m_usd) / 1_000_000
        return round(usd, 6)

    def _scrub(self, text: str) -> str:
        return redact(text, (self._config.api_key,))[:400]

    def chat(self, request: ChatRequest) -> ChatResponse:
        c = self._config
        url = c.base_url if c.base_url.endswith("/chat/completions") else f"{c.base_url}/chat/completions"
        body = json.dumps(
            {
                "model": c.model,
                "messages": list(request.messages),
                "tools": list(request.tools),
                "tool_choice": "auto",
                "temperature": 0,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {c.api_key}"}

        started = time.perf_counter()
        try:
            status, raw = self._transport(url, headers, body, request.timeout_s)
        except TimeoutError:
            raise ModelTimeout(f"no response within {request.timeout_s:g}s") from None
        except Exception as exc:  # network layer: never leak the key via the message
            raise ModelApiError(self._scrub(f"transport error {type(exc).__name__}: {exc}")) from None
        latency_ms = int((time.perf_counter() - started) * 1000)

        if status != 200:
            snippet = raw[:300].decode("utf-8", errors="replace")
            raise ModelApiError(self._scrub(f"HTTP {status}: {snippet}"))
        try:
            data = json.loads(raw.decode("utf-8"))
            message = data["choices"][0]["message"]
            if not isinstance(message, dict):
                raise TypeError("message is not an object")
        except Exception as exc:
            raise ModelApiError(self._scrub(f"malformed API response ({type(exc).__name__})")) from None

        clean: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
        if message.get("tool_calls"):
            clean["tool_calls"] = message["tool_calls"]

        usage_raw = data.get("usage") if isinstance(data, dict) else None
        if isinstance(usage_raw, dict) and isinstance(usage_raw.get("prompt_tokens"), int) \
                and isinstance(usage_raw.get("completion_tokens"), int):
            usage = Usage(usage_raw["prompt_tokens"], usage_raw["completion_tokens"], False)
        else:
            usage = Usage(
                estimate_tokens({"m": list(request.messages), "t": list(request.tools)}),
                estimate_tokens(clean),
                True,
            )
        return ChatResponse(message=clean, usage=usage, latency_ms=latency_ms)
