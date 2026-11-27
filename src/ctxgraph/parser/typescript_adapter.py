"""TypeScript / JavaScript tree-sitter adapter."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ctxgraph.models import EdgeKind, NodeKind
from ctxgraph.parser.base import LanguageAdapter
from ctxgraph.parser.common import (
    TS_SCOPE_SKIP,
    FileBuilder,
    compact_text,
    end_line_of,
    is_test_symbol,
    leading_comment,
    line_of,
    load_parser,
    normalize_signature,
    signature_before,
    simplify_callee,
    text_of,
    walk_scope,
)

try:  # pragma: no cover
    import tree_sitter_typescript
except Exception:  # pragma: no cover
    tree_sitter_typescript = None
try:  # pragma: no cover
    import tree_sitter_javascript
except Exception:  # pragma: no cover
    tree_sitter_javascript = None


def _strip_string(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] in "'\"`" and value[-1] == value[0]:
        return value[1:-1]
    return value


def _strip_type_args(value: str) -> str:
    return re.sub(r"<.*>$", "", value).strip()


def _slug(value: str, limit: int = 64) -> str:
    value = re.sub(r"\s+", " ", value).strip()
    value = re.sub(r"[^0-9A-Za-z_$ .:-]+", "", value)
    return value[:limit] or "test"


@dataclass
class _Scope:
    """Minimal node-like wrapper so single nodes can reuse child visitors."""

    named_children: list


def _nested_scope(nodes: list) -> _Scope:
    return _Scope(named_children=list(nodes))


class TypeScriptAdapter(LanguageAdapter):
    language = "typescript"
    extensions = (".ts", ".tsx")

    def _module_and_attr(self, rel_path: str):
        if rel_path.endswith(".tsx"):
            return tree_sitter_typescript, "language_tsx"
        return tree_sitter_typescript, "language_typescript"

    def parse(self, rel_path: str, source: bytes):
        module, attr = self._module_and_attr(rel_path)
        if module is None:  # pragma: no cover
            raise RuntimeError("tree-sitter-typescript is not installed")
        parser = load_parser(module, attr)
        tree = parser.parse(source)
        root = tree.root_node
        builder = FileBuilder(rel_path, source, self.language)
        self._visit_children(
            root.named_children, builder, parent=builder.file_node, prefix="", outer=None
        )
        self._visit_imports(root, builder)
        self._create_test_calls(root, builder, parent=builder.file_node)
        self._collect_top_level_calls(root, builder)
        errors: list[str] = []
        if root.has_error:
            errors.append("tree-sitter recovered from a syntax error")
        return builder.finish(errors)

    # -- statements -------------------------------------------------------
    def _visit_children(
        self, children, builder: FileBuilder, *, parent, prefix: str, outer=None
    ) -> None:
        for child in children:
            self._visit_node(
                child, builder, parent=parent, prefix=prefix, outer=outer
            )

    def _visit_node(
        self, child, builder: FileBuilder, *, parent, prefix: str, outer=None
    ) -> None:
        node = child
        local_outer = outer
        if node.type in {"export_statement", "ambient_declaration"}:
            declaration = node.child_by_field_name("declaration")
            if declaration is None:
                return
            local_outer = node
            node = declaration
        if node.type in {"function_declaration", "generator_function_declaration"}:
            self._add_function(node, builder, parent=parent, prefix=prefix, outer=local_outer)
        elif node.type in {"class_declaration", "abstract_class_declaration"}:
            self._add_class(node, builder, parent=parent, prefix=prefix, outer=local_outer)
        elif node.type == "interface_declaration":
            self._add_interface(node, builder, parent=parent, prefix=prefix, outer=local_outer)
        elif node.type == "type_alias_declaration":
            self._add_type_alias(node, builder, parent=parent, prefix=prefix, outer=local_outer)
        elif node.type == "enum_declaration":
            self._add_enum(node, builder, parent=parent, prefix=prefix, outer=local_outer)
        elif node.type in {"internal_module", "module"}:
            self._add_namespace(node, builder, parent=parent, prefix=prefix, outer=local_outer)
        elif node.type in {"lexical_declaration", "variable_declaration"}:
            self._add_variables(node, builder, parent=parent, prefix=prefix, outer=local_outer)

    def _add_variables(
        self, declaration, builder: FileBuilder, *, parent, prefix: str, outer=None
    ) -> None:
        for child in declaration.named_children:
            if child.type != "variable_declarator":
                continue
            name_node = child.child_by_field_name("name")
            value = child.child_by_field_name("value")
            if name_node is None or value is None:
                continue
            if value.type not in {"arrow_function", "function_expression"}:
                if value.type == "call_expression":
                    fn = value.child_by_field_name("function")
                    if fn is not None and text_of(builder.source, fn) == "require":
                        args = value.child_by_field_name("arguments")
                        if args is not None and args.named_children:
                            module = _strip_string(text_of(builder.source, args.named_children[0]))
                            name = text_of(builder.source, name_node)
                            builder.add_edge(
                                builder.file_node,
                                EdgeKind.IMPORTS,
                                target_ref=module,
                                line=line_of(value),
                                metadata={
                                    "module": module,
                                    "level": 0,
                                    "names": [
                                        {"name": "default", "alias": name, "kind": "default"}
                                    ],
                                    "statement": compact_text(text_of(builder.source, declaration)),
                                    "commonjs": True,
                                },
                            )
                continue
            self._add_function_value(
                declaration,
                child,
                value,
                builder,
                parent=parent,
                prefix=prefix,
                outer=outer,
            )

    def _add_function_value(
        self,
        declaration,
        declarator,
        fn,
        builder: FileBuilder,
        *,
        parent,
        prefix: str,
        outer=None,
    ) -> None:
        name_node = declarator.child_by_field_name("name")
        if name_node is None or name_node.type not in {"identifier", "property_identifier"}:
            return
        name = text_of(builder.source, name_node)
        qualname = f"{prefix}{name}" if prefix else name
        body_node = fn.child_by_field_name("body")
        exported = outer is not None and outer.type == "export_statement"
        sig_start = outer.start_byte if exported else declarator.start_byte
        sig_end = body_node.start_byte if body_node is not None else declarator.end_byte
        signature = normalize_signature(
            builder.source[sig_start:sig_end].decode("utf-8", errors="replace")
        )
        body_start = outer.start_byte if exported else declarator.start_byte
        body_end = outer.end_byte if exported else declarator.end_byte
        body = builder.source[body_start:body_end].decode("utf-8", errors="replace")
        decorators, decorator_line = self._decorators(declarator, builder)
        outer_line = line_of(outer) if outer is not None else line_of(declarator)
        start_line = min(outer_line, decorator_line or outer_line)
        leading = leading_comment(builder.lines, start_line)
        kind = NodeKind.TEST if is_test_symbol(name, builder.file_is_test) else (
            NodeKind.METHOD if prefix else NodeKind.FUNCTION
        )
        node = builder.add_node(
            kind=kind,
            name=name,
            qualname=qualname,
            ts_node=declarator,
            start_line=start_line,
            end_line=end_line_of(outer or declarator),
            signature=signature,
            docstring=leading,
            body=body,
            metadata={
                "is_async": text_of(builder.source, fn).lstrip().startswith("async"),
                "is_exported": exported,
                "parent_qualname": prefix.rstrip(".") or None,
                "decorators": decorators,
                "js_kind": "arrow" if fn.type == "arrow_function" else "function_expression",
            },
        )
        builder.contains(parent, node)
        builder.add_deprecation(node, decorators, leading)
        if body_node is not None:
            self._collect_calls(body_node, builder, node)
            self._visit_nested(body_node, builder, node, prefix=qualname + ".")

    def _add_function(
        self, node, builder: FileBuilder, *, parent, prefix: str, outer=None
    ) -> None:
        name_node = node.child_by_field_name("name")
        name = text_of(builder.source, name_node) if name_node is not None else "default"
        qualname = f"{prefix}{name}" if prefix else name
        body_node = node.child_by_field_name("body")
        exported = outer is not None and outer.type == "export_statement"
        sig_start = outer.start_byte if exported else node.start_byte
        sig_end = body_node.start_byte if body_node is not None else node.end_byte
        signature = normalize_signature(
            builder.source[sig_start:sig_end].decode("utf-8", errors="replace")
        )
        body_start = outer.start_byte if exported else node.start_byte
        body_end = outer.end_byte if exported else node.end_byte
        body = builder.source[body_start:body_end].decode("utf-8", errors="replace")
        decorators, decorator_line = self._decorators(node, builder)
        start_line = min(
            line_of(outer) if outer is not None else line_of(node),
            decorator_line or 10**9,
        )
        leading = leading_comment(builder.lines, start_line)
        kind = NodeKind.TEST if is_test_symbol(name, builder.file_is_test) else (
            NodeKind.METHOD if prefix else NodeKind.FUNCTION
        )
        fn = builder.add_node(
            kind=kind,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=start_line,
            end_line=end_line_of(outer or node),
            signature=signature,
            docstring=leading,
            body=body,
            metadata={
                "is_async": text_of(builder.source, node).lstrip().startswith("async "),
                "is_exported": exported,
                "parent_qualname": prefix.rstrip(".") or None,
                "decorators": decorators,
            },
        )
        builder.contains(parent, fn)
        builder.add_deprecation(fn, decorators, leading)
        if body_node is not None:
            self._collect_calls(body_node, builder, fn)
            self._visit_nested(body_node, builder, fn, prefix=qualname + ".")

    def _add_class(self, node, builder: FileBuilder, *, parent, prefix: str, outer=None) -> None:
        name_node = node.child_by_field_name("name")
        name = text_of(builder.source, name_node) if name_node is not None else "default"
        qualname = f"{prefix}{name}" if prefix else name
        body = node.child_by_field_name("body")
        exported = outer is not None and outer.type == "export_statement"
        signature = signature_before(builder.source, node, body, strip_brace=True)
        if exported:
            signature = normalize_signature(
                builder.source[
                    outer.start_byte : (body.start_byte if body else node.end_byte)
                ].decode("utf-8", errors="replace")
            )
        body_start = outer.start_byte if exported else node.start_byte
        body_end = outer.end_byte if exported else node.end_byte
        full_body = builder.source[body_start:body_end].decode("utf-8", errors="replace")
        decorators, decorator_line = self._decorators(node, builder)
        start_line = min(
            line_of(outer) if outer is not None else line_of(node),
            decorator_line or 10**9,
        )
        leading = leading_comment(builder.lines, start_line)
        cls = builder.add_node(
            kind=NodeKind.TEST if is_test_symbol(name, builder.file_is_test) else NodeKind.CLASS,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=start_line,
            end_line=end_line_of(outer or node),
            signature=signature,
            docstring=leading,
            body=full_body,
            metadata={
                "is_exported": exported,
                "is_abstract": node.type == "abstract_class_declaration",
                "parent_qualname": prefix.rstrip(".") or None,
                "decorators": decorators,
            },
        )
        builder.contains(parent, cls)
        builder.add_deprecation(cls, decorators, leading)
        heritage = node.child_by_field_name("class_heritage") or next(
            (c for c in node.named_children if c.type == "class_heritage"), None
        )
        if heritage is not None:
            self._add_heritage(heritage, cls, builder)
        if body is None:
            return
        nested: list = []
        for child in body.named_children:
            if child.type in {"method_definition", "abstract_method_signature", "method_signature"}:
                self._add_method(child, builder, cls, prefix=qualname + ".")
            elif child.type == "public_field_definition":
                value = child.child_by_field_name("value")
                if value is not None and value.type in {"arrow_function", "function_expression"}:
                    self._add_class_field_function(
                        child, value, builder, cls, prefix=qualname + "."
                    )
            elif child.type in {
                "class_declaration",
                "abstract_class_declaration",
                "interface_declaration",
                "type_alias_declaration",
                "enum_declaration",
            }:
                nested.append(child)
        if nested:
            self._visit_children(
                nested, builder, parent=cls, prefix=qualname + ".", outer=None
            )
        for child in body.named_children:
            if child.type in {"method_definition", "abstract_method_signature", "method_signature"}:
                continue
            self._collect_calls(child, builder, cls)

    def _add_method(self, node, builder: FileBuilder, parent, *, prefix: str) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        qualname = f"{prefix}{name}" if prefix else name
        body_node = node.child_by_field_name("body")
        signature = signature_before(builder.source, node, body_node, strip_brace=True)
        decorators, decorator_line = self._decorators(node, builder)
        start_line = min(line_of(node), decorator_line or 10**9)
        leading = leading_comment(builder.lines, start_line)
        abstract = body_node is None or node.type in {
            "abstract_method_signature",
            "method_signature",
        }
        full_body = text_of(builder.source, node)
        kind = NodeKind.TEST if is_test_symbol(name, builder.file_is_test) else NodeKind.METHOD
        method = builder.add_node(
            kind=kind,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=start_line,
            end_line=end_line_of(node),
            signature=signature,
            docstring=leading,
            body=full_body,
            metadata={
                "is_async": text_of(builder.source, node).lstrip().startswith("async "),
                "is_exported": False,
                "parent_qualname": prefix.rstrip(".") or None,
                "decorators": decorators,
                "abstract": abstract,
            },
        )
        builder.contains(parent, method)
        builder.add_deprecation(method, decorators, leading)
        if body_node is not None:
            self._collect_calls(body_node, builder, method)
            self._visit_nested(body_node, builder, method, prefix=qualname + ".")

    def _add_class_field_function(
        self, field, value, builder: FileBuilder, parent, *, prefix: str
    ) -> None:
        name_node = field.child_by_field_name("name")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        qualname = f"{prefix}{name}" if prefix else name
        body_node = value.child_by_field_name("body")
        sig_end = body_node.start_byte if body_node is not None else field.end_byte
        signature = normalize_signature(
            builder.source[field.start_byte:sig_end].decode("utf-8", errors="replace")
        )
        decorators, decorator_line = self._decorators(field, builder)
        start_line = min(line_of(field), decorator_line or 10**9)
        leading = leading_comment(builder.lines, start_line)
        node = builder.add_node(
            kind=NodeKind.TEST if is_test_symbol(name, builder.file_is_test) else NodeKind.METHOD,
            name=name,
            qualname=qualname,
            ts_node=field,
            start_line=start_line,
            end_line=end_line_of(field),
            signature=signature,
            docstring=leading,
            body=text_of(builder.source, field),
            metadata={
                "is_exported": False,
                "parent_qualname": prefix.rstrip(".") or None,
                "decorators": decorators,
                "class_field": True,
            },
        )
        builder.contains(parent, node)
        builder.add_deprecation(node, decorators, leading)
        if body_node is not None:
            self._collect_calls(body_node, builder, node)

    def _add_interface(self, node, builder: FileBuilder, *, parent, prefix: str, outer=None) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        qualname = f"{prefix}{name}" if prefix else name
        body = node.child_by_field_name("body")
        full_text = text_of(builder.source, node)
        signature = compact_text(full_text, 1200)
        exported = outer is not None and outer.type == "export_statement"
        body_start = outer.start_byte if exported else node.start_byte
        body_end = outer.end_byte if exported else node.end_byte
        full_body = builder.source[body_start:body_end].decode("utf-8", errors="replace")
        leading = leading_comment(builder.lines, line_of(outer) if outer is not None else line_of(node))
        interface = builder.add_node(
            kind=NodeKind.INTERFACE,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=line_of(outer) if outer is not None else line_of(node),
            end_line=end_line_of(outer or node),
            signature=signature,
            docstring=leading,
            body=full_body,
            metadata={
                "is_exported": exported,
                "parent_qualname": prefix.rstrip(".") or None,
            },
        )
        builder.contains(parent, interface)
        builder.add_deprecation(interface, [], leading)
        for child in node.children:
            if child.type == "extends_type_clause":
                for ref in self._type_names(child, builder.source):
                    builder.add_edge(
                        interface,
                        EdgeKind.INHERITS,
                        target_ref=ref,
                        line=line_of(child),
                        confidence=0.9,
                    )
        if body is not None:
            for child in body.named_children:
                if child.type in {"method_signature", "abstract_method_signature"}:
                    self._add_method(child, builder, interface, prefix=qualname + ".")

    def _add_type_alias(self, node, builder: FileBuilder, *, parent, prefix: str, outer=None) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        qualname = f"{prefix}{name}" if prefix else name
        full_text = text_of(builder.source, node)
        leading = leading_comment(builder.lines, line_of(outer) if outer is not None else line_of(node))
        alias = builder.add_node(
            kind=NodeKind.INTERFACE,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=line_of(outer) if outer is not None else line_of(node),
            end_line=end_line_of(outer or node),
            signature=compact_text(full_text, 1200),
            docstring=leading,
            body=full_text,
            metadata={
                "is_exported": outer is not None,
                "type_alias": True,
                "parent_qualname": prefix.rstrip(".") or None,
            },
        )
        builder.contains(parent, alias)
        builder.add_deprecation(alias, [], leading)

    def _add_enum(self, node, builder: FileBuilder, *, parent, prefix: str, outer=None) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        qualname = f"{prefix}{name}" if prefix else name
        full_text = text_of(builder.source, node)
        leading = leading_comment(builder.lines, line_of(outer) if outer is not None else line_of(node))
        enum = builder.add_node(
            kind=NodeKind.CLASS,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=line_of(outer) if outer is not None else line_of(node),
            end_line=end_line_of(outer or node),
            signature=compact_text(full_text, 1200),
            docstring=leading,
            body=full_text,
            metadata={
                "is_exported": outer is not None,
                "ts_kind": "enum",
                "parent_qualname": prefix.rstrip(".") or None,
            },
        )
        builder.contains(parent, enum)
        builder.add_deprecation(enum, [], leading)

    def _add_namespace(self, node, builder: FileBuilder, *, parent, prefix: str, outer=None) -> None:
        name_node = node.child_by_field_name("name")
        name = text_of(builder.source, name_node) if name_node is not None else "namespace"
        qualname = f"{prefix}{name}" if prefix else name
        body = node.child_by_field_name("body")
        signature = signature_before(builder.source, node, body, strip_brace=True)
        leading = leading_comment(builder.lines, line_of(outer) if outer is not None else line_of(node))
        module = builder.add_node(
            kind=NodeKind.MODULE,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=line_of(outer) if outer is not None else line_of(node),
            end_line=end_line_of(outer or node),
            signature=signature,
            docstring=leading,
            body=text_of(builder.source, node),
            metadata={
                "is_exported": outer is not None,
                "parent_qualname": prefix.rstrip(".") or None,
            },
        )
        builder.contains(parent, module)
        builder.add_deprecation(module, [], leading)
        if body is not None:
            self._visit_children(
                body.named_children, builder, parent=module, prefix=qualname + ".", outer=None
            )
            for child in body.named_children:
                if child.type not in {
                    "function_declaration",
                    "class_declaration",
                    "interface_declaration",
                    "lexical_declaration",
                    "variable_declaration",
                    "export_statement",
                }:
                    self._collect_calls(child, builder, module)

    # -- nested -----------------------------------------------------------
    def _visit_nested(self, body, builder: FileBuilder, parent, *, prefix: str) -> None:
        nested: list = []
        for child in body.named_children:
            if child.type in {
                "function_declaration",
                "generator_function_declaration",
                "class_declaration",
                "abstract_class_declaration",
                "lexical_declaration",
                "variable_declaration",
                "export_statement",
            }:
                nested.append(child)
        if nested:
            self._visit_children(nested, builder, parent=parent, prefix=prefix, outer=None)

    # -- imports ----------------------------------------------------------
    def _visit_imports(self, root, builder: FileBuilder) -> None:
        for node in self._all_nodes(root):
            if node.type in {"import_statement", "import_alias"}:
                self._add_import(node, builder)
            elif node.type == "export_statement" and node.child_by_field_name("source") is not None:
                self._add_reexport(node, builder)

    def _add_import(self, node, builder: FileBuilder) -> None:
        source_node = node.child_by_field_name("source")
        if source_node is None:
            return
        module = _strip_string(text_of(builder.source, source_node))
        names: list[dict] = []
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        if clause is not None:
            for child in clause.named_children:
                if child.type == "identifier":
                    names.append(
                        {
                            "name": "default",
                            "alias": text_of(builder.source, child),
                            "kind": "default",
                        }
                    )
                elif child.type == "namespace_import":
                    alias = next(
                        (
                            text_of(builder.source, c)
                            for c in child.named_children
                            if c.type == "identifier"
                        ),
                        "*",
                    )
                    names.append({"name": "*", "alias": alias, "kind": "namespace"})
                elif child.type == "named_imports":
                    for spec in child.named_children:
                        if spec.type != "import_specifier":
                            continue
                        name_node = spec.child_by_field_name("name")
                        alias_node = spec.child_by_field_name("alias")
                        if name_node is None:
                            continue
                        names.append(
                            {
                                "name": text_of(builder.source, name_node),
                                "alias": text_of(builder.source, alias_node)
                                if alias_node
                                else None,
                                "kind": "named",
                            }
                        )
        builder.add_edge(
            builder.file_node,
            EdgeKind.IMPORTS,
            target_ref=module,
            line=line_of(node),
            metadata={
                "module": module,
                "level": 0,
                "names": names,
                "statement": compact_text(text_of(builder.source, node)),
            },
        )

    def _add_reexport(self, node, builder: FileBuilder) -> None:
        source_node = node.child_by_field_name("source")
        if source_node is None:
            return
        module = _strip_string(text_of(builder.source, source_node))
        names: list[dict] = []
        for child in node.named_children:
            if child.type == "export_clause":
                for spec in child.named_children:
                    name_node = spec.child_by_field_name("name")
                    alias_node = spec.child_by_field_name("alias")
                    if name_node is not None:
                        names.append(
                            {
                                "name": text_of(builder.source, name_node),
                                "alias": text_of(builder.source, alias_node)
                                if alias_node
                                else None,
                                "kind": "named",
                            }
                        )
        builder.add_edge(
            builder.file_node,
            EdgeKind.IMPORTS,
            target_ref=module,
            line=line_of(node),
            metadata={
                "module": module,
                "level": 0,
                "names": names,
                "statement": compact_text(text_of(builder.source, node)),
                "reexport": True,
            },
        )

    # -- heritage ---------------------------------------------------------
    def _add_heritage(self, heritage, cls, builder: FileBuilder) -> None:
        for child in heritage.named_children:
            if child.type == "extends_clause":
                value = child.child_by_field_name("value")
                if value is None:
                    continue
                ref = _strip_type_args(text_of(builder.source, value))
                if ref:
                    builder.add_edge(
                        cls,
                        EdgeKind.INHERITS,
                        target_ref=ref,
                        line=line_of(child),
                        confidence=0.95,
                    )
            elif child.type == "implements_clause":
                for ref in self._type_names(child, builder.source):
                    builder.add_edge(
                        cls,
                        EdgeKind.IMPLEMENTS,
                        target_ref=ref,
                        line=line_of(child),
                        confidence=0.9,
                    )

    def _type_names(self, node, source: bytes) -> list[str]:
        names: list[str] = []
        for child in node.named_children:
            if child.type in {"type_identifier", "identifier", "qualified_name", "nested_type_identifier"}:
                raw = text_of(source, child)
                ref = _strip_type_args(raw)
                if ref:
                    names.append(ref)
            elif child.type == "generic_type":
                name_node = child.child_by_field_name("name")
                raw = text_of(source, name_node) if name_node is not None else text_of(source, child)
                ref = _strip_type_args(raw)
                if ref:
                    names.append(ref)
            elif child.type in {
                "extends_type_clause",
                "implements_clause",
                "type_arguments",
                "type_parameter",
            }:
                if child.type == "type_arguments":
                    continue
                names.extend(self._type_names(child, source))
        return names

    # -- tests ------------------------------------------------------------
    def _create_test_calls(self, root, builder: FileBuilder, *, parent) -> None:
        seen: set[int] = set()
        for node in self._all_nodes(root):
            if node.type != "call_expression":
                continue
            fn = node.child_by_field_name("function")
            if fn is None:
                continue
            fn_text = simplify_callee(text_of(builder.source, fn))
            base = fn_text.split(".")[0]
            if base not in {"test", "it", "describe", "suite", "context"} and not fn_text.startswith(
                ("test.", "it.")
            ):
                continue
            args = node.child_by_field_name("arguments")
            if args is None:
                continue
            callback = next(
                (a for a in args.named_children if a.type in {"arrow_function", "function_expression"}),
                None,
            )
            if callback is None or node.start_byte in seen:
                continue
            seen.add(node.start_byte)
            if base == "describe":
                continue
            description = ""
            if args.named_children:
                first = args.named_children[0]
                if first.type in {"string", "template_string"}:
                    description = _strip_string(text_of(builder.source, first))
            callback_body = callback.child_by_field_name("body")
            sig_end = callback_body.start_byte if callback_body is not None else callback.end_byte
            signature = normalize_signature(
                builder.source[node.start_byte:sig_end].decode("utf-8", errors="replace")
            )
            name = description or f"test@{line_of(node)}"
            test = builder.add_node(
                kind=NodeKind.TEST,
                name=name,
                qualname=f"test:{_slug(name)}",
                ts_node=node,
                start_line=line_of(node),
                end_line=end_line_of(node),
                signature=signature,
                docstring=description,
                body=text_of(builder.source, node),
                metadata={
                    "is_test": True,
                    "test_framework": "jest/vitest",
                    "parent_qualname": None,
                },
            )
            builder.contains(parent, test)
            if callback_body is not None:
                self._collect_calls(callback_body, builder, test)
                self._visit_nested(callback_body, builder, test, prefix="")

    def _collect_top_level_calls(self, root, builder: FileBuilder) -> None:
        for child in root.named_children:
            if child.type in {
                "import_statement",
                "import_alias",
                "lexical_declaration",
                "variable_declaration",
                "export_statement",
                "function_declaration",
                "generator_function_declaration",
                "class_declaration",
                "abstract_class_declaration",
                "interface_declaration",
                "type_alias_declaration",
                "enum_declaration",
                "internal_module",
                "module",
            }:
                continue
            self._collect_calls(child, builder, builder.file_node)

    # -- calls ------------------------------------------------------------
    def _collect_calls(self, scope, builder: FileBuilder, source_node) -> None:
        for node in walk_scope(scope, TS_SCOPE_SKIP):
            if node.type == "call_expression":
                fn = node.child_by_field_name("function")
                if fn is None:
                    continue
                ref = simplify_callee(text_of(builder.source, fn))
                if not ref:
                    continue
                base = ref.split(".")[0]
                if ref == "require" or ref.startswith("require.") or base in {
                    "test",
                    "it",
                    "describe",
                    "expect",
                    "beforeEach",
                    "afterEach",
                    "beforeAll",
                    "afterAll",
                }:
                    continue
                builder.add_edge(
                    source_node,
                    EdgeKind.CALLS,
                    target_ref=ref,
                    line=line_of(node),
                    confidence=0.9,
                    metadata={"raw": compact_text(text_of(builder.source, fn), 160)},
                )
            elif node.type == "new_expression":
                constructor = node.child_by_field_name("constructor")
                if constructor is None and node.named_children:
                    constructor = node.named_children[0]
                if constructor is None:
                    continue
                ref = simplify_callee(text_of(builder.source, constructor))
                if ref:
                    builder.add_edge(
                        source_node,
                        EdgeKind.CALLS,
                        target_ref=ref,
                        line=line_of(node),
                        confidence=0.9,
                        metadata={"raw": f"new {ref}", "is_new": True},
                    )
            elif node.type in {"jsx_opening_element", "jsx_self_closing_element"}:
                name_node = node.child_by_field_name("name")
                if name_node is None:
                    continue
                ref = simplify_callee(text_of(builder.source, name_node))
                if not ref or ref[0].islower():
                    continue
                builder.add_edge(
                    source_node,
                    EdgeKind.CALLS,
                    target_ref=ref,
                    line=line_of(node),
                    confidence=0.7,
                    metadata={"raw": f"<{ref}>", "jsx": True},
                )

    # -- helpers ----------------------------------------------------------
    def _decorators(self, node, builder: FileBuilder) -> tuple[list[str], int | None]:
        decorators: list[str] = []
        earliest: int | None = None
        prev = node.prev_named_sibling
        while prev is not None and prev.type == "decorator":
            decorators.insert(0, text_of(builder.source, prev).lstrip("@").strip())
            earliest = line_of(prev)
            prev = prev.prev_named_sibling
        parent = node.parent
        if parent is not None and parent.type in {"export_statement", "ambient_declaration"}:
            for child in parent.children:
                if child is node:
                    break
                if child.type == "decorator":
                    decorators.append(text_of(builder.source, child).lstrip("@").strip())
                    start = line_of(child)
                    earliest = start if earliest is None else min(earliest, start)
        idx = line_of(node) - 2
        line_decorators: list[str] = []
        while idx >= 0 and builder.lines[idx].lstrip().startswith("@"):
            line_decorators.append(builder.lines[idx].lstrip().lstrip("@").strip())
            idx -= 1
        if line_decorators:
            line_decorators.reverse()
            for dec in line_decorators:
                if dec not in decorators:
                    decorators.insert(0, dec)
            earliest = idx + 2
        return decorators, earliest

    def _all_nodes(self, root):
        stack = [root]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(node.named_children))


class JavaScriptAdapter(TypeScriptAdapter):
    language = "javascript"
    extensions = (".js", ".jsx", ".mjs", ".cjs")

    def _module_and_attr(self, rel_path: str):
        return tree_sitter_javascript, "language"
