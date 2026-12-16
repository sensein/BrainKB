"""Temporary storage for uploaded files, until the submission ends.

Files are stored under their position (000, 001, ...), never their uploaded name, so
a name can't reach outside the submission's directory; the original names are in the
submission record. Only the checksums stay after the submission ends.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from typing import Dict, List

from core.ingestion import settings
from core.ingestion.file_check import UploadedFile

_ID = re.compile(r"^[0-9a-f]{32}$")


def _dir(submission_id: str) -> str:
    if not _ID.match(submission_id):
        raise ValueError("bad submission id")
    return os.path.join(settings.files_dir(), submission_id)


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def save(submission_id: str, files: List[UploadedFile]) -> List[Dict]:
    """Store the files; return their entries for the submission record."""
    d = _dir(submission_id)
    os.makedirs(d, exist_ok=False)
    entries = []
    for i, f in enumerate(files):
        with open(os.path.join(d, f"{i:03d}"), "wb") as out:
            out.write(f.content)
        entries.append({"index": i, "name": f.name, "role": f.role,
                        "size_bytes": len(f.content), "sha256": sha256(f.content)})
    return entries


def load(submission_id: str, entries: List[Dict]) -> List[UploadedFile]:
    """The stored files; raises FileNotFoundError if they are gone, ValueError if a
    file no longer matches its checksum."""
    d = _dir(submission_id)
    files = []
    for e in entries:
        with open(os.path.join(d, f"{int(e['index']):03d}"), "rb") as fh:
            content = fh.read()
        if sha256(content) != e["sha256"]:
            raise ValueError(f"stored file {e['name']} no longer matches its checksum")
        files.append(UploadedFile(name=e["name"], content=content, role=e.get("role", "data")))
    return files


def delete(submission_id: str) -> None:
    shutil.rmtree(_dir(submission_id), ignore_errors=True)
