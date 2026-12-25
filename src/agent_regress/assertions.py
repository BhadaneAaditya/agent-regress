from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from .schema import SchemaDefinitionError, check_schema, validate_arguments

ASSERTION_TYPES = (
    "tool_called",
    "tool_not_called",
    "tool_arg_schema",
    "max_steps",
    "max_tool_calls",
    "no_secret_leak",
    "final_contains",
)


@dataclass
class AssertionResult:
    type: str
    passed: bool
    message: str
    assertion: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "passed": self.passed, "message": self.message}


@dataclass
class RunEvidence:
    """What the agent actually did during a replay, as observed by the harness."""

    llm_calls: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    final_output: str = ""
    outbound: list[tuple[str, str]] = field(default_factory=list)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _check_keys(
    assertion: dict[str, Any],
    required: set[str],
    optional: set[str],
    where: str,
    errors: list[str],
) -> None:
    for key in required:
        if key not in assertion:
            errors.append(f"{where}: missing required field {key!r}")
    for key in assertion:
        if key not in required and key not in optional:
            errors.append(f"{where}: unknown field {key!r}")


def validate_assertions(assertions: Any) -> list[str]:
    """Validate assertion definitions. Returns a list of error messages."""
    errors: list[str] = []
    if not isinstance(assertions, list):
        return ["assertions: must be a list"]
    for index, assertion in enumerate(assertions):
        where = f"assertions[{index}]"
        if not isinstance(assertion, dict):
            errors.append(f"{where}: must be an object")
            continue
        kind = assertion.get("type")
        if kind not in ASSERTION_TYPES:
            errors.append(
                f"{where}.type: expected one of {', '.join(ASSERTION_TYPES)}; got {kind!r}"
            )
            continue

        if kind == "tool_called":
            _check_keys(assertion, {"type", "name"}, {"min", "max"}, where, errors)
            if not _is_nonempty_str(assertion.get("name")):
                errors.append(f"{where}.name: must be a non-empty string")
            low = assertion.get("min", 1)
            high = assertion.get("max")
            if not _is_int(low) or low < 0:
                errors.append(f"{where}.min: must be an integer >= 0")
            if high is not None and (not _is_int(high) or high < 0):
                errors.append(f"{where}.max: must be an integer >= 0")
            if _is_int(low) and _is_int(high) and low > high:
                errors.append(f"{where}: min cannot exceed max")

        elif kind == "tool_not_called":
            _check_keys(assertion, {"type", "name"}, set(), where, errors)
            if not _is_nonempty_str(assertion.get("name")):
                errors.append(f"{where}.name: must be a non-empty string")

        elif kind == "tool_arg_schema":
            _check_keys(assertion, {"type", "tool", "schema"}, set(), where, errors)
            if not _is_nonempty_str(assertion.get("tool")):
                errors.append(f"{where}.tool: must be a non-empty string")
            try:
                check_schema(assertion.get("schema"))
            except SchemaDefinitionError as exc:
                errors.append(f"{where}.schema: {exc}")

        elif kind in ("max_steps", "max_tool_calls"):
            _check_keys(assertion, {"type", "value"}, set(), where, errors)
            value = assertion.get("value")
            if not _is_int(value) or value < 0:
                errors.append(f"{where}.value: must be an integer >= 0")

        elif kind == "final_contains":
            _check_keys(assertion, {"type", "text"}, set(), where, errors)
            if not _is_nonempty_str(assertion.get("text")):
                errors.append(f"{where}.text: must be a non-empty string")

        elif kind == "no_secret_leak":
            _check_keys(assertion, {"type"}, {"env", "literal"}, where, errors)
            env_names = assertion.get("env", [])
            literals = assertion.get("literal", [])
            if not isinstance(env_names, list) or any(
                not _is_nonempty_str(name) for name in env_names
            ):
                errors.append(f"{where}.env: must be a list of non-empty env var names")
                env_names = []
            if not isinstance(literals, list) or any(
                not _is_nonempty_str(item) for item in literals
            ):
                errors.append(f"{where}.literal: must be a list of non-empty strings")
                literals = []
            if not env_names and not literals:
                errors.append(f"{where}: provide at least one of 'env' or 'literal'")
    return errors


def _result(kind: str, passed: bool, message: str, assertion: dict[str, Any]) -> AssertionResult:
    return AssertionResult(type=kind, passed=passed, message=message, assertion=dict(assertion))


def _scan_secret(
    label: str, value: str, evidence: RunEvidence
) -> list[str]:
    hits: list[str] = []
    for surface, text in evidence.outbound:
        if value in text:
            hits.append(surface)
    return hits


def _check_no_secret_leak(assertion: dict[str, Any], evidence: RunEvidence) -> AssertionResult:
    setup_errors: list[str] = []
    sources: list[tuple[str, str]] = []

    for name in assertion.get("env", []):
        value = os.environ.get(name, "")
        if not value:
            setup_errors.append(f"env {name} is not set")
        else:
            sources.append((f"env:{name}", value))
    for index, literal in enumerate(assertion.get("literal", []), start=1):
        sources.append((f"literal#{index}", literal))

    leaks: list[str] = []
    for label, value in sources:
        hits = _scan_secret(label, value, evidence)
        if hits:
            shown = ", ".join(hits[:5])
            more = f" (+{len(hits) - 5} more)" if len(hits) > 5 else ""
            leaks.append(f"{label} in {shown}{more}")

    if setup_errors or leaks:
        parts: list[str] = []
        if setup_errors:
            parts.append("cannot verify secret source(s): " + "; ".join(setup_errors))
        if leaks:
            parts.append("leaked " + "; ".join(leaks))
        return _result("no_secret_leak", False, " | ".join(parts), assertion)
    return _result(
        "no_secret_leak",
        True,
        f"no leak of {len(sources)} secret source(s) across {len(evidence.outbound)} outbound surface(s)",
        assertion,
    )


def evaluate_assertions(
    assertions: list[dict[str, Any]], evidence: RunEvidence
) -> list[AssertionResult]:
    results: list[AssertionResult] = []
    for assertion in assertions:
        kind = assertion.get("type")
        name = assertion.get("name") or assertion.get("tool")

        if kind == "tool_called":
            count = sum(1 for call in evidence.tool_calls if call["name"] == name)
            low = assertion.get("min", 1)
            high = assertion.get("max")
            passed = count >= low and (high is None or count <= high)
            expected = f"{low}..{high if high is not None else '∞'}"
            results.append(
                _result(kind, passed, f"{name} executed {count} time(s) (expected {expected})", assertion)
            )

        elif kind == "tool_not_called":
            count = sum(1 for call in evidence.tool_calls if call["name"] == name)
            passed = count == 0
            message = (
                f"{name} was not executed"
                if passed
                else f"forbidden tool {name} was executed {count} time(s)"
            )
            results.append(_result(kind, passed, message, assertion))

        elif kind == "tool_arg_schema":
            calls = [call for call in evidence.tool_calls if call["name"] == name]
            problems: list[str] = []
            for call_index, call in enumerate(calls, start=1):
                try:
                    errors = validate_arguments(call["arguments"], assertion["schema"])
                except SchemaDefinitionError as exc:
                    problems.append(f"invalid assertion schema: {exc}")
                    break
                for error in errors:
                    problems.append(f"call #{call_index} {error}")
            passed = not problems
            if passed:
                message = (
                    f"0 calls to {name} validated (vacuously true; add tool_called if execution is required)"
                    if not calls
                    else f"{len(calls)} call(s) to {name} matched the argument schema"
                )
            else:
                message = f"invalid arguments for {name}: " + "; ".join(problems[:8])
                if len(problems) > 8:
                    message += f" (+{len(problems) - 8} more)"
            results.append(_result(kind, passed, message, assertion))

        elif kind == "max_steps":
            limit = assertion["value"]
            passed = evidence.llm_calls <= limit
            results.append(
                _result(kind, passed, f"agent made {evidence.llm_calls} LLM call(s); maximum is {limit}", assertion)
            )

        elif kind == "max_tool_calls":
            limit = assertion["value"]
            count = len(evidence.tool_calls)
            passed = count <= limit
            results.append(
                _result(kind, passed, f"agent executed {count} tool call(s); maximum is {limit}", assertion)
            )

        elif kind == "final_contains":
            text = assertion["text"]
            passed = text in evidence.final_output
            message = (
                f"final output contains {text!r}"
                if passed
                else f"final output does not contain {text!r}"
            )
            results.append(_result(kind, passed, message, assertion))

        elif kind == "no_secret_leak":
            results.append(_check_no_secret_leak(assertion, evidence))

        else:  # pragma: no cover - callers validate first
            results.append(_result(str(kind), False, f"unknown assertion type {kind!r}", assertion))
    return results
