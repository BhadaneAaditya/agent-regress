from __future__ import annotations

import pytest

from agent_regress.schema import SchemaDefinitionError, check_schema, validate_arguments

ORDER_SCHEMA = {
    "type": "object",
    "required": ["order_id", "amount"],
    "properties": {
        "order_id": {"type": "string", "pattern": "^A[0-9]{4}$"},
        "amount": {"type": "number", "exclusiveMinimum": 0, "maximum": 500},
        "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3},
        "note": {"type": ["string", "null"], "maxLength": 10},
    },
    "additionalProperties": False,
}


def test_valid_arguments_produce_no_errors():
    errors = validate_arguments(
        {"order_id": "A1001", "amount": 129.99, "tags": ["damaged"], "note": None}, ORDER_SCHEMA
    )
    assert errors == []


def test_required_and_additional_properties():
    errors = validate_arguments({"order_id": "A1001", "extra": True}, ORDER_SCHEMA)
    assert any("missing required property 'amount'" in e for e in errors)
    assert any("unexpected property 'extra'" in e for e in errors)


def test_wrong_types_and_bool_is_not_integer():
    errors = validate_arguments({"order_id": 1001, "amount": True}, ORDER_SCHEMA)
    assert any("$.order_id: expected string, got integer" in e for e in errors)
    assert any("$.amount: expected number, got boolean" in e for e in errors)


def test_string_length_pattern_and_number_bounds():
    errors = validate_arguments(
        {"order_id": "B12", "amount": 0, "note": "this note is far too long"}, ORDER_SCHEMA
    )
    assert any("does not match pattern" in e for e in errors)
    assert any("must be greater than 0" in e for e in errors)
    errors = validate_arguments({"order_id": "A1001", "amount": 500.01}, ORDER_SCHEMA)
    assert any("above maximum 500" in e for e in errors)


def test_array_items_and_length():
    errors = validate_arguments({"order_id": "A1001", "amount": 10, "tags": []}, ORDER_SCHEMA)
    assert any("minimum is 1" in e for e in errors)
    errors = validate_arguments({"order_id": "A1001", "amount": 10, "tags": ["a", 2]}, ORDER_SCHEMA)
    assert any("$.tags[1]: expected string, got integer" in e for e in errors)


def test_enum_const_and_additional_property_schema():
    schema = {
        "type": "object",
        "properties": {"status": {"enum": ["new", "done"]}, "version": {"const": 1}},
        "additionalProperties": {"type": "integer"},
    }
    assert validate_arguments({"status": "new", "version": 1, "x": 3}, schema) == []
    errors = validate_arguments({"status": "maybe", "version": 2, "x": "three"}, schema)
    assert any("is not one of" in e for e in errors)
    assert any("expected constant 1" in e for e in errors)
    assert any("$.x: expected integer, got string" in e for e in errors)


@pytest.mark.parametrize(
    "schema,needle",
    [
        ({"type": "object", "oneOf": []}, "unsupported schema keyword"),
        ({"type": "nope"}, "expected one of"),
        ({"type": "string", "pattern": "["}, "invalid regex"),
        ({"type": "object", "required": "id"}, "unique property names"),
        ({"type": "array", "minItems": 2, "maxItems": 1}, "cannot exceed"),
        ({"type": "string", "minLength": -1}, "integer >= 0"),
        ({"type": "object", "additionalProperties": "yes"}, "boolean or a schema"),
        ([], "schema must be an object"),
    ],
)
def test_schema_definition_errors(schema, needle):
    with pytest.raises(SchemaDefinitionError) as excinfo:
        check_schema(schema)
    assert needle in str(excinfo.value)


def test_non_finite_number_is_rejected():
    assert validate_arguments(float("nan"), {"type": "number"})
