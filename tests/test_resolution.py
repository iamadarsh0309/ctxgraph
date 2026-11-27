"""Cross-file resolution tests."""

from __future__ import annotations

from pathlib import Path

from ctxgraph.config import Rules
from ctxgraph.models import EdgeKind
from ctxgraph.parser import parse_file
from ctxgraph.resolution import Resolver
from ctxgraph.store import GraphStore


def _resolve(files: dict[str, bytes]):
    payloads = {path: parse_file(path, source) for path, source in files.items()}
    return Resolver(payloads, Rules(), Path(".")).run()


def test_typescript_default_import_uses_local_binding():
    resolution = _resolve(
        {
            "web/default.ts": b"export class Panel {}\n",
            "web/consumer.ts": (
                b'import Widget from "./default";\n'
                b"export function useWidget() { return new Widget(); }\n"
            ),
        }
    )
    call = next(
        edge
        for edge in resolution.edges
        if edge.source_id == "web/consumer.ts::useWidget"
        and edge.kind is EdgeKind.CALLS
    )
    assert call.target_id == "web/default.ts::Panel"
    assert call.metadata["strategy"] == "default-import"
    assert call.metadata["confidence"] >= 0.8


def test_new_expression_member_call_resolves_same_file_class_method():
    resolution = _resolve(
        {
            "web/api.ts": (
                b"export class Api { run() { return 1; } }\n"
                b"export function fn() { new Api().run(); }\n"
            )
        }
    )
    calls = {
        (edge.source_id, edge.target_id, edge.metadata.get("strategy"))
        for edge in resolution.edges
        if edge.kind is EdgeKind.CALLS
    }
    assert (
        "web/api.ts::fn",
        "web/api.ts::Api.run",
        "same-file-class-method",
    ) in calls
    assert ("web/api.ts::fn", "web/api.ts::Api", "same-file") in calls


def test_unknown_receiver_does_not_resolve_to_unrelated_unique_method():
    resolution = _resolve(
        {
            "app/check.py": (
                b"from pathlib import Path\n"
                b"\n"
                b"class Cache:\n"
                b"    def exists(self) -> bool:\n"
                b"        return True\n"
                b"\n"
                b"def ensure(path: Path) -> None:\n"
                b"    if not path.exists():\n"
                b"        path.mkdir()\n"
            )
        }
    )
    calls = {
        (edge.source_id, edge.target_id)
        for edge in resolution.edges
        if edge.kind is EdgeKind.CALLS
    }
    assert ("app/check.py::ensure", "app/check.py::Cache.exists") not in calls


def test_self_call_resolves_inherited_method_from_base():
    resolution = _resolve(
        {
            "app/service.py": (
                b"class Base:\n"
                b"    def save(self) -> str:\n"
                b"        return 'saved'\n"
                b"\n"
                b"class Service(Base):\n"
                b"    def run(self) -> str:\n"
                b"        return self.save()\n"
            )
        }
    )
    calls = {
        (edge.source_id, edge.target_id, edge.metadata.get("strategy"))
        for edge in resolution.edges
        if edge.kind is EdgeKind.CALLS
    }
    assert (
        "app/service.py::Service.run",
        "app/service.py::Base.save",
        "self.method",
    ) in calls


def test_python_package_reexport_resolves_class_and_method_call():
    resolution = _resolve(
        {
            "pkg/__init__.py": b"from .impl import Client\n",
            "pkg/impl.py": (
                b"class Client:\n"
                b"    def run(self) -> int:\n"
                b"        return 1\n"
            ),
            "app/use.py": (
                b"from pkg import Client\n"
                b"\n"
                b"def go() -> int:\n"
                b"    return Client().run()\n"
            ),
        }
    )
    calls = {
        (edge.source_id, edge.target_id, edge.metadata.get("strategy"))
        for edge in resolution.edges
        if edge.kind is EdgeKind.CALLS
    }
    assert ("app/use.py::go", "pkg/impl.py::Client", "imported-symbol") in calls
    assert (
        "app/use.py::go",
        "pkg/impl.py::Client.run",
        "imported-class-method",
    ) in calls


def test_go_receivers_fields_callbacks_and_interface_dispatch():
    resolution = _resolve(
        {
            "service/service.go": b"""package service

import "context"

type Repository interface {
    Save(ctx context.Context) error
}

type Service struct {
    repo Repository
}

func NewService(repo Repository) *Service {
    return &Service{repo: repo}
}

func (s *Service) Run(ctx context.Context) error {
    return s.repo.Save(ctx)
}
""",
            "service/service_test.go": b"""package service

import (
    "context"
    "testing"
)

type mockRepo struct{}

func (m *mockRepo) Save(ctx context.Context) error { return nil }

type helper struct{}

func (h *helper) Save(ctx context.Context) error { return nil }

func newHelper() *helper { return &helper{} }

func TestRun(t *testing.T) {
    svc := NewService(&mockRepo{})
    _ = svc.Run(context.Background())
}

func TestHelper(t *testing.T) {
    h := newHelper()
    _ = h.Save(context.Background())
}
""",
            "repository/repo.go": b"""package repository

import (
    "context"

    "example.com/demo/service"
)

type Repository struct{}

func (r *Repository) Save(ctx context.Context) error { return nil }

var _ service.Repository = (*Repository)(nil)
""",
            "handler/handler.go": b"""package handler

import (
    "context"

    "example.com/demo/service"
)

type Handler struct {
    svc *service.Service
}

func NewHandler(svc *service.Service) *Handler {
    return &Handler{svc: svc}
}

func (h *Handler) Run(ctx context.Context) error {
    return h.svc.Run(ctx)
}
""",
            "handler/router.go": b"""package handler

import "context"

func register(fn func(context.Context) error) {}

func NewRouter(h *Handler) {
    register(h.Run)
}
""",
        }
    )
    calls = {
        (edge.source_id, edge.target_id, edge.metadata.get("strategy"))
        for edge in resolution.edges
        if edge.kind is EdgeKind.CALLS
    }
    assert (
        "service/service.go::Service.Run",
        "service/service.go::Repository.Save",
        "go-receiver",
    ) in calls
    assert (
        "service/service.go::Service.Run",
        "repository/repo.go::Repository.Save",
        "go-interface-dispatch",
    ) in calls
    assert (
        "handler/handler.go::Handler.Run",
        "service/service.go::Service.Run",
        "go-receiver",
    ) in calls
    assert (
        "handler/router.go::NewRouter",
        "handler/handler.go::Handler.Run",
        "go-receiver",
    ) in calls
    # Production code must not dispatch into test-only implementations.
    assert not any(
        source == "service/service.go::Service.Run"
        and target.startswith("service/service_test.go::")
        for source, target, _ in calls
    )
    # Test calls resolve through constructor-inferred local types.
    assert (
        "service/service_test.go::TestRun",
        "service/service.go::Service.Run",
        "go-receiver",
    ) in calls
    # Unexported constructor names infer the unexported type (``newHelper``
    # returns ``*helper``, not ``*Helper``).
    assert (
        "service/service_test.go::TestHelper",
        "service/service_test.go::helper.Save",
        "go-receiver",
    ) in calls


def test_python_relative_imports_calls_tests_and_deprecations(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        edges = {
            (edge.source_id, edge.target_id, edge.kind)
            for edge in store.all_edges()
        }
        assert (
            "app/middle.py::middle",
            "app/core.py::leaf",
            EdgeKind.CALLS,
        ) in edges
        assert (
            "app/top.py::top",
            "app/middle.py::middle",
            EdgeKind.CALLS,
        ) in edges
        assert (
            "app/middle.py::boot",
            "app/core.py::Engine.start",
            EdgeKind.CALLS,
        ) in edges
        assert (
            "tests/test_top.py::test_top",
            "app/top.py::top",
            EdgeKind.TESTS,
        ) in edges
        assert (
            "app/use_legacy.py::active_call",
            "app/legacy.py::old_api",
            EdgeKind.CALLS,
        ) in edges
        assert (
            "app/middle.py",
            "app/core.py",
            EdgeKind.IMPORTS,
        ) in edges
        assert (
            "app/top.py",
            "app/middle.py",
            EdgeKind.DEPENDS_ON,
        ) in edges

        deprecated = store.get_node("app/legacy.py::old_api")
        assert deprecated is not None
        assert deprecated.status.value == "deprecated"
        references = store.deprecated_references()
        assert any(
            reference["source"].id == "app/use_legacy.py::active_call"
            and reference["target"]["id"] == "app/legacy.py::old_api"
            for reference in references
        )
