"""Private pipeline files, Requirement readiness, and reference-only disputes."""

from method.triprep.profiler import REPORT, STRINGS, TEXT, records, tool

FOCUS = records(
    {
        "test_id": {**TEXT, "description": "One of the disputed test_ids."},
        "part": {
            "type": "string",
            "enum": ["input", "expected"],
            "description": (
                "input: a cell of one of the case's source tables. "
                "expected: a cell of the expected result."
            ),
        },
        "table_id": {
            **TEXT,
            "description": "Source table ID of an input cell; null for an expected cell.",
        },
        "row": {
            "type": "integer",
            "minimum": 0,
            "description": (
                "Row position from the `#` column shown in the failure, counted from 0: "
                "a row of that source table for an input cell; a row or item of the expected "
                "result for an expected cell; null when the expected result is a mapping or "
                "a single value."
            ),
        },
        "column": {
            **TEXT,
            "description": (
                "Column name in that row, or the key when the expected result is a mapping; "
                "null cites the whole row."
            ),
        },
    },
    required=["test_id", "part"],
)

SYNTHESIZER_FINISH = tool(
    "finish",
    {
        "completed_requirement_ids": {
            **STRINGS,
            "minItems": 0,
            "description": "The current semantic Requirements that the saved pipeline implements.",
        }
    },
    required=["completed_requirement_ids"],
    guide="synthesizer_finish",
)

FILE_READ = tool(
    "read",
    {
        "path": TEXT,
        "start_line": {"type": "integer", "minimum": 1},
        "num_lines": {"type": "integer", "minimum": 1},
    },
)

TOOLS = [
    REPORT,
    SYNTHESIZER_FINISH,
    tool(
        "write",
        {"path": {**TEXT, "enum": ["pipeline.py"]}, "content": TEXT},
        guide="pipeline_write",
    ),
    tool(
        "edit",
        {
            "path": {**TEXT, "enum": ["pipeline.py"]},
            "edits": {**records({"old": TEXT, "new": TEXT}), "minItems": 1},
        },
        guide="pipeline_edit",
    ),
    tool(
        "dispute_test",
        {
            "validation_id": TEXT,
            "test_ids": {**STRINGS, "minItems": 1},
            "requirement_ids": {
                **STRINGS,
                "minItems": 1,
                "description": (
                    "Every Requirement the expected result contradicts, including other "
                    "Requirements that govern the same cells; they are added to the "
                    "Validator's task knowledge while the objection is open."
                ),
            },
            "focus": {
                **FOCUS,
                "description": (
                    "Cells of the disputed tests' own tables or expected results that you "
                    "ask the Validator to recheck, such as an input row whose value does not "
                    "lead to the expected value. Use [] when no particular cell is concerned. "
                    "Objecting again to a test the Validator kept requires cells or "
                    "Requirements not cited before."
                ),
            },
        },
    ),
]
