"""Self-learning: scoring past calls, writing lessons, recalling them in runs."""

import asyncio
import unittest
from datetime import date, timedelta
from types import SimpleNamespace

from tradingagents.agents.utils.memory import FinancialSituationMemory

from app.database.repositories.lesson_repo import lessons_by_role
from app.services.learning_service import (
    LearningService,
    NoPriceData,
    NotReady,
    benchmark_for,
    describe_outcome,
    reflect_on_run,
    score_call,
)
from app.services.trading_agents_service import seed_memories
from tests.fakes import FakeLessons, FakeTrading, make_service, make_settings

USER = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


def trading_days(start: str, n: int) -> list[str]:
    """n weekdays starting at start (inclusive when it is a weekday)."""
    d, out = date.fromisoformat(start), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def price_feed(series: dict[str, list[tuple[str, float]]]):
    calls = []

    def fetch(symbol, start, end):
        calls.append(symbol)
        if symbol not in series:
            return []
        return [(d, c) for d, c in series[symbol] if start.isoformat() <= d <= end.isoformat()]

    fetch.calls = calls
    return fetch


def linear(start: str, n: int, first: float, last: float) -> list[tuple[str, float]]:
    days = trading_days(start, n)
    step = (last - first) / (n - 1)
    return [(d, first + step * i) for i, d in enumerate(days)]


# 2026-11-02 is a Monday. 21 trading days: the entry close plus 20 more.
AAPL_UP = linear("2026-11-02", 25, 100.0, 124.0)  # close on day 20 = 120.0
SPY_UP = linear("2026-11-02", 25, 500.0, 512.0)


def run_row(**over) -> dict:
    row = {
        "id": "run-1",
        "user_id": USER,
        "ticker": "AAPL",
        "market": "US",
        "analysis_date": "2026-11-02",
        "decision": "BUY",
        "selected_models": {"quick_think_llm": "gemini-2.5-flash"},
        "market_report": "AAPL uptrend, RSI 62, above 50-day average, iPhone cycle",
        "sentiment_report": "Retail sentiment bullish on iPhone upgrade cycle",
        "news_report": "Services revenue record; China demand softer",
        "fundamentals_report": "Margins expanding, buybacks continuing",
        "bull_debate": "Bull: services flywheel and margins justify upside.",
        "bear_debate": "Bear: valuation stretched, China risk.",
        "judge_decision": "Research manager: side with the bull, BUY.",
        "trader_investment_plan": "Buy with a stop under 95.",
        "risk_manager_decision": "Portfolio manager: BUY, moderate size.",
        "outcome_attempts": 0,
    }
    row.update(over)
    return row


class FakeLLM:
    def __init__(self, fail=False):
        self.prompts = []
        self.fail = fail

    def invoke(self, messages):
        if self.fail:
            raise RuntimeError("Error code: 429 rate limit")
        human = messages[-1][1]
        self.prompts.append(human)
        return SimpleNamespace(content=f"Review #{len(self.prompts)}: lesson learned.")


def make_learning(due=None, prices=None, llm=None, **settings):
    repo = FakeLessons(due=due)
    llm = llm or FakeLLM()
    svc = LearningService(
        settings=make_settings(**settings),
        lesson_repo=repo,
        make_llm=lambda row: (llm, "gemini-2.5-flash"),
        fetch_closes=price_feed(prices if prices is not None else {"AAPL": AAPL_UP, "SPY": SPY_UP}),
    )
    return svc, repo, llm


class ScoringTests(unittest.TestCase):
    def test_long_call_after_twenty_trading_days(self):
        o = score_call("AAPL", "BUY", "2026-11-02", 20, price_feed({"AAPL": AAPL_UP, "SPY": SPY_UP}))
        self.assertEqual(o.entry_date, "2026-11-02")
        self.assertEqual(o.exit_date, trading_days("2026-11-02", 21)[-1])
        self.assertEqual(o.return_pct, 20.0)
        self.assertEqual(o.position_return_pct, 20.0)
        self.assertEqual(o.benchmark, "SPY")
        self.assertEqual(o.benchmark_return_pct, 2.0)

    def test_short_and_hold_calls(self):
        feed = price_feed({"AAPL": AAPL_UP})
        self.assertEqual(score_call("AAPL", "UNDERWEIGHT", "2026-11-02", 20, feed).position_return_pct, -20.0)
        self.assertEqual(score_call("AAPL", "SELL", "2026-11-02", 20, feed).position_return_pct, -20.0)
        self.assertEqual(score_call("AAPL", "HOLD", "2026-11-02", 20, feed).position_return_pct, 0.0)
        self.assertEqual(score_call("AAPL", "OVERWEIGHT", "2026-11-02", 20, feed).position_return_pct, 20.0)

    def test_weekend_analysis_uses_last_close_before(self):
        # Sunday 2026-11-08: entry is Friday the 6th.
        o = score_call("AAPL", "BUY", "2026-11-08", 15, price_feed({"AAPL": AAPL_UP}))
        self.assertEqual(o.entry_date, "2026-11-06")

    def test_not_ready_before_the_holding_period(self):
        with self.assertRaises(NotReady):
            score_call("AAPL", "BUY", "2026-11-02", 20, price_feed({"AAPL": AAPL_UP[:15]}))

    def test_unknown_ticker(self):
        with self.assertRaises(NoPriceData):
            score_call("ZZZZ", "BUY", "2026-11-02", 20, price_feed({}))

    def test_benchmarks(self):
        self.assertEqual(benchmark_for("AAPL"), "SPY")
        self.assertEqual(benchmark_for("BRK.B"), "SPY")
        self.assertEqual(benchmark_for("INFY.NS"), "^NSEI")
        self.assertIsNone(benchmark_for("BTC-USD"))
        self.assertIsNone(benchmark_for("^GSPC"))

    def test_outcome_text_states_the_result(self):
        o = score_call("AAPL", "SELL", "2026-11-02", 20, price_feed({"AAPL": AAPL_UP, "SPY": SPY_UP}))
        text = describe_outcome("AAPL", "SELL", "2026-11-02", 20, o)
        self.assertIn("+20.00%", text)
        self.assertIn("short/underweight", text)
        self.assertIn("-20.00%", text)
        self.assertIn("SPY", text)


class ReflectionTests(unittest.TestCase):
    def test_every_deciding_agent_reviews_its_call(self):
        llm = FakeLLM()
        reviews = reflect_on_run(llm, run_row(), "Stock moved +20%.")
        self.assertEqual(set(reviews), {"bull", "bear", "research_manager", "trader", "portfolio_manager"})
        self.assertEqual(len(llm.prompts), 5)
        self.assertTrue(all("Stock moved +20%." in p for p in llm.prompts))
        situation, _ = reviews["bull"]
        self.assertIn("AAPL uptrend", situation)
        self.assertIn("Retail sentiment", situation)

    def test_agents_that_did_not_speak_are_skipped(self):
        llm = FakeLLM()
        reviews = reflect_on_run(llm, run_row(bear_debate="", risk_manager_decision=None), "x")
        self.assertEqual(set(reviews), {"bull", "research_manager", "trader"})


class LearningPassTests(unittest.IsolatedAsyncioTestCase):
    async def test_scores_a_ready_call_and_keeps_five_lessons(self):
        svc, repo, llm = make_learning(due=[run_row()])
        result = await svc.run_pass()
        self.assertEqual(result["scored"], 1)
        self.assertEqual(result["lessons"], 5)
        out = repo.outcomes["run-1"]
        self.assertEqual(out["outcome_status"], "scored")
        self.assertEqual(out["outcome_return_pct"], 20.0)
        self.assertEqual(out["outcome_position_return_pct"], 20.0)
        self.assertEqual(out["outcome_benchmark_return_pct"], 2.0)
        self.assertEqual(len(repo.lessons), 5)
        lesson = repo.lessons[0]
        self.assertEqual(lesson["user_id"], USER)
        self.assertTrue(lesson["lesson"].startswith("[Past call: BUY AAPL on 2026-11-02. Stock +20.00%"))
        self.assertIn("lesson learned", lesson["lesson"])
        self.assertEqual(lesson["model"], "gemini-2.5-flash")

    async def test_scored_calls_are_not_scored_again(self):
        svc, repo, llm = make_learning(due=[run_row()])
        await svc.run_pass()
        result = await svc.run_pass()
        self.assertEqual(result["scored"], 0)
        self.assertEqual(len(llm.prompts), 5)

    async def test_only_runs_old_enough_are_fetched(self):
        svc, repo, _ = make_learning(due=[run_row()])
        cutoff = svc.latest_due_date(date(2026, 12, 20))
        # 20 trading days fit in 29 calendar days.
        self.assertEqual(cutoff, "2026-11-21")

    async def test_not_ready_leaves_the_call_for_later(self):
        svc, repo, llm = make_learning(due=[run_row()], prices={"AAPL": AAPL_UP[:12]})
        result = await svc.run_pass()
        self.assertEqual(result["not_ready"], 1)
        self.assertEqual(repo.outcomes, {})
        self.assertEqual(llm.prompts, [])

    async def test_no_price_history_is_recorded_once(self):
        svc, repo, llm = make_learning(due=[run_row(ticker="ZZZZ")], prices={})
        result = await svc.run_pass()
        self.assertEqual(result["no_price"], 1)
        self.assertEqual(repo.outcomes["run-1"]["outcome_status"], "no_price")
        self.assertEqual(llm.prompts, [])

    async def test_model_failures_retry_then_give_up(self):
        svc, repo, _ = make_learning(due=[run_row()], llm=FakeLLM(fail=True), learning_max_attempts=2)
        await svc.run_pass()
        self.assertEqual(repo.outcomes["run-1"]["outcome_attempts"], 1)
        self.assertNotIn("outcome_status", repo.outcomes["run-1"])
        await svc.run_pass()
        self.assertEqual(repo.outcomes["run-1"]["outcome_status"], "error")
        self.assertIn("429", repo.outcomes["run-1"]["outcome_error"])
        self.assertEqual(repo.lessons, [])

    async def test_dry_run_calls_no_model_and_writes_nothing(self):
        svc, repo, llm = make_learning(due=[run_row()])
        result = await svc.run_pass(dry_run=True)
        self.assertEqual(result["scored"], 1)
        self.assertEqual(result["details"][0]["return_pct"], 20.0)
        self.assertEqual(repo.outcomes, {})
        self.assertEqual(repo.lessons, [])
        self.assertEqual(llm.prompts, [])

    async def test_batch_size_limits_a_pass(self):
        rows = [run_row(id=f"run-{i}") for i in range(4)]
        svc, repo, _ = make_learning(due=rows, learning_batch_size=3)
        result = await svc.run_pass()
        self.assertEqual(result["scored"], 3)

    async def test_missing_migration_turns_learning_off_quietly(self):
        svc, repo, _ = make_learning()

        async def missing(*a):
            raise RuntimeError("column analyses.outcome_attempts does not exist")

        repo.list_due = missing
        result = await svc.run_pass()
        self.assertEqual(result["scored"], 0)


class RecallTests(unittest.IsolatedAsyncioTestCase):
    def test_seeded_lessons_are_recalled_by_similar_situations(self):
        graph = SimpleNamespace(
            bull_memory=FinancialSituationMemory("bull"),
            bear_memory=FinancialSituationMemory("bear"),
            trader_memory=FinancialSituationMemory("trader"),
            invest_judge_memory=FinancialSituationMemory("judge"),
            portfolio_manager_memory=FinancialSituationMemory("pm"),
        )
        loaded = seed_memories(graph, {
            "bull": [
                ("AAPL iPhone upgrade cycle services margins", "Lesson A: services carried it."),
                ("Regional bank credit losses deposit outflows", "Lesson B: credit fears won."),
            ],
            "research_manager": [("AAPL iPhone services", "Judge lesson")],
            "unknown_role": [("x", "y")],
        })
        self.assertEqual(loaded, 3)
        hit = graph.bull_memory.get_memories("Apple iPhone upgrade services margins expanding", n_matches=1)
        self.assertEqual(hit[0]["recommendation"], "Lesson A: services carried it.")
        self.assertEqual(len(graph.invest_judge_memory.documents), 1)
        self.assertEqual(graph.trader_memory.documents, [])

    def test_unrelated_lessons_are_not_recalled(self):
        mem = FinancialSituationMemory("bull")
        mem.add_situations([("bank credit losses deposits", "bank lesson"), ("oil supply opec", "oil lesson")])
        self.assertEqual(mem.get_memories("semiconductor wafer demand", n_matches=2), [])

    def test_lessons_grouped_by_role(self):
        grouped = lessons_by_role([
            {"role": "bull", "situation": "s1", "lesson": "l1"},
            {"role": "bull", "situation": "s2", "lesson": "l2"},
            {"role": "trader", "situation": "s1", "lesson": "l3"},
            {"role": "bear", "situation": "", "lesson": "skip"},
        ], per_role=1)
        self.assertEqual(grouped, {"bull": [("s1", "l1")], "trader": [("s1", "l3")]})

    async def test_a_run_gets_only_its_users_lessons(self):
        trading = FakeTrading(error=Exception("stop after the analyst"))
        svc = make_service(trading=trading)
        svc.lesson_repo.lessons = [
            {"user_id": USER, "analysis_id": "a", "role": "bull", "situation": "mine", "lesson": "my lesson"},
            {"user_id": OTHER, "analysis_id": "b", "role": "bull", "situation": "theirs", "lesson": "their lesson"},
        ]
        await svc.start_analysis(user_id=USER, ticker="AAPL", models={})
        for job in list(svc.queue.jobs):
            await job.task()
        await asyncio.sleep(0.05)
        self.assertEqual(trading.last_kwargs["lessons"], {"bull": [("mine", "my lesson")]})
        messages = [e["message"] for e in svc.event_repo.rows]
        self.assertIn("Recalling lessons from 1 past call", messages)

    async def test_a_run_without_lessons_still_runs(self):
        trading = FakeTrading(error=Exception("stop after the analyst"))
        svc = make_service(trading=trading)
        svc.lesson_repo.fail_recall = True
        await svc.start_analysis(user_id=USER, ticker="AAPL", models={})
        for job in list(svc.queue.jobs):
            await job.task()
        self.assertEqual(trading.last_kwargs["lessons"], {})


if __name__ == "__main__":
    unittest.main()


class FallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_failing_model_falls_through_to_the_next(self):
        dead, good = FakeLLM(fail=True), FakeLLM()
        repo = FakeLessons(due=[run_row()])
        svc = LearningService(
            settings=make_settings(),
            lesson_repo=repo,
            make_llm=lambda row: [(dead, "retired-model"), (good, "working-model")],
            fetch_closes=price_feed({"AAPL": AAPL_UP, "SPY": SPY_UP}),
        )
        result = await svc.run_pass()
        self.assertEqual(result["scored"], 1)
        self.assertEqual({l["model"] for l in repo.lessons}, {"working-model"})
        self.assertEqual(len(good.prompts), 5)


class OlderRunTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_without_reports_is_marked_no_text(self):
        bare = run_row(market_report="", sentiment_report="", news_report="", fundamentals_report="")
        svc, repo, llm = make_learning(due=[bare])
        result = await svc.run_pass()
        self.assertEqual(result["no_text"], 1)
        self.assertEqual(repo.outcomes["run-1"]["outcome_status"], "no_text")
        self.assertEqual(repo.outcomes["run-1"]["outcome_return_pct"], 20.0)
        self.assertEqual(llm.prompts, [])

    async def test_hydrate_fills_older_runs_before_review(self):
        bare = run_row(market_report="", bull_debate="", bear_debate="")
        svc, repo, llm = make_learning(due=[bare])

        async def hydrate(row):
            return {**row, "market_report": "AAPL uptrend from agent_reports", "bull_debate": "Bull from agent_reports"}

        svc.hydrate = hydrate
        result = await svc.run_pass()
        self.assertEqual(result["scored"], 1)
        roles = {l["role"] for l in repo.lessons}
        self.assertEqual(roles, {"bull", "research_manager", "trader", "portfolio_manager"})
        self.assertIn("agent_reports", repo.lessons[0]["situation"])


class ReviewModelTests(unittest.TestCase):
    def setUp(self):
        import os
        self._env = dict(os.environ)
        for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
            os.environ.pop(k, None)
        os.environ["NVIDIA_API_KEY"] = "test"
        os.environ["OPENROUTER_API_KEY"] = "test"

    def tearDown(self):
        import os
        os.environ.clear()
        os.environ.update(self._env)

    def test_uses_the_runs_model_while_it_is_offered(self):
        from app.services.trading_agents_service import TradingAgentsService

        _, model = TradingAgentsService().review_llms({"news": "nvidia/nemotron-3.5-super-vl-120b-a12b"})[0]
        self.assertEqual(model, "nvidia/nemotron-3.5-super-vl-120b-a12b")

    def test_retired_model_falls_back_to_an_offered_one_with_a_key(self):
        from app.services.trading_agents_service import MODEL_CATALOG, TradingAgentsService

        _, model = TradingAgentsService().review_llms({"news": "nvidia/nemotron-3-super-120b-a12b"})[0]
        self.assertIn(model, MODEL_CATALOG)
        self.assertIn(MODEL_CATALOG[model], ("nvidia", "openrouter"))

    def test_override_wins_when_it_has_a_key(self):
        from app.services.trading_agents_service import TradingAgentsService

        _, model = TradingAgentsService().review_llms(
            {"news": "nvidia/nemotron-3-nano-30b-a3b"}, "z-ai/glm-4.5-air"
        )[0]
        self.assertEqual(model, "z-ai/glm-4.5-air")

    def test_no_usable_model_is_an_error(self):
        from app.services.run_tracking import MissingKeyError
        from app.services.trading_agents_service import TradingAgentsService

        import os
        os.environ.pop("NVIDIA_API_KEY")
        os.environ.pop("OPENROUTER_API_KEY")
        with self.assertRaises(MissingKeyError):
            TradingAgentsService().review_llms({"news": "gpt-5-mini"})
