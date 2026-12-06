"""TradingAgents wrapper service.

This service runs the TradingAgents pipeline for the API,
giving each agent role the model the user picked for it.
"""

import asyncio
import logging
import os
import time
from typing import Any, Optional, Callable

from tradingagents.graph.trading_graph import TradingAgentsGraph
from tradingagents.default_config import DEFAULT_CONFIG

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

# Environment variables that hold each provider's API key (any one will do).
PROVIDER_KEY_ENV = {
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "google": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
    "xai": ("XAI_API_KEY",),
    "nvidia": ("NVIDIA_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "ollama": (),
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

MODEL_CATALOG = {
    # OpenAI
    "gpt-5-mini": "openai",
    "gpt-5-nano": "openai",
    "gpt-5.4": "openai",
    "gpt-4.1": "openai",
    # Anthropic
    "claude-sonnet-4-6": "anthropic",
    "claude-haiku-4-5": "anthropic",
    "claude-sonnet-4-5": "anthropic",
    # Google
    "gemini-3-flash-preview": "google",
    "gemini-2.5-flash": "google",
    "gemini-3.1-flash-lite-preview": "google",
    "gemini-2.5-flash-lite": "google",
    # xAI
    "grok-4-1-fast-non-reasoning": "xai",
    "grok-4-fast-non-reasoning": "xai",
    "grok-4-1-fast-reasoning": "xai",
    # NVIDIA (OpenAI-compatible endpoint)
    "nvidia/nemotron-3-super-120b-a12b": "nvidia",
    "nvidia/nemotron-3-nano-30b-a3b": "nvidia",
    "nvidia/nemotron-3-ultra-550b-a55b": "nvidia",
    "nvidia/llama-3.1-nemotron-70b-instruct": "nvidia",
    "meta/llama-3.3-70b-instruct": "nvidia",
    # OpenRouter
    "z-ai/glm-4.5-air": "openrouter",
    "poolside/laguna-s-2.1:free": "openrouter",
    # Ollama (local)
    "qwen3:latest": "ollama",
    "gpt-oss:latest": "ollama",
    "glm-4.7-flash:latest": "ollama",
}

DEFAULT_TIMEOUT_SECONDS = 600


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
        self.default_timeout = default_timeout

    def _resolve_provider(self, model_name: str) -> str:
        """Determine the LLM provider from a model name string.

        The known model catalog is checked first so every model exposed by
        the API resolves deterministically (e.g. meta/llama-3.3-70b-instruct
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
        "google": "https://generativelanguage.googleapis.com/v1",
        "nvidia": "https://integrate.api.nvidia.com/v1",
        "xai": "https://api.x.ai/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "ollama": "http://localhost:11434/v1",
    }

    def resolve_role_models(self, models: Optional[dict]) -> dict[str, str]:
        """The model each role in the graph will run on.

        A role uses the model picked for it in the request; a role with no
        pick uses the request's quick or deep model, and failing that the
        default config. Nothing is swapped for another provider's model.
        """
        picked = {k: str(v).strip() for k, v in (models or {}).items() if k and v and str(v).strip()}
        quick = picked.get("quick_think_llm") or picked.get("quick_think") or DEFAULT_CONFIG["quick_think_llm"]
        deep = picked.get("deep_think_llm") or picked.get("deep_think") or DEFAULT_CONFIG["deep_think_llm"]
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
        progress_callback: Optional[Callable[[float, str], None]] = None,
        timeout: Optional[int] = None,
    ) -> dict:
        """Run a full TradingAgents analysis for a ticker.

        Args:
            job_id: Unique job identifier
            ticker: Stock ticker symbol
            models: Per-agent model selection dict
            selected_analysts: List of analyst types to include
            max_debate_rounds: Maximum debate rounds
            max_risk_discuss_rounds: Maximum risk discussion rounds
            analysis_date: Trade date (YYYY-MM-DD); defaults to "today" if not provided
            progress_callback: Optional callback(progress, agent_name)
            timeout: Execution timeout in seconds (defaults to 600)

        Returns:
            Dict with job_id, final_state, decision, ticker, execution metadata

        Raises:
            asyncio.TimeoutError: If execution exceeds timeout
            Exception: Any error from the TradingAgents pipeline
        """
        effective_timeout = timeout or self.default_timeout
        missing = self.missing_api_keys(models)
        if missing:
            raise ValueError("No API key configured for " + ", ".join(missing))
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

        logger.info(
            "[%s] Starting TradingAgents execution for %s with models %s",
            job_id,
            ticker,
            models,
        )

        def _run_sync():
            t0 = time.monotonic()
            logger.info(
                "[%s] Initializing TradingAgentsGraph for %s", job_id, ticker
            )

            graph = TradingAgentsGraph(
                selected_analysts=selected_analysts,
                config=config,
            )
            logger.info(
                "[%s] TradingAgentsGraph initialized in %.2fs",
                job_id,
                time.monotonic() - t0,
            )

            self._active_jobs[job_id] = graph

            if progress_callback:
                progress_callback(0.1, "graph_initialized")

            logger.info("[%s] Starting graph propagation for %s", job_id, ticker)
            if progress_callback:
                progress_callback(0.2, "propagation_started")

            t_prop = time.monotonic()
            final_state, decision = graph.propagate(ticker, analysis_date or "today")
            elapsed = time.monotonic() - t_prop

            logger.info(
                "[%s] Graph propagation completed in %.2fs for %s",
                job_id,
                elapsed,
                ticker,
            )
            if progress_callback:
                progress_callback(1.0, "propagation_completed")

            return {
                "graph": graph,
                "final_state": final_state,
                "decision": decision,
                "elapsed": elapsed,
            }

        t_start = time.monotonic()
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_run_sync),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            logger.error(
                "[%s] Analysis timed out after %ds for %s",
                job_id,
                effective_timeout,
                ticker,
            )
            raise asyncio.TimeoutError(
                f"TradingAgents analysis timed out after {effective_timeout}s"
            )
        finally:
            total_elapsed = time.monotonic() - t_start
            self._active_jobs.pop(job_id, None)
            logger.info(
                "[%s] Analysis execution completed in %.2fs total",
                job_id,
                total_elapsed,
            )

        return {
            "job_id": job_id,
            "final_state": result["final_state"],
            "decision": result["decision"],
            "ticker": ticker,
            "selected_models": models,
            "role_models": role_models,
            "models_used": self.models_report(role_models),
            "execution_time_seconds": round(result.get("elapsed", total_elapsed), 2),
            "total_time_seconds": round(total_elapsed, 2),
        }

    async def cancel_analysis(self, job_id: str) -> bool:
        """Cancel a running analysis."""
        graph = self._active_jobs.get(job_id)
        if graph is None:
            return False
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