"""Public, unauthenticated routes for the marketing landing page."""

import logging

from fastapi import APIRouter, HTTPException, Request

from app.services.landing_service import LandingService

logger = logging.getLogger("tradingagents.api")

router = APIRouter(prefix="/public", tags=["public"])


def get_landing_service(request: Request) -> LandingService:
    service = getattr(request.app.state, "landing_service", None)
    if service is None:
        service = LandingService()
        request.app.state.landing_service = service
    return service


@router.get("/landing")
async def get_landing(request: Request):
    """Anonymized platform activity, live quotes and headlines.

    Contains no user identifiers, notes or full reports. Cached server-side.
    """
    try:
        return await get_landing_service(request).get_payload()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Landing payload failed")
        raise HTTPException(status_code=503, detail="Live data is unavailable right now") from exc
