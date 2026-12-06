"""Landing service — public, anonymized data for the marketing page.

Builds one payload from real platform activity:
- aggregate stats over completed analyses (no user identifiers),
- the most recent verdicts (ticker, call, confidence, risk, run time),
- one showcase run (agent models, short excerpts, bull/bear arguments,
  trader reasoning) taken from the latest fully populated analysis,
- live quotes and six-month close series per ticker from yfinance,
- recent cached headlines with keyword sentiment.

Results are cached in-process for CACHE_TTL_SECONDS so the public endpoint
never hammers Supabase or yfinance.
"""

import asyncio
import logging
import re
import time
from collections import Counter
from typing import Any, Optional

from app.config.settings import Settings, get_settings
from app.database import get_supabase_client
from app.utils.helpers import utc_now

logger = logging.getLogger("tradingagents.landing")

CACHE_TTL_SECONDS = 600
RECENT_LIMIT = 12
QUOTE_LIMIT = 8
NEWS_LIMIT = 6

LIGHT_COLUMNS = (
    "ticker,market,decision,confidence,risk_level,risk_score,"
    "execution_time,completed_at,selected_models"
)
RICH_COLUMNS = (
    "ticker,market,decision,confidence,risk_level,execution_time,completed_at,"
    "selected_models,trader,debate,agent_outputs"
)

BULLISH = {"BUY", "OVERWEIGHT", "STRONG BUY"}
BEARISH = {"SELL", "UNDERWEIGHT", "STRONG SELL"}

AGENT_LABELS = {
    "technical": "Technical analyst",
    "fundamental": "Fundamentals analyst",
    "news": "News analyst",
    "social": "Social analyst",
}


def _stance(decision: Optional[str]) -> str:
    d = (decision or "").upper().strip()
    if d in BULLISH:
        return "bullish"
    if d in BEARISH:
        return "bearish"
    return "neutral"


def _plain(text: str) -> str:
    """Strip markdown, tables and proposal boilerplate from agent text."""
    if not text:
        return ""
    text = re.sub(r"FINAL TRANSACTION PROPOSAL:\s*\**\w+\**", " ", text)
    text = re.sub(r"CONFIDENCE SCORE:\s*\**\d+%?\**", " ", text)
    lines = [ln for ln in text.splitlines() if not ln.strip().startswith("|")]
    text = " ".join(lines)
    text = re.sub(r"[#*_`>\\]+", " ", text)
    text = re.sub(r"-{3,}", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


_SPEAKER = re.compile(r"^\s*\**(bull|bear)\s+analyst\**\s*:\s*", re.I)


def _is_heading(line: str) -> bool:
    s = line.strip()
    if not s or s.startswith("|") or s.startswith("#"):
        return True
    bare = re.sub(r"[*_`]", "", s).strip()
    if re.fullmatch(r"\**[^*]+\**:?", s) and s.startswith("**") and s.rstrip(":").endswith("**"):
        return True  # a whole line in bold is a title
    if bare.endswith(":") or len(bare.split()) < 7:
        return True
    return False


def _excerpt(text: str, limit: int = 220) -> str:
    """The first substantive prose of an agent's text, cut at a word boundary.

    Drops headings, tables, proposal boilerplate and speaker labels so the
    excerpt reads like the agent's actual reasoning.
    """
    if not text:
        return ""
    text = re.sub(r"FINAL TRANSACTION PROPOSAL:\s*\**\w+\**", " ", text)
    text = re.sub(r"CONFIDENCE SCORE:\s*\**\d+%?\**", " ", text)
    text = re.sub(r"[0-9]️?⃣", " ", text)  # keycap digits
    kept = []
    for line in text.splitlines():
        line = _SPEAKER.sub("", line)
        if _is_heading(line):
            continue
        line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", line)
        kept.append(line)
        if sum(len(k) for k in kept) > limit * 2:
            break
    out = _plain(" ".join(kept))
    if len(out) <= limit:
        return out
    cut = out[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + "…"


def _models(selected: Any) -> list[str]:
    if not isinstance(selected, dict):
        return []
    return sorted({m for m in selected.values() if isinstance(m, str) and m})


def _short_model(model: str) -> str:
    return model.split("/")[-1] if model else ""


class LandingService:
    """Aggregates public landing-page data with a short in-process cache."""

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self.supabase = get_supabase_client(self.settings)
        self._cache: Optional[dict] = None
        self._cached_at: float = 0.0
        self._lock = asyncio.Lock()

    async def get_payload(self, refresh: bool = False) -> dict:
        async with self._lock:
            fresh = time.monotonic() - self._cached_at < CACHE_TTL_SECONDS
            if self._cache is not None and fresh and not refresh:
                return self._cache
            payload = await asyncio.to_thread(self._build)
            self._cache = payload
            self._cached_at = time.monotonic()
            return payload

    # ------------------------------------------------------------------ #

    def _build(self) -> dict:
        rows = (
            self.supabase.table("analyses")
            .select(LIGHT_COLUMNS)
            .eq("status", "completed")
            .order("completed_at", desc=True)
            .limit(500)
            .execute()
            .data
            or []
        )

        stats = self._stats(rows)
        recent = [self._recent_item(r) for r in rows[:RECENT_LIMIT]]
        showcase = self._showcase()

        tickers: list[str] = []
        if showcase:
            tickers.append(showcase["ticker"])
        for r in rows:
            t = (r.get("ticker") or "").upper()
            if t and t not in tickers:
                tickers.append(t)
            if len(tickers) >= QUOTE_LIMIT:
                break

        quotes, series_by_ticker = self._market(tickers)
        series = series_by_ticker.get(showcase["ticker"], []) if showcase else []
        news = self._news()

        return {
            "generated_at": utc_now().isoformat(),
            "stats": stats,
            "recent": recent,
            "showcase": showcase,
            "quotes": quotes,
            "series": series,
            "series_by_ticker": series_by_ticker,
            "news": news,
        }

    def _stats(self, rows: list[dict]) -> dict:
        stances = Counter(_stance(r.get("decision")) for r in rows)
        times = [float(r["execution_time"]) for r in rows if r.get("execution_time")]
        confs = [float(r["confidence"]) for r in rows if r.get("confidence") is not None]
        models: set[str] = set()
        for r in rows:
            models.update(_models(r.get("selected_models")))
        return {
            "completed": len(rows),
            "tickers": len({(r.get("ticker") or "").upper() for r in rows if r.get("ticker")}),
            "markets": len({(r.get("market") or "US").upper() for r in rows}),
            "avg_runtime_s": round(sum(times) / len(times)) if times else None,
            "fastest_runtime_s": round(min(times)) if times else None,
            "avg_confidence": round(sum(confs) / len(confs)) if confs else None,
            "models": len(models),
            "stances": {
                "bullish": stances.get("bullish", 0),
                "bearish": stances.get("bearish", 0),
                "neutral": stances.get("neutral", 0),
            },
            "last_completed_at": rows[0].get("completed_at") if rows else None,
        }

    @staticmethod
    def _recent_item(r: dict) -> dict:
        return {
            "ticker": (r.get("ticker") or "").upper(),
            "market": (r.get("market") or "US").upper(),
            "decision": (r.get("decision") or "").upper() or None,
            "stance": _stance(r.get("decision")),
            "confidence": r.get("confidence"),
            "risk_level": r.get("risk_level"),
            "runtime_s": round(float(r["execution_time"])) if r.get("execution_time") else None,
            "completed_at": r.get("completed_at"),
        }

    def _showcase(self) -> Optional[dict]:
        """The latest completed run with real agent reports and a debate.

        Values an agent did not state (conviction, key arguments, risk/reward,
        horizon) come through as None or [] and the page leaves them out.
        """
        rows = (
            self.supabase.table("analyses")
            .select(RICH_COLUMNS)
            .eq("status", "completed")
            .order("completed_at", desc=True)
            .limit(10)
            .execute()
            .data
            or []
        )
        for r in rows:
            debate = r.get("debate") or {}
            outputs = r.get("agent_outputs") or {}
            bull = debate.get("bull") or {}
            bear = debate.get("bear") or {}
            if not outputs or not (bull.get("content") and bear.get("content")):
                continue
            agents = []
            for key, label in AGENT_LABELS.items():
                out = outputs.get(key)
                if not isinstance(out, dict) or not out.get("content"):
                    continue
                agents.append({
                    "key": key,
                    "label": label,
                    "model": _short_model(out.get("model") or ""),
                    "excerpt": _excerpt(out.get("content", "")),
                })
            if not agents:
                continue
            trader = r.get("trader") or {}
            return {
                "ticker": (r.get("ticker") or "").upper(),
                "market": (r.get("market") or "US").upper(),
                "decision": (r.get("decision") or "").upper(),
                "stance": _stance(r.get("decision")),
                "confidence": r.get("confidence"),
                "risk_level": r.get("risk_level"),
                "runtime_s": round(float(r["execution_time"])) if r.get("execution_time") else None,
                "completed_at": r.get("completed_at"),
                "models": [_short_model(m) for m in _models(r.get("selected_models"))],
                "agents": agents,
                "bull": {
                    "confidence": bull.get("confidence"),
                    "arguments": (bull.get("arguments") or [])[:4],
                    "excerpt": _excerpt(bull.get("content") or "", 260),
                },
                "bear": {
                    "confidence": bear.get("confidence"),
                    "arguments": (bear.get("arguments") or [])[:4],
                    "excerpt": _excerpt(bear.get("content") or "", 260),
                },
                "winner": debate.get("winner"),
                "trader": {
                    "reasoning": _excerpt(trader.get("reasoning") or "", 320),
                    "risk_reward": trader.get("riskReward"),
                    "horizon": trader.get("timeHorizon"),
                },
            }
        return None

    # ------------------------------------------------------------------ #

    @staticmethod
    def _yf_symbol(ticker: str) -> str:
        return ticker

    def _market(self, tickers: list[str]) -> tuple[list[dict], dict[str, list[dict]]]:
        """One six-month daily history per ticker gives both its quote and its series."""
        if not tickers:
            return [], {}
        try:
            import yfinance as yf
        except ImportError:
            return [], {}
        quotes: list[dict] = []
        series: dict[str, list[dict]] = {}
        for t in tickers:
            try:
                hist = yf.Ticker(self._yf_symbol(t)).history(period="6mo", interval="1d")
                closes = hist["Close"].dropna()
                if len(closes) < 2:
                    continue
                last, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
                quotes.append({
                    "ticker": t,
                    "price": round(last, 2),
                    "change_pct": round((last - prev) / prev * 100, 2) if prev else 0.0,
                })
                series[t] = [
                    {"date": idx.strftime("%Y-%m-%d"), "close": round(float(c), 2)}
                    for idx, c in closes.items()
                ]
            except Exception as exc:  # noqa: BLE001 - one bad symbol must not fail the page
                logger.info("Market lookup failed for %s: %s", t, exc)
        return quotes, series

    def _news(self) -> list[dict]:
        try:
            rows = (
                self.supabase.table("news_cache")
                .select("ticker,news,fetched_at")
                .order("fetched_at", desc=True)
                .limit(10)
                .execute()
                .data
                or []
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("News cache read failed: %s", exc)
            return []
        items = []
        seen: set[str] = set()
        for r in rows:
            for n in (r.get("news") or [])[:2]:
                headline = n.get("headline")
                if not headline or headline in seen:
                    continue
                seen.add(headline)
                items.append({
                    "ticker": r.get("ticker"),
                    "headline": n.get("headline"),
                    "source": n.get("source"),
                    "url": n.get("url"),
                    "sentiment": n.get("sentiment") or "Neutral",
                    "published_at": n.get("published_at"),
                })
        items.sort(key=lambda n: n.get("published_at") or "", reverse=True)
        return items[:NEWS_LIMIT]
