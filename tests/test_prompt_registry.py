"""M3 - prompt-version registry (c-v1 is frozen) and the shared global request budget."""

from __future__ import annotations

import hashlib
import json

import pytest

from economy.llm import MockAdapter, RecordingAdapter
from economy.runner import run_episode
from economy.scenarios import build_scenario
from economy.strategies import make_strategy
from economy.strategies.c_agent import (
    DEFAULT_PROMPT_VERSION,
    PROMPT_VERSION,
    PROMPT_VERSIONS,
    SYSTEM_PROMPT,
    RequestBudget,
    ToolAgentStrategy,
    available_prompt_versions,
    build_messages,
    get_system_prompt,
)
from tests.helpers import day1_snapshot

# sha256 of the c-v1 system prompt as accepted at the end of M2 (after removing the private x0.8).
# If you want a different prompt, ADD a new version (e.g. "c-v2") and re-test it on retest_v1;
# never edit c-v1 - it is the baseline every evaluation result refers to.
C_V1_SHA256 = "7abcbb47073ffd12b2e00cd1ce925cdb8d5b05960df344531e76fa0b0d478aad"
# c-v2 is the first post-mortem prompt version (projected preview + turn budget).
C_V2_SHA256 = "3baad5e128c70321a7d086f70b4014de8710e9fafd7b05deee48c18d7d362f2b"


def test_c_v1_is_frozen_and_c_v2_is_registered_without_editing_c_v1():
    assert DEFAULT_PROMPT_VERSION == PROMPT_VERSION == "c-v1"
    assert available_prompt_versions() == ["c-v1", "c-v2", "c-v2-no-ref"]
    assert set(PROMPT_VERSIONS) == {"c-v1", "c-v2", "c-v2-no-ref"}
    assert get_system_prompt("c-v1") == SYSTEM_PROMPT
    assert hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest() == C_V1_SHA256
    assert PROMPT_VERSIONS["c-v1"] == SYSTEM_PROMPT
    assert get_system_prompt("c-v2") == PROMPT_VERSIONS["c-v2"] != SYSTEM_PROMPT
    assert hashlib.sha256(PROMPT_VERSIONS["c-v2"].encode("utf-8")).hexdigest() == C_V2_SHA256


def test_unknown_prompt_version_fails_fast_with_a_clear_message():
    with pytest.raises(ValueError, match="unknown prompt_version 'c-v99'.*c-v1.*c-v2"):
        get_system_prompt("c-v99")
    with pytest.raises(ValueError):
        build_messages(day1_snapshot(), "c-v99")
    with pytest.raises(ValueError):
        ToolAgentStrategy(MockAdapter("valid"), prompt_version="c-v99")
    with pytest.raises(ValueError):
        make_strategy("C", prompt_version="nope")


def test_default_messages_equal_the_explicit_c_v1_messages_and_the_version_is_logged():
    snap = day1_snapshot()
    assert build_messages(snap) == build_messages(snap, "c-v1")
    ep = run_episode(build_scenario("steady", 101, 6), make_strategy("C", prompt_version="c-v1"))
    assert ep.agent.prompt_version == "c-v1"
    assert {d.proposal.trace["prompt_version"] for d in ep.decisions} == {"c-v1"}


def test_a_new_registered_version_is_used_and_labelled_without_touching_c_v1():
    PROMPT_VERSIONS["c-v-test"] = SYSTEM_PROMPT + "\n(测试用附加行)"
    try:
        rec = RecordingAdapter(MockAdapter("valid"))
        ep = run_episode(build_scenario("steady", 101, 4), ToolAgentStrategy(rec, prompt_version="c-v-test"))
        assert ep.agent.prompt_version == "c-v-test"
        assert all(r.messages[0]["content"].endswith("(测试用附加行)") for r in rec.requests)
        assert {d.proposal.trace["prompt_version"] for d in ep.decisions} == {"c-v-test"}
        assert hashlib.sha256(PROMPT_VERSIONS["c-v1"].encode("utf-8")).hexdigest() == C_V1_SHA256
    finally:
        del PROMPT_VERSIONS["c-v-test"]
    assert available_prompt_versions() == ["c-v1", "c-v2", "c-v2-no-ref"]


def test_c_v2_uses_its_own_prompt_and_is_logged_without_touching_c_v1():
    rec = RecordingAdapter(MockAdapter("valid"))
    ep = run_episode(build_scenario("steady", 101, 4), ToolAgentStrategy(rec, prompt_version="c-v2"))
    assert ep.agent.prompt_version == "c-v2"
    assert all(r.messages[0]["content"] == get_system_prompt("c-v2") for r in rec.requests)
    assert {d.proposal.trace["prompt_version"] for d in ep.decisions} == {"c-v2"}
    assert ep.agent.total_requests == 3 * 3  # valid mock: forecast -> quote -> final
    assert ep.agent.fallback_days == 0
    assert hashlib.sha256(PROMPT_VERSIONS["c-v1"].encode("utf-8")).hexdigest() == C_V1_SHA256


def test_a_shared_request_budget_is_global_but_usage_is_reported_per_strategy():
    budget = RequestBudget(10)
    first = ToolAgentStrategy(MockAdapter("valid"), budget=budget)
    second = ToolAgentStrategy(MockAdapter("valid"), budget=budget)
    world = build_scenario("steady", 101, 6)  # 5 decision days -> 15 requests per episode if unconstrained
    e1, e2 = run_episode(world, first), run_episode(world, second)
    assert e1.agent.total_requests == 10 and e2.agent.total_requests == 0  # the first one drained the shared budget
    assert budget.used == 10 and e1.agent.max_requests == e2.agent.max_requests == 10
    assert e1.agent.fallback_reasons == {"request_budget_exhausted": 2}  # days 4 (partial) and 5
    assert e2.agent.fallback_reasons == {"request_budget_exhausted": 5}
    b = run_episode(world, make_strategy("B"))
    assert e1.days == b.days and e2.days == b.days  # exhaustion falls back to B everywhere


def test_a_private_budget_behaves_exactly_as_in_m2():
    c = run_episode(build_scenario("demo", 42, 30), make_strategy("C"))
    assert c.agent.total_requests == 87 and c.agent.max_requests == 90
    assert json.loads(c.decisions[-1].proposal.model_dump_json())["trace"]["total_requests_so_far"] == 87
