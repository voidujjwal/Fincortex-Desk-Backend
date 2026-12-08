"""Repository for the usage table (runs per user per UTC day)."""

from datetime import datetime, timezone
from typing import Optional

from app.database.query import run_query
from app.database.repositories.base import BaseRepository


def utc_today() -> str:
    """Today's date in UTC. The daily limit resets at 00:00 UTC."""
    return datetime.now(timezone.utc).date().isoformat()


class UsageRepository(BaseRepository):
    """Daily run counts.

    Claiming and refunding a run go through the `claim_daily_run` and
    `refund_daily_run` database functions, which do the check and the write
    in one statement so parallel requests cannot both slip under the limit.
    """

    def __init__(self, client):
        super().__init__(client, "usage")

    async def get_today_usage(self, user_id: str) -> int:
        """Runs counted against today's limit for a user."""
        result = await run_query(
            self._table.select("analysis_count")
            .eq("user_id", user_id)
            .eq("date", utc_today())
        )
        if result.data:
            return int(result.data[0].get("analysis_count") or 0)
        return 0

    async def claim_run(self, user_id: str, limit: Optional[int]) -> Optional[int]:
        """Count one run for today if the user is under `limit`.

        Returns the new count, or None when the limit is already reached.
        `limit=None` means no limit (the run is still counted).
        """
        result = await run_query(
            self._client.rpc(
                "claim_daily_run",
                {"p_user_id": user_id, "p_date": utc_today(), "p_limit": limit},
            )
        )
        value = result.data
        if isinstance(value, list):
            value = value[0] if value else None
        if isinstance(value, dict):
            value = next(iter(value.values()), None)
        return int(value) if value is not None else None

    async def refund_run(self, user_id: str, day: str) -> None:
        """Give back one run on `day` (the UTC date it was claimed)."""
        await run_query(
            self._client.rpc("refund_daily_run", {"p_user_id": user_id, "p_date": day})
        )
