"""Go tree-sitter adapter."""

from __future__ import annotations

import re

from ctxgraph.models import EdgeKind, NodeKind
from ctxgraph.parser.base import LanguageAdapter
from ctxgraph.parser.common import (
    GO_SCOPE_SKIP,
    FileBuilder,
    compact_text,
    end_line_of,
    line_of,
    load_parser,
    normalize_signature,
    signature_before,
    simplify_callee,
    text_of,
    walk_scope,
)

try:  # pragma: no cover
    import tree_sitter_go
except Exception:  # pragma: no cover
    tree_sitter_go = None


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] in "\"`" and value[-1] == value[0]:
        return value[1:-1]
    return value


def _receiver_type(source: bytes, receiver) -> tuple[str | None, bool]:
    pointer = False
    for node in [receiver, *receiver.named_children]:
        if node.type == "pointer_type":
            pointer = True
        if node.type == "type_identifier":
            return text_of(source, node), pointer
    stack = list(receiver.named_children)
    while stack:
        node = stack.pop()
        if node.type == "pointer_type":
            pointer = True
        if node.type == "type_identifier":
            return text_of(source, node), pointer
        stack.extend(node.named_children)
    return None, pointer


def _receiver_name(source: bytes, receiver) -> str | None:
    if receiver is None:
        return None
    for declaration in receiver.named_children:
        name = declaration.child_by_field_name("name")
        if name is not None and name.type == "identifier":
            return text_of(source, name)
    return None


def _type_text(source: bytes, node) -> str:
    return compact_text(text_of(source, node), 200)


def _parameter_types(source: bytes, parameters) -> dict[str, str]:
    """Map Go parameter names to their declared type text."""

    result: dict[str, str] = {}
    if parameters is None:
        return result
    for declaration in parameters.named_children:
        if declaration.type not in {
            "parameter_declaration",
            "variadic_parameter_declaration",
        }:
            continue
        type_node = declaration.child_by_field_name("type")
        if type_node is None:
            continue
        type_name = _type_text(source, type_node)
        if not type_name:
            continue
        for child in declaration.named_children:
            if child is type_node:
                continue
            if child.type == "identifier":
                result[text_of(source, child)] = type_name
    return result


def _field_types(source: bytes, struct_node) -> dict[str, str]:
    """Map struct field names to their declared type text."""

    result: dict[str, str] = {}
    fields = next(
        (c for c in struct_node.named_children if c.type == "field_declaration_list"),
        None,
    )
    if fields is None:
        return result
    for field in fields.named_children:
        if field.type != "field_declaration":
            continue
        type_node = field.child_by_field_name("type")
        if type_node is None:
            continue
        type_name = _type_text(source, type_node)
        if not type_name:
            continue
        names = [
            text_of(source, child)
            for child in field.named_children
            if child.type in {"field_identifier", "identifier"}
        ]
        if not names:
            # Embedded field: ``Base`` is addressable as ``value.Base``.
            embedded = simplify_callee(type_name).lstrip("*")
            embedded = embedded.rsplit(".", 1)[-1]
            if embedded:
                names = [embedded]
        for name in names:
            result[name] = type_name
    return result


def _infer_expr_type(source: bytes, expr) -> str | None:
    """Infer the type of a short variable declaration initializer.

    Only constructor-shaped expressions are considered so the heuristic stays
    conservative: ``NewService(...)``, ``pkg.NewService(...)``, ``Type{...}``,
    ``&Type{...}``, and ``new(Type)``.
    """

    if expr.type == "call_expression":
        function = expr.child_by_field_name("function")
        if function is None:
            return None
        function_text = simplify_callee(text_of(source, function))
        if not function_text:
            return None
        name = function_text.rsplit(".", 1)[-1]
        if name.startswith(("New", "new")) and len(name) > 3 and name[3].isupper():
            prefix = function_text.rsplit(".", 1)[0] + "." if "." in function_text else ""
            return prefix + name[3:]
        if name == "new":
            arguments = expr.child_by_field_name("arguments")
            if arguments is not None and arguments.named_children:
                return _type_text(source, arguments.named_children[0])
        return None
    if expr.type == "unary_expression":
        for child in expr.named_children:
            inferred = _infer_expr_type(source, child)
            if inferred:
                return inferred
        return None
    if expr.type == "composite_literal":
        type_node = expr.child_by_field_name("type")
        return _type_text(source, type_node) if type_node is not None else None
    return None


def _local_types(source: bytes, body) -> dict[str, str]:
    """Map local variables declared with an inferable constructor/type."""

    result: dict[str, str] = {}
    if body is None:
        return result
    for node in walk_scope(body, GO_SCOPE_SKIP):
        if node.type == "short_var_declaration":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is None or right is None:
                continue
            names = [
                text_of(source, child)
                for child in left.named_children
                if child.type == "identifier"
            ]
            expressions = list(right.named_children)
            if len(names) != len(expressions):
                continue
            for name, expr in zip(names, expressions):
                inferred = _infer_expr_type(source, expr)
                if inferred:
                    result[name] = inferred
        elif node.type == "var_declaration":
            for spec in node.named_children:
                if spec.type != "var_spec":
                    continue
                type_node = spec.child_by_field_name("type")
                if type_node is None:
                    continue
                type_name = _type_text(source, type_node)
                if not type_name:
                    continue
                for child in spec.named_children:
                    if child is type_node:
                        continue
                    if child.type == "identifier":
                        result[text_of(source, child)] = type_name
    return result


_REF_LIKE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")


def _is_ref_like(value: str) -> bool:
    return bool(_REF_LIKE_RE.match(value))


class GoAdapter(LanguageAdapter):
    language = "go"
    extensions = (".go",)

    def parse(self, rel_path: str, source: bytes):
        if tree_sitter_go is None:  # pragma: no cover
            raise RuntimeError("tree-sitter-go is not installed")
        parser = load_parser(tree_sitter_go)
        tree = parser.parse(source)
        root = tree.root_node
        builder = FileBuilder(rel_path, source, self.language)
        package = ""
        for child in root.named_children:
            if child.type == "package_clause":
                identifier = next(
                    (c for c in child.named_children if c.type == "package_identifier"),
                    None,
                )
                if identifier is not None:
                    package = text_of(source, identifier)
                break
        if package:
            builder.file_node.metadata["package"] = package
            builder.file_node.name = f"{package}/{builder.file_node.name}"
        for child in root.named_children:
            if child.type == "package_clause":
                continue
            if child.type == "import_declaration":
                self._add_imports(child, builder)
            elif child.type == "const_declaration":
                self._add_constants(child, builder)
            elif child.type == "type_declaration":
                self._add_types(child, builder)
            elif child.type == "function_declaration":
                self._add_function(child, builder, parent=builder.file_node)
            elif child.type == "method_declaration":
                self._add_method(child, builder, parent=builder.file_node)
        self._link_method_receivers(builder)
        self._collect_top_level_calls(root, builder)
        errors: list[str] = []
        if root.has_error:
            errors.append("tree-sitter recovered from a syntax error")
        return builder.finish(errors)

    # -- imports ----------------------------------------------------------
    def _add_imports(self, declaration, builder: FileBuilder) -> None:
        specs: list = []
        stack = [declaration]
        while stack:
            node = stack.pop()
            if node.type == "import_spec":
                specs.append(node)
                continue
            stack.extend(node.named_children)
        for spec in specs:
            path_node = spec.child_by_field_name("path")
            if path_node is None:
                continue
            module = _strip_quotes(text_of(builder.source, path_node))
            alias_node = spec.child_by_field_name("name")
            alias = text_of(builder.source, alias_node) if alias_node is not None else None
            builder.add_edge(
                builder.file_node,
                EdgeKind.IMPORTS,
                target_ref=module,
                line=line_of(spec),
                metadata={
                    "module": module,
                    "level": 0,
                    "names": [{"name": module, "alias": alias, "kind": "module"}],
                    "statement": compact_text(text_of(builder.source, spec)),
                },
            )

    # -- constants --------------------------------------------------------
    def _add_constants(self, declaration, builder: FileBuilder) -> None:
        types = builder.file_node.metadata.setdefault("const_types", {})
        for spec in declaration.named_children:
            if spec.type != "const_spec":
                continue
            name_node = spec.child_by_field_name("name")
            type_node = spec.child_by_field_name("type")
            if name_node is None or type_node is None:
                continue
            name = text_of(builder.source, name_node)
            type_name = _type_text(builder.source, type_node)
            if name and type_name:
                types[name] = type_name

    # -- types ------------------------------------------------------------
    def _add_types(self, declaration, builder: FileBuilder) -> None:
        leading = builder.leading_comment(line_of(declaration))
        for spec in declaration.named_children:
            if spec.type != "type_spec":
                continue
            name_node = spec.child_by_field_name("name")
            type_node = spec.child_by_field_name("type")
            if name_node is None or type_node is None:
                continue
            name = text_of(builder.source, name_node)
            if type_node.type == "struct_type":
                self._add_struct(spec, type_node, name, builder, leading)
            elif type_node.type == "interface_type":
                self._add_interface(spec, type_node, name, builder, leading)
            else:
                signature = normalize_signature(
                    builder.source[declaration.start_byte : type_node.start_byte]
                    .decode("utf-8", errors="replace")
                )
                node = builder.add_node(
                    kind=NodeKind.CLASS,
                    name=name,
                    qualname=name,
                    ts_node=spec,
                    start_line=line_of(declaration),
                    end_line=end_line_of(declaration),
                    signature=signature or f"type {name}",
                    docstring=leading,
                    body=text_of(builder.source, declaration),
                    metadata={"go_kind": "type", "is_exported": name[:1].isupper()},
                )
                builder.contains(builder.file_node, node)
                builder.add_deprecation(node, [], leading)

    def _add_struct(self, spec, type_node, name, builder: FileBuilder, leading: str) -> None:
        decl = spec.parent or spec
        signature = normalize_signature(
            builder.source[decl.start_byte : type_node.start_byte].decode(
                "utf-8", errors="replace"
            )
        )
        signature = f"{signature} struct" if signature else f"type {name} struct"
        node = builder.add_node(
            kind=NodeKind.CLASS,
            name=name,
            qualname=name,
            ts_node=spec,
            start_line=line_of(spec.parent or spec),
            end_line=end_line_of(spec.parent or spec),
            signature=signature,
            docstring=leading,
            body=text_of(builder.source, spec.parent or spec),
            metadata={
                "go_kind": "struct",
                "is_exported": name[:1].isupper(),
                "fields": _field_types(builder.source, type_node),
            },
        )
        builder.contains(builder.file_node, node)
        builder.add_deprecation(node, [], leading)
        fields = next(
            (c for c in type_node.named_children if c.type == "field_declaration_list"),
            None,
        )
        if fields is None:
            return
        for field in fields.named_children:
            if field.type != "field_declaration":
                continue
            name_node = field.child_by_field_name("name")
            type_field = field.child_by_field_name("type")
            if type_field is None:
                continue
            if name_node is None:
                ref = simplify_callee(text_of(builder.source, type_field)).lstrip("*")
                ref = re.sub(r"\[.*\]$", "", ref)
                if ref:
                    builder.add_edge(
                        node,
                        EdgeKind.INHERITS,
                        target_ref=ref,
                        line=line_of(field),
                        confidence=0.85,
                        metadata={"go_kind": "embedded"},
                    )

    def _add_interface(
        self, spec, type_node, name, builder: FileBuilder, leading: str
    ) -> None:
        decl = spec.parent or spec
        signature = normalize_signature(
            builder.source[decl.start_byte : type_node.start_byte].decode(
                "utf-8", errors="replace"
            )
        )
        signature = f"{signature} interface" if signature else f"type {name} interface"
        interface = builder.add_node(
            kind=NodeKind.INTERFACE,
            name=name,
            qualname=name,
            ts_node=spec,
            start_line=line_of(decl),
            end_line=end_line_of(decl),
            signature=signature,
            docstring=leading,
            body=text_of(builder.source, decl),
            metadata={"go_kind": "interface", "is_exported": name[:1].isupper()},
        )
        builder.contains(builder.file_node, interface)
        builder.add_deprecation(interface, [], leading)
        for child in type_node.named_children:
            if child.type == "method_elem":
                self._add_interface_method(child, interface, builder)
            elif child.type == "type_elem":
                ref = simplify_callee(text_of(builder.source, child)).lstrip("*")
                if ref:
                    builder.add_edge(
                        interface,
                        EdgeKind.INHERITS,
                        target_ref=ref,
                        line=line_of(child),
                        confidence=0.85,
                    )

    def _add_interface_method(self, node, parent, builder: FileBuilder) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        signature = compact_text(text_of(builder.source, node), 500)
        leading = builder.leading_comment(line_of(node))
        method = builder.add_node(
            kind=NodeKind.METHOD,
            name=name,
            qualname=f"{parent.name}.{name}",
            ts_node=node,
            start_line=line_of(node),
            end_line=end_line_of(node),
            signature=signature,
            docstring=leading,
            body=signature,
            metadata={
                "abstract": True,
                "parent_qualname": parent.qualname,
                "go_kind": "interface_method",
            },
        )
        builder.contains(parent, method)
        builder.add_deprecation(method, [], leading)

    # -- functions --------------------------------------------------------
    def _add_function(self, node, builder: FileBuilder, *, parent) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        body = node.child_by_field_name("body")
        signature = signature_before(builder.source, node, body, strip_brace=True)
        leading = builder.leading_comment(line_of(node))
        kind = (
            NodeKind.TEST
            if builder.file_is_test
            and name.startswith(("Test", "Benchmark", "Example", "Fuzz"))
            else NodeKind.FUNCTION
        )
        parameters = node.child_by_field_name("parameters")
        fn = builder.add_node(
            kind=kind,
            name=name,
            qualname=name,
            ts_node=node,
            start_line=line_of(node),
            end_line=end_line_of(node),
            signature=signature,
            docstring=leading,
            body=text_of(builder.source, node),
            metadata={
                "is_exported": name[:1].isupper(),
                "package": builder.file_node.metadata.get("package"),
                "param_types": _parameter_types(builder.source, parameters),
                "local_types": _local_types(builder.source, body),
            },
        )
        builder.contains(parent, fn)
        builder.add_deprecation(fn, [], leading)
        if body is not None:
            self._collect_calls(body, builder, fn)

    def _add_method(self, node, builder: FileBuilder, *, parent) -> None:
        name_node = node.child_by_field_name("name")
        receiver = node.child_by_field_name("receiver")
        if name_node is None:
            return
        name = text_of(builder.source, name_node)
        receiver_name, pointer = _receiver_type(builder.source, receiver) if receiver is not None else (None, False)
        receiver_var = _receiver_name(builder.source, receiver)
        qualname = f"{receiver_name}.{name}" if receiver_name else name
        body = node.child_by_field_name("body")
        signature = signature_before(builder.source, node, body, strip_brace=True)
        leading = builder.leading_comment(line_of(node))
        kind = (
            NodeKind.TEST
            if builder.file_is_test
            and name.startswith(("Test", "Benchmark", "Example", "Fuzz"))
            else NodeKind.METHOD
        )
        method = builder.add_node(
            kind=kind,
            name=name,
            qualname=qualname,
            ts_node=node,
            start_line=line_of(node),
            end_line=end_line_of(node),
            signature=signature,
            docstring=leading,
            body=text_of(builder.source, node),
            metadata={
                "receiver": receiver_name,
                "receiver_var": receiver_var,
                "pointer_receiver": pointer,
                "is_exported": name[:1].isupper(),
                "package": builder.file_node.metadata.get("package"),
                "param_types": _parameter_types(
                    builder.source, node.child_by_field_name("parameters")
                ),
                "local_types": _local_types(builder.source, body),
            },
        )
        builder.contains(parent, method)
        builder.add_deprecation(method, [], leading)
        if body is not None:
            self._collect_calls(body, builder, method)

    def _link_method_receivers(self, builder: FileBuilder) -> None:
        classes = {
            n.name: n
            for n in builder.nodes
            if n.kind in (NodeKind.CLASS, NodeKind.INTERFACE) and n.file_path == builder.rel_path
        }
        for node in builder.nodes:
            if node.kind is not NodeKind.METHOD:
                continue
            receiver = node.metadata.get("receiver")
            if receiver and receiver in classes:
                builder.contains(classes[receiver], node)

    # -- calls ------------------------------------------------------------
    def _collect_calls(self, scope, builder: FileBuilder, source_node) -> None:
        for node in walk_scope(scope, GO_SCOPE_SKIP):
            if node.type == "call_expression":
                fn = node.child_by_field_name("function")
                if fn is None:
                    continue
                ref = simplify_callee(text_of(builder.source, fn))
                if not _is_ref_like(ref):
                    # Type conversions and function literals are not symbol calls.
                    continue
                builder.add_edge(
                    source_node,
                    EdgeKind.CALLS,
                    target_ref=ref,
                    line=line_of(node),
                    confidence=0.9,
                    metadata={"raw": compact_text(text_of(builder.source, fn), 160)},
                )
                # Method values passed as arguments are real references, e.g.
                # ``r.GET("/health", h.Health)``.  They do not appear as call
                # expressions but they keep handlers reachable.
                arguments = node.child_by_field_name("arguments")
                if arguments is not None:
                    for argument in arguments.named_children:
                        if argument.type != "selector_expression":
                            continue
                        callback = simplify_callee(text_of(builder.source, argument))
                        if not _is_ref_like(callback):
                            continue
                        builder.add_edge(
                            source_node,
                            EdgeKind.CALLS,
                            target_ref=callback,
                            line=line_of(argument),
                            confidence=0.7,
                            metadata={
                                "raw": compact_text(text_of(builder.source, argument), 160),
                                "callback": True,
                            },
                        )
            elif node.type == "composite_literal":
                type_node = node.child_by_field_name("type")
                if type_node is None:
                    continue
                ref = simplify_callee(text_of(builder.source, type_node))
                if _is_ref_like(ref):
                    builder.add_edge(
                        source_node,
                        EdgeKind.CALLS,
                        target_ref=ref,
                        line=line_of(node),
                        confidence=0.8,
                        metadata={"raw": f"{ref}{{...}}", "composite": True},
                    )

    def _collect_top_level_calls(self, root, builder: FileBuilder) -> None:
        for child in root.named_children:
            if child.type in {
                "package_clause",
                "import_declaration",
                "type_declaration",
                "function_declaration",
                "method_declaration",
            }:
                continue
            self._collect_calls(child, builder, builder.file_node)
