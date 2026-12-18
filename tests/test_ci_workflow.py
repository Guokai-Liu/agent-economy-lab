"""v0.5 - the GitHub Actions workflow runs the native suite offline."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_ci_workflow_runs_the_native_pytest_suite_on_supported_python_versions():
    workflow = ROOT / ".github" / "workflows" / "ci.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "pull_request" in text and "push" in text
    assert 'python-version: ["3.11", "3.12"]' in text
    assert "actions/checkout@" in text and "actions/setup-python@" in text
    assert 'python -m pip install -e ".[dev,ui]"' in text
    assert "python -m pytest -q" in text
    assert "python -m economy run" in text and "inspect-diff" in text
    # CI must never spend model credits or require a secret.
    assert "--agent-mode live" not in text and "LLM_API_KEY" not in text
    assert "permissions:" in text and "contents: read" in text
