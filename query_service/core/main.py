import logging
import os

# logging
from asgi_correlation_id import CorrelationIdMiddleware
from fastapi import FastAPI
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import HTTPException

from core.configure_logging import configure_logging
from core.metrics import setup_metrics
from core.routers.index import router as index_router
from core.routers.jwt_auth import router as jwt_router
from core.routers.query import router as query_router
from core.routers.rapid_release import router as rapid_release
from core.routers.insert import router as insert_router
from core.routers.spaces import router as spaces_router
from core.routers.search import router as search_router
from core.routers.synthscholar import router as synthscholar_router
from core.routers.submissions import router as submissions_router
from core.configuration import load_environment
from core.database import init_db_pool
from core.graph_database_connection_manager import initialize_metadata_graph

from fastapi.middleware.cors import CORSMiddleware

environment = load_environment()["ENV_STATE"]


# Browser origins allowed to call this service. Kept identical across the four
# BrainKB services, which each hold their own copy and had drifted apart.
# CORS_ALLOWED_ORIGINS (comma-separated) adds to these without a code change.
_DEFAULT_ORIGINS = [
    "https://brainkb.org",
    "https://www.brainkb.org",
    "https://beta.brainkb.org",
    "https://sandbox.brainkb.org",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]
origins = sorted({
    *_DEFAULT_ORIGINS,
    *(o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()),
})

if environment == "prods":
    app = FastAPI(docs_url=None, redoc_url=None)
else:
    app = FastAPI()
logger = logging.getLogger(__name__)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(CorrelationIdMiddleware)

# Prometheus metrics at /metrics (core/metrics.py)
setup_metrics(app)


app.include_router(index_router, prefix="/api")
app.include_router(jwt_router, prefix="/api")
app.include_router(query_router, prefix="/api")
app.include_router(insert_router,prefix="/api")
app.include_router(spaces_router, prefix="/api", tags=["Spaces"])
app.include_router(search_router, prefix="/api", tags=["Search"])
app.include_router(synthscholar_router, prefix="/api", tags=["SynthScholar ingest"])
app.include_router(submissions_router, prefix="/api", tags=["Submissions (staged ingestion)"])

# rapid-release
app.include_router(rapid_release, prefix="/api/rapid-release", tags=["Rapid release"])


@app.on_event("startup")
async def startup_event():
    configure_logging()
    logger.info("Starting FastAPI")
    
    # Wait for database to be ready with retries
    from core.database import get_db_pool
    import asyncio
    import asyncpg
    
    max_retries = 30
    retry_delay = 2  # seconds
    
    for attempt in range(max_retries):
        try:
            logger.info(f"Attempting to connect to database (attempt {attempt + 1}/{max_retries})...")
            # Initialize database connection pool
            await init_db_pool()
            logger.info("Database connection pool initialized")
            
            # Test connection by creating tables
            pool = await get_db_pool()
            try:
                conn = await asyncio.wait_for(pool.acquire(), timeout=5.0)
                try:
                    # Test connection with a simple query
                    await conn.fetchval("SELECT 1")
                    logger.info("Database connection test successful")
                    
                    # Create job tracking tables if they don't exist
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS jobs (
                            job_id TEXT PRIMARY KEY,
                            user_id TEXT NOT NULL,
                            status TEXT NOT NULL,
                            total_files INTEGER NOT NULL,
                            processed_files INTEGER NOT NULL,
                            success_count INTEGER NOT NULL,
                            fail_count INTEGER NOT NULL,
                            start_time DOUBLE PRECISION,
                            end_time DOUBLE PRECISION,
                            endpoint TEXT NOT NULL,
                            graph TEXT NOT NULL,
                            job_dir TEXT NOT NULL,
                            current_file TEXT,
                            current_stage TEXT,
                            status_message TEXT
                        )
                        """
                    )
                    # Add new columns if they don't exist (for existing databases)
                    # These columns are used for live status update and to track the job status for recovery purpose.
                    try:
                        await conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS current_file TEXT")
                        await conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS current_stage TEXT")
                        await conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS status_message TEXT")
                        await conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS unrecoverable BOOLEAN DEFAULT FALSE")
                        await conn.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS unrecoverable_reason TEXT")
                    except Exception:
                        pass  # Columns may already exist
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS job_results (
                            id SERIAL PRIMARY KEY,
                            job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                            file_name TEXT NOT NULL,
                            ext TEXT NOT NULL,
                            size_bytes BIGINT NOT NULL,
                            elapsed_s DOUBLE PRECISION NOT NULL,
                            http_status INTEGER NOT NULL,
                            success BOOLEAN NOT NULL,
                            bps DOUBLE PRECISION NOT NULL,
                            response_body TEXT
                        )
                        """
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS job_processing_log (
                            id SERIAL PRIMARY KEY,
                            job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                            file_name TEXT,
                            stage TEXT NOT NULL,
                            status_message TEXT,
                            timestamp DOUBLE PRECISION NOT NULL,
                            file_index INTEGER,
                            total_files INTEGER
                        )
                        """
                    )
                    # Create index for faster queries
                    try:
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_job_processing_log_job_id ON job_processing_log(job_id)")
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_job_processing_log_timestamp ON job_processing_log(timestamp)")
                    except Exception:
                        pass  # Indexes may already exist
                    logger.info("Job tracking tables initialized")

                    # Spaces: owner-controlled containers of named graphs with
                    # private/public visibility and team membership (see spaces.py).
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS spaces (
                            space_id TEXT PRIMARY KEY,
                            slug TEXT UNIQUE NOT NULL,
                            name TEXT NOT NULL,
                            description TEXT,
                            owner TEXT NOT NULL,
                            visibility TEXT NOT NULL DEFAULT 'private',
                            created_at DOUBLE PRECISION,
                            updated_at DOUBLE PRECISION
                        )
                        """
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS space_members (
                            id SERIAL PRIMARY KEY,
                            space_id TEXT NOT NULL REFERENCES spaces(space_id) ON DELETE CASCADE,
                            member TEXT NOT NULL,
                            role TEXT NOT NULL,
                            added_at DOUBLE PRECISION,
                            UNIQUE (space_id, member)
                        )
                        """
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS space_graphs (
                            id SERIAL PRIMARY KEY,
                            space_id TEXT NOT NULL REFERENCES spaces(space_id) ON DELETE CASCADE,
                            named_graph_iri TEXT NOT NULL UNIQUE,
                            added_at DOUBLE PRECISION
                        )
                        """
                    )
                    try:
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_space_members_space ON space_members(space_id)")
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_space_members_member ON space_members(member)")
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_space_graphs_space ON space_graphs(space_id)")
                    except Exception:
                        pass
                    # Space type: 'individual' (personal) or 'team' (created by
                    # Admin/SuperAdmin or a user granted create_team_space).
                    try:
                        await conn.execute("ALTER TABLE spaces ADD COLUMN IF NOT EXISTS space_type TEXT NOT NULL DEFAULT 'individual'")
                    except Exception:
                        pass
                    # Subspaces: a space may sit inside a parent space, to any depth.
                    # RESTRICT: a space with subspaces cannot be deleted (delete them
                    # first). The parent is fixed at creation, so the tree has no cycles.
                    await conn.execute(
                        "ALTER TABLE spaces ADD COLUMN IF NOT EXISTS parent_space_id TEXT "
                        "REFERENCES spaces(space_id) ON DELETE RESTRICT")
                    await conn.execute("CREATE INDEX IF NOT EXISTS idx_spaces_parent ON spaces(parent_space_id)")
                    # Effective membership: a member of a space has the same role in
                    # every subspace below it. One row per (space, member, holding
                    # ancestor); `direct` marks membership of the space itself. Every
                    # set-based access check (listing, hidden graphs, search) reads this.
                    await conn.execute(
                        """
                        CREATE OR REPLACE VIEW space_effective_members AS
                        WITH RECURSIVE tree(space_id, holder_id, depth) AS (
                            SELECT space_id, space_id, 0 FROM spaces
                            UNION ALL
                            SELECT t.space_id, s.parent_space_id, t.depth + 1
                            FROM tree t JOIN spaces s ON s.space_id = t.holder_id
                            WHERE s.parent_space_id IS NOT NULL AND t.depth < 64
                        )
                        SELECT t.space_id, m.member, m.role, t.holder_id, t.depth,
                               (t.depth = 0) AS direct,
                               CASE m.role WHEN 'owner' THEN 3 WHEN 'editor' THEN 2 ELSE 1 END AS rank
                        FROM tree t JOIN space_members m ON m.space_id = t.holder_id
                        """
                    )
                    logger.info("Spaces tables initialized")

                    # RBAC: capabilities granted directly to a user (delegated
                    # upgrades by Admin/SuperAdmin), on top of role-derived caps.
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS user_capability_grants (
                            id SERIAL PRIMARY KEY,
                            member TEXT NOT NULL,
                            capability TEXT NOT NULL,
                            granted_by TEXT,
                            created_at DOUBLE PRECISION,
                            UNIQUE (member, capability)
                        )
                        """
                    )
                    try:
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_capability_grants_member ON user_capability_grants(member)")
                    except Exception:
                        pass
                    # Role/group-level capability grants: attach a delegatable KG
                    # capability to a whole role/group (e.g. a custom "uk_collaborator"
                    # group), so every member of that role gains it — without a
                    # per-user grant.
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS role_capability_grants (
                            id SERIAL PRIMARY KEY,
                            role TEXT NOT NULL,
                            capability TEXT NOT NULL,
                            granted_by TEXT,
                            created_at DOUBLE PRECISION,
                            UNIQUE (role, capability)
                        )
                        """
                    )
                    try:
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_role_capability_grants_role ON role_capability_grants(role)")
                    except Exception:
                        pass
                    logger.info("RBAC capability-grants tables initialized")

                    # Fine-grained per-space access rules: restrict a space action
                    # (read/write/manage) to a global role, a space role, or specific
                    # members. Owner + global Admin/SuperAdmin always bypass.
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS space_access_rules (
                            id SERIAL PRIMARY KEY,
                            space_id TEXT NOT NULL REFERENCES spaces(space_id) ON DELETE CASCADE,
                            action TEXT NOT NULL,
                            subject_type TEXT NOT NULL,
                            subject_value TEXT NOT NULL,
                            created_by TEXT,
                            created_at DOUBLE PRECISION,
                            UNIQUE (space_id, action, subject_type, subject_value)
                        )
                        """
                    )
                    try:
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_space_access_rules_space ON space_access_rules(space_id, action)")
                    except Exception:
                        pass
                    logger.info("Space access-rules table initialized")

                    # Reserved named graphs (core/reserved_graphs.py): IRIs or prefixes
                    # only an Admin/SuperAdmin (or, if reserved for a space, that
                    # space's managers) may register or bind.
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS reserved_graphs (
                            id SERIAL PRIMARY KEY,
                            iri TEXT NOT NULL,
                            match_type TEXT NOT NULL CHECK (match_type IN ('exact', 'prefix')),
                            reason TEXT,
                            space_id TEXT REFERENCES spaces(space_id) ON DELETE SET NULL,
                            created_by TEXT,
                            created_at DOUBLE PRECISION,
                            UNIQUE (iri, match_type)
                        )
                        """
                    )
                    logger.info("Reserved-graphs table initialized")
                    # Space renames (spaces.rename_space): the slugs a space had before and
                    # the IRIs its graphs had before, so old links keep resolving, an old IRI
                    # stays governed by the space, and nobody else can claim them.
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS space_aliases (
                            old_slug TEXT PRIMARY KEY,
                            space_id TEXT NOT NULL REFERENCES spaces(space_id) ON DELETE CASCADE,
                            renamed_at DOUBLE PRECISION
                        )
                        """
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS graph_aliases (
                            old_iri TEXT PRIMARY KEY,
                            new_iri TEXT NOT NULL,
                            space_id TEXT NOT NULL REFERENCES spaces(space_id) ON DELETE CASCADE,
                            renamed_at DOUBLE PRECISION
                        )
                        """
                    )
                    logger.info("Space-rename alias tables initialized")

                    # Search locator index (hybrid search): Postgres full-text index that
                    # locates subjects/subgraphs (carrying graph + workspace/space), then the
                    # actual triples are fetched from Oxigraph. Access is filtered by space
                    # visibility/membership at query time.
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS graph_search_index (
                            id BIGSERIAL PRIMARY KEY,
                            named_graph_iri TEXT NOT NULL,
                            space_id TEXT,
                            subject TEXT NOT NULL,
                            text TEXT NOT NULL,
                            tsv tsvector,
                            updated_at DOUBLE PRECISION,
                            UNIQUE (named_graph_iri, subject)
                        )
                        """
                    )
                    try:
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_gsi_tsv ON graph_search_index USING GIN(tsv)")
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_gsi_graph ON graph_search_index(named_graph_iri)")
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_gsi_space ON graph_search_index(space_id)")
                    except Exception:
                        pass
                    logger.info("Search index table initialized")

                    # Async indexing task queue: search indexing runs in the
                    # background (not inline with ingest) so large graphs don't
                    # block jobs. Task status is durable here for observability
                    # and cross-restart recovery.
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS index_tasks (
                            task_id TEXT PRIMARY KEY,
                            kind TEXT NOT NULL,
                            target TEXT,
                            delta_graph TEXT,
                            status TEXT NOT NULL,
                            subjects_indexed INTEGER DEFAULT 0,
                            graphs_total INTEGER,
                            graphs_done INTEGER DEFAULT 0,
                            message TEXT,
                            created_at DOUBLE PRECISION,
                            started_at DOUBLE PRECISION,
                            ended_at DOUBLE PRECISION
                        )
                        """
                    )
                    try:
                        await conn.execute("CREATE INDEX IF NOT EXISTS idx_index_tasks_status ON index_tasks(status)")
                    except Exception:
                        pass
                    logger.info("Index task table initialized")

                    # Staged ingestion: submission records and their status history
                    from core.ingestion.store import SUBMISSIONS_DDL
                    await conn.execute(SUBMISSIONS_DDL)
                    logger.info("Submission tables initialized")
                    break  # Success, exit retry loop
                finally:
                    await pool.release(conn)
            except asyncio.TimeoutError:
                logger.warning(f"Database connection timeout (attempt {attempt + 1}/{max_retries}). Retrying in {retry_delay}s...")
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay)
                    continue
                else:
                    logger.error("Database connection timeout after all retries")
                    raise
            except asyncpg.exceptions.PostgresError as e:
                logger.warning(f"Database error (attempt {attempt + 1}/{max_retries}): {str(e)}. Retrying in {retry_delay}s...")
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay)
                    continue
                else:
                    logger.error(f"Database error after all retries: {str(e)}")
                    raise
        except Exception as e:
            if attempt < max_retries - 1:
                logger.warning(f"Startup error (attempt {attempt + 1}/{max_retries}): {str(e)}. Retrying in {retry_delay}s...")
                await asyncio.sleep(retry_delay)
                continue
            else:
                logger.error(f"Failed to initialize during startup after all retries: {str(e)}", exc_info=True)
                raise
    
    # Initialize metadata graph if it doesn't exist (non-blocking)
    logger.info("Initializing metadata graph...")
    try:
        metadata_init_success = initialize_metadata_graph()
        if metadata_init_success:
            logger.info("Metadata graph initialized successfully")
        else:
            logger.warning("Metadata graph initialization failed, but continuing...")
    except Exception as e:
        logger.warning(f"Failed to initialize metadata graph: {str(e)}. Continuing anyway...")
    
    # Recover stuck jobs (jobs that were running when server restarted or crashed)
    # Use shorter threshold on startup to catch jobs from recent crashes
    logger.info("Recovering stuck jobs from previous server session...")
    try:
        from core.routers.insert import recover_stuck_jobs
        # On startup, recover jobs that are older than 5 minutes (likely from crash)
        # This catches jobs that were running when server crashed/restarted
        recovered_count = await recover_stuck_jobs(max_age_hours=24.0, min_age_minutes=5.0)
        if recovered_count > 0:
            logger.warning(f"Recovered {recovered_count} stuck job(s) from previous server session (likely from crash/restart)")
        else:
            logger.debug("No stuck jobs found from previous server session")
    except Exception as e:
        logger.warning(f"Failed to recover stuck jobs: {str(e)}. Continuing anyway...")
    
    # Start the background search-indexing consumer and recover any pending tasks
    logger.info("Starting background search-indexing worker...")
    try:
        from core.indexing import start_worker
        await start_worker()
    except Exception as e:
        logger.warning(f"Failed to start indexing worker: {str(e)}. Continuing anyway...")

    # Staged ingestion: start the pipeline and resume submissions left running
    try:
        from core.ingestion.pipeline import start_worker as start_submissions_worker
        await start_submissions_worker()
    except Exception as e:
        logger.warning(f"Failed to start the submissions pipeline: {str(e)}. Continuing anyway...")

    logger.info("FastAPI startup completed successfully")


# log all HTTP exception when raised
@app.exception_handler(HTTPException)
async def http_exception_handler_logging(request, exc):
    logger.error(f"HTTP Exception raised: {exc.status_code} {exc.detail}")
    return await http_exception_handler(request, exc)
