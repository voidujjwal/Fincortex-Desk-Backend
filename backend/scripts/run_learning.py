"""Score finished calls and store the agents' lessons, on demand.

The backend already does this every LEARNING_INTERVAL_HOURS; use this to run
a pass now or to preview one.

Preview (default): looks up each ready call's outcome. No model calls,
nothing written:

    cd backend
    PYTHONPATH=.:.. ../tradingagents/bin/python scripts/run_learning.py

Score for real (five model calls per call):

    PYTHONPATH=.:.. ../tradingagents/bin/python scripts/run_learning.py --apply --limit 3
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.config.settings import get_settings  # noqa: E402
from app.database import get_supabase_client  # noqa: E402
from app.database.repositories.lesson_repo import LessonRepository  # noqa: E402
from app.services.learning_service import LearningService  # noqa: E402
from app.services.analysis_service import AnalysisService  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="call the models and write lessons")
    parser.add_argument("--limit", type=int, default=None, help="calls to score (default LEARNING_BATCH_SIZE)")
    args = parser.parse_args()

    settings = get_settings()
    analysis = AnalysisService(settings=settings)
    service = LearningService(
        settings=settings,
        lesson_repo=LessonRepository(get_supabase_client(settings)),
        make_llm=lambda row: analysis.trading_service.review_llms(
            row.get("selected_models"), settings.learning_model
        ),
        hydrate=analysis.learning_inputs,
    )
    result = await service.run_pass(limit=args.limit, dry_run=not args.apply)
    print(json.dumps(result, indent=2, default=str))
    if not args.apply:
        print("\nPreview only. Re-run with --apply to write lessons.")


if __name__ == "__main__":
    asyncio.run(main())
