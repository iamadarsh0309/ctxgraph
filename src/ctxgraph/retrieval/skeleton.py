"""Stable, signature-only repository skeleton generation."""

from __future__ import annotations

import re
from pathlib import Path

from ctxgraph.models import Node, NodeKind, NodeStatus
from ctxgraph.store import GraphStore

_WS_RE = re.compile(r"\s+")
_STATUS_MARKERS = {
    NodeStatus.DEPRECATED: "deprecated",
    NodeStatus.SUPERSEDED: "superseded",
}


def _compact(value: str, limit: int = 240) -> str:
    value = _WS_RE.sub(" ", value or "").strip()
    if limit and len(value) > limit:
        return value[: limit - 1].rstrip() + "…"
    return value


def _node_line(node: Node) -> str:
    signature = _compact(node.signature) or _compact(node.name)
    location = (
        f"L{node.start_line}"
        if node.start_line == node.end_line
        else f"L{node.start_line}-{node.end_line}"
    )
    marker = _STATUS_MARKERS.get(node.status)
    suffix = f" [{marker}]" if marker else ""
    return f"- {node.kind.value} `{node.qualname or node.name}` ({location}) — `{signature}`{suffix}"


def build_repo_map(store: GraphStore) -> str:
    """Return a deterministic Markdown skeleton containing only signatures."""

    nodes = [
        node
        for node in store.all_nodes()
        if node.kind is not NodeKind.FILE
    ]
    by_file: dict[str, list[Node]] = {}
    for node in nodes:
        by_file.setdefault(node.file_path, []).append(node)

    files = sorted(by_file)
    total_symbols = len(nodes)
    indexed_files = len(store.files())
    lines: list[str] = [
        "# ctxgraph repository map",
        "",
        "> Stable, signature-only architectural skeleton. Bodies are omitted.",
        "> Regenerate with `ctxgraph build`.",
        "",
        f"- files: {indexed_files}",
        f"- files with symbols: {len(files)}",
        f"- symbols: {total_symbols}",
        "",
    ]
    for file_path in files:
        lines.append(f"## {file_path}")
        entries = sorted(
            by_file[file_path], key=lambda n: (n.start_line, n.end_line, n.id)
        )
        for node in entries:
            lines.append(_node_line(node))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_repo_map(store: GraphStore, path: str | Path) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(build_repo_map(store), encoding="utf-8")
    return destination
