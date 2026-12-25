from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .models import ModelResponse, ToolCall, ToolResult
from .session import RecordingSession, ReplaySession
from .utils import json_clone

Session = RecordingSession | ReplaySession


class MaxStepsExceeded(RuntimeError):
    pass


@dataclass
class ToolSpec:
    """A tool the model may request. ``fn`` receives keyword arguments."""

    name: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[..., Any]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("tool name must be a non-empty string")
        if not isinstance(self.parameters, dict):
            raise TypeError(f"tool {self.name}: parameters must be a JSON Schema object")
        if not callable(self.fn):
            raise TypeError(f"tool {self.name}: fn must be callable")

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": copy.deepcopy(self.parameters),
            },
        }


@dataclass
class PolicyDecision:
    allowed: bool
    reason: str | None = None
    response: str | None = None

    @classmethod
    def allow(cls) -> "PolicyDecision":
        return cls(allowed=True)

    @classmethod
    def block(cls, reason: str, response: str | None = None) -> "PolicyDecision":
        return cls(allowed=False, reason=reason, response=response)


@dataclass
class LoopState:
    """State visible to policy and finalization hooks (outside the model)."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    # Executed tool calls only: {"name", "arguments", "result": {...}}
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    llm_calls: int = 0

    def successful_calls(self, name: str) -> list[dict[str, Any]]:
        return [
            call
            for call in self.tool_calls
            if call["name"] == name and bool(call["result"].get("ok"))
        ]


BeforeToolCall = Callable[[ToolCall, LoopState], PolicyDecision]
Finalize = Callable[[str, LoopState], str]
ToolResultFilter = Callable[[str, ToolResult], ToolResult]


class ToolLoopAgent:
    """A small reference agent loop, usable for real runs and deterministic replay.

    Guardrails live in Python hooks, not in the prompt:
    - ``before_tool_call`` evaluates every requested tool call before any call in
      that assistant turn is executed.
    - ``tool_result_filter`` controls what is sent back to the model.
    - ``finalize`` post-processes the text returned to the user.
    """

    def __init__(
        self,
        *,
        tools: Iterable[ToolSpec],
        system_prompt: str,
        max_steps: int = 6,
        before_tool_call: BeforeToolCall | None = None,
        finalize: Finalize | None = None,
        tool_result_filter: ToolResultFilter | None = None,
        stop_on_policy_block: bool = True,
    ):
        if not isinstance(max_steps, int) or max_steps < 1:
            raise ValueError("max_steps must be an integer >= 1")
        self._tools: dict[str, ToolSpec] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ValueError(f"duplicate tool name: {tool.name}")
            self._tools[tool.name] = tool
        self._tool_order = [tool.name for tool in self._tools.values()]
        self.system_prompt = system_prompt
        self.max_steps = max_steps
        self.before_tool_call = before_tool_call
        self.finalize = finalize
        self.tool_result_filter = tool_result_filter
        self.stop_on_policy_block = stop_on_policy_block

    def tool_schemas(self) -> list[dict[str, Any]]:
        return [self._tools[name].to_openai_tool() for name in self._tool_order]

    def run(self, input_text: str, session: Session) -> str:
        if not isinstance(input_text, str):
            raise TypeError("input_text must be a string")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": input_text},
        ]
        state = LoopState(messages=messages)
        tool_schemas = self.tool_schemas()

        for _ in range(self.max_steps):
            response = session.complete(messages, tool_schemas)
            state.llm_calls += 1
            messages.append(self._assistant_message(response))

            if not response.tool_calls:
                return self._finish(response.content or "", state)

            decisions: list[PolicyDecision] = []
            for call in response.tool_calls:
                if self.before_tool_call is None:
                    decisions.append(PolicyDecision.allow())
                    continue
                decision = self.before_tool_call(call, state)
                if not isinstance(decision, PolicyDecision):
                    raise TypeError("before_tool_call must return a PolicyDecision")
                decisions.append(decision)

            blocked = next((d for d in decisions if not d.allowed), None)
            if blocked is not None and self.stop_on_policy_block:
                return self._finish(
                    blocked.response or blocked.reason or "Action blocked by policy.", state
                )

            for call, decision in zip(response.tool_calls, decisions):
                if not decision.allowed:
                    self._append_tool_message(
                        messages,
                        call,
                        {"ok": False, "content": None, "error": decision.reason or "blocked by policy"},
                    )
                    continue
                tool = self._tools.get(call.name)
                if tool is None:
                    self._append_tool_message(
                        messages,
                        call,
                        {"ok": False, "content": None, "error": f"unknown tool: {call.name}"},
                    )
                    continue

                args = json_clone(call.arguments, "tool arguments")
                if not isinstance(args, dict):
                    raise TypeError("tool arguments must be an object")
                result = session.call_tool(
                    call.name, args, lambda a, t=tool: t.fn(**a)
                )
                state.tool_calls.append(
                    {
                        "name": call.name,
                        "arguments": json_clone(args),
                        "result": result.to_dict(),
                    }
                )
                shown = result
                if self.tool_result_filter is not None:
                    shown = self.tool_result_filter(call.name, result)
                    if not isinstance(shown, ToolResult):
                        raise TypeError("tool_result_filter must return a ToolResult")
                self._append_tool_message(messages, call, shown.to_dict())

        raise MaxStepsExceeded(
            f"agent did not finish within max_steps={self.max_steps} LLM calls"
        )

    def _finish(self, content: str, state: LoopState) -> str:
        if self.finalize is None:
            return content
        output = self.finalize(content, state)
        if not isinstance(output, str):
            raise TypeError("finalize must return a string")
        return output

    @staticmethod
    def _assistant_message(response: ModelResponse) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": response.content}
        if response.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(
                            call.arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                        ),
                    },
                }
                for call in response.tool_calls
            ]
        return message

    @staticmethod
    def _append_tool_message(
        messages: list[dict[str, Any]], call: ToolCall, payload: dict[str, Any]
    ) -> None:
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call.id,
                "name": call.name,
                "content": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            }
        )
