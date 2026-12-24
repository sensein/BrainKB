"""The Storage API as the graph database (GRAPHDATABASE_TYPE=STORAGE_API). Offline: the API is faked."""
import json
import unittest
from unittest.mock import patch

import httpx

from .. import graph_database_connection_manager as gdb
from .. import storage_api

ENV = {"GRAPHDATABASE_TYPE": "STORAGE_API", "STORAGE_API_URL": "http://storage/", "STORAGE_API_TOKEN": "qlv_test",
       "GRAPHDATABASE_HOSTNAME": "unused", "GRAPHDATABASE_PORT": 0}
SELECT = {"head": {"vars": ["s"]}, "results": {"bindings": [{"s": {"type": "uri", "value": "urn:a"}}]}}


def fake(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"api": "ok", "storage": "ok"})
        body = request.read().decode()
        if "refuse-me" in body:
            return httpx.Response(422, json={"detail": {"code": "service", "message": "SERVICE is not allowed"}})
        if request.url.path == "/query":
            return httpx.Response(200, json=SELECT)
        return httpx.Response(200, json={"tx_id": "tx_1", "lsn": 1, "status": "APPLIED", "inserted": 1, "deleted": 0})
    return httpx.Client(transport=httpx.MockTransport(handler))


class StorageApiClientTests(unittest.TestCase):
    def setUp(self):
        self.seen = []
        self.client = fake(self.seen)
        p = patch.object(storage_api, "load_environment", lambda: ENV)
        p.start()
        self.addCleanup(p.stop)

    def test_query_sends_the_token_and_the_graph_list(self):
        self.assertEqual(storage_api.query("SELECT ?s WHERE { ?s ?p ?o }", ["urn:g"], client=self.client), SELECT)
        request = self.seen[-1]
        self.assertEqual(str(request.url), "http://storage/query")
        self.assertEqual(request.headers["authorization"], "Bearer qlv_test")
        self.assertEqual(json.loads(request.read()), {"query": "SELECT ?s WHERE { ?s ?p ?o }", "graphs": ["urn:g"]})
        storage_api.query("ASK {}", client=self.client)
        self.assertNotIn("graphs", json.loads(self.seen[-1].read()))

    def test_update_goes_to_the_update_endpoint(self):
        result = storage_api.update("INSERT DATA { <urn:a> <urn:p> <urn:b> }", client=self.client)
        self.assertEqual(result["status"], "APPLIED")
        self.assertEqual(self.seen[-1].url.path, "/sparql-update")

    def test_a_refusal_carries_the_code(self):
        with self.assertRaises(storage_api.StorageApiError) as e:
            storage_api.query("refuse-me", client=self.client)
        self.assertEqual((e.exception.status, e.exception.code), (422, "service"))
        self.assertIn("SERVICE is not allowed", str(e.exception))

    def test_missing_settings_are_an_error(self):
        with patch.object(storage_api, "load_environment", lambda: {"GRAPHDATABASE_TYPE": "STORAGE_API"}):
            with self.assertRaises(storage_api.StorageApiError):
                storage_api.query("ASK {}", client=self.client)
            self.assertFalse(storage_api.healthy(self.client))

    def test_health(self):
        self.assertTrue(storage_api.healthy(self.client))


class ConnectionManagerTests(unittest.TestCase):
    """fetch_data_gdb / insert_data_gdb keep their result shape, whatever the database type."""

    def setUp(self):
        for target, name in ((gdb, "_get_cached_env"), (storage_api, "load_environment")):
            p = patch.object(target, name, lambda: ENV)
            p.start()
            self.addCleanup(p.stop)

    def test_fetch_uses_the_storage_api(self):
        with patch.object(storage_api, "query", return_value=SELECT) as q:
            self.assertEqual(gdb.fetch_data_gdb("SELECT ?s WHERE { ?s ?p ?o }"), {"status": "success", "message": SELECT})
        q.assert_called_once_with("SELECT ?s WHERE { ?s ?p ?o }")

    def test_fetch_reports_a_refusal_as_fail(self):
        with patch.object(storage_api, "query", side_effect=storage_api.StorageApiError(422, "service: no", "service")):
            self.assertEqual(gdb.fetch_data_gdb("x"), {"status": "fail", "message": "service: no"})

    def test_insert_wraps_the_data_in_insert_data(self):
        with patch.object(storage_api, "update", return_value={"status": "APPLIED"}) as u:
            result = gdb.insert_data_gdb("GRAPH <urn:g> { <urn:a> <urn:p> <urn:b> }")
        self.assertEqual(result["status"], "success")
        sent = u.call_args[0][0]
        self.assertTrue(sent.startswith("INSERT DATA {") and "GRAPH <urn:g>" in sent and sent.rstrip().endswith("}"))

    def test_insert_reports_a_refusal_as_fail(self):
        with patch.object(storage_api, "update", side_effect=storage_api.StorageApiError(422, "reserved_graph: no")):
            self.assertEqual(gdb.insert_data_gdb("x")["status"], "fail")

    def test_there_is_no_raw_endpoint(self):
        gdb._ENDPOINT_CACHE.clear()
        with self.assertRaises(ValueError):
            gdb._get_endpoint("post")
        gdb._ENDPOINT_CACHE.clear()

    def test_other_database_types_are_unchanged(self):
        self.assertFalse(storage_api.enabled({"GRAPHDATABASE_TYPE": "OXIGRAPH"}))
        self.assertFalse(storage_api.enabled({}))


class ResponseHelperTests(unittest.TestCase):
    """The helpers spaces, provenance and search use: they return the database's HTTP response."""

    def setUp(self):
        self.calls = []
        for target, name in ((gdb, "_get_cached_env"), (storage_api, "load_environment")):
            p = patch.object(target, name, lambda: ENV)
            p.start()
            self.addCleanup(p.stop)

        async def apost(path, timeout, **kwargs):
            self.calls.append((path, kwargs))
            return httpx.Response(200, json={})
        p = patch.object(storage_api, "_apost", apost)
        p.start()
        self.addCleanup(p.stop)

    def run_(self, coro):
        import asyncio
        return asyncio.run(coro)

    def test_query_asks_for_the_format_the_caller_wants(self):
        self.run_(gdb.sparql_query_response("CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", accept="text/turtle"))
        self.assertEqual(self.calls[-1], ("/query", {"json": {"query": "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }",
                                                             "format": "turtle"}}))
        self.run_(gdb.sparql_query_response("ASK {}"))
        self.assertEqual(self.calls[-1][1]["json"]["format"], "json")

    def test_update(self):
        self.run_(gdb.sparql_update_response("DROP SILENT GRAPH <urn:g>"))
        self.assertEqual(self.calls[-1], ("/sparql-update", {"json": {"update": "DROP SILENT GRAPH <urn:g>"}}))

    def test_graph_upload_names_the_graph(self):
        self.run_(gdb.graph_store_post_response("urn:g", b"<urn:a> <urn:p> <urn:b> .", "text/turtle"))
        path, kwargs = self.calls[-1]
        self.assertEqual(path, "/graph")
        self.assertEqual(kwargs["data"], {"graph": "urn:g", "format": "turtle"})
        self.assertEqual(kwargs["files"]["file"][0], "data.ttl")

    def test_ingest_upload_goes_to_the_storage_api(self):
        class NoClient:                                   # the job's Oxigraph connection must not be used
            async def post(self, *a, **k):
                raise AssertionError("Oxigraph was called")
        r = self.run_(gdb.upload_to_graph(NoClient(), "urn:g", b"<urn:a> <urn:p> <urn:b> .", "application/n-triples"))
        self.assertEqual(r.status_code, 200)
        path, kwargs = self.calls[-1]
        self.assertEqual((path, kwargs["data"]), ("/graph", {"graph": "urn:g", "format": "ntriples"}))
        self.assertEqual(gdb.graph_store_endpoint(), "http://storage/graph")

