"""Step mapping, token counting, cost and failure messages (#9, #15, #20)."""

import asyncio
import unittest
from types import SimpleNamespace
from uuid import uuid4

from app.services.analysis_service import _step_output, sse_payload, user_context_text
from app.services.run_tracking import (
    MissingKeyError,
    StepTimer,
    TokenUsageTracker,
    agent_for_node,
    describe_failure,
)
from tradingagents.graph.trading_graph import RunStopped


def llm_result(input_tokens, output_tokens):
    message = SimpleNamespace(usage_metadata={"input_tokens": input_tokens, "output_tokens": output_tokens})
    return SimpleNamespace(generations=[[SimpleNamespace(message=message)]], llm_output=None)


class NodeMappingTests(unittest.TestCase):
    def test_nodes_map_to_agents(self):
        self.assertEqual(agent_for_node("Market Analyst"), "technical")
        self.assertEqual(agent_for_node("tools_market"), "technical")
        self.assertEqual(agent_for_node("Msg Clear Fundamentals"), "fundamental")
        self.assertEqual(agent_for_node("Portfolio Manager"), "risk_manager")
        self.assertIsNone(agent_for_node("__start__"))

    def test_step_output_only_when_written(self):
        self.assertEqual(_step_output("technical", {"market_report": "Trend is up."}), "Trend is up.")
        self.assertEqual(_step_output("technical", {"messages": []}), "")
        self.assertEqual(
            _step_output("debate_bull", {"investment_debate_state": {"current_response": "Bull: growth"}}),
            "Bull: growth",
        )
        self.assertEqual(_step_output("risk_manager", {"final_trade_decision": "Rating: Hold"}), "Rating: Hold")


class TokenTests(unittest.TestCase):
    def test_tokens_counted_per_agent_with_cost(self):
        t = TokenUsageTracker({"technical": ("gpt-5-mini", "openai"), "trader": ("nvidia/x", "nvidia")})
        for agent_node, (i, o) in [("Market Analyst", (1_000_000, 0)), ("Market Analyst", (0, 1_000_000)), ("Trader", (500, 50))]:
            run_id = uuid4()
            t.on_chat_model_start({}, [], run_id=run_id, metadata={"langgraph_node": agent_node})
            t.on_llm_end(llm_result(i, o), run_id=run_id)
        s = t.summary()
        self.assertEqual(s["per_agent"]["technical"]["calls"], 2)
        self.assertEqual(s["per_agent"]["technical"]["cost_usd"], 2.25)  # 0.25 in + 2.00 out
        self.assertEqual(s["per_agent"]["trader"]["cost_usd"], 0.0)  # free provider
        self.assertEqual(s["input_tokens"], 1_000_500)
        self.assertEqual(s["cost_usd"], 2.25)

    def test_unknown_price_means_no_total(self):
        t = TokenUsageTracker({"technical": ("some-new-model", "openai")})
        run_id = uuid4()
        t.on_llm_start({}, [], run_id=run_id, metadata={"langgraph_node": "Market Analyst"})
        t.on_llm_end(llm_result(10, 10), run_id=run_id)
        self.assertIsNone(t.summary()["cost_usd"])

    def test_last_agent_is_the_one_that_failed(self):
        t = TokenUsageTracker()
        ok = uuid4()
        t.on_chat_model_start({}, [], run_id=ok, metadata={"langgraph_node": "Market Analyst"})
        t.on_llm_end(llm_result(1, 1), run_id=ok)
        bad = uuid4()
        t.on_chat_model_start({}, [], run_id=bad, metadata={"langgraph_node": "Bull Researcher"})
        t.on_llm_error(Exception("boom"), run_id=bad)
        self.assertEqual(t.summary()["last_agent"], "debate_bull")

    def test_timer_accumulates(self):
        timer = StepTimer()
        timer.step("technical")
        timer.step("technical")
        self.assertIn("technical", timer.seconds)


class FailureTests(unittest.TestCase):
    def test_codes(self):
        self.assertEqual(describe_failure(asyncio.TimeoutError(), 900)[0], "timeout")
        self.assertIn("15 minutes", describe_failure(RunStopped(), 900)[1])
        self.assertEqual(describe_failure(MissingKeyError("No API key configured for OpenAI"))[0], "missing_api_key")
        self.assertEqual(describe_failure(Exception("Error code: 429 - rate limit"))[0], "rate_limited")
        self.assertEqual(describe_failure(Exception("AuthenticationError: invalid api key"))[0], "provider_auth")
        self.assertEqual(describe_failure(Exception("maximum context length exceeded"))[0], "context_too_long")
        retired = Exception("Error code: 410 - The model 'x' has reached its end of life and is no longer available.")
        self.assertEqual(describe_failure(retired)[0], "model_unavailable")

    def test_message_never_leaks_the_exception(self):
        code, message = describe_failure(KeyError("sk-secret-key-123"))
        self.assertEqual(code, "internal")
        self.assertNotIn("sk-secret", message)


class StreamShapeTests(unittest.TestCase):
    def test_sse_payloads(self):
        self.assertEqual(
            sse_payload({"agent": "system", "status": "failed", "message": "Stopped"}),
            {"agent": "system", "type": "error", "error": "Stopped"},
        )
        done = sse_payload({"agent": "news", "status": "completed", "message": "Report"})
        self.assertEqual((done["type"], done["progress"], done["content"]), ("complete", 100, "Report"))
        running = sse_payload({"agent": "news", "status": "running", "message": "", "progress": 0.3})
        self.assertEqual((running["type"], running["progress"]), ("progress", 30))

    def test_user_context(self):
        self.assertEqual(user_context_text(None, None), "")
        self.assertEqual(
            user_context_text("Long Term", " I already own some. "),
            "Investment horizon: Long Term.\nNotes: I already own some.",
        )


if __name__ == "__main__":
    unittest.main()
