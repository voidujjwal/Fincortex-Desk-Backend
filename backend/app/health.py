"""Readiness check for /health."""

import asyncio
import os

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.config.settings import Settings
from app.database import get_supabase_client
from app.database.query import run_query
from app.services.trading_agents_service import PROVIDER_KEY_ENV, PROVIDER_LABELS

DB_TIMEOUT_SECONDS = 3


async def readiness(app: FastAPI, settings: Settings) -> JSONResponse:
    checks: dict = {}
    healthy = True

    try:
        client = get_supabase_client(settings)
        await asyncio.wait_for(
            run_query(client.table("analyses").select("id").limit(1)),
            timeout=DB_TIMEOUT_SECONDS,
        )
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "unreachable"
        healthy = False

    checks["model_keys"] = {
        PROVIDER_LABELS.get(p, p): any(os.environ.get(e) for e in envs)
        for p, envs in PROVIDER_KEY_ENV.items()
        if envs
    }
    if not any(checks["model_keys"].values()):
        healthy = False

    service = getattr(app.state, "analysis_service", None)
    if service is not None:
        checks["runs_in_progress"] = sum(service._active_by_user.values())
        checks["max_concurrent_runs"] = settings.max_concurrent_runs

    body = {"status": "ok" if healthy else "degraded", "version": "0.1.0", "checks": checks}
    return JSONResponse(body, status_code=200 if healthy else 503)
