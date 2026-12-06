"""Repository for the analysis_events table."""

from typing import Optional
from app.database.repositories.base import BaseRepository
from app.database.query import run_query


class AnalysisEventRepository(BaseRepository):
    """Repository for analysis_events table."""

    def __init__(self, client):
        super().__init__(client, "analysis_events")

    async def get_by_analysis_id(self, analysis_id: str) -> list:
        """Fetch all events for an analysis."""
        result = await run_query(self._table.select("*").eq("analysis_id", analysis_id).order("timestamp"))
        return result.data or []

    async def insert_batch(self, events: list) -> list:
        """Insert multiple analysis events."""
        result = await run_query(self._table.insert(events))
        return result.data or []