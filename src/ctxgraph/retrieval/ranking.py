"""Deterministic ranking helpers for context subgraphs.

The graph is small (a local repository), so a compact personalized PageRank
implementation is cheaper than pulling in a numerical dependency.  Distance is
still the primary sort key: a direct caller must never be displaced by a
two-hop node with a slightly higher centrality score.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable, Mapping

from ctxgraph.models import Edge, EdgeKind, Node


def personalized_pagerank(
    node_ids: Iterable[str],
    edges: Iterable[Edge],
    seeds: Iterable[str],
    *,
    damping: float = 0.85,
    iterations: int = 20,
) -> dict[str, float]:
    """Return a deterministic personalized PageRank score per node id."""

    ids = list(dict.fromkeys(node_ids))
    if not ids:
        return {}
    seed_ids = [seed for seed in dict.fromkeys(seeds) if seed in set(ids)]
    if not seed_ids:
        return {node_id: 0.0 for node_id in ids}

    adjacency: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for edge in edges:
        if edge.target_id is None or edge.source_id not in ids or edge.target_id not in ids:
            continue
        if edge.kind in {EdgeKind.CONTAINS, EdgeKind.SUPERSEDES}:
            continue
        confidence = edge.metadata.get("confidence", 0.5)
        try:
            weight = max(0.05, min(1.0, float(confidence)))
        except (TypeError, ValueError):
            weight = 0.5
        adjacency[edge.source_id].append((edge.target_id, weight))
        adjacency[edge.target_id].append((edge.source_id, weight * 0.75))

    size = len(ids)
    seed_mass = {seed: 1.0 / len(seed_ids) for seed in seed_ids}
    scores = {node_id: 1.0 / size for node_id in ids}
    for _ in range(max(1, iterations)):
        updated = {
            node_id: (1.0 - damping) * seed_mass.get(node_id, 0.0) for node_id in ids
        }
        dangling = 0.0
        for node_id in ids:
            neighbors = adjacency.get(node_id, [])
            if not neighbors:
                dangling += scores[node_id]
                continue
            total = sum(weight for _, weight in neighbors)
            if total <= 0:
                dangling += scores[node_id]
                continue
            for neighbor, weight in neighbors:
                updated[neighbor] += damping * scores[node_id] * (weight / total)
        if dangling:
            for node_id in ids:
                updated[node_id] += damping * dangling * seed_mass.get(node_id, 0.0)
        scores = updated
    return {key: round(value, 8) for key, value in scores.items()}


def rank_entries(
    nodes_with_depth: Mapping[str, tuple[Node, int]],
    scores: Mapping[str, float],
) -> list[tuple[Node, int, float]]:
    """Sort ``(node, depth, score)`` by distance, PPR score, then id."""

    ranked = [
        (node, depth, float(scores.get(node_id, 0.0)))
        for node_id, (node, depth) in nodes_with_depth.items()
    ]
    ranked.sort(key=lambda item: (item[1], -item[2], item[0].file_path, item[0].id))
    return ranked
