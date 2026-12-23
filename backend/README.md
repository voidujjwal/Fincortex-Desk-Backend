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

## Self-learning

Twenty trading days after a completed analysis, the backend judges the call
against what the stock actually did and has the deciding agents (bull, bear,
research manager, trader, portfolio manager) review their own reasoning. The
reviews are stored in `agent_lessons`. In that user's later runs, each of those
agents recalls the two most similar past lessons before it speaks. Lessons are
per user.

- A call is read as a position: long for BUY/OVERWEIGHT, short for
  SELL/UNDERWEIGHT, flat for HOLD. Entry is the close on the analysis date (or
  the last close before it), exit the close 20 trading days later. The
  market's move (SPY, or ^NSEI for `.NS`/`.BO` tickers) is given for context.
- Each scored call costs five model calls: the reviewer is the quick model the
  run used, or `LEARNING_MODEL`.
- The job runs at startup and every `LEARNING_INTERVAL_HOURS`, scoring up to
  `LEARNING_BATCH_SIZE` calls per pass. A call that fails
  `LEARNING_MAX_ATTEMPTS` times is marked `error` and skipped.
- `GET /api/learning` returns the signed-in user's hit rate, average position
  return and lesson count.

Requires `supabase/migrations/20261220120000_agent_lessons.sql` (frontend
repository). Until it is applied the job logs a warning and runs go on without
lessons.

| Variable | Default | What it does |
|---|---|---|
| `LEARNING_ENABLED` | `true` | Turn the job and recall off |
| `LEARNING_HOLDING_DAYS` | `20` | Trading days before a call is judged |
| `LEARNING_INTERVAL_HOURS` | `6` | Time between passes |
| `LEARNING_BATCH_SIZE` | `5` | Calls scored per pass |
| `LEARNING_MODEL` | (run's quick model) | Model that writes the reviews |
| `LEARNING_RECALL_LIMIT` | `200` | Newest lessons loaded into a run |

Run a pass by hand (preview first; `--apply` calls the models and writes):

```bash
PYTHONPATH=.:.. ../tradingagents/bin/python scripts/run_learning.py
PYTHONPATH=.:.. ../tradingagents/bin/python scripts/run_learning.py --apply --limit 3
```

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
