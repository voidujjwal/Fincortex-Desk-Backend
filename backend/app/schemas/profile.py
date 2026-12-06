from typing import Optional

from pydantic import BaseModel, Field


class ProfileResponse(BaseModel):
    id: Optional[str] = None
    user_id: str
    email: Optional[str] = None
    plan: str = "Free"
    full_name: Optional[str] = None
    avatar_url: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class ProfileUpdate(BaseModel):
    """Fields a user may change on their own profile.

    `plan` is deliberately absent: it is billing state and must only be
    changed server-side, never by the user.
    """

    full_name: Optional[str] = None
    avatar_url: Optional[str] = None