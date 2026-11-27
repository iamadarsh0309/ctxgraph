"""MCP server surface tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

from ctxgraph.mcp.server import create_server


def _run(coro):
    return asyncio.run(coro)


def test_mcp_exposes_exactly_four_tools(built_repo: Path):
    server = create_server(built_repo)
    tools = _run(server.list_tools())
    assert [tool.name for tool in tools] == [
        "get_repo_skeleton",
        "get_symbol_context",
        "get_blast_radius",
        "audit_changes",
    ]


def test_mcp_tool_results(built_repo: Path):
    server = create_server(built_repo)
    skeleton = _run(server.call_tool("get_repo_skeleton", {}))
    assert "# ctxgraph repository map" in skeleton.content[0].text
    assert "def top(x: int) -> int:" in skeleton.content[0].text

    context = _run(
        server.call_tool(
            "get_symbol_context",
            {"symbol": "top", "depth": 2, "token_budget": 4000},
        )
    )
    text = context.content[0].text
    assert "app/top.py::top" in text
    assert "## Direct tests" in text
    assert "## Callees" in text

    blast = _run(
        server.call_tool("get_blast_radius", {"target": "leaf", "depth": 3})
    )
    assert "Tests to run" in blast.content[0].text

    change_audit = _run(
        server.call_tool("audit_changes", {"modified": ["app/top.py"]})
    )
    assert "ctxgraph change audit" in change_audit.content[0].text

    full_audit = _run(server.call_tool("audit_changes", {}))
    assert "ctxgraph audit" in full_audit.content[0].text


def test_mcp_missing_index_message(tmp_path: Path):
    server = create_server(tmp_path)
    result = _run(server.call_tool("get_repo_skeleton", {}))
    assert "ctxgraph build" in result.content[0].text
