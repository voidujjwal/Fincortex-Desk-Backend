"""In-memory stand-ins for Supabase-backed pieces, for service tests."""

import asyncio
from types import SimpleNamespace

from app.config.settings import Settings
from app.services.analysis_service import AnalysisService


def make_settings(**overrides) -> Settings:
    base = dict(
        supabase_url="https://example.supabase.co",
        supabase_anon_key="anon",
        supabase_service_role_key="service",
        free_daily_limit=2,
        max_concurrent_runs=1,
        max_active_runs_per_user=1,
        analysis_timeout_seconds=5,
    )
    base.update(overrides)
    return Settings(_env_file=None, **base)


class FakeUsage:
    def __init__(self):
        self.counts: dict[tuple[str, str], int] = {}
        self.refunds: list[tuple[str, str]] = []
        self.fail_claims = False

    async def claim_run(self, user_id, limit):
        if self.fail_claims:
            raise RuntimeError("database down")
        from app.database.repositories.usage_repo import utc_today

        key = (user_id, utc_today())
        current = self.counts.get(key, 0)
        if limit is not None and current >= limit:
            return None
        self.counts[key] = current + 1
        return current + 1

    async def refund_run(self, user_id, day):
        self.refunds.append((user_id, day))
        key = (user_id, day)
        self.counts[key] = max(0, self.counts.get(key, 0) - 1)

    async def get_today_usage(self, user_id):
        from app.database.repositories.usage_repo import utc_today

        return self.counts.get((user_id, utc_today()), 0)


class FakeAnalyses:
    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.fail_insert = False

    async def insert(self, data):
        if self.fail_insert:
            raise RuntimeError("insert failed")
        self.rows[data["id"]] = dict(data)
        return data

    async def update(self, job_id, data):
        self.rows.setdefault(job_id, {}).update(data)
        return self.rows[job_id]

    async def get_by_job_id(self, job_id):
        return dict(self.rows[job_id]) if job_id in self.rows else None


class FakeEvents:
    def __init__(self):
        self.rows: list[dict] = []

    async def insert(self, row):
        self.rows.append({"id": len(self.rows) + 1, **row})

    async def get_by_analysis_id(self, job_id):
        return sorted((r for r in self.rows if r["analysis_id"] == job_id), key=lambda r: r["timestamp"])


class FakeQueue:
    def __init__(self):
        self.jobs = []

    async def enqueue(self, job):
        self.jobs.append(job)
        return job


class FakeTrading:
    """Stands in for TradingAgentsService."""

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.usage = ({"input_tokens": 7, "output_tokens": 3, "cost_usd": 0.0, "per_agent": {}}, {"technical": 1.0})

    def missing_api_keys(self, models):
        return []

    async def run_analysis(self, **kwargs):
        on_step = kwargs.get("on_step")
        if on_step:
            on_step("Market Analyst", {"messages": []})
            on_step("Market Analyst", {"market_report": "Uptrend."})
        await asyncio.sleep(0)
        if self.error:
            raise self.error
        return self.result

    def take_usage(self, job_id):
        return self.usage


def make_service(plan="free", trading=None, **settings) -> AnalysisService:
    svc = AnalysisService.__new__(AnalysisService)
    svc.settings = make_settings(**settings)
    svc.usage_repo = FakeUsage()
    svc.analysis_repo = FakeAnalyses()
    svc.event_repo = FakeEvents()
    svc.queue = FakeQueue()
    svc.trading_service = trading or FakeTrading()
    svc.news_service = SimpleNamespace(add_interest=_noop)
    svc._admit_lock = asyncio.Lock()
    svc._active_by_user = {}
    svc._run_slots = asyncio.Semaphore(svc.settings.max_concurrent_runs)

    async def _plan(user_id):
        return plan

    async def _profile(user_id, email=""):
        return None

    svc._get_user_plan = _plan
    svc._ensure_profile_exists = _profile
    return svc


async def _noop(*args, **kwargs):
    return None
