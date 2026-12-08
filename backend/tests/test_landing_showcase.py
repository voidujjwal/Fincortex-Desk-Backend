"""The landing showcase picks a complete run and never shows tool-call text."""

import unittest

from app.services import landing_service as ls

PROSE = "The stock held its 50-day average through the pullback while volume dried up on the way down, which is how a healthy consolidation looks."


def run(ticker, analysts=4, trader=PROSE, judge=PROSE, pm=PROSE, timings=None):
    keys = ["technical", "social", "news", "fundamental"][:analysts]
    return {
        "ticker": ticker,
        "decision": "BUY",
        "status": "completed",
        "agent_outputs": {k: {"content": PROSE, "model": "nvidia/model-x"} for k in keys},
        "debate": {
            "bull": {"content": PROSE, "confidence": 70, "arguments": ["a"]},
            "bear": {"content": PROSE, "confidence": 40, "arguments": ["b"]},
            "winner": "bull",
            "judgeDecision": judge,
        },
        "trader": {"reasoning": trader},
        "risk_manager_decision": pm,
        "agent_timings": timings,
    }


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def __getattr__(self, _name):
        return lambda *a, **k: self

    def execute(self):
        return type("R", (), {"data": self.rows})()


class _Client:
    def __init__(self, rows):
        self.rows = rows

    def table(self, _name):
        return _Query(self.rows)


def service(rows):
    svc = ls.LandingService.__new__(ls.LandingService)
    svc.supabase = _Client(rows)
    return svc


class ShowcaseTests(unittest.TestCase):
    def test_newest_complete_run_beats_newer_partial_run(self):
        rows = [run("AAPL", analysts=1), run("NVDA"), run("TSLA")]  # newest first
        self.assertEqual(service(rows)._showcase()["ticker"], "NVDA")

    def test_tool_call_text_is_never_shown(self):
        junk = '{"tool": "get_quotes", "symbol": "AAPL"}'
        built = service([run("AAPL", trader=junk)])._showcase()
        self.assertEqual(built["trader"]["reasoning"], "")

    def test_trader_falls_back_to_the_plan(self):
        row = run("AAPL", trader='{"tool": "x"}')
        row["trader"]["plan"] = PROSE
        built = service([row])._showcase()
        self.assertTrue(built["trader"]["reasoning"].startswith("The stock held"))

    def test_judge_and_portfolio_manager_included(self):
        built = service([run("NVDA")])._showcase()
        self.assertTrue(built["judge"]["excerpt"])
        self.assertTrue(built["portfolio_manager"]["excerpt"])
        self.assertIsNone(service([run("NVDA", pm="")])._showcase()["portfolio_manager"])

    def test_analysts_in_run_order(self):
        built = service([run("NVDA")])._showcase()
        self.assertEqual([a["key"] for a in built["agents"]], ["technical", "social", "news", "fundamental"])

    def test_timings_grouped_per_step(self):
        t = {"technical": 30.0, "debate_bull": 12.5, "risk_aggressive": 5, "risk_neutral": 6, "risk_conservative": 7}
        built = service([run("NVDA", timings=t)])._showcase()
        self.assertEqual(built["timings"], {"technical": 30.0, "bull": 12.5, "risk": 18.0})
        self.assertIsNone(service([run("NVDA")])._showcase()["timings"])

    def test_no_debate_no_showcase(self):
        row = run("NVDA")
        row["debate"]["bear"]["content"] = ""
        self.assertIsNone(service([row])._showcase())


if __name__ == "__main__":
    unittest.main()
