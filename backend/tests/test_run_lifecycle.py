"""Admission, the daily limit, refunds and failure records (#11, #12, #14, #15)."""

import asyncio
import unittest

from fastapi import HTTPException

from app.database.repositories.usage_repo import utc_today
from tests.fakes import FakeTrading, make_service

USER = "11111111-1111-1111-1111-111111111111"


async def start(svc, **kw):
    return await svc.start_analysis(user_id=USER, ticker="AAPL", models={}, **kw)


async def run_queued(svc):
    for job in list(svc.queue.jobs):
        await job.task()
    await asyncio.sleep(0.05)  # let thread-dispatched events land


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_active_run_per_user(self):
        svc = make_service()
        await start(svc)
        with self.assertRaises(HTTPException) as ctx:
            await start(svc)
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_daily_limit(self):
        svc = make_service(max_active_runs_per_user=5, free_daily_limit=2)
        await start(svc)
        await start(svc)
        with self.assertRaises(HTTPException) as ctx:
            await start(svc)
        self.assertEqual(ctx.exception.status_code, 429)
        # The rejected request does not hold a run slot.
        self.assertEqual(svc._active_by_user[USER], 2)

    async def test_usage_check_failure_refuses_the_run(self):
        svc = make_service()
        svc.usage_repo.fail_claims = True
        with self.assertRaises(HTTPException) as ctx:
            await start(svc)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(svc._active_by_user, {})

    async def test_failed_insert_gives_the_run_back(self):
        svc = make_service()
        svc.analysis_repo.fail_insert = True
        with self.assertRaises(HTTPException):
            await start(svc)
        self.assertEqual(svc.usage_repo.refunds, [(USER, utc_today())])
        self.assertEqual(svc._active_by_user, {})

    async def test_free_plan_is_shallow_only(self):
        svc = make_service()
        with self.assertRaises(HTTPException) as ctx:
            await start(svc, research_depth="deep", max_debate_rounds=3, max_risk_discuss_rounds=3)
        self.assertEqual(ctx.exception.status_code, 403)
        pro = make_service(plan="pro")
        await start(pro, research_depth="deep", max_debate_rounds=3, max_risk_discuss_rounds=3)

    async def test_pro_runs_are_counted_without_a_limit(self):
        svc = make_service(plan="pro", max_active_runs_per_user=10, free_daily_limit=1)
        for _ in range(3):
            await start(svc)
        self.assertEqual(svc.usage_repo.counts[(USER, utc_today())], 3)
        usage = await svc.get_usage(USER)
        self.assertEqual((usage["daily_limit"], usage["remaining"], usage["used_today"]), (None, None, 3))

    async def test_unknown_model_rejected(self):
        svc = make_service()
        with self.assertRaises(HTTPException) as ctx:
            await svc.start_analysis(user_id=USER, ticker="AAPL", models={"technical": "made-up-model"})
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_form_fields_are_stored(self):
        svc = make_service()
        job = await start(svc, market="India", investment_horizon="Long Term", notes="Already own some")
        row = svc.analysis_repo.rows[job["job_id"]]
        self.assertEqual((row["market"], row["investment_horizon"], row["notes"]), ("India", "Long Term", "Already own some"))
        self.assertEqual(row["usage_date"], utc_today())


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_run_records_reason_and_refunds(self):
        svc = make_service(trading=FakeTrading(error=Exception("Error code: 429 rate limit")))
        job = await start(svc)
        await run_queued(svc)
        row = svc.analysis_repo.rows[job["job_id"]]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "rate_limited")
        self.assertNotIn("429", row["error_message"])
        self.assertEqual(row["failed_stage"], "technical")
        self.assertTrue(row["usage_refunded"])
        self.assertEqual(row["input_tokens"], 7)
        self.assertEqual(svc.usage_repo.counts[(USER, utc_today())], 0)
        self.assertEqual(svc._active_by_user, {})
        statuses = [(e["agent"], e["status"]) for e in svc.event_repo.rows]
        self.assertIn(("system", "failed"), statuses)
        # Run events are labelled as the system, never as an agent.
        self.assertNotIn(("bull", "running"), statuses)

    async def test_live_events_written_during_the_run(self):
        svc = make_service(trading=FakeTrading(error=Exception("stop after the analyst")))
        job = await start(svc)
        await run_queued(svc)
        # The stream reads events in timestamp order (taken when each step ended).
        events = [(e["agent"], e["status"]) for e in await svc.event_repo.get_by_analysis_id(job["job_id"])]
        self.assertEqual(events[:3], [("system", "running"), ("technical", "running"), ("technical", "completed")])

    async def test_event_insert_retried_after_a_socket_error(self):
        svc = make_service()
        real_insert = svc.event_repo.insert
        failures = [BlockingIOError(35, "Resource temporarily unavailable")]

        async def flaky(row):
            if failures:
                raise failures.pop()
            await real_insert(row)

        svc.event_repo.insert = flaky
        await svc._emit_event("job-1", "system", "running", "Starting", 0.0)
        self.assertEqual(len(svc.event_repo.rows), 1)


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupted_runs_failed_and_refunded(self):
        from types import SimpleNamespace

        svc = make_service()
        svc.analysis_repo.rows = {
            "a": {"id": "a", "user_id": USER, "status": "running", "usage_date": "2026-12-06", "usage_refunded": False},
            "b": {"id": "b", "user_id": USER, "status": "pending", "usage_date": None, "usage_refunded": False},
        }

        class Table:
            def select(self, *_):
                return self

            def in_(self, *_):
                return self

            def execute(self_inner):
                rows = [r for r in svc.analysis_repo.rows.values() if r["status"] in ("pending", "running")]
                return SimpleNamespace(data=rows)

        svc.analysis_repo._table = Table()
        self.assertEqual(await svc.recover_interrupted_runs(), 2)
        self.assertEqual(svc.analysis_repo.rows["a"]["status"], "failed")
        self.assertEqual(svc.analysis_repo.rows["a"]["error_code"], "interrupted")
        self.assertTrue(svc.analysis_repo.rows["a"]["usage_refunded"])
        self.assertFalse(svc.analysis_repo.rows["b"]["usage_refunded"])
        self.assertEqual(svc.usage_repo.refunds, [(USER, "2026-12-06")])


if __name__ == "__main__":
    unittest.main()
