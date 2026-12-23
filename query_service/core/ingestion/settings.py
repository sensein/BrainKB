"""Values that may change (the document's Settings table), read from the environment.

Several are still "to be decided" in the document; the defaults here are placeholders
chosen to be safe, and each can be set without a code change.
"""

from __future__ import annotations

import os
from typing import List, Tuple

_DEFAULT_CONTEXTS = (
    "https://schema.org/",
    "http://schema.org/",
    "https://www.w3.org/ns/",
    "http://www.w3.org/ns/",
)


def _list(name: str, default: Tuple[str, ...]) -> List[str]:
    raw = os.getenv(name)
    if raw is None:
        return list(default)
    return [x.strip() for x in raw.split(",") if x.strip()]


def allowed_contexts() -> List[str]:
    """JSON-LD remote contexts allowed in File check. An entry ending in '/' allows
    every context under it."""
    return _list("SUBMISSION_ALLOWED_CONTEXTS", _DEFAULT_CONTEXTS)


def max_submission_bytes() -> int:
    """Size limit per submission (to be decided; 200 MB like SynthScholar imports)."""
    return int(os.getenv("SUBMISSION_MAX_BYTES", str(200 * 1024 * 1024)))


def minimal_public_provenance() -> List[str]:
    """Provenance fields required in public non-curated spaces (to be decided)."""
    return _list("SUBMISSION_MINIMAL_PUBLIC_PROVENANCE", ("source", "creator"))


def files_dir() -> str:
    """Temporary storage for uploaded files until the submission ends. Must survive a
    restart of the service (a volume), or waiting submissions lose their files."""
    return os.getenv("SUBMISSION_FILES_DIR", "/tmp/brainkb_submissions")
