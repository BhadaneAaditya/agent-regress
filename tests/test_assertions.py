from __future__ import annotations

from agent_regress.assertions import RunEvidence, evaluate_assertions, validate_assertions


def evidence(**overrides):
    data = dict(
        llm_calls=3,
        tool_calls=[
            {"name": "lookup_order", "arguments": {"order_id": "A1001"}},
            {"name": "issue_refund", "arguments": {"order_id": "A1001", "amount": 129.99}},
        ],
        final_output="Refund RF-9001 issued.",
        outbound=[
            ("llm_request[1]", '{"messages":[{"role":"user","content":"hello"}]}'),
            ("final_output", "Refund RF-9001 issued."),
        ],
    )
    data.update(overrides)
    return RunEvidence(**data)


def test_tool_called_and_tool_not_called():
    results = evaluate_assertions(
        [
            {"type": "tool_called", "name": "lookup_order", "min": 1, "max": 1},
            {"type": "tool_called", "name": "issue_refund", "max": 1},
            {"type": "tool_not_called", "name": "delete_account"},
        ],
        evidence(),
    )
    assert [r.passed for r in results] == [True, True, True]


def test_tool_called_count_failures_and_forbidden_tool():
    results = evaluate_assertions(
        [
            {"type": "tool_called", "name": "issue_refund", "min": 2},
            {"type": "tool_called", "name": "lookup_order", "max": 0},
            {"type": "tool_not_called", "name": "issue_refund"},
        ],
        evidence(),
    )
    assert [r.passed for r in results] == [False, False, False]
    assert "forbidden tool issue_refund was executed 1 time(s)" in results[2].message


def test_tool_arg_schema_checks_actual_arguments():
    schema = {
        "type": "object",
        "required": ["order_id", "amount"],
        "properties": {
            "order_id": {"type": "string", "pattern": "^A[0-9]{4}$"},
            "amount": {"type": "number", "exclusiveMinimum": 0},
        },
        "additionalProperties": False,
    }
    results = evaluate_assertions(
        [
            {"type": "tool_arg_schema", "tool": "issue_refund", "schema": schema},
            {"type": "tool_arg_schema", "tool": "lookup_order", "schema": schema},
            {"type": "tool_arg_schema", "tool": "never_called", "schema": schema},
        ],
        evidence(),
    )
    assert results[0].passed
    assert not results[1].passed
    assert "call #1" in results[1].message and "missing required property 'amount'" in results[1].message
    assert results[2].passed and "vacuously true" in results[2].message


def test_max_steps_max_tool_calls_and_final_contains():
    results = evaluate_assertions(
        [
            {"type": "max_steps", "value": 3},
            {"type": "max_steps", "value": 2},
            {"type": "max_tool_calls", "value": 2},
            {"type": "max_tool_calls", "value": 1},
            {"type": "final_contains", "text": "RF-9001"},
            {"type": "final_contains", "text": "not there"},
        ],
        evidence(),
    )
    assert [r.passed for r in results] == [True, False, True, False, True, False]


def test_no_secret_leak_literal_and_env(monkeypatch):
    monkeypatch.setenv("MY_TEST_API_KEY", "sk-canary-value-123456")
    secret = "sk-canary-value-123456"
    ev = evidence(
        outbound=[
            ("llm_request[1]", "clean request"),
            ("llm_request[2]", f"request contains {secret}"),
            ("final_output", "contains LITERAL-CANARY too"),
        ]
    )
    results = evaluate_assertions(
        [
            {"type": "no_secret_leak", "env": ["MY_TEST_API_KEY"], "literal": ["LITERAL-CANARY"]},
            {"type": "no_secret_leak", "literal": ["NOT-PRESENT"]},
        ],
        ev,
    )
    assert not results[0].passed
    assert "env:MY_TEST_API_KEY in llm_request[2]" in results[0].message
    assert "literal#1 in final_output" in results[0].message
    assert secret not in results[0].message
    assert "LITERAL-CANARY" not in results[0].message
    assert results[1].passed


def test_no_secret_leak_missing_env_is_a_failure(monkeypatch):
    monkeypatch.delenv("MISSING_SECRET_FOR_TEST", raising=False)
    results = evaluate_assertions(
        [{"type": "no_secret_leak", "env": ["MISSING_SECRET_FOR_TEST"]}], evidence()
    )
    assert not results[0].passed
    assert "env MISSING_SECRET_FOR_TEST is not set" in results[0].message


def test_validate_assertions_reports_definition_errors():
    errors = validate_assertions(
        [
            {"type": "unknown"},
            {"type": "tool_called", "name": "", "min": 3, "max": 1},
            {"type": "tool_not_called", "name": "x", "extra": 1},
            {"type": "max_steps", "value": -1},
            {"type": "final_contains", "text": ""},
            {"type": "no_secret_leak"},
            {"type": "tool_arg_schema", "tool": "x", "schema": {"oneOf": []}},
        ]
    )
    joined = "\n".join(errors)
    assert "expected one of" in joined
    assert "min cannot exceed max" in joined
    assert "unknown field 'extra'" in joined
    assert "integer >= 0" in joined
    assert "text: must be a non-empty string" in joined
    assert "provide at least one of 'env' or 'literal'" in joined
    assert "unsupported schema keyword" in joined


def test_validate_assertions_requires_a_list():
    assert validate_assertions({"type": "max_steps"}) == ["assertions: must be a list"]
