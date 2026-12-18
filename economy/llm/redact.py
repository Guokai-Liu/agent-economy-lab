"""Secret hygiene: an API key must never reach logs, replay files or exceptions."""

from __future__ import annotations

import re
from typing import Iterable, Mapping

SECRET_ENV_NAMES = ("LLM_API_KEY", "OPENAI_API_KEY")
MIN_SECRET_LEN = 6
MASK = "***REDACTED***"
_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=\-]+", re.IGNORECASE)


def collect_secrets(env: Mapping[str, str]) -> tuple[str, ...]:
    found: list[str] = []
    for name in SECRET_ENV_NAMES:
        value = (env.get(name) or "").strip()
        if len(value) >= MIN_SECRET_LEN and value not in found:
            found.append(value)
    return tuple(found)


def redact(text: str, secrets: Iterable[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, MASK)
    return _BEARER.sub(r"\1" + MASK, text)
