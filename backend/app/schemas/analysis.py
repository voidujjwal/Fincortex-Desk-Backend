import re
from datetime import date, datetime, timezone
from typing import Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator


TICKER_PATTERN = r"^[A-Z0-9^][A-Z0-9.\-=^]{0,14}$"
MODEL_KEYS = {
    "quick_think", "deep_think", "quick_think_llm", "deep_think_llm",
    "technical", "fundamental", "fundamentals", "news", "social", "sentiment",
    "debate_bull", "debate_bear", "trader", "risk_manager",
}

Market = Literal["US", "India", "Crypto", "Forex"]
Horizon = Literal["Intraday", "Swing", "Long Term"]
Depth = Literal["shallow", "medium", "deep"]
Analyst = Literal["market", "social", "news", "fundamentals"]


class AnalysisRequest(BaseModel):
    ticker: str = Field(..., min_length=1, max_length=15, description="Ticker as Yahoo Finance writes it, e.g. AAPL, BRK.B, INFY.NS, BTC-USD, ^GSPC")
    market: Market = Field(default="US")
    investment_horizon: Optional[Horizon] = Field(default=None)
    research_depth: Depth = Field(default="shallow")
    analysis_date: Optional[date] = Field(default=None, description="Trade date (YYYY-MM-DD); defaults to today (UTC)")
    quick_think_llm: Optional[str] = Field(default=None, max_length=100)
    deep_think_llm: Optional[str] = Field(default=None, max_length=100)
    models: Optional[dict[str, str]] = Field(default=None, description="Per-agent model selection")
    model_selection: Optional[dict[str, str]] = Field(default=None, description="Alias for models")
    selected_analysts: Optional[list[Analyst]] = Field(default=None, min_length=1, max_length=4)
    max_debate_rounds: Optional[int] = Field(default=None, ge=1, le=3)
    max_risk_discuss_rounds: Optional[int] = Field(default=None, ge=1, le=3)
    notes: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("ticker", mode="before")
    @classmethod
    def _ticker(cls, v):
        v = str(v or "").strip().upper()
        if not re.fullmatch(TICKER_PATTERN, v):
            raise ValueError("Use a ticker like AAPL, BRK.B, INFY.NS, BTC-USD or ^GSPC")
        return v

    @field_validator("analysis_date")
    @classmethod
    def _date(cls, v):
        if v is None:
            return v
        today = datetime.now(timezone.utc).date()
        if v > today:
            raise ValueError("The analysis date cannot be in the future")
        if v < date(2000, 1, 1):
            raise ValueError("The analysis date must be on or after 2000-01-01")
        return v

    @field_validator("selected_analysts")
    @classmethod
    def _analysts(cls, v):
        return list(dict.fromkeys(v)) if v else v

    @field_validator("models", "model_selection")
    @classmethod
    def _models(cls, v):
        if not v:
            return v
        if len(v) > len(MODEL_KEYS):
            raise ValueError("Too many model entries")
        unknown = sorted(k for k in v if k not in MODEL_KEYS)
        if unknown:
            raise ValueError("Unknown agent keys: " + ", ".join(unknown))
        for model in v.values():
            if len(str(model)) > 100:
                raise ValueError("Model names are at most 100 characters")
        return v

    @field_validator("notes")
    @classmethod
    def _notes(cls, v):
        return v.strip() or None if v else None


class AnalysisResponse(BaseModel):
    job_id: str
    status: str = "pending"


class AnalysisDetail(BaseModel):
    job_id: str
    user_id: Optional[str] = None
    ticker: str
    company_name: Optional[str] = None
    market: Optional[str] = "US"
    analysis_date: Optional[str] = None
    investment_horizon: Optional[str] = None
    notes: Optional[str] = None
    status: str
    selected_models: Optional[dict] = None
    model_selection: Optional[dict] = None
    selected_analysts: Optional[list[str]] = None
    max_debate_rounds: Optional[int] = None
    max_risk_discuss_rounds: Optional[int] = None
    final_trade_decision: Optional[str] = None
    investment_plan: Optional[Union[str, dict]] = None
    market_report: Optional[str] = None
    sentiment_report: Optional[str] = None
    news_report: Optional[str] = None
    fundamentals_report: Optional[str] = None
    trader_investment_plan: Optional[Union[str, dict]] = None
    agent_outputs: Optional[dict] = None
    debate: Optional[dict] = None
    trader: Optional[dict] = None
    risk_manager: Optional[dict] = None
    verdict: Optional[dict] = None
    decision: Optional[str] = None
    rating: Optional[str] = None  # BUY | OVERWEIGHT | HOLD | UNDERWEIGHT | SELL
    confidence: Optional[float] = None
    risk_score: Optional[float] = None
    risk_level: Optional[str] = None
    models_used: Optional[list[str]] = None
    duration_ms: Optional[int] = None
    error: Optional[str] = None
    error_message: Optional[str] = None
    error_code: Optional[str] = None
    failed_stage: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cost_usd: Optional[float] = None
    token_usage: Optional[dict] = None
    agent_timings: Optional[dict] = None
    usage_refunded: Optional[bool] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    completed_at: Optional[str] = None


class HistoryResponse(BaseModel):
    items: list[AnalysisDetail]
    total: int
    page: int
    page_size: int
    pages: int


class ModelsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    models: Optional[list[dict]] = None



class ModelsRequest(BaseModel):
    models: dict[str, str] = Field(..., description="Per-agent model selection")