"""Staged ingestion (/api/submissions) against real PostgreSQL and Oxigraph.

The unit tests in core/tests check each step with fakes; these run the real router,
the real pipeline worker, the real Postgres store (submissions, status history,
claims, spaces and memberships) and real SPARQL writes. Identity, global roles and
search indexing are fixtures, as in test_ingestion_roundtrip.py. Each test uses its
own Postgres schema, space, graph IRIs and upload folder, and removes them after.
"""

import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
import uuid
from urllib.parse import urlparse

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("BRAINKB_INTEGRATION") != "1", reason="requires disposable services"
)

os.environ.setdefault("QUERY_SERVICE_JWT_SECRET_KEY", "brainkb-local-test-secret")

import asyncpg
import httpx
from fastapi import FastAPI
from jose import jwt
from rdflib import BNode, Graph, Literal, Namespace, URIRef

from core import database, rbac, security, spaces
from core.graph_database_connection_manager import check_named_graph_exists
from core.ingestion import collection as coll
from core.ingestion import graphstore, pipeline, store
from core.ingestion.states import InvalidTransition, RUNNING, State
from core.provenance import PROVENANCE_GRAPH, activity_ref, delta_graph_for
from core.routers import submissions
from core.shared import get_oxigraph_endpoint

from test_ingestion_roundtrip import job_schema_statements

EX = Namespace("https://example.org/brainkb-test/")
BRAINKB = Namespace("https://brainkb.org/vocab/")
OWNER = "researcher@example.org"
EDITOR = "editor@example.org"
VIEWER = "viewer@example.org"
OTHER = "other@example.org"
ADMIN = "admin@example.org"
REGISTRY = "https://brainkb.org/metadata/named-graph"

PREFIXES = "@prefix ex: <https://example.org/brainkb-test/> .\n@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .\n"
CLEAN = PREFIXES + """
ex:region a ex:BrainRegion ; ex:label "Synthetic region"@en .
ex:cell a ex:CellType ; ex:locatedIn ex:region ;
    ex:hasMeasurement [ ex:value "2"^^xsd:integer ] .
"""
SECOND = PREFIXES + 'ex:cell2 a ex:CellType ; ex:label "Second synthetic cell" .\n'
BROKEN = PREFIXES + "ex:cell a ex:CellType ; ex:locatedIn .\n"
PHONE = PREFIXES + 'ex:lab a ex:Lab ; ex:contactPhone "617-555-0123" .\n'
SSN_VALUE = "123-45-6789"
SSN = PREFIXES + f'ex:sample a ex:Sample ; ex:note "id {SSN_VALUE}" .\n'
SHAPES = """@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <https://example.org/brainkb-test/> .
ex:CellShape a sh:NodeShape ; sh:targetClass ex:CellType ;
    sh:property [ sh:path ex:label ; sh:minCount 1 ] .
"""
FIRST_STEPS = ["checking_file", "screening", "validating_data", "connecting", "loading", "ingested"]


class SubmissionsIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Never point this suite at anything but the disposable containers.
        self.assertIn(database.DB_SETTINGS["host"], ("127.0.0.1", "localhost"))
        self.assertEqual(database.DB_SETTINGS["database"], "brainkb_integration")
        self.endpoint = get_oxigraph_endpoint()
        self.assertIn(urlparse(self.endpoint).hostname, ("127.0.0.1", "localhost"))

        run = uuid.uuid4().hex
        self.schema = "submissions_" + run
        self.graph = f"https://example.org/brainkb-test/graphs/{run}/"
        self.graphs = {self.graph}
        self.submission_ids = []
        self.space_slugs = []
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

        self.pool = await asyncpg.create_pool(
            min_size=1, max_size=6, **database.DB_SETTINGS,
            server_settings={"search_path": self.schema},
        )
        self.addAsyncCleanup(self.cleanup_services)
        async with self.pool.acquire() as conn:
            await conn.execute(f'CREATE SCHEMA "{self.schema}"')
            for sql in job_schema_statements():
                await conn.execute(sql)
            await conn.execute(store.SUBMISSIONS_DDL)  # run by main.py as a variable, not a literal

        async def get_user(email, **_):
            return {"id": abs(hash(email)) % 10_000, "email": email}

        async def is_admin(email):
            return email == ADMIN

        self.index = AsyncMock()
        patches = [
            patch.object(database, "pool", self.pool),
            patch.dict(os.environ, {"SUBMISSION_FILES_DIR": self.temp.name}),
            patch.object(security, "get_user", side_effect=get_user),
            patch.object(rbac, "has_capability", new_callable=AsyncMock, return_value=True),
            patch.object(rbac, "is_admin", side_effect=is_admin),
            patch("core.indexing.enqueue_ingest", self.index),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        async with httpx.AsyncClient(timeout=10) as client:
            ready = await client.get(self.endpoint.replace("/store", "/query"), params={"query": "ASK {}"})
            ready.raise_for_status()

        # The pipeline worker, as main.py starts it (a fresh queue for this event loop).
        pipeline._queue, pipeline._consumer = None, None
        await pipeline.start_worker()

        app = FastAPI()
        app.include_router(submissions.router, prefix="/api")
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=10)
        self.addAsyncCleanup(self.client.aclose)

        self.space = await self.new_space("private")

    async def cleanup_services(self):
        # Let submissions still in the pipeline settle, so no step is cut off mid-write.
        for sid in self.submission_ids:
            try:
                await self.wait(sid, timeout=15)
            except (AssertionError, Exception):
                pass
        consumer = pipeline._consumer
        if consumer is not None:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        pipeline._queue, pipeline._consumer = None, None

        ops = []
        graphs = set(self.graphs)
        for sid in self.submission_ids:
            graphs.add(delta_graph_for(sid))
            for slug in self.space_slugs:
                graphs.update({coll.staging_graph(slug, sid), coll.enrichment_graph(slug, sid)})
        ops += [f"DROP SILENT GRAPH <{g}>" for g in sorted(graphs)]
        ops += [f"DELETE WHERE {{ GRAPH <{REGISTRY}> {{ <{g}> ?p ?o }} }}" for g in sorted(self.graphs)]
        ops += [f"DELETE WHERE {{ GRAPH <{spaces.SPACES_METADATA_GRAPH}> {{ <{spaces.space_iri(s)}> ?p ?o }} }}"
                for s in self.space_slugs]
        for sid in self.submission_ids:
            for kind in ("activity", "bundle", "file", "delta"):
                prefix = f"https://brainkb.org/prov/{kind}/{sid}"
                ops.append(f"""DELETE {{ GRAPH <{PROVENANCE_GRAPH}> {{ ?s ?p ?o }} }}
WHERE {{ GRAPH <{PROVENANCE_GRAPH}> {{ ?s ?p ?o FILTER(STRSTARTS(STR(?s), "{prefix}")) }} }}""")
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(self.endpoint.replace("/store", "/update"), content=" ;\n".join(ops),
                                         headers={"Content-Type": "application/sparql-update"})
            response.raise_for_status()
        async with self.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        try:
            await asyncio.wait_for(self.pool.close(), timeout=10)
        except asyncio.TimeoutError:
            self.pool.terminate()

    # -- helpers ---------------------------------------------------------------------
    def headers(self, email=OWNER):
        token = jwt.encode({"sub": email, "scopes": ["read", "write"]},
                           security.SECRET_KEY, algorithm=security.ALGORITHM)
        return {"Authorization": f"Bearer {token}"}

    async def new_space(self, visibility):
        slug = "it-" + uuid.uuid4().hex[:12]
        self.space_slugs.append(slug)
        return await spaces.create_space(slug, "Integration test space", None, OWNER, visibility=visibility)

    def new_graph(self):
        graph = f"https://example.org/brainkb-test/graphs/{uuid.uuid4().hex}/"
        self.graphs.add(graph)
        return graph

    async def submit(self, text=CLEAN, *, user=OWNER, space=None, graph=None, name="data.ttl",
                     validator=None, **form):
        data = {"space_slug": (space or self.space)["slug"], "graph_iri": graph or self.graph,
                "human_subjects": "false", "policy_consent": "true", **form}
        files = [("files", (name, text.encode(), "text/turtle"))]
        if validator:
            files.append(("validator", ("shapes.ttl", validator.encode(), "text/turtle")))
        response = await self.client.post("/api/submissions", data=data, files=files, headers=self.headers(user))
        if response.status_code == 202:
            self.submission_ids.append(response.json()["submission_id"])
        return response

    async def submit_ok(self, text=CLEAN, **kw):
        response = await self.submit(text, **kw)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["submission_id"]

    async def get(self, sid, user=OWNER):
        response = await self.client.get(f"/api/submissions/{sid}", headers=self.headers(user))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def wait(self, sid, timeout=30):
        """Until the pipeline stops working on the submission (it waits, fails or ends)."""
        deadline = time.monotonic() + timeout
        rec = None
        while time.monotonic() < deadline:
            rec = await store.get(sid)
            if State(rec["status"]) not in RUNNING and rec["claimed_at"] is None:
                return await self.get(sid, user=ADMIN)
            await asyncio.sleep(0.1)
        self.fail(f"submission {sid} still running after {timeout}s: {rec and rec['status']}")

    async def respond(self, sid, answer, user=OWNER, note=None):
        return await self.client.post(f"/api/submissions/{sid}/respond", json={"answer": answer, "note": note},
                                      headers=self.headers(user))

    async def admin(self, sid, action, user=ADMIN, reason=None):
        body = {"reason": reason} if reason else None
        return await self.client.post(f"/api/submissions/{sid}/{action}", json=body, headers=self.headers(user))

    async def sparql(self, query):
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(self.endpoint.replace("/store", "/query"), data={"query": query},
                                         headers={"Accept": "application/sparql-results+json"})
        response.raise_for_status()
        return response.json()

    async def triples(self, graph):
        body = await self.sparql(f"SELECT ?s ?p ?o WHERE {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}")
        result = Graph()
        for row in body["results"]["bindings"]:
            terms = []
            for key in ("s", "p", "o"):
                item = row[key]
                if item["type"] == "uri":
                    terms.append(URIRef(item["value"]))
                elif item["type"] == "bnode":
                    terms.append(BNode(item["value"]))
                else:
                    terms.append(Literal(item["value"], lang=item.get("xml:lang"), datatype=item.get("datatype")))
            result.add(tuple(terms))
        return result

    async def graph_exists(self, graph):
        return (await self.sparql(f"ASK {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}"))["boolean"]

    async def has_provenance(self, sid, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            body = await self.sparql(f"ASK {{ GRAPH <{PROVENANCE_GRAPH}> {{ <{activity_ref(sid)}> ?p ?o }} }}")
            if body["boolean"]:
                return True
            await asyncio.sleep(0.2)
        return False

    def files_kept(self, sid):
        return os.path.exists(os.path.join(self.temp.name, sid))

    def statuses(self, rec):
        return [e["to_status"] for e in rec["history"]]

    async def assert_left_nothing(self, sid, graph=None):
        """A submission that ended without loading leaves no graph and no files."""
        slug = self.space["slug"]
        self.assertFalse(await self.graph_exists(coll.staging_graph(slug, sid)))
        self.assertFalse(await self.graph_exists(coll.enrichment_graph(slug, sid)))
        self.assertFalse(await self.graph_exists(delta_graph_for(sid)))
        self.assertFalse(await self.graph_exists(graph or self.graph))
        self.assertIsNone(await spaces.get_space_for_graph(graph or self.graph))
        self.assertFalse(self.files_kept(sid))

    # -- 1-2. main path ----------------------------------------------------------------
    async def test_clean_submission_into_a_new_graph_is_loaded(self):
        submitted = await self.submit(CLEAN)
        self.assertEqual(submitted.status_code, 202, submitted.text)
        self.assertTrue(submitted.json()["new_graph"])
        sid = submitted.json()["submission_id"]
        rec = await self.wait(sid)

        self.assertEqual(rec["status"], "ingested", rec)
        self.assertEqual(self.statuses(rec), FIRST_STEPS)
        self.assertEqual(set(rec["reports"]), {"file_check", "screen", "data_validation", "enrich", "load"})

        data = await self.triples(self.graph)
        self.assertIn((EX.cell, EX.locatedIn, EX.region), data)
        self.assertIn((EX.region, EX.label, Literal("Synthetic region", lang="en")), data)
        # the blank node got a stable IRI under the submission's genid base
        self.assertFalse([t for t in data if any(isinstance(x, BNode) for x in t)])
        measurement = data.value(EX.cell, EX.hasMeasurement)
        self.assertTrue(str(measurement).startswith(coll.genid_base(self.space["slug"], sid)), measurement)
        # the collection links the submitted records
        collection = coll.collection_iri(self.space["slug"], sid)
        self.assertIn((collection, URIRef("http://www.w3.org/1999/02/22-rdf-syntax-ns#type"), BRAINKB.Collection), data)
        self.assertIn((collection, URIRef("http://purl.org/dc/terms/hasPart"), EX.cell), data)

        # the delta graph holds exactly what was added; the staging graphs are gone
        self.assertEqual(set(await self.triples(delta_graph_for(sid))), set(data))
        self.assertFalse(await self.graph_exists(coll.staging_graph(self.space["slug"], sid)))
        self.assertFalse(await self.graph_exists(coll.enrichment_graph(self.space["slug"], sid)))

        # the new graph is registered and bound to the space; provenance and indexing
        self.assertTrue(await check_named_graph_exists(self.graph))
        self.assertEqual((await spaces.get_space_for_graph(self.graph))["space_id"], self.space["space_id"])
        self.assertTrue(await self.has_provenance(sid))
        self.index.assert_awaited_with(self.graph, delta_graph_for(sid))
        self.assertFalse(self.files_kept(sid))

    async def test_second_submission_adds_to_the_existing_graph(self):
        first = await self.submit_ok(CLEAN)
        self.assertEqual((await self.wait(first))["status"], "ingested")
        submitted = await self.submit(SECOND)
        self.assertFalse(submitted.json()["new_graph"])
        second = submitted.json()["submission_id"]
        self.assertEqual((await self.wait(second))["status"], "ingested")

        data = await self.triples(self.graph)
        self.assertIn((EX.cell, EX.locatedIn, EX.region), data)
        self.assertIn((EX.cell2, EX.label, Literal("Second synthetic cell")), data)
        delta = await self.triples(delta_graph_for(second))
        self.assertIn((EX.cell2, EX.label, Literal("Second synthetic cell")), delta)
        self.assertNotIn((EX.cell, EX.locatedIn, EX.region), delta)

    # -- 3-4. stops in the checks --------------------------------------------------------
    async def test_broken_turtle_fails_the_file_check(self):
        sid = await self.submit_ok(BROKEN)
        rec = await self.wait(sid)
        self.assertEqual(rec["status"], "validation_failed")
        self.assertEqual(self.statuses(rec), ["checking_file", "validation_failed"])
        self.assertGreater(rec["reports"]["file_check"]["summary"]["block"], 0)
        await self.assert_left_nothing(sid)

    async def test_missing_provenance_in_a_public_space_fails_data_validation(self):
        public = await self.new_space("public")
        graph = self.new_graph()
        sid = await self.submit_ok(CLEAN, space=public, graph=graph)
        rec = await self.wait(sid)
        self.assertEqual(rec["status"], "validation_failed")
        self.assertEqual(self.statuses(rec)[-2:], ["validating_data", "validation_failed"])
        checks = {f["check"] for f in rec["reports"]["data_validation"]["findings"] if f["outcome"] == "block"}
        self.assertEqual(checks, {"provenance", "license"})
        self.assertFalse(await self.graph_exists(coll.staging_graph(public["slug"], sid)))
        self.assertFalse(await self.graph_exists(graph))
        self.assertFalse(self.files_kept(sid))

    async def test_public_space_with_provenance_and_license_is_loaded(self):
        public = await self.new_space("public")
        graph = self.new_graph()
        sid = await self.submit_ok(CLEAN, space=public, graph=graph,
                                   provenance=json.dumps({"source": "https://example.org/src", "creator": "Test Lab"}),
                                   license="https://creativecommons.org/licenses/by/4.0/")
        self.assertEqual((await self.wait(sid))["status"], "ingested")
        data = await self.triples(graph)
        collection = coll.collection_iri(public["slug"], sid)
        self.assertIn((collection, URIRef("http://purl.org/dc/terms/license"),
                       URIRef("https://creativecommons.org/licenses/by/4.0/")), data)

    async def test_shacl_violation_is_only_a_note_in_a_non_curated_space(self):
        # ex:cell has no ex:label, which the shapes require
        sid = await self.submit_ok(CLEAN, validator=SHAPES)
        rec = await self.wait(sid)
        self.assertEqual(rec["status"], "ingested")
        notes = [f for f in rec["reports"]["data_validation"]["findings"] if f["check"] == "shacl"]
        self.assertTrue(notes)
        self.assertEqual({f["outcome"] for f in notes}, {"note"})

    # -- 5-6. screening --------------------------------------------------------------------
    async def test_blocked_value_ends_screening_without_revealing_it(self):
        sid = await self.submit_ok(SSN)
        rec = await self.wait(sid)
        self.assertEqual(rec["status"], "screening_failed")
        self.assertIn("identifier", {f["check"] for f in rec["reports"]["screen"]["findings"]})
        self.assertNotIn(SSN_VALUE, json.dumps(rec))
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT reports::text AS r, error FROM submissions WHERE submission_id = $1", sid)
            reasons = await conn.fetch("SELECT reason FROM submission_events WHERE submission_id = $1", sid)
        self.assertNotIn(SSN_VALUE, row["r"])
        self.assertNotIn(SSN_VALUE, " ".join(r["reason"] or "" for r in reasons))
        await self.assert_left_nothing(sid)

    async def test_flag_waits_for_the_submitter_then_continue_loads(self):
        sid = await self.submit_ok(PHONE)
        rec = await self.wait(sid)
        self.assertEqual(rec["status"], "awaiting_submitter")
        self.assertEqual(rec["waiting_after"], "screening")
        self.assertTrue(self.files_kept(sid))  # kept while waiting

        response = await self.respond(sid, "continue", note="lab phone, public on the website")
        self.assertEqual(response.status_code, 200, response.text)
        rec = await self.wait(sid)
        self.assertEqual(rec["status"], "ingested")
        self.assertEqual(rec["responses"][0]["answer"], "continue")
        self.assertEqual(self.statuses(rec)[:4], ["checking_file", "screening", "awaiting_submitter", "validating_data"])
        # the decision is recorded on the collection in the graph
        collection = coll.collection_iri(self.space["slug"], sid)
        decisions = [str(o) for o in (await self.triples(self.graph)).objects(collection, BRAINKB.submitterResponse)]
        self.assertEqual(len(decisions), 1)
        self.assertIn("continue after screening", decisions[0])

    async def test_flag_then_stop_ends_without_loading(self):
        sid = await self.submit_ok(PHONE)
        self.assertEqual((await self.wait(sid))["status"], "awaiting_submitter")
        response = await self.respond(sid, "stop")
        self.assertEqual(response.status_code, 200, response.text)
        rec = await self.get(sid)
        self.assertEqual(rec["status"], "stopped_by_submitter")
        await self.assert_left_nothing(sid)

    # -- 7-9. the Postgres store ---------------------------------------------------------
    async def _parked_submission(self):
        """A submission saved but not queued, as if the server stopped right after Submit."""
        with patch.object(pipeline, "enqueue"):
            sid = await self.submit_ok(CLEAN)
        await asyncio.sleep(0.3)
        self.assertEqual((await store.get(sid))["status"], "checking_file")
        return sid

    async def test_only_one_worker_claims_a_submission(self):
        sid = await self._parked_submission()
        claims = await asyncio.gather(*[store.claim(sid) for _ in range(5)])
        self.assertEqual(sum(c is not None for c in claims), 1)
        self.assertIsNone(await store.claim(sid))          # still held
        await asyncio.sleep(0.05)
        self.assertIsNotNone(await store.claim(sid, stale_seconds=0.01))  # a stale claim is taken over
        await store.release(sid)
        self.assertIsNotNone(await store.claim(sid))
        await store.release(sid)

    async def test_a_submission_left_running_is_resumed_on_start(self):
        sid = await self._parked_submission()
        self.assertIn(sid, await store.running_ids())
        await pipeline.start_worker()   # what main.py runs on startup
        self.assertEqual((await self.wait(sid))["status"], "ingested")
        self.assertNotIn(sid, await store.running_ids())

    async def test_wrong_moves_are_refused(self):
        sid = await self.submit_ok(CLEAN)
        self.assertEqual((await self.wait(sid))["status"], "ingested")
        self.assertEqual((await self.respond(sid, "continue")).status_code, 409)
        self.assertEqual((await self.admin(sid, "retry-load")).status_code, 409)
        with self.assertRaises(store.Conflict):
            await store.transition(sid, State.LOADING, State.INGESTED, "test")
        with self.assertRaises(InvalidTransition):
            await store.transition(sid, State.INGESTED, State.LOADING, "test")
        self.assertEqual((await store.get(sid))["status"], "ingested")
        self.assertIsNone(await store.claim(sid))          # ended submissions are never claimed

    # -- 10. permissions -----------------------------------------------------------------
    async def test_write_access_comes_from_the_space(self):
        await spaces.add_member(self.space["space_id"], EDITOR, "editor")
        await spaces.add_member(self.space["space_id"], VIEWER, "viewer")
        submitted = await self.submit(user=EDITOR)
        self.assertEqual(submitted.status_code, 202, submitted.text)
        self.assertEqual((await self.wait(submitted.json()["submission_id"]))["status"], "ingested")
        self.assertEqual((await self.submit(user=VIEWER)).status_code, 403)
        self.assertEqual((await self.submit(user=OTHER)).status_code, 403)
        self.assertEqual((await self.submit(space={"slug": "no-such-space"})).status_code, 404)

    async def test_a_graph_of_another_space_is_refused(self):
        sid = await self.submit_ok(CLEAN)
        self.assertEqual((await self.wait(sid))["status"], "ingested")
        other_space = await self.new_space("private")
        response = await self.submit(SECOND, space=other_space, graph=self.graph)
        self.assertEqual(response.status_code, 409, response.text)

    async def test_submissions_are_visible_to_their_submitter_and_admins_only(self):
        sid = await self.submit_ok(PHONE)
        self.assertEqual((await self.wait(sid))["status"], "awaiting_submitter")
        other = self.headers(OTHER)
        self.assertEqual((await self.client.get(f"/api/submissions/{sid}", headers=other)).status_code, 404)
        self.assertEqual((await self.respond(sid, "continue", user=OTHER)).status_code, 404)
        self.assertEqual((await self.client.get("/api/submissions", headers=other)).json()["submissions"], [])
        self.assertEqual((await self.client.get("/api/submissions?all=true", headers=other)).status_code, 403)

        mine = (await self.client.get("/api/submissions", headers=self.headers())).json()["submissions"]
        self.assertEqual([s["submission_id"] for s in mine], [sid])
        self.assertEqual((await self.client.get("/api/submissions?space=no-such-space",
                                                headers=self.headers())).status_code, 404)
        self.assertEqual((await self.get(sid, user=ADMIN))["submission_id"], sid)
        everyone = (await self.client.get("/api/submissions?all=true", headers=self.headers(ADMIN))).json()
        self.assertIn(sid, [s["submission_id"] for s in everyone["submissions"]])
        self.assertEqual((await self.admin(sid, "orphan", user=OWNER)).status_code, 403)
        await self.respond(sid, "stop")

    async def test_space_owner_sees_submissions_into_the_space_but_does_not_answer(self):
        await spaces.add_member(self.space["space_id"], EDITOR, "editor")
        await spaces.add_member(self.space["space_id"], VIEWER, "viewer")
        sid = await self.submit_ok(PHONE, user=EDITOR)
        self.assertEqual((await self.wait(sid))["status"], "awaiting_submitter")

        # the owner (OWNER created the space) sees it and lists the space's submissions
        self.assertEqual((await self.get(sid, user=OWNER))["submitter"], EDITOR)
        listed = await self.client.get(f"/api/submissions?space={self.space['slug']}", headers=self.headers(OWNER))
        self.assertEqual([s["submission_id"] for s in listed.json()["submissions"]], [sid])
        # it isn't one of the owner's own submissions
        mine = await self.client.get("/api/submissions", headers=self.headers(OWNER))
        self.assertEqual(mine.json()["submissions"], [])
        # only the submitter answers the flag
        self.assertEqual((await self.respond(sid, "continue", user=OWNER)).status_code, 403)
        self.assertEqual((await self.admin(sid, "orphan", user=OWNER)).status_code, 403)

        # other members of the space and outsiders don't see it
        for who in (VIEWER, OTHER):
            response = await self.client.get(f"/api/submissions/{sid}", headers=self.headers(who))
            self.assertEqual(response.status_code, 404, who)
            response = await self.client.get(f"/api/submissions?space={self.space['slug']}", headers=self.headers(who))
            self.assertEqual(response.status_code, 403, who)
        self.assertEqual((await self.respond(sid, "continue", user=EDITOR)).status_code, 200)
        self.assertEqual((await self.wait(sid))["status"], "ingested")

    async def test_owner_of_a_parent_space_sees_submissions_into_its_subspaces(self):
        child_slug = "it-" + uuid.uuid4().hex[:12]
        self.space_slugs.append(child_slug)
        child = await spaces.create_space(child_slug, "Subspace", None, EDITOR,
                                          parent_space_id=self.space["space_id"])
        graph = self.new_graph()
        sid = await self.submit_ok(CLEAN, user=EDITOR, space=child, graph=graph)
        self.assertEqual((await self.wait(sid))["status"], "ingested")
        self.assertEqual((await self.get(sid, user=OWNER))["submitter"], EDITOR)
        response = await self.client.get(f"/api/submissions/{sid}", headers=self.headers(OTHER))
        self.assertEqual(response.status_code, 404)

    # -- 11. a failed load and the admin actions -------------------------------------------
    async def _failed_load(self, graph):
        real_update = graphstore.update

        async def refuse_loads(text, timeout=1800.0):
            if "ADD SILENT" in text:
                raise graphstore.GraphStoreError("simulated triple store failure")
            return await real_update(text, timeout)

        with patch.object(graphstore, "update", side_effect=refuse_loads):
            sid = await self.submit_ok(CLEAN, graph=graph)
            rec = await self.wait(sid)
        self.assertEqual(rec["status"], "load_failed")
        self.assertIn("simulated", rec["error"])
        # the staging graph is kept for the admin; nothing reached the destination
        self.assertTrue(await self.graph_exists(coll.staging_graph(self.space["slug"], sid)))
        self.assertFalse(await self.graph_exists(graph))
        return sid

    async def test_failed_load_then_retry_loads(self):
        sid = await self._failed_load(self.graph)
        response = await self.admin(sid, "retry-load")
        self.assertEqual(response.status_code, 200, response.text)
        rec = await self.wait(sid)
        self.assertEqual(rec["status"], "ingested")
        self.assertIn((EX.cell, EX.locatedIn, EX.region), await self.triples(self.graph))
        self.assertFalse(await self.graph_exists(coll.staging_graph(self.space["slug"], sid)))

    async def test_failed_load_then_cancel_drops_the_staging_graph(self):
        graph = self.new_graph()
        sid = await self._failed_load(graph)
        self.assertEqual((await self.admin(sid, "cancel-load")).status_code, 422)  # needs a reason
        response = await self.admin(sid, "cancel-load", reason="test: triple store refused the data")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.get(sid))["status"], "load_cancelled")
        self.assertFalse(await self.graph_exists(coll.staging_graph(self.space["slug"], sid)))
        self.assertFalse(await self.graph_exists(graph))
        self.assertFalse(self.files_kept(sid))
