"""Values are read only from what the agents wrote, on whole words."""

import unittest

from app.services import report_parsing as p


class RatingTests(unittest.TestCase):
    def test_labelled_rating(self):
        self.assertEqual(p.rating_from_report("FINAL TRANSACTION PROPOSAL: **BUY**"), "BUY")
        self.assertEqual(p.rating_from_report("Rating: Underweight"), "UNDERWEIGHT")

    def test_no_rating_stays_missing(self):
        self.assertIsNone(p.rating_from_report("The company announced a buyback."))
        self.assertIsNone(p.action_for(None))

    def test_ratings_map_to_actions(self):
        self.assertEqual(p.action_for("OVERWEIGHT"), "BUY")
        self.assertEqual(p.action_for("UNDERWEIGHT"), "SELL")
        self.assertEqual(p.action_for("HOLD"), "HOLD")


class JudgeTests(unittest.TestCase):
    def test_debate_winner_from_the_judge(self):
        self.assertEqual(p.debate_winner("My recommendation is to SELL"), "bear")
        self.assertEqual(p.debate_winner("DECISION: BUY"), "bull")

    def test_debate_winner_missing(self):
        self.assertIsNone(p.debate_winner("Both sides made fair points."))

    def test_risk_values(self):
        self.assertEqual(p.risk_level("RISK LEVEL: High"), "High")
        self.assertEqual(p.risk_score("RISK SCORE: 65"), 65)
        self.assertIsNone(p.risk_score("No score given"))


if __name__ == "__main__":
    unittest.main()
