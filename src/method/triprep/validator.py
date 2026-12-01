"""Independent tests as single code files; one Validator owns one Requirement."""

from copy import deepcopy

from method.triprep.profiler import TEXT, records, tool
from method.triprep.tool_help import describe_tool

TEST_FIELDS = {
    "test_id": {
        **TEXT,
        "description": (
            "Start a new ID with your Requirement ID and a colon, then a short name; "
            "keep the ID when you change a test. Your Requirement is attached automatically."
        ),
    },
    "code": {
        **TEXT,
        "description": (
            "One Python module defining build_cases(profile_view), which returns the cases, "
            "and observe(sources, outputs), which returns the result to compare with each "
            "case's expected result."
        ),
    },
}

TOOLS = [
    tool(
        "read_test",
        {
            "id": {
                **TEXT,
                "description": (
                    "One of your test IDs, an Evidence ID from your task knowledge, "
                    'or "task_profile" for the task knowledge alone; omit to see your '
                    "task knowledge and your list of tests."
                ),
            },
            "offset": {"type": "integer", "minimum": 0},
        },
        required=[],
        guide="validator_read_test",
    ),
    tool(
        "write_tests",
        {"tests": {**records(TEST_FIELDS), "minItems": 1}},
        guide="validator_write_tests",
    ),
    tool(
        "edit_test",
        {
            "test_id": TEXT,
            "edits": {**records({"old": TEXT, "new": TEXT}), "minItems": 1},
        },
        guide="validator_edit_test",
    ),
    tool("delete_test", {"test_id": TEXT}, guide="validator_delete_test"),
    tool(
        "reply",
        {
            "report_id": {
                **TEXT,
                "description": "The report_id of an open objection to your tests.",
            },
            "message": {
                **TEXT,
                "description": (
                    "Why the test is right, citing its input and expected cells and the Requirements."
                ),
            },
        },
        guide="validator_reply",
    ),
    tool(
        "report",
        {
            "message": TEXT,
            "test_report_id": {
                **TEXT,
                "description": (
                    "For a test objection, the report_id of the objection you are passing "
                    "to the Profiler; omit for an ordinary task-knowledge report."
                ),
            },
        },
        required=["message"],
        guide="validator_report",
    ),
    tool("finish", {}, guide="validator_finish"),
]


def joint_writer_tool(item):
    """Describe the same test interfaces for the sole writer in w/o Validator."""
    result = deepcopy(item)
    function = result["function"]
    properties = function["parameters"]["properties"]
    fields = (
        properties["tests"]["items"]["properties"]
        if function["name"] == "write_tests"
        else properties
    )
    if function["name"] == "write_tests":
        item_schema = properties["tests"]["items"]
        item_schema["required"].append("requirement_id")
        fields["requirement_id"] = {
            **TEXT,
            "description": (
                "The semantic Requirement this test checks. "
                "You write tests for every semantic Requirement."
            ),
        }
        fields["test_id"]["description"] = (
            "Start a new ID with the item's requirement_id and a colon, then a short name; "
            "keep the ID when you change a test."
        )
    if function["name"] == "read_test":
        fields["id"]["description"] = (
            "One of your test IDs; omit to see the task knowledge and your list of tests."
        )
    guide = {
        "write_tests": "joint_write_tests",
        "edit_test": "validator_edit_test",
        "read_test": "joint_read_test",
        "delete_test": "validator_delete_test",
    }.get(function["name"])
    function["description"] = describe_tool(
        function["name"], function["parameters"], guide
    )
    return result
