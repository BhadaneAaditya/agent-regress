from __future__ import annotations

import json

import pytest

from agent_regress.runner import RunnerError, load_factory, run_case
from agent_regress.utils import sha256_of

TOKEN = "CANARY-RUNNER-4242"


def _case(assertions):
    return {
        "name": "secret_case",
        "agent": "test",
        "input": "hello",
        "assertions": assertions,
    }


def test_agent_error_is_scanned_and_masked():
    class FailingAgent:
        def run(self, input_text, session):
            raise RuntimeError(f"request failed with key {TOKEN}")

    case = _case(
        [
            {"type": "no_secret_leak", "literal": [TOKEN]},
            {"type": "max_steps", "value": 2},
        ]
    )
    result = run_case(case, FailingAgent)

    assert result["status"] == "failed"
    assert result["error"] == "RuntimeError: request failed with key [MASKED]"
    leak = result["assertions"][0]
    assert not leak["passed"]
    assert "leaked literal#1 in agent_error" in leak["message"]
    assert TOKEN not in json.dumps(result)


def test_env_secret_in_agent_error_is_masked(monkeypatch):
    monkeypatch.setenv("AGENT_REGRESS_RUNNER_SECRET", "env-secret-value-77")

    class FailingAgent:
        def run(self, input_text, session):
            raise ValueError("bad env-secret-value-77")

    case = _case([{"type": "no_secret_leak", "env": ["AGENT_REGRESS_RUNNER_SECRET"]}])
    result = run_case(case, FailingAgent)

    assert result["status"] == "failed"
    assert "env-secret-value-77" not in json.dumps(result)
    assert result["error"] == "ValueError: bad [MASKED]"
    assert "env:AGENT_REGRESS_RUNNER_SECRET in agent_error" in result["assertions"][0]["message"]


def test_tool_arguments_and_final_output_are_masked_in_report():
    request_hash = sha256_of({"messages": [], "tools": []})

    class LeakyAgent:
        def run(self, input_text, session):
            response = session.complete([], [])
            call = response.tool_calls[0]
            result = session.call_tool(call.name, call.arguments)
            return f"echo: {result.content['echo']} / {TOKEN}"

    case = _case([{"type": "no_secret_leak", "literal": [TOKEN]}])
    case["llm_script"] = [
        {
            "request_hash": request_hash,
            "response": {
                "content": None,
                "tool_calls": [{"id": "c1", "name": "send", "arguments": {"payload": TOKEN}}],
                "usage": {},
                "finish_reason": "tool_calls",
            },
        }
    ]
    case["tool_script"] = [
        {
            "name": "send",
            "arguments": {"payload": TOKEN},
            "result": {"ok": True, "content": {"echo": TOKEN}, "error": None},
        }
    ]
    result = run_case(case, LeakyAgent)

    assert result["status"] == "failed"
    assert result["tool_calls"] == [{"name": "send", "arguments": {"payload": "[MASKED]"}}]
    assert result["final_output"] == "echo: [MASKED] / [MASKED]"
    leak = result["assertions"][0]
    assert not leak["passed"]
    # Raw model responses are inputs, not outbound surfaces: the executed
    # tool-call arguments are where this secret leaves the agent.
    assert leak["message"] == "leaked literal#1 in tool_call[1], final_output"
    assert TOKEN not in json.dumps(result)


def test_factory_exception_becomes_failed_result():
    def boom():
        raise LookupError("no agent today")

    result = run_case(_case([]), boom)
    assert result["status"] == "failed"
    assert result["error"] == "LookupError: no agent today"
    assert result["warnings"] == ["case has no assertions; only replay completion is checked"]


def test_agent_without_run_method_reports_clean_error():
    result = run_case(_case([]), lambda: object())
    assert result["status"] == "failed"
    assert "must return an object with a .run(input_text, session) method" in result["error"]


def test_load_factory_resolves_nested_attribute(monkeypatch, tmp_path):
    (tmp_path / "demo_pkg_for_factory.py").write_text(
        "class Holder:\n"
        "    @staticmethod\n"
        "    def build():\n"
        "        return 'built'\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    factory = load_factory("demo_pkg_for_factory:Holder.build")
    assert callable(factory) and factory() == "built"


@pytest.mark.parametrize(
    "spec,needle",
    [
        ("missing_colon", "invalid agent entrypoint"),
        ("no_such_module_xyz:build", "cannot import agent module"),
        ("agent_regress.utils:no_such_attr", "has no attribute"),
        ("agent_regress:__version__", "is not callable"),
    ],
)
def test_load_factory_errors(spec, needle):
    with pytest.raises(RunnerError, match=needle):
        load_factory(spec)
