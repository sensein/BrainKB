# -*- coding: utf-8 -*-
"""Federated queries: does a SPARQL query use SERVICE?

A SERVICE clause makes the graph database call another server and can send BrainKB
data to it, so it needs the ``sparql_federated`` capability (core/rbac.py).

The check errs on the side of "yes": it ignores comments, strings and IRIs, then looks
for the keyword. A query it cannot read cleanly is treated as federated, so the worst
case is a refusal for someone without the capability, never a missed SERVICE.
"""
import re

# strings ('''...''', \"\"\"...\"\"\", '...', "..."), IRIs (<...>) and comments (# to end of line)
_SKIP = re.compile(
    r"'''(?:[^'\\]|\\.|'(?!''))*'''"
    r'|"""(?:[^"\\]|\\.|"(?!""))*"""'
    r"|'(?:[^'\\\n]|\\.)*'"
    r'|"(?:[^"\\\n]|\\.)*"'
    r"|<[^<>\"{}|^`\\\s]*>"
    r"|#[^\n]*",
    re.S,
)
# the keyword, but not a variable (?service), a prefix (service:x) or a local name (ex:service)
_SERVICE = re.compile(r"(?<![?$:\w.-])service(?![\w:-])", re.I)


def uses_service(query: str) -> bool:
    text = query or ""
    # \uXXXX escapes are decoded by the SPARQL parser before anything else, so decode them first
    if "\\u" in text or "\\U" in text:
        try:
            text = re.sub(r"\\u([0-9A-Fa-f]{4})|\\U([0-9A-Fa-f]{8})",
                          lambda m: chr(int(m.group(1) or m.group(2), 16)), text)
        except (ValueError, OverflowError):
            return True
    rest = _SKIP.sub(" ", text)
    if '"' in rest or "'" in rest:      # an unclosed string: cannot tell what is code
        return True
    return bool(_SERVICE.search(rest))
