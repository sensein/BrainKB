"""Process 2, File check: is this a valid file at all?

Runs on the uploaded bytes, before anything is written to the triple store. Checks,
in this order, for every file: UTF-8; the file is the format it claims; it parses;
every remote JSON-LD @context is allowed. A block in one file blocks the whole
submission, and the report lists every failing file.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

from rdflib import Dataset, Graph

from core.ingestion.findings import BLOCK, Finding
from core.ingestion import settings

# File formats accepted for data, by extension; the value is the rdflib parser name.
DATA_FORMATS = {
    "ttl": "turtle",
    "turtle": "turtle",
    "jsonld": "json-ld",
    "json": "json-ld",
    "nt": "nt",
}
FORMAT_NAMES = {"turtle": "Turtle", "json-ld": "JSON-LD", "nt": "N-Triples"}
# Relative IRIs are resolved against this base while parsing, so Data validation can
# find and block them (.invalid is a reserved top-level domain: it never resolves).
RELATIVE_BASE = "https://relative-iri.invalid/"


@dataclass
class UploadedFile:
    name: str
    content: bytes
    role: str = "data"  # "data" or "model"

    @property
    def ext(self) -> str:
        return self.name.rsplit(".", 1)[-1].lower() if "." in self.name else ""


def _parse_error(e: Exception) -> str:
    """Where and why parsing failed, never the file's text (rdflib puts a piece of it in its errors)."""
    why = getattr(e, "_why", None)  # Turtle: rdflib's BadSyntax
    if why is not None and isinstance(getattr(e, "lines", None), int):
        return f": line {e.lines + 1}: {why}"
    if isinstance(e, json.JSONDecodeError):
        return f": line {e.lineno}, column {e.colno}: {e.msg}"
    return ""


def parser_for(name: str) -> Optional[str]:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return DATA_FORMATS.get(ext)


def _sniff(text: str) -> Optional[str]:
    """What the text looks like, from its start: json, xml, html or None (RDF text)."""
    head = text.lstrip("﻿ \t\r\n")[:200].lower()
    if head.startswith(("{", "[")):
        return "json"
    if head.startswith(("<!doctype html", "<html")):
        return "html"
    if head.startswith(("<?xml", "<rdf:rdf")):
        return "xml"
    return None


def _format_problem(parser: str, text: str) -> Optional[str]:
    kind = _sniff(text)
    claimed = FORMAT_NAMES[parser]
    if parser == "json-ld":
        if kind != "json":
            return f"the file is named as {claimed} but is not JSON"
        try:
            json.loads(text)
        except ValueError as e:
            return f"the file is named as {claimed} but is not valid JSON ({e})"
        return None
    if kind is not None:
        return f"the file is named as {claimed} but looks like {kind.upper()}"
    if parser == "nt":
        for line in text.splitlines()[:200]:
            if line.lstrip().lower().startswith(("@prefix", "@base", "prefix ", "base ")):
                return "the file is named as N-Triples but uses prefixes (Turtle?)"
    return None


def remote_contexts(doc) -> List[str]:
    """Every remote context a JSON-LD document refers to: string values of @context
    (also inside lists) and of @import, anywhere in the document."""
    found: List[str] = []

    def ctx_value(value):
        if isinstance(value, str):
            found.append(value)
        elif isinstance(value, list):
            for v in value:
                ctx_value(v)
        elif isinstance(value, dict):
            walk(value)

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("@context", "@import"):
                    ctx_value(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(doc)
    return found


def context_allowed(url: str, allowed: Sequence[str]) -> bool:
    return any(url == a or (a.endswith("/") and url.startswith(a)) for a in allowed)


def check_files(files: Iterable[UploadedFile],
                allowed_contexts: Optional[Sequence[str]] = None) -> Tuple[List[Finding], Optional[Graph]]:
    """Check every file; return the findings and, if nothing blocked, the parsed data
    (all data files in one graph). Model files are not handled here yet."""
    allowed = list(allowed_contexts if allowed_contexts is not None else settings.allowed_contexts())
    findings: List[Finding] = []
    merged = Graph()
    for f in files:
        problem = _check_one(f, allowed, merged)
        findings.extend(problem)
    if any(x.outcome == BLOCK for x in findings):
        return findings, None
    return findings, merged


def _check_one(f: UploadedFile, allowed: Sequence[str], into: Graph) -> List[Finding]:
    def block(check: str, message: str, location: Optional[str] = None) -> List[Finding]:
        return [Finding(BLOCK, check, message, file=f.name, location=location)]

    # 1. UTF-8
    try:
        text = f.content.decode("utf-8")
    except UnicodeDecodeError as e:
        return block("utf8", "the file is not valid UTF-8 text", location=f"byte {e.start}")

    # 2. the format it claims
    parser = parser_for(f.name)
    if parser is None:
        return block("format", f"unsupported file type '.{f.ext}' (use .ttl, .jsonld or .nt)")
    problem = _format_problem(parser, text)
    if problem:
        return block("format", problem)

    # JSON-LD contexts are checked before parsing, so a disallowed context is never fetched.
    if parser == "json-ld":
        bad = [u for u in remote_contexts(json.loads(text)) if not context_allowed(u, allowed)]
        if bad:
            return [Finding(BLOCK, "jsonld_context", f"remote @context not on the allowed list: {u}",
                            file=f.name) for u in bad]

    # 3. it parses
    ds = Dataset()
    rdflib_log = logging.getLogger("rdflib")
    level = rdflib_log.level
    rdflib_log.setLevel(logging.ERROR)
    try:
        ds.parse(data=text, format=parser, publicID=RELATIVE_BASE)
    except Exception as e:  # rdflib raises many exception types for syntax errors
        return block("parse", f"the file does not parse as {FORMAT_NAMES[parser]}{_parse_error(e)}")
    finally:
        rdflib_log.setLevel(level)

    named = [g for g in ds.graphs() if g.identifier != ds.default_context.identifier and len(g)]
    if named:
        return block("named_graphs", "the file puts triples in named graphs; a submission goes to "
                                     "one graph, so send the triples without graph names")
    for t in ds.default_context:
        into.add(t)
    return []
