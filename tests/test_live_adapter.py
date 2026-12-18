"""M2 - live adapter (OpenAI-compatible, stdlib only), env config and secret hygiene.
No test here ever touches the network: the HTTP transport is injected."""

from __future__ import annotations

import json

import pytest

from economy.llm import (
    ChatRequest,
    ConfigError,
    LiveAdapter,
    ModelApiError,
    ModelTimeout,
    collect_secrets,
    load_live_config,
    make_adapter,
    redact,
)
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.strategies.c_agent import LIVE_NOTICE, ToolAgentStrategy, build_messages
from economy.tools import TOOL_DEFINITIONS
from tests.helpers import (
    FAKE_KEY,
    LIVE_ENV,
    day1_snapshot,
    fake_llm_transport,
    final_msg,
    openai_response,
)


def _adapter(transport, env=None):
    return LiveAdapter(load_live_config(env or LIVE_ENV, 12.5), transport)


def _request():
    return ChatRequest(messages=tuple(build_messages(day1_snapshot())), tools=TOOL_DEFINITIONS, timeout_s=12.5)


# ------------------------------------------------------------------ configuration
def test_missing_key_or_model_is_a_clear_error_naming_only_variables():
    with pytest.raises(ConfigError) as exc:
        load_live_config({})
    msg = str(exc.value)
    assert "LLM_API_KEY" in msg and "OPENAI_API_KEY" in msg and "LLM_MODEL" in msg
    with pytest.raises(ConfigError, match="LLM_MODEL"):
        load_live_config({"LLM_API_KEY": FAKE_KEY})
    with pytest.raises(ConfigError, match="LLM_API_KEY"):
        load_live_config({"LLM_MODEL": "m"})
    with pytest.raises(ConfigError):
        load_live_config({"LLM_API_KEY": "   ", "LLM_MODEL": "m"})


def test_key_comes_from_llm_api_key_with_openai_api_key_as_fallback():
    assert load_live_config({"OPENAI_API_KEY": "sk-openai-xyz", "LLM_MODEL": "m"}).api_key == "sk-openai-xyz"
    both = {"LLM_API_KEY": "sk-llm-first", "OPENAI_API_KEY": "sk-openai-second", "LLM_MODEL": "m"}
    assert load_live_config(both).api_key == "sk-llm-first"
    assert set(collect_secrets(both)) == {"sk-llm-first", "sk-openai-second"}


def test_config_defaults_and_trailing_slash_and_prices():
    cfg = load_live_config({"LLM_API_KEY": FAKE_KEY, "LLM_MODEL": "m"})
    assert cfg.base_url == "https://api.openai.com/v1" and cfg.timeout_s == 60.0
    assert cfg.price_in_per_1m_usd is None
    cfg = load_live_config(LIVE_ENV)
    assert cfg.base_url == "https://llm.example.test/v1"
    with pytest.raises(ConfigError):
        load_live_config({**LIVE_ENV, "LLM_PRICE_INPUT_PER_1M": "cheap"})
    with pytest.raises(ConfigError):
        load_live_config(LIVE_ENV, timeout_s=0)


def test_the_config_object_never_prints_the_key():
    cfg = load_live_config(LIVE_ENV)
    assert FAKE_KEY not in repr(cfg) and FAKE_KEY not in str(cfg)


def test_factory_separates_mock_and_live():
    assert make_adapter("mock").is_real_model is False
    live = make_adapter("live", env=LIVE_ENV, transport=fake_llm_transport())
    assert (live.agent_mode, live.is_real_model, live.model_id) == ("live", True, "test-model")
    with pytest.raises(ConfigError):
        make_adapter("live", env={})
    with pytest.raises(ConfigError):
        make_adapter("live", profile="fault", env=LIVE_ENV)
    with pytest.raises(ConfigError):
        make_adapter("quantum")


# ------------------------------------------------------------------ HTTP contract
def test_request_is_an_openai_chat_completion_with_bearer_auth():
    transport = fake_llm_transport()
    resp = _adapter(transport).chat(_request())
    call = transport.calls[0]
    assert call["url"] == "https://llm.example.test/v1/chat/completions"
    assert call["headers"]["Authorization"] == f"Bearer {FAKE_KEY}"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["timeout_s"] == 12.5
    data = call["data"]
    assert data["model"] == "test-model" and data["temperature"] == 0 and data["tool_choice"] == "auto"
    assert [m["role"] for m in data["messages"]] == ["system", "user"]
    assert [t["function"]["name"] for t in data["tools"]] == ["forecast_sales", "quote_order"]
    assert resp.message["tool_calls"][0]["function"]["name"] == "forecast_sales"
    assert (resp.usage.prompt_tokens, resp.usage.completion_tokens, resp.usage.estimated) == (1000, 50, False)


def test_full_completions_base_url_not_duplicated_and_reasoning_content_dropped():
    seen = {}

    def transport(url, headers, body, timeout_s):
        seen["url"] = url
        seen["data"] = json.loads(body.decode("utf-8"))
        payload = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "reasoning_content": "internal hidden chain of thought",
                    "content": '{"target_day": 2, "quantities": {"onigiri": 20, "bread": 15, "water": 25}, "cited_announcement_ids": [], "rationale": "ok"}',
                }
            }],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
        }
        return 200, json.dumps(payload).encode("utf-8")

    env = {
        "LLM_API_KEY": FAKE_KEY,
        "LLM_BASE_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions/",
        "LLM_MODEL": "deepseek-v3.2",
    }
    resp = _adapter(transport, env=env).chat(_request())
    assert seen["url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    assert "response_format" not in seen["data"]
    assert all("strict" not in t["function"] for t in seen["data"]["tools"])
    assert "reasoning_content" not in resp.message


def test_usage_missing_from_the_response_is_estimated_and_flagged():
    body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "{}"}}]}).encode()
    resp = _adapter(lambda *a: (200, body)).chat(_request())
    assert resp.usage.estimated is True and resp.usage.prompt_tokens > 0


def test_cost_estimate_needs_prices_and_is_otherwise_null():
    assert _adapter(fake_llm_transport()).estimate_cost_usd(1000, 100) is None
    priced = _adapter(fake_llm_transport(), {**LIVE_ENV, "LLM_PRICE_INPUT_PER_1M": "2", "LLM_PRICE_OUTPUT_PER_1M": "8"})
    assert priced.estimate_cost_usd(1_000_000, 500_000) == 6.0
    assert priced.estimate_cost_usd(1000, 100) == 0.0028


# ------------------------------------------------------- failures map to reasons
def test_timeouts_and_network_errors_map_to_structured_errors():
    def boom(exc):
        def t(*a):
            raise exc
        return t

    with pytest.raises(ModelTimeout):
        _adapter(boom(TimeoutError("timed out"))).chat(_request())
    with pytest.raises(ModelApiError):
        _adapter(boom(ConnectionError("refused"))).chat(_request())
    with pytest.raises(ModelApiError, match="HTTP 429"):
        _adapter(lambda *a: (429, b"slow down")).chat(_request())
    with pytest.raises(ModelApiError, match="malformed"):
        _adapter(lambda *a: (200, b"<html>")).chat(_request())
    with pytest.raises(ModelApiError, match="malformed"):
        _adapter(lambda *a: (200, b'{"choices": []}')).chat(_request())


def test_error_texts_never_contain_the_api_key():
    def leaky_transport(*a):
        raise OSError(f"proxy rejected Authorization: Bearer {FAKE_KEY}")

    for transport in (leaky_transport, lambda *a: (401, f"invalid key {FAKE_KEY}".encode())):
        with pytest.raises(ModelApiError) as exc:
            _adapter(transport).chat(_request())
        assert FAKE_KEY not in str(exc.value) and "REDACTED" in str(exc.value)
    assert FAKE_KEY not in redact(f"x {FAKE_KEY} y", collect_secrets(LIVE_ENV))
    assert "abc123" not in redact("Authorization: Bearer abc123", ())


# ------------------------------------------------- strategy C on the live adapter
def test_strategy_c_over_the_live_adapter_is_labelled_real_and_still_valid():
    transport = fake_llm_transport()
    agent = ToolAgentStrategy(_adapter(transport), max_requests=90)
    ep = run_episode(build_scenario("demo", 42, 8), agent)
    rep = ep.agent
    assert (rep.agent_mode, rep.is_real_model, rep.model_id) == ("live", True, "test-model")
    assert rep.tokens_estimated is False and rep.total_tokens == 1050 * rep.total_requests
    assert rep.total_requests == len(transport.calls) == 3 * 7 and rep.fallback_days == 0
    assert rep.notice == LIVE_NOTICE and rep.estimated_api_cost_usd is None
    tr = ep.decisions[0].proposal.trace
    assert (tr["agent_mode"], tr["is_real_model"], tr["model_id"]) == ("live", True, "test-model")
    assert all(d.result.accepted for d in ep.decisions)


def test_live_api_failure_falls_back_to_b_and_the_trace_has_no_key():
    transport = fake_llm_transport(fail_days=(3,), echo=FAKE_KEY)
    ep = run_episode(build_scenario("demo", 42, 8), ToolAgentStrategy(_adapter(transport)))
    d3 = {d.day: d for d in ep.decisions}[3].proposal.trace
    assert (d3["fallback"], d3["fallback_reason"]) == (True, "api_error")
    assert d3["requests"][0]["outcome"] == "api_error" and "REDACTED" in d3["requests"][0]["error"]
    assert ep.agent.fallback_reasons == {"api_error": 1}
    assert FAKE_KEY not in json.dumps([d.proposal.model_dump(mode="json") for d in ep.decisions], ensure_ascii=False)
    assert ep.summary.rejected_orders == 0


def test_live_model_returning_an_illegal_order_is_validated_not_trusted():
    bad = openai_response(final_msg({"onigiri": 500, "bread": 0, "water": 0}))
    ep = run_episode(build_scenario("demo", 42, 3), ToolAgentStrategy(_adapter(lambda *a: bad)))
    for d in ep.decisions:
        assert d.proposal.trace["fallback"] is True  # reply never matched the day, or broke the rules
    assert ep.summary.rejected_orders == 0 and ep.summary.final_cash_cents >= 0
