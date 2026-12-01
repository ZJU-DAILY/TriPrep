"""Profiler graph editing, source queries, and communication interfaces."""

import json
import math

from method.triprep.tool_help import FINISHED, describe_tool


def tool(name, properties, required=None, *, guide=None):
    definition = {
        "type": "function",
        "function": {
            "name": name,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(properties) if required is None else required,
                "additionalProperties": False,
            },
        },
    }
    definition["function"]["description"] = describe_tool(
        name, definition["function"]["parameters"], guide
    )
    return definition


TEXT = {"type": "string"}
STRINGS = {"type": "array", "items": TEXT}


def records(properties, required=None):
    return {
        "type": "array",
        "description": "A JSON array of objects.",
        "items": {
            "type": "object",
            "properties": properties,
            "required": list(properties) if required is None else required,
            "additionalProperties": False,
        },
    }


# The downstream question channel; only Synthesizers and Validators file reports.
REPORT = tool("report", {"message": TEXT})

COMMUNICATION_TOOLS = [
    tool(
        "ask_user",
        {
            "question": {**TEXT, "description": "The complete question, about one decision."},
            "options": {
                **STRINGS,
                "minItems": 2,
                "description": (
                    "At least two different, complete answers; the user may also answer freely."
                ),
            },
        },
        required=["question", "options"],
    ),
    tool(
        "spawn_agent",
        {
            "message": {
                **TEXT,
                "description": "The question for the Subagent, with its scope and what to report.",
            }
        },
        required=["message"],
    ),
    tool(
        "send_message",
        {
            "agent_id": {**TEXT, "description": "The agent_id of one of your Subagents."},
            "message": {**TEXT, "description": "A follow-up question."},
        },
    ),
    tool("finish", {}, guide="profiler_finish"),
]


def profile_read(finished, guide):
    return tool(
        "read",
        {
            "id": {
                **TEXT,
                "description": (
                    f"Omit for the whole Task Profile; otherwise a node, edge or Evidence ID, "
                    f'the ID of {finished}, "coverage" or "conflicts".'
                ),
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "description": "0-based character offset; default 0. Use the returned next_offset for another page.",
            },
        },
        required=[],
        guide=guide,
    )


PROFILE_READ = profile_read(FINISHED, "profile_read")


def edit_fields(finished):
    return {
        "op": {
            "type": "string",
            "enum": ["add", "update", "delete"],
            "description": (
                "add creates a new ID; update changes supplied fields of an existing ID; delete removes it."
            ),
        },
        "kind": {
            "type": "string",
            "enum": ["evidence", "facts", "requirements", "edges"],
            "description": "Collection containing this ID; Evidence permits add only.",
        },
        "id": {**TEXT, "description": f"Stable node or edge ID; for Evidence, the ID of {finished}."},
        "subject": {**TEXT, "description": "Fact/Requirement heading; required on add."},
        "text": {**TEXT, "description": "Fact/Requirement body or edge explanation; required on add."},
        "status": {
            "type": "string",
            "enum": ["hypothesis", "established"],
            "description": (
                "hypothesis is provisional. established only when cited Evidence states every aspect "
                "this node involves among format, meaning and a processing rule. Write each involved "
                "aspect; leave an aspect out only when this node does not involve it. A parent of the "
                "right kind is not enough. Default hypothesis."
            ),
        },
        "parents": {
            **STRINGS,
            "minItems": 1,
            "description": (
                "Replaces all parents. A Fact's parents are Evidence IDs; a Requirement's parents are "
                "Evidence or Fact IDs, never other Requirements (join Requirements that must agree with "
                "a consistency edge). Link Requirements to Targets with edges."
            ),
        },
        "type": {
            "type": "string",
            "enum": ["semantic", "format"],
            "description": (
                "Fact only: semantic describes meaning/relationships; "
                "format describes one counted raw-value category in source columns."
            ),
        },
        "table": {**TEXT, "description": "Format Fact only: exact source table ID."},
        "columns": {
            **STRINGS,
            "minItems": 1,
            "description": (
                "Format Fact only: exact source column names of that table; "
                "the count applies to each listed column."
            ),
        },
        "count": {
            "type": "integer",
            "minimum": 0,
            "description": (
                "Format Fact only: number of cells in this category in each listed column, "
                "taken from a query result."
            ),
        },
        "source": {**TEXT, "description": "Edge only: ID of the node the edge starts from."},
        "target": {
            **TEXT,
            "description": (
                "Edge only: ID of the node the edge points to; "
                "a Target ID for an edge from a Requirement to a Target."
            ),
        },
        "relation": {
            "type": "string",
            "enum": ["directed", "consistency"],
            "description": (
                "Edge only: directed is a support/output link; "
                "consistency connects Facts/Requirements that must agree."
            ),
        },
    }


def profile_edit(finished, guide):
    return tool(
        "edit",
        {
            "changes": {
                **records(edit_fields(finished), required=["op", "kind", "id"]),
                "minItems": 1,
            },
            "report_ids": {
                **STRINGS,
                "description": (
                    "IDs of the open task reports this edit settles; each named report is resolved "
                    "and its sender receives the changed IDs. A report you do not name stays open. "
                    "Omit when the edit settles none."
                ),
            },
        },
        required=["changes"],
        guide=guide,
    )


PROFILE_EDIT = profile_edit(FINISHED, "profile_edit")

QUERY = tool(
    "query",
    {
        "sql": {
            **TEXT,
            "description": (
                "One read-only DuckDB SELECT or WITH statement; "
                "quote table and column names with double quotes."
            ),
        }
    },
    required=["sql"],
)

TOOLS = [PROFILE_READ, PROFILE_EDIT, QUERY] + COMMUNICATION_TOOLS


def _question(arguments):
    if (
        not arguments["question"].strip()
        or len(arguments["options"]) < 2
        or any(not o.strip() for o in arguments["options"])
    ):
        raise ValueError("A question needs at least two nonempty complete options")
    if len(set(arguments["options"])) != len(arguments["options"]):
        raise ValueError("Question options must be distinct")
    return {"question": arguments["question"], "options": arguments["options"]}


def validate_arguments(schema, value, path="arguments"):
    """Enforce the same closed tool vocabulary that is exposed to each Agent."""
    expected = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int}
    invalid_number = expected == "number" and (
        type(value) not in (int, float)
        or (type(value) is float and not math.isfinite(value))
    )
    if invalid_number or (expected in types and type(value) is not types[expected]):
        message = f"{path} must be {expected}; received {type(value).__name__}."
        if expected in {"integer", "number"}:
            message += (
                " Numeric strings are accepted only when finite and parseable"
                + (
                    " as an exact integer; fractions are not truncated."
                    if expected == "integer"
                    else " as a number."
                )
            )
        if isinstance(value, str) and expected in {"array", "object"}:
            message += (
                f" {expected.capitalize()} arguments are accepted as a native JSON container"
                " or as JSON text holding that container."
            )
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                message += " This text is not valid JSON; rebuild it following the tool schema."
            else:
                message += f" This text holds {type(decoded).__name__}, not {expected}."
        raise ValueError(message)

    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} must be one of {schema['enum']}")

    if expected == "object":
        props = schema.get("properties", {})
        missing = set(schema.get("required", [])) - value.keys()
        extra = (
            value.keys() - props.keys()
            if schema.get("additionalProperties") is False
            else set()
        )
        if missing or extra:
            message = f"{path}: missing fields {sorted(missing)}, unsupported fields {sorted(extra)}"
            for key in sorted(missing):
                field = props[key]
                message += f". {path}.{key} requires {field.get('type', 'the declared type')}"
                if field.get("description"):
                    message += ": " + field["description"]
            message += ". Resubmit the complete corrected arguments; no fields were inferred."
            if len(props) == 1:
                name, field = next(iter(props.items()))
                item = field.get("items", {})
                if (
                    name in missing
                    and extra
                    and field.get("type") == "array"
                    and item.get("type") == "object"
                    and extra <= item.get("properties", {}).keys()
                ):
                    message += (
                        f". Put these item fields inside the {name} array, not at the top level. "
                        f"For one item, send {name}: [one complete item object]. No changes were applied."
                    )
            raise ValueError(message)
        for key, item in value.items():
            if key in props:
                validate_arguments(props[key], item, path + "." + key)
    elif expected == "array":
        if len(value) < schema.get("minItems", 0):
            raise ValueError(f"{path} has too few entries")
        for i, item in enumerate(value):
            validate_arguments(schema["items"], item, f"{path}[{i}]")
    elif expected == "string" and len(value) < schema.get("minLength", 0):
        raise ValueError(
            f"{path} must contain at least {schema['minLength']} character(s). "
            + schema.get("description", "")
        )
    elif expected in {"integer", "number"} and "minimum" in schema and value < schema["minimum"]:
        raise ValueError(f"{path} must be at least {schema['minimum']}")
