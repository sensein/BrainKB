"""What a process reports: blocks, flags, notes and suggestions.

block: the submission ends (the report lists every block and flag).
flag: the submitter responds, continue or stop.
note: recorded and shown, no stop.
suggestion: a proposed addition the submitter accepts or declines.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional

BLOCK, FLAG, NOTE, SUGGESTION = "block", "flag", "note", "suggestion"
OUTCOMES = (BLOCK, FLAG, NOTE, SUGGESTION)


@dataclass
class Finding:
    outcome: str
    check: str                    # short id of the check, e.g. "utf8", "secret", "typed_literal"
    message: str                  # never contains a flagged value (screening)
    file: Optional[str] = None
    location: Optional[str] = None  # e.g. "line 12", or a subject/property pair
    extra: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {self.outcome!r}")

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return {k: v for k, v in d.items() if v not in (None, {}, [])}


def has(findings: Iterable[Finding], outcome: str) -> bool:
    return any(f.outcome == outcome for f in findings)


def report(process: str, findings: List[Finding], limit_per_check: int = 50) -> Dict[str, Any]:
    """A JSON-serializable report. Long runs of one check are cut to ``limit_per_check``
    entries, with the total kept, so a messy file can't produce a huge report."""
    counts: Dict[str, int] = {}
    kept: List[Dict[str, Any]] = []
    for f in findings:
        key = f"{f.outcome}:{f.check}"
        counts[key] = counts.get(key, 0) + 1
        if counts[key] <= limit_per_check:
            kept.append(f.to_dict())
    summary = {o: sum(1 for f in findings if f.outcome == o) for o in OUTCOMES}
    return {"process": process, "summary": summary, "counts": counts, "findings": kept}
