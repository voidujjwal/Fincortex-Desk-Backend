"""Repository for agent_lessons and the outcome columns on analyses."""

from typing import Optional

from app.database.query import run_query
from app.database.repositories.base import BaseRepository

# Columns the learning job needs to score a run and rebuild what each agent said.
DUE_COLUMNS = (
    "id, user_id, ticker, market, analysis_date, decision, selected_models, "
    "market_report, sentiment_report, news_report, fundamentals_report, "
    "bull_debate, bear_debate, judge_decision, trader_investment_plan, "
    "risk_manager_decision, outcome_attempts"
)


class LessonRepository(BaseRepository):
    """agent_lessons rows, plus the analyses outcome columns they come from."""

    def __init__(self, client):
        super().__init__(client, "agent_lessons")
        self._analyses = client.table("analyses")

    async def list_due(self, latest_analysis_date: str, limit: int) -> list[dict]:
        """Completed runs analysed on or before the given date that are not scored yet."""
        result = await run_query(
            self._analyses.select(DUE_COLUMNS)
            .eq("status", "completed")
            .is_("outcome_status", "null")
            .not_.is_("decision", "null")
            .lte("analysis_date", latest_analysis_date)
            .order("analysis_date")
            .limit(limit)
        )
        return result.data or []

    async def record_outcome(self, analysis_id: str, data: dict) -> None:
        await run_query(self._analyses.update(data).eq("id", analysis_id))

    async def save_lessons(self, rows: list[dict]) -> None:
        """Insert lessons, replacing any already stored for the same (analysis, role)."""
        if rows:
            await run_query(self._table.upsert(rows, on_conflict="analysis_id,role"))

    async def recent_for_user(self, user_id: str, limit: int) -> list[dict]:
        """A user's newest lessons, newest first."""
        result = await run_query(
            self._table.select("role, situation, lesson")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(limit)
        )
        return result.data or []

    async def count_for_user(self, user_id: str) -> int:
        result = await run_query(
            self._table.select("id", count="exact").eq("user_id", user_id).limit(1)
        )
        return result.count or 0

    async def scored_for_user(self, user_id: str, limit: int = 50) -> list[dict]:
        """A user's scored runs, newest first."""
        result = await run_query(
            self._analyses.select(
                "id, ticker, analysis_date, decision, outcome_return_pct, "
                "outcome_position_return_pct, outcome_benchmark_return_pct, "
                "outcome_exit_date"
            )
            .eq("user_id", user_id)
            .eq("outcome_status", "scored")
            .order("analysis_date", desc=True)
            .limit(limit)
        )
        return result.data or []


def lessons_by_role(rows: list[dict], per_role: Optional[int] = None) -> dict[str, list[tuple[str, str]]]:
    """Group lesson rows into {role: [(situation, lesson), ...]}, keeping row order."""
    grouped: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        role, situation, lesson = row.get("role"), row.get("situation"), row.get("lesson")
        if not (role and situation and lesson):
            continue
        bucket = grouped.setdefault(role, [])
        if per_role is None or len(bucket) < per_role:
            bucket.append((situation, lesson))
    return grouped
