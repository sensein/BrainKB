"""SynthScholar review ingestion — the output directory of a SynthScholar run.

POST   /synthscholar/reviews                      ingest an output directory into a space
GET    /synthscholar/reviews                      reviews the caller can read
GET    /synthscholar/reviews/{review_id}          one review: summary, content, provenance, files
GET    /synthscholar/reviews/{review_id}/files/{path}   one of its files
GET    /synthscholar/reviews/{review_id}/studies    included studies (filters: text, full text/abstract, route, RoB, years)
GET    /synthscholar/reviews/{review_id}/screening  screening audit trail with counts and exclusion reasons
GET    /synthscholar/reviews/{review_id}/evidence   evidence spans behind the review's claims
GET    /synthscholar/reviews/{review_id}/records    per-study charting / appraisal / narrative records
GET    /synthscholar/reviews/{review_id}/text       the review's own text sections
GET    /synthscholar/studies                        which readable reviews include or screened a study (doi/pmid/title)

Permissions are the space's, the same as any ingest: ingesting needs the ingest
role and owner/editor (or manage) rights on the space; reading a review or its
files needs read access to the space it was ingested into (public spaces: anyone).
See core/synthscholar.py for what is kept and what goes into the graph.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response

from core import rbac
from core import reserved_graphs as reserved
from core import spaces as sp
from core import synthscholar as ss
from core.database import create_job
from core.graph_database_connection_manager import (
    check_named_graph_exists, graph_store_endpoint, insert_data_gdb_async,
)
from core.models.user import LoginUserIn
from core.provenance import agent_ref
from core.security import get_current_user, get_current_user_optional, require_scopes, verify_user_access
from core.shared import named_graph_metadata

router = APIRouter()
logger = logging.getLogger(__name__)


def _agent(user) -> str:
    try:
        return str(user["email"] or user["id"])
    except (KeyError, TypeError, IndexError):
        return "unknown"


async def _can_read(space: Optional[dict], member: Optional[str]) -> bool:
    """The same rule as reading a space's data (GET /spaces/{slug}/data)."""
    if not space:
        return False      # the space was deleted: so was the review's graph
    if space["visibility"] != "public":
        if member is None or await sp.member_role(space["space_id"], member) is None \
                or not await rbac.has_capability(member, rbac.READ_PRIVATE):
            return False
    return await sp.space_action_permitted(space, "read", member)


async def _can_add_graph(space: dict, member: str) -> bool:
    """The same rule as POST /spaces/{slug}/graphs: owner/editor, or a space manager."""
    from core.routers.spaces import _can_manage
    if await _can_manage(space, member):
        return True
    return await sp.member_role(space["space_id"], member) in sp.WRITE_ROLES


def _parse_left_out(raw: Optional[str]) -> list:
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "left_out must be a JSON list of {path, reason}")
    return items if isinstance(items, list) else []


async def _start_ingest_job(user_id: str, graph_iri: str, files: dict[str, bytes]) -> str:
    """Create an ordinary ingest job for these RDF files and run it in the background
    — the same job, provenance (PROV-O activity, delta) and search indexing as
    POST /insert/files/knowledge-graph-triples."""
    from core.routers.insert import JOB_BASE_DIR, _running_job_tasks, run_ingest_job
    job_id = uuid.uuid4().hex
    job_dir = os.path.join(JOB_BASE_DIR, user_id, f"job_{job_id}")
    os.makedirs(job_dir, exist_ok=True)
    for name, content in files.items():
        with open(os.path.join(job_dir, name), "wb") as out:
            out.write(content)
    await create_job(job_id=job_id, user_id=user_id, status="pending", total_files=len(files),
                     processed_files=0, success_count=0, fail_count=0, endpoint=graph_store_endpoint(),
                     graph=graph_iri, job_dir=job_dir, start_time=time.time(), end_time=None)

    async def run_and_track():
        try:
            await run_ingest_job(job_id, 8, user_id, False)
        finally:
            _running_job_tasks.pop(job_id, None)
    _running_job_tasks[job_id] = asyncio.create_task(run_and_track())
    return job_id


@router.post("/synthscholar/reviews", status_code=202,
             dependencies=[Depends(require_scopes(["write"]))],
             summary="Ingest a SynthScholar review (its output directory) into a space",
             description="Upload every file of a SynthScholar run's output directory (each filename is its "
                         "path inside the folder). review.json and review.ttl are required. The review's graph, "
                         "https://brainkb.org/synthscholar/reviews/<protocol.review_id>/, is registered in the "
                         "space; review.ttl plus an import record linking every kept file are ingested as a job; "
                         "the files (all but work/) are kept and served under the space's read rules. Once per review.")
async def ingest_review(
    user: Annotated[LoginUserIn, Depends(get_current_user)],
    space_slug: Annotated[str, Form(description="Space to ingest into")],
    files: Annotated[list[UploadFile], File(description="The output directory's files")],
    left_out: Annotated[Optional[str], Form(description="JSON list of {path, reason} not uploaded (e.g. work/)")] = None,
    user_id: Annotated[Optional[str], Form(description="Job owner id (defaults to your email)")] = None,
):
    member = _agent(user)
    if not await rbac.has_capability(member, rbac.INGEST):
        raise HTTPException(403, "Not authorized to ingest: a write-capable role is required.")
    space = await sp.get_space(space_slug)
    if space is not None:
        space_slug = space["slug"]          # an old slug of a renamed space
    if not space:
        raise HTTPException(404, f"space {space_slug!r} not found")
    if not await _can_add_graph(space, member):
        raise HTTPException(403, "only the space owner/editors (or a space manager) can add a review to it")
    allowed, why = await sp.can_write_space(space, member)
    if not allowed:
        raise HTTPException(403, f"Not authorized to ingest into this space: {why}")
    job_user = user_id or member
    verify_user_access(job_user, user)

    try:
        plan = ss.plan_import([(f.filename or "", await f.read()) for f in files], _parse_left_out(left_out))
        review = ss.read_review(plan)
        review_id = ss.review_id_of(review)
    except ss.ImportError_ as e:
        raise HTTPException(400, str(e))
    graph_iri = ss.graph_iri_for(review_id, space_slug)

    ok, why = await reserved.check_allowed(graph_iri, member, space["space_id"])
    if not ok:
        raise HTTPException(403, why)
    # Once per review per space: its graph is append-only (a second pass would not
    # de-duplicate, it would add a disconnected copy). The same run can go into other
    # spaces; into this one again it is refused.
    existing = await ss.get_row(space_slug, review_id)
    if existing:
        holder = await sp.get_space_for_graph(existing["graph_iri"])
        if holder is not None and holder.get("slug") == space_slug:
            raise HTTPException(409, f"review {review_id} is already in space {space_slug} ({existing['graph_iri']})")
        # Its graph is gone (the space was deleted and made again): a leftover record.
        await ss.delete_review(space_slug, review_id)
    if await check_named_graph_exists(graph_iri) or await sp.get_space_for_graph(graph_iri) is not None:
        raise HTTPException(409, f"the graph {graph_iri} is already registered — this review was ingested "
                                 f"into {space_slug} before")

    try:
        await sp.attach_graph(space["space_id"], graph_iri)
    except sp.GraphAlreadyBound as e:
        raise HTTPException(409, str(e))
    summary = ss.summary_of(review)
    await insert_data_gdb_async(named_graph_metadata(
        named_graph_url=graph_iri,
        description=f"SynthScholar review: {summary.get('title') or review_id}"[:300],
        agent_uri=str(agent_ref(member)),
    ))
    await sp.mirror_space_to_rdf(await sp.get_space(space_slug) or space)

    imported_at = ss.now_utc()
    manifest = {**plan.manifest(), "imported_by": member, "imported_at": imported_at.isoformat(),
                "local_run": ss.local_run_provenance(plan)}
    await ss.save_review(review_id=review_id, space_slug=space_slug, graph_iri=graph_iri, owner_email=member,
                         imported_at=imported_at,
                         summary=summary, detail=ss.detail_of(review), manifest=manifest, plan=plan)
    record = ss.import_record_ttl(review_id, plan, agent=agent_ref(member), imported_at=imported_at.isoformat(),
                                  space_slug=space_slug, summary=summary, graph_iri=graph_iri)
    try:
        job_id = await _start_ingest_job(job_user, graph_iri, {
            "review.ttl": plan.get("review.ttl").content,          # plan_import guarantees it
            "synthscholar-import.ttl": record.encode("utf-8"),
        })
    except Exception:
        logger.exception("[synthscholar] could not start the ingest job for %s", review_id)
        await ss.delete_review(space_slug, review_id)   # the graph stays registered and empty; a retry is refused (409)
        raise HTTPException(500, "The review was received but its ingest job could not be started.")
    await ss.set_job(space_slug, review_id, job_id)
    logger.info("[synthscholar] %s ingested %s into %s (%d files, %d left out) job=%s",
                member, review_id, space_slug, len(plan.files), len(plan.skipped), job_id)
    return {"review_id": review_id, "graph_iri": graph_iri, "space_slug": space_slug, "job_id": job_id,
            "title": summary.get("title"), "files_kept": len(plan.files), "left_out": len(plan.skipped),
            "status_url": f"/api/insert/jobs?job_id={job_id}&user_id={job_user}"}


async def _readable_summaries(user, space: Optional[str] = None, q: str = "") -> list[dict]:
    space = await sp.canonical_slug(space) if space else space
    member = _agent(user) if user else None
    cache: dict = {}
    out = []
    ql = q.strip().lower()
    for r in await ss.list_reviews():
        if space and r["space_slug"] != space:
            continue
        if ql and ql not in f"{r.get('title', '')} {r.get('research_question', '')} {r['review_id']}".lower():
            continue
        slug = r["space_slug"]
        if slug not in cache:
            s = await sp.get_space(slug)
            cache[slug] = (await _can_read(s, member), (s or {}).get("visibility"))
        readable, visibility = cache[slug]
        if not readable:
            continue
        if member is None:
            r.pop("owner_email", None)
        out.append({**r, "space_visibility": visibility})
    return out


@router.get("/synthscholar/reviews", summary="SynthScholar reviews you can read")
async def list_reviews(user: Annotated[Optional[object], Depends(get_current_user_optional)],
                       space: Optional[str] = Query(default=None, description="Only this space"),
                       q: str = Query(default="", description="Text in the title or research question")):
    return {"reviews": await _readable_summaries(user, space, q)}


SPACE_Q = Query(default=None, description="The space holding the review — needed only when the same "
                                          "review is in several spaces you can read")


async def _locate(review_id: str, user, space: Optional[str]) -> str:
    """The space of the readable copy of this review. A review is unique per space;
    with no `space` given, the one readable copy is used, and several are a 409 that
    names them (never a guess). 404 when none is readable — private reviews are not
    disclosed."""
    space = await sp.canonical_slug(space) if space else space
    member = _agent(user) if user else None
    readable = []
    for r in await ss.list_reviews(review_id):
        if space and r["space_slug"] != space:
            continue
        if await _can_read(await sp.get_space(r["space_slug"]), member):
            readable.append(r["space_slug"])
    if not readable:
        raise HTTPException(404, f"review {review_id!r} not found")
    if len(readable) > 1:
        raise HTTPException(409, {"message": f"review {review_id!r} is in several spaces — pass space",
                                  "spaces": sorted(readable)})
    return readable[0]


async def _readable_review(review_id: str, user, space: Optional[str] = None) -> dict:
    review = await ss.get_review(await _locate(review_id, user, space), review_id)
    if review is None:
        raise HTTPException(404, f"review {review_id!r} not found")
    return review


@router.get("/synthscholar/reviews/{review_id}", summary="One SynthScholar review")
async def get_review(review_id: str, user: Annotated[Optional[object], Depends(get_current_user_optional)],
                     space: Optional[str] = SPACE_Q):
    review = await _readable_review(review_id, user, space)
    if not user:
        review.pop("owner_email", None)
        review["manifest"].pop("imported_by", None)
    review["manifest"]["skipped_count"] = len(review["manifest"].get("skipped") or [])
    review["manifest"]["skipped_reasons"] = sorted({s.get("reason", "") for s in review["manifest"].get("skipped") or []})
    review["manifest"].pop("skipped", None)        # can run to thousands of work/ paths
    review["manifest"].pop("files", None)          # same as `files`
    return review


@router.get("/synthscholar/reviews/{review_id}/files/{path:path}", summary="A file kept with a review")
async def get_file(review_id: str, path: str, user: Annotated[Optional[object], Depends(get_current_user_optional)],
                   download: bool = False, space: Optional[str] = SPACE_Q):
    where = await _locate(review_id, user, space)
    clean = ss.clean_path(path)
    f = await ss.get_file(where, review_id, clean) if clean else None
    if f is None:
        raise HTTPException(404, "file not found")
    name = clean.rsplit("/", 1)[-1]
    return Response(f["content"], media_type=f["media_type"], headers={
        "Content-Disposition": f'{"attachment" if download else "inline"}; filename="{name}"',
        "ETag": f'"{f["sha256"]}"',
        # served from the API origin: never let an uploaded file run script there
        "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox",
        "X-Content-Type-Options": "nosniff",
    })


async def _review_json(review_id: str, user, space: Optional[str] = None) -> dict:
    where = await _locate(review_id, user, space)       # 404 unless the caller can read the space
    data = await ss.load_review_json(where, review_id)
    if data is None:
        raise HTTPException(404, "this review has no review.json")
    return data


@router.get("/synthscholar/reviews/{review_id}/studies", summary="Included studies of a review")
async def review_studies(review_id: str, user: Annotated[Optional[object], Depends(get_current_user_optional)],
                         q: str = "", full_text: Optional[bool] = Query(default=None, description="true: read in full; false: abstract only"),
                         source: str = Query(default="", description="Full-text route, e.g. europe_pmc, unpaywall, ezproxy"),
                         rob: str = Query(default="", description="Risk-of-bias rating, e.g. low, high, some concerns"),
                         year_from: Optional[int] = None, year_to: Optional[int] = None,
                         with_abstract: bool = False, limit: int = 50, offset: int = 0,
                         space: Optional[str] = SPACE_Q):
    return ss.query_studies(await _review_json(review_id, user, space), q=q, full_text=full_text, source=source, rob=rob,
                            year_from=year_from, year_to=year_to, with_abstract=with_abstract, limit=limit, offset=offset)


@router.get("/synthscholar/reviews/{review_id}/screening", summary="Screening audit trail of a review")
async def review_screening(review_id: str, user: Annotated[Optional[object], Depends(get_current_user_optional)],
                           stage: str = Query(default="", description="title_abstract | full_text"),
                           decision: str = Query(default="", description="include | exclude"),
                           assessed_on: str = Query(default="", description="title_abstract | full_text | abstract_only"),
                           reason: str = Query(default="", description="Text or criterion code in the reason, e.g. EC2"),
                           q: str = "", pmid: str = "", limit: int = 50, offset: int = 0,
                         space: Optional[str] = SPACE_Q):
    return ss.query_screening(await _review_json(review_id, user, space), stage=stage, decision=decision,
                              assessed_on=assessed_on, reason=reason, q=q, pmid=pmid, limit=limit, offset=offset)


@router.get("/synthscholar/reviews/{review_id}/evidence", summary="Evidence spans of a review")
async def review_evidence(review_id: str, user: Annotated[Optional[object], Depends(get_current_user_optional)],
                          q: str = "", claim: str = "", pmid: str = "", grounded: Optional[bool] = None,
                          limit: int = 50, offset: int = 0,
                         space: Optional[str] = SPACE_Q):
    return ss.query_evidence(await _review_json(review_id, user, space), q=q, claim=claim, pmid=pmid, grounded=grounded,
                             limit=limit, offset=offset)


@router.get("/synthscholar/studies", summary="Which reviews include or screened a study")
async def find_study(user: Annotated[Optional[object], Depends(get_current_user_optional)],
                     doi: str = "", pmid: str = "", title: str = Query(default="", description="Part of the title")):
    if not (doi or pmid or title.strip()):
        raise HTTPException(400, "give doi, pmid or title")
    if title.strip() and len(title.strip()) < 6:
        raise HTTPException(400, "title must be at least 6 characters")
    out = []
    for r in await _readable_summaries(user):
        data = await ss.load_review_json(r["space_slug"], r["review_id"])
        if not data:
            continue
        hits = ss.study_in_review(data, doi=doi, pmid=pmid, title=title)
        if hits:
            out.append({"review_id": r["review_id"], "title": r.get("title"), "space_slug": r["space_slug"],
                        "matches": hits[:20]})
    return {"reviews": out}


@router.get("/synthscholar/reviews/{review_id}/records", summary="Per-study records of a review")
async def review_records(review_id: str, user: Annotated[Optional[object], Depends(get_current_user_optional)],
                         kind: str = Query(description="charting | appraisal | narrative"),
                         q: str = "", study: str = Query(default="", description="Source id, title, DOI or PMID"),
                         fields: str = Query(default="", description="Comma-separated fields to return"),
                         limit: int = 50, offset: int = 0,
                         space: Optional[str] = SPACE_Q):
    try:
        return ss.query_records(await _review_json(review_id, user, space), kind, q=q, study=study, fields=fields,
                                limit=limit, offset=offset)
    except ss.ImportError_ as e:
        raise HTTPException(400, str(e))


@router.get("/synthscholar/reviews/{review_id}/text", summary="A review's own text sections")
async def review_text(review_id: str, user: Annotated[Optional[object], Depends(get_current_user_optional)],
                      section: str = Query(default="", description="abstract, introduction, synthesis, bias, "
                                                                     "limitations, conclusions, research_question, "
                                                                     "search_queries, per_group — or all"),
                         space: Optional[str] = SPACE_Q):
    try:
        return ss.review_text(await _review_json(review_id, user, space), section)
    except ss.ImportError_ as e:
        raise HTTPException(400, str(e))
