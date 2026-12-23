"""The model catalog, the Free plan's two models, and the defaults."""

import os
import unittest

from fastapi import HTTPException

from app.models_catalog import (
    DEFAULT_DEEP_MODEL,
    DEFAULT_QUICK_MODEL,
    FREE_MODEL_IDS,
    MODEL_IDS,
    available_models,
)
from app.services.trading_agents_service import TradingAgentsService
from tests.fakes import make_service

USER = "11111111-1111-1111-1111-111111111111"
SUPER = "nvidia/nemotron-3.5-super-vl-120b-a12b"
LIGHTNING = "nvidia/nemotron-3.5-lightning-30b-a3b"


class CatalogTests(unittest.TestCase):
    def test_free_plan_has_exactly_two_models(self):
        self.assertEqual(FREE_MODEL_IDS, {SUPER, LIGHTNING})

    def test_defaults_are_free(self):
        self.assertIn(DEFAULT_QUICK_MODEL, FREE_MODEL_IDS)
        self.assertIn(DEFAULT_DEEP_MODEL, FREE_MODEL_IDS)

    def test_retired_models_are_gone(self):
        for dead in (
            "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3.1-flash-lite-preview",
            "nvidia/nemotron-3-ultra-550b-a55b", "nvidia/nemotron-3-super-120b-a12b",
            "nvidia/nemotron-3-nano-30b-a3b", "z-ai/glm-4.5-air",
        ):
            self.assertNotIn(dead, MODEL_IDS)

    def test_free_models_route_to_nvidia(self):
        t = TradingAgentsService()
        self.assertEqual(t._resolve_provider(SUPER), "nvidia")
        self.assertEqual(t._resolve_provider("gemini-3.5-flash"), "google")

    def test_unpicked_roles_use_the_free_defaults(self):
        roles = TradingAgentsService().resolve_role_models({})
        self.assertEqual(roles["market"], DEFAULT_QUICK_MODEL)
        self.assertEqual(roles["research_manager"], DEFAULT_DEEP_MODEL)

    def test_only_models_with_a_key_are_offered(self):
        saved = dict(os.environ)
        try:
            for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
                os.environ.pop(k, None)
            os.environ["NVIDIA_API_KEY"] = "x"
            ids = {m["id"] for m in available_models()}
            self.assertIn(SUPER, ids)
            self.assertNotIn("gpt-5-mini", ids)
            self.assertNotIn("gemini-3.5-flash", ids)
            tiers = {m["id"]: m["tier"] for m in available_models()}
            self.assertEqual(tiers[SUPER], "free")
        finally:
            os.environ.clear()
            os.environ.update(saved)


class FreePlanTests(unittest.IsolatedAsyncioTestCase):
    async def test_free_plan_may_use_the_two_free_models(self):
        svc = make_service(plan="free")
        res = await svc.start_analysis(
            user_id=USER, ticker="AAPL", models={"quick_think_llm": LIGHTNING, "deep_think_llm": SUPER}
        )
        self.assertIn("job_id", res)

    async def test_free_plan_may_not_use_pro_models(self):
        svc = make_service(plan="free")
        with self.assertRaises(HTTPException) as ctx:
            await svc.start_analysis(
                user_id=USER, ticker="AAPL", models={"quick_think_llm": LIGHTNING, "trader": "gemini-3.5-flash"}
            )
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("gemini-3.5-flash", ctx.exception.detail)
        self.assertEqual(svc._active_by_user, {})

    async def test_pro_plan_may_use_pro_models(self):
        svc = make_service(plan="pro")
        res = await svc.start_analysis(user_id=USER, ticker="AAPL", models={"trader": "gemini-3.5-flash"})
        self.assertIn("job_id", res)

    async def test_models_endpoint_names_free_models_and_defaults(self):
        res = await make_service().get_models()
        self.assertEqual(set(res["free_models"]), {SUPER, LIGHTNING})
        self.assertEqual(res["defaults"]["quick_think_llm"], LIGHTNING)


if __name__ == "__main__":
    unittest.main()
