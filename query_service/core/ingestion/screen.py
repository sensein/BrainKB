"""Process 3, Screen: is this data allowed in BrainKB at all?

Runs on the parsed data before it is stored. Looks only at literal values and at the
names of properties and classes: IRIs and study-assigned codes are not personal
information, and personal data about researchers (names, ORCIDs, affiliations) is
expected and not flagged. Findings never contain the flagged value, only where it is
("possible phone number in property X of record Y").

Rule-based only: the document dropped an LLM pass (it would send possibly personal
data to a model).
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Dict, List, Optional, Set

from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF

from core.ingestion.findings import BLOCK, FLAG, Finding

# --- secrets and credentials --------------------------------------------------
SECRET_PATTERNS = {
    "GitHub token": re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{40,}"),
    "Anthropic API key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    "OpenAI API key": re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{32,}"),
    "AWS access key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "JSON Web Token": re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
}
SECRET_PROPERTY = re.compile(r"(password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|"
                             r"private[_-]?key|credential)", re.I)

# --- identifiers of a donor or participant (HIPAA's list) ---------------------
SSN = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
SSN_PROPERTY = re.compile(r"(ssn|social[_-]?security)", re.I)
MRN_PROPERTY = re.compile(r"(medical[_-]?record|\bmrn\b|^mrn$)", re.I)
SUBJECT_NAME_PROPERTY = re.compile(r"(donor|patient|participant|subject)[_-]?(full[_-]?)?name", re.I)
BIRTH_PROPERTY = re.compile(r"(birth[_-]?date|date[_-]?of[_-]?birth|\bdob\b|^dob$|birthday)", re.I)
FULL_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
PHONE = re.compile(r"(?<![\w.])(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\w.])")
PHONE_PROPERTY = re.compile(r"(phone|telephone|fax|mobile)", re.I)
ADDRESS_PROPERTY = re.compile(r"(street[_-]?address|home[_-]?address|postal[_-]?code|zip[_-]?code|\bzip\b|^zip$)",
                              re.I)
SEX_PROPERTY = re.compile(r"(^sex$|biological[_-]?sex|\bsex\b|gender)", re.I)
# "age" as a word in a property name: age, donorAge, age_at_death; not image, page, stage, ...
AGE_PROPERTY = re.compile(r"(^|[^a-z])age([^a-z]|$)|^age|Age(?=[A-Z_]|$)")
AGE_SMALL_UNIT = re.compile(r"(day|week|month)", re.I)

# --- human-subject data -------------------------------------------------------
HUMAN_TERMS = re.compile(r"(patient|participant|human[_-]?subject|homo[ _]sapiens|NCBITaxon_9606|"
                         r"NCBITaxon:9606|taxonomy/9606)", re.I)


def local_name(iri: str) -> str:
    iri = str(iri)
    for sep in ("#", "/", ":"):
        if sep in iri:
            iri = iri.rsplit(sep, 1)[-1]
    return iri


def _where(s, p) -> str:
    return f"property <{p}> of <{s}>" if isinstance(s, URIRef) else f"property <{p}> of a blank node"


def _age_in_years(prop_name: str, value: str) -> Optional[float]:
    try:
        number = float(value)
    except ValueError:
        return None
    if AGE_SMALL_UNIT.search(prop_name):
        return None  # ages in days, weeks or months are not exact birth information here
    return number


def screen(graph: Graph, declared_human_subjects: bool) -> List[Finding]:
    findings: List[Finding] = []
    # per subject: which identifying kinds it has, for the combination check
    combos: Dict[object, Set[str]] = defaultdict(set)
    human_signal = False

    for s, p, o in graph:
        pname = local_name(p)
        if p == RDF.type:
            if HUMAN_TERMS.search(str(o)):
                human_signal = True
            continue
        if HUMAN_TERMS.search(pname) or (isinstance(o, URIRef) and HUMAN_TERMS.search(str(o))):
            human_signal = True
        if not isinstance(o, Literal):
            continue
        value = str(o)
        where = _where(s, p)
        if HUMAN_TERMS.search(value):
            human_signal = True

        # secrets
        for label, rx in SECRET_PATTERNS.items():
            if rx.search(value):
                findings.append(Finding(BLOCK, "secret", f"possible {label} in {where}"))
                break
        else:
            if SECRET_PROPERTY.search(pname) and value.strip():
                findings.append(Finding(BLOCK, "secret", f"a credential-like property has a value: {where}"))

        # clear identifiers
        if SSN_PROPERTY.search(pname) and value.strip():
            findings.append(Finding(BLOCK, "identifier", f"social security number in {where}"))
            human_signal = True
        elif SSN.search(value):
            findings.append(Finding(BLOCK, "identifier", f"possible social security number in {where}"))
            human_signal = True
        if MRN_PROPERTY.search(pname) and value.strip():
            findings.append(Finding(BLOCK, "identifier", f"medical record number in {where}"))
            human_signal = True
        if SUBJECT_NAME_PROPERTY.search(pname) and value.strip():
            findings.append(Finding(BLOCK, "identifier", f"name of a donor or participant in {where}"))
            human_signal = True
        if BIRTH_PROPERTY.search(pname) and value.strip():
            combos[s].add("birth")
            if FULL_DATE.match(value):
                findings.append(Finding(BLOCK, "identifier", f"date of birth in {where}"))
            else:
                findings.append(Finding(FLAG, "identifier_unclear", f"possible date of birth in {where}"))

        # unclear matches
        if PHONE_PROPERTY.search(pname) or PHONE.search(value):
            findings.append(Finding(FLAG, "identifier_unclear", f"possible phone number in {where}"))
        if ADDRESS_PROPERTY.search(pname) and value.strip():
            combos[s].add("address")
            findings.append(Finding(FLAG, "identifier_unclear", f"possible address or ZIP code in {where}"))
        if SEX_PROPERTY.search(pname):
            combos[s].add("sex")
        if AGE_PROPERTY.search(pname):
            years = _age_in_years(pname, value)
            if years is not None and years > 89:
                findings.append(Finding(FLAG, "age_over_89",
                                        f"an exact age above 89 in {where} (HIPAA: give it as '90 or older')"))

    for s, kinds in combos.items():
        if len(kinds) >= 2:
            subject = f"<{s}>" if isinstance(s, URIRef) else "a blank node"
            findings.append(Finding(FLAG, "combination",
                                    f"{subject} combines {', '.join(sorted(kinds))}, "
                                    f"which together could identify a person"))

    if not declared_human_subjects and human_signal:
        findings.append(Finding(BLOCK, "undeclared_human_data",
                                "the data looks like it describes human subjects, but the submission "
                                "says it contains none"))
    return findings
