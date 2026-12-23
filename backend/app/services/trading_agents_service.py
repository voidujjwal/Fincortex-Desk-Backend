"""TradingAgents wrapper service.

This service runs the TradingAgents pipeline for the API,
giving each agent role the model the user picked for it.
"""

import asyncio
import logging
import os
import threading
import time
from typing import Any, Optional, Callable

from tradingagents.graph.trading_graph import TradingAgentsGraph
from tradingagents.default_config import DEFAULT_CONFIG

from app.models_catalog import (
    DEFAULT_DEEP_MODEL,
    DEFAULT_QUICK_MODEL,
    PROVIDER_FOR,
    PROVIDER_KEY_ENV,
)
from app.services.run_tracking import (
    AGENTS_FOR_ROLE,
    MissingKeyError,
    StepTimer,
    TokenUsageTracker,
    agent_for_node,
)
from app.utils.helpers import utc_now

logger = logging.getLogger("tradingagents.wrapper")

# Which request key picks the model for each role in the graph, in order of
# preference, and whether a role with no pick uses the quick or deep model.
ROLE_MODEL_KEYS: dict[str, tuple[tuple[str, ...], str]] = {
    "market": (("technical",), "quick"),
    "social": (("social", "sentiment"), "quick"),
    "news": (("news",), "quick"),
    "fundamentals": (("fundamentals", "fundamental"), "quick"),
    "bull": (("debate_bull",), "quick"),
    "bear": (("debate_bear",), "quick"),
    "research_manager": ((), "deep"),
    "trader": (("trader",), "quick"),
    "risk_debators": ((), "quick"),
    # The portfolio manager judges the risk debate and makes the final call.
    "portfolio_manager": (("risk_manager",), "deep"),
    "signal_processor": ((), "quick"),
}

# The request/UI key each role's model is reported under.
UI_KEY_FOR_ROLE = {
    "market": "technical",
    "social": "social",
    "news": "news",
    "fundamentals": "fundamental",
    "bull": "debate_bull",
    "bear": "debate_bear",
    "research_manager": "research_manager",
    "trader": "trader",
    "risk_debators": "risk_debators",
    "portfolio_manager": "risk_manager",
}

PROVIDER_LABELS = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "google": "Google Gemini",
    "xai": "xAI",
    "nvidia": "NVIDIA",
    "openrouter": "OpenRouter",
    "ollama": "Ollama",
}

# Model id -> provider, from the shared catalog.
MODEL_CATALOG = PROVIDER_FOR

DEFAULT_TIMEOUT_SECONDS = 600

# Lesson role (agent_lessons.role) -> the graph memory that agent recalls from.
LESSON_MEMORIES = {
    "bull": "bull_memory",
    "bear": "bear_memory",
    "research_manager": "invest_judge_memory",
    "trader": "trader_memory",
    "portfolio_manager": "portfolio_manager_memory",
}


def seed_memories(graph: Any, lessons: Optional[dict]) -> int:
    """Load past lessons into a graph's agent memories. Returns how many were loaded."""
    loaded = 0
    for role, pairs in (lessons or {}).items():
        attr = LESSON_MEMORIES.get(role)
        memory = getattr(graph, attr, None) if attr else None
        if memory is None or not pairs:
            continue
        memory.add_situations(list(pairs))
        loaded += len(pairs)
    return loaded


class TradingAgentsService:
    """Wrapper around the TradingAgents execution pipeline.

    Provides async methods that internally call the synchronous
    TradingAgentsGraph pipeline using asyncio.to_thread() to
    avoid blocking the event loop.

    Supports:
    - A model per role, each on its own provider
    - Configurable execution timeout
    - Progress callbacks for real-time streaming
    - Execution time tracking
    """

    def __init__(self, default_timeout: int = DEFAULT_TIMEOUT_SECONDS):
        self._active_jobs: dict[str, TradingAgentsGraph] = {}
        self._stop_flags: dict[str, threading.Event] = {}
        # Usage of a finished run, kept until the caller collects it.
        self.last_usage: dict[str, tuple[dict, dict]] = {}
        self.default_timeout = default_timeout

    def _resolve_provider(self, model_name: str) -> str:
        """Determine the LLM provider from a model name string.

        The known model catalog is checked first so every model exposed by
        the API resolves deterministically (e.g. nvidia/nemotron-3-ultra-550b-a55b
        is NVIDIA-hosted, gpt-oss:latest is Ollama). Unknown model names
        fall back to name heuristics.
        """
        model = (model_name or "").strip()
        if not model:
            return "openai"
        if model in MODEL_CATALOG:
            return MODEL_CATALOG[model]
        model_lower = model.lower()
        if "nvidia" in model_lower or "nemotron" in model_lower:
            return "nvidia"
        if "gemini" in model_lower or "google" in model_lower:
            return "google"
        if "grok" in model_lower or "xai" in model_lower:
            return "xai"
        if "claude" in model_lower or "anthropic" in model_lower:
            return "anthropic"
        if model_lower.endswith(":latest") or "ollama" in model_lower:
            return "ollama"
        if "/" in model_lower:
            return "openrouter"
        if "gpt" in model_lower or "openai" in model_lower:
            return "openai"
        return "openai"

    _PROVIDER_BACKEND_URLS = {
        "openai": "https://api.openai.com/v1",
        "anthropic": "https://api.anthropic.com/",
        # The Gemini client picks its own endpoint; forcing the v1 URL makes
        # every model call return 404.
        "google": None,
        "nvidia": "https://integrate.api.nvidia.com/v1",
        "xai": "https://api.x.ai/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "ollama": "http://localhost:11434/v1",
    }

    def resolve_role_models(self, models: Optional[dict]) -> dict[str, str]:
        """The model each role in the graph will run on.

        A role uses the model picked for it in the request; a role with no
        pick uses the request's quick or deep model, and failing that the
        catalog's free defaults. Nothing is swapped for another provider's model.
        """
        picked = {k: str(v).strip() for k, v in (models or {}).items() if k and v and str(v).strip()}
        quick = picked.get("quick_think_llm") or picked.get("quick_think") or DEFAULT_QUICK_MODEL
        deep = picked.get("deep_think_llm") or picked.get("deep_think") or DEFAULT_DEEP_MODEL
        roles: dict[str, str] = {}
        for role, (keys, tier) in ROLE_MODEL_KEYS.items():
            chosen = next((picked[k] for k in keys if picked.get(k)), None)
            roles[role] = chosen or (deep if tier == "deep" else quick)
        return roles

    def missing_api_keys(self, models: Optional[dict]) -> list[str]:
        """Providers the request needs whose API key is not configured."""
        missing = []
        providers = {self._resolve_provider(m) for m in self.resolve_role_models(models).values()}
        for provider in sorted(providers):
            envs = PROVIDER_KEY_ENV.get(provider, ())
            if envs and not any(os.environ.get(e) for e in envs):
                missing.append(f"{PROVIDER_LABELS.get(provider, provider)} ({envs[0]})")
        return missing

    def models_report(self, role_models: dict[str, str]) -> dict[str, str]:
        """Role models keyed the way the API and UI read them."""
        report = {UI_KEY_FOR_ROLE[r]: m for r, m in role_models.items() if r in UI_KEY_FOR_ROLE}
        report["quick_think_llm"] = role_models.get("signal_processor", "")
        report["deep_think_llm"] = role_models.get("research_manager", "")
        return {k: v for k, v in report.items() if v}

    def _build_config(
        self,
        role_models: dict[str, str],
        selected_analysts: Optional[list[str]] = None,
        max_debate_rounds: int = 1,
        max_risk_discuss_rounds: int = 1,
    ) -> dict:
        """Build a TradingAgents config that gives every role its own model.

        Each model is sent to its own provider, so one analysis can mix
        providers (e.g. a Gemini market analyst and a Claude portfolio
        manager).
        """
        config = dict(DEFAULT_CONFIG)

        def spec(model: str) -> dict:
            provider = self._resolve_provider(model)
            return {
                "provider": provider,
                "model": model,
                "backend_url": self._PROVIDER_BACKEND_URLS.get(provider),
            }

        config["role_llms"] = {role: spec(model) for role, model in role_models.items()}

        # The shared quick/deep models stay set for anything outside the roles.
        deep = config["role_llms"]["research_manager"]
        quick = config["role_llms"]["signal_processor"]
        config["llm_provider"] = deep["provider"]
        config["deep_think_llm"] = deep["model"]
        config["backend_url"] = deep["backend_url"]
        if quick["provider"] == deep["provider"]:
            config["quick_think_llm"] = quick["model"]
        else:
            # The shared quick slot must use the shared provider; every role
            # that would use it already has its own model above.
            config["quick_think_llm"] = deep["model"]

        if selected_analysts:
            config["selected_analysts"] = selected_analysts

        config["max_debate_rounds"] = max_debate_rounds
        config["max_risk_discuss_rounds"] = max_risk_discuss_rounds

        return config

    async def run_analysis(
        self,
        job_id: str,
        ticker: str,
        models: dict[str, str],
        selected_analysts: Optional[list[str]] = None,
        max_debate_rounds: int = 1,
        max_risk_discuss_rounds: int = 1,
        analysis_date: Optional[str] = None,
        user_context: str = "",
        on_step: Optional[Callable[[str, dict], None]] = None,
        timeout: Optional[int] = None,
        lessons: Optional[dict] = None,
    ) -> dict:
        """Run a full TradingAgents analysis for a ticker.

        on_step(node_name, update) is called on the worker thread after each
        graph step. When the timeout passes, the run is asked to stop at the
        next step boundary (an LLM call already in flight still finishes) and
        asyncio.TimeoutError is raised here.

        lessons maps an agent role to (situation, lesson) pairs from this
        user's past calls; each agent recalls the closest ones before it speaks.

        Returns a dict with final_state, decision, the models each role used,
        token usage and per-agent timings.
        """
        effective_timeout = timeout or self.default_timeout
        missing = self.missing_api_keys(models)
        if missing:
            raise MissingKeyError("No API key configured for " + ", ".join(missing))
        role_models = self.resolve_role_models(models)
        config = self._build_config(
            role_models,
            selected_analysts,
            max_debate_rounds,
            max_risk_discuss_rounds,
        )

        selected_analysts = selected_analysts or [
            "market", "social", "news", "fundamentals"
        ]

        agent_models = {
            agent: (model, self._resolve_provider(model))
            for role, model in role_models.items()
            for agent in AGENTS_FOR_ROLE.get(role, ())
        }
        tracker = TokenUsageTracker(agent_models)
        timer = StepTimer()
        stop = threading.Event()
        self._stop_flags[job_id] = stop

        def _on_step(node: str, update: dict) -> None:
            agent = agent_for_node(node)
            if agent:
                timer.step(agent)
            if on_step is not None:
                try:
                    on_step(node, update)
                except Exception:  # progress reporting must never fail the run
                    logger.exception("[%s] Step callback failed for %s", job_id, node)

        logger.info(
            "[%s] Starting TradingAgents execution for %s with models %s",
            job_id,
            ticker,
            role_models,
        )

        def _run_sync():
            graph = TradingAgentsGraph(
                selected_analysts=selected_analysts,
                config=config,
            )
            if lessons:
                seed_memories(graph, lessons)
            self._active_jobs[job_id] = graph
            t_prop = time.monotonic()
            final_state, decision = graph.propagate(
                ticker,
                analysis_date or "today",
                user_context=user_context,
                on_step=_on_step,
                should_stop=stop.is_set,
                callbacks=[tracker],
            )
            return {
                "final_state": final_state,
                "decision": decision,
                "elapsed": time.monotonic() - t_prop,
            }

        t_start = time.monotonic()
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_run_sync),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            # The worker thread cannot be killed; tell it to stop at the next
            # step so it does not keep calling models for a failed run.
            stop.set()
            logger.error(
                "[%s] Analysis timed out after %ds for %s; asked the run to stop",
                job_id,
                effective_timeout,
                ticker,
            )
            raise asyncio.TimeoutError(
                f"TradingAgents analysis timed out after {effective_timeout}s"
            )
        except asyncio.CancelledError:
            stop.set()
            raise
        finally:
            total_elapsed = time.monotonic() - t_start
            self._active_jobs.pop(job_id, None)
            self._stop_flags.pop(job_id, None)
            self.last_usage[job_id] = (tracker.summary(), dict(timer.seconds))
            logger.info(
                "[%s] Analysis execution finished in %.2fs total",
                job_id,
                total_elapsed,
            )

        usage, timings = self.last_usage.pop(job_id)
        return {
            "job_id": job_id,
            "final_state": result["final_state"],
            "decision": result["decision"],
            "ticker": ticker,
            "selected_models": models,
            "role_models": role_models,
            "models_used": self.models_report(role_models),
            "token_usage": usage,
            "agent_timings": timings,
            "execution_time_seconds": round(result.get("elapsed", total_elapsed), 2),
            "total_time_seconds": round(total_elapsed, 2),
        }

    def review_llms(
        self, selected_models: Optional[dict], override_model: str = "", limit: int = 4
    ) -> list[tuple[Any, str]]:
        """Chat models to write a finished run's reviews, best first, with names.

        Order: override_model, the run's own models the app still offers, then
        the other offered models. Only providers with an API key are included.
        The learning job moves to the next one when a model fails (providers
        retire models, accounts run out of credit).
        """
        from tradingagents.llm_clients import create_llm_client

        picked = {k: str(v).strip() for k, v in (selected_models or {}).items() if v and str(v).strip()}
        from_run = [
            picked.get("quick_think_llm") or picked.get("quick_think") or "",
            *picked.values(),
            self.resolve_role_models(selected_models)["signal_processor"],
        ]
        override = (override_model or "").strip()
        candidates = [override, *(m for m in from_run if m in MODEL_CATALOG), *MODEL_CATALOG]
        chosen: list[tuple[Any, str]] = []
        for model in dict.fromkeys(m for m in candidates if m):
            if MODEL_CATALOG.get(model) == "ollama" and model != override:
                continue  # a local server may not be running
            provider = self._resolve_provider(model)
            envs = PROVIDER_KEY_ENV.get(provider, ())
            if envs and not any(os.environ.get(e) for e in envs):
                continue
            client = create_llm_client(
                provider=provider, model=model, base_url=self._PROVIDER_BACKEND_URLS.get(provider)
            )
            chosen.append((client.get_llm(), model))
            if len(chosen) >= limit:
                break
        if not chosen:
            raise MissingKeyError("No API key for any model that could write the reviews")
        return chosen

    def take_usage(self, job_id: str) -> tuple[dict, dict]:
        """Token usage and timings of a run that ended with an error."""
        return self.last_usage.pop(job_id, ({}, {}))

    async def cancel_analysis(self, job_id: str) -> bool:
        """Ask a running analysis to stop at its next step."""
        stop = self._stop_flags.get(job_id)
        if stop is None:
            return False
        stop.set()
        logger.info("[%s] Cancellation requested", job_id)
        return True

    async def get_progress(self, job_id: str) -> dict:
        """Get the progress of a running analysis."""
        graph = self._active_jobs.get(job_id)
        if graph is None:
            return {"job_id": job_id, "status": "not_found"}
        return {
            "job_id": job_id,
            "status": "running",
            "ticker": graph.ticker,
        }