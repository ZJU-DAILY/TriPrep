"""Strict wire schemas and schema-directed argument normalization."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
import math
import re


NUMERIC_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
CONTAINERS = {"array": list, "object": dict}


def strict_schema(schema):
    result = deepcopy(schema)
    if schema.get("type") == "object":
        required = schema.get("required", [])
        properties = {}
        for name, child in schema.get("properties", {}).items():
            value = strict_schema(child)
            properties[name] = value if name in required else {"anyOf": [value, {"type": "null"}]}
        result.update(properties=properties, required=list(properties), additionalProperties=False)
    elif schema.get("type") == "array":
        result["items"] = strict_schema(schema["items"])
    return result


def wire_tools(tools):
    result = deepcopy(tools)
    for tool in result:
        function = tool["function"]
        function["parameters"] = strict_schema(function["parameters"])
        function["strict"] = True
    return result


def decode_container(text, expected):
    """Return the declared container held as JSON text, or None."""
    kind = CONTAINERS[expected]
    for _ in range(2):
        if text[:1] not in {"[", "{", '"'}:
            return None
        try:
            decoded = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return None
        if type(decoded) is kind:
            return decoded
        if not isinstance(decoded, str):
            return None
        text = decoded.strip()
    return None


def normalize_arguments(schema, value):
    """Restore optional fields and parse numeric and container text by declared type.

    Only fields that declare a number, an array or an object are parsed, and only
    when the result has that declared type; invalid or nonintegral numbers and text
    that does not hold the declared container stay unchanged for field-specific
    validation. Source strings, identifiers, code and booleans are never coerced.
    """
    if schema.get("type") == "object" and isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        return {
            name: normalize_arguments(properties[name], child) if name in properties else child
            for name, child in value.items()
            if not (name in properties and name not in required and child is None)
        }
    if schema.get("type") == "array" and isinstance(value, list):
        return [normalize_arguments(schema["items"], child) for child in value]
    if schema.get("type") in CONTAINERS and isinstance(value, str):
        decoded = decode_container(value.strip(), schema["type"])
        return value if decoded is None else normalize_arguments(schema, decoded)
    if schema.get("type") in {"integer", "number"} and isinstance(value, str):
        numeric = value.strip()
        if NUMERIC_TEXT.fullmatch(numeric):
            try:
                parsed = Decimal(numeric)
                if parsed.is_finite():
                    if parsed == parsed.to_integral_value():
                        return int(parsed)
                    if schema["type"] == "number":
                        number = float(parsed)
                        if math.isfinite(number):
                            return number
            except (InvalidOperation, ValueError, OverflowError):
                pass
    return value
