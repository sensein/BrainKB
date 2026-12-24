# -*- coding: utf-8 -*-
"""Client for the BrainKB Storage API (the service in front of QLever).

BrainKB's graph database. The Storage API checks every query and update before the
database sees it, runs writes as transactions, and can limit a query to a list of
graphs.

Settings:
  STORAGE_API_URL      address of the Storage API, e.g. http://storage-api:8080
  STORAGE_API_TOKEN    a Storage API token (qlv_...) with the admin scope, for this service's own
                       work: the graph registry, spaces, provenance, ingest, and queries by admins
  STORAGE_API_USER_TOKEN     a token with only the read scope, for queries by other users. Such a
                             query must name the graphs it may read, so it cannot reach other graphs.
  STORAGE_API_ANALYST_TOKEN  a token with the read and analyst scopes, for users who may run
                             federated queries (SERVICE)
  STORAGE_API_TIMEOUT  seconds to wait for an answer (default 300)
"""
import logging
from typing import Any, Dict, List, Optional

import httpx

from core.configuration import load_environment

logger = logging.getLogger(__name__)

class StorageApiError(Exception):
    """The Storage API refused or failed a request. `code` is its stable error code, if it gave one."""

    def __init__(self, status: int, message: str, code: Optional[str] = None):
        super().__init__(message)
        self.status, self.code = status, code


def _settings() -> tuple:
    env = load_environment()
    url = (env.get("STORAGE_API_URL") or "").rstrip("/")
    token = env.get("STORAGE_API_TOKEN") or ""
    if not url or not token:
        raise StorageApiError(0, "STORAGE_API_URL and STORAGE_API_TOKEN must be set")
    return url, token, float(env.get("STORAGE_API_TIMEOUT") or 300)


USER, ANALYST = "user", "analyst"
_TOKEN_SETTINGS = {USER: "STORAGE_API_USER_TOKEN", ANALYST: "STORAGE_API_ANALYST_TOKEN"}


def token_for(kind: str) -> str:
    """The token for queries by non-admin users. Never falls back to the service's admin token:
    a missing setting is an error, so a user query can never run with admin rights."""
    name = _TOKEN_SETTINGS[kind]
    token = load_environment().get(name) or ""
    if not token:
        raise StorageApiError(0, f"{name} is not set")
    return token


def _post(path: str, body: Dict[str, Any], client: Optional[httpx.Client] = None,
          token: Optional[str] = None) -> Any:
    url, service_token, timeout = _settings()
    token = token or service_token
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/sparql-results+json"}
    try:
        if client is not None:
            r = client.post(f"{url}{path}", json=body, headers=headers)
        else:
            with httpx.Client(timeout=httpx.Timeout(timeout, connect=15.0)) as c:
                r = c.post(f"{url}{path}", json=body, headers=headers)
    except httpx.HTTPError as e:
        raise StorageApiError(0, f"Storage API not reachable: {type(e).__name__}") from e
    if r.status_code >= 400:
        raise _error(r)
    return r.json()


def _error(r: httpx.Response) -> StorageApiError:
    code, message = None, r.text[:500]
    try:
        detail = r.json().get("detail")
        if isinstance(detail, dict):
            code, message = detail.get("code"), detail.get("message") or message
        elif isinstance(detail, str):
            message = detail
    except ValueError:
        pass
    return StorageApiError(r.status_code, f"{code}: {message}" if code else message, code)


def query(sparql: str, graphs: Optional[List[str]] = None, client: Optional[httpx.Client] = None,
          token: Optional[str] = None) -> Dict[str, Any]:
    """Run a query; the SPARQL JSON result. `graphs` limits it to those graphs (required for a
    token without the admin scope). `token` replaces the service token (see token_for)."""
    body: Dict[str, Any] = {"query": sparql}
    if graphs is not None:
        body["graphs"] = graphs
    return _post("/query", body, client, token)


def query_as_user(sparql: str, graphs: List[str], federated: bool = False,
                  client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """A user's own query: limited to `graphs`, with a token that has no admin rights."""
    return query(sparql, list(graphs), client, token_for(ANALYST if federated else USER))


def update(sparql: str, client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """Run a SPARQL Update; the transaction result (tx_id, lsn, status, inserted, deleted)."""
    return _post("/sparql-update", {"update": sparql}, client)


def graph_endpoint() -> str:
    return f"{_settings()[0]}/graph"


def healthy(client: Optional[httpx.Client] = None) -> bool:
    try:
        url, _, _ = _settings()
        if client is not None:
            r = client.get(f"{url}/health")
        else:
            with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0)) as c:
                r = c.get(f"{url}/health")
        return r.status_code == 200 and r.json().get("storage") == "ok"
    except Exception as e:
        logger.error(f"Storage API health check failed: {e}")
        return False


# ---------------------------------------------------------------------------
# Async calls that return the HTTP response, for callers that read the status
# and body themselves (core/graph_database_connection_manager.py).
# ---------------------------------------------------------------------------

FORMATS = {
    "application/sparql-results+json": "json",
    "text/turtle": "turtle",
    "text/csv": "csv",
    "text/tab-separated-values": "tsv",
    "application/sparql-results+xml": "xml",
}


async def _apost(path: str, timeout: float, **kwargs) -> httpx.Response:
    url, token, _ = _settings()
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=15.0)) as client:
        return await client.post(f"{url}{path}", headers={"Authorization": f"Bearer {token}"}, **kwargs)


async def query_response(sparql: str, accept: str, timeout: float, graphs: Optional[List[str]] = None) -> httpx.Response:
    body: Dict[str, Any] = {"query": sparql, "format": FORMATS.get(accept, "json")}
    if graphs is not None:
        body["graphs"] = graphs
    return await _apost("/query", timeout, json=body)


async def update_response(sparql: str, timeout: float) -> httpx.Response:
    return await _apost("/sparql-update", timeout, json={"update": sparql})


async def graph_post_response(graph_iri: str, payload: bytes, content_type: str, timeout: float) -> httpx.Response:
    """Add triples to a named graph (the Storage API's file upload; one transaction)."""
    name, fmt = ("data.nt", "ntriples") if "n-triples" in content_type else ("data.ttl", "turtle")
    return await _apost("/graph", timeout, files={"file": (name, payload, content_type)},
                        data={"graph": graph_iri, "format": fmt})

