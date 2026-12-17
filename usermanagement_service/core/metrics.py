"""Prometheus metrics at /metrics, for BrainKB's monitoring (sensein/monitor-braibkb-services).

Requests per route (`handler`), method and status, and their duration, from prometheus-fastapi-instrumentator.
Under gunicorn with several workers, PROMETHEUS_MULTIPROC_DIR must name a directory of this service's own
(Dockerfile.unified sets one per service and empties it at start), so /metrics adds up all workers instead of
answering for whichever worker took the request.

/metrics has no login: keep it off the public internet. BrainKB's sandbox does (the load balancer answers 404
for /metrics; only the monitoring server reaches the service port). METRICS_ENABLED=false turns it off.
"""
import os

from prometheus_fastapi_instrumentator import Instrumentator


def setup_metrics(app):
    if os.getenv("METRICS_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
        return
    Instrumentator(excluded_handlers=["/metrics"]).instrument(app).expose(app, include_in_schema=False)
