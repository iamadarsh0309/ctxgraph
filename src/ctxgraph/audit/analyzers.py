"""Architectural health analyzers."""

from __future__ import annotations

from dataclasses import dataclass, field

from ctxgraph.config import Rules
from ctxgraph.models import EdgeKind, Node
from ctxgraph.retrieval.blast import compute_blast_radius
from ctxgraph.store import GraphStore


@dataclass(slots=True)
class Hotspot:
    node: Node
    reasons: list[str]

    def to_dict(self) -> dict:
        return {
            "id": self.node.id,
            "kind": self.node.kind.value,
            "qualname": self.node.qualname,
            "file_path": self.node.file_path,
            "start_line": self.node.start_line,
            "in_degree": self.node.in_degree,
            "out_degree": self.node.out_degree,
            "reasons": self.reasons,
        }


@dataclass(slots=True)
class DeprecatedReference:
    source: Node
    target: dict
    edge_kind: str
    line: int | None = None

    def to_dict(self) -> dict:
        return {
            "source": {
                "id": self.source.id,
                "kind": self.source.kind.value,
                "qualname": self.source.qualname,
                "file_path": self.source.file_path,
                "start_line": self.source.start_line,
            },
            "target": self.target,
            "edge_kind": self.edge_kind,
            "line": self.line,
        }


@dataclass(slots=True)
class AuditReport:
    cycles: list[list[str]] = field(default_factory=list)
    hotspots: list[Hotspot] = field(default_factory=list)
    dead_code: list[Node] = field(default_factory=list)
    deprecated_references: list[DeprecatedReference] = field(default_factory=list)
    thresholds: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def stats(self) -> dict:
        return {
            "cycles": len(self.cycles),
            "hotspots": len(self.hotspots),
            "dead_code": len(self.dead_code),
            "deprecated_references": len(self.deprecated_references),
        }

    def to_dict(self) -> dict:
        return {
            "cycles": self.cycles,
            "hotspots": [item.to_dict() for item in self.hotspots],
            "dead_code": [_node_summary(node) for node in self.dead_code],
            "deprecated_references": [
                item.to_dict() for item in self.deprecated_references
            ],
            "thresholds": self.thresholds,
            "stats": self.stats,
            "notes": self.notes,
        }

    def render_markdown(self) -> str:
        lines = [*_render_header(self.stats, self.thresholds, self.notes)]
        lines.extend(_render_cycles(self.cycles))
        lines.extend(_render_hotspots(self.hotspots, self.thresholds))
        lines.extend(_render_dead_code(self.dead_code))
        lines.extend(_render_deprecated(self.deprecated_references))
        return "\n".join(lines).rstrip() + "\n"


@dataclass(slots=True)
class AuditChanges:
    modified: list[str] = field(default_factory=list)
    resolved: list[Node] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    impacted_files: list = field(default_factory=list)
    impacted_symbols: list = field(default_factory=list)
    tests: list[Node] = field(default_factory=list)
    cycles: list[list[str]] = field(default_factory=list)
    hotspots: list[Hotspot] = field(default_factory=list)
    dead_code: list[Node] = field(default_factory=list)
    deprecated_references: list[DeprecatedReference] = field(default_factory=list)
    thresholds: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def stats(self) -> dict:
        return {
            "cycles": len(self.cycles),
            "hotspots": len(self.hotspots),
            "dead_code": len(self.dead_code),
            "deprecated_references": len(self.deprecated_references),
            "impacted_files": len(self.impacted_files),
            "impacted_symbols": len(self.impacted_symbols),
            "tests": len(self.tests),
        }

    def to_dict(self) -> dict:
        return {
            "modified": self.modified,
            "resolved": [_node_summary(node) for node in self.resolved],
            "unresolved": self.unresolved,
            "impacted_files": [item.to_dict() for item in self.impacted_files],
            "impacted_symbols": [item.to_dict() for item in self.impacted_symbols],
            "tests": [_node_summary(node) for node in self.tests],
            "cycles": self.cycles,
            "hotspots": [item.to_dict() for item in self.hotspots],
            "dead_code": [_node_summary(node) for node in self.dead_code],
            "deprecated_references": [
                item.to_dict() for item in self.deprecated_references
            ],
            "thresholds": self.thresholds,
            "stats": self.stats,
            "notes": self.notes,
        }

    def render_markdown(self) -> str:
        lines: list[str] = ["# ctxgraph change audit", ""]
        lines.append(
            f"**Modified inputs:** {len(self.modified)} · "
            f"**resolved:** {len(self.resolved)} · "
            f"**impacted symbols:** {len(self.impacted_symbols)} · "
            f"**tests:** {len(self.tests)}"
        )
        if self.unresolved:
            lines.append(
                "**Unresolved:** " + ", ".join(f"`{value}`" for value in self.unresolved)
            )
        for note in self.notes:
            lines.append(f"> {note}")
        if self.resolved:
            lines.extend(["", "## Modified symbols"])
            for node in self.resolved:
                lines.append(
                    f"- `{node.id}` · {node.kind.value} · "
                    f"{node.file_path}:{node.start_line}"
                )
        if self.impacted_files:
            lines.extend(["", "## Impacted files"])
            for item in self.impacted_files:
                lines.append(f"- `{item.node.file_path}` · depth {item.depth}")
        if self.tests:
            lines.extend(["", "## Tests to run"])
            for node in self.tests:
                lines.append(f"- `{node.id}` · {node.file_path}:{node.start_line}")
        lines.extend(["", "## Issues", ""])
        lines.append(
            f"**Cycles:** {self.stats['cycles']} · "
            f"**Hotspots:** {self.stats['hotspots']} · "
            f"**Dead code:** {self.stats['dead_code']} · "
            f"**Deprecated refs:** {self.stats['deprecated_references']}"
        )
        lines.extend(_render_cycles(self.cycles))
        lines.extend(_render_hotspots(self.hotspots, self.thresholds))
        lines.extend(_render_dead_code(self.dead_code))
        lines.extend(_render_deprecated(self.deprecated_references))
        return "\n".join(lines).rstrip() + "\n"


def _node_summary(node: Node) -> dict:
    return {
        "id": node.id,
        "kind": node.kind.value,
        "name": node.name,
        "qualname": node.qualname,
        "file_path": node.file_path,
        "start_line": node.start_line,
        "end_line": node.end_line,
        "status": node.status.value,
        "in_degree": node.in_degree,
        "out_degree": node.out_degree,
        "superseded_by": node.superseded_by,
    }


def _thresholds(
    rules: Rules,
    max_fan_out: int | None,
    max_fan_in: int | None,
    include_tests: bool | None,
) -> dict:
    return {
        "max_fan_out": int(
            max_fan_out if max_fan_out is not None else rules.audit.max_fan_out
        ),
        "max_fan_in": int(
            max_fan_in if max_fan_in is not None else rules.audit.max_fan_in
        ),
        "dead_code_include_tests": bool(
            include_tests
            if include_tests is not None
            else rules.audit.include_tests
        ),
    }


def _hotspots(
    store: GraphStore, thresholds: dict
) -> list[Hotspot]:
    nodes = store.hotspots(
        max_fan_out=thresholds["max_fan_out"],
        max_fan_in=thresholds["max_fan_in"],
    )
    hotspots: list[Hotspot] = []
    for node in nodes:
        reasons: list[str] = []
        if node.out_degree >= thresholds["max_fan_out"]:
            reasons.append(f"high fan-out ({node.out_degree})")
        if node.in_degree >= thresholds["max_fan_in"]:
            reasons.append(f"high fan-in ({node.in_degree})")
        hotspots.append(Hotspot(node=node, reasons=reasons))
    return hotspots


def _deprecated(store: GraphStore) -> list[DeprecatedReference]:
    results: list[DeprecatedReference] = []
    for row in store.deprecated_references():
        line = row["metadata"].get("line")
        try:
            line = int(line) if line is not None else None
        except (TypeError, ValueError):
            line = None
        results.append(
            DeprecatedReference(
                source=row["source"],
                target=row["target"],
                edge_kind=row["edge_kind"],
                line=line,
            )
        )
    return results


def run_audit(
    store: GraphStore,
    rules: Rules,
    *,
    max_fan_out: int | None = None,
    max_fan_in: int | None = None,
    include_tests: bool | None = None,
) -> AuditReport:
    thresholds = _thresholds(rules, max_fan_out, max_fan_in, include_tests)
    cycles = store.cycles(
        kinds=[EdgeKind.IMPORTS, EdgeKind.DEPENDS_ON],
    )
    report = AuditReport(
        cycles=cycles,
        hotspots=_hotspots(store, thresholds),
        dead_code=store.dead_code(
            ignore_names=rules.audit.dead_code_ignore,
            ignore_patterns=rules.audit.dead_code_ignore_patterns,
            include_tests=thresholds["dead_code_include_tests"],
        ),
        deprecated_references=_deprecated(store),
        thresholds=thresholds,
    )
    if not any(report.stats.values()):
        report.notes.append("No architectural issues found.")
    return report


def _resolve_modified(store: GraphStore, values: list[str]) -> tuple[list[Node], list[str]]:
    resolved: list[Node] = []
    unresolved: list[str] = []
    seen: set[str] = set()
    for value in values:
        candidates: list[Node] = []
        direct = store.get_node(value)
        if direct is not None:
            candidates = [direct]
        elif store.find_file(value):
            file_id = store.find_file(value)
            if file_id:
                file_node = store.get_node(file_id)
                if file_node is not None:
                    candidates = [file_node]
        if not candidates:
            candidates = store.find_symbols(value, limit=5)
        if not candidates:
            unresolved.append(value)
            continue
        chosen = candidates[0]
        if chosen.id not in seen:
            seen.add(chosen.id)
            resolved.append(chosen)
    return resolved, unresolved


def audit_changes(
    store: GraphStore,
    rules: Rules,
    modified: list[str] | None = None,
    *,
    depth: int = 3,
    max_fan_out: int | None = None,
    max_fan_in: int | None = None,
) -> AuditChanges:
    """Audit the impact of a set of modified files/symbols.

    An empty/omitted ``modified`` list audits the full repository.  Otherwise
    only issues touching the changed or blast-radius-affected nodes are
    reported.
    """

    if not modified:
        report = run_audit(
            store,
            rules,
            max_fan_out=max_fan_out,
            max_fan_in=max_fan_in,
        )
        return AuditChanges(
            modified=[],
            cycles=report.cycles,
            hotspots=report.hotspots,
            dead_code=report.dead_code,
            deprecated_references=report.deprecated_references,
            thresholds=report.thresholds,
            notes=["No modified inputs supplied; ran a full-repository audit."],
        )

    thresholds = _thresholds(rules, max_fan_out, max_fan_in, None)
    resolved, unresolved = _resolve_modified(store, modified)
    result = AuditChanges(
        modified=list(modified),
        resolved=resolved,
        unresolved=unresolved,
        thresholds=thresholds,
    )
    if unresolved:
        result.notes.append(
            "Some modified inputs could not be resolved; pass repo-relative paths "
            "or fully-qualified symbol ids."
        )
    if not resolved:
        return result

    changed_ids: set[str] = {node.id for node in resolved}
    impacted_ids: set[str] = set(changed_ids)
    impacted_files: set[str] = set()
    for node in resolved:
        if node.kind.value == "file":
            impacted_files.add(node.id)
            # Every symbol in a modified file is part of the changed scope.
            for child in store.nodes_in_file(node.id):
                changed_ids.add(child.id)
                impacted_ids.add(child.id)
        else:
            impacted_files.add(node.file_path)
        blast = compute_blast_radius(store, node.id, depth=depth)
        impacted_ids.update(item.node.id for item in blast.impacted_symbols)
        impacted_ids.update(item.node.id for item in blast.impacted_files)
        impacted_files.update(item.node.file_path for item in blast.impacted_files)
        impacted_files.update(item.node.file_path for item in blast.impacted_symbols)
        for test in blast.tests:
            if test.id not in impacted_ids:
                impacted_ids.add(test.id)
        result.tests.extend(
            test for test in blast.tests if test.id not in {t.id for t in result.tests}
        )
        result.impacted_files.extend(
            item
            for item in blast.impacted_files
            if item.node.id not in {existing.node.id for existing in result.impacted_files}
        )
        result.impacted_symbols.extend(
            item
            for item in blast.impacted_symbols
            if item.node.id
            not in {existing.node.id for existing in result.impacted_symbols}
        )

    result.impacted_files.sort(key=lambda item: (item.depth, item.node.file_path))
    result.impacted_symbols.sort(
        key=lambda item: (item.depth, item.node.file_path, item.node.start_line)
    )
    result.tests.sort(key=lambda node: (node.file_path, node.start_line, node.id))

    for cycle in store.cycles(kinds=[EdgeKind.IMPORTS, EdgeKind.DEPENDS_ON]):
        if any(path in impacted_files for path in cycle):
            result.cycles.append(cycle)
    for hotspot in _hotspots(store, thresholds):
        if hotspot.node.id in impacted_ids or hotspot.node.file_path in impacted_files:
            result.hotspots.append(hotspot)
    for node in store.dead_code(
        ignore_names=rules.audit.dead_code_ignore,
        ignore_patterns=rules.audit.dead_code_ignore_patterns,
        include_tests=thresholds["dead_code_include_tests"],
    ):
        if node.id in changed_ids:
            result.dead_code.append(node)
    for reference in _deprecated(store):
        if (
            reference.source.id in impacted_ids
            or reference.target.get("id") in impacted_ids
            or reference.source.file_path in impacted_files
            or reference.target.get("file_path") in impacted_files
        ):
            result.deprecated_references.append(reference)
    if not any(result.stats[key] for key in ("cycles", "hotspots", "dead_code", "deprecated_references")):
        result.notes.append("No issues found in the changed blast radius.")
    return result


def _render_header(stats: dict, thresholds: dict, notes: list[str]) -> list[str]:
    lines = [
        "# ctxgraph audit",
        "",
        f"**Cycles:** {stats.get('cycles', 0)} · "
        f"**Hotspots:** {stats.get('hotspots', 0)} · "
        f"**Dead code:** {stats.get('dead_code', 0)} · "
        f"**Deprecated refs:** {stats.get('deprecated_references', 0)}",
        "",
        f"_Thresholds: fan-out ≥ {thresholds.get('max_fan_out')} · "
        f"fan-in ≥ {thresholds.get('max_fan_in')}_",
    ]
    for note in notes:
        lines.append(f"> {note}")
    return lines


def _render_cycles(cycles: list[list[str]]) -> list[str]:
    lines = ["", "## Circular dependencies"]
    if not cycles:
        lines.append("- none")
        return lines
    for index, cycle in enumerate(cycles, start=1):
        chain = " → ".join([*cycle, cycle[0]])
        lines.append(f"{index}. {chain}")
    return lines


def _render_hotspots(hotspots: list[Hotspot], thresholds: dict) -> list[str]:
    lines = ["", "## Coupling hotspots"]
    if not hotspots:
        lines.append("- none")
        return lines
    for item in hotspots:
        node = item.node
        lines.append(
            f"- `{node.id}` · in:{node.in_degree} out:{node.out_degree} · "
            f"{node.file_path}:{node.start_line} — {', '.join(item.reasons)}"
        )
    return lines


def _render_dead_code(nodes: list[Node]) -> list[str]:
    lines = ["", "## Potential dead code"]
    if not nodes:
        lines.append("- none")
        return lines
    for node in nodes:
        lines.append(
            f"- `{node.id}` · {node.kind.value} · "
            f"{node.file_path}:{node.start_line}"
        )
    return lines


def _render_deprecated(references: list[DeprecatedReference]) -> list[str]:
    lines = ["", "## Active references to deprecated symbols"]
    if not references:
        lines.append("- none")
        return lines
    for reference in references:
        target = reference.target
        replacement = (
            f" → use `{target.get('superseded_by')}`"
            if target.get("superseded_by")
            else ""
        )
        location = (
            f":{reference.line}" if reference.line is not None else ""
        )
        lines.append(
            f"- `{reference.source.id}` ({reference.edge_kind}) → "
            f"`{target.get('id')}` [{target.get('status')}]{replacement} · "
            f"{reference.source.file_path}{location}"
        )
    return lines
