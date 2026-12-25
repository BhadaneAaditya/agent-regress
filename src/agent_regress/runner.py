from __future__ import annotations

import importlib
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

from .assertions import RunEvidence, evaluate_assertions
from .session import ReplaySession
from .store import NotFoundError, Store, StoreError
from .utils import coerce_output, new_id, truncate, utc_now_iso


class RunnerError(Exception):
    pass


def load_factory(spec: str) -> Callable[[], Any]:
    """Import 'module.path:factory' relative to the current working directory."""
    if ":" not in spec:
        raise RunnerError(f"invalid agent entrypoint {spec!r}; expected 'module:factory'")
    module_name, attr_path = spec.split(":", 1)
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise RunnerError(
            f"cannot import agent module {module_name!r}: {type(exc).__name__}: {exc}"
        ) from exc
    obj: Any = module
    for part in attr_path.split("."):
        if not hasattr(obj, part):
            raise RunnerError(f"agent module {module_name!r} has no attribute {attr_path!r}")
        obj = getattr(obj, part)
    if not callable(obj):
        raise RunnerError(f"agent entrypoint {spec!r} is not callable")
    return obj


def resolve_factory(agent_name: str, config: dict[str, Any]) -> Callable[[], Any]:
    agents = config.get("agents", {})
    if agent_name not in agents:
        known = ", ".join(sorted(agents)) or "(none configured)"
        raise RunnerError(
            f"agent {agent_name!r} is not configured in config.json (configured: {known}). "
            f"Add \"{agent_name}\": \"your_module:build_agent\" to \"agents\"."
        )
    return load_factory(agents[agent_name])


def _hidden_values(assertions: list[dict[str, Any]]) -> list[str]:
    """Secret strings referenced by no_secret_leak assertions, longest first."""
    hidden: list[str] = []
    for assertion in assertions:
        if assertion.get("type") != "no_secret_leak":
            continue
        hidden.extend(assertion.get("literal", []))
        for name in assertion.get("env", []):
            value = os.environ.get(name, "")
            if value:
                hidden.append(value)
    return sorted({value for value in hidden if isinstance(value, str) and value}, key=len, reverse=True)


def _mask_text(text: str, hidden: list[str]) -> str:
    for value in hidden:
        text = text.replace(value, "[MASKED]")
    return text


def _mask_value(value: Any, hidden: list[str]) -> Any:
    if not hidden:
        return value
    if isinstance(value, str):
        return _mask_text(value, hidden)
    if isinstance(value, list):
        return [_mask_value(item, hidden) for item in value]
    if isinstance(value, dict):
        return {
            _mask_text(key, hidden) if isinstance(key, str) else key: _mask_value(child, hidden)
            for key, child in value.items()
        }
    return value


def _warnings(case: dict[str, Any], session: ReplaySession) -> list[str]:
    warnings: list[str] = []
    if not case.get("assertions"):
        warnings.append("case has no assertions; only replay completion is checked")
    for drift in session.drift:
        if drift["kind"] == "llm_request_changed":
            warnings.append(
                f"LLM request #{drift['call']} differs from the recording (request hash mismatch)"
            )
        elif drift["kind"] == "tool_call_changed":
            changed = "arguments changed" if drift["arguments_changed"] else "name changed"
            warnings.append(
                f"tool call #{drift['call']} differs from the recording "
                f"(expected {drift['expected_name']!r}, got {drift['actual_name']!r}; {changed})"
            )
    if session.unused_llm_responses:
        warnings.append(
            f"{session.unused_llm_responses} recorded LLM response(s) were not consumed"
        )
    if session.unused_tool_results:
        warnings.append(f"{session.unused_tool_results} recorded tool result(s) were not consumed")
    return warnings


def run_case(case: dict[str, Any], agent_factory: Callable[[], Any], *, strict: bool = False) -> dict[str, Any]:
    """Replay one case. Never raises for agent failures; they become failed results."""
    started = time.perf_counter()
    session = ReplaySession(case, strict=strict)
    error: str | None = None
    final_output: str | None = None

    try:
        agent = agent_factory()
        run = getattr(agent, "run", None)
        if not callable(run):
            raise RunnerError("agent factory must return an object with a .run(input_text, session) method")
        final_output = coerce_output(run(case["input"], session))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    assertions = case.get("assertions", [])
    hidden = _hidden_values(assertions)
    outbound = list(session.outbound)
    if final_output is not None:
        outbound.append(("final_output", final_output))
    if error is not None:
        outbound.append(("agent_error", error))
    evidence = RunEvidence(
        llm_calls=session.llm_calls,
        tool_calls=session.executed_tool_calls,
        final_output=final_output or "",
        outbound=outbound,
    )
    assertion_results = evaluate_assertions(assertions, evidence) if assertions else []
    passed = error is None and all(result.passed for result in assertion_results)

    return {
        "name": case.get("name", "<unnamed>"),
        "description": case.get("description", ""),
        "agent": case.get("agent", ""),
        "status": "passed" if passed else "failed",
        # Reports may be committed or uploaded as CI artifacts, so mask any
        # known secret before a value leaves the process.
        "error": _mask_text(error, hidden) if error is not None else None,
        "assertions": [result.to_dict() for result in assertion_results],
        "llm_calls": session.llm_calls,
        "tool_calls": [
            {
                "name": call["name"],
                "arguments": _mask_value(call["arguments"], hidden),
            }
            for call in session.executed_tool_calls
        ],
        "drift": session.drift,
        "unused_llm_responses": session.unused_llm_responses,
        "unused_tool_results": session.unused_tool_results,
        "warnings": _warnings(case, session),
        "final_output": _mask_text(final_output, hidden) if final_output is not None else None,
        "duration_ms": int((time.perf_counter() - started) * 1000),
    }


def _raise(exc: Exception) -> Any:
    raise exc


def run_suite(
    store: Store,
    *,
    case_names: list[str] | None = None,
    tags: list[str] | None = None,
    agent_name: str | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    started_at = utc_now_iso()
    started = time.perf_counter()
    config = store.load_config()
    cases = store.list_cases()

    if case_names:
        wanted = list(case_names)
        by_name = {case["name"]: case for case in cases}
        missing = [name for name in wanted if name not in by_name]
        if missing:
            raise NotFoundError(f"case(s) not found: {', '.join(missing)}")
        cases = [by_name[name] for name in wanted]
    if tags:
        wanted_tags = set(tags)
        cases = [case for case in cases if wanted_tags & set(case.get("tags", []))]
    if agent_name:
        cases = [case for case in cases if case["agent"] == agent_name]
    if not cases:
        raise RunnerError("no cases matched; selectors or .agent-regress/cases/ are empty")

    results: list[dict[str, Any]] = []
    for case in cases:
        try:
            factory = resolve_factory(case["agent"], config)
        except RunnerError as exc:
            failed_factory = lambda exc=exc: _raise(exc)  # noqa: E731
            results.append(run_case(case, failed_factory, strict=strict))
        else:
            results.append(run_case(case, factory, strict=strict))

    passed = sum(1 for result in results if result["status"] == "passed")
    failed = len(results) - passed
    assertions_total = sum(len(result["assertions"]) for result in results)
    assertions_failed = sum(
        1 for result in results for assertion in result["assertions"] if not assertion["passed"]
    )
    report: dict[str, Any] = {
        "schema_version": 1,
        "run_id": new_id("run"),
        "started_at": started_at,
        "finished_at": utc_now_iso(),
        "duration_ms": int((time.perf_counter() - started) * 1000),
        "strict": strict,
        "summary": {
            "total": len(results),
            "passed": passed,
            "failed": failed,
            "assertions_total": assertions_total,
            "assertions_failed": assertions_failed,
            "drift_warnings": sum(len(result["drift"]) for result in results),
            "cases_with_warnings": sum(1 for result in results if result["warnings"]),
        },
        "cases": results,
    }
    store.record_run(report)
    return report


def summarize_report(report: dict[str, Any]) -> str:
    """Short plain-text summary used by the CLI."""
    summary = report["summary"]
    lines = [
        f"{summary['passed']}/{summary['total']} cases passed, "
        f"{summary['failed']} failed, {summary['assertions_failed']} assertion failure(s), "
        f"{summary['drift_warnings']} drift warning(s)"
    ]
    for result in report["cases"]:
        mark = "PASS" if result["status"] == "passed" else "FAIL"
        lines.append(f"  {mark}  {result['name']}  ({result['duration_ms']} ms)")
        if result["error"]:
            lines.append(f"        error: {truncate(result['error'], 200)}")
        for assertion in result["assertions"]:
            if not assertion["passed"]:
                lines.append(f"        failed {assertion['type']}: {truncate(assertion['message'], 200)}")
        for warning in result["warnings"]:
            lines.append(f"        warning: {truncate(warning, 200)}")
    return "\n".join(lines)
