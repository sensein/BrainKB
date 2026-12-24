# -*- coding: utf-8 -*-
"""Client for the BrainKB Storage API (the service in front of QLever).

Used when GRAPHDATABASE_TYPE=STORAGE_API. The Storage API checks every query and
update before the database sees it, runs writes as transactions, and can limit a
query to a list of graphs.

Settings:
  STORAGE_API_URL      address of the Storage API, e.g. http://storage-api:8080
  STORAGE_API_TOKEN    a Storage API token (qlv_...) for this service
  STORAGE_API_TIMEOUT  seconds to wait for an answer (default 300)
"""
import logging
from typing import Any, Dict, List, Optional

import httpx

from core.configuration import load_environment

logger = logging.getLogger(__name__)

TYPE = "STORAGE_API"


class StorageApiError(Exception):
    """The Storage API refused or failed a request. `code` is its stable error code, if it gave one."""

    def __init__(self, status: int, message: str, code: Optional[str] = None):
        super().__init__(message)
        self.status, self.code = status, code


def enabled(env: Optional[Dict[str, Any]] = None) -> bool:
    env = env if env is not None else load_environment()
    return (env.get("GRAPHDATABASE_TYPE") or "").upper() == TYPE


def _settings() -> tuple:
    env = load_environment()
    url = (env.get("STORAGE_API_URL") or "").rstrip("/")
    token = env.get("STORAGE_API_TOKEN") or ""
    if not url or not token:
        raise StorageApiError(0, "STORAGE_API_URL and STORAGE_API_TOKEN must be set when GRAPHDATABASE_TYPE=STORAGE_API")
    return url, token, float(env.get("STORAGE_API_TIMEOUT") or 300)


def _post(path: str, body: Dict[str, Any], client: Optional[httpx.Client] = None) -> Any:
    url, token, timeout = _settings()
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


def query(sparql: str, graphs: Optional[List[str]] = None, client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """Run a query; the SPARQL JSON result. `graphs` limits it to those graphs (required for a
    token without the admin scope)."""
    body: Dict[str, Any] = {"query": sparql}
    if graphs is not None:
        body["graphs"] = graphs
    return _post("/query", body, client)


def update(sparql: str, client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """Run a SPARQL Update; the transaction result (tx_id, lsn, status, inserted, deleted)."""
    return _post("/sparql-update", {"update": sparql}, client)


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
