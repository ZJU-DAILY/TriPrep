"""Agent-reported format-Fact counts over the complete source inventory."""

from __future__ import annotations

import copy

READ_OPTIONS = {
    "dtype": str,
    "keep_default_na": False,
    "na_filter": False,
    "skip_blank_lines": False,
}


class SourceCoverage:
    def __init__(self, manifest=None):
        self.manifest = copy.deepcopy(manifest or {})

    def validate_facts(self, graph):
        counts = {}
        for fact in graph["facts"].values():
            if fact.get("type") != "format":
                continue
            table, columns, count = fact["table"], fact["columns"], fact["count"]
            source = self.manifest.get(table)
            if source is None:
                raise ValueError(
                    f"{fact['id']}: unknown source table {table}; source tables: {sorted(self.manifest)}"
                )
            unknown = [column for column in columns if column not in source["columns"]]
            if unknown:
                raise ValueError(
                    f"{fact['id']}: {table} has no columns {unknown}; use the exact source column names"
                )
            if type(count) is not int or count < 0:
                raise ValueError(
                    f"{fact['id']}: count must be a nonnegative integer from a source query"
                )
            if fact.get("status") == "established" and not self._query_support(graph, fact["id"]):
                raise ValueError(
                    f"{fact['id']}: an established format Fact needs a directly supporting "
                    "successful query_result Evidence parent"
                )
            for column in columns:
                key = (table, column)
                counts[key] = counts.get(key, 0) + count
                if source["rows"] is not None and counts[key] > source["rows"]:
                    raise ValueError(
                        f"{table}.{column}: reported counts exceed its {source['rows']} cells; "
                        "correct counts or overlapping categories"
                    )

    @staticmethod
    def _query_support(graph, fact_id):
        """Return successful query Evidence that directly supports a Fact.

        A source schema/header record proves that a column exists, but it does
        not prove any cell classification. Counting an established format Fact
        supported only by a header (or by an unsuccessful query) would allow
        claiming explained coverage without actually inspecting the cells.
        """
        return [
            edge["source"]
            for edge in graph["edges"].values()
            if edge.get("kind") == "directed"
            and edge.get("target") == fact_id
            and edge.get("source") in graph["evidence"]
            and graph["evidence"][edge["source"]].get("kind") == "query_result"
            and graph["evidence"][edge["source"]].get("scope", {}).get("successful") is True
        ]

    def summary(self, graph):
        if any(source["rows"] is None for source in self.manifest.values()):
            columns = [
                {
                    "table_id": table,
                    "column": column,
                    "cells": None,
                    "reported": 0,
                    "explained": 0,
                    "reported_rate": None,
                    "explained_rate": None,
                    "complete": False,
                    "pending_fact_ids": [],
                    "fact_counts": {},
                    "unsupported_fact_ids": [],
                    "query_supported": False,
                }
                for table, source in self.manifest.items()
                for column in source["columns"]
            ]
            return {
                "cells": None,
                "reported": 0,
                "explained": 0,
                "total_columns": len(columns),
                "completed_columns": 0,
                "reported_rate": None,
                "explained_rate": None,
                "complete": False,
                "initializing": True,
                "tables": {},
                "columns": columns,
                "counting": (
                    "Source import is still running. Row and cell totals are not yet known; "
                    "this is not an empty source. Queries can be queued and run when initialization completes."
                ),
            }

        from method.triprep.profile_graph import ProfileGraph

        columns = []
        for table, source in self.manifest.items():
            for column in source["columns"]:
                facts = [
                    f
                    for f in graph["facts"].values()
                    if f.get("type") == "format"
                    and f["table"] == table
                    and column in f["columns"]
                ]
                ready = [
                    f
                    for f in facts
                    if f.get("status") == "established"
                    and ProfileGraph.can_confirm(graph, f["id"])
                    and self._query_support(graph, f["id"])
                ]
                reported = sum(f["count"] for f in facts)
                explained = sum(f["count"] for f in ready)
                complete = bool(
                    facts
                    and len(ready) == len(facts)
                    and reported == source["rows"]
                    and explained == source["rows"]
                )
                columns.append(
                    {
                        "table_id": table,
                        "column": column,
                        "cells": source["rows"],
                        "reported": reported,
                        "explained": explained,
                        "reported_rate": reported / source["rows"] if source["rows"] else None,
                        "explained_rate": explained / source["rows"] if source["rows"] else None,
                        "complete": complete,
                        "pending_fact_ids": [f["id"] for f in facts if f not in ready],
                        "fact_counts": {f["id"]: f["count"] for f in facts},
                        "unsupported_fact_ids": [
                            f["id"] for f in facts if not self._query_support(graph, f["id"])
                        ],
                        "query_supported": all(
                            bool(self._query_support(graph, f["id"])) for f in facts
                        ),
                    }
                )

        def aggregate(items):
            result = {key: sum(c[key] for c in items) for key in ("cells", "reported", "explained")}
            result.update(
                total_columns=len(items),
                completed_columns=sum(c["complete"] for c in items),
                reported_rate=result["reported"] / result["cells"] if result["cells"] else None,
                explained_rate=result["explained"] / result["cells"] if result["cells"] else None,
                complete=bool(items) and all(c["complete"] for c in items),
            )
            return result

        return {
            **aggregate(columns),
            "tables": {
                t: aggregate([c for c in columns if c["table_id"] == t])
                for t in self.manifest
            },
            "columns": sorted(columns, key=lambda c: c["complete"]),
            "counting": (
                "cells is the number of source cells; reported sums the counts of all format Facts; "
                "explained sums only the counts of established format Facts with a successful query result "
                "as an Evidence parent (schema Evidence alone is not enough). Rates are fractions of cells "
                "(null for zero rows). A column with no rows still needs a zero-count format Fact with that support."
            ),
        }

    def report(self, graph):
        """Per-column coverage as one compact table, unfinished columns first."""
        summary = self.summary(graph)
        if summary.get("initializing"):
            return summary["counting"]

        def cell(value):
            return str(value).replace("|", "&#124;")

        lines = [
            f"{summary['completed_columns']} of {summary['total_columns']} source columns are fully explained; "
            f"{summary['explained']} of {summary['cells']} cells are explained.",
            "A column is fully explained when the counts of its format Facts add up to its rows and each of those "
            "Facts is established with a successful query result as an Evidence parent. A column with no rows still "
            "needs a zero-count format Fact.",
            "",
            "| table | column | rows | reported | explained | format Facts (count) | not counted yet |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for c in summary["columns"]:
            facts = ", ".join(f"{fid} ({n})" for fid, n in c["fact_counts"].items()) or "none"
            pending = (
                ", ".join(
                    fid + (" (no query Evidence parent)" if fid in c["unsupported_fact_ids"] else "")
                    for fid in c["pending_fact_ids"]
                )
                or "—"
            )
            lines.append(
                f"| {cell(c['table_id'])} | `{cell(c['column'])}` | {c['cells']} | {c['reported']} | "
                f"{c['explained']} | {cell(facts)} | {cell(pending)} |"
            )
        return "\n".join(lines)

    def feedback(self, graph):
        summary = self.summary(graph)
        unfinished = {}
        for column in summary["columns"]:
            if not column["complete"]:
                unfinished.setdefault(column["table_id"], []).append(column["column"])
        return {
            **{k: v for k, v in summary.items() if k not in {"columns", "tables"}},
            "unfinished_columns": unfinished,
            "detail": 'Use read(id="coverage") for all per-column counts.',
        }

    def problems(self, graph):
        summary = self.summary(graph)
        if summary.get("initializing"):
            return [
                "source coverage inventory is initializing; continue independent task work "
                "while queued queries await source readiness"
            ]
        if summary["complete"]:
            return []
        pending = [
            f"{c['table_id']}.{c['column']}: {c['explained']} of {c['cells']} cells explained"
            + (
                f", format Facts not counted yet: {', '.join(c['pending_fact_ids'])}"
                if c["pending_fact_ids"]
                else ""
            )
            for c in summary["columns"]
            if not c["complete"]
        ]
        return [
            "source format-Fact coverage incomplete: "
            + ("; ".join(pending) or "source inventory not initialized")
        ]
