from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from .models import ModelResponse, ToolCall, ToolResult
from .redact import collect_redaction_secrets, redact_obj
from .store import Store
from .utils import canonical_json, coerce_output, json_clone, new_id, sha256_of, utc_now_iso


class RecordingError(Exception):
    pass


class ReplayError(Exception):
    pass


class ScriptExhaustedError(ReplayError):
    pass


class ReplayDriftError(ReplayError):
    pass


class Model(Protocol):
    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ModelResponse: ...


def _request_hash(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> str:
    return sha256_of({"messages": messages, "tools": tools})


class RecordingSession:
    """Wrap real model and tool calls so a run can be saved as a trace.

    The session never executes tools itself: the caller passes a zero-argument
    callable closing over the tool invocation, and ``call_tool`` records the
    result or the raised exception as data.
    """

    def __init__(
        self,
        *,
        agent: str,
        model: Model,
        input_text: str,
        name: str | None = None,
        metadata: dict[str, Any] | None = None,
        store: Store | None = None,
        root: str | Path | None = None,
        trace_id: str | None = None,
        redact: bool = True,
        redact_env: Iterable[str] | None = None,
        save: bool = True,
    ):
        if not isinstance(agent, str) or not agent.strip():
            raise ValueError("agent must be a non-empty string")
        if not isinstance(input_text, str):
            raise ValueError("input_text must be a string")
        if store is not None and root is not None:
            raise ValueError("pass either store or root, not both")
        self.store = store or Store(root or os.environ.get("AGENT_REGRESS_DIR", ".agent-regress"))
        self.agent = agent
        self.model = model
        self.input_text = input_text
        self.name = name
        self.metadata = json_clone(metadata or {}, "metadata")
        if not isinstance(self.metadata, dict):
            raise ValueError("metadata must be an object")
        self.trace_id = trace_id or new_id("trc")
        self.store.trace_path(self.trace_id)  # validates id without touching disk
        self.redact = redact
        self._redaction_secrets = collect_redaction_secrets(redact_env) if redact else []
        self.save = save

        self.events: list[dict[str, Any]] = []
        self.started_at = utc_now_iso()
        self._started_perf = time.perf_counter()
        self._seq = 0
        self._llm_calls = 0
        self._tool_calls = 0
        self._output: str | None = None
        self._closed = False
        self.trace: dict[str, Any] | None = None
        self.saved_path: Path | None = None

    def __enter__(self) -> "RecordingSession":
        if self._closed:
            raise RecordingError("recording session is already closed")
        return self

    def __exit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> bool:
        self.close(error=exc)
        return False

    def set_output(self, output: Any) -> None:
        self._output = coerce_output(output)

    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> ModelResponse:
        if self._closed:
            raise RecordingError("recording session is closed")
        messages_copy = json_clone(messages, "messages")
        if not isinstance(messages_copy, list):
            raise TypeError("messages must be a list")
        tools_copy = json_clone([] if tools is None else tools, "tools")
        if not isinstance(tools_copy, list):
            raise TypeError("tools must be a list")

        step = self._llm_calls
        self._llm_calls += 1
        request_hash = _request_hash(messages_copy, tools_copy)
        seq = self._take_seq()
        started = time.perf_counter()
        try:
            raw = self.model.complete(messages_copy, tools_copy)
            if isinstance(raw, dict):
                raw = ModelResponse.from_dict(raw)
            if not isinstance(raw, ModelResponse):
                raise TypeError(
                    "model.complete() must return ModelResponse (or a compatible dict); "
                    f"got {type(raw).__name__}"
                )
            response = ModelResponse.from_dict(json_clone(raw.to_dict(), "model response"))
        except Exception as exc:
            self.events.append(
                {
                    "seq": seq,
                    "type": "llm_call",
                    "step": step,
                    "request_hash": request_hash,
                    "messages": messages_copy,
                    "tools": tools_copy,
                    "response": None,
                    "error": f"{type(exc).__name__}: {exc}",
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                }
            )
            raise

        self.events.append(
            {
                "seq": seq,
                "type": "llm_call",
                "step": step,
                "request_hash": request_hash,
                "messages": messages_copy,
                "tools": tools_copy,
                "response": response.to_dict(),
                "error": None,
                "latency_ms": int((time.perf_counter() - started) * 1000),
            }
        )
        return response

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        fn: Callable[[dict[str, Any]], Any] | None = None,
    ) -> ToolResult:
        if self._closed:
            raise RecordingError("recording session is closed")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool name must be a non-empty string")
        args_copy = json_clone(arguments, "tool arguments")
        if not isinstance(args_copy, dict):
            raise TypeError("tool arguments must be an object")

        tool_index = self._tool_calls
        self._tool_calls += 1
        seq = self._take_seq()
        step = max(self._llm_calls - 1, 0)
        started = time.perf_counter()
        if fn is None:
            result = ToolResult(ok=False, content=None, error=f"unknown tool: {name}")
        else:
            try:
                raw_output = fn(json_clone(args_copy, "tool arguments"))
                content = json_clone(raw_output, f"output of tool {name}")
                result = ToolResult(ok=True, content=content, error=None)
            except Exception as exc:
                result = ToolResult(ok=False, content=None, error=f"{type(exc).__name__}: {exc}")
        latency_ms = int((time.perf_counter() - started) * 1000)

        self.events.append(
            {
                "seq": seq,
                "type": "tool_call",
                "step": step,
                "tool_call_index": tool_index,
                "name": name,
                "arguments": args_copy,
                "result": result.to_dict(),
                "latency_ms": latency_ms,
            }
        )
        return result

    def _take_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    def build_trace(self, error: BaseException | None = None) -> dict[str, Any]:
        status = "error" if error is not None else "ok"
        error_text = f"{type(error).__name__}: {error}" if error is not None else None
        trace: dict[str, Any] = {
            "schema_version": 1,
            "trace_id": self.trace_id,
            "agent": self.agent,
            "name": self.name,
            "input": self.input_text,
            "status": status,
            "error": error_text,
            "final_output": self._output,
            "started_at": self.started_at,
            "duration_ms": int((time.perf_counter() - self._started_perf) * 1000),
            "redacted": bool(self.redact),
            "metadata": self.metadata,
            "events": self.events,
        }
        if self.redact:
            trace = redact_obj(trace, self._redaction_secrets)
        return trace

    def close(self, error: BaseException | None = None) -> dict[str, Any]:
        if self._closed:
            return self.trace or {}
        trace = self.build_trace(error=error)
        self._closed = True
        self.trace = trace
        if self.save:
            self.saved_path = self.store.save_trace(trace)
        return trace


class ReplaySession:
    """Serve frozen LLM responses and tool results from a case.

    Real tools and real models are never called. The ``fn`` argument to
    ``call_tool`` is accepted for interface compatibility and ignored.
    """

    def __init__(self, case: dict[str, Any], *, strict: bool = False):
        self.case_name = case.get("name", "<unnamed>")
        self.strict = strict
        self._llm_script: list[dict[str, Any]] = case.get("llm_script", [])
        self._tool_script: list[dict[str, Any]] = case.get("tool_script", [])
        self._llm_index = 0
        self._tool_index = 0
        self.drift: list[dict[str, Any]] = []
        self.outbound: list[tuple[str, str]] = []
        self.executed_tool_calls: list[dict[str, Any]] = []

    @property
    def llm_calls(self) -> int:
        return self._llm_index

    @property
    def unused_llm_responses(self) -> int:
        return len(self._llm_script) - self._llm_index

    @property
    def unused_tool_results(self) -> int:
        return len(self._tool_script) - self._tool_index

    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> ModelResponse:
        messages_copy = json_clone(messages, "messages")
        if not isinstance(messages_copy, list):
            raise TypeError("messages must be a list")
        tools_copy = json_clone([] if tools is None else tools, "tools")
        if not isinstance(tools_copy, list):
            raise TypeError("tools must be a list")

        index = self._llm_index
        self._llm_index += 1
        actual_hash = _request_hash(messages_copy, tools_copy)
        self.outbound.append(
            (f"llm_request[{index + 1}]", canonical_json({"messages": messages_copy, "tools": tools_copy}))
        )
        if index >= len(self._llm_script):
            raise ScriptExhaustedError(
                f"no recorded LLM response for call #{index + 1}: case has "
                f"{len(self._llm_script)} response(s); the agent may be looping or making new model calls"
            )
        entry = self._llm_script[index]
        expected_hash = entry["request_hash"]
        if expected_hash != actual_hash:
            drift = {
                "kind": "llm_request_changed",
                "call": index + 1,
                "expected_hash": expected_hash,
                "actual_hash": actual_hash,
            }
            self.drift.append(drift)
            if self.strict:
                raise ReplayDriftError(
                    f"LLM request #{index + 1} differs from the recording (request hash mismatch); "
                    "re-record the case or run without --strict"
                )
        return ModelResponse.from_dict(json_clone(entry["response"], "recorded response"))

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        fn: Callable[[dict[str, Any]], Any] | None = None,
    ) -> ToolResult:
        del fn  # deliberately never invoked during replay
        args_copy = json_clone(arguments, "tool arguments")
        if not isinstance(args_copy, dict):
            raise TypeError("tool arguments must be an object")
        index = self._tool_index
        self._tool_index += 1
        self.outbound.append(
            (f"tool_call[{index + 1}]", canonical_json({"name": name, "arguments": args_copy}))
        )
        self.executed_tool_calls.append({"name": name, "arguments": args_copy})
        if index >= len(self._tool_script):
            raise ScriptExhaustedError(
                f"no recorded result for tool call #{index + 1} ({name}): case has "
                f"{len(self._tool_script)} tool result(s)"
            )
        entry = self._tool_script[index]
        name_changed = name != entry["name"]
        args_changed = args_copy != entry["arguments"]
        if name_changed or args_changed:
            self.drift.append(
                {
                    "kind": "tool_call_changed",
                    "call": index + 1,
                    "expected_name": entry["name"],
                    "actual_name": name,
                    "arguments_changed": args_changed,
                }
            )
            if self.strict:
                raise ReplayDriftError(
                    f"tool call #{index + 1} differs from the recording "
                    f"(expected {entry['name']}, got {name}); re-record the case or run without --strict"
                )
        result = ToolResult.from_dict(json_clone(entry["result"], "recorded tool result"))
        return result
