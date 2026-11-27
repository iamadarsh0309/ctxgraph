"""Audit and change-audit tests."""

from __future__ import annotations

from pathlib import Path

from ctxgraph.audit import audit_changes, run_audit
from ctxgraph.config import load_rules
from ctxgraph.store import GraphStore


def test_full_audit_finds_all_categories(built_repo: Path):
    rules = load_rules(built_repo)
    with GraphStore.for_project(built_repo) as store:
        report = run_audit(
            store, rules, max_fan_out=1, max_fan_in=1
        )
    assert any(set(cycle) == {"app/cycle_a.py", "app/cycle_b.py"} for cycle in report.cycles)
    assert report.hotspots
    assert any(node.qualname == "dead_function" for node in report.dead_code)
    assert any(
        reference.target["id"] == "app/legacy.py::old_api"
        for reference in report.deprecated_references
    )
    payload = report.to_dict()
    assert payload["stats"]["cycles"] >= 1
    assert "deprecated_references" in payload


def test_audit_changes_limits_to_modified_scope(built_repo: Path):
    rules = load_rules(built_repo)
    with GraphStore.for_project(built_repo) as store:
        changes = audit_changes(
            store, rules, ["app/top.py"], depth=3
        )
    assert changes.resolved
    assert changes.resolved[0].id == "app/top.py"
    assert any(node.qualname == "dead_function" for node in changes.dead_code)
    assert any(node.id == "tests/test_top.py::test_top" for node in changes.tests)
    assert not any(
        node.qualname == "unused" for node in changes.dead_code
    )


def test_audit_changes_reports_cycles_in_impacted_scope(built_repo: Path):
    rules = load_rules(built_repo)
    with GraphStore.for_project(built_repo) as store:
        changes = audit_changes(
            store, rules, ["app/cycle_a.py"], depth=2
        )
    assert any(
        set(cycle) == {"app/cycle_a.py", "app/cycle_b.py"}
        for cycle in changes.cycles
    )


def test_audit_changes_without_modified_runs_full_audit(built_repo: Path):
    rules = load_rules(built_repo)
    with GraphStore.for_project(built_repo) as store:
        changes = audit_changes(store, rules, [])
    assert changes.cycles
    assert changes.notes


def test_audit_changes_handles_unresolved_inputs(built_repo: Path):
    rules = load_rules(built_repo)
    with GraphStore.for_project(built_repo) as store:
        changes = audit_changes(store, rules, ["does/not/exist.py"])
    assert changes.unresolved == ["does/not/exist.py"]
    assert changes.notes
