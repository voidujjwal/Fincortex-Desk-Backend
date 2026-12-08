"""Repository for the profiles table."""

from typing import Optional
from app.database.repositories.base import BaseRepository
from app.database.query import run_query


class ProfileRepository(BaseRepository):
    """Repository for profiles table."""

    def __init__(self, client):
        super().__init__(client, "profiles")

    async def get_by_user_id(self, user_id: str) -> Optional[dict]:
        """Fetch a profile by user id (profiles.id = auth.users.id)."""
        result = await run_query(self._table.select("*").eq("id", user_id))
        if result.data:
            return result.data[0]
        return None

    async def get_by_email(self, email: str) -> Optional[dict]:
        """Fetch a profile by email."""
        result = await run_query(self._table.select("*").eq("email", email))
        if result.data:
            return result.data[0]
        return None

    async def ensure_exists(self, user_id: str, email: str = "") -> dict:
        """Create a profile row if it doesn't exist. Returns the profile."""
        existing = await run_query(self._table.select("*").eq("id", user_id))
        if existing.data:
            return existing.data[0]
        data = {"id": user_id}
        if email:
            data["email"] = email
        result = await run_query(self._table.insert(data))
        if result.data:
            return result.data[0]
        raise RuntimeError(f"Failed to create profile for {user_id}")