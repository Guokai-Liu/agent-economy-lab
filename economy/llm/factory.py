"""Adapter factory: the single place where mock vs. live is decided."""

from __future__ import annotations

from typing import Mapping

from economy.llm.live import ConfigError, LiveAdapter, Transport, load_live_config
from economy.llm.mock import MockAdapter


def make_adapter(
    mode: str,
    *,
    profile: str | None = None,
    fault_plan: dict[int, str] | None = None,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 60.0,
    transport: Transport | None = None,
):
    if mode == "mock":
        return MockAdapter(profile or "valid", fault_plan)
    if mode == "live":
        if profile is not None or fault_plan:
            raise ConfigError("--mock-profile / --fault-plan only apply to --agent-mode mock")
        return LiveAdapter(load_live_config(env or {}, timeout_s), transport)
    raise ConfigError(f"unknown agent mode '{mode}' (mock | live)")
