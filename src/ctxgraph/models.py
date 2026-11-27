"""Normalized graph data model shared by every ctxgraph layer.

The parser layer may only emit :class:`Node` and :class:`Edge` objects (wrapped in
:class:`ParsedFile`).  Storage, retrieval, audit and MCP code consume the same
model without the parser ever importing the database layer.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class NodeKind(str, Enum):
    FILE = "file"
    MODULE = "module"
    CLASS = "class"
    INTERFACE = "interface"
    FUNCTION = "function"
    METHOD = "method"
    TEST = "test"
    DOC = "doc"


class EdgeKind(str, Enum):
    CONTAINS = "CONTAINS"
    IMPORTS = "IMPORTS"
    CALLS = "CALLS"
    INHERITS = "INHERITS"
    IMPLEMENTS = "IMPLEMENTS"
    TESTS = "TESTS"
    DEPENDS_ON = "DEPENDS_ON"
    SUPERSEDES = "SUPERSEDES"


class NodeStatus(str, Enum):
    ACTIVE = "active"
    DEPRECATED = "deprecated"
    SUPERSEDED = "superseded"


#: CONTAINS edges are structural and are deliberately excluded from coupling
#: metrics.  A function that is merely declared in a file must still be able to
#: have ``in_degree == 0`` so the dead-code audit is meaningful.
COUPLING_EDGE_KINDS: tuple[EdgeKind, ...] = tuple(
    k for k in EdgeKind if k is not EdgeKind.CONTAINS
)


def estimate_tokens(text: str | None) -> int:
    """Cheap, deterministic token estimate (roughly 4 characters per token)."""

    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


@dataclass(slots=True)
class Node:
    id: str
    kind: NodeKind
    name: str
    file_path: str
    qualname: str = ""
    start_line: int = 1
    end_line: int = 1
    content_hash: str = ""
    signature: str = ""
    docstring: str = ""
    body: str = ""
    token_estimate: int = 0
    signature_token_estimate: int = 0
    in_degree: int = 0
    out_degree: int = 0
    status: NodeStatus = NodeStatus.ACTIVE
    superseded_by: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.kind, str):
            self.kind = NodeKind(self.kind)
        if isinstance(self.status, str):
            self.status = NodeStatus(self.status)
        if not self.content_hash:
            self.content_hash = sha256_text(self.body or self.signature)
        if not self.token_estimate:
            self.token_estimate = estimate_tokens(self.body or self.signature)
        if not self.signature_token_estimate:
            self.signature_token_estimate = estimate_tokens(self.signature)

    @property
    def is_test(self) -> bool:
        return self.kind is NodeKind.TEST or bool(self.metadata.get("is_test"))

    @property
    def is_deprecated(self) -> bool:
        return self.status in (NodeStatus.DEPRECATED, NodeStatus.SUPERSEDED)

    @property
    def short_location(self) -> str:
        return f"{self.file_path}:{self.start_line}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "name": self.name,
            "qualname": self.qualname,
            "file_path": self.file_path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "content_hash": self.content_hash,
            "signature": self.signature,
            "docstring": self.docstring,
            "body": self.body,
            "token_estimate": self.token_estimate,
            "signature_token_estimate": self.signature_token_estimate,
            "in_degree": self.in_degree,
            "out_degree": self.out_degree,
            "status": self.status.value,
            "superseded_by": self.superseded_by,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Node":
        data = dict(data)
        data["kind"] = NodeKind(data.get("kind", "function"))
        data["status"] = NodeStatus(data.get("status", "active"))
        data.setdefault("metadata", {})
        return cls(**data)


@dataclass(slots=True)
class Edge:
    source_id: str
    kind: EdgeKind
    target_id: str | None = None
    target_ref: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.kind, str):
            self.kind = EdgeKind(self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "target_id": self.target_id,
            "target_ref": self.target_ref,
            "kind": self.kind.value,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Edge":
        data = dict(data)
        data["kind"] = EdgeKind(data.get("kind", "CALLS"))
        data.setdefault("metadata", {})
        return cls(**data)


@dataclass(slots=True)
class ParsedFile:
    """A parser's normalized output for a single source file."""

    file_path: str
    language: str
    content_hash: str
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "language": self.language,
            "content_hash": self.content_hash,
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
            "errors": self.errors,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ParsedFile":
        return cls(
            file_path=data["file_path"],
            language=data["language"],
            content_hash=data["content_hash"],
            nodes=[Node.from_dict(n) for n in data.get("nodes", [])],
            edges=[Edge.from_dict(e) for e in data.get("edges", [])],
            errors=list(data.get("errors", [])),
        )

    @property
    def file_node(self) -> Node | None:
        for node in self.nodes:
            if node.kind is NodeKind.FILE and node.file_path == self.file_path:
                return node
        return None
