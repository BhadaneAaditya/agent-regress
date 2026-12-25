"""A small, strict JSON Schema subset used for tool-argument assertions.

Unsupported keywords are rejected instead of silently ignored, so a typo or a
schema feature we do not implement cannot produce a false sense of coverage.
"""

from __future__ import annotations

import math
import re
from typing import Any

_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}
_KEYWORDS = {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
    # annotations, accepted and ignored
    "title",
    "description",
    "default",
    "examples",
    "$schema",
    "$id",
}
_NUMERIC = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}


class SchemaDefinitionError(ValueError):
    """The assertion's schema uses an unsupported or malformed keyword."""


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _non_negative_int(value: Any) -> bool:
    return _is_int(value) and value >= 0


def check_schema(schema: Any, path: str = "$") -> None:
    """Raise SchemaDefinitionError if schema is outside the supported subset."""
    if not isinstance(schema, dict):
        raise SchemaDefinitionError(f"{path}: schema must be an object")
    unknown = sorted(set(schema) - _KEYWORDS)
    if unknown:
        raise SchemaDefinitionError(
            f"{path}: unsupported schema keyword(s): {', '.join(unknown)}. "
            f"Supported: {', '.join(sorted(_KEYWORDS))}"
        )

    if "type" in schema:
        value = schema["type"]
        types = [value] if isinstance(value, str) else value
        if (
            not isinstance(types, list)
            or not types
            or any(not isinstance(t, str) or t not in _TYPES for t in types)
        ):
            raise SchemaDefinitionError(
                f"{path}.type: expected one of {sorted(_TYPES)} or a non-empty list of them"
            )

    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            raise SchemaDefinitionError(f"{path}.properties: must be an object")
        for key, sub in props.items():
            check_schema(sub, f"{path}.properties.{key}")

    if "required" in schema:
        required = schema["required"]
        if (
            not isinstance(required, list)
            or any(not isinstance(item, str) for item in required)
            or len(set(required)) != len(required)
        ):
            raise SchemaDefinitionError(
                f"{path}.required: must be a list of unique property names"
            )

    if "additionalProperties" in schema:
        extra = schema["additionalProperties"]
        if isinstance(extra, dict):
            check_schema(extra, f"{path}.additionalProperties")
        elif not isinstance(extra, bool):
            raise SchemaDefinitionError(
                f"{path}.additionalProperties: must be a boolean or a schema"
            )

    if "items" in schema:
        check_schema(schema["items"], f"{path}.items")

    for key in ("minItems", "maxItems", "minLength", "maxLength"):
        if key in schema and not _non_negative_int(schema[key]):
            raise SchemaDefinitionError(f"{path}.{key}: must be an integer >= 0")
    for low, high in (("minItems", "maxItems"), ("minLength", "maxLength")):
        if low in schema and high in schema and schema[low] > schema[high]:
            raise SchemaDefinitionError(f"{path}: {low} cannot exceed {high}")

    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            raise SchemaDefinitionError(f"{path}.pattern: must be a string")
        try:
            re.compile(schema["pattern"])
        except re.error as exc:
            raise SchemaDefinitionError(f"{path}.pattern: invalid regex: {exc}") from exc

    for key in _NUMERIC:
        if key in schema and not _is_number(schema[key]):
            raise SchemaDefinitionError(f"{path}.{key}: must be a number")
    if "minimum" in schema and "maximum" in schema and schema["minimum"] > schema["maximum"]:
        raise SchemaDefinitionError(f"{path}: minimum cannot exceed maximum")
    if (
        "exclusiveMinimum" in schema
        and "exclusiveMaximum" in schema
        and schema["exclusiveMinimum"] >= schema["exclusiveMaximum"]
    ):
        raise SchemaDefinitionError(f"{path}: exclusiveMinimum must be below exclusiveMaximum")

    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        raise SchemaDefinitionError(f"{path}.enum: must be a non-empty list")


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return _is_int(value)
    if expected == "number":
        return _is_number(value) and math.isfinite(value)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return False


def _show(value: Any, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _validate(value: Any, schema: dict[str, Any], path: str, errors: list[str]) -> None:
    if "type" in schema:
        raw_types = schema["type"]
        types = [raw_types] if isinstance(raw_types, str) else raw_types
        if not any(_matches_type(value, t) for t in types):
            errors.append(
                f"{path}: expected {' or '.join(types)}, got {_type_of(value)} ({_show(value)})"
            )
            return

    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected constant {_show(schema['const'])}, got {_show(value)}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {_show(value)} is not one of {_show(schema['enum'])}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: string longer than maxLength {schema['maxLength']}")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errors.append(f"{path}: string {_show(value)} does not match pattern {schema['pattern']!r}")

    if _is_number(value) and math.isfinite(value):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} is below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} is above maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: {value} must be greater than {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            errors.append(f"{path}: {value} must be less than {schema['exclusiveMaximum']}")
    elif _is_number(value):
        errors.append(f"{path}: number must be finite")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: array has {len(value)} item(s), minimum is {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: array has {len(value)} item(s), maximum is {schema['maxItems']}")
        if "items" in schema:
            for index, item in enumerate(value):
                _validate(item, schema["items"], f"{path}[{index}]", errors)

    if isinstance(value, dict):
        required = schema.get("required", [])
        for key in required:
            if key not in value:
                errors.append(f"{path}: missing required property {key!r}")
        props = schema.get("properties", {})
        for key, sub in props.items():
            if key in value:
                _validate(value[key], sub, f"{path}.{key}", errors)
        extra = schema.get("additionalProperties")
        if extra is not None:
            extras = [key for key in value if key not in props]
            if extra is False:
                for key in extras:
                    errors.append(f"{path}: unexpected property {key!r}")
            elif isinstance(extra, dict):
                for key in extras:
                    _validate(value[key], extra, f"{path}.{key}", errors)


def validate_arguments(value: Any, schema: dict[str, Any]) -> list[str]:
    """Return a list of validation errors. Empty means valid."""
    check_schema(schema)
    errors: list[str] = []
    _validate(value, schema, "$", errors)
    return errors
