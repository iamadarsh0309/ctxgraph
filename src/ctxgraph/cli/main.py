"""Command-line interface for ctxgraph."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ctxgraph import __version__
from ctxgraph.audit import run_audit
from ctxgraph.config import load_rules
from ctxgraph.pipeline import BuildResult, build_project, watch_project
from ctxgraph.retrieval import build_context, compute_blast_radius
from ctxgraph.store import GraphStore


def _add_path(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--path",
        default=".",
        metavar="DIR",
        help="project directory (default: current directory)",
    )


def _add_format(parser: argparse.ArgumentParser, default: str = "md") -> None:
    parser.add_argument(
        "--format",
        choices=("md", "json"),
        default=default,
        help=f"output format (default: {default})",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ctxgraph",
        description="Local-first codebase context graph and MCP server.",
    )
    parser.add_argument("--version", action="version", version=f"ctxgraph {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser(
        "build", help="index a project and generate the context graph"
    )
    _add_path(build)
    build.add_argument(
        "--force",
        action="store_true",
        help="reparse every file even when its SHA-256 hash is unchanged",
    )

    watch = subparsers.add_parser(
        "watch", help="watch a project and incrementally re-index changed files"
    )
    _add_path(watch)

    query = subparsers.add_parser(
        "query", help="return a token-budgeted context subgraph for a symbol"
    )
    query.add_argument("symbol", help="symbol name, qualname, id, or file path")
    query.add_argument("--depth", type=int, default=2, help="caller/callee hops (default: 2)")
    query.add_argument(
        "--budget", type=int, default=4000, help="token budget (default: 4000)"
    )
    query.add_argument(
        "--include-deprecated",
        action="store_true",
        help="include deprecated and superseded nodes",
    )
    _add_format(query)
    _add_path(query)

    blast = subparsers.add_parser(
        "blast-radius", help="reverse CALLS/IMPORTS/DEPENDS_ON impact analysis"
    )
    blast.add_argument("target", help="symbol or file path")
    blast.add_argument("--depth", type=int, default=3, help="traversal depth (default: 3)")
    _add_format(blast)
    _add_path(blast)

    audit = subparsers.add_parser(
        "audit", help="report cycles, hotspots, dead code, and deprecated references"
    )
    _add_format(audit)
    audit.add_argument("--max-fan-out", type=int, default=None)
    audit.add_argument("--max-fan-in", type=int, default=None)
    audit.add_argument(
        "--include-tests", action="store_true", default=None, help="include tests in dead-code checks"
    )
    _add_path(audit)

    serve = subparsers.add_parser(
        "serve-mcp", help="serve the graph over the Model Context Protocol (stdio)"
    )
    _add_path(serve)
    return parser


def _require_graph(root: Path) -> bool:
    if GraphStore.db_path_for(root).is_file():
        return True
    print(
        f"No ctxgraph index found at {GraphStore.db_path_for(root)}. "
        "Run `ctxgraph build` first.",
        file=sys.stderr,
    )
    return False


def _print_build_result(result: BuildResult) -> None:
    print(result.summary_line())
    if result.repo_map_path is not None:
        print(f"Repo map: {result.repo_map_path}")
    if result.metadata_path is not None:
        print(f"Metadata: {result.metadata_path}")
    for warning in result.warnings[:10]:
        print(f"warning: {warning}", file=sys.stderr)
    if len(result.warnings) > 10:
        print(
            f"warning: {len(result.warnings) - 10} additional warnings suppressed",
            file=sys.stderr,
        )


def _cmd_build(args: argparse.Namespace) -> int:
    result = build_project(Path(args.path), force=args.force)
    _print_build_result(result)
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    return watch_project(Path(args.path), on_build=_print_build_result)


def _cmd_query(args: argparse.Namespace) -> int:
    root = Path(args.path)
    if not _require_graph(root):
        return 1
    with GraphStore.for_project(root) as store:
        result = build_context(
            store,
            args.symbol,
            depth=args.depth,
            budget=args.budget,
            include_deprecated=args.include_deprecated,
        )
    if result.target is None:
        print(f"No active symbol found for {args.symbol!r}.", file=sys.stderr)
        for note in result.notes:
            print(note, file=sys.stderr)
        for node in result.matches[:10]:
            print(
                f"  {node.id}  ({node.kind.value}, {node.file_path}:{node.start_line})",
                file=sys.stderr,
            )
        return 1
    if args.format == "json":
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(result.render_markdown(), end="")
    return 0


def _cmd_blast_radius(args: argparse.Namespace) -> int:
    root = Path(args.path)
    if not _require_graph(root):
        return 1
    with GraphStore.for_project(root) as store:
        result = compute_blast_radius(store, args.target, depth=args.depth)
    if result.target is None:
        print(f"No symbol or file found for {args.target!r}.", file=sys.stderr)
        for node in result.matches[:10]:
            print(
                f"  {node.id}  ({node.kind.value}, {node.file_path}:{node.start_line})",
                file=sys.stderr,
            )
        return 1
    if args.format == "json":
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(result.render_markdown(), end="")
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    root = Path(args.path)
    if not _require_graph(root):
        return 1
    rules = load_rules(root)
    with GraphStore.for_project(root) as store:
        report = run_audit(
            store,
            rules,
            max_fan_out=args.max_fan_out,
            max_fan_in=args.max_fan_in,
            include_tests=args.include_tests,
        )
    if args.format == "json":
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(report.render_markdown(), end="")
    return 0


def _cmd_serve_mcp(args: argparse.Namespace) -> int:
    root = Path(args.path).resolve()
    if not _require_graph(root):
        return 1
    from ctxgraph.mcp.server import run_server

    run_server(root)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            return _cmd_build(args)
        if args.command == "watch":
            return _cmd_watch(args)
        if args.command == "query":
            return _cmd_query(args)
        if args.command == "blast-radius":
            return _cmd_blast_radius(args)
        if args.command == "audit":
            return _cmd_audit(args)
        if args.command == "serve-mcp":
            return _cmd_serve_mcp(args)
        parser.error(f"unknown command: {args.command}")
        return 2
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # user-facing failure, not a traceback
        print(f"error: {exc}", file=sys.stderr)
        return 1


__all__ = ["main"]
