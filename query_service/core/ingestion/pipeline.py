"""The BrainKB pipeline: runs the automatic steps of a submission, one after another.

A submission in a running state is put on an in-process queue; a single consumer
claims it in Postgres (so two gunicorn workers never run the same one) and moves it
through the steps until it reaches a state that waits for a person, needs an admin,
or ends. On startup, submissions left in a running state are queued again: every
step can run again safely (the staging graph is replaced, not appended to).

Not implemented yet, with the step passing through: model validation (submissions
with a model are refused at Submit), enrichment (no suggestions), review (no space
is curated yet, so no submission reaches it).
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any, Dict, Optional

from rdflib import Graph

from core.ingestion import collection as coll
from core.ingestion import files as stored_files
from core.ingestion import graphstore, store
from core.ingestion.data_validation import skolemize, validate_data
from core.ingestion.file_check import check_files
from core.ingestion.findings import BLOCK, FLAG, NOTE, Finding, has, report
from core.ingestion.screen import screen
from core.ingestion.states import (
    END_STATES, RUNNING, State, after_enrich, after_screen,
)

logger = logging.getLogger(__name__)
PIPELINE = "brainkb-pipeline"

_queue: Optional[asyncio.Queue] = None
_consumer: Optional[asyncio.Task] = None


def _get_queue() -> asyncio.Queue:
    global _queue
    if _queue is None:
        _queue = asyncio.Queue()
    return _queue


def enqueue(submission_id: str) -> None:
    _get_queue().put_nowait(submission_id)


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat().replace("+00:00", "Z")


class _Run:
    """One pass of the pipeline over one submission; keeps the parsed data between steps."""

    def __init__(self, record: Dict[str, Any]):
        self.rec = record
        self.sid = record["submission_id"]
        self.data: Optional[Graph] = None
        self.validator: Optional[str] = None

    @property
    def state(self) -> State:
        return State(self.rec["status"])

    async def move(self, new: State, *, findings=None, process: Optional[str] = None,
                   reason: Optional[str] = None, waiting_after: Optional[State] = None,
                   error: Optional[str] = None) -> None:
        rep = report(process, findings) if findings is not None and process else None
        await store.transition(self.sid, self.state, new, PIPELINE, reason=reason, report=rep,
                               waiting_after=waiting_after, error=error)
        self.rec["status"] = new.value
        if new in END_STATES and new != State.INGESTED:
            await end_cleanup(self.rec)

    def _parse(self) -> list:
        """Load the stored files and parse them (File check); returns the findings."""
        uploaded = stored_files.load(self.sid, self.rec["files"])
        data_files = [f for f in uploaded if f.role == "data"]
        validators = [f for f in uploaded if f.role == "validator"]
        self.validator = validators[0].content.decode("utf-8", "replace") if validators else None
        findings, graph = check_files(data_files)
        self.data = graph
        return findings

    # -- steps ------------------------------------------------------------------
    async def checking_file(self):
        findings = self._parse()
        if has(findings, BLOCK):
            await self.move(State.VALIDATION_FAILED, findings=findings, process="file_check",
                            reason="file check found blocks")
        else:
            await self.move(State.SCREENING, findings=findings, process="file_check")

    async def screening(self):
        if self.data is None:
            self._parse()
        findings = screen(self.data, bool(self.rec["human_subjects"]))
        if has(findings, BLOCK):
            await self.move(State.SCREENING_FAILED, findings=findings, process="screen",
                            reason="screening found blocks")
        elif has(findings, FLAG):
            await self.move(State.AWAITING_SUBMITTER, findings=findings, process="screen",
                            waiting_after=State.SCREENING, reason="screening found flags")
        else:
            await self.move(after_screen(self.rec["has_model"]), findings=findings, process="screen")

    async def validating_model(self):
        # Refused at Submit for now; kept so a record can't get stuck here.
        await self.move(State.VALIDATION_FAILED, process="model_validation",
                        findings=[Finding(BLOCK, "model", "model submissions are not supported yet")],
                        reason="model validation not implemented")

    async def validating_data(self):
        if self.data is None:
            self._parse()
        rec = self.rec
        provenance, license_, conflicts = coll.combine_provenance(rec["provenance"], rec["license"], self.data)
        findings = validate_data(self.data, provenance=provenance, license_=license_,
                                 curated=rec["curated"], public=rec["public"], shapes_ttl=self.validator)
        findings += [Finding(NOTE, "provenance_conflict",
                             f"'{name}' differs between the form and the files; the form's value is used")
                     for name in conflicts]
        if has(findings, BLOCK):
            await self.move(State.VALIDATION_FAILED, findings=findings, process="data_validation",
                            reason="data validation found blocks")
            return
        slug = rec["space_slug"]
        data = skolemize(self.data, coll.genid_base(slug, self.sid))
        collection = coll.build_collection(
            space_slug=slug, submission_id=self.sid, submitter=rec["submitter"],
            submitted_at=_iso(rec["created_at"]), provenance=provenance, license_=license_,
            human_subjects=rec["human_subjects"], approval_reference=rec.get("approval_reference"),
            data=data)
        await graphstore.put_graph(coll.staging_graph(slug, self.sid), data + collection)
        await self.move(State.CONNECTING, findings=findings, process="data_validation")

    async def connecting(self):
        # Enrichment is not implemented yet: no suggestions, so nothing to answer.
        findings = [Finding(NOTE, "enrichment", "enrichment is not available yet; no suggestions")]
        await self.move(after_enrich(self.rec["curated"]), findings=findings, process="enrich")

    async def loading(self):
        rec = self.rec
        slug, dest = rec["space_slug"], rec["graph_iri"]
        staging = coll.staging_graph(slug, self.sid)
        from core.provenance import build_ingestion_provenance, count_graph_triples, delta_graph_for, write_provenance
        delta = delta_graph_for(self.sid)
        started = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            async with _graph_lock(dest):
                if rec["new_graph"]:
                    await _create_graph(rec)
                decisions = Graph()
                coll.add_decisions(decisions, slug, self.sid, rec.get("responses") or [])
                added = await count_graph_triples(staging)
                await graphstore.update(graphstore.load_update(
                    staging=staging, enrichment=coll.enrichment_graph(slug, self.sid),
                    destination=dest, delta=delta, extra=decisions))
        except Exception as e:
            logger.error("[submissions] load of %s failed: %s", self.sid, e, exc_info=True)
            await self.move(State.LOAD_FAILED, process="load", error=str(e)[:2000],
                            findings=[Finding(BLOCK, "load", "loading into the destination graph failed")],
                            reason="load failed")
            return
        ended = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        data_files = [f for f in rec["files"] if f.get("role") == "data"]
        await write_provenance(build_ingestion_provenance(
            job_id=self.sid, agent_id=rec["submitter"], named_graph_iri=dest,
            started_at=started, ended_at=ended, status="done",
            total_files=len(data_files), success_count=len(data_files), fail_count=0,
            results=[{"file": f["name"], "success": True, "size_bytes": f["size_bytes"]} for f in data_files],
            delta_graph=delta, added_triple_count=added))
        await self.move(State.INGESTED, process="load", findings=[], reason="loaded")
        stored_files.delete(self.sid)
        try:
            from core import indexing
            await indexing.enqueue_ingest(dest, delta)
        except Exception as e:  # search indexing is best-effort, as for the older ingest
            logger.warning("[submissions] indexing not queued for %s: %s", self.sid, e)


async def _create_graph(rec: Dict[str, Any]) -> None:
    """Register a new destination graph and bind it to the space (done at Load, so a
    submission that never loads leaves no empty graph behind)."""
    from core import spaces
    from core.graph_database_connection_manager import check_named_graph_exists, insert_data_gdb_async
    from core.provenance import agent_ref
    from core.shared import named_graph_metadata
    await spaces.attach_graph(rec["space_id"], rec["graph_iri"])
    if not await check_named_graph_exists(rec["graph_iri"]):
        await insert_data_gdb_async(named_graph_metadata(
            named_graph_url=rec["graph_iri"],
            description=rec.get("graph_description") or f"Created by submission {rec['submission_id']}",
            agent_uri=str(agent_ref(rec["submitter"]))))
    space = await spaces.get_space(rec["space_slug"])
    if space:
        await spaces.mirror_space_to_rdf(space)


class _graph_lock:
    """Loads into the same destination graph run one at a time (Postgres advisory lock,
    held on one connection for the duration of the load)."""

    def __init__(self, graph_iri: str):
        self.graph_iri = graph_iri
        self._cm = None
        self._conn = None

    async def __aenter__(self):
        from core.database import get_db_connection
        self._cm = get_db_connection()
        self._conn = await self._cm.__aenter__()
        await self._conn.execute("SELECT pg_advisory_lock(hashtextextended($1, 0))", self.graph_iri)
        return self

    async def __aexit__(self, *exc):
        try:
            await self._conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", self.graph_iri)
        finally:
            await self._cm.__aexit__(*exc)


async def end_cleanup(record: Dict[str, Any]) -> None:
    """In every end state except ingested: delete the staging graph and the uploaded
    files; the submission record stays."""
    sid, slug = record["submission_id"], record["space_slug"]
    try:
        await graphstore.drop_graphs(coll.staging_graph(slug, sid), coll.enrichment_graph(slug, sid))
    except Exception as e:
        logger.warning("[submissions] could not drop staging graphs of %s: %s", sid, e)
    stored_files.delete(sid)


async def run(submission_id: str) -> None:
    """Run the automatic steps of one submission until it waits, needs an admin, or ends."""
    rec = await store.claim(submission_id)
    if rec is None:
        return
    r = _Run(rec)
    try:
        while r.state in RUNNING:
            step = getattr(r, r.state.value)
            await step()
    except store.Conflict:
        logger.info("[submissions] %s was moved by someone else; stopping this run", submission_id)
    except FileNotFoundError:
        logger.error("[submissions] uploaded files of %s are gone", submission_id)
        await _fail_lost_files(r)
    except Exception as e:
        logger.error("[submissions] %s failed in %s: %s", submission_id, r.state.value, e, exc_info=True)
        await _fail_unexpected(r, e)
    finally:
        await store.release(submission_id)


async def _fail_lost_files(r: _Run) -> None:
    findings = [Finding(BLOCK, "files_lost", "the uploaded files were lost on the server; please submit again")]
    if r.state in (State.CHECKING_FILE, State.SCREENING, State.VALIDATING_DATA, State.VALIDATING_MODEL):
        await r.move(State.VALIDATION_FAILED if r.state != State.SCREENING else State.SCREENING_FAILED,
                     findings=findings, process=r.state.value, reason="uploaded files lost")


async def _fail_unexpected(r: _Run, e: Exception) -> None:
    """An error in our code or the infrastructure, not in the data. A load goes to
    load_failed (an admin retries); other steps are left in their state and retried
    on the next start, unless the failure is in the data's own checks."""
    if r.state == State.LOADING:
        try:
            await r.move(State.LOAD_FAILED, process="load", error=str(e)[:2000],
                         findings=[Finding(BLOCK, "load", "loading failed")], reason="load failed")
        except Exception:
            logger.error("[submissions] could not record load failure for %s", r.sid, exc_info=True)


async def _consume() -> None:
    q = _get_queue()
    while True:
        sid = await q.get()
        try:
            await run(sid)
        except Exception as e:
            logger.error(f"[submissions] consumer error: {e}", exc_info=True)
        finally:
            q.task_done()


async def start_worker() -> None:
    """Start the consumer and queue submissions left in a running state."""
    global _consumer
    try:
        pending = await store.running_ids()
    except Exception as e:
        logger.warning(f"[submissions] recovery query failed: {e}")
        pending = []
    if _consumer is None or _consumer.done():
        _consumer = asyncio.create_task(_consume())
        logger.info("[submissions] pipeline consumer started")
    for sid in pending:
        enqueue(sid)
    if pending:
        logger.info(f"[submissions] queued {len(pending)} submission(s) from the previous run")
