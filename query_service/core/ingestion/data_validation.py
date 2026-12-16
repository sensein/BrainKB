"""Process 4b, Data validation: is the submission correct on its own?

Looks only at the submitted data (and the provenance and license given with it).
Curated spaces block on everything; in non-curated spaces typed-literal and model
problems are notes, and provenance is required only if the space is public.
"""

from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional

from rdflib import BNode, Graph, Literal, URIRef

from core.ingestion import settings
from core.ingestion.file_check import RELATIVE_BASE
from core.ingestion.findings import BLOCK, NOTE, Finding

# RFC 3987 forbids these characters anywhere in an IRI; a scheme is required.
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_FORBIDDEN = re.compile(r"[\x00-\x20<>\"{}|\\^`\x7f]")

# Provenance fields a submission can give (in the Submit form or in a collection in the data).
PROVENANCE_FIELDS = (
    "source", "source_version", "software", "software_version",
    "data_model", "data_model_version", "creator",
)
CURATED_REQUIRED = ("data_model_version", "software_version", "source_version")


def iri_problem(iri: str) -> Optional[str]:
    if iri.startswith(RELATIVE_BASE):
        return "relative IRI (IRIs must be absolute)"
    if not _SCHEME.match(iri):
        return "IRI without a scheme"
    if _FORBIDDEN.search(iri):
        return "IRI with characters that aren't allowed (spaces, <, >, quotes, braces, ...)"
    return None


def check_iris(graph: Graph) -> List[Finding]:
    seen: Dict[str, str] = {}
    for triple in graph:
        for term in triple:
            if isinstance(term, URIRef) and str(term) not in seen:
                problem = iri_problem(str(term))
                seen[str(term)] = problem or ""
    findings = []
    for iri, problem in seen.items():
        if problem:
            shown = iri[len(RELATIVE_BASE):] if iri.startswith(RELATIVE_BASE) else iri
            findings.append(Finding(BLOCK, "iri", f"{problem}: {shown[:200]}"))
    return findings


def check_typed_literals(graph: Graph, curated: bool) -> List[Finding]:
    outcome = BLOCK if curated else NOTE
    findings = []
    for s, p, o in graph:
        if isinstance(o, Literal) and o.datatype is not None and o.ill_typed:
            subject = f"<{s}>" if isinstance(s, URIRef) else "a blank node"
            findings.append(Finding(outcome, "typed_literal",
                                    f"value '{str(o)[:80]}' is not a valid <{o.datatype}>, "
                                    f"in property <{p}> of {subject}"))
    return findings


def check_shacl(graph: Graph, shapes_ttl: str, curated: bool) -> List[Finding]:
    """Validate against SHACL shapes. Each violation is a block (curated) or a note."""
    outcome = BLOCK if curated else NOTE
    try:
        from pyshacl import validate
    except ImportError:
        return [Finding(BLOCK, "validator", "SHACL validation is not available on this server (pyshacl)")]
    shapes = Graph()
    try:
        shapes.parse(data=shapes_ttl, format="turtle")
    except Exception as e:
        return [Finding(BLOCK, "validator", f"the SHACL shapes don't parse: {str(e)[:300]}")]
    conforms, results_graph, _ = validate(graph, shacl_graph=shapes, inference="none",
                                          allow_warnings=True)
    if conforms:
        return []
    from rdflib.namespace import SH
    findings = []
    for result in results_graph.subjects(predicate=SH.resultSeverity):
        focus = results_graph.value(result, SH.focusNode)
        path = results_graph.value(result, SH.resultPath)
        message = results_graph.value(result, SH.resultMessage) or "does not conform"
        where = f"<{focus}>" if isinstance(focus, URIRef) else "a blank node"
        if path is not None:
            where += f", property <{path}>"
        findings.append(Finding(outcome, "shacl", f"{message} ({where})"))
    return findings


def check_provenance(provenance: Dict[str, str], license_: Optional[str],
                     curated: bool, public: bool) -> List[Finding]:
    """The required provenance and license, already combined from the form and the files."""
    if curated:
        required = list(CURATED_REQUIRED)
        need_license = True
    elif public:
        required = settings.minimal_public_provenance()
        need_license = True
    else:
        return []
    findings = [Finding(BLOCK, "provenance", f"required provenance missing: {name}")
                for name in required if not (provenance.get(name) or "").strip()]
    if need_license and not (license_ or "").strip():
        findings.append(Finding(BLOCK, "license", "a license is required for data in this space"))
    return findings


def skolemize(graph: Graph, base: str) -> Graph:
    """Give blank nodes stable IRIs under ``base`` (so they can be referred to later,
    e.g. when comparing versions)."""
    out = Graph()
    for prefix, ns in graph.namespaces():
        out.bind(prefix, ns, override=False)

    def fix(term):
        return URIRef(base + str(term)) if isinstance(term, BNode) else term

    for s, p, o in graph:
        out.add((fix(s), p, fix(o)))
    return out


def validate_data(graph: Graph, *, provenance: Dict[str, str], license_: Optional[str],
                  curated: bool, public: bool, shapes_ttl: Optional[str] = None) -> List[Finding]:
    logging.getLogger("rdflib.term").setLevel(logging.ERROR)  # ill-typed literals log warnings
    findings = check_iris(graph)
    findings += check_typed_literals(graph, curated)
    if shapes_ttl:
        findings += check_shacl(graph, shapes_ttl, curated)
    elif curated:
        findings.append(Finding(BLOCK, "validator", "a curated space needs a validator for its data model"))
    findings += check_provenance(provenance, license_, curated, public)
    return findings
