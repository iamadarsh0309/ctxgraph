"""Shared tree-sitter and normalization helpers used by language adapters.

This module (and the whole ``ctxgraph.parser`` package) has no knowledge of
SQLite or any storage concern.  Adapters return ``Node``/``Edge`` objects only.
"""

from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass
from typing import Iterable, Iterator

from ctxgraph.models import (
    Edge,
    EdgeKind,
    Node,
    NodeKind,
    NodeStatus,
    ParsedFile,
    estimate_tokens,
    sha256_text,
)

# ---------------------------------------------------------------------------
# Languages / parser construction
# ---------------------------------------------------------------------------

_LANGUAGE_CACHE: dict[str, object] = {}
_PARSER_CACHE: dict[str, object] = {}


def load_language(module: object, attr: str = "language"):
    """Load a tree-sitter ``Language`` across tree-sitter API versions."""

    import tree_sitter

    key = f"{getattr(module, '__name__', module)}:{attr}"
    if key in _LANGUAGE_CACHE:
        return _LANGUAGE_CACHE[key]
    fn = getattr(module, attr)
    raw = fn()
    try:
        language = tree_sitter.Language(raw)
    except TypeError:  # pragma: no cover - very old tree-sitter
        language = raw
    _LANGUAGE_CACHE[key] = language
    return language


def load_parser(module: object, attr: str = "language"):
    """Build (and cache) a parser for a language pack."""

    import tree_sitter

    key = f"{getattr(module, '__name__', module)}:{attr}"
    if key in _PARSER_CACHE:
        return _PARSER_CACHE[key]
    language = load_language(module, attr)
    try:
        parser = tree_sitter.Parser(language)
    except TypeError:  # pragma: no cover - older tree-sitter
        parser = tree_sitter.Parser()
        parser.set_language(language)
    _PARSER_CACHE[key] = parser
    return parser


# ---------------------------------------------------------------------------
# Generic text helpers
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_COMMENT_PREFIX_RE = re.compile(r"^\s*(?:///|//|#|/\*+|\*+/?)\s?")
_TRAILING_BLOCK_RE = re.compile(r"\s*\{\s*$")
_PY_PREFIX_RE = re.compile(r"^[rRuUbBfF]{0,2}")


def text_of(source: bytes, node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def line_of(node) -> int:
    return int(node.start_point[0]) + 1


def end_line_of(node) -> int:
    # Tree-sitter end_point is exclusive; a node that ends at column 0 belongs
    # to the previous line from a human perspective.
    row = int(node.end_point[0])
    col = int(node.end_point[1])
    return row + 1 if col > 0 else max(1, row)


def normalize_signature(value: str) -> str:
    value = _WS_RE.sub(" ", value).strip()
    value = _TRAILING_BLOCK_RE.sub("", value).strip()
    return value


def compact_text(value: str, limit: int | None = None) -> str:
    value = _WS_RE.sub(" ", value).strip()
    if limit and len(value) > limit:
        return value[: limit - 1].rstrip() + "…"
    return value


def truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + "\n… [truncated]"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_test_path(rel_path: str) -> bool:
    parts = [p.lower() for p in rel_path.replace("\\", "/").split("/")]
    basename = parts[-1] if parts else ""
    if any(p in {"test", "tests", "__tests__", "spec", "specs"} for p in parts[:-1]):
        return True
    if basename.startswith("test_") or basename.startswith("test."):
        return True
    if re.search(r"(?:^|[._-])(?:test|spec)\.(?:py|ts|tsx|js|jsx|mjs|cjs)$", basename):
        return True
    if basename.endswith("_test.py") or basename.endswith("_test.go"):
        return True
    return False


def is_test_symbol(name: str, file_is_test: bool) -> bool:
    if not file_is_test:
        return False
    lowered = name.lower()
    if lowered.startswith(("test", "benchmark", "example", "fuzz", "spec")):
        return True
    if lowered.startswith(("it", "describe")):
        return True
    return False


_ENTRYPOINT_NAMES = {
    "main",
    "__main__",
    "__init__",
    "__new__",
    "__call__",
    "__enter__",
    "__exit__",
    "setup",
    "teardown",
    "setUp",
    "tearDown",
    "setUpClass",
    "tearDownClass",
    "init",
    "constructor",
    "default",
    "handler",
    "lambda_handler",
}


def is_entrypoint_name(name: str) -> bool:
    if name in _ENTRYPOINT_NAMES:
        return True
    if name.startswith("__") and name.endswith("__"):
        return True
    if name.startswith(("get_", "set_")):  # common framework hooks; still listed elsewhere
        return False
    return False


# ---------------------------------------------------------------------------
# Comments / docstrings / deprecation
# ---------------------------------------------------------------------------

def clean_comment(raw: str) -> str:
    lines: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        line = _COMMENT_PREFIX_RE.sub("", line)
        line = re.sub(r"\*/\s*$", "", line).strip()
        lines.append(line)
    return "\n".join(lines).strip()


def leading_comment(source_lines: list[str], start_line: int, max_lines: int = 40) -> str:
    """Return an adjacent leading comment block (1-based ``start_line``)."""

    idx = start_line - 2
    if idx < 0:
        return ""
    collected: list[str] = []
    # If the previous line is Python-style or line comments, walk upward.
    if source_lines[idx].lstrip().startswith(("#", "//")):
        while idx >= 0 and len(collected) < max_lines:
            line = source_lines[idx]
            stripped = line.strip()
            if not stripped:
                break
            if stripped.startswith(("#", "//")):
                collected.append(line)
                idx -= 1
                continue
            break
        collected.reverse()
        return clean_comment("\n".join(collected))
    # JSDoc / C-style block: find the closing */ then walk to opening /**
    if source_lines[idx].strip().endswith("*/"):
        block: list[str] = []
        while idx >= 0 and len(block) < max_lines:
            line = source_lines[idx]
            block.append(line)
            if "/*" in line:
                break
            idx -= 1
        block.reverse()
        return clean_comment("\n".join(block))
    return ""


def clean_python_string_literal(raw: str) -> str:
    value = raw.strip()
    value = _PY_PREFIX_RE.sub("", value)
    if value.startswith(('"""', "'''")):
        value = value[3:-3] if value.endswith(value[:3]) and len(value) >= 6 else value[3:]
    elif value.startswith(('"', "'")):
        value = value[1:-1] if len(value) >= 2 and value.endswith(value[0]) else value[1:]
    try:
        parsed = ast.literal_eval(raw.strip())
        if isinstance(parsed, str):
            value = parsed
    except Exception:
        pass
    return value.strip()


def python_docstring(body_node, source: bytes) -> str:
    if body_node is None:
        return ""
    for child in body_node.named_children:
        if child.type == "expression_statement":
            for inner in child.named_children:
                if inner.type == "string":
                    return clean_python_string_literal(text_of(source, inner))
            break
        if child.type not in {"comment"}:
            break
    return ""


_DEPRECATION_RE = re.compile(r"(?:^|\n)\s*@deprecated\b", re.IGNORECASE)
_DEPRECATED_LINE_RE = re.compile(r"(?:^|\n)\s*deprecated\s*:", re.IGNORECASE)
_REPLACEMENT_RE = re.compile(
    r"(?:superseded\s+by|replaced\s+by|use\s+instead|use)\s+"
    r"([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)",
    re.IGNORECASE,
)


def infer_deprecation(
    docstring: str = "", decorators: Iterable[str] = (), leading: str = ""
) -> tuple[NodeStatus, str | None, str | None]:
    """Infer deprecation from decorators, docstrings and comments.

    Returns ``(status, replacement_reference, reason)``.
    """

    combined = "\n".join([docstring or "", leading or "", *decorators])
    decorator_deprecated = any(
        re.search(r"(?:^|\W)deprecated(?:\W|$)", d, re.IGNORECASE) for d in decorators
    )
    doc_deprecated = bool(
        _DEPRECATION_RE.search(combined) or _DEPRECATED_LINE_RE.search(combined)
    )
    if not (decorator_deprecated or doc_deprecated):
        return NodeStatus.ACTIVE, None, None
    replacement = None
    match = _REPLACEMENT_RE.search(combined)
    if match:
        candidate = match.group(1)
        if candidate.lower() not in {"deprecated", "instead", "this", "it"}:
            replacement = candidate
    reason = None
    for line in combined.splitlines():
        if "deprecated" in line.lower():
            reason = compact_text(line, 240)
            break
    return NodeStatus.DEPRECATED, replacement, reason


# ---------------------------------------------------------------------------
# Signature / body extraction
# ---------------------------------------------------------------------------

def signature_before(
    source: bytes,
    node,
    body_node=None,
    *,
    strip_brace: bool = True,
    include_through: str | None = None,
) -> str:
    end = body_node.start_byte if body_node is not None else node.end_byte
    raw = source[node.start_byte : end].decode("utf-8", errors="replace")
    signature = normalize_signature(raw)
    if include_through and not signature.endswith(include_through):
        signature = normalize_signature(
            source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
        )
    if strip_brace:
        signature = signature.rstrip()
    return signature


def node_source(source: bytes, node) -> str:
    return text_of(source, node)


# ---------------------------------------------------------------------------
# Scope-aware traversal
# ---------------------------------------------------------------------------

def walk_scope(
    root,
    skip_types: set[str],
    *,
    skip_root_children: bool = False,
) -> Iterator:
    """Yield descendants of ``root`` without descending into nested scopes."""

    stack = list(reversed(root.children))
    while stack:
        node = stack.pop()
        if node.type in skip_types:
            continue
        yield node
        stack.extend(reversed(node.named_children))


def find_calls(root, source: bytes, skip_types: set[str], call_types: set[str]) -> list:
    return [n for n in walk_scope(root, skip_types) if n.type in call_types]


def unwrap_export(node):
    if node.type in {"export_statement", "ambient_declaration"}:
        decl = node.child_by_field_name("declaration")
        if decl is not None:
            return decl
    return node


def simplify_callee(raw: str) -> str:
    value = _WS_RE.sub("", raw or "")
    value = value.replace("?.", ".").replace("!", "")
    value = re.sub(r"<[^()]*>$", "", value)  # func<T> -> func
    value = value.strip()
    if value.startswith("(") or len(value) > 160:
        return ""
    return value


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------

@dataclass
class _EdgeKey:
    source_id: str
    kind: EdgeKind
    target: str


class FileBuilder:
    """Accumulates normalized graph objects for a single file."""

    def __init__(self, rel_path: str, source: bytes, language: str):
        self.rel_path = rel_path
        self.source = source
        self.language = language
        self.text = source.decode("utf-8", errors="replace")
        self.lines = self.text.splitlines() or [""]
        self.file_hash = sha256_bytes(source)
        self.file_is_test = is_test_path(rel_path)
        self.nodes: list[Node] = []
        self.edges: list[Edge] = []
        self._ids: set[str] = set()
        self._edge_keys: set[tuple[str, str, str, str]] = set()
        self.file_node = self._make_file_node()
        self.nodes.append(self.file_node)

    def _make_file_node(self) -> Node:
        name = self.rel_path.rsplit("/", 1)[-1]
        metadata = {
            "language": self.language,
            "line_count": len(self.lines),
            "size_bytes": len(self.source),
            "is_test": self.file_is_test,
        }
        return Node(
            id=self.rel_path,
            kind=NodeKind.FILE,
            name=name,
            file_path=self.rel_path,
            qualname="",
            start_line=1,
            end_line=len(self.lines),
            content_hash=self.file_hash,
            signature=f"{self.language} file · {len(self.lines)} lines",
            body="",
            token_estimate=1,
            signature_token_estimate=estimate_tokens(f"{self.language} file"),
            metadata=metadata,
        )

    def unique_id(self, qualname: str, line: int) -> str:
        base = f"{self.rel_path}::{qualname}" if qualname else self.rel_path
        candidate = base
        if candidate in self._ids:
            candidate = f"{base}#L{line}"
            counter = 2
            while candidate in self._ids:
                candidate = f"{base}#L{line}-{counter}"
                counter += 1
        self._ids.add(candidate)
        return candidate

    def add_node(
        self,
        *,
        kind: NodeKind,
        name: str,
        qualname: str,
        ts_node=None,
        start_line: int | None = None,
        end_line: int | None = None,
        signature: str = "",
        docstring: str = "",
        body: str = "",
        metadata: dict | None = None,
        status: NodeStatus = NodeStatus.ACTIVE,
        superseded_by: str | None = None,
        content_hash: str | None = None,
    ) -> Node:
        start = start_line if start_line is not None else (line_of(ts_node) if ts_node else 1)
        end = end_line if end_line is not None else (end_line_of(ts_node) if ts_node else start)
        if not qualname:
            qualname = name
        node_id = self.unique_id(qualname, start)
        meta = dict(metadata or {})
        meta.setdefault("language", self.language)
        meta.setdefault("is_test", kind is NodeKind.TEST or self.file_is_test)
        if not body and signature:
            body = signature
        node = Node(
            id=node_id,
            kind=kind,
            name=name,
            file_path=self.rel_path,
            qualname=qualname,
            start_line=max(1, start),
            end_line=max(start, end),
            content_hash=content_hash or sha256_text(body or signature),
            signature=compact_text(signature),
            docstring=docstring[:4000],
            body=body,
            token_estimate=estimate_tokens(body or signature),
            signature_token_estimate=estimate_tokens(signature),
            status=status,
            superseded_by=superseded_by,
            metadata=meta,
        )
        self.nodes.append(node)
        return node

    def add_edge(
        self,
        source,
        kind: EdgeKind,
        *,
        target_id: str | None = None,
        target_ref: str | None = None,
        line: int | None = None,
        confidence: float | None = None,
        metadata: dict | None = None,
    ) -> None:
        source_id = source.id if isinstance(source, Node) else str(source)
        if not target_id and not target_ref:
            return
        target = target_id or f"ref:{target_ref}"
        # Keep unresolved references per line: two import statements can target
        # the same module with different imported names, and repeated calls are
        # merged later with line metadata by the resolver.
        key = (
            source_id,
            kind.value,
            target,
            str(line) if target_ref is not None else "",
        )
        if key in self._edge_keys:
            return
        self._edge_keys.add(key)
        meta = dict(metadata or {})
        if line is not None:
            meta.setdefault("line", line)
        if confidence is not None:
            meta.setdefault("confidence", round(float(confidence), 2))
        self.edges.append(
            Edge(
                source_id=source_id,
                kind=kind,
                target_id=target_id,
                target_ref=target_ref,
                metadata=meta,
            )
        )

    def contains(self, parent: Node, child: Node) -> None:
        self.add_edge(
            parent,
            EdgeKind.CONTAINS,
            target_id=child.id,
            line=child.start_line,
            confidence=1.0,
        )

    def leading_comment(self, start_line: int) -> str:
        return leading_comment(self.lines, start_line)

    def add_deprecation(self, node: Node, decorators: list[str], leading: str = "") -> None:
        status, replacement, reason = infer_deprecation(node.docstring, decorators, leading)
        if status is NodeStatus.ACTIVE:
            return
        node.status = status
        if replacement:
            node.superseded_by = replacement
            node.metadata["deprecated_replacement"] = replacement
        if reason:
            node.metadata["deprecation_reason"] = reason
        if decorators:
            node.metadata["decorators"] = decorators

    def finish(self, errors: list[str] | None = None) -> ParsedFile:
        return ParsedFile(
            file_path=self.rel_path,
            language=self.language,
            content_hash=self.file_hash,
            nodes=self.nodes,
            edges=self.edges,
            errors=list(errors or []),
        )


# ---------------------------------------------------------------------------
# Common skip sets
# ---------------------------------------------------------------------------

PY_SCOPE_SKIP = {"function_definition", "class_definition", "lambda", "decorated_definition"}
TS_SCOPE_SKIP = {
    "function_declaration",
    "generator_function_declaration",
    "function_expression",
    "arrow_function",
    "method_definition",
    "class_declaration",
    "abstract_class_declaration",
    "internal_module",
    "module",
}
GO_SCOPE_SKIP = {"function_declaration", "method_declaration", "func_literal"}

BUILTIN_CALL_NAMES = {
    # Python
    "print", "len", "range", "str", "int", "float", "bool", "list", "dict", "set",
    "tuple", "bytes", "open", "super", "isinstance", "issubclass", "getattr",
    "setattr", "hasattr", "delattr", "type", "object", "enumerate", "zip", "map",
    "filter", "sum", "min", "max", "abs", "any", "all", "sorted", "reversed",
    "repr", "format", "iter", "next", "id", "hash", "vars", "dir", "exec", "eval",
    "compile", "input", "breakpoint", "staticmethod", "classmethod", "property",
    "dataclass", "field", "namedtuple", "partial", "reduce",
    # JavaScript / TypeScript
    "console", "require", "parseInt", "parseFloat", "String", "Number", "Boolean",
    "Array", "Object", "JSON", "Math", "Date", "RegExp", "Promise", "Error",
    "setTimeout", "setInterval", "clearTimeout", "clearInterval", "fetch", "alert",
    "encodeURIComponent", "decodeURIComponent", "structuredClone", "queueMicrotask",
    # Go
    "make", "new", "append", "copy", "delete", "close", "panic", "recover",
    "complex", "real", "imag", "cap", "println",
}


CALL_TYPES_BY_LANGUAGE = {
    "python": {"call"},
    "typescript": {"call_expression", "new_expression"},
    "javascript": {"call_expression", "new_expression"},
    "go": {"call_expression"},
}
