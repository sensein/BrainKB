"""Real PostgreSQL and Storage API (QLever) tests; identity and global roles are test fixtures."""

import ast
import asyncio
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("BRAINKB_INTEGRATION") != "1", reason="requires disposable services"
)

os.environ.setdefault("QUERY_SERVICE_JWT_SECRET_KEY", "brainkb-local-test-secret")

import asyncpg
import httpx


def storage_tokens():
    """Create the three Storage API tokens query_service needs, unless they are already set.
    Uses the admin login of the disposable Storage API (STORAGE_API_ADMIN_PASSWORD)."""
    if os.getenv("BRAINKB_INTEGRATION") != "1":
        return
    url = os.environ["STORAGE_API_URL"].rstrip("/")
    login = {"username": os.getenv("STORAGE_API_ADMIN_USER", "admin"),
             "password": os.environ["STORAGE_API_ADMIN_PASSWORD"], "expires_in_days": 1}
    for name, scopes in (("STORAGE_API_TOKEN", ["read", "write", "admin"]),
                         ("STORAGE_API_USER_TOKEN", ["read"]),
                         ("STORAGE_API_ANALYST_TOKEN", ["read", "analyst"])):
        if not os.getenv(name):
            r = httpx.post(f"{url}/auth/tokens", json={**login, "name": "integration-tests", "scopes": scopes}, timeout=30)
            if r.status_code >= 300:
                raise RuntimeError(f"Storage API refused a token for {name}: {r.status_code} {r.text}")
            os.environ[name] = r.json()["token"]


storage_tokens()

from fastapi import FastAPI
from jose import jwt
from rdflib import Graph, Literal, RDF, URIRef, XSD
from rdflib.compare import isomorphic

from core import database, rbac, security, spaces, storage_api
from core import graph_database_connection_manager as gdb
from core.provenance import (
    BRAINKB,
    PROV,
    PROVENANCE_GRAPH,
    activity_ref,
    agent_ref,
    delta_graph_for,
)
from core.routers import insert, query

FIXTURE = """@prefix ex: <https://example.org/brainkb-test/> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ex:region a ex:BrainRegion ; ex:label "Synthetic region"@en .
ex:cell a ex:CellType ; ex:locatedIn ex:region ; ex:count "2"^^xsd:integer .
"""


def job_schema_statements():
    """Use the application's literal startup DDL without importing its server.

    Every literal CREATE TABLE / VIEW / INDEX and ALTER TABLE statement in
    ``startup_event`` is replayed in source order, so a table the request path
    starts depending on (e.g. ``reserved_graphs``, ``graph_aliases``) exists
    here without editing a list. There is no separate copy of the schema to
    drift from the application.
    """
    source = Path(__file__).parents[1] / "core" / "main.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    startup = next(
        n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "startup_event"
    )
    ddl_heads = (
        ("CREATE", "TABLE"),
        ("CREATE", "VIEW"),
        ("CREATE", "OR", "REPLACE", "VIEW"),
        ("CREATE", "INDEX"),
        ("CREATE", "UNIQUE", "INDEX"),
        ("ALTER", "TABLE"),
    )
    statements = []
    for node in ast.walk(startup):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "execute" or not node.args:
            continue
        arg = node.args[0]
        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
            continue
        words = tuple(arg.value.split())
        if any(words[: len(head)] == head for head in ddl_heads):
            statements.append((node.lineno, arg.value))
    # Guard against the extractor silently missing a table the tests need.
    created = {
        sql.split()[5]
        for _, sql in statements
        if sql.split()[:5] == ["CREATE", "TABLE", "IF", "NOT", "EXISTS"]
    }
    required = {
        "jobs",
        "job_results",
        "job_processing_log",
        "spaces",
        "space_members",
        "space_graphs",
        "reserved_graphs",
        "graph_aliases",
    }
    missing = required - created
    assert not missing, f"startup_event no longer creates: {sorted(missing)}"
    return [sql for _, sql in sorted(statements)]


class IngestionRoundTripTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIn(database.DB_SETTINGS["host"], ("127.0.0.1", "localhost"))
        self.assertEqual(database.DB_SETTINGS["database"], "brainkb_integration")
        self.assertTrue(
            storage_api.graph_endpoint().startswith(("http://127.0.0.1:", "http://localhost:")),
            "the Storage API must be a local, disposable one",
        )
        # Dedicated schema confines relational cleanup to this run.
        self.schema = "integration_" + uuid.uuid4().hex
        self.graph = "https://example.org/brainkb-test/graphs/" + uuid.uuid4().hex + "/"
        self.jobs = []
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.pool = await asyncpg.create_pool(
            min_size=1,
            max_size=4,
            **database.DB_SETTINGS,
            server_settings={"search_path": self.schema},
        )
        self.addAsyncCleanup(self.cleanup_services)
        async with self.pool.acquire() as conn:
            await conn.execute(f'CREATE SCHEMA "{self.schema}"')
            for sql in job_schema_statements():
                await conn.execute(sql)
        self.pool_patch = patch.object(database, "pool", self.pool)
        self.pool_patch.start()
        self.addCleanup(self.pool_patch.stop)
        self.dir_patch = patch.object(insert, "JOB_BASE_DIR", self.temp.name)
        self.dir_patch.start()
        self.addCleanup(self.dir_patch.stop)
        # JWT parsing/scope enforcement stays real. User lookup and global-role
        # lookup stand in for the separate Django identity service.
        self.user = {"id": 7, "email": "researcher@example.org"}
        self.identity = patch.object(
            security, "get_user", new_callable=AsyncMock, return_value=self.user
        )
        self.identity.start()
        self.addCleanup(self.identity.stop)
        self.role = patch.object(
            insert.rbac, "has_capability", new_callable=AsyncMock, return_value=True
        )
        self.role.start()
        self.addCleanup(self.role.stop)
        self.caps = patch.object(
            rbac, "capabilities", new_callable=AsyncMock, return_value=set(rbac.ALL_CAPS)
        )
        self.caps.start()
        self.addCleanup(self.caps.stop)
        # Search indexing is outside this test's persistence/provenance scope.
        self.index = patch("core.indexing.enqueue_ingest", new_callable=AsyncMock)
        self.index.start()
        self.addCleanup(self.index.stop)
        # Opt-in fault experiments prove the round-trip assertions detect missing
        # writes. These overrides affect only this test process.
        fault = os.getenv("BRAINKB_INTEGRATION_FAULT")
        if fault == "skip-merge":
            fault_patch = patch.object(insert, "merge_delta_into_target", new_callable=AsyncMock)
        elif fault == "skip-provenance":
            fault_patch = patch.object(insert, "write_provenance", new_callable=AsyncMock)
        elif fault == "wrong-graph":
            merge = insert.merge_delta_into_target

            async def wrong_graph(delta, target):
                return await merge(delta, target + "wrong/")

            fault_patch = patch.object(insert, "merge_delta_into_target", side_effect=wrong_graph)
        elif fault:
            raise ValueError(f"Unknown test fault: {fault}")
        else:
            fault_patch = None
        if fault_patch:
            fault_patch.start()
            self.addCleanup(fault_patch.stop)
        insert._ingest_semaphore = None
        self.app = FastAPI()
        self.app.include_router(insert.router, prefix="/api")
        self.app.include_router(query.router, prefix="/api")
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test", timeout=10
        )
        self.addAsyncCleanup(self.client.aclose)
        token = jwt.encode(
            {"sub": self.user["email"], "scopes": ["read", "write", "admin"]},
            security.SECRET_KEY,
            algorithm=security.ALGORITHM,
        )
        self.headers = {"Authorization": f"Bearer {token}"}
        self.assertTrue(gdb.test_connection(), "the Storage API is not ready")
        response = await self.api_request(
            "POST",
            "/api/register-named-graph",
            headers=self.headers,
            json={"named_graph_url": self.graph, "description": "Synthetic integration fixture"},
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def cleanup_services(self):
        # Cancel only this test's outstanding jobs before removing their schema.
        for job in self.jobs:
            task = insert._running_job_tasks.get(job)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        graphs = [self.graph, self.graph + "wrong/"] + [delta_graph_for(job) for job in self.jobs]
        update = " ;\n".join(f"DROP SILENT GRAPH <{graph}>" for graph in graphs)
        # Delete only the registry entry and provenance minted for this run.
        update += f" ;\nDELETE WHERE {{ GRAPH <https://brainkb.org/metadata/named-graph> {{ <{self.graph}> ?p ?o }} }}"
        prefixes = [
            f"https://brainkb.org/prov/{kind}/{job}"
            for job in self.jobs
            for kind in ("activity", "bundle", "file", "delta")
        ]
        for prefix in prefixes:
            update += f""" ;
DELETE {{ GRAPH <{PROVENANCE_GRAPH}> {{ ?s ?p ?o }} }}
WHERE {{ GRAPH <{PROVENANCE_GRAPH}> {{ ?s ?p ?o FILTER(STRSTARTS(STR(?s), "{prefix}")) }} }}"""
        response = await gdb.sparql_update_response(update)
        response.raise_for_status()
        async with self.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        await self.pool.close()

    async def api_request(self, method, path, **kwargs):
        return await asyncio.wait_for(self.client.request(method, path, **kwargs), timeout=10)

    async def submit(self, payload=FIXTURE, graph=None, user_id="7"):
        response = await self.api_request(
            "POST",
            "/api/insert/raw/knowledge-graph-triples",
            params={"user_id": user_id, "named_graph_iri": graph or self.graph},
            content=payload,
            headers={**self.headers, "Content-Type": "text/plain"},
        )
        if response.status_code == 200:
            self.jobs.append(response.json()["job_id"])
        return response

    async def wait_for_job(self, job_id):
        deadline = time.monotonic() + 30
        last = None
        while time.monotonic() < deadline:
            response = await self.api_request(
                "GET",
                "/api/insert/user/jobs/detail",
                params={"job_id": job_id, "user_id": "7"},
                headers=self.headers,
            )
            self.assertEqual(response.status_code, 200, response.text)
            last = response.json()
            if last["status"] in ("done", "failed", "partial", "error"):
                return last
            await asyncio.sleep(0.1)
        self.fail(f"Job {job_id} timed out for graph {self.graph}: {last}")

    async def stored_graph(self, graph):
        # Retrieval passes through the real query route and SPARQL client.
        response = await self.api_request(
            "GET",
            "/api/query/sparql/",
            headers=self.headers,
            params={"sparql_query": f"SELECT ?s ?p ?o WHERE {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "success", body)
        result = Graph()
        for row in body["message"]["results"]["bindings"]:
            terms = []
            for key in ("s", "p", "o"):
                item = row[key]
                if item["type"] == "uri":
                    terms.append(URIRef(item["value"]))
                else:
                    # QLever stores whole numbers natively and returns them as xsd:int,
                    # whatever integer type was loaded. The value is unchanged.
                    datatype = item.get("datatype")
                    if datatype == str(XSD.int):
                        datatype = str(XSD.integer)
                    terms.append(Literal(item["value"], lang=item.get("xml:lang"), datatype=datatype))
            result.add(tuple(terms))
        return result

    async def test_round_trip_preserves_rdf_and_records_provenance(self):
        response = await self.submit()
        self.assertEqual(response.status_code, 200, response.text)
        job = response.json()["job_id"]
        status = await self.wait_for_job(job)
        self.assertEqual(status["status"], "done", status)
        self.assertEqual((status["success_count"], status["fail_count"]), (1, 0))
        expected = Graph().parse(data=FIXTURE, format="turtle")
        deadline = time.monotonic() + 10
        while True:
            actual = await self.stored_graph(self.graph)
            provenance = await self.stored_graph(PROVENANCE_GRAPH)
            if (activity_ref(job), PROV.wasAssociatedWith, agent_ref("7")) in provenance:
                break
            if time.monotonic() >= deadline:
                self.fail(f"Missing provenance for job {job}, graph {self.graph}")
            await asyncio.sleep(0.1)
        self.assertTrue(
            isomorphic(actual, expected),
            "Stored domain graph differs from fixture: " + actual.serialize(format="turtle"),
        )
        self.assertIn((activity_ref(job), RDF.type, BRAINKB.IngestionActivity), provenance)
        self.assertIn((activity_ref(job), BRAINKB.targetGraph, URIRef(self.graph)), provenance)
        self.assertIn((activity_ref(job), BRAINKB.jobStatus, Literal("done")), provenance)
        self.assertTrue(isomorphic(await self.stored_graph(delta_graph_for(job)), expected))

    async def test_malformed_rdf_reports_failure_without_domain_triples(self):
        response = await self.submit("@prefix ex: <https://example.org/> . ex:a ex:b [")
        self.assertEqual(response.status_code, 200, response.text)
        status = await self.wait_for_job(response.json()["job_id"])
        self.assertEqual(status["status"], "failed", status)
        self.assertEqual(status["fail_count"], 1)
        self.assertEqual(len(await self.stored_graph(self.graph)), 0)

    async def test_unregistered_graph_and_wrong_identity_do_not_create_jobs(self):
        response = await self.submit(graph=self.graph + "unregistered/")
        self.assertEqual(response.status_code, 400, response.text)
        response = await self.submit(user_id="8")
        self.assertEqual(response.status_code, 403, response.text)
        async with self.pool.acquire() as conn:
            self.assertEqual(await conn.fetchval("SELECT count(*) FROM jobs"), 0)

    async def test_private_graph_is_hidden_with_real_space_membership(self):
        space = await spaces.create_space(
            slug=self.schema,
            name="Synthetic private space",
            description="Synthetic fixture",
            owner=self.user["email"],
        )
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO space_graphs(space_id,named_graph_iri) VALUES($1,$2)",
                space["space_id"],
                self.graph,
            )
        response = await self.api_request(
            "GET", "/api/query/registered-named-graphs", headers=self.headers
        )
        self.assertIn(self.graph, response.json())
        with patch.object(
            security,
            "get_user",
            new_callable=AsyncMock,
            return_value={"id": 8, "email": "other@example.org"},
        ):
            response = await self.api_request(
                "GET", "/api/query/registered-named-graphs", headers=self.headers
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(self.graph, response.json())
