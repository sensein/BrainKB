import logging
import asyncio
import os
from contextlib import asynccontextmanager

# logging
from asgi_correlation_id import CorrelationIdMiddleware
from fastapi import FastAPI
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.websockets import WebSocket as StarletteWebSocket

from core.configure_logging import configure_logging
from core.metrics import setup_metrics
from core.routers.index import router as index_router
from core.routers.jwt_auth import router as jwt_router
from core.database import init_db_pool, get_db_pool, debug_pool_status
from core.configuration import load_environment

# SynthScholar (PRISMA literature review). Imports are lazy-guarded so a
# missing `synthscholar` library doesn't crash the rest of ml_service —
# the router simply won't mount and the /api/synth-scholar/* surface returns 404.
# `except Exception`, not `except ImportError`: a transitive dependency conflict
# surfaces as AttributeError/RuntimeError, not ImportError. The structsense chain
# took every worker down that way (aiohttp.SocketTimeoutError missing under the
# aiohttp==3.8.6 pin), and this guard would have let the same thing through.
try:
    from core.synth_scholar.routes import router as synth_scholar_router
    from core.synth_scholar.database import init_db as init_synth_scholar_db, close_db as close_synth_scholar_db
    from core.synth_scholar.store import fix_stuck_reviews as fix_synth_scholar_stuck_reviews
    _SYNTH_SCHOLAR_AVAILABLE = True
except Exception as _exc:  # noqa: BLE001 - see comment above
    _SYNTH_SCHOLAR_AVAILABLE = False
    _SYNTH_SCHOLAR_IMPORT_ERROR = _exc

from fastapi.middleware.cors import CORSMiddleware

# Initialize logger - will be configured in lifespan
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    configure_logging()
    logger.info("Starting FastAPI application")
    
    print("=" * 80)
    print(f"[APP STARTUP] FastAPI application starting...")
    print(f"[APP STARTUP] Process ID: {os.getpid()}")
    print(f"[APP STARTUP] About to initialize database pool...")
    print("=" * 80)

    try:
        # Initialize database connection pool
        await init_db_pool()
        logger.info("Database connection pool initialized successfully")
    except Exception as e:
        logger.error(f"Failed to initialize database pool: {e}")
        raise

    # Initialise SynthScholar (PRISMA review) tables and recover any sessions
    # that were running when the server last shut down. Failures here are
    # logged but non-fatal so the rest of ml_service still boots.
    if _SYNTH_SCHOLAR_AVAILABLE:
        try:
            await init_synth_scholar_db()
            stuck = await fix_synth_scholar_stuck_reviews()
            if stuck:
                logger.warning("SynthScholar: marked %d stuck review(s) as FAILED on startup", stuck)
            logger.info("SynthScholar: database ready")
        except Exception as e:
            logger.error("SynthScholar startup failed (continuing without it): %s", e)
    else:
        logger.warning(
            "SynthScholar disabled — import failed: %s. Install `synthscholar` "
            "and `sqlalchemy[asyncio]` to enable.",
            _SYNTH_SCHOLAR_IMPORT_ERROR,
        )

    yield

    # Shutdown
    logger.info("Initiating FastAPI shutdown sequence")
    
    print("=" * 80)
    print(f"[APP SHUTDOWN] Process {os.getpid()}: Closing database connection pool...")
    print("=" * 80)

    try:
        # Debug: Check pool status before closing
        await debug_pool_status()

        pool = await get_db_pool()
        if pool:
            pool_size = pool.get_size()
            idle_size = pool.get_idle_size()
            print(f"[APP SHUTDOWN] Pool status before close: size={pool_size}, idle={idle_size}, in_use={pool_size - idle_size}")
            
            logger.info("Closing database connection pool...")
            try:
                # Try graceful close with timeout
                await asyncio.wait_for(pool.close(), timeout=10.0)
                logger.info("Database connection pool closed gracefully")
            except asyncio.TimeoutError:
                logger.warning("Database pool closure timed out after 10 seconds")
                logger.warning("Forcing termination of remaining connections...")
                await pool.terminate()
                logger.info("Database connection pool terminated")
            except Exception as e:
                logger.error(f"Error during pool closure: {e}")
                logger.info("Attempting forced termination...")
                await pool.terminate()
                logger.info("Database connection pool terminated")
        else:
            logger.warning("No database pool found during shutdown")
        
        print("=" * 80)
    except Exception as e:
        logger.error(f"Error during shutdown: {e}")

    # Dispose the SynthScholar SQLAlchemy engine.
    if _SYNTH_SCHOLAR_AVAILABLE:
        try:
            await close_synth_scholar_db()
            logger.info("SynthScholar: SQLAlchemy engine disposed")
        except Exception as e:
            logger.error("SynthScholar shutdown error: %s", e)

    logger.info("FastAPI shutdown complete")

app = FastAPI(
    lifespan=lifespan,
    title="BrainKB API",
    description="Multi-agent system and resource extraction API",
    version="1.0.0"
)

# Prometheus metrics at /metrics (core/metrics.py)
setup_metrics(app)

# Load environment to check if we're in development
env = load_environment()
env_state = env.get("ENV_STATE", "production").lower()

# CORS Configuration
# Browser origins allowed to call this service. Kept identical across the four
# BrainKB services, which each hold their own copy and had drifted apart.
# CORS_ALLOWED_ORIGINS (comma-separated) adds to these without a code change.
#
# Worth knowing when a fetch to this service reports "No Access-Control-Allow-Origin":
# check whether the service is actually up first. The ALB's own 502 page carries no
# CORS headers, so an ml_service that failed to boot presents in the browser as a
# CORS misconfiguration — which is exactly how the aiohttp 3.8.6 outage looked.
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

class _ErrorsInsideCORS:
    """Turn an uncaught exception into a JSON 500 *inside* CORSMiddleware.

    FastAPI's Exception handler runs in ServerErrorMiddleware, the outermost layer —
    outside CORS — so its 500 has no Access-Control-Allow-Origin and the browser
    reports "blocked by CORS policy" instead of the error. Raw ASGI (not
    BaseHTTPMiddleware) so SSE and other streamed responses pass through untouched;
    once a response has started it is left to fail as before."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False

        async def _send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)
        try:
            await self.app(scope, receive, _send)
        except Exception as exc:
            if started:
                raise
            logger.error("Unhandled exception: %s: %s [Path: %s, Method: %s]", type(exc).__name__, exc,
                         scope.get("path"), scope.get("method"), exc_info=True)
            from starlette.responses import JSONResponse as _JSON
            await _JSON({"detail": "Internal server error"}, status_code=500)(scope, receive, send)


# Added before CORS so it sits inside it (later add_middleware calls wrap earlier ones).
app.add_middleware(_ErrorsInsideCORS)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(CorrelationIdMiddleware)

# Include routers
app.include_router(index_router, prefix="/api")
app.include_router(jwt_router, prefix="/api", tags=["Security"])
if _SYNTH_SCHOLAR_AVAILABLE:
    app.include_router(synth_scholar_router, prefix="/api")

# Exception handlers
@app.exception_handler(HTTPException)
async def http_exception_handler_logging(request, exc):
    """Log all HTTP exceptions before handling them."""
    logger.error(
        f"HTTP Exception: {exc.status_code} - {exc.detail} "
        f"[Path: {request.url.path}, Method: {request.method}]"
    )
    return await http_exception_handler(request, exc)

@app.exception_handler(Exception)
async def general_exception_handler(request, exc):
    """Catch-all handler for unexpected exceptions."""
    logger.error(
        f"Unhandled exception: {type(exc).__name__}: {str(exc)} "
        f"[Path: {request.url.path}, Method: {request.method}]",
        exc_info=True
    )
    return await http_exception_handler(
        request,
        HTTPException(status_code=500, detail="Internal server error")
    )

# Health check endpoint
@app.get("/health", tags=["Health"])
async def health_check():
    """Simple health check endpoint."""
    try:
        pool = await get_db_pool()
        # Check if pool exists (not if it has connections, since we use lazy init with min_size=0)
        db_status = "healthy" if pool is not None else "unhealthy"
    except Exception:
        db_status = "unhealthy"

    return {
        "status": "healthy" if db_status == "healthy" else "degraded",
        "database": db_status,
        "environment": env_state
    }
