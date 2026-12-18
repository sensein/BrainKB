"""Staged ingestion API: submit data, follow a submission, respond, and admin actions.

Process numbers refer to "Ingestion, Part 1" (the BrainKB plans document). The older
/insert endpoints are unchanged.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Annotated, List, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from pydantic import BaseModel, Field

from core import rbac
from core import reserved_graphs as reserved
from core import spaces as sp
from core.ingestion import files as stored_files
from core.ingestion import pipeline, settings, store
from core.ingestion.data_validation import PROVENANCE_FIELDS
from core.ingestion.file_check import UploadedFile
from core.ingestion.states import InvalidTransition, State, after_response
from core.models.user import LoginUserIn
from core.security import get_current_user, require_scopes

router = APIRouter()

ORPHAN_AFTER_SECONDS_DEFAULT = 30 * 24 * 3600


def _agent(user) -> str:
    try:
        return str(user["email"] or user["id"])
    except (KeyError, TypeError, IndexError):
        return "unknown"


def _status_url(submission_id: str) -> str:
    return f"/api/submissions/{submission_id}"


async def _read_capped(upload: UploadFile, remaining: int) -> bytes:
    """Read an upload, refusing it as soon as the submission is over its size limit."""
    chunks, total = [], 0
    while True:
        chunk = await upload.read(2 * 1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > remaining:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                                f"the submission is over the size limit "
                                f"({settings.max_submission_bytes() // (1024 * 1024)} MB)")
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_provenance(raw: Optional[str]) -> dict:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        raise HTTPException(422, "provenance must be a JSON object")
    if not isinstance(value, dict):
        raise HTTPException(422, "provenance must be a JSON object")
    unknown = sorted(set(value) - set(PROVENANCE_FIELDS))
    if unknown:
        raise HTTPException(422, f"unknown provenance fields: {', '.join(unknown)} "
                                 f"(allowed: {', '.join(PROVENANCE_FIELDS)})")
    return {k: str(v) for k, v in value.items() if v not in (None, "")}


# -- 1. Submit -------------------------------------------------------------------------
@router.post("/submissions", status_code=status.HTTP_202_ACCEPTED,
             dependencies=[Depends(require_scopes(["write"]))],
             summary="Submit RDF data to a graph in a space (staged ingestion)")
async def submit(
    user: Annotated[LoginUserIn, Depends(get_current_user)],
    space_slug: Annotated[str, Form()],
    graph_iri: Annotated[str, Form(description="An existing graph of the space, or a new one")],
    human_subjects: Annotated[bool, Form(description="Does the data contain information about human subjects?")],
    policy_consent: Annotated[bool, Form(description="I agree to the BrainKB policies")],
    files: Annotated[List[UploadFile], File(description="RDF data: .ttl, .jsonld or .nt")],
    validator: Annotated[Optional[UploadFile], File(description="SHACL shapes (Turtle), optional")] = None,
    data_model: Annotated[Optional[str], Form()] = None,
    provenance: Annotated[Optional[str], Form(description="JSON object: " + ", ".join(PROVENANCE_FIELDS))] = None,
    license: Annotated[Optional[str], Form()] = None,
    deidentified: Annotated[Optional[bool], Form()] = None,
    approval_reference: Annotated[Optional[str], Form(description="IRB approval or data use agreement")] = None,
    graph_description: Annotated[Optional[str], Form()] = None,
    revision_of: Annotated[Optional[str], Form(description="The earlier submission, after changes_requested")] = None,
    model_files: Annotated[Optional[List[UploadFile]], File(description="Not supported yet")] = None,
):
    me = _agent(user)
    # required fields
    if not policy_consent:
        raise HTTPException(422, "you must agree to the BrainKB policies to submit")
    if human_subjects and not (deidentified and (approval_reference or "").strip()):
        raise HTTPException(422, "data about human subjects needs the de-identification affirmation "
                                 "and the approval reference (IRB approval or data use agreement)")
    if model_files:
        raise HTTPException(422, "submitting a data model is not supported yet")
    if not files:
        raise HTTPException(422, "no files")
    prov = _parse_provenance(provenance)

    # write access to the space
    if not await rbac.has_capability(me, rbac.INGEST):
        raise HTTPException(403, "your role does not allow ingesting data")
    space = await sp.get_space(space_slug)
    if not space:
        raise HTTPException(404, "space not found")
    ok, why = await sp.can_write_space(space, me)
    if not ok:
        raise HTTPException(403, f"no write access to this space: {why}")

    # destination graph: one of this space's, or a new one (created at Load)
    graph = reserved.normalize(graph_iri)
    if await sp.renamed_graph(graph):
        raise HTTPException(409, "this graph moved when its space was renamed; use its new IRI")
    owner = await sp.get_space_for_graph(graph)
    if owner is not None and owner["space_id"] != space["space_id"]:
        raise HTTPException(409, "this graph belongs to another space")
    new_graph = owner is None
    if new_graph:
        allowed, why = await reserved.check_allowed(graph, me, space["space_id"])
        if not allowed:
            raise HTTPException(403, why)

    # an earlier submission this one revises: the submitter's own, ended with changes_requested
    if revision_of:
        earlier = await store.get(revision_of)
        if not earlier or earlier["submitter"] != me or earlier["status"] != State.CHANGES_REQUESTED.value:
            raise HTTPException(422, "revision_of must be your own submission that ended with changes requested")

    # size limit (the storage quota per account is not tracked yet)
    remaining = settings.max_submission_bytes()
    uploaded = []
    for f in files:
        content = await _read_capped(f, remaining)
        remaining -= len(content)
        uploaded.append(UploadedFile(name=f.filename or "upload", content=content, role="data"))
    if validator is not None:
        content = await _read_capped(validator, remaining)
        uploaded.append(UploadedFile(name=validator.filename or "shapes.ttl", content=content, role="validator"))

    submission_id = uuid.uuid4().hex
    entries = stored_files.save(submission_id, uploaded)
    record = {
        "submission_id": submission_id, "submitter": me,
        "space_id": space["space_id"], "space_slug": space["slug"],
        "graph_iri": graph, "new_graph": new_graph, "graph_description": graph_description,
        # No space is curated yet: there is no curated flag on spaces.
        "curated": False, "public": space.get("visibility") == "public",
        "status": State.CHECKING_FILE.value, "files": entries,
        "has_model": False, "has_data": True, "data_model": data_model,
        "provenance": prov, "license": license,
        "human_subjects": human_subjects, "deidentified": deidentified if human_subjects else None,
        "approval_reference": approval_reference if human_subjects else None,
        "policy_consent_at": time.time(), "revision_of": revision_of,
    }
    try:
        await store.create(record, me)
    except Exception:
        stored_files.delete(submission_id)
        raise
    pipeline.enqueue(submission_id)
    return {"submission_id": submission_id, "status": record["status"],
            "graph_iri": graph, "new_graph": new_graph, "status_url": _status_url(submission_id)}


# -- reading ----------------------------------------------------------------------------
def _public_view(rec: dict) -> dict:
    out = {k: v for k, v in rec.items() if k not in ("claimed_at", "space_id")}
    return out


async def _is_space_owner(space_id: str, me: str) -> bool:
    """Owner of the space, directly or through a space above it."""
    return await sp.member_role(space_id, me) == "owner"


async def _can_see(rec: dict, me: str) -> bool:
    """The submitter, the destination space's owners, and admins can see a submission."""
    return (rec["submitter"] == me or await rbac.is_admin(me)
            or await _is_space_owner(rec["space_id"], me))


async def _get_visible(submission_id: str, me: str) -> dict:
    rec = await store.get(submission_id)
    if rec is None or not await _can_see(rec, me):
        raise HTTPException(404, "submission not found")
    return rec


async def _get_own(submission_id: str, me: str, action: str) -> dict:
    """Only the submitter answers flags or withdraws. Others who can see the submission
    get 403; everyone else 404, so its existence isn't revealed."""
    rec = await _get_visible(submission_id, me)
    if rec["submitter"] != me:
        raise HTTPException(403, f"only the submitter can {action}")
    return rec


@router.get("/submissions", dependencies=[Depends(require_scopes(["read"]))],
            summary="Your submissions; space=<slug> for everyone's into a space you own; "
                    "admins: all=true for everyone's")
async def list_submissions(
    user: Annotated[LoginUserIn, Depends(get_current_user)],
    status_: Annotated[Optional[str], Query(alias="status")] = None,
    space: Annotated[Optional[str], Query(description="Slug of a space you own")] = None,
    all: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    me = _agent(user)
    if all and not await rbac.is_admin(me):
        raise HTTPException(403, "only admins can see all submissions")
    space_id = None
    if space is not None:
        found = await sp.get_space(space)
        if not found:
            raise HTTPException(404, "space not found")
        if not (await rbac.is_admin(me) or await _is_space_owner(found["space_id"], me)):
            raise HTTPException(403, "only the space's owners and admins can see its submissions")
        space_id = found["space_id"]
    submitter = None if (all or space_id) else me
    rows = await store.list_for(submitter, status_, limit, offset, space_id=space_id)
    return {"submissions": [_public_view(r) for r in rows]}


@router.get("/submissions/{submission_id}", dependencies=[Depends(require_scopes(["read"]))],
            summary="A submission: status, reports, and its status history")
async def get_submission(submission_id: str, user: Annotated[LoginUserIn, Depends(get_current_user)]):
    rec = await _get_visible(submission_id, _agent(user))
    return {**_public_view(rec), "history": await store.events(submission_id)}


# -- 6. Respond to flags and suggestions; withdraw -------------------------------------------
class Response(BaseModel):
    answer: Literal["continue", "stop"]
    note: Optional[str] = Field(None, max_length=2000)


async def _move(rec: dict, new: State, me: str, **kw):
    try:
        await store.transition(rec["submission_id"], State(rec["status"]), new, me, **kw)
    except InvalidTransition as e:
        raise HTTPException(409, str(e))
    except store.Conflict as e:
        raise HTTPException(409, str(e))
    rec["status"] = new.value
    if new in (State.STOPPED_BY_SUBMITTER, State.REMOVED, State.LOAD_CANCELLED):
        await pipeline.end_cleanup(rec)
    return {"submission_id": rec["submission_id"], "status": new.value,
            "status_url": _status_url(rec["submission_id"])}


@router.post("/submissions/{submission_id}/respond", dependencies=[Depends(require_scopes(["write"]))],
             summary="Continue or stop after flags (one answer for all flags of the step)")
async def respond(submission_id: str, body: Response, user: Annotated[LoginUserIn, Depends(get_current_user)]):
    me = _agent(user)
    rec = await _get_own(submission_id, me, "respond")
    if rec["status"] != State.AWAITING_SUBMITTER.value:
        raise HTTPException(409, f"the submission is {rec['status']}, not waiting for you")
    asked_by = State(rec["waiting_after"])
    response = {"by": me, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "asked_by": asked_by.value, "answer": body.answer, "note": body.note}
    if body.answer == "stop":
        return await _move(rec, State.STOPPED_BY_SUBMITTER, me, response=response, reason=body.note)
    new = after_response(asked_by, rec["has_model"], rec["has_data"], rec["curated"])
    result = await _move(rec, new, me, response=response, reason=body.note)
    pipeline.enqueue(submission_id)
    return result


@router.post("/submissions/{submission_id}/withdraw", dependencies=[Depends(require_scopes(["write"]))],
             summary="Withdraw your submission while it is in review")
async def withdraw(submission_id: str, user: Annotated[LoginUserIn, Depends(get_current_user)]):
    me = _agent(user)
    rec = await _get_own(submission_id, me, "withdraw")
    if rec["status"] != State.IN_REVIEW.value:
        raise HTTPException(409, f"the submission is {rec['status']}, not in review")
    return await _move(rec, State.STOPPED_BY_SUBMITTER, me, reason="withdrawn by the submitter")


# -- 9-13. Admin actions -----------------------------------------------------------------
class AdminAction(BaseModel):
    reason: Optional[str] = Field(None, max_length=2000)


_ADMIN_MOVES = {
    "orphan": (State.AWAITING_SUBMITTER, State.ORPHANED),
    "unorphan": (State.ORPHANED, State.AWAITING_SUBMITTER),
    "remove": (State.ORPHANED, State.REMOVED),
    "retry-load": (State.LOAD_FAILED, State.LOADING),
    "cancel-load": (State.LOAD_FAILED, State.LOAD_CANCELLED),
}


def orphan_after_seconds() -> float:
    import os
    return float(os.getenv("SUBMISSION_ORPHAN_AFTER_SECONDS", str(ORPHAN_AFTER_SECONDS_DEFAULT)))


@router.post("/submissions/{submission_id}/{action}", dependencies=[Depends(require_scopes(["write"]))],
             summary="Admin: orphan, unorphan, remove, retry-load or cancel-load")
async def admin_action(submission_id: str, action: str, user: Annotated[LoginUserIn, Depends(get_current_user)],
                       body: Optional[AdminAction] = None):
    if action not in _ADMIN_MOVES:
        raise HTTPException(404, "unknown action")
    me = _agent(user)
    if not await rbac.is_admin(me):
        raise HTTPException(403, "admins only")
    rec = await store.get(submission_id)
    if rec is None:
        raise HTTPException(404, "submission not found")
    expected, new = _ADMIN_MOVES[action]
    if rec["status"] != expected.value:
        raise HTTPException(409, f"the submission is {rec['status']}; {action} needs {expected.value}")
    if action == "orphan" and time.time() - rec["updated_at"] < orphan_after_seconds():
        raise HTTPException(409, "the submission has not waited long enough to be marked orphaned")
    reason = body.reason if body else None
    if action == "cancel-load" and not reason:
        raise HTTPException(422, "give the cause when cancelling a load")
    keep_waiting = State(rec["waiting_after"]) if action in ("orphan", "unorphan") and rec.get("waiting_after") else None
    result = await _move(rec, new, me, reason=reason, waiting_after=keep_waiting)
    if new == State.LOADING:
        pipeline.enqueue(submission_id)
    return result
