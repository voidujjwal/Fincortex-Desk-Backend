"""Request validation (#17)."""

import unittest
from datetime import date, timedelta

from pydantic import ValidationError

from app.schemas.analysis import AnalysisRequest
from app.schemas.news import InterestSyncRequest


class TickerTests(unittest.TestCase):
    def test_accepts_yahoo_symbols(self):
        for raw, want in [
            ("aapl", "AAPL"),
            ("BRK.B", "BRK.B"),
            ("INFY.NS", "INFY.NS"),
            ("BTC-USD", "BTC-USD"),
            ("EURUSD=X", "EURUSD=X"),
            ("^GSPC", "^GSPC"),
            ("  msft ", "MSFT"),
        ]:
            self.assertEqual(AnalysisRequest(ticker=raw).ticker, want)

    def test_rejects_other_characters(self):
        for raw in ["<script>", "AAPL;DROP", "a b", "", ".NS", "ABCDEFGHIJKLMNOP"]:
            with self.assertRaises(ValidationError, msg=raw):
                AnalysisRequest(ticker=raw)


class FieldTests(unittest.TestCase):
    def test_future_date_rejected(self):
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", analysis_date=date.today() + timedelta(days=2))

    def test_old_date_rejected(self):
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", analysis_date="1999-12-31")

    def test_bad_date_format_rejected(self):
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", analysis_date="12/01/2026")

    def test_depth_market_horizon_are_closed_sets(self):
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", research_depth="extreme")
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", market="Mars")
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", investment_horizon="Forever")
        req = AnalysisRequest(ticker="AAPL", market="India", investment_horizon="Long Term", research_depth="deep")
        self.assertEqual((req.market, req.investment_horizon, req.research_depth), ("India", "Long Term", "deep"))

    def test_analysts_checked_and_deduplicated(self):
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", selected_analysts=["market", "astrology"])
        req = AnalysisRequest(ticker="AAPL", selected_analysts=["news", "news", "market"])
        self.assertEqual(req.selected_analysts, ["news", "market"])

    def test_model_keys_checked(self):
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", models={"wizard": "gpt-5-mini"})
        req = AnalysisRequest(ticker="AAPL", models={"technical": "gpt-5-mini"})
        self.assertEqual(req.models, {"technical": "gpt-5-mini"})

    def test_notes_limited_and_trimmed(self):
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", notes="x" * 1001)
        self.assertIsNone(AnalysisRequest(ticker="AAPL", notes="   ").notes)
        self.assertEqual(AnalysisRequest(ticker="AAPL", notes=" hold 2y ").notes, "hold 2y")

    def test_round_overrides_capped(self):
        with self.assertRaises(ValidationError):
            AnalysisRequest(ticker="AAPL", max_debate_rounds=10)

    def test_interest_sync_size_capped(self):
        with self.assertRaises(ValidationError):
            InterestSyncRequest(tickers=[{"ticker": "AAPL"}] * 101)
        self.assertEqual(len(InterestSyncRequest(tickers=[{"ticker": "aapl"}]).tickers), 1)


if __name__ == "__main__":
    unittest.main()
