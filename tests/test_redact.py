from __future__ import annotations

from agent_regress.redact import (
    DEFAULT_REDACT_ENV,
    collect_redaction_secrets,
    redact_obj,
)


def test_default_env_names_cover_common_providers():
    assert "OPENAI_API_KEY" in DEFAULT_REDACT_ENV
    assert "ANTHROPIC_API_KEY" in DEFAULT_REDACT_ENV


def test_collect_ignores_short_values_and_dedupes(monkeypatch):
    monkeypatch.setenv("SHORT_KEY", "12345")
    monkeypatch.setenv("FIRST_KEY", "long-secret-value")
    monkeypatch.setenv("SECOND_KEY", "long-secret-value")
    monkeypatch.setenv("EMPTY_KEY", "")
    found = collect_redaction_secrets(["SHORT_KEY", "FIRST_KEY", "SECOND_KEY", "EMPTY_KEY"])
    assert found == [("FIRST_KEY", "long-secret-value")]


def test_redact_obj_replaces_nested_strings_and_keys():
    secrets = [("API_KEY", "very-secret-token"), ("SHORT", "secret")]
    payload = {
        "content": "use very-secret-token and secret here",
        "very-secret-token": ["nested very-secret-token", 3, None, True],
    }
    redacted = redact_obj(payload, secrets)
    assert redacted == {
        "content": "use [REDACTED:API_KEY] and [REDACTED:SHORT] here",
        "[REDACTED:API_KEY]": ["nested [REDACTED:API_KEY]", 3, None, True],
    }
    # longest-first prevents a shorter secret from splitting a longer one
    assert "very-secret-token" not in str(redacted)


def test_redact_obj_without_secrets_returns_equal_data():
    payload = {"a": ["b", {"c": 1}]}
    assert redact_obj(payload, []) == payload
