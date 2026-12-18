"""IRIs of a submission's graphs, and the BrainKB collection.

The collection is the object that goes into the destination graph with the data, so
submission metadata does not have to be added to every node. Its data model is still
to be created (the document says so); the terms below, under the BrainKB vocabulary,
are placeholders until then.

The IRI patterns are provisional too: the IRI policy is an open question. New IRIs
are minted under the space's prefix, following suggestion (2) in the document.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional, Tuple

from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import DCTERMS, PROV, RDF, XSD

from core.provenance import agent_ref

BRAINKB = Namespace("https://brainkb.org/vocab/")
STAGING_BASE = "https://brainkb.org/staging/"
SUBMISSIONS_GRAPH = "https://brainkb.org/submissions-provenance/"
SPACE_BASE = "https://brainkb.org/space/"

# collection property -> provenance field (both ways: reading a collection found in
# the data, and writing ours)
_FIELD_PROPS = {
    "source": PROV.wasDerivedFrom,
    "source_version": BRAINKB.sourceVersion,
    "software": BRAINKB.software,
    "software_version": BRAINKB.softwareVersion,
    "data_model": BRAINKB.dataModel,
    "data_model_version": BRAINKB.dataModelVersion,
    "creator": DCTERMS.creator,
}


def staging_graph(space_slug: str, submission_id: str) -> str:
    return f"{STAGING_BASE}{space_slug}/{submission_id}"


def enrichment_graph(space_slug: str, submission_id: str) -> str:
    return staging_graph(space_slug, submission_id) + "/enrichment"


def collection_iri(space_slug: str, submission_id: str) -> URIRef:
    return URIRef(f"{SPACE_BASE}{space_slug}/collection/{submission_id}")


def genid_base(space_slug: str, submission_id: str) -> str:
    return f"{SPACE_BASE}{space_slug}/genid/{submission_id}/"


def submission_iri(submission_id: str) -> URIRef:
    return URIRef(f"{SUBMISSIONS_GRAPH}{submission_id}")


def provenance_in_data(graph: Graph) -> Tuple[Dict[str, str], Optional[str], list]:
    """Provenance and license from collections already in the submitted data (e.g. made
    by our own pipelines). Returns (fields, license, collection subjects)."""
    found: Dict[str, str] = {}
    license_ = None
    subjects = list(graph.subjects(RDF.type, BRAINKB.Collection))
    for c in subjects:
        for name, prop in _FIELD_PROPS.items():
            value = graph.value(c, prop)
            if value is not None and name not in found:
                found[name] = str(value)
        lic = graph.value(c, DCTERMS.license)
        if lic is not None and license_ is None:
            license_ = str(lic)
    return found, license_, subjects


def combine_provenance(form: Dict[str, Any], form_license: Optional[str],
                       graph: Graph) -> Tuple[Dict[str, str], Optional[str], list]:
    """Combine provenance from the Submit form and the files. A value in the form wins;
    differing values are returned as conflicts (shown as notes)."""
    in_data, data_license, _ = provenance_in_data(graph)
    combined: Dict[str, str] = {}
    conflicts = []
    for name in _FIELD_PROPS:
        f = (form.get(name) or "").strip() if isinstance(form.get(name), str) else form.get(name)
        d = in_data.get(name)
        if f and d and str(f) != d:
            conflicts.append(name)
        if f or d:
            combined[name] = str(f or d)
    license_ = (form_license or "").strip() or data_license
    if form_license and data_license and form_license.strip() != data_license:
        conflicts.append("license")
    return combined, license_, conflicts


def _value(text: str):
    return URIRef(text) if text.startswith(("http://", "https://", "urn:")) else Literal(text)


def build_collection(*, space_slug: str, submission_id: str, submitter: str, submitted_at: str,
                     provenance: Dict[str, str], license_: Optional[str],
                     human_subjects: bool, approval_reference: Optional[str],
                     data: Graph) -> Graph:
    """The collection for a submission, with links to the submitted records."""
    g = Graph()
    g.bind("brainkb", BRAINKB)
    c = collection_iri(space_slug, submission_id)
    g.add((c, RDF.type, BRAINKB.Collection))
    g.add((c, RDF.type, PROV.Entity))
    g.add((c, BRAINKB.submission, submission_iri(submission_id)))
    # the submitter and the submission date always come from BrainKB
    g.add((c, PROV.wasAttributedTo, agent_ref(submitter)))
    g.add((c, DCTERMS.created, Literal(submitted_at, datatype=XSD.dateTime)))
    for name, prop in _FIELD_PROPS.items():
        if provenance.get(name):
            g.add((c, prop, _value(provenance[name])))
    if license_:
        g.add((c, DCTERMS.license, _value(license_)))
    g.add((c, BRAINKB.humanSubjectData, Literal(bool(human_subjects))))
    if approval_reference:
        g.add((c, BRAINKB.approvalReference, Literal(approval_reference)))
    # links to the submitted records; collections already in the data are reused
    # as parts, their fields having been combined above
    for s in _records(data):
        if s != c:
            g.add((c, DCTERMS.hasPart, s))
    return g


def _records(data: Graph) -> Iterable[URIRef]:
    seen = set()
    for s in data.subjects():
        if isinstance(s, URIRef) and s not in seen:
            seen.add(s)
            yield s


def add_decisions(collection: Graph, space_slug: str, submission_id: str,
                  responses: Iterable[Dict[str, Any]]) -> None:
    """Record the submitter's responses to flags and suggestions on the collection."""
    c = collection_iri(space_slug, submission_id)
    for r in responses:
        text = f"{r.get('at', '')} {r.get('by', '')}: {r.get('answer', '')} after {r.get('asked_by', '')}"
        if r.get("note"):
            text += f" ({r['note']})"
        collection.add((c, BRAINKB.submitterResponse, Literal(text.strip())))
