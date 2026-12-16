"""Writes to the triple store for staged ingestion: the staging graph and the load.

Unlike the older helpers these raise on failure (GraphStoreError), so a failed load
is never reported as ingested.
"""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote

import httpx
from rdflib import Graph

from core.graph_database_connection_manager import _get_endpoint
from core.shared import get_oxigraph_auth, get_oxigraph_endpoint


class GraphStoreError(RuntimeError):
    pass


def _iri(iri: str) -> str:
    if any(c in iri for c in '<>"{}|\\^` \n'):
        raise GraphStoreError(f"unsafe graph IRI: {iri!r}")
    return f"<{iri}>"


async def put_graph(graph_iri: str, graph: Graph, timeout: float = 600.0) -> None:
    """Replace a named graph with ``graph`` (Graph Store protocol PUT, N-Triples).
    PUT, not POST, so running the step again after a crash doesn't duplicate data."""
    _iri(graph_iri)
    payload = graph.serialize(format="nt", encoding="utf-8")
    url = f"{get_oxigraph_endpoint()}?graph={quote(graph_iri, safe='')}"
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=15.0)) as client:
        resp = await client.put(url, content=payload, headers={"Content-Type": "application/n-triples"},
                                auth=get_oxigraph_auth())
    if resp.status_code not in (200, 201, 204):
        raise GraphStoreError(f"writing {graph_iri} failed (HTTP {resp.status_code}): {resp.text[:300]}")


async def update(sparql_update: str, timeout: float = 1800.0) -> None:
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=15.0)) as client:
        resp = await client.post(_get_endpoint("post"), data={"update": sparql_update},
                                 auth=get_oxigraph_auth())
    if resp.status_code not in (200, 204):
        raise GraphStoreError(f"update failed (HTTP {resp.status_code}): {resp.text[:300]}")


async def drop_graphs(*graph_iris: str) -> None:
    if graph_iris:
        await update(" ;\n".join(f"DROP SILENT GRAPH {_iri(g)}" for g in graph_iris))


def load_update(*, staging: str, enrichment: str, destination: str, delta: str,
                extra: Optional[Graph] = None) -> str:
    """One SPARQL update request, so the load is all or nothing: the collection's last
    additions (``extra``), then the staging and enrichment graphs added to the
    destination graph and kept as the change record (the delta graph), then dropped."""
    parts = []
    if extra is not None and len(extra):
        triples = extra.serialize(format="nt", encoding="utf-8").decode("utf-8")
        parts.append(f"INSERT DATA {{ GRAPH {_iri(staging)} {{\n{triples}}} }}")
    for source in (staging, enrichment):
        parts.append(f"ADD SILENT {_iri(source)} TO {_iri(destination)}")
        parts.append(f"ADD SILENT {_iri(source)} TO {_iri(delta)}")
    parts.append(f"DROP SILENT GRAPH {_iri(staging)}")
    parts.append(f"DROP SILENT GRAPH {_iri(enrichment)}")
    return " ;\n".join(parts)
