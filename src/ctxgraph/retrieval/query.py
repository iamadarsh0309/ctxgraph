"""Token-budgeted symbol context assembly."""

from __future__ import annotations

from dataclasses import dataclass, field

from ctxgraph.models import (
    EdgeKind,
    Node,
    NodeKind,
    NodeStatus,
    estimate_tokens,
)
from ctxgraph.retrieval.ranking import personalized_pagerank, rank_entries
from ctxgraph.store import GraphStore

_FENCE_LANGUAGES = {
    "python": "python",
    "typescript": "ts",
    "javascript": "js",
    "go": "go",
}


@dataclass(slots=True)
class ContextEntry:
    node: Node
    role: str
    depth: int
    mode: str = "signature"
    score: float = 0.0

    @property
    def token_estimate(self) -> int:
        return (
            self.node.token_estimate
            if self.mode == "full"
            else self.node.signature_token_estimate
        )

    def to_dict(self) -> dict:
        language = self.node.metadata.get("language")
        data = {
            "id": self.node.id,
            "kind": self.node.kind.value,
            "name": self.node.name,
            "qualname": self.node.qualname,
            "file_path": self.node.file_path,
            "start_line": self.node.start_line,
            "end_line": self.node.end_line,
            "status": self.node.status.value,
            "superseded_by": self.node.superseded_by,
            "role": self.role,
            "depth": self.depth,
            "mode": self.mode,
            "score": round(self.score, 4),
            "token_estimate": self.token_estimate,
            "signature": self.node.signature,
            "docstring": self.node.docstring,
        }
        if language:
            data["language"] = language
        if self.mode == "full":
            data["body"] = self.node.body or self.node.signature
        return data


@dataclass(slots=True)
class QueryResult:
    query: str
    target: Node | None
    target_entry: ContextEntry | None = None
    tests: list[ContextEntry] = field(default_factory=list)
    callers: list[ContextEntry] = field(default_factory=list)
    callees: list[ContextEntry] = field(default_factory=list)
    depth: int = 2
    budget: int = 4000
    used_tokens: int = 0
    omitted: list[str] = field(default_factory=list)
    include_deprecated: bool = False
    notes: list[str] = field(default_factory=list)
    matches: list[Node] = field(default_factory=list)

    @property
    def token_budget_exceeded(self) -> bool:
        return self.used_tokens > self.budget

    def to_dict(self) -> dict:
        return {
            "query": self.query,
            "target": self.target_entry.to_dict() if self.target_entry else None,
            "tests": [entry.to_dict() for entry in self.tests],
            "callers": [entry.to_dict() for entry in self.callers],
            "callees": [entry.to_dict() for entry in self.callees],
            "depth": self.depth,
            "budget": self.budget,
            "used_tokens": self.used_tokens,
            "budget_exceeded": self.token_budget_exceeded,
            "omitted": self.omitted,
            "include_deprecated": self.include_deprecated,
            "notes": self.notes,
            "matches": [
                {
                    "id": node.id,
                    "kind": node.kind.value,
                    "qualname": node.qualname,
                    "file_path": node.file_path,
                    "start_line": node.start_line,
                    "status": node.status.value,
                }
                for node in self.matches[:10]
            ],
        }

    def render_markdown(self) -> str:
        lines: list[str] = [f"# ctxgraph context: {self.query}", ""]
        if self.target_entry is not None:
            node = self.target_entry.node
            lines.append(
                f"**Target:** `{node.id}` · {node.kind.value} · "
                f"{node.file_path}:{node.start_line}-{node.end_line} · {node.status.value}"
            )
        else:
            lines.append("**Target:** not found")
        lines.append(
            f"**Depth:** {self.depth} · **Budget:** {self.budget} tokens · "
            f"**Used:** ~{self.used_tokens} tokens"
        )
        if self.omitted:
            lines.append(f"**Omitted:** {len(self.omitted)} entries over budget")
        for note in self.notes:
            lines.append(f"> {note}")
        if not self.target_entry:
            if self.matches:
                lines.append("")
                lines.append("## Closest matches")
                for node in self.matches[:10]:
                    lines.append(
                        f"- `{node.id}` · {node.kind.value} · "
                        f"{node.file_path}:{node.start_line} · {node.status.value}"
                    )
            return "\n".join(lines).rstrip() + "\n"

        target = self.target_entry
        lines.extend(
            [
                "",
                f"## Target — `{target.node.id}`",
                "",
                "```" + _fence(target.node),
                _entry_body(target),
                "```",
            ]
        )
        if self.tests:
            lines.extend(["", f"## Direct tests ({len(self.tests)})"])
            for entry in self.tests:
                lines.extend(_render_test(entry))
        if self.callers:
            lines.extend(["", f"## Callers ({len(self.callers)})"])
            lines.extend(_render_signatures(self.callers))
        if self.callees:
            lines.extend(["", f"## Callees ({len(self.callees)})"])
            lines.extend(_render_signatures(self.callees))
        if self.omitted:
            lines.extend(["", "## Omitted"])
            for node_id in self.omitted[:40]:
                lines.append(f"- `{node_id}`")
            if len(self.omitted) > 40:
                lines.append(f"- … and {len(self.omitted) - 40} more")
        return "\n".join(lines).rstrip() + "\n"


def _fence(node: Node) -> str:
    return _FENCE_LANGUAGES.get(str(node.metadata.get("language") or ""), "")


def _entry_body(entry: ContextEntry) -> str:
    if entry.mode == "full":
        return entry.node.body or entry.node.signature or entry.node.name
    return entry.node.signature or entry.node.name


def _first_doc_line(node: Node, limit: int = 150) -> str:
    for line in (node.docstring or "").splitlines():
        line = line.strip()
        if line:
            return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"
    return ""


def _render_test(entry: ContextEntry) -> list[str]:
    node = entry.node
    location = f"{node.file_path}:{node.start_line}-{node.end_line}"
    header = f"### Test `{node.id}` · {location}"
    lines = ["", header]
    doc = _first_doc_line(node)
    if doc:
        lines.append(f"> {doc}")
    lines.append("```" + _fence(node))
    lines.append(_entry_body(entry))
    lines.append("```")
    return lines


def _render_signatures(entries: list[ContextEntry]) -> list[str]:
    lines: list[str] = []
    current_depth: int | None = None
    for entry in entries:
        if entry.depth != current_depth:
            current_depth = entry.depth
            lines.append(f"### {current_depth}-hop")
        node = entry.node
        marker = ""
        if node.status is not NodeStatus.ACTIVE:
            marker = f" [{node.status.value}]"
        doc = _first_doc_line(node)
        doc_suffix = f" — {doc}" if doc else ""
        lines.append(
            f"- `{node.id}` · {node.kind.value} · "
            f"{node.file_path}:{node.start_line}{marker} — "
            f"`{node.signature or node.name}` (~{entry.token_estimate}t){doc_suffix}"
        )
    return lines


def _trim_to_budget(result: QueryResult) -> None:
    """Drop low-priority entries until the rendered context fits the budget."""

    result.used_tokens = estimate_tokens(result.render_markdown())
    while result.used_tokens > result.budget:
        if result.callees:
            dropped = result.callees.pop()
        elif result.callers:
            dropped = result.callers.pop()
        elif result.tests:
            dropped = result.tests.pop()
        else:
            break
        result.omitted.append(dropped.node.id)
        result.used_tokens = estimate_tokens(result.render_markdown())
    if result.used_tokens > result.budget:
        result.notes.append(
            "The target alone exceeds the token budget; it is included in full."
        )


def _resolve_target(
    store: GraphStore, query: str, include_deprecated: bool
) -> tuple[Node | None, list[Node], list[str]]:
    target, matches = store.resolve_symbol(query)
    active = [node for node in matches if include_deprecated or not node.is_deprecated]
    notes: list[str] = []
    if target is None:
        return None, active, notes
    if not include_deprecated and target.is_deprecated:
        notes.append(
            f"`{target.id}` is {target.status.value}; use --include-deprecated to "
            "include deprecated and superseded symbols."
        )
        return None, active, notes
    if len(active) > 1 and active[0].id == target.id:
        notes.append(
            f"{len(active)} symbols match `{query}`; using `{target.id}` "
            "(pass a fully-qualified id for a different result)."
        )
    return target, active, notes


def build_context(
    store: GraphStore,
    query: str,
    *,
    depth: int = 2,
    budget: int = 4000,
    include_deprecated: bool = False,
) -> QueryResult:
    """Assemble the token-budgeted context subgraph for ``query``."""

    depth = max(0, int(depth))
    budget = max(1, int(budget))
    target, matches, notes = _resolve_target(store, query, include_deprecated)
    result = QueryResult(
        query=query,
        target=target,
        depth=depth,
        budget=budget,
        include_deprecated=include_deprecated,
        notes=notes,
        matches=matches,
    )
    if target is None:
        result.used_tokens = estimate_tokens(result.render_markdown())
        return result

    result.target_entry = ContextEntry(
        node=target, role="target", depth=0, mode="full", score=1.0
    )
    included = {target.id}

    # Direct TESTS nodes for the target symbol.
    test_nodes = store.tests_for([target.id])
    test_nodes = [
        node
        for node in test_nodes
        if include_deprecated or not node.is_deprecated
    ]
    for node in sorted(test_nodes, key=lambda n: (n.file_path, n.start_line, n.id)):
        if node.id in included:
            continue
        included.add(node.id)
        result.tests.append(
            ContextEntry(node=node, role="test", depth=1, mode="full", score=1.0)
        )

    if depth > 0:
        for direction, role in (("in", "caller"), ("out", "callee")):
            traversal = store.traverse(
                [target.id],
                depth=depth,
                direction=direction,
                kinds=[EdgeKind.CALLS],
            )
            selected: dict[str, tuple[Node, int]] = {}
            for node, hop in traversal:
                if node.id == target.id or hop <= 0:
                    continue
                if node.id in included:
                    continue
                if not include_deprecated and node.is_deprecated:
                    continue
                if node.kind is NodeKind.DOC:
                    continue
                selected[node.id] = (node, hop)
            if not selected:
                continue
            ids = [target.id, *selected]
            scores = personalized_pagerank(
                ids, store.edges_between(ids), seeds=[target.id]
            )
            ranked = rank_entries(selected, scores)
            bucket = result.callers if role == "caller" else result.callees
            for node, hop, score in ranked:
                if node.id in included:
                    continue
                included.add(node.id)
                bucket.append(
                    ContextEntry(
                        node=node,
                        role=role,
                        depth=hop,
                        mode="signature",
                        score=score,
                    )
                )

    # Entries are attached in priority order (target, tests, close callers,
    # close callees); trim from the end until the rendered context fits.
    _trim_to_budget(result)
    return result
