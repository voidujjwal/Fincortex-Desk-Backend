"""FastAPI application entry point."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.config.settings import Settings, get_settings
from app.config.logging import setup_logging
from app.middleware.logging import RequestLoggingMiddleware
from app.health import readiness
from app.database import get_supabase_client
from app.queue import AsyncioJobQueue
from app.services.analysis_service import AnalysisService
from app.services.news_service import NewsService
from app.services.learning_service import LearningService
from app.websocket import ws_manager

# Import routes
from app.api.routes.analysis_routes import router as analysis_router
from app.api.routes.news_routes import router as news_router
from app.api.routes.public_routes import router as public_router
from app.websocket.routes import router as websocket_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: startup and shutdown."""
    # Load env vars so LLM clients can read API keys from os.environ
    load_dotenv()

    # Startup
    settings = get_settings()
    setup_logging(settings.log_level)

    logger = logging.getLogger("tradingagents")
    logger.info("Starting TradingAgents backend...")
    logger.info("Supabase URL: %s", settings.supabase_url[:30] + "...")

    # Initialize the job queue
    job_queue = AsyncioJobQueue()
    app.state.job_queue = job_queue

    # One news service, shared by the routes and the analysis service.
    app.state.news_service = NewsService(settings=settings)
    app.state.analysis_service = AnalysisService(
        settings=settings,
        queue=job_queue,
        news_service=app.state.news_service,
    )

    # Runs left pending/running by a previous process will never finish.
    await app.state.analysis_service.recover_interrupted_runs()

    app.state.news_scheduler_task = asyncio.create_task(
        app.state.news_service.run_scheduler()
    )

    # Self-learning: score finished calls after the holding period.
    analysis_service = app.state.analysis_service
    app.state.learning_service = LearningService(
        settings=settings,
        lesson_repo=analysis_service.lesson_repo,
        make_llm=lambda row: analysis_service.trading_service.review_llms(
            row.get("selected_models"), settings.learning_model
        ),
        hydrate=analysis_service.learning_inputs,
    )
    app.state.learning_scheduler_task = asyncio.create_task(
        app.state.learning_service.run_scheduler()
    )

    logger.info("TradingAgents backend started successfully")

    yield

    # Shutdown
    logger.info("Shutting down TradingAgents backend...")
    for name in ("news_scheduler_task", "learning_scheduler_task"):
        task = getattr(app.state, name, None)
        if task is not None:
            task.cancel()


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()

    app = FastAPI(
        title="TradingAgents API",
        description="Multi-Agent LLM Financial Trading Framework API",
        version="0.1.0",
        lifespan=lifespan,
    )

    # CORS. The frontend authenticates with a bearer token, not cookies, so
    # credentials are never needed cross-origin.
    if "*" in settings.cors_origins:
        logging.getLogger("tradingagents").warning(
            "CORS_ORIGINS is '*': any website can call this API from a browser"
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID"],
    )

    # Custom middleware
    app.add_middleware(RequestLoggingMiddleware)

    # Routes
    app.include_router(analysis_router, prefix="/api")
    app.include_router(news_router, prefix="/api")
    app.include_router(public_router, prefix="/api")
    app.include_router(websocket_router, prefix="/ws")

    @app.get("/health/live")
    async def liveness():
        """The process is up. Use for restarts; it checks nothing else."""
        return {"status": "ok", "version": "0.1.0"}

    @app.get("/health")
    async def health_check(request: Request):
        """Ready to serve: the database answers and runs can start.

        Returns 503 when Supabase is unreachable. Model providers are not
        called (that would cost money); the check reports which ones have
        an API key configured.
        """
        return await readiness(request.app, settings)

    return app


app = create_app()