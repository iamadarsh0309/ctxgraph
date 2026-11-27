"""Python tree-sitter adapter."""

from __future__ import annotations

from ctxgraph.models import EdgeKind, NodeKind
from ctxgraph.parser.base import LanguageAdapter
from ctxgraph.parser.common import (
    PY_SCOPE_SKIP,
    FileBuilder,
    compact_text,
    is_test_symbol,
    line_of,
    load_parser,
    python_docstring,
    signature_before,
    simplify_callee,
    text_of,
    walk_scope,
)

try:  # pragma: no cover - import failure is reported by the registry
    import tree_sitter_python
except Exception:  # pragma: no cover
    tree_sitter_python = None


_DEF_TYPES = {"function_definition", "class_definition", "decorated_definition"}
_IMPORT_TYPES = {"import_statement", "import_from_statement"}


def _decorators_for(node, source: bytes) -> tuple[list[str], int | None]:
    """Return decorator texts and the earliest decorator start line."""

    decorators: list[str] = []
    earliest: int | None = None
    parent = node.parent
    if parent is not None and parent.type == "decorated_definition":
        for child in parent.children:
            if child.type == "decorator":
                raw = text_of(source, child).lstrip("@").strip()
                decorators.append(raw)
                start = line_of(child)
                earliest = start if earliest is None else min(earliest, start)
        return decorators, earliest
    # Some grammar variants expose decorators as preceding siblings.
    prev = node.prev_named_sibling
    while prev is not None and prev.type == "decorator":
        decorators.insert(0, text_of(source, prev).lstrip("@").strip())
        earliest = line_of(prev)
        prev = prev.prev_named_sibling
    return decorators, earliest


def _node_span_start_byte(node, source: bytes, earliest_decorator_line: int | None) -> int:
    """Start byte for a definition including its decorators."""

    if earliest_decorator_line is not None:
        parent = node.parent
        if parent is not None and parent.type == "decorated_definition":
            return parent.start_byte
    return node.start_byte


class PythonAdapter(LanguageAdapter):
    language = "python"
    extensions = (".py", ".pyi")

    def parse(self, rel_path: str, source: bytes):
        if tree_sitter_python is None:  # pragma: no cover
            raise RuntimeError("tree-sitter-python is not installed")
        parser = load_parser(tree_sitter_python)
        tree = parser.parse(source)
        root = tree.root_node
        builder = FileBuilder(rel_path, source, self.language)
        module_doc = python_docstring(root, source)
        if module_doc:
            builder.file_node.docstring = module_doc[:4000]
            builder.file_node.metadata["has_docstring"] = True
        self._visit_module(root, builder)
        errors: list[str] = []
        if root.has_error:
            errors.append("tree-sitter recovered from a syntax error")
        return builder.finish(errors)

    # -- module -----------------------------------------------------------
    def _visit_module(self, module, builder: FileBuilder) -> None:
        for child in module.named_children:
            self._visit_statement(child, builder, parent=builder.file_node, class_qualname=None)
        # Calls in module-level expressions (other than definitions/imports)
        for child in module.named_children:
            if child.type in _DEF_TYPES or child.type in _IMPORT_TYPES:
                continue
            self._collect_calls(child, builder, builder.file_node, skip_defs=True)

    def _visit_statement(
        self,
        node,
        builder: FileBuilder,
        *,
        parent,
        class_qualname: str | None,
        prefix: str = "",
    ) -> None:
        if node.type == "decorated_definition":
            definition = node.child_by_field_name("definition")
            if definition is not None:
                self._visit_definition(
                    definition,
                    builder,
                    parent=parent,
                    class_qualname=class_qualname,
                    prefix=prefix,
                    decorated=node,
                )
            return
        if node.type == "function_definition":
            self._visit_function(
                node,
                builder,
                parent=parent,
                class_qualname=class_qualname,
                prefix=prefix,
            )
            return
        if node.type == "class_definition":
            self._visit_class(
                node, builder, parent=parent, class_qualname=class_qualname, prefix=prefix
            )
            return
        if node.type in _IMPORT_TYPES:
            self._visit_import(node, builder)
            return

    def _visit_definition(
        self,
        node,
        builder: FileBuilder,
        *,
        parent,
        class_qualname: str | None,
        prefix: str,
        decorated,
    ) -> None:
        if node.type == "function_definition":
            self._visit_function(
                node,
                builder,
                parent=parent,
                class_qualname=class_qualname,
                prefix=prefix,
                decorated=decorated,
            )
        elif node.type == "class_definition":
            self._visit_class(
                node,
                builder,
                parent=parent,
                class_qualname=class_qualname,
                prefix=prefix,
                decorated=decorated,
            )

    # -- functions --------------------------------------------------------
    def _visit_function(
        self,
        node,
        builder: FileBuilder,
        *,
        parent,
        class_qualname: str | None,
        prefix: str,
        decorated=None,
    ) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        qualname = f"{prefix}{name}" if prefix else name
        body = node.child_by_field_name("body")
        signature = signature_before(builder.source, node, body, strip_brace=False)
        doc = python_docstring(body, builder.source) if body is not None else ""
        decorators, decorator_line = _decorators_for(node, builder.source)
        outer = decorated or node
        leading_line = line_of(outer) if decorated is not None else line_of(node)
        leading = builder.leading_comment(leading_line)
        start_byte = _node_span_start_byte(node, builder.source, decorator_line)
        full_body = builder.source[start_byte : node.end_byte].decode("utf-8", errors="replace")
        kind = NodeKind.TEST if is_test_symbol(name, builder.file_is_test) else (
            NodeKind.METHOD if class_qualname else NodeKind.FUNCTION
        )
        metadata = {
            "is_async": text_of(builder.source, node).lstrip().startswith("async "),
            "is_exported": not name.startswith("_"),
            "parent_qualname": prefix.rstrip(".") or None,
            "decorators": decorators,
        }
        fn = builder.add_node(
            kind=kind,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=line_of(outer) if decorated is not None else line_of(node),
            end_line=int(node.end_point[0]) + 1,
            signature=signature,
            docstring=doc,
            body=full_body,
            metadata=metadata,
        )
        builder.contains(parent, fn)
        builder.add_deprecation(fn, decorators, leading)
        if body is not None:
            self._collect_calls(body, builder, fn, skip_defs=True)
            self._visit_nested_definitions(body, builder, fn, prefix=qualname + ".")

    def _visit_nested_definitions(
        self, body, builder: FileBuilder, parent, *, prefix: str
    ) -> None:
        for child in body.named_children:
            if child.type in _DEF_TYPES:
                self._visit_statement(
                    child,
                    builder,
                    parent=parent,
                    class_qualname=None,
                    prefix=prefix,
                )

    # -- classes ----------------------------------------------------------
    def _visit_class(
        self,
        node,
        builder: FileBuilder,
        *,
        parent,
        class_qualname: str | None,
        prefix: str,
        decorated=None,
    ) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        qualname = f"{prefix}{name}" if prefix else name
        body = node.child_by_field_name("body")
        signature = signature_before(builder.source, node, body, strip_brace=False)
        doc = python_docstring(body, builder.source) if body is not None else ""
        decorators, decorator_line = _decorators_for(node, builder.source)
        outer = decorated or node
        leading_line = line_of(outer) if decorated is not None else line_of(node)
        leading = builder.leading_comment(leading_line)
        start_byte = _node_span_start_byte(node, builder.source, decorator_line)
        full_body = builder.source[start_byte : node.end_byte].decode("utf-8", errors="replace")
        kind = NodeKind.TEST if is_test_symbol(name, builder.file_is_test) else NodeKind.CLASS
        cls = builder.add_node(
            kind=kind,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=line_of(outer) if decorated is not None else line_of(node),
            end_line=int(node.end_point[0]) + 1,
            signature=signature,
            docstring=doc,
            body=full_body,
            metadata={
                "is_exported": not name.startswith("_"),
                "parent_qualname": prefix.rstrip(".") or None,
                "decorators": decorators,
            },
        )
        builder.contains(parent, cls)
        builder.add_deprecation(cls, decorators, leading)

        superclasses = node.child_by_field_name("superclasses")
        if superclasses is not None:
            for child in superclasses.named_children:
                if child.type in {"keyword_argument", "list_splat", "dictionary_splat"}:
                    continue
                ref = simplify_callee(text_of(builder.source, child))
                if ref:
                    ref = ref.split("[", 1)[0]
                    builder.add_edge(
                        cls,
                        EdgeKind.INHERITS,
                        target_ref=ref,
                        line=line_of(child),
                        confidence=0.95,
                    )

        if body is None:
            return
        for child in body.named_children:
            if child.type in _DEF_TYPES:
                self._visit_statement(
                    child,
                    builder,
                    parent=cls,
                    class_qualname=qualname,
                    prefix=qualname + ".",
                )
        # Calls in class-level expressions (rare, but useful for decorators and
        # registries).  Function bodies are handled separately.
        for child in body.named_children:
            if child.type in _DEF_TYPES:
                continue
            self._collect_calls(child, builder, cls, skip_defs=True)

    # -- imports ----------------------------------------------------------
    def _visit_import(self, node, builder: FileBuilder) -> None:
        if node.type == "import_statement":
            for child in node.children:
                if child.type == "aliased_import":
                    module_node = child.child_by_field_name("name")
                    alias_node = child.child_by_field_name("alias")
                    module = text_of(builder.source, module_node) if module_node else ""
                    alias = text_of(builder.source, alias_node) if alias_node else None
                    if module:
                        builder.add_edge(
                            builder.file_node,
                            EdgeKind.IMPORTS,
                            target_ref=module,
                            line=line_of(node),
                            metadata={
                                "module": module,
                                "level": 0,
                                "names": [{"name": module, "alias": alias, "kind": "module"}],
                                "statement": compact_text(text_of(builder.source, node)),
                            },
                        )
                elif child.type == "dotted_name":
                    module = text_of(builder.source, child)
                    builder.add_edge(
                        builder.file_node,
                        EdgeKind.IMPORTS,
                        target_ref=module,
                        line=line_of(node),
                        metadata={
                            "module": module,
                            "level": 0,
                            "names": [{"name": module, "alias": None, "kind": "module"}],
                            "statement": compact_text(text_of(builder.source, node)),
                        },
                    )
            return

        if node.type != "import_from_statement":
            return
        module_node = node.child_by_field_name("module_name")
        module = text_of(builder.source, module_node) if module_node else ""
        level = 0
        if module.startswith("."):
            level = len(module) - len(module.lstrip("."))
            module = module.lstrip(".")
        names: list[dict] = []
        module_span = (
            (module_node.start_byte, module_node.end_byte)
            if module_node is not None
            else None
        )
        for child in node.children:
            if module_span is not None and (
                child.start_byte,
                child.end_byte,
            ) == module_span:
                continue
            if child.type == "aliased_import":
                name_node = child.child_by_field_name("name")
                alias_node = child.child_by_field_name("alias")
                if name_node is not None:
                    imported = text_of(builder.source, name_node)
                    names.append(
                        {
                            "name": imported,
                            "alias": text_of(builder.source, alias_node) if alias_node else None,
                            "kind": "symbol",
                        }
                    )
            elif child.type in {"dotted_name", "identifier"}:
                names.append(
                    {"name": text_of(builder.source, child), "alias": None, "kind": "symbol"}
                )
            elif child.type == "wildcard_import":
                names.append({"name": "*", "alias": None, "kind": "wildcard"})
        builder.add_edge(
            builder.file_node,
            EdgeKind.IMPORTS,
            target_ref=("." * level) + module if (module or level) else ".",
            line=line_of(node),
            metadata={
                "module": module,
                "level": level,
                "names": names,
                "statement": compact_text(text_of(builder.source, node)),
            },
        )

    # -- calls ------------------------------------------------------------
    def _collect_calls(
        self, scope, builder: FileBuilder, source_node, *, skip_defs: bool = True
    ) -> None:
        skip = PY_SCOPE_SKIP if skip_defs else set()
        for node in walk_scope(scope, skip):
            if node.type != "call":
                continue
            fn_node = node.child_by_field_name("function")
            if fn_node is None:
                continue
            ref = simplify_callee(text_of(builder.source, fn_node))
            if not ref:
                continue
            ref = ref.replace("super().", "super.").replace("super()", "super")
            builder.add_edge(
                source_node,
                EdgeKind.CALLS,
                target_ref=ref,
                line=line_of(node),
                confidence=0.9,
                metadata={"raw": compact_text(text_of(builder.source, fn_node), 160)},
            )
