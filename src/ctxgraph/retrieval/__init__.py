"""Retrieval layer: token-budgeted context assembly and repo skeletons.

Nothing in this package writes to the graph database.  Consumers pass a
:class:`~ctxgraph.store.GraphStore` and receive plain data structures that the
CLI and MCP layers render.
"""

from ctxgraph.retrieval.blast import BlastRadiusResult, compute_blast_radius
from ctxgraph.retrieval.query import ContextEntry, QueryResult, build_context
from ctxgraph.retrieval.ranking import personalized_pagerank, rank_entries
from ctxgraph.retrieval.skeleton import build_repo_map, write_repo_map

__all__ = [
    "BlastRadiusResult",
    "ContextEntry",
    "QueryResult",
    "build_context",
    "build_repo_map",
    "compute_blast_radius",
    "personalized_pagerank",
    "rank_entries",
    "write_repo_map",
]
