"""Turn raw parser payloads into a resolved repository graph.

The parser deliberately leaves CALLS/IMPORTS/INHERITS targets as references.
This module performs best-effort, language-aware symbol resolution in memory,
then emits only concrete ``Node``/``Edge`` objects for the store.
"""

from __future__ import annotations

import posixpath
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from ctxgraph.config import Rules
from ctxgraph.models import (
    Edge,
    EdgeKind,
    Node,
    NodeKind,
    NodeStatus,
    ParsedFile,
)

CALLABLE_KINDS = {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.TEST}
TYPE_KINDS = {NodeKind.CLASS, NodeKind.INTERFACE}
SYMBOL_KINDS = {
    NodeKind.CLASS,
    NodeKind.INTERFACE,
    NodeKind.FUNCTION,
    NodeKind.METHOD,
    NodeKind.TEST,
    NodeKind.MODULE,
}

BUILTIN_CALLS = {
    "print", "len", "range", "str", "int", "float", "bool", "list", "dict", "set",
    "tuple", "bytes", "open", "super", "isinstance", "issubclass", "getattr",
    "setattr", "hasattr", "delattr", "type", "object", "enumerate", "zip", "map",
    "filter", "sum", "min", "max", "abs", "any", "all", "sorted", "reversed",
    "repr", "format", "iter", "next", "id", "hash", "vars", "dir", "exec", "eval",
    "compile", "input", "breakpoint", "staticmethod", "classmethod", "property",
    "dataclass", "field", "namedtuple", "partial", "reduce", "Exception",
    "ValueError", "TypeError", "KeyError", "RuntimeError", "StopIteration",
    "console", "require", "parseInt", "parseFloat", "String", "Number", "Boolean",
    "Array", "Object", "JSON", "Math", "Date", "RegExp", "Promise", "Error",
    "setTimeout", "setInterval", "clearTimeout", "clearInterval", "fetch", "alert",
    "encodeURIComponent", "decodeURIComponent", "structuredClone", "queueMicrotask",
    "expect", "describe", "it", "test", "beforeEach", "afterEach", "beforeAll",
    "afterAll", "jest", "vi", "cy", "render", "screen", "fireEvent", "waitFor",
    "make", "new", "append", "copy", "delete", "close", "panic", "recover",
    "complex", "real", "imag", "cap", "println", "clear",
}

# Go conversions and builtins that are not repository symbols.  Kept separate
# from BUILTIN_CALLS so a first-party declaration can still win during lookup.
GO_BUILTIN_CALLS = BUILTIN_CALLS | {
    "string", "rune", "byte", "int8", "int16", "int32", "int64",
    "uint", "uint8", "uint16", "uint32", "uint64", "uintptr", "float32",
    "float64", "complex64", "complex128", "bool", "error", "any",
}

_PAREN_RE = re.compile(r"\([^()]*\)")
_GENERIC_RE = re.compile(r"<[^<>]*>")


def _edge_confidence(metadata: dict, default: float = 0.5) -> float:
    try:
        value = float(metadata.get("confidence", default))
    except (TypeError, ValueError):
        value = default
    return max(0.0, min(1.0, value))


def normalize_ref(raw: str) -> str:
    value = (raw or "").strip()
    if value.startswith("new "):
        value = value[4:].lstrip()
    else:
        # The parser strips whitespace from callee expressions, turning
        # ``new Api().run`` into ``newApi().run``.  Recover the constructor
        # reference instead of treating ``newApi`` as a symbol.
        value = re.sub(r"^new(?=[A-Z_$])", "", value)
    value = re.sub(r"\s+", "", value)
    value = value.replace("?.", ".").replace("!", "")
    value = value.replace("super()", "super")
    value = _PAREN_RE.sub("", value)
    value = _GENERIC_RE.sub("", value)
    value = value.strip("*&")
    value = value.lstrip(".")
    if not value or any(ch in value for ch in "=+*/\\|%!?[]{};,:'\"`"):
        return ""
    return value


@dataclass(slots=True)
class ImportBinding:
    local: str
    targets: list[str]
    imported_name: str | None = None
    kind: str = "symbol"


@dataclass(slots=True)
class ImportContext:
    bindings: dict[str, list[ImportBinding]] = field(default_factory=dict)
    wildcards: list[ImportBinding] = field(default_factory=list)

    def add(self, binding: ImportBinding) -> None:
        if not binding.targets:
            return
        if binding.local == "*":
            self.wildcards.append(binding)
        else:
            self.bindings.setdefault(binding.local, []).append(binding)


@dataclass(slots=True)
class Resolved:
    node: Node
    confidence: float
    strategy: str


@dataclass(slots=True)
class ResolutionResult:
    nodes: list[Node]
    edges: list[Edge]
    warnings: list[str]
    stats: dict[str, int]


class Resolver:
    def __init__(self, payloads: dict[str, ParsedFile], rules: Rules, root: Path):
        self.payloads = payloads
        self.rules = rules
        self.root = Path(root)
        self.warnings: list[str] = []
        self.nodes: dict[str, Node] = {}
        self.edges: list[Edge] = []
        self.by_file: dict[str, list[Node]] = {}
        self.by_name: dict[str, list[Node]] = {}
        self.by_qualname: dict[str, list[Node]] = {}
        self.by_file_name: dict[tuple[str, str], list[Node]] = {}
        self.by_file_qualname: dict[tuple[str, str], list[Node]] = {}
        self.contexts: dict[str, ImportContext] = {}
        self.import_lines: dict[tuple[str, str], int] = {}
        self.class_bases: dict[str, list[str]] = {}
        self.file_paths: set[str] = set(payloads)
        self.file_language: dict[str, str] = {
            path: pf.language for path, pf in payloads.items()
        }
        self.py_module_to_files: dict[str, list[str]] = {}
        self.go_module: str | None = None
        self.go_package_files: dict[str, list[str]] = {}
        self.go_const_types: dict[tuple[str, str], str] = {}
        self.go_external_aliases: set[str] = set()
        self.go_implementations: dict[str, list[str]] = {}
        self.stats = {
            "raw_calls": 0,
            "resolved_calls": 0,
            "unresolved_calls": 0,
            "external_calls": 0,
            "builtin_calls": 0,
            "ignored_calls": 0,
            "resolved_imports": 0,
            "unresolved_imports": 0,
            "resolved_inherits": 0,
            "unresolved_inherits": 0,
            "tests_edges": 0,
            "depends_on_edges": 0,
        }

    # -- public -----------------------------------------------------------
    def run(self) -> ResolutionResult:
        self._collect_nodes()
        self._collect_structural_edges()
        self._apply_statuses()
        self._build_indices()
        self._build_python_module_map()
        self._read_go_module()
        self._build_go_package_map()
        self._resolve_imports()
        self._resolve_type_edges()
        self._resolve_go_implementations()
        self._resolve_calls()
        self._add_dependency_edges()
        self._add_test_edges()
        self._resolve_supersedes()
        self._finalize()
        return ResolutionResult(
            nodes=list(self.nodes.values()),
            edges=self.edges,
            warnings=self.warnings,
            stats=self.stats,
        )

    # -- setup ------------------------------------------------------------
    def _collect_nodes(self) -> None:
        for pf in self.payloads.values():
            for parsed_node in pf.nodes:
                # Resolution applies rules, statuses and supersession metadata.
                # Copy so the cache payload written by the store stays exactly
                # what the parser emitted and a later rules edit starts clean.
                node = Node.from_dict(parsed_node.to_dict())
                existing = self.nodes.get(node.id)
                if existing is None:
                    self.nodes[node.id] = node
                else:
                    # Keep the richer body if a duplicate slipped through.
                    if len(node.body) > len(existing.body):
                        self.nodes[node.id] = node

    def _collect_structural_edges(self) -> None:
        """Carry parser-owned structural edges (CONTAINS) into the graph."""

        for pf in self.payloads.values():
            for edge in pf.edges:
                if edge.kind is not EdgeKind.CONTAINS or not edge.target_id:
                    continue
                if edge.source_id not in self.nodes or edge.target_id not in self.nodes:
                    continue
                self.edges.append(Edge.from_dict(edge.to_dict()))

    def _apply_statuses(self) -> None:
        for node in self.nodes.values():
            if node.superseded_by:
                node.metadata["superseded_by_ref"] = node.superseded_by
                node.superseded_by = None
            rule = self.rules.status_for(node)
            if rule is not None:
                node.status = rule.status
                if rule.reason:
                    node.metadata["rule_reason"] = rule.reason
                if rule.superseded_by:
                    node.metadata["superseded_by_ref"] = rule.superseded_by
                    node.superseded_by = None

    def _build_indices(self) -> None:
        for node in self.nodes.values():
            self.by_file.setdefault(node.file_path, []).append(node)
            self.by_name.setdefault(node.name, []).append(node)
            if node.qualname:
                self.by_qualname.setdefault(node.qualname, []).append(node)
                self.by_file_qualname.setdefault(
                    (node.file_path, node.qualname), []
                ).append(node)
            self.by_file_name.setdefault((node.file_path, node.name), []).append(node)
        for values in self.by_file.values():
            values.sort(key=lambda n: (n.start_line, n.id))

    def _build_python_module_map(self) -> None:
        for path, language in self.file_language.items():
            if language != "python":
                continue
            stem = path[:-3] if path.endswith((".py", ".pyi")) else path
            parts = stem.split("/")
            if parts and parts[-1] == "__init__":
                parts = parts[:-1]
            variants: set[str] = set()
            if parts:
                variants.add(".".join(parts))
                if parts[0] in {"src", "lib"} and len(parts) > 1:
                    variants.add(".".join(parts[1:]))
            else:
                variants.add("")
            for variant in variants:
                self.py_module_to_files.setdefault(variant, []).append(path)

    def _read_go_module(self) -> None:
        for candidate in (self.root / "go.mod",):
            if not candidate.is_file():
                continue
            try:
                for line in candidate.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line.startswith("module "):
                        self.go_module = line.split(None, 1)[1].strip()
                        break
            except OSError:
                pass

    def _build_go_package_map(self) -> None:
        for path, payload in self.payloads.items():
            if payload.language != "go":
                continue
            directory = posixpath.dirname(path) or "."
            self.go_package_files.setdefault(directory, []).append(path)
            file_node = self.nodes.get(path)
            if file_node is None:
                continue
            const_types = file_node.metadata.get("const_types")
            if isinstance(const_types, dict):
                for name, type_ref in const_types.items():
                    self.go_const_types[(directory, str(name))] = str(type_ref)

    def _go_import_alias(self, metadata: dict, module: str) -> str:
        for item in metadata.get("names") or []:
            if isinstance(item, dict) and item.get("alias"):
                return str(item["alias"])
        return module.rsplit("/", 1)[-1]

    # -- imports ----------------------------------------------------------
    def _resolve_imports(self) -> None:
        raw_imports = [
            edge
            for pf in self.payloads.values()
            for edge in pf.edges
            if edge.kind is EdgeKind.IMPORTS
        ]
        for edge in raw_imports:
            source = self.nodes.get(edge.source_id)
            if source is None:
                continue
            source_path = source.file_path
            language = self.file_language.get(source_path, "")
            metadata = dict(edge.metadata)
            if language == "python":
                targets, submodule_targets = self._resolve_python_import(
                    source_path,
                    str(metadata.get("module") or ""),
                    int(metadata.get("level") or 0),
                    metadata.get("names") or [],
                )
            elif language in {"typescript", "javascript"}:
                targets, submodule_targets = self._resolve_ts_import(
                    source_path, str(metadata.get("module") or "")
                )
            elif language == "go":
                targets, submodule_targets = self._resolve_go_import(
                    str(metadata.get("module") or "")
                )
            else:
                targets, submodule_targets = [], {}

            targets = [t for t in dict.fromkeys(targets) if t in self.file_paths]
            if not targets:
                if language == "go":
                    alias = self._go_import_alias(metadata, str(metadata.get("module") or ""))
                    if alias and alias not in {"_", "."}:
                        self.go_external_aliases.add(alias)
                self.stats["unresolved_imports"] += 1
                continue
            self.stats["resolved_imports"] += 1
            for target_path in targets:
                if target_path == source_path:
                    continue
                line = metadata.get("line")
                if line is not None:
                    try:
                        self.import_lines.setdefault(
                            (source_path, target_path), int(line)
                        )
                    except (TypeError, ValueError):
                        pass
                self._add_edge(
                    source.id,
                    EdgeKind.IMPORTS,
                    target_path,
                    metadata={**metadata, "resolved": True, "confidence": 0.95},
                )
            context = self.contexts.setdefault(source_path, ImportContext())
            if language == "python":
                self._python_bindings(context, metadata, targets, submodule_targets)
            elif language in {"typescript", "javascript"}:
                self._ts_bindings(context, metadata, targets, submodule_targets)
            elif language == "go":
                self._go_bindings(context, metadata, targets, submodule_targets, source_path)

    def _resolve_python_import(
        self, source_path: str, module: str, level: int, names: list
    ) -> tuple[list[str], dict[str, str]]:
        source_dir = posixpath.dirname(source_path)
        if level:
            base = source_dir
            for _ in range(level - 1):
                base = posixpath.dirname(base)
        else:
            base = ""
        module_targets: list[str] = []
        if module:
            rel = module.replace(".", "/")
            target_dir = posixpath.normpath(posixpath.join(base, rel)) if base else rel
            candidates = [f"{target_dir}.py", f"{target_dir}/__init__.py"]
            if not level:
                candidates.extend(
                    [
                        f"src/{rel}.py",
                        f"src/{rel}/__init__.py",
                        f"lib/{rel}.py",
                        f"lib/{rel}/__init__.py",
                    ]
                )
                mapped = self.py_module_to_files.get(module, [])
                candidates.extend(mapped)
            module_targets.extend([c for c in candidates if c in self.file_paths])
            if not module_targets and not level:
                module_targets.extend(self._python_suffix_matches(module))
        else:
            package_init = posixpath.join(base, "__init__.py") if base else "__init__.py"
            if package_init in self.file_paths:
                module_targets.append(package_init)

        submodule_targets: dict[str, str] = {}
        package_dir = base
        if module:
            package_dir = (
                posixpath.normpath(posixpath.join(base, module.replace(".", "/")))
                if base
                else module.replace(".", "/")
            )
            # If the import names a package, direct children are modules too.
            if not any(t.endswith("__init__.py") for t in module_targets):
                package_dir = posixpath.dirname(package_dir)
        for item in names:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if not name or name == "*":
                continue
            candidates = []
            if module:
                # ``from pkg import submodule``
                if any(t.endswith("__init__.py") for t in module_targets) or not module_targets:
                    candidates.extend(
                        [
                            f"{package_dir}/{name}.py",
                            f"{package_dir}/{name}/__init__.py",
                        ]
                    )
                if not level:
                    mapped = self.py_module_to_files.get(f"{module}.{name}", [])
                    candidates.extend(mapped)
            else:
                candidates.extend(
                    [
                        f"{package_dir}/{name}.py" if package_dir else f"{name}.py",
                        f"{package_dir}/{name}/__init__.py"
                        if package_dir
                        else f"{name}/__init__.py",
                    ]
                )
            for candidate in candidates:
                if candidate in self.file_paths:
                    submodule_targets[name] = candidate
                    if candidate not in module_targets:
                        module_targets.append(candidate)
                    break
        # A name may itself be a package module even if the parent file is absent.
        return list(dict.fromkeys(module_targets)), submodule_targets

    def _python_suffix_matches(self, module: str) -> list[str]:
        suffix = "/" + module.replace(".", "/")
        matches = [
            path
            for path in self.file_paths
            if path.endswith(suffix + ".py") or path.endswith(suffix + "/__init__.py")
        ]
        if len(matches) == 1:
            return matches
        # Prefer the shallowest unambiguous match.
        if matches:
            minimum = min(match.count("/") for match in matches)
            shallow = [m for m in matches if m.count("/") == minimum]
            if len(shallow) == 1:
                return shallow
        return []

    def _python_bindings(
        self,
        context: ImportContext,
        metadata: dict,
        targets: list[str],
        submodule_targets: dict[str, str],
    ) -> None:
        for item in metadata.get("names") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            alias = item.get("alias")
            kind = str(item.get("kind") or "symbol")
            if not name:
                continue
            if kind == "wildcard" or name == "*":
                context.add(ImportBinding("*", targets, None, "wildcard"))
                continue
            if kind == "module":
                local = str(alias or name.split(".")[0])
                context.add(ImportBinding(local, targets, None, "module"))
                if alias is None and "." in name:
                    # ``import a.b`` binds the prefix ``a`` but calls may use
                    # the fully-qualified path.  Bind the full path too.
                    context.add(ImportBinding(name, targets, None, "module"))
            else:
                local = str(alias or name)
                submodule = submodule_targets.get(name)
                if submodule is not None:
                    context.add(ImportBinding(local, [submodule, *targets], None, "module"))
                else:
                    context.add(ImportBinding(local, targets, name, "symbol"))

    def _resolve_ts_import(
        self, source_path: str, module: str
    ) -> tuple[list[str], dict[str, str]]:
        module = module.split("?", 1)[0].split("#", 1)[0].strip()
        if not module:
            return [], {}
        source_dir = posixpath.dirname(source_path)
        bases: list[str] = []
        if module.startswith("."):
            bases.append(posixpath.normpath(posixpath.join(source_dir, module)))
        elif module.startswith("/"):
            bases.append(module.lstrip("/"))
        elif module.startswith("@/"):
            rest = module[2:]
            bases.extend([rest, f"src/{rest}"])
        elif module.startswith("~/"):
            rest = module[2:]
            bases.extend([rest, f"src/{rest}"])
        else:
            # Workspace-relative imports occasionally look like package paths.
            bases.extend([module, f"src/{module}"])
        extensions = [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"]
        candidates: list[str] = []
        for base in bases:
            candidates.append(base)
            root, ext = posixpath.splitext(base)
            if ext in {".js", ".jsx", ".mjs", ".cjs"}:
                candidates.append(root + ".ts")
                candidates.append(root + ".tsx")
            for suffix in extensions:
                candidates.append(base + suffix)
                candidates.append(f"{base}/index{suffix}")
        targets = list(dict.fromkeys(c for c in candidates if c in self.file_paths))
        return targets, {}

    def _resolve_go_import(self, module: str) -> tuple[list[str], dict[str, str]]:
        if not module:
            return [], {}
        directory: str | None = None
        if self.go_module and (
            module == self.go_module or module.startswith(self.go_module + "/")
        ):
            directory = module[len(self.go_module) :].strip("/") or "."
        if directory is None:
            best: str | None = None
            for path in self.file_paths:
                if not path.endswith(".go"):
                    continue
                parent = posixpath.dirname(path) or "."
                if module == parent or module.endswith("/" + parent):
                    if best is None or parent.count("/") < best.count("/"):
                        best = parent
            directory = best
        if directory is None:
            return [], {}
        targets = [
            path
            for path in self.file_paths
            if path.endswith(".go")
            and not path.endswith("_test.go")
            and (posixpath.dirname(path) or ".") == directory
        ]
        return targets, {}

    def _ts_bindings(
        self,
        context: ImportContext,
        metadata: dict,
        targets: list[str],
        submodule_targets: dict[str, str],
    ) -> None:
        for item in metadata.get("names") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            alias = item.get("alias")
            kind = str(item.get("kind") or "named")
            local = str(alias or name)
            if kind == "namespace" or name == "*":
                context.add(ImportBinding(str(alias or "*"), targets, None, "namespace"))
            elif kind == "default" or name == "default":
                context.add(ImportBinding(local, targets, "default", "default"))
            else:
                context.add(ImportBinding(local, targets, name, "named"))

    def _go_bindings(
        self,
        context: ImportContext,
        metadata: dict,
        targets: list[str],
        submodule_targets: dict[str, str],
        source_path: str,
    ) -> None:
        module = str(metadata.get("module") or "")
        alias = None
        for item in metadata.get("names") or []:
            if isinstance(item, dict) and item.get("alias"):
                alias = str(item["alias"])
                break
        if alias == "_":
            return
        if alias == ".":
            context.add(ImportBinding("*", targets, None, "wildcard"))
            return
        local = alias
        if not local:
            for target in targets:
                file_node = self.nodes.get(target)
                package = file_node.metadata.get("package") if file_node else None
                if package:
                    local = str(package)
                    break
        if not local:
            local = module.rsplit("/", 1)[-1]
        context.add(ImportBinding(local, targets, None, "go_package"))

    # -- Go receiver / field type inference ------------------------------
    def _normalize_go_type(self, value: str) -> str:
        text = re.sub(r"\s+", "", value or "")
        text = text.strip("*&")
        while text.startswith("[]"):
            text = text[2:]
        text = re.sub(r"^\[[^\]]*\]", "", text)
        if text.startswith("..."):
            text = text[3:]
        if text.startswith("map["):
            depth = 0
            for index, char in enumerate(text):
                if char == "[":
                    depth += 1
                elif char == "]":
                    depth -= 1
                    if depth == 0:
                        text = text[index + 1 :]
                        break
            text = text.strip("*&")
        text = re.sub(r"\[[^\]]*\]$", "", text)
        text = text.strip("*&")
        if text.startswith(("chan", "func", "struct", "interface")):
            return ""
        if not re.match(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$", text):
            return ""
        return text

    def _resolve_go_type(self, source: Node, type_ref: str) -> Node | None:
        ref = self._normalize_go_type(type_ref)
        if not ref:
            return None
        parts = ref.split(".")
        name = parts[-1]
        if len(parts) > 1:
            qualifier = ".".join(parts[:-1])
            context = self.contexts.get(source.file_path)
            if context is not None:
                for binding in context.bindings.get(qualifier, []):
                    found = self._find_in_targets(
                        binding.targets, name, TYPE_KINDS, source
                    )
                    if found is not None:
                        return found
            if qualifier != source.metadata.get("package"):
                return None
        names = {name}
        if name:
            names.add(name[0].lower() + name[1:])
            names.add(name[0].upper() + name[1:])
        directory = posixpath.dirname(source.file_path) or "."
        for path in self.go_package_files.get(directory, []):
            for node in self.by_file.get(path, []):
                if node.kind in TYPE_KINDS and node.name in names:
                    return node
        candidates = [
            n
            for candidate_name in names
            for n in self.by_name.get(candidate_name, [])
            if n.kind in TYPE_KINDS
        ]
        if len(candidates) == 1:
            return candidates[0]
        return None

    def _go_root_type(self, source: Node, name: str) -> str | None:
        metadata = source.metadata
        if metadata.get("receiver_var") == name and metadata.get("receiver"):
            return str(metadata["receiver"])
        for key in ("param_types", "local_types"):
            mapping = metadata.get(key)
            if isinstance(mapping, dict) and mapping.get(name):
                return str(mapping[name])
        directory = posixpath.dirname(source.file_path) or "."
        const_type = self.go_const_types.get((directory, name))
        if const_type:
            return const_type
        return None

    def _resolve_go_chain(
        self, source: Node, ref: str, allowed: set[NodeKind]
    ) -> Resolved | None:
        segments = ref.split(".")
        if len(segments) < 2:
            return None
        root_type = self._go_root_type(source, segments[0])
        if root_type:
            current = self._resolve_go_type(source, root_type)
            index = 1
        else:
            # Package-qualified type method, e.g. ``Service.Run``.
            current = self._resolve_go_type(source, ".".join(segments[:2]))
            index = 2
        if current is None:
            return None
        for segment in segments[index:-1]:
            fields = current.metadata.get("fields")
            field_type = fields.get(segment) if isinstance(fields, dict) else None
            if not field_type:
                return None
            current = self._resolve_go_type(source, str(field_type))
            if current is None:
                return None
        found = self._find_method(current, segments[-1], allowed)
        if found is None:
            return None
        confidence = 0.9 if root_type else 0.85
        strategy = "go-receiver" if root_type else "go-package-type-method"
        return Resolved(found, confidence, strategy)

    def _is_external_go_ref(self, source: Node, ref: str) -> bool:
        first = ref.split(".", 1)[0]
        if first in self.go_external_aliases:
            return True
        type_ref = self._go_root_type(source, first)
        if not type_ref:
            return False
        normalized = self._normalize_go_type(type_ref)
        if not normalized:
            return False
        if "." in normalized:
            qualifier = normalized.rsplit(".", 1)[0]
            if qualifier in self.go_external_aliases:
                return True
            context = self.contexts.get(source.file_path)
            if context is None or qualifier not in context.bindings:
                return qualifier != source.metadata.get("package")
            return False
        return self._resolve_go_type(source, normalized) is None

    def _enclosing_interface(self, method: Node) -> Node | None:
        if "." not in method.qualname:
            return None
        parent = method.qualname.rsplit(".", 1)[0]
        for candidate in self.by_file_qualname.get((method.file_path, parent), []):
            if candidate.kind is NodeKind.INTERFACE:
                return candidate
        return None

    def _resolve_go_implementations(self) -> None:
        methods_by_receiver: dict[tuple[str, str], set[str]] = {}
        for node in self.nodes.values():
            if node.kind is not NodeKind.METHOD:
                continue
            receiver = node.metadata.get("receiver")
            if not receiver:
                continue
            directory = posixpath.dirname(node.file_path) or "."
            methods_by_receiver.setdefault(
                (directory, str(receiver)), set()
            ).add(node.name)

        interfaces = [
            node
            for node in self.nodes.values()
            if node.kind is NodeKind.INTERFACE
            and node.metadata.get("language") == "go"
        ]
        structs = [
            node
            for node in self.nodes.values()
            if node.kind is NodeKind.CLASS
            and node.metadata.get("go_kind") == "struct"
        ]
        for interface in interfaces:
            interface_methods = {
                node.name
                for node in self.by_file.get(interface.file_path, [])
                if node.kind is NodeKind.METHOD
                and node.qualname.startswith(interface.qualname + ".")
            }
            if not interface_methods:
                continue
            for struct in structs:
                directory = posixpath.dirname(struct.file_path) or "."
                struct_methods = methods_by_receiver.get(
                    (directory, struct.name), set()
                )
                if not struct_methods or not interface_methods <= struct_methods:
                    continue
                self._add_edge(
                    struct.id,
                    EdgeKind.IMPLEMENTS,
                    interface.id,
                    metadata={
                        "strategy": "go-structural",
                        "confidence": 0.8,
                    },
                )
                self.go_implementations.setdefault(interface.id, []).append(struct.id)

    def _go_interface_dispatch_targets(
        self, interface: Node, member: str, source: Node
    ) -> list[Node]:
        targets: list[Node] = []
        for implementation_id in self.go_implementations.get(interface.id, []):
            implementation = self.nodes.get(implementation_id)
            if implementation is None:
                continue
            found = self._find_method(implementation, member, CALLABLE_KINDS)
            if found is None:
                continue
            # Production code cannot call a test-only implementation.  Test
            # code may dispatch to both production and test implementations.
            if found.is_test and not source.is_test:
                continue
            targets.append(found)
        return targets

    # -- inheritance ------------------------------------------------------
    def _resolve_type_edges(self) -> None:
        for pf in self.payloads.values():
            for edge in pf.edges:
                if edge.kind not in (EdgeKind.INHERITS, EdgeKind.IMPLEMENTS):
                    continue
                source = self.nodes.get(edge.source_id)
                if source is None or not edge.target_ref:
                    continue
                allowed = TYPE_KINDS
                resolved = self._resolve_ref(source, edge.target_ref, allowed=allowed)
                if resolved is None:
                    self.stats["unresolved_inherits"] += 1
                    continue
                self.stats["resolved_inherits"] += 1
                self._add_edge(
                    source.id,
                    edge.kind,
                    resolved.node.id,
                    metadata={
                        **edge.metadata,
                        "confidence": resolved.confidence,
                        "strategy": resolved.strategy,
                    },
                )
                if edge.kind is EdgeKind.INHERITS:
                    self.class_bases.setdefault(source.id, []).append(resolved.node.id)

    # -- calls ------------------------------------------------------------
    def _resolve_calls(self) -> None:
        for pf in self.payloads.values():
            for edge in pf.edges:
                if edge.kind is not EdgeKind.CALLS or not edge.target_ref:
                    continue
                self.stats["raw_calls"] += 1
                source = self.nodes.get(edge.source_id)
                if source is None:
                    continue
                ref = normalize_ref(edge.target_ref)
                if not ref:
                    self.stats["ignored_calls"] += 1
                    continue
                resolved = self._resolve_ref(
                    source, edge.target_ref, allowed=CALLABLE_KINDS
                )
                if resolved is None:
                    if edge.metadata.get("callback"):
                        # Speculative method-value references are only useful
                        # when they resolve; field/constant selectors are not.
                        self.stats["ignored_calls"] += 1
                    elif ref in GO_BUILTIN_CALLS or ref.split(".", 1)[0] in GO_BUILTIN_CALLS:
                        self.stats["builtin_calls"] += 1
                    elif (
                        source.metadata.get("language") == "go"
                        and self._is_external_go_ref(source, ref)
                    ):
                        self.stats["external_calls"] += 1
                    else:
                        self.stats["unresolved_calls"] += 1
                    continue
                if resolved.node.id == source.id and normalize_ref(
                    edge.target_ref
                ) not in {source.name, source.qualname.rsplit(".", 1)[-1]}:
                    self.stats["unresolved_calls"] += 1
                    continue
                self.stats["resolved_calls"] += 1
                metadata = {
                    **edge.metadata,
                    "confidence": resolved.confidence,
                    "strategy": resolved.strategy,
                }
                self._add_edge(
                    source.id,
                    EdgeKind.CALLS,
                    resolved.node.id,
                    metadata=metadata,
                )
                # Go interfaces are satisfied structurally.  A call through an
                # interface should also mark the concrete implementations.
                if resolved.node.kind is NodeKind.METHOD:
                    interface = self._enclosing_interface(resolved.node)
                    if interface is not None:
                        for target in self._go_interface_dispatch_targets(
                            interface, resolved.node.name, source
                        ):
                            if target.id == resolved.node.id or target.id == source.id:
                                continue
                            self._add_edge(
                                source.id,
                                EdgeKind.CALLS,
                                target.id,
                                metadata={
                                    **edge.metadata,
                                    "confidence": 0.72,
                                    "strategy": "go-interface-dispatch",
                                },
                            )

    def _resolve_ref(
        self,
        source: Node,
        raw_ref: str,
        *,
        allowed: set[NodeKind],
        depth_budget: int = 4,
    ) -> Resolved | None:
        ref = normalize_ref(raw_ref)
        if not ref:
            return None
        first = ref.split(".", 1)[0]
        context = self.contexts.get(source.file_path)

        if first in {"self", "this", "cls", "super"} and "." in ref:
            member = ref.split(".", 1)[1]
            cls = self._enclosing_class(source)
            if cls is None:
                return None
            if first == "super":
                found = self._find_in_bases(cls, member, allowed, depth_budget)
            else:
                found = self._find_method(cls, member, allowed)
                if found is None:
                    # ``self.helper`` may be inherited from a resolvable base.
                    found = self._find_in_bases(cls, member, allowed, depth_budget)
            if found is not None:
                return Resolved(found, 0.92, f"{first}.method")
            # Do not fall back to arbitrary same-named methods here: a dynamic
            # receiver (``self.x``) is not evidence that an unrelated global
            # method is the callee.
            return None

        if context is not None:
            # Longest binding prefix wins (handles a.b.fn and namespace.Class.m).
            for local in sorted(context.bindings, key=len, reverse=True):
                if ref == local or ref.startswith(local + "."):
                    rest = ref[len(local) :].lstrip(".")
                    for binding in context.bindings[local]:
                        found = self._resolve_through_binding(
                            source, binding, rest, allowed
                        )
                        if found is not None:
                            return found
            for binding in context.wildcards:
                found = self._find_in_targets(
                    binding.targets, ref.split(".")[-1], allowed, source
                )
                if found is not None:
                    return Resolved(found, 0.62, "wildcard-import")

        if "." in ref:
            obj, member = ref.rsplit(".", 1)
            # A class in the same file: ``Service.create``.
            same_file_class = self._find_class_like(source.file_path, obj)
            if same_file_class is not None:
                found = self._find_method(same_file_class, member, allowed)
                if found is not None:
                    return Resolved(found, 0.95, "same-file-class-method")
            # A direct qualname reference (nested function / module-qualified).
            for candidate in self.by_file.get(source.file_path, []):
                if candidate.qualname == ref and candidate.kind in allowed:
                    return Resolved(candidate, 0.95, "same-file-qualname")
            # Go receiver variables and struct fields (``h.svc.Create``).
            if source.metadata.get("language") == "go":
                found = self._resolve_go_chain(source, ref, allowed)
                if found is not None:
                    return found
            # Language builtins win only when no local/imported symbol matched.
            if first in BUILTIN_CALLS or ref in BUILTIN_CALLS:
                return None
            # Unknown receiver (``path.exists``, ``obj.save``): resolving to an
            # arbitrary unique method name creates phantom dependencies, so
            # leave the call unresolved instead.
            return None

        # Simple name: same file first.
        same_file = [
            n
            for n in self.by_file_name.get((source.file_path, ref), [])
            if n.kind in allowed
        ]
        if same_file:
            picked = self._pick(same_file, source)
            if picked is not None:
                return Resolved(picked, 0.96, "same-file")
        # Imported symbol.
        if context is not None:
            for binding in context.bindings.get(ref, []):
                found = self._resolve_through_binding(source, binding, "", allowed)
                if found is not None:
                    return found
            for binding in context.wildcards:
                found = self._find_in_targets(binding.targets, ref, allowed, source)
                if found is not None:
                    return Resolved(found, 0.62, "wildcard-import")
        # Language builtins win only when no local/imported symbol matched.
        if first in BUILTIN_CALLS or ref in BUILTIN_CALLS:
            return None
        # Globally unique fallback.
        unique = self._unique_by_name(ref, allowed, source=source)
        if unique is not None:
            return Resolved(unique, 0.55, "global-unique")
        return None

    def _resolve_through_binding(
        self,
        source: Node,
        binding: ImportBinding,
        rest: str,
        allowed: set[NodeKind],
    ) -> Resolved | None:
        if not rest:
            if binding.imported_name == "default":
                found = self._resolve_default_export(
                    source, binding.targets, allowed, local_name=binding.local
                )
                if found is not None:
                    return Resolved(found, 0.82, "default-import")
            if binding.imported_name and binding.imported_name != "default":
                found = self._find_in_targets(
                    binding.targets, binding.imported_name, allowed, source
                )
                if found is not None:
                    return Resolved(found, 0.9, "imported-symbol")
            return None
        parts = rest.split(".")
        leaf = parts[-1]
        # Imported class + method: Service.create.
        if binding.imported_name == "default":
            imported = self._resolve_default_export(
                source, binding.targets, TYPE_KINDS | CALLABLE_KINDS, local_name=binding.local
            )
            if imported is not None and imported.kind in TYPE_KINDS:
                found = self._find_method(imported, leaf, allowed)
                if found is not None:
                    return Resolved(found, 0.86, "default-import-class-method")
        if binding.imported_name and binding.imported_name != "default":
            imported = self._find_in_targets(
                binding.targets, binding.imported_name, TYPE_KINDS | CALLABLE_KINDS, source
            )
            if imported is not None and imported.kind in TYPE_KINDS:
                found = self._find_method(imported, leaf, allowed)
                if found is not None:
                    return Resolved(found, 0.88, "imported-class-method")
        # Module/namespace member or fully-qualified path.
        for target in binding.targets:
            for candidate in self.by_file.get(target, []):
                if candidate.kind not in allowed:
                    continue
                if candidate.qualname == rest or candidate.qualname.endswith("." + rest):
                    return Resolved(candidate, 0.86, "imported-qualname")
        found = self._find_in_targets(binding.targets, leaf, allowed, source)
        if found is not None:
            return Resolved(found, 0.82, "imported-member")
        return None

    def _resolve_default_export(
        self,
        source: Node,
        targets: list[str],
        allowed: set[NodeKind],
        *,
        local_name: str | None = None,
    ) -> Node | None:
        for target in targets:
            candidates = [
                n
                for n in self.by_file.get(target, [])
                if n.kind in allowed and n.metadata.get("is_exported")
            ]
            # TypeScript's synthetic defaults frequently refer to a same-named
            # exported symbol.  Prefer that over an arbitrary export.
            preferred = local_name if local_name not in {None, "default"} else source.name
            by_local = [n for n in candidates if n.name == preferred]
            if len(by_local) == 1:
                return by_local[0]
            defaults = [n for n in candidates if n.metadata.get("is_default")]
            if len(defaults) == 1:
                return defaults[0]
            typed = [
                n
                for n in candidates
                if n.kind in {NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.FUNCTION}
            ]
            if len(typed) == 1:
                return typed[0]
        return None

    def _find_in_targets(
        self,
        targets: Iterable[str],
        name: str,
        allowed: set[NodeKind],
        source: Node,
        _seen: set[tuple[str, str]] | None = None,
    ) -> Node | None:
        if not name:
            return None
        seen = _seen if _seen is not None else set()
        candidates: list[Node] = []
        reexports: list[Node] = []
        for target in dict.fromkeys(targets):
            key = (target, name)
            if key in seen:
                continue
            seen.add(key)
            for candidate in self.by_file.get(target, []):
                if candidate.kind not in allowed:
                    continue
                if candidate.name == name or candidate.qualname == name:
                    candidates.append(candidate)
            if candidates:
                continue
            # Follow package re-exports such as
            # ``from .impl import Service`` in ``pkg/__init__.py``.
            context = self.contexts.get(target)
            if context is None:
                continue
            for binding in context.bindings.get(name, []):
                if binding.imported_name and binding.imported_name != "default":
                    found = self._find_in_targets(
                        binding.targets,
                        binding.imported_name,
                        allowed,
                        source,
                        seen,
                    )
                    if found is not None:
                        reexports.append(found)
            for binding in context.wildcards:
                found = self._find_in_targets(
                    binding.targets, name, allowed, source, seen
                )
                if found is not None:
                    reexports.append(found)
        if not candidates:
            candidates = reexports
        if not candidates:
            return None
        return self._pick(candidates, source)

    def _find_method(self, cls: Node, member: str, allowed: set[NodeKind]) -> Node | None:
        candidates = [
            n
            for n in self.by_file.get(cls.file_path, [])
            if n.kind in allowed
            and (n.qualname == f"{cls.qualname}.{member}" or n.name == member)
            and n.id != cls.id
        ]
        if candidates:
            direct = [n for n in candidates if n.qualname == f"{cls.qualname}.{member}"]
            return (direct or candidates)[0]
        # Methods may live in another file of the same package (Go/TS modules).
        for candidate in self.by_name.get(member, []):
            if candidate.kind not in allowed:
                continue
            if candidate.qualname.endswith(f".{cls.name}.{member}"):
                return candidate
        return None

    def _find_in_bases(
        self, cls: Node, member: str, allowed: set[NodeKind], depth_budget: int
    ) -> Node | None:
        queue = deque([(cls.id, 0)])
        seen = {cls.id}
        while queue:
            class_id, depth = queue.popleft()
            if depth >= depth_budget:
                continue
            for base_id in self.class_bases.get(class_id, []):
                if base_id in seen:
                    continue
                seen.add(base_id)
                base = self.nodes.get(base_id)
                if base is None:
                    continue
                found = self._find_method(base, member, allowed)
                if found is not None:
                    return found
                queue.append((base_id, depth + 1))
        return None

    def _enclosing_class(self, source: Node) -> Node | None:
        if source.kind is NodeKind.CLASS:
            return source
        candidates = [source.qualname]
        if source.metadata.get("parent_qualname"):
            candidates.insert(0, str(source.metadata["parent_qualname"]))
        for qualname in candidates:
            parts = qualname.split(".")
            while parts:
                candidate = self.by_file_qualname.get(
                    (source.file_path, ".".join(parts))
                )
                if candidate:
                    for node in candidate:
                        if node.kind in {NodeKind.CLASS, NodeKind.TEST}:
                            return node
                parts.pop()
        return None

    def _find_class_like(self, file_path: str, name: str) -> Node | None:
        candidates = [
            n
            for n in self.by_file.get(file_path, [])
            if n.kind in TYPE_KINDS and (n.name == name or n.qualname == name)
        ]
        return candidates[0] if candidates else None

    def _unique_by_name(
        self, name: str, allowed: set[NodeKind], source: Node | None = None
    ) -> Node | None:
        candidates = [
            n for n in self.by_name.get(name, []) if n.kind in allowed and n.id != (source.id if source else None)
        ]
        if not candidates:
            return None
        if source is not None and not source.is_test:
            non_test = [n for n in candidates if not n.is_test]
            if non_test:
                candidates = non_test
        if len(candidates) == 1:
            return candidates[0]
        # A single top-level declaration is unambiguous enough.
        top_level = [n for n in candidates if n.qualname == name]
        if len(top_level) == 1:
            return top_level[0]
        return None

    def _pick(self, candidates: list[Node], source: Node) -> Node | None:
        if not candidates:
            return None
        deduped = list({n.id: n for n in candidates}.values())

        def rank(node: Node) -> tuple:
            score = 0
            if node.file_path == source.file_path:
                score += 50
            if node.status is NodeStatus.ACTIVE:
                score += 8
            if node.is_test and not source.is_test:
                score -= 30
            if node.is_test and source.is_test:
                score += 8
            if node.kind in (NodeKind.FUNCTION, NodeKind.CLASS):
                score += 3
            score -= min(len(node.qualname), 60) // 10
            return (
                -score,
                0 if node.kind in (NodeKind.FUNCTION, NodeKind.CLASS) else 1,
                node.file_path,
                node.start_line,
            )

        deduped.sort(key=rank)
        return deduped[0]

    # -- derived edges ----------------------------------------------------
    def _add_dependency_edges(self) -> None:
        depends: dict[tuple[str, str], dict] = {}
        for edge in list(self.edges):
            if edge.target_id is None or edge.kind not in {
                EdgeKind.CALLS,
                EdgeKind.INHERITS,
                EdgeKind.IMPLEMENTS,
            }:
                continue
            if (
                edge.kind is EdgeKind.IMPLEMENTS
                and edge.metadata.get("strategy") == "go-structural"
            ):
                # Go satisfies interfaces structurally without importing them.
                # The implementation does not actually depend on the interface's
                # file, so counting it would create phantom package cycles.
                continue
            source = self.nodes.get(edge.source_id)
            target = self.nodes.get(edge.target_id)
            if source is None or target is None or source.file_path == target.file_path:
                continue
            if not source.is_test and target.is_test:
                continue
            source_file = self.nodes.get(source.file_path)
            target_file = self.nodes.get(target.file_path)
            if source_file is None or target_file is None:
                continue
            key = (source_file.id, target_file.id)
            meta = depends.setdefault(
                key,
                {"via": [], "lines": [], "count": 0, "confidence": 0.0},
            )
            if edge.kind.value not in meta["via"]:
                meta["via"].append(edge.kind.value)
            line = edge.metadata.get("line")
            if line is not None and line not in meta["lines"]:
                meta["lines"].append(line)
            meta["confidence"] = max(
                meta["confidence"], _edge_confidence(edge.metadata)
            )
            meta["count"] += 1
        for (source_id, target_id), meta in depends.items():
            meta["confidence"] = round(meta["confidence"], 2)
            self.stats["depends_on_edges"] += 1
            self._add_edge(source_id, EdgeKind.DEPENDS_ON, target_id, metadata=meta)

    def _add_test_edges(self) -> None:
        call_edges = [e for e in self.edges if e.kind is EdgeKind.CALLS]
        tests: dict[tuple[str, str], dict] = {}
        calls_by_source: dict[str, list[tuple[str, dict]]] = {}

        def call_metadata(edge: Edge) -> dict:
            meta = {
                "derived": True,
                "confidence": round(_edge_confidence(edge.metadata), 2),
            }
            line = edge.metadata.get("line")
            if line is not None:
                meta["line"] = line
            return meta

        for edge in call_edges:
            if edge.target_id is None:
                continue
            meta = call_metadata(edge)
            calls_by_source.setdefault(edge.source_id, []).append(
                (edge.target_id, meta)
            )
            source = self.nodes.get(edge.source_id)
            target = self.nodes.get(edge.target_id)
            if source is None or target is None:
                continue
            if source.is_test and not target.is_test:
                tests[(source.id, target.id)] = meta
        # Test files depend on the production files they import.
        for path, context in self.contexts.items():
            file_node = self.nodes.get(path)
            if file_node is None or not file_node.is_test:
                continue
            def add_import_test(target_path: str) -> None:
                target_file = self.nodes.get(target_path)
                if target_file is None or target_file.is_test:
                    return
                meta: dict = {"derived": True, "confidence": 0.9}
                line = self.import_lines.get((path, target_path))
                if line is not None:
                    meta["line"] = line
                tests.setdefault((file_node.id, target_file.id), meta)

            for bindings in context.bindings.values():
                for binding in bindings:
                    for target_path in binding.targets:
                        add_import_test(target_path)
            for binding in context.wildcards:
                for target_path in binding.targets:
                    add_import_test(target_path)
        # Propagate through test helpers (A calls helper B, B TESTS prod).
        for _ in range(4):
            added = False
            for source_id, targets in calls_by_source.items():
                source = self.nodes.get(source_id)
                if source is None or not source.is_test:
                    continue
                for target_id, call_meta in targets:
                    for (test_source, prod_target), prod_meta in list(tests.items()):
                        if test_source != target_id:
                            continue
                        key = (source_id, prod_target)
                        if key in tests:
                            continue
                        confidence = min(
                            _edge_confidence(prod_meta),
                            _edge_confidence(call_meta),
                        )
                        meta = {
                            "derived": True,
                            "confidence": round(confidence, 2),
                        }
                        line = call_meta.get("line")
                        if line is not None:
                            meta["line"] = line
                        tests[key] = meta
                        added = True
            if not added:
                break
        for (source_id, target_id), meta in sorted(tests.items()):
            if source_id == target_id:
                continue
            self.stats["tests_edges"] += 1
            self._add_edge(source_id, EdgeKind.TESTS, target_id, metadata=meta)

    # -- supersedes -------------------------------------------------------
    def _resolve_supersedes(self) -> None:
        # Parser/status-rule replacements.
        for node in list(self.nodes.values()):
            raw = node.metadata.get("superseded_by_ref")
            if not raw:
                continue
            replacement = self._lookup_ref(str(raw))
            if replacement is None or replacement.id == node.id:
                continue
            node.superseded_by = replacement.id
            if node.status is NodeStatus.ACTIVE:
                node.status = NodeStatus.DEPRECATED
            self._add_edge(
                replacement.id,
                EdgeKind.SUPERSEDES,
                node.id,
                metadata={"source": "docstring-or-rules", "confidence": 1.0},
            )

        for old_pattern, new_pattern in self.rules.supersedes.items():
            old_nodes = [
                node
                for node in self.nodes.values()
                if self.rules.matches(old_pattern, node)
            ]
            if not old_nodes:
                direct = self._lookup_ref(old_pattern)
                if direct is not None:
                    old_nodes = [direct]
            replacement = self._lookup_ref(new_pattern)
            if replacement is None:
                continue
            for old in old_nodes:
                if old.id == replacement.id:
                    continue
                old.status = NodeStatus.SUPERSEDED
                old.superseded_by = replacement.id
                self._add_edge(
                    replacement.id,
                    EdgeKind.SUPERSEDES,
                    old.id,
                    metadata={"source": "rules.yaml", "confidence": 1.0},
                )

    def _lookup_ref(self, ref: str) -> Node | None:
        value = ref.strip()
        if value in self.nodes:
            return self.nodes[value]
        if "::" in value:
            candidates = [
                node for node in self.nodes.values() if node.id.endswith("::" + value.split("::", 1)[1])
            ]
        else:
            candidates = list(self.by_qualname.get(value, [])) or list(
                self.by_name.get(value, [])
            )
            if not candidates:
                suffix = "." + value
                candidates = [
                    node
                    for node in self.nodes.values()
                    if node.qualname.endswith(suffix)
                ]
        candidates = [c for c in candidates if c.kind is not NodeKind.FILE]
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            candidates.sort(key=lambda n: (n.kind is NodeKind.TEST, len(n.qualname), n.file_path))
            return candidates[0]
        return None

    # -- finalize ---------------------------------------------------------
    def _add_edge(
        self, source_id: str, kind: EdgeKind, target_id: str, metadata: dict | None = None
    ) -> None:
        if source_id not in self.nodes or target_id not in self.nodes:
            return
        self.edges.append(
            Edge(
                source_id=source_id,
                kind=kind,
                target_id=target_id,
                metadata=dict(metadata or {}),
            )
        )

    def _finalize(self) -> None:
        merged: dict[tuple[str, str, str], Edge] = {}
        for edge in self.edges:
            if edge.target_id is None:
                continue
            key = (edge.source_id, edge.kind.value, edge.target_id)
            existing = merged.get(key)
            if existing is None:
                merged[key] = edge
                continue
            meta = existing.metadata
            meta["count"] = int(meta.get("count", 1)) + 1
            line = edge.metadata.get("line")
            if line is not None:
                lines = meta.setdefault("lines", [])
                if isinstance(lines, list) and line not in lines:
                    lines.append(line)
            if "via" in edge.metadata:
                merged_via = meta.setdefault("via", [])
                if isinstance(merged_via, list):
                    for value in edge.metadata["via"]:
                        if value not in merged_via:
                            merged_via.append(value)
            for k, v in edge.metadata.items():
                if k not in meta and k not in {"line", "count", "lines", "via"}:
                    meta[k] = v
        self.edges = sorted(
            merged.values(),
            key=lambda e: (e.source_id, e.kind.value, e.target_id or ""),
        )
        self.stats["resolved_edges"] = len(self.edges)
