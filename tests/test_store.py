"""SQLite store, traversal, incremental build, and skeleton tests."""

from __future__ import annotations

from pathlib import Path

from ctxgraph.audit import run_audit
from ctxgraph.config import load_rules
from ctxgraph.models import EdgeKind, NodeStatus
from ctxgraph.pipeline import build_project
from ctxgraph.retrieval import build_repo_map
from ctxgraph.store import GraphStore


def test_build_generates_expected_outputs(built_repo: Path):
    ctx = built_repo / ".ctxgraph"
    assert (ctx / "graph.db").is_file()
    assert (ctx / "repo_map.md").is_file()
    assert (ctx / "metadata.json").is_file()
    assert (ctx / "rules.yaml").is_file()
    with GraphStore.for_project(built_repo) as store:
        files = {row["path"] for row in store.files()}
        assert "app/core.py" in files
        assert "web/api.ts" in files
        assert "pkg/helper.go" in files
        assert "ignored_git.py" not in files
        assert "ignored_ctx.py" not in files
        assert "node_modules/ignored.js" not in files
        stats = store.stats()
        assert stats["nodes"] > 20
        assert stats["edges"] > 20
        assert stats["languages"]["python"] >= 9
        assert stats["nodes_by_kind"]["test"] >= 3
        assert stats["edges_by_kind"]["CONTAINS"] > 0
        contains = {
            (edge.source_id, edge.target_id)
            for edge in store.all_edges()
            if edge.kind is EdgeKind.CONTAINS
        }
        assert ("app/core.py", "app/core.py::Engine") in contains
        assert ("app/core.py::Engine", "app/core.py::Engine.start") in contains


def test_edge_metadata_includes_confidence_and_lines(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        edges = store.all_edges()
    by_kind: dict[EdgeKind, list] = {}
    for edge in edges:
        by_kind.setdefault(edge.kind, []).append(edge)
    for kind in (
        EdgeKind.CONTAINS,
        EdgeKind.IMPORTS,
        EdgeKind.CALLS,
        EdgeKind.TESTS,
        EdgeKind.DEPENDS_ON,
    ):
        assert kind in by_kind
        assert any("confidence" in edge.metadata for edge in by_kind[kind])
    assert any("line" in edge.metadata for edge in by_kind[EdgeKind.CONTAINS])
    assert any("line" in edge.metadata for edge in by_kind[EdgeKind.IMPORTS])
    assert any("line" in edge.metadata for edge in by_kind[EdgeKind.CALLS])
    assert any("line" in edge.metadata for edge in by_kind[EdgeKind.TESTS])


def test_recursive_cte_multi_hop_calls(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        traversal = store.traverse(
            ["app/top.py::top"],
            depth=2,
            direction="out",
            kinds=[EdgeKind.CALLS],
        )
        depths = {node.id: depth for node, depth in traversal}
        assert depths["app/top.py::top"] == 0
        assert depths["app/middle.py::middle"] == 1
        assert depths["app/core.py::leaf"] == 2


def test_cycles_dead_code_and_hotspots(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        cycles = store.cycles()
        assert any(set(cycle) == {"app/cycle_a.py", "app/cycle_b.py"} for cycle in cycles)
        dead = {node.qualname for node in store.dead_code()}
        assert "dead_function" in dead
        assert "unused" in dead
        assert "top" not in dead
        hotspots = store.hotspots(max_fan_out=1, max_fan_in=100)
        assert hotspots


def test_incremental_build_skips_unchanged_and_removes_deleted(
    sample_repo: Path,
):
    first = build_project(sample_repo)
    assert first.files_parsed == first.files_total
    second = build_project(sample_repo)
    assert second.files_parsed == 0
    assert second.files_unchanged == second.files_total

    changed = sample_repo / "app" / "core.py"
    changed.write_text(
        changed.read_text(encoding="utf-8")
        + "\ndef extra() -> int:\n    return 2\n",
        encoding="utf-8",
    )
    third = build_project(sample_repo)
    assert third.files_parsed == 1
    assert third.files_unchanged == third.files_total - 1
    with GraphStore.for_project(sample_repo) as store:
        assert store.get_node("app/core.py::extra") is not None

    (sample_repo / "app" / "legacy.py").unlink()
    fourth = build_project(sample_repo)
    assert fourth.files_removed >= 1
    with GraphStore.for_project(sample_repo) as store:
        assert store.get_node("app/legacy.py") is None
        assert store.get_node("app/legacy.py::old_api") is None


def test_rules_can_mark_superseded_and_create_supersedes_edge(
    sample_repo: Path,
):
    rules_dir = sample_repo / ".ctxgraph"
    rules_dir.mkdir()
    (rules_dir / "rules.yaml").write_text(
        """
status:
  "app/middle.py::middle":
    status: superseded
    superseded_by: "app/top.py::top"
""",
        encoding="utf-8",
    )
    build_project(sample_repo)
    with GraphStore.for_project(sample_repo) as store:
        middle = store.get_node("app/middle.py::middle")
        assert middle is not None
        assert middle.status is NodeStatus.SUPERSEDED
        assert middle.superseded_by == "app/top.py::top"
        edges = store.all_edges()
        assert any(
            edge.kind is EdgeKind.SUPERSEDES
            and edge.source_id == "app/top.py::top"
            and edge.target_id == "app/middle.py::middle"
            and edge.metadata.get("confidence") == 1.0
            for edge in edges
        )


def test_rules_status_is_not_baked_into_parser_cache(sample_repo: Path):
    rules_dir = sample_repo / ".ctxgraph"
    rules_dir.mkdir()
    rules_path = rules_dir / "rules.yaml"
    rules_path.write_text(
        'status:\n  "app/top.py::top": superseded\n', encoding="utf-8"
    )
    build_project(sample_repo)
    with GraphStore.for_project(sample_repo) as store:
        assert store.get_node("app/top.py::top").status is NodeStatus.SUPERSEDED
    rules_path.unlink()
    build_project(sample_repo)
    with GraphStore.for_project(sample_repo) as store:
        assert store.get_node("app/top.py::top").status is NodeStatus.ACTIVE


def test_repo_map_is_stable_and_signature_only(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        first = build_repo_map(store)
        second = build_repo_map(store)
    assert first == second
    assert "# ctxgraph repository map" in first
    assert "def top(x: int) -> int:" in first
    assert "return middle(x)" not in first
    assert "export class Widget" in first
    assert "func Helper(x int) int" in first
    assert "202" not in first.splitlines()[2]  # no timestamp in the intro


def test_audit_query_helpers_see_architecture(built_repo: Path):
    with GraphStore.for_project(built_repo) as store:
        report = run_audit(store, load_rules(built_repo))
        assert report.cycles
        assert any(node.name == "dead_function" for node in report.dead_code)
        assert any(
            reference.target["id"] == "app/legacy.py::old_api"
            for reference in report.deprecated_references
        )


def test_dead_code_treats_called_interface_methods_and_entrypoints_as_used(
    tmp_path: Path, repo_writer
):
    root = repo_writer(
        tmp_path / "go_iface",
        {
            "go.mod": "module example.com/iface\n\ngo 1.21\n",
            "pkg/pkg.go": (
                "package pkg\n"
                "\n"
                "type Reader interface { Read() int }\n"
                "\n"
                "func Consume(r Reader) int { return r.Read() }\n"
                "\n"
                "type Boom struct{}\n"
                "\n"
                "func (b *Boom) Error() string { return \"boom\" }\n"
                "\n"
                "func init() {}\n"
            ),
        },
    )
    build_project(root)
    with GraphStore.for_project(root) as store:
        report = run_audit(store, load_rules(root))
    dead = {node.qualname for node in report.dead_code}
    assert "Reader" not in dead
    assert "Boom.Error" not in dead
    assert "init" not in dead
