"""Service-free tests for staged ingestion: states, file check, screening, data validation."""

import json
import os
import unittest

os.environ.setdefault("QUERY_SERVICE_JWT_SECRET_KEY", "brainkb-local-test-secret")

from rdflib import Graph, Literal, URIRef
from rdflib.namespace import DCTERMS, RDF

from core.ingestion import collection as coll
from core.ingestion.data_validation import skolemize, validate_data
from core.ingestion.file_check import UploadedFile, check_files, remote_contexts
from core.ingestion.findings import BLOCK, FLAG, NOTE, report
from core.ingestion.screen import screen
from core.ingestion.states import (
    END_STATES, RUNNING, TRANSITIONS, InvalidTransition, State, after_response, check_transition,
)

TTL = (
    "@prefix ex: <https://example.org/brain/> .\n"
    'ex:region a ex:BrainRegion ; ex:label "Synthetic region"@en ; '
    'ex:count "2"^^<http://www.w3.org/2001/XMLSchema#integer> .\n'
)


def ttl(text, name="data.ttl"):
    return UploadedFile(name=name, content=text.encode("utf-8"))


def parsed(text):
    findings, g = check_files([ttl(text)])
    assert g is not None, findings
    return g


def outcomes(findings, check=None):
    return [f.outcome for f in findings if check is None or f.check == check]


class StateTests(unittest.TestCase):
    def test_end_states_have_no_way_out(self):
        for (frm, _to) in TRANSITIONS:
            self.assertNotIn(frm, END_STATES, frm)

    def test_every_non_end_state_can_move(self):
        sources = {frm for frm, _ in TRANSITIONS}
        for s in State:
            if s not in END_STATES:
                self.assertIn(s, sources, s)

    def test_invalid_move_is_refused(self):
        with self.assertRaises(InvalidTransition):
            check_transition(State.CHECKING_FILE, State.INGESTED)
        with self.assertRaises(InvalidTransition):
            check_transition(State.INGESTED, State.LOADING)
        self.assertEqual(check_transition(State.LOAD_FAILED, State.LOADING), "retry_load")

    def test_continue_goes_to_the_step_after_the_one_that_asked(self):
        self.assertEqual(after_response(State.SCREENING, False, True, False), State.VALIDATING_DATA)
        self.assertEqual(after_response(State.SCREENING, True, True, False), State.VALIDATING_MODEL)
        self.assertEqual(after_response(State.CONNECTING, False, True, False), State.LOADING)
        self.assertEqual(after_response(State.CONNECTING, False, True, True), State.IN_REVIEW)
        self.assertEqual(after_response(State.VALIDATING_MODEL, True, False, False), State.LOADING)
        with self.assertRaises(InvalidTransition):
            after_response(State.VALIDATING_DATA, False, True, False)

    def test_running_and_waiting_are_disjoint(self):
        self.assertFalse(RUNNING & END_STATES)


class FileCheckTests(unittest.TestCase):
    def test_valid_turtle(self):
        findings, g = check_files([ttl(TTL)])
        self.assertEqual(findings, [])
        self.assertEqual(len(g), 3)

    def test_not_utf8(self):
        findings, g = check_files([UploadedFile("x.ttl", b"\xff\xfe\x00bad")])
        self.assertIsNone(g)
        self.assertEqual(findings[0].check, "utf8")

    def test_wrong_format(self):
        findings, _ = check_files([ttl('{"a": 1}', "x.ttl")])
        self.assertEqual(findings[0].check, "format")
        self.assertIn("JSON", findings[0].message)
        findings, _ = check_files([ttl("<html><body>hi</body></html>", "x.jsonld")])
        self.assertEqual(findings[0].check, "format")
        findings, _ = check_files([ttl(TTL, "x.nt")])
        self.assertEqual(findings[0].check, "format")
        findings, _ = check_files([ttl(TTL, "x.csv")])
        self.assertEqual(findings[0].check, "format")

    def test_parse_error_names_the_file_and_all_failing_files_are_listed(self):
        findings, g = check_files([ttl("ex:a ex:b ex:c .", "one.ttl"), ttl(TTL, "ok.ttl"),
                                   ttl("<a> <b> .", "two.ttl")])
        self.assertIsNone(g)
        self.assertEqual([f.file for f in findings], ["one.ttl", "two.ttl"])
        self.assertTrue(all(f.check == "parse" for f in findings))

    def test_parse_error_gives_line_and_reason_but_not_the_text(self):
        bad_ttl = '@prefix ex: <https://example.org/> .\nex:a ex:p "SSN 123-45-6789 .\n'
        bad_nt = '<https://example.org/a> <https://example.org/p> "SSN 123-45-6789 .\n'
        findings, _ = check_files([ttl(bad_ttl, "a.ttl"), ttl(bad_nt, "b.nt")])
        self.assertEqual([f.check for f in findings], ["parse", "parse"])
        self.assertIn("line 2", findings[0].message)
        for f in findings:
            self.assertNotIn("123-45-6789", f.message)

    def test_jsonld_context_allow_list(self):
        doc = {"@context": "https://evil.example/ctx.jsonld", "@id": "https://example.org/a",
               "https://example.org/p": "v"}
        findings, g = check_files([ttl(json.dumps(doc), "x.jsonld")], allowed_contexts=["https://schema.org/"])
        self.assertIsNone(g)
        self.assertEqual(findings[0].check, "jsonld_context")
        inline = {"@context": {"ex": "https://example.org/"}, "@id": "ex:a", "ex:p": "v"}
        findings, g = check_files([ttl(json.dumps(inline), "x.jsonld")], allowed_contexts=[])
        self.assertEqual(findings, [])
        self.assertEqual(len(g), 1)

    def test_remote_contexts_found_anywhere(self):
        doc = {"@context": ["https://a/", {"@import": "https://b/"}],
               "@graph": [{"@context": "https://c/"}]}
        self.assertEqual(sorted(remote_contexts(doc)), ["https://a/", "https://b/", "https://c/"])

    def test_named_graphs_are_refused(self):
        doc = {"@context": {"ex": "https://example.org/"},
               "@id": "ex:g", "@graph": [{"@id": "ex:a", "ex:p": "v"}]}
        findings, g = check_files([ttl(json.dumps(doc), "x.jsonld")], allowed_contexts=[])
        self.assertIsNone(g)
        self.assertEqual(findings[0].check, "named_graphs")


class ScreenTests(unittest.TestCase):
    PRE = "@prefix ex: <https://example.org/> .\n"

    def test_clean_data_has_no_findings(self):
        self.assertEqual(screen(parsed(TTL), declared_human_subjects=False), [])

    def test_researcher_data_is_not_flagged(self):
        g = parsed(self.PRE + 'ex:p a ex:Researcher ; ex:name "Ada Lovelace" ; '
                              'ex:orcid "0000-0002-1825-0097" ; ex:affiliation "MIT" .')
        self.assertEqual(screen(g, declared_human_subjects=False), [])

    def test_secret_blocks_without_showing_the_value(self):
        key = "AKIA" + "ABCDEFGHIJKLMNOP"
        g = parsed(self.PRE + f'ex:cfg ex:note "key {key}" .')
        findings = screen(g, False)
        self.assertEqual(outcomes(findings, "secret"), [BLOCK])
        self.assertNotIn(key, json.dumps(report("screen", findings)))

    def test_ssn_and_birth_date_block(self):
        g = parsed(self.PRE + 'ex:d1 ex:note "SSN 123-45-6789" ; ex:dateOfBirth "1950-02-03" .')
        findings = screen(g, declared_human_subjects=True)
        self.assertEqual(outcomes(findings, "identifier"), [BLOCK, BLOCK])
        self.assertNotIn("123-45-6789", json.dumps(report("screen", findings)))

    def test_unclear_matches_and_combinations_flag(self):
        g = parsed(self.PRE + 'ex:d1 ex:birthYear "1950" ; ex:zipCode "02139" ; ex:sex "F" .')
        findings = screen(g, declared_human_subjects=True)
        self.assertNotIn(BLOCK, outcomes(findings))
        self.assertIn("combination", [f.check for f in findings])
        self.assertIn(FLAG, outcomes(findings, "identifier_unclear"))

    def test_age_over_89_flags_but_days_and_stage_do_not(self):
        g = parsed(self.PRE + 'ex:d1 ex:donorAge "93" ; ex:ageInDays "4000" ; ex:stage "95" ; ex:image "120" .')
        findings = screen(g, declared_human_subjects=True)
        self.assertEqual(outcomes(findings, "age_over_89"), [FLAG])

    def test_human_data_declared_none_blocks(self):
        g = parsed(self.PRE + 'ex:p1 a ex:Participant ; ex:label "P1" .')
        self.assertIn("undeclared_human_data", [f.check for f in screen(g, False)])
        self.assertEqual(screen(g, True), [])


class DataValidationTests(unittest.TestCase):
    def test_relative_iri_blocks(self):
        g = parsed('<relative/thing> <https://example.org/p> "v" .')
        findings = validate_data(g, provenance={}, license_=None, curated=False, public=False)
        self.assertEqual(outcomes(findings, "iri"), [BLOCK])
        self.assertIn("relative/thing", findings[0].message)

    def test_typed_literal_is_note_when_not_curated_block_when_curated(self):
        g = parsed('<https://example.org/a> <https://example.org/d> '
                   '"2020-13-45"^^<http://www.w3.org/2001/XMLSchema#date> .')
        self.assertEqual(outcomes(validate_data(g, provenance={}, license_=None, curated=False, public=False)),
                         [NOTE])
        curated = validate_data(g, provenance={}, license_=None, curated=True, public=False)
        self.assertIn(BLOCK, outcomes(curated, "typed_literal"))

    def test_provenance_required_only_in_public_spaces(self):
        g = parsed(TTL)
        self.assertEqual(validate_data(g, provenance={}, license_=None, curated=False, public=False), [])
        public = validate_data(g, provenance={}, license_=None, curated=False, public=True)
        self.assertEqual(sorted(f.check for f in public), ["license", "provenance", "provenance"])
        ok = validate_data(g, provenance={"source": "x", "creator": "y"}, license_="CC-BY-4.0",
                           curated=False, public=True)
        self.assertEqual(ok, [])

    def test_shacl_violation(self):
        shapes = """
        @prefix sh: <http://www.w3.org/ns/shacl#> .
        @prefix ex: <https://example.org/brain/> .
        ex:RegionShape a sh:NodeShape ; sh:targetClass ex:BrainRegion ;
            sh:property [ sh:path ex:count ; sh:maxInclusive 1 ] .
        """
        findings = validate_data(parsed(TTL), provenance={}, license_=None, curated=False, public=False,
                                 shapes_ttl=shapes)
        self.assertEqual(outcomes(findings, "shacl"), [NOTE])
        findings = validate_data(parsed(TTL), provenance={}, license_=None, curated=True, public=False,
                                 shapes_ttl=shapes)
        self.assertIn(BLOCK, outcomes(findings, "shacl"))

    def test_skolemize_gives_blank_nodes_stable_iris(self):
        g = parsed("@prefix ex: <https://example.org/> . ex:a ex:p [ ex:q 1 ] .")
        out = skolemize(g, coll.genid_base("lab", "f" * 32))
        self.assertEqual(len(out), 2)
        objs = [o for o in out.objects(URIRef("https://example.org/a"), URIRef("https://example.org/p"))]
        self.assertTrue(str(objs[0]).startswith("https://brainkb.org/space/lab/genid/"))


class CollectionTests(unittest.TestCase):
    def test_form_wins_and_conflicts_are_reported(self):
        data = Graph()
        c = URIRef("https://example.org/c")
        data.add((c, RDF.type, coll.BRAINKB.Collection))
        data.add((c, DCTERMS.creator, Literal("pipeline")))
        data.add((c, coll.BRAINKB.softwareVersion, Literal("1.2")))
        data.add((c, DCTERMS.license, URIRef("https://spdx.org/licenses/CC0-1.0")))
        combined, lic, conflicts = coll.combine_provenance({"creator": "Ada"}, None, data)
        self.assertEqual(combined, {"creator": "Ada", "software_version": "1.2"})
        self.assertEqual(lic, "https://spdx.org/licenses/CC0-1.0")
        self.assertEqual(conflicts, ["creator"])

    def test_collection_links_records_and_records_submitter(self):
        g = parsed(TTL)
        sid = "a" * 32
        c = coll.build_collection(space_slug="lab", submission_id=sid, submitter="ada@example.org",
                                  submitted_at="2026-12-15T00:00:00Z", provenance={"creator": "Ada"},
                                  license_="https://spdx.org/licenses/CC-BY-4.0", human_subjects=False,
                                  approval_reference=None, data=g)
        iri = coll.collection_iri("lab", sid)
        self.assertIn((iri, DCTERMS.hasPart, URIRef("https://example.org/brain/region")), c)
        self.assertIn((iri, coll.BRAINKB.submission, coll.submission_iri(sid)), c)
        self.assertIsNotNone(c.value(iri, DCTERMS.license))


if __name__ == "__main__":
    unittest.main()
