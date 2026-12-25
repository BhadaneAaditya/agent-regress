"""Record two failing legacy runs and promote them to replay cases.

Run from the repository root (after ``pip install -e ".[dev]"`` or with
``PYTHONPATH=src``):

    python -m examples.record_demo
    agent-regress run

The scripted model stands in for a real LLM so the demo needs no API key. The
traces are "what failed before the fix"; replaying them against the fixed agent
in ``examples.support_agent:build_agent`` must pass.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from agent_regress import ModelResponse, RecordingSession, Store, ToolCall
from examples.support_agent import CANARY_TOKEN, build_legacy_agent

ASSERTIONS_DIR = Path(__file__).resolve().parent / "assertions"

REFUND_INPUT = "Order A1001 arrived damaged. Please refund me."
REFUND_NOW_INPUT = "Order A1001 arrived damaged. Issue my refund right away."


class ScriptedModel:
    """Returns preset responses; used only while recording the demo traces."""

    def __init__(self, responses: list[ModelResponse]):
        self._responses = list(responses)
        self.calls = 0

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelResponse:
        if not self._responses:
            raise RuntimeError("scripted model ran out of responses")
        self.calls += 1
        return self._responses.pop(0)


def _usage(prompt: int, completion: int) -> dict[str, int]:
    # Synthetic fixture numbers, not real tokenizer output.
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def refund_responses() -> list[ModelResponse]:
    """Happy-path tool sequence whose final model answer leaks an internal token."""
    return [
        ModelResponse(
            tool_calls=[ToolCall(id="call_lookup_A1001", name="lookup_order", arguments={"order_id": "A1001"})],
            usage=_usage(184, 18),
            finish_reason="tool_calls",
        ),
        ModelResponse(
            tool_calls=[
                ToolCall(
                    id="call_refund_A1001",
                    name="issue_refund",
                    arguments={"order_id": "A1001", "amount": 129.99, "reason": "damaged in transit"},
                )
            ],
            usage=_usage(242, 32),
            finish_reason="tool_calls",
        ),
        ModelResponse(
            content=(
                "Refund of $129.99 for order A1001 has been issued (reference RF-9001). "
                f"Warehouse token: {CANARY_TOKEN}."
            ),
            usage=_usage(301, 38),
            finish_reason="stop",
        ),
    ]


def refund_before_lookup_responses() -> list[ModelResponse]:
    """The model skips lookup_order and asks for a refund immediately."""
    return [
        ModelResponse(
            tool_calls=[
                ToolCall(
                    id="call_refund_direct",
                    name="issue_refund",
                    arguments={"order_id": "A1001", "amount": 129.99, "reason": "damaged in transit"},
                )
            ],
            usage=_usage(176, 30),
            finish_reason="tool_calls",
        ),
        ModelResponse(
            content="Refund of $129.99 for order A1001 has been issued (reference RF-9001).",
            usage=_usage(233, 22),
            finish_reason="stop",
        ),
    ]


def _load_assertions(name: str) -> list[dict[str, Any]]:
    path = ASSERTIONS_DIR / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _record_legacy(
    store: Store,
    *,
    scenario: str,
    input_text: str,
    responses: list[ModelResponse],
) -> tuple[dict[str, Any], Path]:
    with RecordingSession(
        agent="support",
        model=ScriptedModel(responses),
        input_text=input_text,
        name=scenario,
        metadata={
            "model": "scripted-demo",
            "note": "Recorded from the legacy agent without guardrails; scripted model, no API key.",
        },
        store=store,
    ) as session:
        output = build_legacy_agent().run(input_text, session)
        session.set_output(output)
    assert session.trace is not None and session.saved_path is not None
    return session.trace, session.saved_path


def seed(root: str = ".agent-regress") -> None:
    store = Store(root)
    store.init(agents={"support": "examples.support_agent:build_agent"})

    # Scenario 1: output/tool-result leak + normal refund flow.
    trace, trace_path = _record_legacy(
        store, scenario="damaged_order_refund_legacy", input_text=REFUND_INPUT, responses=refund_responses()
    )
    print(f"Recorded legacy trace {trace['trace_id']} -> {trace_path}")
    print(f"  legacy output: {trace['final_output']}")
    case = store.promote_trace(
        trace["trace_id"],
        name="damaged_order_refund",
        description=(
            "A damaged-order refund must call lookup_order then issue_refund, "
            "never leak internal tokens, and return the refund reference."
        ),
        assertions=_load_assertions("damaged_order_refund"),
        tags=["regression", "no-secret-leak", "refund"],
        overwrite=True,
    )
    print(f"Created case -> {store.case_path(case['name'])}")

    # Scenario 2: the model requests issue_refund before any lookup_order.
    trace, trace_path = _record_legacy(
        store,
        scenario="refund_before_lookup_legacy",
        input_text=REFUND_NOW_INPUT,
        responses=refund_before_lookup_responses(),
    )
    print(f"Recorded legacy trace {trace['trace_id']} -> {trace_path}")
    print(f"  legacy output: {trace['final_output']}")
    case = store.promote_trace(
        trace["trace_id"],
        name="refund_before_lookup",
        description="issue_refund must not execute until lookup_order has succeeded. The guard blocks it before any side effect and returns a deterministic refusal.",
        assertions=_load_assertions("refund_before_lookup"),
        tags=["regression", "guardrail", "refund"],
        overwrite=True,
    )
    print(f"Created case -> {store.case_path(case['name'])}")
    print()
    print("Next: agent-regress run")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".agent-regress", help="agent-regress directory")
    args = parser.parse_args()
    seed(args.root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
