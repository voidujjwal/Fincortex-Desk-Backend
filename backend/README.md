# FinCortex Desk backend

FastAPI service that runs the TradingAgents graph for the web app, stores
results in Supabase, and streams each agent's progress to the browser.

## Python environment

The virtualenv lives at `TradingAgents/tradingagents/` (inside the package
folder, next to the source). That location is historical: it is git-ignored
and everything below assumes it, so it has been left in place. Moving it
means recreating it (virtualenvs are not relocatable) and updating these
commands and `.claude/launch.json`.

All commands run from `TradingAgents/backend`:

```bash
PYTHONPATH=.:.. ../tradingagents/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## Configuration

Settings are read from `TradingAgents/.env`, then `TradingAgents/backend/.env`
(the backend file wins). See `app/config/settings.py` for every option.

| Variable | Default | What it does |
|---|---|---|
| `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY` | required | Database and auth |
| `CORS_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000` | Browser origins allowed to call the API. Set it to the deployed frontend's URL in production. |
| `ANALYSIS_TIMEOUT_SECONDS` | `900` | A run still going after this is stopped at its next step |
| `MAX_CONCURRENT_RUNS` | `2` | Graph runs at once; others wait their turn |
| `MAX_ACTIVE_RUNS_PER_USER` | `1` | Runs one user may have waiting or running |
| `FREE_DAILY_LIMIT` | `4` | Runs per UTC day on the Free plan |
| `NEWS_MANUAL_REFRESH_SECONDS` | `300` | How often one user may force a news refresh |
| Model provider keys | | `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `XAI_API_KEY`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY` |

## Database

Migrations live in the frontend repository under `supabase/migrations/`. The
backend expects `20261207090000_run_tracking_and_usage.sql` to be applied:
it adds the run-tracking columns and the `claim_daily_run` /
`refund_daily_run` functions the daily limit uses.

## Tests

```bash
PYTHONPATH=.:.. ../tradingagents/bin/python -m unittest discover -s tests -t .
```

The tests use in-memory fakes and make no network calls.

## Health

- `GET /health/live`: the process is up.
- `GET /health`: ready to serve. Returns 503 when Supabase does not answer or
  no model provider key is configured. Model providers are not called.

Every response carries an `X-Request-ID` header, and every log line written
while handling that request starts with the same id.
