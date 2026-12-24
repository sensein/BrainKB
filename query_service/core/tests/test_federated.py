"""Federated queries: spotting SERVICE in a query, and which roles may use it. Offline."""
import asyncio
import unittest
from unittest.mock import patch

from .. import rbac
from ..federated import uses_service


class UsesServiceTests(unittest.TestCase):
    def test_service_is_found(self):
        for q in (
            "SELECT * WHERE { SERVICE <https://query.wikidata.org/sparql> { ?s ?p ?o } }",
            "select * where { service <https://x/sparql> { ?s ?p ?o } }",
            "SELECT * WHERE { SERVICE SILENT ?endpoint { ?s ?p ?o } }",
            "SELECT * WHERE { ?s ?p ?o OPTIONAL { SERVICE<https://x/sparql>{ ?s ?q ?r } } }",
            "SELECT * WHERE {\n# a comment\nSERVICE <https://x/sparql> { ?s ?p ?o } }",
            "SELECT * WHERE { SER\\u0056ICE <https://x/sparql> { ?s ?p ?o } }",      # escaped V
        ):
            self.assertTrue(uses_service(q), q)

    def test_the_word_elsewhere_is_not_a_federated_query(self):
        for q in (
            "SELECT ?service WHERE { ?service a <https://example.org/Service> }",
            'SELECT * WHERE { ?s <https://example.org/p> "a service { x }" }',
            "PREFIX service: <https://example.org/service/> SELECT * WHERE { ?s service:of ?o }",
            "PREFIX ex: <https://example.org/> SELECT * WHERE { ?s ex:service ?o }",
            "SELECT * WHERE { ?s ?p ?o } # SERVICE <https://x/sparql>",
            "SELECT * WHERE { ?s <https://example.org/service> ?o }",
            "",
        ):
            self.assertFalse(uses_service(q), q)

    def test_an_unreadable_query_counts_as_federated(self):
        self.assertTrue(uses_service('SELECT * WHERE { ?s ?p "unclosed } SERVICE <https://x/sparql> { ?s ?p ?o }'))


class FederatedCapabilityTests(unittest.TestCase):
    def caps(self, roles, granted=()):
        async def active_roles(_email):
            return set(roles)

        async def none(_arg):
            return set(granted)

        async def no_role_grants(_roles):
            return set()

        with patch.object(rbac, "active_roles", active_roles), patch.object(rbac, "granted_capabilities", none), \
                patch.object(rbac, "role_granted_capabilities", no_role_grants):
            return asyncio.run(rbac.capabilities("someone@example.org"))

    def test_analyst_and_admins_may_run_federated_queries(self):
        self.assertEqual(self.caps({"Analyst"}), {rbac.READ_PRIVATE, rbac.SPARQL_FEDERATED})
        self.assertIn(rbac.SPARQL_FEDERATED, self.caps({"Admin"}))
        self.assertIn(rbac.SPARQL_FEDERATED, self.caps({"SuperAdmin"}))

    def test_other_roles_may_not(self):
        for role in ("Curator", "Reviewer", "Submitter"):
            self.assertNotIn(rbac.SPARQL_FEDERATED, self.caps({role}), role)
        self.assertEqual(self.caps(set()), set())

    def test_roles_add_up(self):
        caps = self.caps({"Curator", "Analyst"})
        self.assertTrue({rbac.INGEST, rbac.CREATE_PRIVATE_SPACE, rbac.SPARQL_FEDERATED} <= caps)
        self.assertNotIn(rbac.SPARQL_ADMIN, caps)          # an analyst is not an admin

    def test_it_can_be_granted_to_one_user(self):
        self.assertIn(rbac.SPARQL_FEDERATED, rbac.GRANTABLE_CAPS)
        self.assertIn(rbac.SPARQL_FEDERATED, self.caps({"Curator"}, granted={rbac.SPARQL_FEDERATED}))
