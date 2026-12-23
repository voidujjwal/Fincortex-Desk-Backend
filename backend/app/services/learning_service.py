"""Self-learning: judge past calls against what the stock did, keep the lessons.

A completed analysis is scored once `learning_holding_days` trading days have
passed since its analysis date:

1. The stock's close on the analysis date (or the last close before it) is
   compared with the close that many trading days later. The call is read as
   a position: long for BUY/OVERWEIGHT, short for SELL/UNDERWEIGHT, flat for
   HOLD. The market's move over the same days is given for context.
2. Each deciding agent (bull, bear, research manager, trader, portfolio
   manager) reviews what it said against that result, with the TradingAgents
   Reflector prompt. One model call per agent.
3. The reviews are stored in agent_lessons, keyed by the analyst reports the
   call was made on. Later runs for the same user load those lessons into the
   agents' memories, and each agent recalls the two most similar before it
   speaks (see TradingAgentsService.run_analysis).

Lessons are kept per user: a run only ever sees lessons from that user's own
past calls.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

from app.config.settings import Settings
from app.database.repositories.lesson_repo import LessonRepository
from app.utils.helpers import utc_now

logger = logging.getLogger("tradingagents.learning")

# Direction of the position each rating implies.
DIRECTION = {
    "BUY": 1,
    "OVERWEIGHT": 1,
    "HOLD": 0,
    "UNDERWEIGHT": -1,
    "SELL": -1,
}

# Agent role -> the Reflector method that reviews it.
REFLECT_METHODS = {
    "bull": "reflect_bull_researcher",
    "bear": "reflect_bear_researcher",
    "research_manager": "reflect_invest_judge",
    "trader": "reflect_trader",
    "portfolio_manager": "reflect_portfolio_manager",
}

# Calendar days that comfortably hold N trading days, so runs that cannot be
# scored yet are not fetched at all.
def _calendar_days_for(trading_days: int) -> int:
    return math.ceil(trading_days * 7 / 5) + 1


def benchmark_for(ticker: str) -> Optional[str]:
    """The index the stock is compared with, or None when there is no fair one."""
    t = ticker.upper()
    if t.endswith(".NS") or t.endswith(".BO"):
        return "^NSEI"
    if "-" in t or t.startswith("^") or "=" in t:
        return None  # crypto, indices, currencies
    if "." in t and not t.endswith((".A", ".B")):
        return None  # other foreign listings
    return "SPY"


@dataclass
class Outcome:
    entry_date: str
    entry_close: float
    exit_date: str
    exit_close: float
    return_pct: float
    position_return_pct: float
    benchmark: Optional[str] = None
    benchmark_return_pct: Optional[float] = None


class NotReady(Exception):
    """Fewer trading days than the holding period have passed."""


class NoPriceData(Exception):
    """The ticker has no usable price history."""


def yfinance_closes(symbol: str, start: date, end: date) -> list[tuple[str, float]]:
    """Daily closes (adjusted) from start to end inclusive, oldest first."""
    import yfinance as yf

    frame = yf.Ticker(symbol).history(
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),
        auto_adjust=True,
    )
    if frame is None or frame.empty or "Close" not in frame:
        return []
    closes = []
    for ts, value in frame["Close"].items():
        if value is None or (isinstance(value, float) and math.isnan(value)):
            continue
        closes.append((ts.date().isoformat(), float(value)))
    return closes


def _move(closes: list[tuple[str, float]], analysis_date: str, holding_days: int) -> tuple[str, float, str, float]:
    """Entry and exit (date, close) for a holding period starting on analysis_date."""
    entry_idx = None
    for i, (d, _) in enumerate(closes):
        if d <= analysis_date:
            entry_idx = i
        else:
            break
    if entry_idx is None:
        raise NoPriceData(f"no close on or before {analysis_date}")
    exit_idx = entry_idx + holding_days
    if exit_idx >= len(closes):
        raise NotReady(f"{len(closes) - 1 - entry_idx} of {holding_days} trading days have passed")
    (d0, c0), (d1, c1) = closes[entry_idx], closes[exit_idx]
    return d0, c0, d1, c1


def score_call(
    ticker: str,
    decision: str,
    analysis_date: str,
    holding_days: int,
    fetch_closes: Callable[[str, date, date], list[tuple[str, float]]] = yfinance_closes,
    today: Optional[date] = None,
) -> Outcome:
    """What the stock did over the holding period, and what that meant for the call."""
    start = date.fromisoformat(analysis_date) - timedelta(days=10)
    end = min(
        today or utc_now().date(),
        date.fromisoformat(analysis_date) + timedelta(days=_calendar_days_for(holding_days) + 21),
    )
    closes = fetch_closes(ticker, start, end)
    if not closes:
        raise NoPriceData(f"no price history for {ticker}")
    d0, c0, d1, c1 = _move(closes, analysis_date, holding_days)
    ret = (c1 / c0 - 1) * 100
    direction = DIRECTION.get((decision or "").strip().upper(), 0)
    outcome = Outcome(
        entry_date=d0,
        entry_close=c0,
        exit_date=d1,
        exit_close=c1,
        return_pct=round(ret, 2),
        position_return_pct=round(ret * direction, 2),
    )

    bench = benchmark_for(ticker)
    if bench:
        try:
            bcloses = fetch_closes(bench, start, date.fromisoformat(d1))
            b0 = next(c for d, c in reversed(bcloses) if d <= d0)
            b1 = next(c for d, c in reversed(bcloses) if d <= d1)
            outcome.benchmark = bench
            outcome.benchmark_return_pct = round((b1 / b0 - 1) * 100, 2)
        except Exception:  # the comparison is context only
            logger.info("No benchmark move for %s (%s)", ticker, bench)
    return outcome


def describe_outcome(ticker: str, decision: str, analysis_date: str, holding_days: int, o: Outcome) -> str:
    """The 'returns' text the agents review their call against."""
    rating = (decision or "").strip().upper() or "UNKNOWN"
    direction = DIRECTION.get(rating, 0)
    lines = [
        f"Call: {rating} on {ticker}, analysis date {analysis_date}.",
        f"Over the next {holding_days} trading days ({o.entry_date} close {o.entry_close:.2f} "
        f"to {o.exit_date} close {o.exit_close:.2f}) the stock moved {o.return_pct:+.2f}%.",
    ]
    if o.benchmark_return_pct is not None:
        lines.append(
            f"The market ({o.benchmark}) moved {o.benchmark_return_pct:+.2f}% over the same days, "
            f"so the stock did {o.return_pct - o.benchmark_return_pct:+.2f} points versus the market."
        )
    if direction > 0:
        lines.append(f"The call was long, so the position returned {o.position_return_pct:+.2f}%.")
    elif direction < 0:
        lines.append(f"The call was short/underweight, so the position returned {o.position_return_pct:+.2f}%.")
    else:
        lines.append(
            "The call was HOLD (no change in position). Judge whether staying put was right given this move."
        )
    return "\n".join(lines)


def outcome_header(ticker: str, decision: str, analysis_date: str, holding_days: int, o: Outcome) -> str:
    """One line put in front of each stored lesson, so the agent sees the result first."""
    bench = (
        f", market {o.benchmark_return_pct:+.2f}%" if o.benchmark_return_pct is not None else ""
    )
    return (
        f"[Past call: {(decision or '').upper()} {ticker} on {analysis_date}. "
        f"Stock {o.return_pct:+.2f}% over {holding_days} trading days{bench}; "
        f"position {o.position_return_pct:+.2f}%.]"
    )


def state_from_row(row: dict) -> dict:
    """The parts of the graph state the Reflector reads, rebuilt from a stored run."""
    return {
        "market_report": row.get("market_report") or "",
        "sentiment_report": row.get("sentiment_report") or "",
        "news_report": row.get("news_report") or "",
        "fundamentals_report": row.get("fundamentals_report") or "",
        "investment_debate_state": {
            "bull_history": row.get("bull_debate") or "",
            "bear_history": row.get("bear_debate") or "",
            "judge_decision": row.get("judge_decision") or "",
        },
        "trader_investment_plan": row.get("trader_investment_plan") or "",
        "risk_debate_state": {"judge_decision": row.get("risk_manager_decision") or ""},
    }


def situation_text(row: dict) -> str:
    """The four analyst reports a call was made on, as the Reflector joins them."""
    return "\n\n".join(
        str(row.get(k) or "") for k in ("market_report", "sentiment_report", "news_report", "fundamentals_report")
    )


def _role_text(state: dict, role: str) -> str:
    return {
        "bull": state["investment_debate_state"]["bull_history"],
        "bear": state["investment_debate_state"]["bear_history"],
        "research_manager": state["investment_debate_state"]["judge_decision"],
        "trader": state["trader_investment_plan"],
        "portfolio_manager": state["risk_debate_state"]["judge_decision"],
    }[role]


class _Capture:
    """Stands in for an agent memory: keeps what the Reflector adds."""

    def __init__(self):
        self.items: list[tuple[str, str]] = []

    def add_situations(self, pairs):
        self.items.extend(pairs)


def reflect_on_run(llm: Any, row: dict, returns_text: str) -> dict[str, tuple[str, str]]:
    """Each agent's review of its own call: {role: (situation, review)}. Blocking."""
    from tradingagents.graph.reflection import Reflector

    reflector = Reflector(llm)
    state = state_from_row(row)
    lessons: dict[str, tuple[str, str]] = {}
    for role, method in REFLECT_METHODS.items():
        if not str(_role_text(state, role)).strip():
            continue  # this agent did not speak in the run
        sink = _Capture()
        getattr(reflector, method)(state, returns_text, sink)
        if sink.items:
            lessons[role] = sink.items[0]
    return lessons


class LearningService:
    """Scores finished calls and stores the agents' lessons."""

    def __init__(
        self,
        settings: Settings,
        lesson_repo: LessonRepository,
        make_llm: Callable[[dict], tuple[Any, str]],
        fetch_closes: Callable[[str, date, date], list[tuple[str, float]]] = yfinance_closes,
        hydrate: Optional[Callable[[dict], Any]] = None,
    ):
        self.settings = settings
        # async hydrate(row) -> row with older runs' text filled in.
        self.hydrate = hydrate
        self.repo = lesson_repo
        # make_llm(row) -> [(chat model, model name), ...] to write a run's
        # reviews, tried in order until one works.
        self.make_llm = make_llm
        self.fetch_closes = fetch_closes
        self._lock = asyncio.Lock()
        self._table_missing_logged = False

    def latest_due_date(self, today: Optional[date] = None) -> str:
        today = today or utc_now().date()
        return (today - timedelta(days=_calendar_days_for(self.settings.learning_holding_days))).isoformat()

    async def run_pass(self, limit: Optional[int] = None, dry_run: bool = False) -> dict:
        """Score the calls that are ready. Returns counts by result.

        dry_run computes the outcomes only: no model calls, nothing written.
        """
        counts = {"scored": 0, "not_ready": 0, "no_price": 0, "no_text": 0, "error": 0, "lessons": 0}
        details: list[dict] = []
        async with self._lock:
            try:
                rows = await self.repo.list_due(
                    self.latest_due_date(), limit or self.settings.learning_batch_size
                )
            except Exception as exc:
                text = str(exc)
                # 42703 undefined column, 42P01 undefined table.
                if any(k in text for k in ("outcome_", "agent_lessons", "42703", "42P01")):
                    if not self._table_missing_logged:
                        logger.warning(
                            "Self-learning is off until the agent_lessons migration is applied: %s", exc
                        )
                        self._table_missing_logged = True
                    counts["error"] = -1
                    return {**counts, "details": details}
                raise
            for row in rows:
                result = await self._score_one(row, dry_run)
                counts[result["status"]] += 1
                counts["lessons"] += result.get("lessons", 0)
                details.append(result)
        if rows:
            logger.info("Learning pass: %s", counts)
        return {**counts, "details": details}

    async def _score_one(self, row: dict, dry_run: bool) -> dict:
        hold = self.settings.learning_holding_days
        aid, ticker, decision = row["id"], row["ticker"], row.get("decision") or ""
        analysis_date = str(row["analysis_date"])[:10]
        base = {"analysis_id": aid, "ticker": ticker, "decision": decision, "analysis_date": analysis_date}
        try:
            outcome = await asyncio.to_thread(
                score_call, ticker, decision, analysis_date, hold, self.fetch_closes
            )
        except NotReady as exc:
            return {**base, "status": "not_ready", "note": str(exc)}
        except NoPriceData as exc:
            if not dry_run:
                await self._write(aid, {
                    "outcome_status": "no_price",
                    "outcome_error": str(exc)[:500],
                    "outcome_evaluated_at": utc_now().isoformat(),
                })
            return {**base, "status": "no_price", "note": str(exc)}
        except Exception as exc:
            return await self._attempt_failed(row, base, f"price lookup failed: {exc}", dry_run)

        summary = {
            **base,
            "return_pct": outcome.return_pct,
            "position_return_pct": outcome.position_return_pct,
            "benchmark_return_pct": outcome.benchmark_return_pct,
            "exit_date": outcome.exit_date,
        }
        if self.hydrate is not None:
            try:
                row = await self.hydrate(row)
            except Exception:
                logger.exception("[%s] Could not load the run's stored reports", aid)
        if not situation_text(row).strip():
            # Nothing to match later runs against, so a lesson could never be recalled.
            if not dry_run:
                await self._write(aid, {
                    "outcome_status": "no_text",
                    "outcome_return_pct": outcome.return_pct,
                    "outcome_position_return_pct": outcome.position_return_pct,
                    "outcome_benchmark_return_pct": outcome.benchmark_return_pct,
                    "outcome_exit_date": outcome.exit_date,
                    "outcome_evaluated_at": utc_now().isoformat(),
                    "outcome_error": "the run has no stored analyst reports",
                })
            return {**summary, "status": "no_text"}
        roles = [r for r in REFLECT_METHODS if str(_role_text(state_from_row(row), r)).strip()]
        if dry_run:
            return {**summary, "status": "scored", "lessons": 0, "roles": roles}

        returns_text = describe_outcome(ticker, decision, analysis_date, hold, outcome)
        header = outcome_header(ticker, decision, analysis_date, hold, outcome)
        try:
            options = self.make_llm(row)
        except Exception as exc:
            return await self._attempt_failed(row, summary, f"no review model: {exc}", dry_run)
        if isinstance(options, tuple):
            options = [options]
        reviews, model_name, failures = None, "", []
        for llm, name in options:
            try:
                reviews = await asyncio.to_thread(reflect_on_run, llm, row, returns_text)
                model_name = name
                break
            except Exception as exc:
                failures.append(f"{name}: {str(exc)[:160]}")
                logger.warning("[%s] Review with %s failed, trying the next model: %s", aid, name, exc)
        if reviews is None:
            return await self._attempt_failed(row, summary, "review failed: " + " | ".join(failures), dry_run)

        lesson_rows = [
            {
                "user_id": row["user_id"],
                "analysis_id": aid,
                "ticker": ticker,
                "role": role,
                "decision": decision,
                "situation": situation,
                "lesson": f"{header}\n{review}",
                "return_pct": outcome.return_pct,
                "position_return_pct": outcome.position_return_pct,
                "model": model_name,
            }
            for role, (situation, review) in reviews.items()
        ]
        try:
            await self.repo.save_lessons(lesson_rows)
            await self._write(aid, {
                "outcome_status": "scored",
                "outcome_return_pct": outcome.return_pct,
                "outcome_position_return_pct": outcome.position_return_pct,
                "outcome_benchmark_return_pct": outcome.benchmark_return_pct,
                "outcome_exit_date": outcome.exit_date,
                "outcome_evaluated_at": utc_now().isoformat(),
                "outcome_error": None,
            })
        except Exception as exc:
            return await self._attempt_failed(row, summary, f"saving lessons failed: {exc}", dry_run)
        logger.info(
            "[%s] Scored %s %s from %s: stock %+.2f%%, position %+.2f%%, %d lessons",
            aid, decision, ticker, analysis_date, outcome.return_pct,
            outcome.position_return_pct, len(lesson_rows),
        )
        return {**summary, "status": "scored", "lessons": len(lesson_rows)}

    async def _attempt_failed(self, row: dict, base: dict, message: str, dry_run: bool) -> dict:
        logger.warning("[%s] Could not score %s: %s", row["id"], row["ticker"], message)
        if dry_run:
            return {**base, "status": "error", "note": message}
        attempts = int(row.get("outcome_attempts") or 0) + 1
        update = {"outcome_attempts": attempts, "outcome_error": message[:500]}
        if attempts >= self.settings.learning_max_attempts:
            update.update({"outcome_status": "error", "outcome_evaluated_at": utc_now().isoformat()})
        await self._write(row["id"], update)
        return {**base, "status": "error", "note": message}

    async def _write(self, analysis_id: str, data: dict) -> None:
        try:
            await self.repo.record_outcome(analysis_id, data)
        except Exception:
            logger.exception("[%s] Could not record the outcome", analysis_id)

    async def run_scheduler(self) -> None:
        """Score ready calls now and then every learning_interval_hours."""
        if not self.settings.learning_enabled:
            logger.info("Self-learning is disabled (LEARNING_ENABLED=false)")
            return
        await asyncio.sleep(30)  # let startup finish first
        while True:
            try:
                await self.run_pass()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Learning pass failed")
            await asyncio.sleep(max(1, self.settings.learning_interval_hours) * 3600)
