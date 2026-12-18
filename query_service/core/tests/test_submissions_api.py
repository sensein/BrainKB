"""Staged ingestion end to end, with Postgres and Oxigraph replaced by fakes:
the submit endpoint, the pipeline runner, responding to flags, and admin actions."""

import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("QUERY_SERVICE_JWT_SECRET_KEY", "brainkb-local-test-secret")

import httpx
from fastapi import FastAPI
from jose import jwt
from rdflib import Graph

from core import security
from core.ingestion import graphstore, pipeline, store
from core.ingestion.states import RUNNING, State, check_transition
from core.routers import submissions

USER = {"id": 7, "email": "researcher@example.org"}
SPACE = {"space_id": "s1", "slug": "lab", "visibility": "private", "owner": USER["email"]}
GRAPH = "https://brainkb.org/graph/lab/cells/"
TTL = (
    "@prefix ex: <https://example.org/brain/> .\n"
    'ex:region a ex:BrainRegion ; ex:label "Synthetic region"@en .\n'
)


class FakeStore:
    """In-memory stand-in for core.ingestion.store with the same transition rules."""

    def __init__(self):
        self.rows, self.events = {}, []

    async def create(self, record, actor):
        now = time.time()
        self.rows[record["submission_id"]] = {**record, "reports": {}, "responses": [], "error": None,
                                              "waiting_after": None, "claimed_at": None,
                                              "created_at": now, "updated_at": now}
        self.events.append((record["submission_id"], None, record["status"], "submit", actor))

    async def get(self, sid):
        row = self.rows.get(sid)
        return dict(row) if row else None

    async def events_for(self, sid):
        return [e for e in self.events if e[0] == sid]

    async def transition(self, sid, expected, new, actor, *, reason=None, report=None,
                         waiting_after=None, response=None, error=None):
        process = check_transition(expected, new)
        row = self.rows[sid]
        if row["status"] != State(expected).value:
            raise store.Conflict("moved")
        row.update(status=State(new).value, updated_at=time.time(),
                   waiting_after=State(waiting_after).value if waiting_after else None)
        if report is not None:
            row["reports"][report.get("process") or process] = report
        if response is not None:
            row["responses"].append(response)
        if error:
            row["error"] = error
        self.events.append((sid, State(expected).value, State(new).value, process, actor))
        return process

    async def claim(self, sid, stale_seconds=600):
        row = self.rows.get(sid)
        if row and State(row["status"]) in RUNNING and row["claimed_at"] is None:
            row["claimed_at"] = time.time()
            return dict(row)
        return None

    async def release(self, sid):
        self.rows[sid]["claimed_at"] = None


class FakeTripleStore:
    def __init__(self):
        self.graphs = {}
        self.updates = []

    async def put_graph(self, iri, graph, timeout=600.0):
        self.graphs[iri] = Graph() + graph

    async def update(self, text, timeout=1800.0):
        self.updates.append(text)
        if "fail-load" in text:
            raise graphstore.GraphStoreError("boom")

    async def drop_graphs(self, *iris):
        self.updates.append(" ;\n".join(f"DROP SILENT GRAPH <{i}>" for i in iris))
        for i in iris:
            self.graphs.pop(i, None)


class SubmissionsApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fs, self.ts = FakeStore(), FakeTripleStore()
        app = FastAPI()
        app.include_router(submissions.router, prefix="/api")
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        token = jwt.encode({"sub": USER["email"], "scopes": ["read", "write"]},
                           security.SECRET_KEY, algorithm=security.ALGORITHM)
        self.headers = {"Authorization": f"Bearer {token}"}
        self.is_admin = AsyncMock(return_value=False)
        self.member_role = AsyncMock(return_value=None)
        self.enqueued = []
        patches = [
            patch.dict(os.environ, {"SUBMISSION_FILES_DIR": tmp.name}),
            patch.object(security, "get_user", new_callable=AsyncMock, return_value=USER),
            patch.object(submissions.rbac, "has_capability", new_callable=AsyncMock, return_value=True),
            patch.object(submissions.rbac, "is_admin", self.is_admin),
            patch.object(submissions.sp, "get_space", new_callable=AsyncMock, return_value=SPACE),
            patch.object(submissions.sp, "can_write_space", new_callable=AsyncMock, return_value=(True, "owner")),
            patch.object(submissions.sp, "renamed_graph", new_callable=AsyncMock, return_value=None),
            patch.object(submissions.sp, "member_role", self.member_role),
            patch.object(submissions.sp, "get_space_for_graph", new_callable=AsyncMock, return_value=SPACE),
            patch.object(submissions.reserved, "check_allowed", new_callable=AsyncMock, return_value=(True, "")),
            patch.object(submissions.pipeline, "enqueue", side_effect=self.enqueued.append),
        ]
        for name in ("create", "get", "transition", "claim", "release"):
            patches.append(patch.object(store, name, getattr(self.fs, name)))
        patches.append(patch.object(store, "events", self.fs.events_for))
        for name in ("put_graph", "update", "drop_graphs"):
            patches.append(patch.object(graphstore, name, getattr(self.ts, name)))
        # Load's side effects outside the graph store
        patches += [
            patch("core.provenance.count_graph_triples", new_callable=AsyncMock, return_value=3),
            patch("core.provenance.write_provenance", new_callable=AsyncMock, return_value=True),
            patch("core.indexing.enqueue_ingest", new_callable=AsyncMock),
            patch.object(pipeline, "_graph_lock", _NoLock),
            patch.object(pipeline, "_create_graph", new_callable=AsyncMock),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def submit(self, text=TTL, name="data.ttl", **form):
        data = {"space_slug": "lab", "graph_iri": GRAPH, "human_subjects": "false",
                "policy_consent": "true", **form}
        return await self.client.post("/api/submissions", data=data, headers=self.headers,
                                      files=[("files", (name, text.encode(), "text/turtle"))])

    async def test_non_curated_submission_is_ingested(self):
        r = await self.submit()
        self.assertEqual(r.status_code, 202, r.text)
        sid = r.json()["submission_id"]
        self.assertEqual(self.enqueued, [sid])
        await pipeline.run(sid)
        rec = self.fs.rows[sid]
        self.assertEqual(rec["status"], "ingested", rec["reports"])
        self.assertEqual([e[2] for e in self.fs.events],
                         ["checking_file", "screening", "validating_data", "connecting", "loading", "ingested"])
        load = self.ts.updates[-1]
        self.assertIn(f"ADD SILENT <https://brainkb.org/staging/lab/{sid}> TO <{GRAPH}>", load)
        self.assertIn(f"DROP SILENT GRAPH <https://brainkb.org/staging/lab/{sid}>", load)
        staged = self.ts.graphs[f"https://brainkb.org/staging/lab/{sid}"]
        self.assertGreater(len(staged), 2)  # the data plus the collection
        self.assertEqual(len(rec["files"]), 1)
        self.assertEqual(len(rec["files"][0]["sha256"]), 64)

        detail = await self.client.get(f"/api/submissions/{sid}", headers=self.headers)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["status"], "ingested")

    async def test_bad_file_ends_in_validation_failed_and_cleans_up(self):
        sid = (await self.submit("ex:a ex:b .")).json()["submission_id"]
        await pipeline.run(sid)
        rec = self.fs.rows[sid]
        self.assertEqual(rec["status"], "validation_failed")
        self.assertEqual(rec["reports"]["file_check"]["findings"][0]["check"], "parse")
        self.assertIn("DROP SILENT GRAPH", self.ts.updates[-1])

    async def test_flags_wait_for_the_submitter_then_continue(self):
        text = "@prefix ex: <https://example.org/> . ex:d ex:phone \"617 555 0100\" .\n"
        sid = (await self.submit(text)).json()["submission_id"]
        await pipeline.run(sid)
        rec = self.fs.rows[sid]
        self.assertEqual(rec["status"], "awaiting_submitter")
        self.assertEqual(rec["waiting_after"], "screening")
        self.assertNotIn("617", str(rec["reports"]))

        r = await self.client.post(f"/api/submissions/{sid}/respond", json={"answer": "continue"},
                                   headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "validating_data")
        await pipeline.run(sid)
        self.assertEqual(self.fs.rows[sid]["status"], "ingested")
        self.assertEqual(self.fs.rows[sid]["responses"][0]["answer"], "continue")

    async def test_stop_at_flags(self):
        text = "@prefix ex: <https://example.org/> . ex:d ex:phone \"617 555 0100\" .\n"
        sid = (await self.submit(text)).json()["submission_id"]
        await pipeline.run(sid)
        r = await self.client.post(f"/api/submissions/{sid}/respond", json={"answer": "stop"},
                                   headers=self.headers)
        self.assertEqual(r.json()["status"], "stopped_by_submitter")
        r = await self.client.post(f"/api/submissions/{sid}/respond", json={"answer": "continue"},
                                   headers=self.headers)
        self.assertEqual(r.status_code, 409)

    async def test_failed_load_needs_an_admin(self):
        sid = (await self.submit()).json()["submission_id"]
        self.fs.rows[sid]["graph_iri"] = "https://brainkb.org/graph/lab/fail-load/"
        await pipeline.run(sid)
        self.assertEqual(self.fs.rows[sid]["status"], "load_failed")

        r = await self.client.post(f"/api/submissions/{sid}/retry-load", json={}, headers=self.headers)
        self.assertEqual(r.status_code, 403)
        self.is_admin.return_value = True
        r = await self.client.post(f"/api/submissions/{sid}/cancel-load", json={}, headers=self.headers)
        self.assertEqual(r.status_code, 422)  # the cause is required
        r = await self.client.post(f"/api/submissions/{sid}/cancel-load", json={"reason": "bad data"},
                                   headers=self.headers)
        self.assertEqual(r.json()["status"], "load_cancelled")

    async def test_submit_refusals(self):
        r = await self.submit(policy_consent="false")
        self.assertEqual(r.status_code, 422)
        r = await self.submit(human_subjects="true")
        self.assertEqual(r.status_code, 422)  # no affirmation or approval reference
        with patch.object(submissions.sp, "can_write_space", new_callable=AsyncMock,
                          return_value=(False, "viewer")):
            r = await self.submit()
        self.assertEqual(r.status_code, 403)
        with patch.object(submissions.sp, "get_space_for_graph", new_callable=AsyncMock,
                          return_value={**SPACE, "space_id": "other"}):
            r = await self.submit()
        self.assertEqual(r.status_code, 409)
        with patch.dict(os.environ, {"SUBMISSION_MAX_BYTES": "10"}):
            r = await self.submit()
        self.assertEqual(r.status_code, 413)
        r = await self.submit(provenance='{"colour": "blue"}')
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.fs.rows, {})

    async def test_new_graph_is_marked(self):
        with patch.object(submissions.sp, "get_space_for_graph", new_callable=AsyncMock, return_value=None):
            r = await self.submit()
        self.assertTrue(r.json()["new_graph"])

    async def test_others_cannot_see_a_submission(self):
        sid = (await self.submit()).json()["submission_id"]
        self.fs.rows[sid]["submitter"] = "someone@else.org"
        r = await self.client.get(f"/api/submissions/{sid}", headers=self.headers)
        self.assertEqual(r.status_code, 404)
        self.member_role.return_value = "editor"
        r = await self.client.get(f"/api/submissions/{sid}", headers=self.headers)
        self.assertEqual(r.status_code, 404)

    async def test_space_owner_sees_but_does_not_answer(self):
        sid = (await self.submit()).json()["submission_id"]
        self.fs.rows[sid]["submitter"] = "someone@else.org"
        self.member_role.return_value = "owner"
        r = await self.client.get(f"/api/submissions/{sid}", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        r = await self.client.post(f"/api/submissions/{sid}/respond", json={"answer": "continue"},
                                   headers=self.headers)
        self.assertEqual(r.status_code, 403)


class _NoLock:
    def __init__(self, *_):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


if __name__ == "__main__":
    unittest.main()
