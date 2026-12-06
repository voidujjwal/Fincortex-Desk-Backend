"""What a run records about itself: steps, timings, tokens, cost, failures.

The agent graph reports each finished step (see TradingAgentsGraph.propagate)
and every LLM call goes through TokenUsageTracker. Both run on the analysis
worker thread, so the tracker is lock-protected.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Optional
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler

# Graph node -> the agent key the frontend uses for that role.
NODE_AGENT = {
    "Market Analyst": "technical",
    "Social Analyst": "social",
    "News Analyst": "news",
    "Fundamentals Analyst": "fundamental",
    "Bull Researcher": "debate_bull",
    "Bear Researcher": "debate_bear",
    "Research Manager": "research_manager",
    "Trader": "trader",
    "Aggressive Analyst": "risk_aggressive",
    "Neutral Analyst": "risk_neutral",
    "Conservative Analyst": "risk_conservative",
    "Portfolio Manager": "risk_manager",
}

# Helper nodes belong to the analyst they serve ("tools_market",
# "Msg Clear Market").
_ANALYST_BY_TYPE = {
    "market": "technical",
    "social": "social",
    "news": "news",
    "fundamentals": "fundamental",
}

# The state field each analyst writes its finished report to.
REPORT_FIELD = {
    "technical": "market_report",
    "social": "sentiment_report",
    "news": "news_report",
    "fundamental": "fundamentals_report",
}

AGENT_LABEL = {
    "technical": "Market analyst",
    "social": "Social analyst",
    "news": "News analyst",
    "fundamental": "Fundamentals analyst",
    "debate_bull": "Bull researcher",
    "debate_bear": "Bear researcher",
    "research_manager": "Research manager",
    "trader": "Trader",
    "risk_aggressive": "Aggressive analyst",
    "risk_neutral": "Neutral analyst",
    "risk_conservative": "Conservative analyst",
    "risk_manager": "Portfolio manager",
}


def agent_for_node(node: str) -> Optional[str]:
    """The agent a graph node works for, or None for unknown nodes."""
    if node in NODE_AGENT:
        return NODE_AGENT[node]
    if node.startswith("tools_"):
        return _ANALYST_BY_TYPE.get(node[len("tools_"):])
    if node.startswith("Msg Clear "):
        return _ANALYST_BY_TYPE.get(node[len("Msg Clear "):].lower())
    return None


# USD per 1M tokens (input, output). Estimates from the providers' published
# list prices; a model missing here gets no cost estimate rather than a guess.
# Free tiers (NVIDIA build, OpenRouter ":free", local Ollama) cost nothing.
MODEL_PRICES_PER_M: dict[str, tuple[float, float]] = {
    "gpt-5-mini": (0.25, 2.00),
    "gpt-5-nano": (0.05, 0.40),
    "gpt-4.1": (2.00, 8.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
}
FREE_PROVIDERS = {"nvidia", "ollama"}


def model_price(model: Optional[str], provider: Optional[str]) -> Optional[tuple[float, float]]:
    if not model:
        return None
    if (provider or "").lower() in FREE_PROVIDERS or model.endswith(":free"):
        return (0.0, 0.0)
    return MODEL_PRICES_PER_M.get(model)


@dataclass
class _AgentUsage:
    model: Optional[str] = None
    provider: Optional[str] = None
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class TokenUsageTracker(BaseCallbackHandler):
    """Counts LLM calls and tokens per agent for one run."""

    # Errors in accounting must never fail the run.
    raise_error = False

    def __init__(self, agent_models: Optional[dict[str, tuple[str, str]]] = None) -> None:
        """agent_models maps an agent key to the (model, provider) it runs on,
        used when a provider does not report the model name itself."""
        super().__init__()
        self.agent_models = agent_models or {}
        self._lock = threading.Lock()
        self._by_agent: dict[str, _AgentUsage] = {}
        self._run_agent: dict[UUID, str] = {}
        # The agent of the most recent LLM call: agents run one at a time,
        # so when a run fails this is the agent that was working.
        self.last_agent: Optional[str] = None

    def _agent_from(self, metadata: Optional[dict]) -> str:
        node = (metadata or {}).get("langgraph_node") or ""
        return agent_for_node(str(node)) or "other"

    def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kwargs):
        self._start(run_id, metadata)

    def on_llm_start(self, serialized, prompts, *, run_id, metadata=None, **kwargs):
        self._start(run_id, metadata)

    def _start(self, run_id: UUID, metadata: Optional[dict]) -> None:
        agent = self._agent_from(metadata)
        model = (metadata or {}).get("ls_model_name")
        provider = (metadata or {}).get("ls_provider")
        with self._lock:
            self._run_agent[run_id] = agent
            if agent != "other":
                self.last_agent = agent
            usage = self._by_agent.setdefault(agent, _AgentUsage())
            usage.model = usage.model or model
            usage.provider = usage.provider or provider

    def on_llm_end(self, response, *, run_id, **kwargs):
        input_tokens, output_tokens = _tokens_of(response)
        with self._lock:
            agent = self._run_agent.pop(run_id, "other")
            usage = self._by_agent.setdefault(agent, _AgentUsage())
            usage.calls += 1
            usage.input_tokens += input_tokens
            usage.output_tokens += output_tokens

    def on_llm_error(self, error, *, run_id, **kwargs):
        with self._lock:
            self._run_agent.pop(run_id, None)

    def summary(self) -> dict:
        """Totals plus a per-agent breakdown, with a cost estimate when known."""
        with self._lock:
            items = {k: _AgentUsage(**vars(v)) for k, v in self._by_agent.items()}
        per_agent: dict[str, dict] = {}
        total_in = total_out = 0
        cost: Optional[float] = 0.0
        for agent, u in items.items():
            known_model, known_provider = self.agent_models.get(agent, (None, None))
            model = known_model or u.model
            provider = known_provider or u.provider
            price = model_price(model, provider)
            agent_cost = None
            if price is not None:
                agent_cost = round(
                    u.input_tokens / 1e6 * price[0] + u.output_tokens / 1e6 * price[1], 6
                )
            if agent_cost is None:
                cost = None
            elif cost is not None:
                cost += agent_cost
            per_agent[agent] = {
                "model": model,
                "provider": provider,
                "calls": u.calls,
                "input_tokens": u.input_tokens,
                "output_tokens": u.output_tokens,
                "cost_usd": agent_cost,
            }
            total_in += u.input_tokens
            total_out += u.output_tokens
        return {
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cost_usd": round(cost, 6) if cost is not None else None,
            "per_agent": per_agent,
            "last_agent": self.last_agent,
        }


# trading_agents_service role keys -> frontend agent keys
AGENTS_FOR_ROLE = {
    "market": ("technical",),
    "social": ("social",),
    "news": ("news",),
    "fundamentals": ("fundamental",),
    "bull": ("debate_bull",),
    "bear": ("debate_bear",),
    "research_manager": ("research_manager",),
    "trader": ("trader",),
    "risk_debators": ("risk_aggressive", "risk_neutral", "risk_conservative"),
    "portfolio_manager": ("risk_manager",),
}


def _tokens_of(response: Any) -> tuple[int, int]:
    """Input and output tokens from a LangChain LLMResult, 0 when not reported."""
    input_tokens = output_tokens = 0
    found = False
    for gens in getattr(response, "generations", None) or []:
        for gen in gens:
            meta = getattr(getattr(gen, "message", None), "usage_metadata", None)
            if meta:
                input_tokens += int(meta.get("input_tokens") or 0)
                output_tokens += int(meta.get("output_tokens") or 0)
                found = True
    if not found:
        usage = (getattr(response, "llm_output", None) or {}).get("token_usage") or {}
        input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    return input_tokens, output_tokens


class StepTimer:
    """Wall time per agent. Steps run one after another, so the time since
    the previous step ended belongs to the step that just ended."""

    def __init__(self) -> None:
        self._last = time.monotonic()
        self.seconds: dict[str, float] = {}

    def step(self, agent: str) -> None:
        now = time.monotonic()
        self.seconds[agent] = round(self.seconds.get(agent, 0.0) + (now - self._last), 2)
        self._last = now


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


def describe_failure(exc: BaseException, timeout_seconds: Optional[int] = None) -> tuple[str, str]:
    """A (code, message) pair that is safe to show the user.

    The raw exception goes to the server log; the message never includes it,
    because provider errors can carry request details and keys.
    """
    import asyncio

    from tradingagents.graph.trading_graph import RunStopped

    name = type(exc).__name__
    text = f"{name}: {exc}".lower()

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, RunStopped)) and "connect" not in text:
        minutes = round((timeout_seconds or 600) / 60)
        return "timeout", f"The run took longer than {minutes} minutes and was stopped."
    if isinstance(exc, MissingKeyError):
        return "missing_api_key", str(exc)
    if "ratelimit" in text or "rate limit" in text or "429" in text or "quota" in text:
        return (
            "rate_limited",
            "A model provider is limiting requests right now. Try again in a few minutes or pick another model.",
        )
    if "authentication" in text or "401" in text or "invalid api key" in text or "permission" in text:
        return "provider_auth", "A model provider rejected the server's API key."
    if "context length" in text or "context_length" in text or "maximum context" in text or "too many tokens" in text:
        return "context_too_long", "The reports grew too long for one of the selected models. Try a model with a larger context."
    if (
        "notfound" in text or "404" in text or "does not exist" in text or "unknown model" in text
        or "410" in text or "end of life" in text or "no longer available" in text
    ):
        return "model_unavailable", "One of the selected models is not available from its provider."
    if "connect" in text or "timed out" in text or "timeout" in text or "503" in text or "502" in text:
        return "provider_unreachable", "A model provider could not be reached. Try again shortly."
    if "yfinance" in text or "no data found" in text or "possibly delisted" in text:
        return "market_data", "Market data for this ticker could not be loaded."
    return "internal", "The run failed on the server. The error has been logged."


class MissingKeyError(ValueError):
    """A selected model needs an API key the server does not have."""
