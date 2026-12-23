"""Analysis service - orchestrates the full analysis workflow.

Handles daily limits, background execution, result persistence,
WebSocket progress streaming, and coordinates between the TradingAgents
wrapper, queue, and DB.
"""

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from typing import AsyncIterator, Optional

import httpx
from fastapi import HTTPException

from app.config.settings import Settings, get_settings
from app.database import get_supabase_client
from app.database.query import run_query
from app.database.repositories.analysis_repo import AnalysisRepository
from app.database.repositories.analysis_event_repo import AnalysisEventRepository
from app.database.repositories.agent_report_repo import AgentReportRepository
from app.models_catalog import (
    DEFAULT_DEEP_MODEL,
    DEFAULT_QUICK_MODEL,
    FREE_MODEL_IDS,
    MODEL_IDS,
    MODELS,
    available_models,
)
from app.database.repositories.lesson_repo import LessonRepository, lessons_by_role
from app.database.repositories.usage_repo import UsageRepository, utc_today
from app.queue import AsyncioJobQueue, Job
from app.services.trading_agents_service import TradingAgentsService
from app.services.news_service import NewsService
from app.services import report_parsing as parsing
from app.services.run_tracking import (
    AGENT_LABEL,
    REPORT_FIELD,
    agent_for_node,
    describe_failure,
)
from app.utils.helpers import generate_job_id, utc_now
from app.websocket import ws_manager

logger = logging.getLogger("tradingagents.services")


def _model_for(models_sel: dict, key: str) -> Optional[str]:
    """The model recorded for an agent, or the run's quick model, or None."""
    return models_sel.get(key) or models_sel.get("quick_think_llm") or None

# Models a run may use (app/models_catalog.py). Requests naming anything else are rejected.
MODEL_CATALOG = MODELS


EVENT_MESSAGE_LIMIT = 8000
EVENT_INSERT_ATTEMPTS = 3
STREAM_POLL_SECONDS = 1.5
NOTES_LIMIT = 1000


def user_context_text(investment_horizon: Optional[str], notes: Optional[str]) -> str:
    """What the agents are told about the person's situation."""
    parts = []
    if investment_horizon:
        parts.append(f"Investment horizon: {investment_horizon}.")
    if notes and notes.strip():
        parts.append("Notes: " + notes.strip()[:NOTES_LIMIT])
    return "\n".join(parts)


def _usage_columns(usage: Optional[dict], timings: Optional[dict]) -> dict:
    """Token, cost and timing columns for an analyses row."""
    usage = usage or {}
    cols: dict = {}
    if usage:
        cols.update({
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cost_usd": usage.get("cost_usd"),
            "token_usage": usage.get("per_agent") or {},
        })
    if timings:
        cols["agent_timings"] = timings
    return cols


def sse_payload(event: dict) -> dict:
    """A stored progress event in the shape the stream clients read."""
    status = event.get("status")
    agent = event.get("agent") or "system"
    message = event.get("message") or ""
    if status == "failed":
        return {"agent": agent, "type": "error", "error": message}
    if status == "completed":
        return {"agent": agent, "type": "complete", "content": message, "progress": 100}
    return {
        "agent": agent,
        "type": "progress",
        "status": status,
        "content": message,
        "progress": round(float(event.get("progress") or 0) * 100),
    }


class StepReporter:
    """Turns graph steps into progress events, as they happen.

    Called on the analysis worker thread; events are written on the event
    loop. Timestamps are taken here so stored order matches step order.
    """

    def __init__(self, service: "AnalysisService", job_id: str, loop: asyncio.AbstractEventLoop):
        self.service = service
        self.job_id = job_id
        self.loop = loop
        self.current_agent: Optional[str] = None
        self.started: set[str] = set()

    def _emit(self, agent: str, status: str, content: str, progress: float) -> None:
        asyncio.run_coroutine_threadsafe(
            self.service._emit_event(
                self.job_id, agent, status, content, progress, utc_now().isoformat()
            ),
            self.loop,
        )

    def __call__(self, node: str, update: dict) -> None:
        agent = agent_for_node(node)
        if agent is None:
            return
        self.current_agent = agent
        if agent not in self.started:
            self.started.add(agent)
            self._emit(agent, "running", f"{AGENT_LABEL.get(agent, agent)} is working", 0.3)

        text = _step_output(agent, update)
        if text:
            self._emit(agent, "completed", text, 1.0)


def _step_output(agent: str, update: dict) -> str:
    """The finished text an agent produced in this step, if any."""
    field = REPORT_FIELD.get(agent)
    if field:
        return str(update.get(field) or "")
    debate = update.get("investment_debate_state") or {}
    risk = update.get("risk_debate_state") or {}
    if agent in ("debate_bull", "debate_bear"):
        return str(debate.get("current_response") or "")
    if agent == "research_manager":
        return str(update.get("investment_plan") or "")
    if agent == "trader":
        return str(update.get("trader_investment_plan") or "")
    if agent == "risk_aggressive":
        return str(risk.get("current_aggressive_response") or "")
    if agent == "risk_neutral":
        return str(risk.get("current_neutral_response") or "")
    if agent == "risk_conservative":
        return str(risk.get("current_conservative_response") or "")
    if agent == "risk_manager":
        return str(update.get("final_trade_decision") or "")
    return ""


AGENT_NAMES = {
    "market_report": "technical",
    "sentiment_report": "sentiment",
    "news_report": "news",
    "fundamentals_report": "fundamental",
}


class AnalysisService:
    """Service that orchestrates analysis execution."""

    USER_EDITABLE_PROFILE_FIELDS = frozenset({"full_name", "avatar_url"})

    def __init__(
        self,
        settings: Optional[Settings] = None,
        queue: Optional[AsyncioJobQueue] = None,
        news_service: Optional[NewsService] = None,
    ):
        self.settings = settings or get_settings()
        self.supabase = get_supabase_client(self.settings)
        self.analysis_repo = AnalysisRepository(self.supabase)
        self.event_repo = AnalysisEventRepository(self.supabase)
        self.agent_report_repo = AgentReportRepository(self.supabase)
        self.lesson_repo = LessonRepository(self.supabase)
        self.usage_repo = UsageRepository(self.supabase)
        self.trading_service = TradingAgentsService()
        self.news_service = news_service or NewsService(self.settings)
        self.queue = queue or AsyncioJobQueue()
        # Admission: runs per user in this process, and how many graphs may
        # run at once (each one holds a worker thread and model quota).
        self._admit_lock = asyncio.Lock()
        self._active_by_user: dict[str, int] = {}
        self._run_slots = asyncio.Semaphore(max(1, self.settings.max_concurrent_runs))

    async def start_analysis(
        self,
        user_id: str,
        ticker: str,
        models: dict[str, str],
        email: str = "",
        selected_analysts: Optional[list[str]] = None,
        research_depth: str = "shallow",
        max_debate_rounds: int = 1,
        max_risk_discuss_rounds: int = 1,
        analysis_date: Optional[str] = None,
        market: str = "US",
        investment_horizon: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> dict:
        """Start a new analysis job.

        Admits the run (one active run per user), counts it against today's
        limit in a single atomic step, creates the row and queues the job.
        Returns immediately with the job id.
        """
        logger.info("Starting analysis request user=%s ticker=%s models=%s", user_id, ticker, models)

        unknown = sorted({str(m) for m in models.values() if m and str(m) not in MODEL_IDS})
        if unknown:
            raise HTTPException(status_code=400, detail="Unknown model: " + ", ".join(unknown))

        missing = self.trading_service.missing_api_keys(models)
        if missing:
            raise HTTPException(
                status_code=400,
                detail="These models need an API key the server does not have: "
                + ", ".join(missing)
                + ". Pick other models or add the key to the backend .env.",
            )

        plan = await self._get_user_plan(user_id)
        if plan.lower() == "free" and (
            research_depth != "shallow" or max(max_debate_rounds, max_risk_discuss_rounds) > 1
        ):
            raise HTTPException(status_code=403, detail="Medium and deep research are part of the Pro plan.")
        if plan.lower() == "free":
            locked = sorted({str(m) for m in models.values() if m and str(m) not in FREE_MODEL_IDS})
            if locked:
                raise HTTPException(
                    status_code=403,
                    detail="The Free plan includes "
                    + " and ".join(sorted(FREE_MODEL_IDS))
                    + ". These models are part of the Pro plan: "
                    + ", ".join(locked)
                    + ".",
                )
        await self._ensure_profile_exists(user_id, email)

        async with self._admit_lock:
            active = self._active_by_user.get(user_id, 0)
            if active >= self.settings.max_active_runs_per_user:
                raise HTTPException(
                    status_code=409,
                    detail="You already have an analysis running. Wait for it to finish before starting another.",
                )
            self._active_by_user[user_id] = active + 1

        job_id = generate_job_id()
        usage_day = utc_today()
        try:
            limit = self.settings.free_daily_limit if plan.lower() == "free" else None
            try:
                count = await self.usage_repo.claim_run(user_id, limit)
            except Exception:
                logger.exception("Usage claim failed for user %s", user_id)
                raise HTTPException(
                    status_code=503,
                    detail="Your daily usage could not be checked right now. Try again in a moment.",
                )
            if count is None:
                raise HTTPException(
                    status_code=429,
                    detail=f"Daily limit of {self.settings.free_daily_limit} analyses reached for Free plan",
                )

            now = utc_now().isoformat()
            if not analysis_date:
                analysis_date = utc_now().strftime("%Y-%m-%d")
            try:
                await self.analysis_repo.insert({
                    "id": job_id,
                    "user_id": user_id,
                    "ticker": ticker,
                    "company_name": ticker,
                    "market": market,
                    "investment_horizon": investment_horizon,
                    "notes": notes,
                    "analysis_date": analysis_date,
                    "status": "pending",
                    "selected_models": models,
                    "usage_date": usage_day,
                    "created_at": now,
                    "updated_at": now,
                })
            except Exception:
                logger.exception("Could not create analysis row for user %s", user_id)
                await self._refund(user_id, usage_day)
                raise HTTPException(status_code=503, detail="The analysis could not be started. Try again in a moment.")
        except BaseException:
            await self._release(user_id)
            raise

        # Register the researched stock as a news interest (best-effort)
        await self.news_service.add_interest(user_id, ticker, market, source="research")

        job = Job(
            job_id=job_id,
            task=lambda: self._execute_analysis(
                job_id=job_id,
                user_id=user_id,
                usage_day=usage_day,
                ticker=ticker,
                models=models,
                selected_analysts=selected_analysts,
                max_debate_rounds=max_debate_rounds,
                max_risk_discuss_rounds=max_risk_discuss_rounds,
                analysis_date=analysis_date,
                user_context=user_context_text(investment_horizon, notes),
            ),
        )
        await self.queue.enqueue(job)
        logger.info("Job %s enqueued for background execution", job_id)

        return {"job_id": job_id, "status": "pending"}

    async def _release(self, user_id: str) -> None:
        async with self._admit_lock:
            left = self._active_by_user.get(user_id, 0) - 1
            if left > 0:
                self._active_by_user[user_id] = left
            else:
                self._active_by_user.pop(user_id, None)

    async def _refund(self, user_id: str, usage_day: Optional[str]) -> bool:
        """Give back a counted run. Returns True when the refund went through."""
        if not usage_day:
            return False
        try:
            await self.usage_repo.refund_run(user_id, usage_day)
            return True
        except Exception:
            logger.exception("Usage refund failed for user %s on %s", user_id, usage_day)
            return False

    async def recover_interrupted_runs(self) -> int:
        """Fail runs left pending or running by a previous server process.

        The job queue lives in memory, so after a restart nothing will ever
        finish them. Their counted run is given back.
        """
        try:
            result = await run_query(
                self.analysis_repo._table.select("id,user_id,usage_date,usage_refunded")
                .in_("status", ["pending", "running"])
            )
        except Exception:
            logger.exception("Could not look up interrupted runs")
            return 0
        rows = result.data or []
        for row in rows:
            refunded = bool(row.get("usage_refunded"))
            if not refunded and row.get("usage_date"):
                refunded = await self._refund(str(row["user_id"]), str(row["usage_date"]))
            await self._safe_update(row["id"], {
                "status": "failed",
                "error_code": "interrupted",
                "error_message": "The server restarted while this run was in progress.",
                "usage_refunded": refunded,
                "completed_at": utc_now().isoformat(),
            })
        if rows:
            logger.warning("Marked %d interrupted run(s) as failed", len(rows))
        return len(rows)

    async def is_owner(self, job_id: str, user_id: str) -> bool:
        """True when the analysis exists and belongs to this user."""
        if not user_id:
            return False
        try:
            owner = await self.analysis_repo.get_owner(job_id)
        except Exception:
            return False
        return owner is not None and str(owner) == user_id

    async def get_analysis(self, job_id: str) -> Optional[dict]:
        """Get the complete analysis report mapped for frontend compatibility."""
        result = await self.analysis_repo.get_by_job_id(job_id)
        if not result:
            return None
        if "id" in result:
            result["job_id"] = result.get("id")

        await self._merge_agent_reports(result)
        return self._format_analysis_detail(result)

    async def get_events(self, job_id: str) -> list:
        """Get streaming events for an analysis."""
        try:
            return await self.event_repo.get_by_analysis_id(job_id)
        except Exception:
            return []

    def _format_analysis_detail(self, result: dict) -> dict:
        """Map backend database records into structured frontend fields."""
        models_sel = result.get("selected_models") or result.get("model_selection") or {}
        status = result.get("status", "pending")

        # Format agent outputs
        m_rep = result.get("market_report")
        f_rep = result.get("fundamentals_report")
        n_rep = result.get("news_report")
        s_rep = result.get("sentiment_report")

        agent_outputs = {
            "technical": {
                "status": "completed" if m_rep else (status if status in ["running", "pending"] else "idle"),
                "model": _model_for(models_sel, "technical"),
                "content": m_rep or ("Waiting for technical analysis report..." if status == "running" else ""),
                "progress": 100 if m_rep else (30 if status == "running" else 0),
            },
            "fundamental": {
                "status": "completed" if f_rep else (status if status in ["running", "pending"] else "idle"),
                "model": _model_for(models_sel, "fundamental"),
                "content": f_rep or ("Waiting for fundamental analysis report..." if status == "running" else ""),
                "progress": 100 if f_rep else (30 if status == "running" else 0),
            },
            "news": {
                "status": "completed" if n_rep else (status if status in ["running", "pending"] else "idle"),
                "model": _model_for(models_sel, "news"),
                "content": n_rep or ("Waiting for news analysis report..." if status == "running" else ""),
                "progress": 100 if n_rep else (30 if status == "running" else 0),
            },
            "social": {
                "status": "completed" if s_rep else (status if status in ["running", "pending"] else "idle"),
                "model": _model_for(models_sel, "social"),
                "content": s_rep or ("Waiting for social sentiment analysis report..." if status == "running" else ""),
                "progress": 100 if s_rep else (30 if status == "running" else 0),
            },
        }

        # If analysis is not completed yet, return clean empty structures without dummy decision
        if status != "completed":
            result.update({
                "agent_outputs": agent_outputs,
                "debate": {},
                "trader": {},
                "risk_manager": {},
                "verdict": {},
                "decision": None,
                "confidence": None,
                "risk_score": None,
                "risk_level": None,
                "models_used": list(dict.fromkeys(v for v in models_sel.values() if v)) if models_sel else [],
                "model_selection": models_sel,
            })
            return result

        # Format decision and verdict when COMPLETED.
        # Every value below comes from what the agents actually wrote. When an
        # agent did not state something it stays None and the UI shows it as
        # not reported; nothing is filled in with a stand-in number.
        trader_plan = result.get("trader_investment_plan") or ""
        trader_text = (
            str(trader_plan.get("reasoning", trader_plan)) if isinstance(trader_plan, dict) else str(trader_plan)
        )
        final_text = str(result.get("final_trade_decision") or "")
        risk_state = result.get("risk_debate_state") or {}
        risk_judge = str(risk_state.get("judge_decision", "") if isinstance(risk_state, dict) else "")

        # The portfolio manager's rating is the final call. The graph already
        # extracts it into `decision`; fall back to the labelled lines.
        rating = (
            parsing.normalize_rating(result.get("decision"))
            or parsing.rating_from_report(risk_judge)
            or parsing.rating_from_report(final_text)
            or parsing.rating_from_report(trader_text)
        )
        decision = parsing.action_for(rating)
        if decision is None:
            # No stated rating: treat as not determinable rather than guess.
            result.update({
                "agent_outputs": agent_outputs,
                "debate": {},
                "trader": {},
                "risk_manager": {},
                "verdict": {},
                "decision": None,
                "rating": None,
                "confidence": None,
                "risk_score": None,
                "risk_level": None,
                "models_used": list(dict.fromkeys(v for v in models_sel.values() if v)) if models_sel else [],
                "model_selection": models_sel,
            })
            return result

        trader_confidence = None
        if isinstance(trader_plan, dict) and isinstance(trader_plan.get("confidence"), (int, float)):
            trader_confidence = float(trader_plan["confidence"])
        if trader_confidence is None:
            trader_confidence = parsing.trader_confidence(trader_text)
        confidence = int(round(trader_confidence)) if trader_confidence is not None else None

        risk_score = parsing.risk_score(risk_judge)
        risk_level_str = parsing.risk_level(risk_judge)

        debate_state = result.get("investment_debate_state") or {}
        if not isinstance(debate_state, dict):
            debate_state = {}
        bull_history = debate_state.get("bull_history") or ""
        bear_history = debate_state.get("bear_history") or ""
        judge_decision = str(debate_state.get("judge_decision") or "")

        def _debate_text(history) -> str:
            if not history:
                return ""
            if isinstance(history, list):
                return " ".join(str(h) for h in history[-3:])
            # Send the full debate text; the frontend parses it into turns.
            return str(history)

        bull_content = _debate_text(bull_history)
        bear_content = _debate_text(bear_history)
        has_debate = bool(bull_content or bear_content or judge_decision)
        bull_conviction = parsing.conviction(bull_content)
        bear_conviction = parsing.conviction(bear_content)

        has_risk = bool(result.get("risk_debate_state"))
        has_trader = bool(trader_plan)

        trader_full = result.get("trader_full_report") or {}
        trader_full_plan = str(trader_full.get("trader_investment_plan") or "") if isinstance(trader_full, dict) else ""
        trader_full_judgment = str(
            trader_full.get("investment_plan") or trader_full.get("judge_decision") or ""
        ) if isinstance(trader_full, dict) else ""

        trader_output = {
            "decision": parsing.action_for(parsing.rating_from_report(trader_text)) or decision,
            "confidence": confidence,
            "reasoning": trader_text or None,
            "riskReward": parsing.risk_reward(trader_text),
            "timeHorizon": parsing.time_horizon(trader_text),
            "plan": trader_full_plan,
            "judgment": trader_full_judgment,
            "report": trader_full_judgment + ("\n\n" if trader_full_judgment and trader_full_plan else "") + trader_full_plan,
        }

        risk_output = {
            "riskScore": risk_score,
            "riskLevel": risk_level_str,
            "portfolioRecommendation": risk_judge[:500] if risk_judge else None,
            "positionSizeSuggestion": None,
            "warnings": [],
            "judgment": risk_judge,
        }

        debate_output = {
            "bull": {
                "status": "completed",
                "model": models_sel.get("debate_bull"),
                "content": bull_content,
                "arguments": parsing.key_arguments(bull_content),
                "confidence": bull_conviction,
            },
            "bear": {
                "status": "completed",
                "model": models_sel.get("debate_bear"),
                "content": bear_content,
                "arguments": parsing.key_arguments(bear_content),
                "confidence": bear_conviction,
            },
            "winner": parsing.debate_winner(judge_decision),
            "summary": judge_decision[:500] if judge_decision else None,
            "judgeDecision": judge_decision,
        }

        stored_verdict = result.get("verdict") or {}
        stored_summary = stored_verdict.get("summary") if isinstance(stored_verdict, dict) else ""
        summary_bits = [rating.capitalize()]
        if confidence is not None:
            summary_bits.append(f"{confidence}% confidence")
        if risk_level_str:
            summary_bits.append(f"{risk_level_str} risk")
        verdict_summary = str(stored_summary or "") or result.get("summary") or ", ".join(summary_bits)
        verdict_judgment = "\n\n".join(
            part for part in (trader_full_judgment, risk_judge) if part
        ) or str(result.get("summary") or "")
        verdict_output = {
            "decision": decision,
            "rating": rating,
            "confidence": confidence,
            "riskLevel": risk_level_str,
            "summary": verdict_summary,
            "bullScore": bull_conviction,
            "bearScore": bear_conviction,
            "judgment": verdict_judgment,
        }

        result.update({
            "agent_outputs": agent_outputs,
            "debate": debate_output if has_debate else {},
            "trader": trader_output if has_trader else {},
            "risk_manager": risk_output if has_risk else {},
            "verdict": verdict_output,
            "decision": decision,
            "rating": rating,
            "confidence": confidence,
            "risk_score": risk_score,
            "risk_level": risk_level_str,
            "models_used": list(dict.fromkeys(v for v in models_sel.values() if v)) if models_sel else [],
            "model_selection": models_sel,
        })
        return result

    async def get_history(
        self, user_id: str, page: int = 1, page_size: int = 20
    ) -> dict:
        """Get paginated analysis history."""
        items = await self.analysis_repo.list_by_user(
            user_id, page, page_size
        )
        formatted_items = []
        for item in items:
            if "id" in item:
                item["job_id"] = item.get("id")
            await self._merge_agent_reports(item)
            formatted_items.append(self._format_analysis_detail(item))
        total = await self.analysis_repo.count_by_user(user_id)
        return {
            "items": formatted_items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size),
        }

    async def get_models(self) -> dict:
        """Models this server can run, which ones the Free plan includes, and the defaults."""
        formatted_models = available_models()
        agent_keys = [
            "quick_think", "deep_think",
            "fundamental", "technical", "news", "social", "sentiment",
            "debate_bull", "debate_bear", "trader", "risk_manager"
        ]
        res: dict = {"models": formatted_models}
        for k in agent_keys:
            res[k] = formatted_models
        res["free_models"] = sorted(FREE_MODEL_IDS)
        res["defaults"] = {"quick_think_llm": DEFAULT_QUICK_MODEL, "deep_think_llm": DEFAULT_DEEP_MODEL}
        return res

    async def get_profile(self, user_id: str) -> Optional[dict]:
        """Get user profile."""
        from app.database.repositories.profile_repo import ProfileRepository

        repo = ProfileRepository(self.supabase)
        return await repo.get_by_user_id(user_id)

    async def update_profile(self, user_id: str, data: dict) -> Optional[dict]:
        """Update user profile."""
        from app.database.repositories.profile_repo import ProfileRepository

        # Only user-editable fields; plan and identity columns are server-owned.
        data = {k: v for k, v in data.items() if k in self.USER_EDITABLE_PROFILE_FIELDS}
        repo = ProfileRepository(self.supabase)
        existing = await repo.get_by_user_id(user_id)
        if existing:
            if not data:
                return existing
            return await repo.update(existing["id"], data)
        return None

    async def get_settings(self, user_id: str) -> Optional[dict]:
        """Get user settings."""
        from app.database.repositories.settings_repo import SettingsRepository

        repo = SettingsRepository(self.supabase)
        return await repo.get_by_user_id(user_id)

    async def update_settings(self, user_id: str, data: dict) -> Optional[dict]:
        """Update user settings."""
        from app.database.repositories.settings_repo import SettingsRepository

        repo = SettingsRepository(self.supabase)
        return await repo.upsert(user_id, data)

    async def get_usage(self, user_id: str) -> dict:
        """Get today's usage for a user."""
        used = await self.usage_repo.get_today_usage(user_id)
        plan = await self._get_user_plan(user_id)
        if plan.lower() != "free":
            # Pro has no daily limit; runs are still counted.
            return {"used_today": used, "remaining": None, "daily_limit": None}
        limit = self.settings.free_daily_limit
        return {
            "used_today": used,
            "remaining": max(0, limit - used),
            "daily_limit": limit,
        }

    async def _get_user_plan(self, user_id: str) -> str:
        """Get the user's plan from the profiles table."""
        try:
            profile = await self.get_profile(user_id)
            if profile:
                return profile.get("plan", "Free")
        except Exception as exc:
            logger.warning("Profile lookup failed (schema mismatch?): %s", exc)
        return "Free"

    async def _ensure_profile_exists(self, user_id: str, email: str = "") -> None:
        """Ensure a profile row exists for this user (FK requirement)."""
        try:
            from app.database.repositories.profile_repo import ProfileRepository
            repo = ProfileRepository(self.supabase)
            profile = await repo.ensure_exists(user_id, email=email)
            logger.info("Profile ready for user %s: %s", user_id, profile.get("id"))
        except Exception as exc:
            logger.warning("Failed to ensure profile for %s: %s", user_id, exc)

    async def _safe_update(self, job_id: str, data: dict) -> None:
        """Update a record, catching schema/DB errors gracefully."""
        try:
            await self.analysis_repo.update(job_id, data)
        except Exception as exc:
            logger.error("DB update for %s failed: %s", job_id, exc)

    async def _execute_analysis(
        self,
        job_id: str,
        user_id: str,
        usage_day: str,
        ticker: str,
        models: dict[str, str],
        selected_analysts: Optional[list[str]],
        max_debate_rounds: int,
        max_risk_discuss_rounds: int,
        analysis_date: Optional[str] = None,
        user_context: str = "",
    ) -> None:
        """Execute the analysis in the background."""
        t_start = time.monotonic()
        reporter = StepReporter(self, job_id, asyncio.get_running_loop())
        try:
            if self._run_slots.locked():
                await self._emit_event(job_id, "system", "queued", "Waiting for a free slot on the server", 0.0)
            async with self._run_slots:
                await self.analysis_repo.update(job_id, {"status": "running"})
                await self._emit_event(job_id, "system", "running", f"Starting analysis for {ticker}", 0.0)
                lessons = await self._recall_lessons(job_id, user_id)

                result = await self.trading_service.run_analysis(
                    job_id=job_id,
                    ticker=ticker,
                    models=models,
                    selected_analysts=selected_analysts,
                    max_debate_rounds=max_debate_rounds,
                    max_risk_discuss_rounds=max_risk_discuss_rounds,
                    analysis_date=analysis_date,
                    user_context=user_context,
                    on_step=reporter,
                    timeout=self.settings.analysis_timeout_seconds,
                    lessons=lessons,
                )

            final_state = result["final_state"]
            decision = result.get("decision")

            # Record the model each role actually ran on before the stored
            # views (which name each agent's model) are built.
            await self.analysis_repo.update(
                job_id, {"selected_models": result.get("models_used") or models}
            )

            await self._persist_agent_reports(job_id, final_state)
            await self._persist_report_columns(job_id, final_state)

            usage = result.get("token_usage") or {}
            await self.analysis_repo.update(job_id, {
                "status": "completed",
                "decision": decision,
                "summary": str(final_state.get("final_trade_decision") or decision or "")[:1000],
                "execution_time": round(result.get("execution_time_seconds", 0), 2),
                **_usage_columns(usage, result.get("agent_timings")),
                "completed_at": utc_now().isoformat(),
            })
            await self._emit_event(job_id, "system", "completed", "Analysis complete", 1.0)
            logger.info("[%s] Analysis marked as completed", job_id)

        except asyncio.CancelledError:
            await self._fail(job_id, user_id, usage_day, "interrupted",
                             "The server stopped while this run was in progress.", reporter)
            raise
        except Exception as exc:
            code, message = describe_failure(exc, self.settings.analysis_timeout_seconds)
            logger.error("[%s] FAILED (%s): %s", job_id, code, exc, exc_info=True)
            await self._fail(job_id, user_id, usage_day, code, message, reporter)
        finally:
            await self._release(user_id)
            logger.info("[%s] Background execution finished in %.2fs total", job_id, time.monotonic() - t_start)

    async def _recall_lessons(self, job_id: str, user_id: str) -> dict:
        """This user's past lessons, grouped by agent, for the run to recall from.

        A missing table or a database error never stops the run: it just runs
        without lessons.
        """
        repo = getattr(self, "lesson_repo", None)
        if repo is None or not self.settings.learning_enabled:
            return {}
        try:
            rows = await repo.recent_for_user(user_id, self.settings.learning_recall_limit)
        except Exception as exc:
            logger.warning("[%s] Could not load past lessons: %s", job_id, exc)
            return {}
        lessons = lessons_by_role(rows)
        calls = len({situation for pairs in lessons.values() for situation, _ in pairs})
        if calls:
            await self._emit_event(
                job_id, "system", "running",
                f"Recalling lessons from {calls} past call{'s' if calls != 1 else ''}", 0.0,
            )
        logger.info("[%s] Loaded %d lessons from %d past calls", job_id, len(rows), calls)
        return lessons

    async def learning_inputs(self, row: dict) -> dict:
        """A stored run with every agent's text filled in, for the learning job.

        Older runs keep some text only in agent_reports; this merges it the
        same way the report page does and copies it back to the flat columns.
        """
        merged = await self._merge_agent_reports(dict(row))
        debate = merged.get("investment_debate_state") or {}
        risk = merged.get("risk_debate_state") or {}
        for column, value in (
            ("bull_debate", debate.get("bull_history")),
            ("bear_debate", debate.get("bear_history")),
            ("judge_decision", debate.get("judge_decision")),
            ("risk_manager_decision", risk.get("judge_decision")),
        ):
            if not merged.get(column) and value:
                merged[column] = value
        return merged

    async def get_learning_summary(self, user_id: str) -> dict:
        """How the agents have done on this user's scored calls, and how much they have learned."""
        repo = self.lesson_repo
        scored = await repo.scored_for_user(user_id)
        lessons = await repo.count_for_user(user_id)
        directional = [r for r in scored if r.get("outcome_position_return_pct") is not None
                       and (r.get("decision") or "").upper() != "HOLD"]
        wins = [r for r in directional if float(r["outcome_position_return_pct"]) > 0]
        avg = (
            round(sum(float(r["outcome_position_return_pct"]) for r in directional) / len(directional), 2)
            if directional else None
        )
        return {
            "enabled": self.settings.learning_enabled,
            "holding_days": self.settings.learning_holding_days,
            "scored_calls": len(scored),
            "lessons": lessons,
            "hit_rate": round(len(wins) / len(directional), 3) if directional else None,
            "avg_position_return_pct": avg,
            "recent": scored[:10],
        }

    async def _fail(
        self,
        job_id: str,
        user_id: str,
        usage_day: str,
        code: str,
        message: str,
        reporter: "StepReporter",
    ) -> None:
        """Mark a run failed with a safe reason and give the run back."""
        usage, timings = self.trading_service.take_usage(job_id)
        refunded = await self._refund(user_id, usage_day)
        await self._safe_update(job_id, {
            "status": "failed",
            "error_code": code,
            "error_message": message,
            "failed_stage": (usage or {}).get("last_agent") or reporter.current_agent,
            "usage_refunded": refunded,
            **_usage_columns(usage, timings),
            "completed_at": utc_now().isoformat(),
        })
        await self._emit_event(job_id, "system", "failed", message, 0.0)

    async def _emit_event(
        self,
        job_id: str,
        agent: str,
        status: str,
        content: str = "",
        progress: float = 0.0,
        timestamp: Optional[str] = None,
    ) -> None:
        """Record a progress event and push it to any open WebSocket."""
        row = {
            "analysis_id": job_id,
            "agent": agent,
            "status": status,
            "message": content[:EVENT_MESSAGE_LIMIT],
            "progress": progress,
            "timestamp": timestamp or utc_now().isoformat(),
        }
        for attempt in range(EVENT_INSERT_ATTEMPTS):
            try:
                await self.event_repo.insert(row)
                break
            except (OSError, httpx.TransportError) as exc:
                # Transient socket errors (EAGAIN, resets) when several
                # threads share the client: try again shortly.
                if attempt + 1 == EVENT_INSERT_ATTEMPTS:
                    logger.error("[%s] Failed to insert event: %s", job_id, exc)
                else:
                    await asyncio.sleep(0.2 * (attempt + 1))
            except Exception as exc:
                logger.error("[%s] Failed to insert event: %s", job_id, exc)
                break
        try:
            await ws_manager.send_to_job(job_id, sse_payload(row))
        except Exception:
            logger.debug("[%s] WebSocket push failed", job_id)

    async def stream_updates(self, job_id: str, is_disconnected) -> AsyncIterator[dict]:
        """Progress events for one run, then its final result.

        Polls the stored events so a client that connects late, or
        reconnects, still sees everything. Ends when the run finishes, the
        client goes away, or the run's time limit has long passed.
        """
        yield {"agent": "system", "type": "start"}
        seen: set = set()
        deadline = time.monotonic() + self.settings.analysis_timeout_seconds + 300
        last_beat = time.monotonic()
        while time.monotonic() < deadline:
            if await is_disconnected():
                return
            for ev in await self.get_events(job_id):
                key = ev.get("id") or (ev.get("timestamp"), ev.get("agent"), ev.get("status"))
                if key in seen:
                    continue
                seen.add(key)
                yield sse_payload(ev)

            analysis = await self.get_analysis(job_id)
            if analysis and analysis.get("status") in ("completed", "failed"):
                if analysis.get("status") == "failed" and not any(
                    isinstance(k, str) and False for k in seen
                ):
                    pass
                yield {"agent": "system", "type": "complete", "data": analysis}
                return

            if time.monotonic() - last_beat >= 15:
                last_beat = time.monotonic()
                yield {"agent": "system", "type": "heartbeat"}
            await asyncio.sleep(STREAM_POLL_SECONDS)

    async def _persist_agent_reports(self, job_id: str, final_state: dict) -> None:
        """Persist agent reports and structured debate/risk/trader results.

        Analyst reports are stored as markdown rows; the debate/risk states are
        stored as JSON rows so the API can reconstruct the full analysis.
        """
        reports = []
        timestamp = utc_now().isoformat()

        for field, agent_name in AGENT_NAMES.items():
            content = final_state.get(field, "")
            if content:
                reports.append({
                    "analysis_id": job_id,
                    "agent_name": agent_name,
                    "markdown_report": str(content),
                    "created_at": timestamp,
                })

        debate_state = final_state.get("investment_debate_state") or {}
        risk_state = final_state.get("risk_debate_state") or {}
        if debate_state:
            reports.append({
                "analysis_id": job_id,
                "agent_name": "bull",
                "markdown_report": json.dumps({
                    "history": debate_state.get("bull_history", ""),
                    "current_response": debate_state.get("current_response", ""),
                }),
                "created_at": timestamp,
            })
            reports.append({
                "analysis_id": job_id,
                "agent_name": "bear",
                "markdown_report": json.dumps({
                    "history": debate_state.get("bear_history", ""),
                    "current_response": debate_state.get("current_response", ""),
                }),
                "created_at": timestamp,
            })
            reports.append({
                "analysis_id": job_id,
                "agent_name": "trader",
                "markdown_report": json.dumps({
                    "trader_investment_plan": final_state.get("trader_investment_plan", ""),
                    "investment_plan": final_state.get("investment_plan", ""),
                    "judge_decision": debate_state.get("judge_decision", ""),
                }),
                "created_at": timestamp,
            })
        if risk_state:
            reports.append({
                "analysis_id": job_id,
                "agent_name": "risk",
                "markdown_report": json.dumps(risk_state),
                "created_at": timestamp,
            })

        if reports:
            try:
                await self.agent_report_repo.insert_batch(reports)
            except Exception as exc:
                logger.error("[%s] Failed to persist agent reports: %s", job_id, exc)

    async def _persist_report_columns(self, job_id: str, final_state: dict) -> None:
        """Store each report and debate side in its own analyses column.

        New jobs are fully self-contained on the analyses row (report columns,
        bull/bear debate columns, trader and risk manager decision columns,
        numeric risk score/confidence, plus the JSONB frontend views). Older
        jobs without these columns keep working via the agent_reports fallback.
        """
        try:
            debate_state = final_state.get("investment_debate_state") or {}
            risk_state = final_state.get("risk_debate_state") or {}

            updates: dict = {}
            for field in ("market_report", "sentiment_report", "news_report", "fundamentals_report"):
                content = final_state.get(field, "")
                if content:
                    updates[field] = str(content)

            if debate_state:
                for key, column in (
                    ("bull_history", "bull_debate"),
                    ("bear_history", "bear_debate"),
                    ("judge_decision", "judge_decision"),
                ):
                    if debate_state.get(key):
                        updates[column] = str(debate_state.get(key))
            if final_state.get("trader_investment_plan"):
                updates["trader_investment_plan"] = str(final_state["trader_investment_plan"])
            if final_state.get("investment_plan"):
                updates["investment_plan"] = str(final_state["investment_plan"])
            if risk_state and risk_state.get("judge_decision"):
                updates["risk_manager_decision"] = str(risk_state.get("judge_decision"))

            if updates:
                await self.analysis_repo.update(job_id, updates)
            logger.info("[%s] Report columns updated: %s", job_id, sorted(updates.keys()))
        except Exception as exc:
            logger.error("[%s] Failed to persist report columns: %s", job_id, exc)

        try:
            row = await self.analysis_repo.get_by_job_id(job_id)
            if not row:
                return
            fmt = dict(row)
            for field in ("market_report", "sentiment_report", "news_report", "fundamentals_report"):
                content = final_state.get(field) or fmt.get(field) or ""
                if content:
                    fmt[field] = str(content)
            fmt["investment_debate_state"] = debate_state or fmt.get("investment_debate_state") or {}
            fmt["risk_debate_state"] = risk_state or fmt.get("risk_debate_state") or {}
            fmt["trader_investment_plan"] = final_state.get("trader_investment_plan") or fmt.get("trader_investment_plan") or ""
            fmt["investment_plan"] = final_state.get("investment_plan") or fmt.get("investment_plan") or ""
            fmt["status"] = "completed"
            # The analyses row's decision is written after this method runs, so
            # derive it from the graph state to avoid the empty early-return.
            fmt["decision"] = fmt.get("decision") or str(final_state.get("final_trade_decision") or "")

            formatted = self._format_analysis_detail(fmt)
            risk_level = formatted.get("risk_level")
            if risk_level:
                risk_level = str(risk_level).lower()
            await self.analysis_repo.update(job_id, {
                "agent_outputs": formatted.get("agent_outputs") or {},
                "debate": formatted.get("debate") or {},
                "trader": formatted.get("trader") or {},
                "risk_manager": formatted.get("risk_manager") or {},
                "verdict": formatted.get("verdict") or {},
                "risk_score": formatted.get("risk_score"),
                "risk_level": risk_level,
                "confidence": formatted.get("confidence"),
            })
        except Exception as exc:
            logger.error("[%s] Failed to persist analysis view columns: %s", job_id, exc)

    async def _merge_agent_reports(self, result: dict) -> dict:
        """Merge persisted agent report rows into the analyses record.

        New-style jobs store each report/debate side/risk decision in their own
        analyses columns (job-id keyed) — those take priority. Older jobs fall
        back to the agent_reports table so nothing breaks for historical runs.
        """
        # Column-based values (new-style jobs) always win over the fallback.
        if result.get("bull_debate"):
            (result.setdefault("investment_debate_state", {}))["bull_history"] = result["bull_debate"]
        if result.get("bear_debate"):
            (result.setdefault("investment_debate_state", {}))["bear_history"] = result["bear_debate"]
        if result.get("judge_decision"):
            (result.setdefault("investment_debate_state", {}))["judge_decision"] = result["judge_decision"]
        if result.get("trader_investment_plan"):
            result["trader_investment_plan"] = result["trader_investment_plan"]
        if result.get("investment_plan"):
            result["investment_plan"] = result["investment_plan"]
        if result.get("risk_manager_decision"):
            result["risk_debate_state"] = result.get("risk_debate_state") or {}
            result["risk_debate_state"]["judge_decision"] = result["risk_manager_decision"]

        try:
            rows = await self.agent_report_repo.get_by_analysis_id(
                result.get("id") or result.get("job_id") or ""
            )
        except Exception as exc:
            logger.warning(
                "[%s] Failed to load agent reports: %s",
                result.get("id"),
                exc,
            )
            return result

        field_map = {
            "technical": "market_report",
            "sentiment": "sentiment_report",
            "news": "news_report",
            "fundamental": "fundamentals_report",
            "social": "sentiment_report",
        }
        debate_state = result.get("investment_debate_state") or {}
        for row in rows:
            name = row.get("agent_name")
            content = row.get("markdown_report")
            if not content:
                continue
            if name in field_map:
                if not result.get(field_map[name]):
                    result[field_map[name]] = content
            elif name in ("bull", "bear"):
                try:
                    payload = json.loads(content)
                except (ValueError, TypeError):
                    payload = {}
                history = payload.get("history") or content
                if name == "bull":
                    if not debate_state.get("bull_history"):
                        debate_state["bull_history"] = history
                else:
                    if not debate_state.get("bear_history"):
                        debate_state["bear_history"] = history
            elif name == "trader":
                try:
                    payload = json.loads(content)
                except (ValueError, TypeError):
                    payload = {}
                result["trader_full_report"] = payload
                if payload.get("trader_investment_plan") and not result.get("trader_investment_plan"):
                    result["trader_investment_plan"] = payload["trader_investment_plan"]
                if payload.get("investment_plan") and not result.get("investment_plan"):
                    result["investment_plan"] = payload["investment_plan"]
                if payload.get("judge_decision") and not debate_state.get("judge_decision"):
                    debate_state["judge_decision"] = payload["judge_decision"]
            elif name == "risk":
                try:
                    payload = json.loads(content)
                except (ValueError, TypeError):
                    payload = {}
                result["risk_full_report"] = payload
                if not result.get("risk_debate_state"):
                    result["risk_debate_state"] = payload
        if debate_state:
            result["investment_debate_state"] = debate_state
        return result
