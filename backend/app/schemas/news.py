"""Pydantic schemas for the personalized news feed."""

import re
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.schemas.analysis import TICKER_PATTERN

MAX_INTERESTS = 100


class NewsItemSchema(BaseModel):
    """A single news article shaped for the frontend NewsFeed."""

    id: str
    ticker: str
    company: str = ""
    headline: str
    summary: str = ""
    source: str = "Unknown"
    url: str = ""
    time: str = ""
    sentiment: str = "Neutral"
    impact: str = "Medium"


class NewsResponse(BaseModel):
    """GET /api/news response."""

    items: List[NewsItemSchema] = []
    fetched_at: Optional[str] = None
    interests: List[str] = []


class InterestRequest(BaseModel):
    """Add an interest for the current user."""

    ticker: str = Field(..., min_length=1, max_length=15)
    market: Literal["US", "India", "Crypto", "Forex"] = "US"
    source: Literal["watchlist", "research"] = "watchlist"

    @field_validator("ticker", mode="before")
    @classmethod
    def _ticker(cls, v):
        v = str(v or "").strip().upper()
        if not re.fullmatch(TICKER_PATTERN, v):
            raise ValueError("Use a ticker like AAPL, BRK.B, INFY.NS, BTC-USD or ^GSPC")
        return v


class InterestSyncItem(InterestRequest):
    """One ticker in a bulk interest sync."""


class InterestSyncRequest(BaseModel):
    """Bulk sync of interests (first-load seed)."""

    tickers: List[InterestSyncItem] = Field(default_factory=list, max_length=MAX_INTERESTS)


class InterestResponse(BaseModel):
    """Response after adding/removing/syncing interests."""

    ok: bool = True
    ticker: Optional[str] = None
    count: Optional[int] = None
