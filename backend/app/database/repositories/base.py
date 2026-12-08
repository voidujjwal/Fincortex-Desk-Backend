"""Base repository class for Supabase table operations."""

from typing import Optional, List, Dict, Any
from supabase import Client
from app.database.query import run_query


class BaseRepository:
    """Base repository providing common Supabase operations."""

    def __init__(self, client: Client, table_name: str):
        self._client = client
        self._table = client.table(table_name)
        self._table_name = table_name

    async def get_by_id(self, record_id: str) -> Optional[dict]:
        """Fetch a single record by its id."""
        result = await run_query(self._table.select("*").eq("id", record_id))
        if result.data and len(result.data) > 0:
            return result.data[0]
        return None

    async def insert(self, data: dict) -> dict:
        """Insert a new record and return it."""
        result = await run_query(self._table.insert(data))
        if result.data:
            return result.data[0]
        raise RuntimeError(f"Insert failed for {self._table_name}")

    async def update(self, record_id: str, data: dict) -> Optional[dict]:
        """Update a record by id and return the updated record."""
        result = await run_query(self._table.update(data).eq("id", record_id))
        if result.data:
            return result.data[0]
        return None

    async def delete(self, record_id: str) -> bool:
        """Delete a record by id."""
        result = await run_query(self._table.delete().eq("id", record_id))
        return True

    async def list_all(self) -> List[dict]:
        """Fetch all records from the table."""
        result = await run_query(self._table.select("*"))
        return result.data or []

    async def list_by_column(
        self, column: str, value: Any, limit: int = 100
    ) -> List[dict]:
        """Fetch records filtered by a column value."""
        result = (
            await run_query(self._table.select("*").eq(column, value).limit(limit))
        )
        return result.data or []