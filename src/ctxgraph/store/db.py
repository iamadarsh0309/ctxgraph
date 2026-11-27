"""Embedded SQLite graph store with recursive-CTE traversal queries."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

from ctxgraph import SCHEMA_VERSION, __version__
from ctxgraph.models import (
    Edge,
    EdgeKind,
    Node,
    NodeKind,
    NodeStatus,
    ParsedFile,
)
from ctxgraph.store.schema import SCHEMA_SQL


def _json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _node_from_row(row: sqlite3.Row) -> Node:
    metadata = json.loads(row["metadata"] or "{}")
    if row["is_test"]:
        metadata.setdefault("is_test", True)
    return Node(
        id=row["id"],
        kind=NodeKind(row["kind"]),
        name=row["name"],
        qualname=row["qualname"],
        file_path=row["file_path"],
        start_line=row["start_line"],
        end_line=row["end_line"],
        content_hash=row["content_hash"],
        signature=row["signature"],
        docstring=row["docstring"],
        body=row["body"],
        token_estimate=row["token_estimate"],
        signature_token_estimate=row["signature_token_estimate"],
        in_degree=row["in_degree"],
        out_degree=row["out_degree"],
        status=NodeStatus(row["status"]),
        superseded_by=row["superseded_by"],
        metadata=metadata,
    )


def _edge_from_row(row: sqlite3.Row) -> Edge:
    return Edge(
        source_id=row["source_id"],
        kind=EdgeKind(row["kind"]),
        target_id=row["target_id"],
        metadata=json.loads(row["metadata"] or "{}"),
    )


class GraphStore:
    """A thin SQLite wrapper.  One instance per process/thread is recommended."""

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=15.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.execute("PRAGMA busy_timeout = 15000")
        self.initialize()

    @classmethod
    def for_project(cls, root: str | Path) -> "GraphStore":
        return cls(Path(root) / ".ctxgraph" / "graph.db")

    @classmethod
    def db_path_for(cls, root: str | Path) -> Path:
        return Path(root) / ".ctxgraph" / "graph.db"

    def __enter__(self) -> "GraphStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    # -- schema -----------------------------------------------------------
    def initialize(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        current = int(row["value"]) if row else 0
        if current > SCHEMA_VERSION:
            raise RuntimeError(
                f"graph.db schema v{current} is newer than this ctxgraph "
                f"(v{SCHEMA_VERSION}); upgrade ctxgraph"
            )
        if current != SCHEMA_VERSION:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(SCHEMA_VERSION),),
                )
                self.conn.execute(
                    "INSERT INTO meta(key, value) VALUES('tool_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (__version__,),
                )
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.conn.commit()

    @property
    def exists(self) -> bool:
        return self.path.is_file()

    # -- metadata ---------------------------------------------------------
    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    # -- write path -------------------------------------------------------
    def sync_graph(
        self,
        parsed_files: Iterable[ParsedFile],
        nodes: Iterable[Node],
        edges: Iterable[Edge],
        *,
        file_sizes: dict[str, int] | None = None,
    ) -> None:
        """Materialize a complete graph, diffing nodes/files and rebuilding edges.

        Parsing is skipped by the pipeline via content hashes; this method keeps
        unchanged node rows in place and only deletes/upserts what changed.
        """

        parsed = list(parsed_files)
        sizes = dict(file_sizes or {})
        node_map = {node.id: node for node in nodes}
        desired_nodes = list(node_map.values())
        desired_files = {pf.file_path: pf for pf in parsed}
        now = _now()

        edge_map: dict[tuple[str, str, str], Edge] = {}
        for edge in edges:
            if edge.target_id is None:
                continue
            if edge.source_id not in node_map or edge.target_id not in node_map:
                continue
            if edge.kind is EdgeKind.CONTAINS and edge.source_id == edge.target_id:
                continue
            edge_map[(edge.source_id, edge.target_id, edge.kind.value)] = edge

        nodes_per_file: dict[str, int] = {}
        for node in desired_nodes:
            nodes_per_file[node.file_path] = nodes_per_file.get(node.file_path, 0) + 1
        file_of_node = {n.id: n.file_path for n in desired_nodes}
        edges_per_file: dict[str, int] = {}
        for edge in edge_map.values():
            source_file = file_of_node.get(edge.source_id)
            if source_file:
                edges_per_file[source_file] = edges_per_file.get(source_file, 0) + 1

        with self.conn:
            # Files that disappeared from disk.
            existing_files = {
                r["path"] for r in self.conn.execute("SELECT path FROM files")
            }
            stale_files = existing_files - set(desired_files)
            for path in stale_files:
                self.conn.execute("DELETE FROM files WHERE path = ?", (path,))

            for pf in parsed:
                self.conn.execute(
                    """
                    INSERT INTO files(path, content_hash, language, size_bytes,
                                      node_count, edge_count, indexed_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        content_hash=excluded.content_hash,
                        language=excluded.language,
                        size_bytes=excluded.size_bytes,
                        node_count=excluded.node_count,
                        edge_count=excluded.edge_count,
                        indexed_at=excluded.indexed_at,
                        payload_json=excluded.payload_json
                    """,
                    (
                        pf.file_path,
                        pf.content_hash,
                        pf.language,
                        sizes.get(pf.file_path, 0),
                        nodes_per_file.get(pf.file_path, 0),
                        edges_per_file.get(pf.file_path, 0),
                        now,
                        _json(pf.to_dict()),
                    ),
                )

            existing_ids = {
                r["id"] for r in self.conn.execute("SELECT id FROM nodes")
            }
            stale_ids = existing_ids - set(node_map)
            for chunk in _chunks(sorted(stale_ids), 400):
                placeholders = ",".join("?" for _ in chunk)
                self.conn.execute(
                    f"DELETE FROM nodes WHERE id IN ({placeholders})", chunk
                )

            self.conn.executemany(
                """
                INSERT INTO nodes(
                    id, kind, name, qualname, file_path, start_line, end_line,
                    content_hash, signature, docstring, body, token_estimate,
                    signature_token_estimate, in_degree, out_degree, status,
                    superseded_by, is_test, metadata
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind,
                    name=excluded.name,
                    qualname=excluded.qualname,
                    file_path=excluded.file_path,
                    start_line=excluded.start_line,
                    end_line=excluded.end_line,
                    content_hash=excluded.content_hash,
                    signature=excluded.signature,
                    docstring=excluded.docstring,
                    body=excluded.body,
                    token_estimate=excluded.token_estimate,
                    signature_token_estimate=excluded.signature_token_estimate,
                    status=excluded.status,
                    superseded_by=excluded.superseded_by,
                    is_test=excluded.is_test,
                    metadata=excluded.metadata
                """,
                [
                    (
                        n.id,
                        n.kind.value,
                        n.name,
                        n.qualname,
                        n.file_path,
                        n.start_line,
                        n.end_line,
                        n.content_hash,
                        n.signature,
                        n.docstring,
                        n.body,
                        n.token_estimate,
                        n.signature_token_estimate,
                        n.status.value,
                        n.superseded_by,
                        1 if n.is_test else 0,
                        _json(n.metadata),
                    )
                    for n in desired_nodes
                ],
            )

            # Edges are cheap to rebuild and this guarantees stale cross-file
            # references disappear when a symbol is renamed.
            self.conn.execute("DELETE FROM edges")
            self.conn.executemany(
                """
                INSERT OR IGNORE INTO edges(source_id, target_id, kind, metadata)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (e.source_id, e.target_id, e.kind.value, _json(e.metadata))
                    for e in edge_map.values()
                ],
            )

            self.conn.execute("UPDATE nodes SET in_degree=0, out_degree=0")
            self.conn.execute(
                """
                UPDATE nodes SET out_degree = (
                    SELECT COUNT(*) FROM edges e
                    WHERE e.source_id = nodes.id AND e.kind <> 'CONTAINS'
                )
                """
            )
            self.conn.execute(
                """
                UPDATE nodes SET in_degree = (
                    SELECT COUNT(*) FROM edges e
                    WHERE e.target_id = nodes.id AND e.kind <> 'CONTAINS'
                )
                """
            )

            stats = {
                "files": len(desired_files),
                "nodes": len(desired_nodes),
                "edges": len(edge_map),
                "last_build": now,
            }
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('build_stats', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_json(stats),),
            )
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('tool_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (__version__,),
            )

    def delete_file(self, file_path: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM files WHERE path = ?", (file_path,))
            self._recompute_degrees()

    def _recompute_degrees(self) -> None:
        self.conn.execute("UPDATE nodes SET in_degree=0, out_degree=0")
        self.conn.execute(
            "UPDATE nodes SET out_degree=(SELECT COUNT(*) FROM edges e "
            "WHERE e.source_id=nodes.id AND e.kind <> 'CONTAINS')"
        )
        self.conn.execute(
            "UPDATE nodes SET in_degree=(SELECT COUNT(*) FROM edges e "
            "WHERE e.target_id=nodes.id AND e.kind <> 'CONTAINS')"
        )

    # -- cached parse payloads -------------------------------------------
    def cached_hashes(self) -> dict[str, str]:
        return {
            row["path"]: row["content_hash"]
            for row in self.conn.execute("SELECT path, content_hash FROM files")
        }

    def load_payloads(self) -> dict[str, ParsedFile]:
        payloads: dict[str, ParsedFile] = {}
        for row in self.conn.execute(
            "SELECT path, payload_json FROM files ORDER BY path"
        ):
            raw = row["payload_json"]
            if not raw or raw == "{}":
                continue
            try:
                data = json.loads(raw)
                payloads[row["path"]] = ParsedFile.from_dict(data)
            except Exception:
                continue
        return payloads

    # -- reads ------------------------------------------------------------
    def get_node(self, node_id: str) -> Node | None:
        row = self.conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
        return _node_from_row(row) if row else None

    def get_nodes(self, node_ids: Sequence[str]) -> dict[str, Node]:
        ids = list(dict.fromkeys(node_ids))
        if not ids:
            return {}
        result: dict[str, Node] = {}
        for chunk in _chunks(ids, 400):
            placeholders = ",".join("?" for _ in chunk)
            for row in self.conn.execute(
                f"SELECT * FROM nodes WHERE id IN ({placeholders})", chunk
            ):
                result[row["id"]] = _node_from_row(row)
        return result

    def all_nodes(self) -> list[Node]:
        return [
            _node_from_row(row)
            for row in self.conn.execute(
                "SELECT * FROM nodes ORDER BY file_path, start_line, id"
            )
        ]

    def all_edges(self) -> list[Edge]:
        return [
            _edge_from_row(row)
            for row in self.conn.execute(
                "SELECT * FROM edges ORDER BY source_id, kind, target_id"
            )
        ]

    def nodes_in_file(self, file_path: str) -> list[Node]:
        return [
            _node_from_row(row)
            for row in self.conn.execute(
                "SELECT * FROM nodes WHERE file_path = ? ORDER BY start_line, id",
                (file_path,),
            )
        ]

    def files(self) -> list[dict]:
        return [
            dict(row)
            for row in self.conn.execute(
                "SELECT path, content_hash, language, size_bytes, node_count, "
                "edge_count, indexed_at FROM files ORDER BY path"
            )
        ]

    def find_file(self, target: str) -> str | None:
        value = target.replace("\\", "/").strip()
        while value.startswith("./"):
            value = value[2:]
        row = self.conn.execute(
            "SELECT id FROM nodes WHERE id = ? AND kind = 'file'", (value,)
        ).fetchone()
        if row:
            return row["id"]
        row = self.conn.execute(
            "SELECT path FROM files WHERE path = ? OR path LIKE ? "
            "ORDER BY LENGTH(path) LIMIT 1",
            (value, f"%/{value}"),
        ).fetchone()
        return row["path"] if row else None

    def find_symbols(self, query: str, limit: int = 30) -> list[Node]:
        value = query.strip()
        if not value:
            return []
        like = f"%{value}%"
        suffix = f"%::{value}"
        member_suffix = f"%.{value}"
        rows = self.conn.execute(
            """
            SELECT * FROM nodes
            WHERE id = ? OR name = ? OR qualname = ?
               OR id LIKE ? OR qualname LIKE ? OR name LIKE ?
               OR file_path = ?
            LIMIT 500
            """,
            (value, value, value, suffix, member_suffix, like, value),
        ).fetchall()
        nodes = [_node_from_row(row) for row in rows]
        q_lower = value.lower()

        def score(node: Node) -> tuple:
            value_score = 0
            if node.id == value:
                value_score = 1000
            elif node.file_path == value:
                value_score = 950
            elif node.qualname == value:
                value_score = 900
            elif node.id.endswith("::" + value):
                value_score = 860
            elif node.qualname.endswith("." + value):
                value_score = 820
            elif node.name == value:
                value_score = 780
            elif node.name.lower() == q_lower:
                value_score = 760
            elif value.lower() in node.qualname.lower():
                value_score = 500
            elif value.lower() in node.name.lower():
                value_score = 450
            if node.kind in (NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.METHOD, NodeKind.INTERFACE):
                value_score += 20
            elif node.kind is NodeKind.FILE:
                value_score -= 40
            elif node.kind is NodeKind.TEST:
                value_score += 5
            if node.status is NodeStatus.ACTIVE:
                value_score += 10
            value_score -= min(len(node.qualname), 80) // 20
            return (
                -value_score,
                0 if node.status is NodeStatus.ACTIVE else 1,
                1 if node.is_test else 0,
                len(node.qualname),
                node.file_path,
                node.start_line,
            )

        nodes.sort(key=score)
        return nodes[:limit]

    def resolve_symbol(self, query: str, limit: int = 30) -> tuple[Node | None, list[Node]]:
        matches = self.find_symbols(query, limit=limit)
        # An exact id (including a file path) is always the intended target and
        # must outrank loose file_path/name matches.
        exact = self.get_node(query.strip())
        if exact is not None:
            matches = [exact, *[node for node in matches if node.id != exact.id]]
        return (matches[0] if matches else None, matches)

    # -- traversal (recursive CTEs) --------------------------------------
    def traverse(
        self,
        start_ids: Sequence[str],
        *,
        depth: int = 2,
        direction: str = "both",
        kinds: Sequence[EdgeKind | str] | None = None,
    ) -> list[tuple[Node, int]]:
        starts = [s for s in dict.fromkeys(start_ids) if s]
        if not starts or depth <= 0:
            return []
        if direction not in {"in", "out", "both"}:
            raise ValueError("direction must be 'in', 'out' or 'both'")
        if kinds is None:
            kind_values = [k.value for k in EdgeKind if k is not EdgeKind.CONTAINS]
        else:
            kind_values = [k.value if isinstance(k, EdgeKind) else str(k) for k in kinds]
        if not kind_values:
            return []
        kind_placeholders = ",".join("?" for _ in kind_values)
        if direction == "out":
            join_clause = "e.source_id = r.id"
            next_id = "e.target_id"
        elif direction == "in":
            join_clause = "e.target_id = r.id"
            next_id = "e.source_id"
        else:
            join_clause = "(e.source_id = r.id OR e.target_id = r.id)"
            next_id = "CASE WHEN e.source_id = r.id THEN e.target_id ELSE e.source_id END"
        sql = f"""
            WITH RECURSIVE reach(id, depth) AS (
                SELECT value, 0 FROM json_each(?)
                UNION
                SELECT {next_id}, r.depth + 1
                FROM reach r
                JOIN edges e ON {join_clause}
                WHERE r.depth < ? AND e.kind IN ({kind_placeholders})
            )
            SELECT n.*, d.min_depth
            FROM nodes n
            JOIN (
                SELECT id, MIN(depth) AS min_depth
                FROM reach
                GROUP BY id
            ) d ON d.id = n.id
            ORDER BY d.min_depth, n.file_path, n.start_line
        """
        params: list = [json.dumps(starts), depth, *kind_values]
        return [
            (_node_from_row(row), int(row["min_depth"]))
            for row in self.conn.execute(sql, params)
        ]

    def outgoing_edges(
        self,
        node_ids: Sequence[str],
        kinds: Sequence[EdgeKind | str] | None = None,
    ) -> list[Edge]:
        return self._edges_for_ids(node_ids, "source_id", kinds)

    def incoming_edges(
        self,
        node_ids: Sequence[str],
        kinds: Sequence[EdgeKind | str] | None = None,
    ) -> list[Edge]:
        return self._edges_for_ids(node_ids, "target_id", kinds)

    def _edges_for_ids(
        self,
        node_ids: Sequence[str],
        column: str,
        kinds: Sequence[EdgeKind | str] | None,
    ) -> list[Edge]:
        ids = list(dict.fromkeys(node_ids))
        if not ids:
            return []
        params: list = [json.dumps(ids)]
        kind_sql = ""
        if kinds:
            values = [k.value if isinstance(k, EdgeKind) else str(k) for k in kinds]
            kind_sql = f" AND kind IN ({','.join('?' for _ in values)})"
            params.extend(values)
        sql = f"""
            SELECT * FROM edges
            WHERE {column} IN (SELECT value FROM json_each(?)){kind_sql}
            ORDER BY {column}, kind, id
        """
        return [_edge_from_row(row) for row in self.conn.execute(sql, params)]

    def edges_between(self, node_ids: Sequence[str]) -> list[Edge]:
        ids = list(dict.fromkeys(node_ids))
        if not ids:
            return []
        rows = self.conn.execute(
            """
            SELECT * FROM edges
            WHERE source_id IN (SELECT value FROM json_each(?))
              AND target_id IN (SELECT value FROM json_each(?))
            ORDER BY source_id, kind, target_id
            """,
            (json.dumps(ids), json.dumps(ids)),
        )
        return [_edge_from_row(row) for row in rows]

    def tests_for(self, node_ids: Sequence[str]) -> list[Node]:
        ids = list(dict.fromkeys(node_ids))
        if not ids:
            return []
        rows = self.conn.execute(
            """
            SELECT DISTINCT n.* FROM edges e
            JOIN nodes n ON n.id = e.source_id
            WHERE e.kind = 'TESTS'
              AND e.target_id IN (SELECT value FROM json_each(?))
            ORDER BY n.file_path, n.start_line
            """,
            (json.dumps(ids),),
        ).fetchall()
        return [_node_from_row(row) for row in rows]

    # -- audits -----------------------------------------------------------
    def cycles(
        self,
        *,
        kinds: Sequence[EdgeKind | str] = (EdgeKind.IMPORTS, EdgeKind.DEPENDS_ON),
        max_depth: int = 12,
    ) -> list[list[str]]:
        kind_values = [k.value if isinstance(k, EdgeKind) else str(k) for k in kinds]
        if not kind_values:
            return []
        kind_placeholders = ",".join("?" for _ in kind_values)
        sep = "|"
        sql = f"""
            WITH RECURSIVE walk(start, current, path, depth) AS (
                SELECT e.source_id, e.target_id,
                       ? || e.source_id || ? || e.target_id || ?, 1
                FROM edges e
                JOIN nodes s ON s.id = e.source_id
                JOIN nodes t ON t.id = e.target_id
                WHERE e.kind IN ({kind_placeholders})
                  AND s.kind = 'file' AND t.kind = 'file'
                UNION ALL
                SELECT w.start, e.target_id,
                       w.path || e.target_id || ?, w.depth + 1
                FROM walk w
                JOIN edges e ON e.source_id = w.current
                JOIN nodes t ON t.id = e.target_id
                WHERE e.kind IN ({kind_placeholders})
                  AND w.depth < ?
                  AND t.kind = 'file'
                  AND (e.target_id = w.start OR instr(w.path, ? || e.target_id || ?) = 0)
            )
            SELECT start, current, path, depth FROM walk
            WHERE current = start AND depth > 1
        """
        params = [
            sep,
            sep,
            sep,
            *kind_values,
            sep,
            *kind_values,
            max_depth,
            sep,
            sep,
        ]
        seen: set[tuple[str, ...]] = set()
        cycles: list[list[str]] = []
        for row in self.conn.execute(sql, params):
            path = row["path"].strip(sep)
            nodes = path.split(sep)
            if len(nodes) > 1 and nodes[0] == nodes[-1]:
                nodes = nodes[:-1]
            if len(nodes) < 2:
                continue
            rotations = [
                tuple(nodes[i:] + nodes[:i]) for i in range(len(nodes))
            ]
            canonical = min(rotations)
            if canonical in seen:
                continue
            seen.add(canonical)
            cycles.append(list(canonical))
        cycles.sort(key=lambda c: (c[0], len(c)))
        return cycles

    def hotspots(self, *, max_fan_out: int = 15, max_fan_in: int = 30) -> list[Node]:
        rows = self.conn.execute(
            """
            SELECT * FROM nodes
            WHERE kind NOT IN ('file', 'doc')
              AND (out_degree >= ? OR in_degree >= ?)
            ORDER BY MAX(out_degree, in_degree) DESC, file_path, start_line
            """,
            (max_fan_out, max_fan_in),
        ).fetchall()
        return [_node_from_row(row) for row in rows]

    def dead_code(
        self,
        *,
        ignore_names: Sequence[str] = (),
        ignore_patterns: Sequence[str] = (),
        include_tests: bool = False,
    ) -> list[Node]:
        ignore = set(ignore_names)
        rows = self.conn.execute(
            """
            SELECT * FROM nodes
            WHERE kind IN ('function', 'method', 'class', 'interface')
              AND status = 'active'
              AND in_degree = 0
              AND (is_test = 0 OR ?)
              AND COALESCE(json_extract(metadata, '$.abstract'), 0) = 0
              AND NOT (
                kind = 'interface' AND EXISTS (
                  SELECT 1
                  FROM edges e
                  JOIN nodes child ON child.id = e.target_id
                  WHERE e.kind = 'CONTAINS'
                    AND e.source_id = nodes.id
                    AND child.in_degree > 0
                )
              )
            ORDER BY file_path, start_line
            """,
            (1 if include_tests else 0,),
        ).fetchall()
        patterns = list(ignore_patterns)
        result: list[Node] = []
        for row in rows:
            node = _node_from_row(row)
            if node.name in ignore:
                continue
            if node.name.startswith("__") and node.name.endswith("__"):
                continue
            if any(re.search(p, node.qualname) for p in patterns):
                continue
            result.append(node)
        return result

    def deprecated_references(self) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT e.kind AS edge_kind, e.metadata AS edge_metadata,
                   s.*,
                   t.id AS target_id_alias, t.name AS target_name,
                   t.qualname AS target_qualname, t.kind AS target_kind,
                   t.status AS target_status, t.superseded_by AS target_superseded_by,
                   t.file_path AS target_file_path, t.start_line AS target_start_line
            FROM edges e
            JOIN nodes s ON s.id = e.source_id
            JOIN nodes t ON t.id = e.target_id
            WHERE t.status IN ('deprecated', 'superseded')
              AND s.status = 'active'
              AND e.kind <> 'CONTAINS'
              AND e.kind <> 'SUPERSEDES'
              AND s.id <> t.id
            ORDER BY s.file_path, s.start_line, t.file_path
            """
        ).fetchall()
        results: list[dict] = []
        for row in rows:
            source = _node_from_row(row)
            target = {
                "id": row["target_id_alias"],
                "name": row["target_name"],
                "qualname": row["target_qualname"],
                "kind": row["target_kind"],
                "status": row["target_status"],
                "superseded_by": row["target_superseded_by"],
                "file_path": row["target_file_path"],
                "start_line": row["target_start_line"],
            }
            results.append(
                {
                    "source": source,
                    "target": target,
                    "edge_kind": row["edge_kind"],
                    "metadata": json.loads(row["edge_metadata"] or "{}"),
                }
            )
        return results

    # -- stats ------------------------------------------------------------
    def stats(self) -> dict:
        def grouped(sql: str) -> dict[str, int]:
            return {row[0]: row[1] for row in self.conn.execute(sql)}

        counts = self.conn.execute(
            "SELECT (SELECT COUNT(*) FROM files) AS files, "
            "(SELECT COUNT(*) FROM nodes) AS nodes, "
            "(SELECT COUNT(*) FROM edges) AS edges"
        ).fetchone()
        build_stats_raw = self.get_meta("build_stats")
        build_stats = json.loads(build_stats_raw) if build_stats_raw else {}
        return {
            "files": counts["files"],
            "nodes": counts["nodes"],
            "edges": counts["edges"],
            "nodes_by_kind": grouped("SELECT kind, COUNT(*) FROM nodes GROUP BY kind"),
            "nodes_by_status": grouped(
                "SELECT status, COUNT(*) FROM nodes GROUP BY status"
            ),
            "edges_by_kind": grouped("SELECT kind, COUNT(*) FROM edges GROUP BY kind"),
            "languages": grouped(
                "SELECT language, COUNT(*) FROM files GROUP BY language"
            ),
            "test_nodes": self.conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE is_test = 1"
            ).fetchone()[0],
            "deprecated_nodes": self.conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE status IN ('deprecated','superseded')"
            ).fetchone()[0],
            "built_at": build_stats.get("last_build"),
            "tool_version": self.get_meta("tool_version", __version__),
            "schema_version": SCHEMA_VERSION,
        }


def _chunks(values: list, size: int):
    for i in range(0, len(values), size):
        yield values[i : i + size]
