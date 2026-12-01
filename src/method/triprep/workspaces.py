"""Synthesizer implementation files and frozen published knowledge; no source mappings."""

from __future__ import annotations

import copy
import os
import shutil
from pathlib import Path

from method.triprep.context import truncate_text
from method.triprep.evidence_pages import read_page
from method.triprep.profile_graph import ProfileGraph, node_read_path, save_json


class AgentWorkspaces:
    def __init__(self):
        self.evidence_copies = {}
        self.fork_files = {}
        self.pending_files = {}
        self.delivery_counter = 0
        self.node_views = {}
        self.node_sources = {}
        self.node_templates = {}
        self.synced_profiles = {}

    def root(self, state, role):
        return state.agent_workspace(role)

    def prepare(self, state, role, view, *, inherit=None):
        root = self.root(state, role)
        if not root.exists():
            root.mkdir(parents=True)
            if inherit is not None:
                previous = self.root(inherit, role)
                if previous.exists():
                    for path in previous.iterdir():
                        if path.name in {"sources", "sources.duckdb", "task_profile", "evidence", "profile"}:
                            continue
                        if path.is_dir():
                            shutil.copytree(path, root / path.name)
                        else:
                            shutil.copy2(path, root / path.name)
                    self.fork_files[(state.branch_id, role)] = self.private_files(root)
                    pending = copy.deepcopy(self.pending_files.get((inherit.branch_id, role), []))
                    if pending:
                        self.pending_files[(state.branch_id, role)] = pending
                        base_files = self.fork_files[(state.branch_id, role)]
                        for changes in pending:
                            for path, (_, content) in changes.items():
                                if content is None:
                                    base_files.pop(path, None)
                                else:
                                    base_files[path] = content
        self.sync(state, role, view)
        return root

    @staticmethod
    def private_files(root):
        """Exact private bytes; framework views and mapped data never transfer."""
        root = Path(root)
        excluded = {"sources", "sources.duckdb", "task_profile", "evidence", "profile", "context"}
        files = {}
        for directory, names, filenames in os.walk(root, followlinks=False):
            parent = Path(directory)
            names[:] = [
                name
                for name in names
                if not (parent / name).is_symlink()
                and not (hasattr(parent / name, "is_junction") and (parent / name).is_junction())
                and (parent / name).relative_to(root).parts[0] not in excluded
            ]
            for name in filenames:
                path = parent / name
                if path.relative_to(root).parts[0] in excluded or path.is_symlink():
                    continue
                files[path.relative_to(root).as_posix()] = path.read_bytes()
        return files

    def queue_files(self, state, role, before, after):
        key = (state.branch_id, role)
        base_files = self.fork_files.get(key, before)
        changes = {
            path: (base_files.get(path), after.get(path))
            for path in before.keys() | after.keys()
            if before.get(path) != after.get(path)
        }
        if changes:
            self.pending_files.setdefault(key, []).append(changes)
            if key in self.fork_files:
                for path, (_, content) in changes.items():
                    if content is None:
                        base_files.pop(path, None)
                    else:
                        base_files[path] = content

    def deliver_files(self, state, role):
        """Apply at inference boundaries; keep local edits and report conflicts."""
        root = self.root(state, role).resolve()
        conflicts = set()
        alternatives = []
        delivered = []
        for changes in self.pending_files.pop((state.branch_id, role), []):
            self.delivery_counter += 1
            for path, (before, after) in changes.items():
                destination = self.resolve(state, role, path)
                current = destination.read_bytes() if destination.is_file() else None
                if current == after:
                    continue
                blocked_parent = any(
                    parent.exists() and not parent.is_dir()
                    for parent in destination.parents
                    if parent.is_relative_to(root)
                )
                if current != before or destination.is_dir() or blocked_parent:
                    conflicts.add(path)
                    alternative = root / "messages" / f"inherited-files-{self.delivery_counter}" / path
                    if after is not None:
                        alternative.parent.mkdir(parents=True, exist_ok=True)
                        alternative.write_bytes(after)
                    alternatives.append(
                        {
                            "path": path,
                            "incoming_file": (
                                alternative.relative_to(root).as_posix() if after is not None else None
                            ),
                            "incoming_deleted": after is None,
                        }
                    )
                    continue
                if after is None:
                    destination.unlink()
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(after)
                if path == "pipeline.py":
                    state.pipeline_written(after.decode("utf-8") if after is not None else None)
                delivered.append(path)
        if delivered or conflicts:
            extra = (
                {"note": "Conflicting files keep your local content; review the supplied alternatives."}
                if conflicts
                else {}
            )
            state.notify(
                role,
                "inherited_files_received",
                files=delivered,
                conflicts=sorted(conflicts),
                alternatives=alternatives,
                **extra,
            )

    def sync(self, state, role, view):
        root = self.root(state, role)
        root.mkdir(parents=True, exist_ok=True)
        snapshot = {k: view[k] for k in ("evidence", "facts", "requirements", "targets", "edges")}
        source = (
            state.round_sources[role]
            if state.round_sources[role] is not None
            else state.graph.working(view["version"])
        )
        key = (state.branch_id, role)
        catalog_ids = sorted(set(view.get("fact_catalog", {})) | set(view.get("requirement_catalog", {})))
        basis = (source, catalog_ids)
        if self.node_sources.get(key) == basis and self.synced_profiles.get(key) == snapshot:
            return
        snapshot = copy.deepcopy(snapshot)
        if self.node_sources.get(key) != basis:
            self.node_templates[key] = {
                node_read_path(nid): ProfileGraph.test_basis(source, [], [nid])
                for nid in catalog_ids
            }
            self.node_sources[key] = copy.deepcopy(basis)
        node_views = copy.deepcopy(self.node_templates[key])
        evidence = {
            eid: node
            for graph in node_views.values()
            for eid, node in graph["evidence"].items()
        }
        evidence.update(snapshot["evidence"])
        evidence_root = root / "evidence"
        evidence_root.mkdir(exist_ok=True)
        allowed = set()
        for eid, node in evidence.items():
            name = eid.replace(":", "-").replace("/", "-").replace("\\", "-") + ".md"
            destination = evidence_root / name
            allowed.add(name)
            # Read the role-projected page index, never the unfiltered raw record.
            cache_key = (state.branch_id, role, eid)
            if self.evidence_copies.get(cache_key) == node and destination.exists():
                pass
            elif "page_index" in node:
                with destination.open("w", encoding="utf-8") as handle:
                    offset = 0
                    while True:
                        page = read_page(node["page_index"], offset, 16384)
                        handle.write(page["content"])
                        if page["next_offset"] is None:
                            break
                        offset = page["next_offset"]
            else:
                destination.write_text(str(node.get("content", "")), encoding="utf-8")
            self.evidence_copies[cache_key] = copy.deepcopy(node)
            node["content_ref"] = "evidence/" + name
            node.pop("page_index", None)
            # Mechanical integrity values stay in the audit, not the agent's file.
            if "scope" in node:
                node["scope"] = {
                    k: v
                    for k, v in node["scope"].items()
                    if k not in {"fact_contents", "declaration_contents", "source_contents"}
                }
        for graph in node_views.values():
            graph["evidence"] = {eid: copy.deepcopy(evidence[eid]) for eid in graph["evidence"]}
            for node in ProfileGraph.nodes(graph).values():
                node.pop("status", None)
        directory = root / "profile"
        directory.mkdir(exist_ok=True)
        previous_views = self.node_views.get(key, {})
        for path, graph in node_views.items():
            if previous_views.get(path) != graph:
                save_json(
                    root / path,
                    {k: graph[k] for k in ("evidence", "facts", "requirements", "targets", "edges")},
                )
        for path in directory.iterdir():
            if path.relative_to(root).as_posix() not in node_views:
                path.unlink()
        self.node_views[(state.branch_id, role)] = node_views
        for path in evidence_root.iterdir():
            if path.name not in allowed:
                path.unlink()
        if not state.without_profiler:
            # A run without a Profiler delivers no profile, so it maps none.
            save_json(root / "task_profile", snapshot)
        self.synced_profiles[key] = {
            k: copy.deepcopy(view[k])
            for k in ("evidence", "facts", "requirements", "targets", "edges")
        }

    def discard(self, branch_id):
        """Release the snapshots of a context that will not be delivered again."""
        for mapping in (
            self.fork_files,
            self.pending_files,
            self.node_sources,
            self.node_templates,
            self.node_views,
            self.synced_profiles,
            self.evidence_copies,
        ):
            for key in [k for k in mapping if k[0] == branch_id]:
                del mapping[key]

    def resolve(self, state, role, path):
        root = self.root(state, role).resolve()
        candidate = root / Path(path)
        logical = Path(os.path.abspath(candidate))
        if not logical.is_relative_to(root):
            raise ValueError("Use a path relative to your workspace")
        if not logical.resolve().is_relative_to(root):
            raise ValueError("Private file resolves outside your workspace")
        return logical

    def read(self, state, role, path, start_line, num_lines, limit):
        if start_line < 1 or num_lines < 1:
            raise ValueError("start_line and num_lines must be positive")
        file = self.resolve(state, role, path)
        if not file.is_file():
            if path == "pipeline.py":
                raise ValueError(
                    'pipeline.py has not been created. '
                    'Use write(path="pipeline.py", content=the complete program) before read or edit.'
                )
            source = next(
                (item for item in state.task["source_tables"] if item["filename"] == path),
                None,
            )
            if source is not None:
                raise ValueError(
                    "Original source rows are unavailable in this workspace. Use delivered task knowledge"
                    + ("." if state.without_profiler else "; report asks Profiler for missing facts.")
                )
            raise ValueError("File not found. Use a delivered workspace path: " + path)
        lines = file.read_text(encoding="utf-8-sig").splitlines(keepends=True)
        text = ""
        end = start_line - 1
        for line in lines[start_line - 1 : start_line - 1 + num_lines]:
            if text and len(text) + len(line) > limit:
                break
            if len(line) > limit:
                if file == self.resolve(state, role, "pipeline.py"):
                    raise ValueError(
                        f"Line {end + 1} of pipeline.py is longer than the {limit}-character read limit; "
                        "split it into shorter lines."
                    )
                # Delivered read-only views can hold long JSON values or Evidence rows.
                line = truncate_text(line, limit)
            text += line
            end += 1
        return {
            "path": path,
            "content": text,
            "start_line": start_line,
            "next_line": end + 1 if end < len(lines) else None,
            "total_lines": len(lines),
        }
