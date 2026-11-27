"""CLI contract tests."""

from __future__ import annotations

import json
from pathlib import Path

from ctxgraph.cli.main import main


def _build(root: Path) -> None:
    assert main(["build", "--path", str(root)]) == 0


def test_build_prints_summary(sample_repo: Path, capsys):
    assert main(["build", "--path", str(sample_repo)]) == 0
    output = capsys.readouterr().out
    assert "Indexed" in output
    assert "nodes" in output
    assert "edges" in output
    assert (sample_repo / ".ctxgraph" / "repo_map.md").is_file()


def test_query_json_and_markdown(sample_repo: Path, capsys):
    _build(sample_repo)
    capsys.readouterr()
    assert main(
        [
            "query",
            "top",
            "--path",
            str(sample_repo),
            "--depth",
            "2",
            "--format",
            "json",
        ]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["target"]["id"] == "app/top.py::top"
    assert payload["target"]["body"]
    assert payload["tests"]
    assert all("body" not in item for item in payload["callees"])

    assert main(
        ["query", "top", "--path", str(sample_repo), "--format", "md"]
    ) == 0
    markdown = capsys.readouterr().out
    assert "# ctxgraph context: top" in markdown
    assert "## Direct tests" in markdown


def test_blast_radius_cli(sample_repo: Path, capsys):
    _build(sample_repo)
    capsys.readouterr()
    assert main(
        [
            "blast-radius",
            "leaf",
            "--path",
            str(sample_repo),
            "--format",
            "json",
        ]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["target"]["id"] == "app/core.py::leaf"
    assert payload["impacted_symbols"]
    assert any(
        item["id"] == "tests/test_top.py::test_top" for item in payload["tests"]
    )


def test_audit_cli(sample_repo: Path, capsys):
    _build(sample_repo)
    capsys.readouterr()
    assert main(["audit", "--path", str(sample_repo)]) == 0
    output = capsys.readouterr().out
    assert "Circular dependencies" in output
    assert "Potential dead code" in output

    assert main(
        ["audit", "--path", str(sample_repo), "--format", "json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["cycles"]
    assert "thresholds" in payload


def test_missing_index_returns_error(tmp_path: Path, capsys):
    assert main(["query", "anything", "--path", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert "ctxgraph build" in captured.err
