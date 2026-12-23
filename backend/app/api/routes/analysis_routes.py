"""REST API routes for the analysis platform."""

from typing import Optional

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import (
    AnalysisRequest,
    AnalysisResponse,
    AnalysisDetail,
    HistoryResponse,
    ModelsResponse,
    ProfileResponse,
    ProfileUpdate,
    SettingsResponse,
    SettingsUpdate,
    UsageResponse,
)
from app.services.analysis_service import AnalysisService
from app.auth import get_current_user, user_id_of
from app.auth.stream_tickets import issue_ticket, redeem_ticket, TICKET_TTL_SECONDS

router = APIRouter(tags=["analysis"])


def get_analysis_service(request: Request) -> AnalysisService:
    """Dependency injection for AnalysisService from app state.

    Falls back to creating a fresh instance if app state is not
    initialized (e.g., in test environments).
    """
    try:
        service = request.app.state.analysis_service
    except AttributeError:
        service = None
    if service is None:
        service = AnalysisService()
    return service


DEPTH_ROUNDS = {"shallow": 1, "medium": 2, "deep": 3}


@router.post("/analysis", response_model=AnalysisResponse)
@router.post("/analyze", response_model=AnalysisResponse)
async def start_analysis(
    request: AnalysisRequest,
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Start a new analysis job."""
    merged_models = dict(request.models or request.model_selection or {})
    if request.quick_think_llm:
        merged_models["quick_think_llm"] = request.quick_think_llm
    if request.deep_think_llm:
        merged_models["deep_think_llm"] = request.deep_think_llm

    rounds = DEPTH_ROUNDS[request.research_depth]
    return await service.start_analysis(
        user_id=user_id_of(user),
        email=user.get("email", ""),
        ticker=request.ticker,
        models=merged_models,
        selected_analysts=request.selected_analysts,
        research_depth=request.research_depth,
        max_debate_rounds=request.max_debate_rounds or rounds,
        max_risk_discuss_rounds=request.max_risk_discuss_rounds or rounds,
        analysis_date=request.analysis_date.isoformat() if request.analysis_date else None,
        market=request.market,
        investment_horizon=request.investment_horizon,
        notes=request.notes,
    )


@router.get("/analysis/{job_id}", response_model=AnalysisDetail)
async def get_analysis(
    job_id: str,
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Get the complete analysis report. Only its owner can read it."""
    if not await service.is_owner(job_id, user_id_of(user)):
        raise HTTPException(status_code=404, detail="Analysis not found")
    result = await service.get_analysis(job_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Analysis not found")
    return result


@router.post("/analysis/{job_id}/stream-ticket")
async def create_stream_ticket(
    job_id: str,
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Trade the bearer token for a one-time ticket to open the SSE stream."""
    user_id = user_id_of(user)
    if not await service.is_owner(job_id, user_id):
        raise HTTPException(status_code=404, detail="Analysis not found")
    return {"ticket": issue_ticket(job_id, user_id), "expires_in": TICKET_TTL_SECONDS}


@router.get("/analysis/{job_id}/stream")
async def stream_analysis(
    job_id: str,
    http_request: Request,
    ticket: Optional[str] = Query(default=None),
    service: AnalysisService = Depends(get_analysis_service),
):
    """Server-Sent Events: each agent's progress as it happens, then the result.

    Requires a ticket from POST /analysis/{job_id}/stream-ticket, because
    EventSource cannot send an Authorization header.
    """
    user_id = redeem_ticket(ticket, job_id)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Stream ticket is missing or expired")
    if not await service.is_owner(job_id, user_id):
        raise HTTPException(status_code=404, detail="Analysis not found")

    async def event_generator():
        async for payload in service.stream_updates(job_id, http_request.is_disconnected):
            yield f"data: {json.dumps(payload, default=str)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/history", response_model=HistoryResponse)
@router.get("/analyses", response_model=HistoryResponse)
async def get_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    limit: Optional[int] = Query(None, ge=1, le=100),
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Get paginated analysis history."""
    return await service.get_history(user_id_of(user), page, limit or page_size)


@router.get("/models")
async def get_models(
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Return available models."""
    return await service.get_models()



@router.get("/profile", response_model=ProfileResponse)
async def get_profile(
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Get user profile."""
    user_id = user_id_of(user)
    profile = await service.get_profile(user_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    return profile


@router.put("/profile", response_model=ProfileResponse)
async def update_profile(
    body: ProfileUpdate,
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Update user profile."""
    user_id = user_id_of(user)
    profile = await service.update_profile(user_id, body.model_dump(exclude_unset=True))
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    return profile


@router.get("/settings", response_model=SettingsResponse)
async def get_settings(
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Get user settings."""
    user_id = user_id_of(user)
    settings = await service.get_settings(user_id)
    if settings is None:
        raise HTTPException(status_code=404, detail="Settings not found")
    return settings


@router.put("/settings", response_model=SettingsResponse)
async def update_settings(
    body: SettingsUpdate,
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Update user settings."""
    user_id = user_id_of(user)
    settings = await service.update_settings(
        user_id, body.model_dump(exclude_unset=True)
    )
    if settings is None:
        raise HTTPException(status_code=404, detail="Settings not found")
    return settings


@router.get("/usage", response_model=UsageResponse)
async def get_usage(
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """Get today's usage."""
    user_id = user_id_of(user)
    return await service.get_usage(user_id)

@router.get("/learning")
async def get_learning(
    service: AnalysisService = Depends(get_analysis_service),
    user: dict = Depends(get_current_user),
):
    """How the agents' past calls turned out and how many lessons they keep."""
    user_id = user_id_of(user)
    try:
        return await service.get_learning_summary(user_id)
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Self-learning data is not available yet (has the agent_lessons migration been applied?)",
        )
