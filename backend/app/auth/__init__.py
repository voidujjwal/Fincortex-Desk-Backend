import logging

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from app.utils.jwt import verify_supabase_token, extract_token
from app.config.settings import get_settings

logger = logging.getLogger("tradingagents.auth")

security = HTTPBearer(auto_error=False)


DEV_USER = {
    "id": "00000000-0000-0000-0000-000000000000",
    "email": "dev@tradeagents.app",
    "sub": "00000000-0000-0000-0000-000000000000",
    "plan": "pro",
}


def _reject(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict:
    """Verify the Supabase JWT and return its payload.

    A missing or invalid token is rejected with 401. Only when
    AUTH_DEV_BYPASS=true (local development) does it fall back to DEV_USER.
    """
    settings = get_settings()
    token = extract_token(credentials.credentials if credentials else None)

    if not token:
        if settings.auth_dev_bypass:
            logger.warning("AUTH_DEV_BYPASS is on: unauthenticated request served as dev user")
            return DEV_USER
        raise _reject("Sign in to continue")

    payload = verify_supabase_token(token, settings)
    if payload is None:
        if settings.auth_dev_bypass:
            logger.warning("AUTH_DEV_BYPASS is on: invalid token served as dev user")
            return DEV_USER
        raise _reject("Your session has expired. Sign in again.")

    return payload


def user_id_of(user: dict) -> str:
    """The Supabase user id from a verified token payload."""
    return str(user.get("id") or user.get("sub") or "")
