"""Best-effort at-rest redaction for recorded traces.

This protects against accidentally committing well-known provider keys. It is
not a substitute for reviewing traces before committing them.
"""

from __future__ import annotations

import os
from typing import Any, Iterable

DEFAULT_REDACT_ENV: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "AWS_SECRET_ACCESS_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "HF_TOKEN",
    "MISTRAL_API_KEY",
    "GROQ_API_KEY",
)

_MIN_SECRET_LENGTH = 6


def collect_redaction_secrets(
    env_names: Iterable[str] | None = None,
) -> list[tuple[str, str]]:
    """Return (env name, value) pairs worth redacting from the current env."""
    names = DEFAULT_REDACT_ENV if env_names is None else tuple(env_names)
    found: list[tuple[str, str]] = []
    seen_values: set[str] = set()
    for name in names:
        value = os.environ.get(name, "")
        if len(value) >= _MIN_SECRET_LENGTH and value not in seen_values:
            found.append((name, value))
            seen_values.add(value)
    return found


def _redact_string(text: str, ordered: list[tuple[str, str]]) -> str:
    for name, value in ordered:
        if value in text:
            text = text.replace(value, f"[REDACTED:{name}]")
    return text


def redact_obj(value: Any, secrets: list[tuple[str, str]]) -> Any:
    """Replace secret values inside an arbitrary JSON-like object."""
    if not secrets:
        return value
    ordered = sorted(secrets, key=lambda pair: len(pair[1]), reverse=True)

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return _redact_string(item, ordered)
        if isinstance(item, list):
            return [walk(child) for child in item]
        if isinstance(item, tuple):
            return [walk(child) for child in item]
        if isinstance(item, dict):
            return {
                walk(key) if isinstance(key, str) else key: walk(child)
                for key, child in item.items()
            }
        return item

    return walk(value)
