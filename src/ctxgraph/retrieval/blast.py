"""Reverse dependency / blast-radius analysis."""

from __future__ import annotations

from dataclasses import dataclass, field

from ctxgraph.models import EdgeKind, Node, NodeKind
from ctxgraph.store import GraphStore

_IMPACT_KINDS = (EdgeKind.CALLS, EdgeKind.IMPORTS, EdgeKind.DEPENDS_ON)


@dataclass(slots=True)
class ImpactedNode:
    node: Node
    depth: int

    def to_dict(self) -> dict:
        return {
            "id": self.node.id,
            "kind": self.node.kind.value,
            "name": self.node.name,
            "qualname": self.node.qualname,
            "file_path": self.node.file_path,
            "start_line": self.node.start_line,
            "end_line": self.node.end_line,
            "status": self.node.status.value,
            "depth": self.depth,
        }


@dataclass(slots=True)
class BlastRadiusResult:
    query: str
    target: Node | None
    depth: int = 3
    impacted_files: list[ImpactedNode] = field(default_factory=list)
    impacted_symbols: list[ImpactedNode] = field(default_factory=list)
    tests: list[Node] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    matches: list[Node] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "query": self.query,
            "target": (
                {
                    "id": self.target.id,
                    "kind": self.target.kind.value,
                    "name": self.target.name,
                    "qualname": self.target.qualname,
                    "file_path": self.target.file_path,
                    "start_line": self.target.start_line,
                    "end_line": self.target.end_line,
                    "status": self.target.status.value,
                }
                if self.target
                else None
            ),
            "depth": self.depth,
            "impacted_files": [item.to_dict() for item in self.impacted_files],
            "impacted_symbols": [item.to_dict() for item in self.impacted_symbols],
            "tests": [
                {
                    "id": node.id,
                    "kind": node.kind.value,
                    "name": node.name,
                    "file_path": node.file_path,
                    "start_line": node.start_line,
                    "end_line": node.end_line,
                }
                for node in self.tests
            ],
            "notes": self.notes,
            "matches": [
                {
                    "id": node.id,
                    "qualname": node.qualname,
                    "file_path": node.file_path,
                    "start_line": node.start_line,
                }
                for node in self.matches[:10]
            ],
        }

    def render_markdown(self) -> str:
        lines: list[str] = [f"# Blast radius: {self.query}", ""]
        if self.target is not None:
            lines.append(
                f"**Target:** `{self.target.id}` · {self.target.kind.value} · "
                f"{self.target.file_path}:{self.target.start_line}"
            )
        else:
            lines.append("**Target:** not found")
        lines.append(
            f"**Depth:** {self.depth} · **Impacted symbols:** "
            f"{len(self.impacted_symbols)} · **Files:** {len(self.impacted_files)} · "
            f"**Tests:** {len(self.tests)}"
        )
        for note in self.notes:
            lines.append(f"> {note}")
        if self.target is None:
            if self.matches:
                lines.extend(["", "## Closest matches"])
                for node in self.matches[:10]:
                    lines.append(
                        f"- `{node.id}` · {node.kind.value} · "
                        f"{node.file_path}:{node.start_line}"
                    )
            return "\n".join(lines).rstrip() + "\n"

        lines.extend(["", "## Impacted files"])
        if self.impacted_files:
            for item in self.impacted_files:
                node = item.node
                lines.append(f"- `{node.file_path}` · depth {item.depth}")
        else:
            lines.append("- none")

        lines.extend(["", "## Impacted symbols"])
        if self.impacted_symbols:
            for item in self.impacted_symbols:
                node = item.node
                lines.append(
                    f"- `{node.id}` · {node.kind.value} · "
                    f"{node.file_path}:{node.start_line} · depth {item.depth}"
                )
        else:
            lines.append("- none")

        lines.extend(["", "## Tests to run"])
        if self.tests:
            for node in self.tests:
                lines.append(
                    f"- `{node.id}` · {node.file_path}:{node.start_line}"
                )
        else:
            lines.append("- none")
        return "\n".join(lines).rstrip() + "\n"


def _file_node(store: GraphStore, file_path: str) -> Node | None:
    node = store.get_node(file_path)
    return node if node is not None and node.kind is NodeKind.FILE else None


def compute_blast_radius(
    store: GraphStore, query: str, *, depth: int = 3
) -> BlastRadiusResult:
    depth = max(0, int(depth))
    target, matches = store.resolve_symbol(query)
    result = BlastRadiusResult(
        query=query, target=target, depth=depth, matches=matches
    )
    if target is None:
        return result

    impacted: dict[str, ImpactedNode] = {}
    files: dict[str, ImpactedNode] = {}

    def add_file(path: str, hop: int) -> None:
        node = _file_node(store, path)
        if node is None:
            return
        existing = files.get(node.id)
        if existing is None or hop < existing.depth:
            files[node.id] = ImpactedNode(node=node, depth=max(0, hop))

    def add_symbol(node: Node, hop: int) -> None:
        if node.kind is NodeKind.FILE or node.id == target.id:
            return
        existing = impacted.get(node.id)
        if existing is None or hop < existing.depth:
            impacted[node.id] = ImpactedNode(node=node, depth=max(0, hop))

    target_file = target.file_path
    add_file(target_file, 0)
    seeds: list[str] = [target.id]
    if target.kind is NodeKind.FILE:
        # A changed file affects callers of every symbol it declares.
        for node in store.nodes_in_file(target.id):
            if node.kind is not NodeKind.FILE:
                seeds.append(node.id)

    seed_ids = set(seeds)
    if depth > 0:
        traversal = store.traverse(
            seeds, depth=depth, direction="in", kinds=_IMPACT_KINDS
        )
        for node, hop in traversal:
            if node.id == target.id or node.id in seed_ids:
                continue
            if node.kind is NodeKind.FILE:
                add_file(node.file_path, hop)
            else:
                add_symbol(node, hop)
                add_file(node.file_path, hop)

    # Files that import any impacted symbol's file are also in the blast area.
    if depth > 0 and files:
        file_traversal = store.traverse(
            list(files),
            depth=depth,
            direction="in",
            kinds=[EdgeKind.IMPORTS, EdgeKind.DEPENDS_ON],
        )
        for node, hop in file_traversal:
            if node.kind is NodeKind.FILE and node.id not in files:
                add_file(node.file_path, hop)

    result.impacted_files = sorted(
        files.values(),
        key=lambda item: (item.depth, item.node.file_path, item.node.id),
    )
    result.impacted_symbols = sorted(
        impacted.values(),
        key=lambda item: (
            item.depth,
            item.node.file_path,
            item.node.start_line,
            item.node.id,
        ),
    )

    impacted_ids = [*seeds, target.id, *files, *impacted]
    tests = store.tests_for(impacted_ids)
    seen: set[str] = set()
    for node in tests:
        if node.id in seen:
            continue
        seen.add(node.id)
        result.tests.append(node)
    result.tests.sort(key=lambda n: (n.file_path, n.start_line, n.id))

    has_downstream = any(item.depth > 0 for item in result.impacted_files)
    if not result.impacted_symbols and not has_downstream and depth > 0:
        result.notes.append("No reverse CALLS/IMPORTS/DEPENDS_ON edges were found.")
    return result
