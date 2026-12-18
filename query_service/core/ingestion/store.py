"""Postgres storage for submission records and their status history.

The tables are created in main.py's startup (SUBMISSIONS_DDL below is the text it
runs). Every status change goes through ``transition``, which checks the move against
states.TRANSITIONS and applies it only if the submission is still in the expected
state, so two workers (or a worker and a person) can't both move it.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

from core.database import get_db_connection
from core.ingestion.states import RUNNING, State, check_transition

SUBMISSIONS_DDL = """
CREATE TABLE IF NOT EXISTS submissions (
    submission_id TEXT PRIMARY KEY,
    submitter TEXT NOT NULL,
    space_id TEXT NOT NULL,
    space_slug TEXT NOT NULL,
    graph_iri TEXT NOT NULL,
    new_graph BOOLEAN NOT NULL DEFAULT FALSE,
    graph_description TEXT,
    curated BOOLEAN NOT NULL DEFAULT FALSE,
    public BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL,
    waiting_after TEXT,
    files JSONB NOT NULL DEFAULT '[]'::jsonb,
    has_model BOOLEAN NOT NULL DEFAULT FALSE,
    has_data BOOLEAN NOT NULL DEFAULT TRUE,
    data_model TEXT,
    provenance JSONB NOT NULL DEFAULT '{}'::jsonb,
    license TEXT,
    human_subjects BOOLEAN NOT NULL,
    deidentified BOOLEAN,
    approval_reference TEXT,
    policy_consent_at DOUBLE PRECISION NOT NULL,
    revision_of TEXT REFERENCES submissions(submission_id),
    reports JSONB NOT NULL DEFAULT '{}'::jsonb,
    responses JSONB NOT NULL DEFAULT '[]'::jsonb,
    error TEXT,
    claimed_at DOUBLE PRECISION,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS submissions_submitter_idx ON submissions (submitter, created_at DESC);
CREATE INDEX IF NOT EXISTS submissions_status_idx ON submissions (status);
CREATE TABLE IF NOT EXISTS submission_events (
    id SERIAL PRIMARY KEY,
    submission_id TEXT NOT NULL REFERENCES submissions(submission_id) ON DELETE CASCADE,
    from_status TEXT,
    to_status TEXT NOT NULL,
    process TEXT NOT NULL,
    actor TEXT NOT NULL,
    at DOUBLE PRECISION NOT NULL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS submission_events_sub_idx ON submission_events (submission_id, id);
"""

_JSON_COLUMNS = ("files", "provenance", "reports", "responses")


class Conflict(Exception):
    """The submission was not in the expected state (someone else moved it)."""


def _row(row) -> Dict[str, Any]:
    d = dict(row)
    for k in _JSON_COLUMNS:
        if isinstance(d.get(k), str):
            d[k] = json.loads(d[k])
    return d


async def create(record: Dict[str, Any], actor: str) -> None:
    now = time.time()
    columns = [
        "submission_id", "submitter", "space_id", "space_slug", "graph_iri", "new_graph",
        "graph_description", "curated", "public", "status", "files", "has_model", "has_data",
        "data_model", "provenance", "license", "human_subjects", "deidentified",
        "approval_reference", "policy_consent_at", "revision_of",
    ]
    values = [json.dumps(record[c]) if c in _JSON_COLUMNS else record.get(c) for c in columns]
    placeholders = ", ".join(f"${i}" for i in range(1, len(columns) + 3))
    async with get_db_connection() as conn:
        async with conn.transaction():
            await conn.execute(
                f"INSERT INTO submissions ({', '.join(columns)}, created_at, updated_at) "
                f"VALUES ({placeholders})",
                *values, now, now,
            )
            await conn.execute(
                "INSERT INTO submission_events (submission_id, from_status, to_status, process, actor, at) "
                "VALUES ($1, NULL, $2, 'submit', $3, $4)",
                record["submission_id"], record["status"], actor, now,
            )


async def get(submission_id: str) -> Optional[Dict[str, Any]]:
    async with get_db_connection() as conn:
        row = await conn.fetchrow("SELECT * FROM submissions WHERE submission_id = $1", submission_id)
        return _row(row) if row else None


async def events(submission_id: str) -> List[Dict[str, Any]]:
    async with get_db_connection() as conn:
        rows = await conn.fetch(
            "SELECT from_status, to_status, process, actor, at, reason FROM submission_events "
            "WHERE submission_id = $1 ORDER BY id", submission_id)
        return [dict(r) for r in rows]


async def list_for(submitter: Optional[str], status: Optional[str] = None,
                   limit: int = 50, offset: int = 0, *, space_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Submissions of one submitter and/or into one space (all, with neither, for admins)."""
    where, args = [], []
    if submitter is not None:
        args.append(submitter)
        where.append(f"submitter = ${len(args)}")
    if space_id is not None:
        args.append(space_id)
        where.append(f"space_id = ${len(args)}")
    if status is not None:
        args.append(status)
        where.append(f"status = ${len(args)}")
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    args += [limit, offset]
    async with get_db_connection() as conn:
        rows = await conn.fetch(
            f"SELECT * FROM submissions {clause} ORDER BY created_at DESC "
            f"LIMIT ${len(args) - 1} OFFSET ${len(args)}", *args)
        return [_row(r) for r in rows]


async def transition(submission_id: str, expected: State, new: State, actor: str, *,
                     reason: Optional[str] = None, report: Optional[Dict[str, Any]] = None,
                     waiting_after: Optional[State] = None, response: Optional[Dict[str, Any]] = None,
                     error: Optional[str] = None) -> str:
    """Move a submission from ``expected`` to ``new``; record who, when and why.
    Raises InvalidTransition for a move the process doesn't allow, Conflict if the
    submission is no longer in ``expected``. Returns the process name."""
    process = check_transition(expected, new)
    now = time.time()
    async with get_db_connection() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                UPDATE submissions SET
                    status = $3,
                    updated_at = $4,
                    waiting_after = $5,
                    reports = CASE WHEN $6::text IS NULL THEN reports
                                   ELSE reports || jsonb_build_object($7::text, $6::jsonb) END,
                    responses = CASE WHEN $8::text IS NULL THEN responses
                                     ELSE responses || jsonb_build_array($8::jsonb) END,
                    error = COALESCE($9, error)
                WHERE submission_id = $1 AND status = $2
                RETURNING submission_id
                """,
                submission_id, State(expected).value, State(new).value, now,
                State(waiting_after).value if waiting_after else None,
                json.dumps(report) if report is not None else None,
                (report or {}).get("process", process),
                json.dumps(response) if response is not None else None,
                error,
            )
            if row is None:
                raise Conflict(f"submission {submission_id} is no longer {State(expected).value}")
            await conn.execute(
                "INSERT INTO submission_events (submission_id, from_status, to_status, process, actor, at, reason) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                submission_id, State(expected).value, State(new).value, process, actor, now,
                (reason or "")[:2000] or None,
            )
    return process


async def claim(submission_id: str, stale_seconds: float = 600) -> Optional[Dict[str, Any]]:
    """Claim a submission in a running state for this worker. Returns the record, or
    None if another worker holds it (a claim older than stale_seconds is taken over)."""
    now = time.time()
    async with get_db_connection() as conn:
        row = await conn.fetchrow(
            """
            UPDATE submissions SET claimed_at = $2
            WHERE submission_id = $1 AND status = ANY($3::text[])
              AND (claimed_at IS NULL OR claimed_at < $2::double precision - $4::double precision)
            RETURNING *
            """,
            submission_id, now, [s.value for s in RUNNING], stale_seconds,
        )
        return _row(row) if row else None


async def release(submission_id: str) -> None:
    async with get_db_connection() as conn:
        await conn.execute("UPDATE submissions SET claimed_at = NULL WHERE submission_id = $1", submission_id)


async def running_ids() -> List[str]:
    async with get_db_connection() as conn:
        rows = await conn.fetch(
            "SELECT submission_id FROM submissions WHERE status = ANY($1::text[]) ORDER BY created_at",
            [s.value for s in RUNNING])
        return [r["submission_id"] for r in rows]
