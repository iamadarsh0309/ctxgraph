"""Build and watch orchestration for a project directory."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from ctxgraph import SCHEMA_VERSION, __version__
from ctxgraph.audit import run_audit
from ctxgraph.config import ensure_default_rules, load_rules
from ctxgraph.discovery import build_ignore_spec, discover_files
from ctxgraph.models import ParsedFile
from ctxgraph.parser import get_adapter, parse_file
from ctxgraph.parser.common import sha256_bytes
from ctxgraph.resolution import Resolver
from ctxgraph.retrieval import write_repo_map
from ctxgraph.store import GraphStore


@dataclass(slots=True)
class BuildResult:
    root: Path
    files_total: int = 0
    files_parsed: int = 0
    files_unchanged: int = 0
    files_removed: int = 0
    files_failed: int = 0
    nodes: int = 0
    edges: int = 0
    duration_seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)
    parse_errors: list[str] = field(default_factory=list)
    resolution_stats: dict = field(default_factory=dict)
    repo_map_path: Path | None = None
    metadata_path: Path | None = None
    db_path: Path | None = None

    @property
    def files_indexed(self) -> int:
        return self.files_total - self.files_failed

    def summary_line(self) -> str:
        summary = (
            f"Indexed {self.files_indexed} files "
            f"({self.files_parsed} parsed, {self.files_unchanged} unchanged"
        )
        if self.files_removed:
            summary += f", {self.files_removed} removed"
        if self.files_failed:
            summary += f", {self.files_failed} failed"
        summary += f") · {self.nodes} nodes · {self.edges} edges · {self.duration_seconds:.2f}s"
        return summary


def _metadata_payload(
    result: BuildResult,
    store: GraphStore,
    repo_map_path: Path,
    audit_summary: dict,
) -> dict:
    stats = store.stats()
    return {
        "tool": "ctxgraph",
        "version": __version__,
        "schema_version": SCHEMA_VERSION,
        "graph_db": "graph.db",
        "repo_map": repo_map_path.name,
        "files": stats["files"],
        "nodes": stats["nodes"],
        "edges": stats["edges"],
        "languages": stats["languages"],
        "nodes_by_kind": stats["nodes_by_kind"],
        "nodes_by_status": stats["nodes_by_status"],
        "edges_by_kind": stats["edges_by_kind"],
        "test_nodes": stats["test_nodes"],
        "deprecated_nodes": stats["deprecated_nodes"],
        "parse": {
            "parsed": result.files_parsed,
            "unchanged": result.files_unchanged,
            "failed": result.files_failed,
            "removed": result.files_removed,
        },
        "resolution": result.resolution_stats,
        "audit": audit_summary,
        "warnings": result.warnings[:100],
        "parse_errors": result.parse_errors[:100],
    }


def build_project(root: str | Path, *, force: bool = False) -> BuildResult:
    """Build or incrementally refresh a project's context graph."""

    started = time.perf_counter()
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise FileNotFoundError(f"project path does not exist: {root_path}")
    ctx_dir = root_path / ".ctxgraph"
    ctx_dir.mkdir(parents=True, exist_ok=True)
    ensure_default_rules(root_path)
    rules = load_rules(root_path)

    result = BuildResult(root=root_path, warnings=list(rules.errors))
    discovered, warnings = discover_files(root_path, rules)
    result.warnings.extend(warnings)
    result.files_total = len(discovered)

    store = GraphStore.for_project(root_path)
    try:
        cached_hashes = store.cached_hashes()
        cached_payloads = store.load_payloads()
        payloads: dict[str, ParsedFile] = {}
        file_sizes: dict[str, int] = {}

        for item in discovered:
            try:
                source = item.abs_path.read_bytes()
            except OSError as exc:
                result.files_failed += 1
                result.parse_errors.append(f"{item.rel_path}: {exc}")
                continue
            content_hash = sha256_bytes(source)
            cached = cached_payloads.get(item.rel_path)
            if (
                not force
                and cached_hashes.get(item.rel_path) == content_hash
                and cached is not None
                and cached.content_hash == content_hash
            ):
                payloads[item.rel_path] = cached
                file_sizes[item.rel_path] = len(source)
                result.files_unchanged += 1
                continue
            try:
                payload = parse_file(item.rel_path, source)
            except Exception as exc:  # a single bad file must not kill a build
                result.files_failed += 1
                result.parse_errors.append(f"{item.rel_path}: {exc}")
                continue
            payloads[item.rel_path] = payload
            file_sizes[item.rel_path] = len(source)
            result.files_parsed += 1
            if payload.errors:
                result.warnings.extend(
                    f"{item.rel_path}: {error}" for error in payload.errors
                )

        result.files_removed = len(set(cached_hashes) - set(payloads))
        resolver = Resolver(payloads, rules, root_path)
        resolution = resolver.run()
        result.warnings.extend(resolution.warnings)
        result.resolution_stats = dict(resolution.stats)

        store.sync_graph(
            payloads.values(),
            resolution.nodes,
            resolution.edges,
            file_sizes=file_sizes,
        )
        repo_map_path = write_repo_map(store, ctx_dir / "repo_map.md")
        audit_report = run_audit(store, rules)
        audit_summary = {
            "cycles": audit_report.cycles,
            "hotspot_count": len(audit_report.hotspots),
            "dead_code_count": len(audit_report.dead_code),
            "deprecated_reference_count": len(
                audit_report.deprecated_references
            ),
            "top_hotspots": [
                {
                    "id": item.node.id,
                    "in_degree": item.node.in_degree,
                    "out_degree": item.node.out_degree,
                    "reasons": item.reasons,
                }
                for item in audit_report.hotspots[:25]
            ],
        }
        metadata_path = ctx_dir / "metadata.json"
        metadata_path.write_text(
            json.dumps(
                _metadata_payload(result, store, repo_map_path, audit_summary),
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        store.set_meta("last_build_metadata", metadata_path.name)
        stats = store.stats()
        result.nodes = stats["nodes"]
        result.edges = stats["edges"]
        result.repo_map_path = repo_map_path
        result.metadata_path = metadata_path
        result.db_path = store.path
    finally:
        store.close()

    result.duration_seconds = time.perf_counter() - started
    return result


class _ProjectEventHandler(FileSystemEventHandler):
    def __init__(self, root: Path, ignore_spec, on_rebuild):
        super().__init__()
        self.root = root
        self.ignore_spec = ignore_spec
        self.on_rebuild = on_rebuild
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()

    def _relative(self, raw_path: str) -> str | None:
        try:
            path = Path(raw_path).resolve()
            rel = path.relative_to(self.root).as_posix()
        except (ValueError, OSError):
            return None
        if rel.startswith(".ctxgraph/") or rel == ".ctxgraph":
            return None
        if rel.startswith((".git/", ".hg/", ".svn/")):
            return None
        return rel

    def _relevant(self, raw_path: str, *, is_directory: bool) -> bool:
        rel = self._relative(raw_path)
        if rel is None:
            return False
        if is_directory:
            return False
        if get_adapter(rel) is None:
            return False
        return not self.ignore_spec.match_file(rel)

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type not in {"created", "modified", "deleted", "moved"}:
            return
        paths = [event.src_path]
        destination = getattr(event, "dest_path", None)
        if destination:
            paths.append(destination)
        if not any(
            self._relevant(path, is_directory=event.is_directory) for path in paths
        ):
            return
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(0.25, self._rebuild)
            self._timer.daemon = True
            self._timer.start()

    def _rebuild(self) -> None:
        with self._build_lock:
            try:
                result = build_project(self.root)
            except Exception as exc:  # keep watching even if one build fails
                print(f"watch: rebuild failed: {exc}", flush=True)
                return
            self.on_rebuild(result)

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None


def watch_project(
    root: str | Path,
    *,
    on_build=None,
) -> int:
    """Build once, then rebuild incrementally while files change.

    Returns only when interrupted (KeyboardInterrupt) or the observer stops.
    """

    root_path = Path(root).resolve()
    rules = load_rules(root_path)
    spec = build_ignore_spec(root_path, rules)

    def report(result: BuildResult) -> None:
        if on_build is not None:
            on_build(result)
        else:
            print(result.summary_line(), flush=True)

    initial = build_project(root_path)
    report(initial)
    print(f"watch: watching {root_path} for changes (Ctrl+C to stop)", flush=True)

    handler = _ProjectEventHandler(root_path, spec, report)
    observer = Observer()
    observer.schedule(handler, str(root_path), recursive=True)
    observer.start()
    try:
        while observer.is_alive():
            observer.join(timeout=0.5)
    except KeyboardInterrupt:
        print("\nwatch: stopping", flush=True)
    finally:
        handler.cancel()
        observer.stop()
        observer.join(timeout=5)
    return 0
