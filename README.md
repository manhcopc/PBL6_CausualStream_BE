# CausalStream Backend

FastAPI service that owns sessions, caption history, the public REST API and the WebSocket gateway to the AI service. This directory is an independent repository.

Deployment on Render with Supabase: [DEPLOY_RENDER_SUPABASE.md](DEPLOY_RENDER_SUPABASE.md).
Connect Render to AI on a Mac with Cloudflare Tunnel: [DEPLOY_AI_CLOUDFLARE.md](DEPLOY_AI_CLOUDFLARE.md).

## Run locally

Requirements: Python 3.11+ and a running AI service for LIVE mode. From this directory:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
cp .env.example .env
alembic upgrade head
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Set `AI_SERVICE_URL`, `DATABASE_URL` and `CORS_ALLOWED_ORIGINS` in `.env` for the deployment. `AI_SERVICE_URL` should be an internal address reachable only by the Backend. The frontend uses the Backend origin as `VITE_API_BASE_URL`. DEMO sessions can run without a real model; LIVE sessions require an available AI service.

`GET /api/v1/models` forwards the seven-model catalog from AI Service and attaches the dated, one-off CPU/MPS latency measurements documented in [`docs/model_latency_benchmark_2026-11-26.md`](docs/model_latency_benchmark_2026-11-26.md). These benchmark values are separate from LIVE session metrics and are not accuracy scores. A LIVE `POST /api/v1/sessions` includes `model_id`; Backend saves the chosen model and frame interval. `MODEL_BUSY` (409) means another model has active LIVE sessions. PBL6 events (`micro_step`, `scene_popup`, `chapter_summary`) are forwarded over the WebSocket and saved in the caption event ledger with `event_type` and `event_payload`. Session deletion persists any final chapter returned by AI Service. Run `alembic upgrade head` on existing databases before starting the updated service.

Session routes require a Supabase Auth bearer token by default and only expose sessions owned by that user. Set `SUPABASE_URL` and `SUPABASE_PUBLISHABLE_KEY` on Render, then run `alembic upgrade head` before serving traffic. Browser WebSockets send the same access token through the `causalstream` subprotocol. `AUTH_MODE=disabled` is for isolated local development only. AI session state is reconciled with the database every minute; final AI events that could not be retrieved immediately remain pending and are retried. The catalog also forwards evaluation snapshots found in the PBL6 model manifest; missing evaluations remain empty.

Windows PowerShell setup from this Backend repository:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
alembic upgrade head
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

When the AI Service has `PERSON_DETECTOR_PATH` configured, the LIVE WebSocket forwards an `observation` message containing normalized person boxes before the frame's `caption` or `no_event` result. The observation is transient and is not stored as a caption. A Full075 caption is stored as `EMIT` with its tracked subject ID and generation; these fields are also returned by caption history. Run `alembic upgrade head` to add the nullable subject fields to existing databases. Older scene captions and DEMO events have no tracked subject.

API documentation: `http://127.0.0.1:8000/docs`. Health endpoints: `/healthz` and `/readyz`.

## Verify

```bash
python -m pytest -q
python -m ruff check app tests
```

The integration test requiring already running services is skipped unless `RUN_E2E_SERVICES=1`. Alembic migrations are included. Local databases, virtual environments, caches and `.env` are excluded from Git and Docker build context.
