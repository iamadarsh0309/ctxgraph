"""Token-budgeted retrieval, skeleton, and blast-radius tests."""

from __future__ import annotations

from pathlib import Path

from ctxgraph.retrieval import (
    build_context,
    build_repo_map,
    compute_blast_radius,
)
from ctxgraph.store import GraphStore


def test_query_returns_full_target_tests_and_signature_neighbors(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        result = build_context(store, "top", depth=2, budget=4000)
        data = result.to_dict()

    assert result.target is not None
    assert result.target.id == "app/top.py::top"
    assert result.target_entry is not None
    assert "return middle(x)" in result.target_entry.node.body
    assert [entry.node.id for entry in result.tests] == [
        "tests/test_top.py::test_top"
    ]
    callees = {entry.node.id: entry.depth for entry in result.callees}
    assert callees["app/middle.py::middle"] == 1
    assert callees["app/core.py::leaf"] == 2
    assert all(entry.mode == "signature" for entry in result.callees)
    assert all(entry.mode == "signature" for entry in result.callers)
    assert data["target"]["body"]
    assert all("body" not in entry for entry in data["callees"])
    assert data["tests"][0]["body"]
    assert result.used_tokens <= result.budget


def test_query_budget_trims_optional_entries(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        result = build_context(store, "top", depth=2, budget=150)
    assert result.target is not None
    assert result.used_tokens <= result.budget
    assert result.omitted
    assert result.callees == []
    assert result.callers == []


def test_query_excludes_deprecated_unless_requested(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        excluded = build_context(store, "old_api", depth=1, budget=4000)
        included = build_context(
            store, "old_api", depth=1, budget=4000, include_deprecated=True
        )
    assert excluded.target is None
    assert excluded.notes
    assert included.target is not None
    assert included.target.id == "app/legacy.py::old_api"
    assert included.target.status.value == "deprecated"


def test_query_hides_deprecated_callees_by_default(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        result = build_context(store, "active_call", depth=1, budget=4000)
        with_deprecated = build_context(
            store,
            "active_call",
            depth=1,
            budget=4000,
            include_deprecated=True,
        )
    assert all(entry.node.id != "app/legacy.py::old_api" for entry in result.callees)
    assert any(
        entry.node.id == "app/legacy.py::old_api"
        for entry in with_deprecated.callees
    )


def test_blast_radius_reverse_calls_and_exact_tests(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        result = compute_blast_radius(store, "leaf", depth=3)
    assert result.target is not None
    assert result.target.id == "app/core.py::leaf"
    impacted = {item.node.id: item.depth for item in result.impacted_symbols}
    assert impacted["app/middle.py::middle"] == 1
    assert impacted["app/top.py::top"] == 2
    assert "tests/test_top.py::test_top" in {node.id for node in result.tests}
    assert any(
        item.node.id == "app/middle.py" for item in result.impacted_files
    )


def test_blast_radius_accepts_file_targets(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        result = compute_blast_radius(store, "app/core.py", depth=2)
    assert result.target is not None
    assert result.target.id == "app/core.py"
    assert any(
        item.node.id == "app/middle.py" for item in result.impacted_files
    )
    assert result.target.id not in {
        item.node.id for item in result.impacted_symbols
    }
    assert not any("No reverse" in note for note in result.notes)


def test_repo_skeleton_is_stable(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        one = build_repo_map(store)
        two = build_repo_map(store)
    assert one == two
    assert "def middle(x: int) -> int:" in one
    assert "return leaf(x)" not in one
