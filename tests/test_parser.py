"""Language adapter extraction tests."""

from __future__ import annotations

from ctxgraph.models import EdgeKind, NodeKind, NodeStatus
from ctxgraph.parser import parse_file, supported_extensions


def test_supported_languages_and_extensions():
    extensions = supported_extensions()
    assert ".py" in extensions
    assert ".ts" in extensions
    assert ".tsx" in extensions
    assert ".js" in extensions
    assert ".go" in extensions


def test_python_nodes_signatures_imports_calls_and_deprecation():
    source = b'''"""Module docs."""
import os
from .models import User as U, Thing

class Base:
    """Base docs."""

@deprecated
def old_helper(x: int) -> str:
    """Deprecated helper."""
    return U(x).name

class Service(Base):
    def process(self, x: int) -> str:
        return self.helper(x)

    @staticmethod
    def helper(x: int) -> str:
        return str(x)
'''
    parsed = parse_file("app/service.py", source)
    assert parsed.language == "python"
    assert parsed.file_node is not None
    assert parsed.file_node.docstring == "Module docs."
    ids = {node.id: node for node in parsed.nodes}
    assert "app/service.py::Base" in ids
    assert ids["app/service.py::Base"].kind is NodeKind.CLASS
    assert ids["app/service.py::Service.process"].kind is NodeKind.METHOD
    assert ids["app/service.py::old_helper"].status is NodeStatus.DEPRECATED
    assert "return" not in ids["app/service.py::Service.process"].signature
    assert len(ids["app/service.py::Service.process"].content_hash) == 64

    imports = [edge for edge in parsed.edges if edge.kind is EdgeKind.IMPORTS]
    assert any(edge.target_ref == "os" for edge in imports)
    relative = next(edge for edge in imports if edge.target_ref == ".models")
    assert relative.metadata["level"] == 1
    assert relative.metadata["names"] == [
        {"name": "User", "alias": "U", "kind": "symbol"},
        {"name": "Thing", "alias": None, "kind": "symbol"},
    ]
    calls = {
        (edge.source_id, edge.target_ref)
        for edge in parsed.edges
        if edge.kind is EdgeKind.CALLS
    }
    assert ("app/service.py::Service.process", "self.helper") in calls
    inherits = [
        edge for edge in parsed.edges if edge.kind is EdgeKind.INHERITS
    ]
    assert any(edge.target_ref == "Base" for edge in inherits)


def test_python_test_detection():
    parsed = parse_file(
        "tests/test_feature.py",
        b"def test_one():\n    assert True\n\ndef helper():\n    return 1\n",
    )
    kinds = {node.name: node.kind for node in parsed.nodes}
    assert kinds["test_one"] is NodeKind.TEST
    assert kinds["helper"] is NodeKind.FUNCTION


def test_typescript_nodes_heritage_imports_and_new_expression():
    source = b'''import Widget, { helper as h } from "./widget";
import * as util from "./util";

/** Base docs. */
export class Base {}

export interface Runner extends Base {
  run(): void;
}

export class Service extends Base implements Runner {
  /** Runs. */
  @deprecated
  run(): void {
    const w = new Widget();
    h(util.value);
  }
}

export const arrow = async (x: number): Promise<number> => x + 1;
'''
    parsed = parse_file("web/service.ts", source)
    ids = {node.id: node for node in parsed.nodes}
    assert ids["web/service.ts::Service"].kind is NodeKind.CLASS
    assert ids["web/service.ts::Runner"].kind is NodeKind.INTERFACE
    assert ids["web/service.ts::Service.run"].kind is NodeKind.METHOD
    assert ids["web/service.ts::Service.run"].status is NodeStatus.DEPRECATED
    assert ids["web/service.ts::arrow"].kind is NodeKind.FUNCTION
    assert "{" not in ids["web/service.ts::Service.run"].signature

    edges = {(edge.kind, edge.source_id, edge.target_ref) for edge in parsed.edges}
    assert (EdgeKind.INHERITS, "web/service.ts::Service", "Base") in edges
    assert (EdgeKind.IMPLEMENTS, "web/service.ts::Service", "Runner") in edges
    assert (EdgeKind.INHERITS, "web/service.ts::Runner", "Base") in edges
    assert (EdgeKind.CALLS, "web/service.ts::Service.run", "Widget") in edges

    imports = [edge for edge in parsed.edges if edge.kind is EdgeKind.IMPORTS]
    widget_import = next(edge for edge in imports if edge.target_ref == "./widget")
    assert widget_import.metadata["names"][0] == {
        "name": "default",
        "alias": "Widget",
        "kind": "default",
    }
    assert widget_import.metadata["names"][1]["alias"] == "h"


def test_javascript_adapter_and_jsx_component_calls():
    source = b'''import { util } from "./util";
export function Card({ title }) {
  return <Button label={util(title)} />;
}
export const Panel = () => <Card title="x" />;
'''
    parsed = parse_file("web/Card.jsx", source)
    kinds = {node.id: node.kind for node in parsed.nodes}
    assert kinds["web/Card.jsx::Card"] is NodeKind.FUNCTION
    assert kinds["web/Card.jsx::Panel"] is NodeKind.FUNCTION
    calls = {
        (edge.source_id, edge.target_ref)
        for edge in parsed.edges
        if edge.kind is EdgeKind.CALLS
    }
    assert ("web/Card.jsx::Card", "Button") in calls


def test_go_nodes_receiver_interface_and_imports():
    source = b'''package pkg

import (
    "fmt"
    bar "example.com/x/bar"
)

// Service does things.
type Service struct {
    Base
    Name string
}

type Runner interface {
    Run(x int) error
}

// Run executes.
func (s *Service) Run(x int) error {
    fmt.Println(bar.F())
    return nil
}

func helper() {
    Run(1)
}
'''
    parsed = parse_file("pkg/service.go", source)
    ids = {node.id: node for node in parsed.nodes}
    assert ids["pkg/service.go::Service"].kind is NodeKind.CLASS
    assert ids["pkg/service.go::Runner"].kind is NodeKind.INTERFACE
    method = ids["pkg/service.go::Service.Run"]
    assert method.kind is NodeKind.METHOD
    assert method.metadata["receiver"] == "Service"
    assert method.metadata["pointer_receiver"] is True
    assert "func (s *Service) Run" in method.signature

    edges = {(edge.kind, edge.source_id, edge.target_ref) for edge in parsed.edges}
    assert (EdgeKind.INHERITS, "pkg/service.go::Service", "Base") in edges
    imports = [edge for edge in parsed.edges if edge.kind is EdgeKind.IMPORTS]
    aliased = next(edge for edge in imports if edge.target_ref == "example.com/x/bar")
    assert aliased.metadata["names"][0]["alias"] == "bar"


def test_go_test_detection():
    parsed = parse_file(
        "pkg/service_test.go",
        b'package pkg\nimport "testing"\nfunc TestRun(t *testing.T) { helper() }\n',
    )
    node = next(node for node in parsed.nodes if node.name == "TestRun")
    assert node.kind is NodeKind.TEST


def test_go_metadata_for_fields_params_locals_constants_and_callbacks():
    source = b'''package pkg

import "context"

type Status string

const (
    Ready Status = "ready"
)

type Repo interface {
    Save(ctx context.Context) error
}

type Service struct {
    repo Repo
    Name string
}

func NewService(repo Repo) *Service {
    return &Service{repo: repo}
}

func (s *Service) Run(ctx context.Context) error {
    svc := NewService(s.repo)
    _ = svc
    return s.repo.Save(ctx)
}

func register(fn func(context.Context) error) {}

func setup(s *Service) {
    register(s.Run)
}
'''
    parsed = parse_file("pkg/service.go", source)
    nodes = {node.id: node for node in parsed.nodes}

    assert parsed.nodes[0].metadata["const_types"] == {"Ready": "Status"}
    service = nodes["pkg/service.go::Service"]
    assert service.metadata["fields"]["repo"] == "Repo"
    assert service.metadata["fields"]["Name"] == "string"

    run = nodes["pkg/service.go::Service.Run"]
    assert run.metadata["receiver_var"] == "s"
    assert run.metadata["param_types"]["ctx"] == "context.Context"
    assert run.metadata["local_types"]["svc"] == "Service"

    callbacks = {
        (edge.source_id, edge.target_ref)
        for edge in parsed.edges
        if edge.kind is EdgeKind.CALLS and edge.metadata.get("callback")
    }
    assert ("pkg/service.go::setup", "s.Run") in callbacks
