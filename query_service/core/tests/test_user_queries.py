"""/query/sparql/ for people who are not admins: only their graphs, never the admin token. Offline."""
import asyncio
import unittest
from unittest.mock import patch, AsyncMock

from fastapi import HTTPException

from core import rbac, storage_api
from core.routers import query as query_router

ENV = {"STORAGE_API_URL": "http://storage/", "STORAGE_API_TOKEN": "qlv_admin",
       "STORAGE_API_USER_TOKEN": "qlv_user", "STORAGE_API_ANALYST_TOKEN": "qlv_analyst"}
USER = {"email": "a@example.org"}
SELECT = "SELECT * WHERE { ?s ?p ?o }"
FEDERATED = "SELECT * WHERE { SERVICE <https://query.wikidata.org/sparql> { ?s ?p ?o } }"


class FakeClient:
    def __init__(self):
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url, json, headers))

        class R:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {"results": {"bindings": []}}
        return R()


class Tokens(unittest.TestCase):
    def test_user_query_sends_graphs_and_the_user_token(self):
        c = FakeClient()
        with patch.object(storage_api, "load_environment", lambda: ENV):
            storage_api.query_as_user(SELECT, ["urn:g1"], client=c)
            storage_api.query_as_user(FEDERATED, ["urn:g1"], federated=True, client=c)
        self.assertEqual(c.calls[0][1], {"query": SELECT, "graphs": ["urn:g1"]})
        self.assertEqual(c.calls[0][2]["Authorization"], "Bearer qlv_user")
        self.assertEqual(c.calls[1][2]["Authorization"], "Bearer qlv_analyst")

    def test_a_missing_user_token_is_an_error_not_the_admin_token(self):
        env = {k: v for k, v in ENV.items() if k != "STORAGE_API_USER_TOKEN"}
        c = FakeClient()
        with patch.object(storage_api, "load_environment", lambda: env):
            with self.assertRaises(storage_api.StorageApiError):
                storage_api.query_as_user(SELECT, ["urn:g1"], client=c)
        self.assertEqual(c.calls, [])


class Route(unittest.TestCase):
    def call(self, sparql, caps, graphs=("urn:pub",)):
        self.admin = AsyncMock(return_value={"status": "success", "message": "admin"})
        self.user = AsyncMock(return_value={"status": "success", "message": "user"})
        readable = AsyncMock(return_value=list(graphs))
        with patch.object(rbac, "capabilities", AsyncMock(return_value=set(caps))), \
             patch.object(query_router, "fetch_data_gdb_async", self.admin), \
             patch.object(query_router, "fetch_user_query_async", self.user), \
             patch.object(query_router, "readable_graphs_for", readable):
            return asyncio.run(query_router.sparql_query(USER, sparql))

    def test_admin_queries_every_graph(self):
        self.assertEqual(self.call(SELECT, {rbac.SPARQL_ADMIN})["message"], "admin")
        self.user.assert_not_called()

    def test_others_query_only_their_graphs(self):
        self.assertEqual(self.call(SELECT, set(), graphs=["urn:pub", "urn:mine"])["message"], "user")
        self.user.assert_awaited_once_with(SELECT, ["urn:pub", "urn:mine"], False)
        self.admin.assert_not_called()

    def test_federated_needs_the_capability(self):
        with self.assertRaises(HTTPException) as e:
            self.call(FEDERATED, set())
        self.assertEqual(e.exception.status_code, 403)
        self.user.assert_not_called()

    def test_analyst_runs_a_federated_query_on_their_graphs(self):
        self.call(FEDERATED, {rbac.SPARQL_FEDERATED})
        self.user.assert_awaited_once_with(FEDERATED, ["urn:pub"], True)

    def test_no_readable_graphs_is_refused(self):
        with self.assertRaises(HTTPException) as e:
            self.call(SELECT, set(), graphs=[])
        self.assertEqual(e.exception.status_code, 403)
        self.user.assert_not_called()

    def test_registry_failure_is_refused(self):
        with patch.object(rbac, "capabilities", AsyncMock(return_value=set())), \
             patch.object(query_router, "readable_graphs_for", AsyncMock(side_effect=RuntimeError("down"))), \
             patch.object(query_router, "fetch_user_query_async", AsyncMock()) as user:
            with self.assertRaises(HTTPException) as e:
                asyncio.run(query_router.sparql_query(USER, SELECT))
        self.assertEqual(e.exception.status_code, 503)
        user.assert_not_called()


if __name__ == "__main__":
    unittest.main()
