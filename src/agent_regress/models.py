from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ToolCall":
        if not isinstance(data, dict):
            raise ValueError("tool call must be an object")
        arguments = data.get("arguments", {})
        if not isinstance(arguments, dict):
            raise ValueError("tool call arguments must be an object")
        return cls(
            id=str(data.get("id") or ""),
            name=str(data.get("name") or ""),
            arguments=arguments,
        )


@dataclass
class ModelResponse:
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    finish_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "tool_calls": [call.to_dict() for call in self.tool_calls],
            "usage": self.usage,
            "finish_reason": self.finish_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ModelResponse":
        if not isinstance(data, dict):
            raise ValueError("model response must be an object")
        raw_calls = data.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            raise ValueError("model response tool_calls must be a list")
        usage = data.get("usage") or {}
        if not isinstance(usage, dict):
            raise ValueError("model response usage must be an object")
        content = data.get("content")
        if content is not None and not isinstance(content, str):
            raise ValueError("model response content must be a string or null")
        return cls(
            content=content,
            tool_calls=[ToolCall.from_dict(call) for call in raw_calls],
            usage={str(k): int(v) for k, v in usage.items()},
            finish_reason=data.get("finish_reason"),
        )


@dataclass
class ToolResult:
    ok: bool
    content: Any = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "content": self.content, "error": self.error}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ToolResult":
        if not isinstance(data, dict):
            raise ValueError("tool result must be an object")
        return cls(
            ok=bool(data.get("ok")),
            content=data.get("content"),
            error=data.get("error"),
        )
