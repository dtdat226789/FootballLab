# Football Data Analysis

> An end-to-end platform that ingests football data from Football Charts, loads it into PostgreSQL, produces analysis reports and ML predictions, and serves everything through a FastAPI backend and a React SPA.

**93 leagues** are configured. The `premier` league is committed as sample raw data, so the database can be rebuilt locally without spending upstream API quota.

## Contents

- [Overview](#overview)
- [Requirements](#requirements)
- [Quickstart](#quickstart)
- [Configuration](#configuration)
- [Repository layout](#repository-layout)
- [Data pipeline](#data-pipeline)
- [REST API](#rest-api)
- [Machine learning](#machine-learning)
- [Frontend](#frontend)
- [Production](#production)
- [Daily refresh](#daily-refresh)
- [Testing](#testing)
- [CI and release](#ci-and-release)
- [Notes](#notes)

## Overview

The system is a unidirectional pipeline: each stage writes artifacts that the next stage consumes.

| Stage | Implementation | Output |
| --- | --- | --- |
| **Ingest** | `backend/scripts/collect_raw_data.py`, `fetch_fixtures.py`, `fetch_fixture_details.py` | Raw JSON per league/season under `data/raw/` |
| **Load** | `sql/` + ordered ETL in `backend/scripts/etl_*.py` | Read-only analytics database in PostgreSQL |
| **Validate** | `validate_db.py`, `validate_raw_to_db.py`, `validation_baseline.py` | Reconciliation and regression reports in `data/validation/` |
| **Analyse** | `run_analysis.py` (modules 0–7) | JSON reports and PNG charts under `data/analysis/<league>/` |
| **Model** | `ml/` | Leakage-safe match-result classifier and prediction artifacts |
| **Serve** | `backend/apps/`, `frontend/`, Cloudflare `worker/` | Versioned REST API and SPA |

Two important boundaries:

- **Read-only serving:** API requests never write to PostgreSQL; each request opens a cursor in a read-only transaction and rolls back before closing.
- **Pre-match features only:** a match never observes its own result or a later result. See [Machine learning](#machine-learning).

## Requirements

- Python 3.11+ (CI and Docker use 3.12)
- Node.js 24 for the frontend toolchain (CI pins 24)
- PostgreSQL 14+ (CI uses 16)
- `FOOTBALL_CHARTS_API_KEY` — only needed for live ingestion; the committed `premier` sample works offline
- Optional on Windows: PowerShell for the scheduled-task installer described in [Daily refresh](#daily-refresh)

## Quickstart

```bash
python3 -m venv venv
source venv/bin/activate              # Windows: venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env                  # fill in DATABASE_URL; add the API key only for live collection
(cd frontend && npm install)

python3 backend/scripts/build_database.py
python3 backend/scripts/run_analysis.py --league premier
python3 backend/scripts/build_dashboard.py
```

Run the API and SPA in separate terminals:

```bash
uvicorn apps.main:app --reload --port 5173       # from backend/
cd frontend && npm run dev                       # serves on 5174, proxies /api and /health
```

- API docs: <http://localhost:5173/docs>
- Frontend: <http://localhost:5174>
- Health: `GET /health` and `GET /api/v1/health`

For local development without a Worker, set `ALLOW_INSECURE_API=1` in `.env` to opt out of the fail-closed secret check. Never set it in production.

## Configuration

Values are read from the environment, or from `.env` via `python-dotenv`.

| Variable | Required | Purpose |
| --- | --- | --- |
| `FOOTBALL_CHARTS_API_KEY` | live ingest | Upstream API key; the free tier exposes only the current and previous season. |
| `DATABASE_URL` | yes | PostgreSQL DSN. |
| `FETCH_DELAY_SECONDS` | no | Delay between upstream requests in the fetch scripts. |
| `WORKER_SHARED_SECRET` | production | Secret the Worker sends as `X-Worker-Secret`; direct origin requests are rejected without it. |
| `API_RATE_LIMIT_PER_MINUTE` | no | In-process fallback limiter; the Cloudflare edge limiter is primary. |
| `DISABLE_DOCS` | production | Set to `1` to disable `/docs`, `/redoc` and `/openapi.json`. |
| `ALLOW_INSECURE_API` | local only | Explicit opt-out of the fail-closed secret check. Never set in production. |

Worker-side configuration is **not** in the backend `.env`: `BACKEND_URL`, `BACKEND_SHARED_SECRET` (a Wrangler secret) and `ALLOW_NO_RATE_LIMITER` (local `wrangler dev` only) live in `wrangler.jsonc` / Wrangler. The frontend reads `API_PORT` from `frontend/.env` (default `5173`), the port its Vite dev server proxies to.

## Repository layout

| Path | Contents |
| --- | --- |
| `backend/apps/` | FastAPI app: routers, dependencies, security, ratings and projections |
| `backend/scripts/` | Ingest, ETL, migration, validation and analysis scripts |
| `backend/tests/` | Backend and pipeline tests (pytest) |
| `ml/` | Dataset building, feature engineering, training, evaluation and prediction |
| `frontend/` | React + Vite SPA with i18n and vitest |
| `worker/` | Cloudflare Worker: secret injection, security headers and rate limiting |
| `data/` | Committed raw samples and catalogs; generated analysis and validation reports |
| `sql/` | Schema DDL and migrations |
| `scripts/` | Daily refresh, ML artifact generation and Windows task installers |

## Data pipeline

### Build the database

Schema setup is idempotent and runs on every build. `sql/01_registry.sql`, `02_identity.sql`, `04_matches_standings.sql` and `06_index_tuning.sql` are recorded as migration `0001_baseline`; later `sql/migrations/*.sql` files are applied exactly once (the directory currently contains only `.gitkeep`). ETL validation, raw-to-DB reconciliation and index tuning run after schema setup.

```bash
python3 backend/scripts/build_database.py                    # migrate + raw -> PostgreSQL (default: premier)
python3 backend/scripts/build_database.py --league premier   # explicit league
python3 backend/scripts/build_database.py --reset-local      # destructive, local DSNs only
python3 backend/scripts/build_all_leagues.py                 # DB + analysis for every league
python3 backend/scripts/build_dashboard.py                   # all-league HTML dashboard
```

- `sql/00_reset.sql` is destructive and opt-in. `--reset-local` drops and recreates the schema, clears `schema_migrations` so the baseline replays, and refuses any DSN whose host is not `localhost`, `127.0.0.1` or `[::1]`. `--skip-reset` is a deprecated no-op.
- `build_all_leagues.py` chains `build_database.py` and `run_analysis.py` only; the dashboard is a separate stage. It accepts repeatable `--league` plus `--db-only`, `--analysis-only`, `--include-empty` and `--reset-local`. Each league runs in its own subprocess.
- `build_dashboard.py` includes every configured league by default, including leagues with no reports, and accepts `--league`, `--out-dir` and `--analysis-dir`.

### Ingest live data

These steps spend API quota and are unnecessary for the offline sample workflow.

```bash
python3 backend/scripts/build_league_config.py
python3 backend/scripts/collect_raw_data.py --league premier --overwrite --delay 0.5
python3 backend/scripts/fetch_fixtures.py --league premier germany1 --overwrite --delay 3
python3 backend/scripts/fetch_fixture_details.py --overwrite --delay 0.5
python3 backend/scripts/validate_raw_data.py --league premier --season 2026-2027
```

- `build_league_config.py` probes every declared season per league and selects the newest season with a plausible team count (8–30, with `germany1` pinned to 18).
- `collect_raw_data.py` accepts repeatable `--season` and `--view` (`classic`, `luck`, `goals`) in addition to `--league`, `--overwrite` and `--delay`. `collect_all_leagues.py` applies the same options across the catalog and adds `--active-only`, `--include-empty` and history backfill flags.
- `validate_raw_data.py` takes one `--league` and repeatable `--season` values. The daily refresh loops over leagues, archives each report under `data/validation/by-league/`, and applies `validation_baseline.py` to separate new regressions from the known backlog.
- `fetch_fixtures.py` stores the upstream `model_predictions` block (`dc_v2`, `dc_base`) in `data/raw/fixtures/<league>.json`. It accepts repeatable `--league` plus `--overwrite`, `--delay` and `--catalog`.
- `fetch_fixture_details.py` writes pruned per-match files under `data/raw/fixtures/details/`; only the fields in `KEPT_FIELDS` are retained, so predictions live in the fixture lists, not in match details.

### Analysis modules

`run_analysis.py` executes the Common Data Analysis Framework in dependency order, writing to `data/analysis/<league>/`:

| # | Stem | Report |
| --- | --- | --- |
| 0 | `database_profile` | Database profile |
| 1 | `matches_analysis` | Match outcomes |
| 2 | `goals_analysis` | Goal analysis |
| 3 | `teams_analysis` | Team analysis |
| 4 | `season_trends` | Season trends |
| 5 | `scoreline_analysis` | Scoreline analysis |
| 6 | `relationships` | Relationships |
| 7 | `findings` | Consolidated findings |

Use `--league`, `--out-dir`, `--only` and `--skip` to scope a run, for example `--skip relationships`. Each module is a separate subprocess, so one failure does not stop the rest; the exit code is non-zero if any module failed or the selection was empty.

### Change detection

```bash
python3 backend/scripts/compare_row_counts.py --snapshot PATH
python3 backend/scripts/compare_row_counts.py --before A --after B
```

The first form records row counts for every known table; the second fails if any table lost rows. The publish/rollback path in `.github/workflows/daily-refresh.yml` takes snapshots around the Neon dump/restore so a partial publish triggers rollback instead of silent data loss.

## REST API

The app is created in `backend/apps/main.py` (`uvicorn apps.main:app`). All 32 routes are `GET`, and all database access is read-only.

| Route | Purpose |
| --- | --- |
| `GET /health`, `GET /api/v1/health` | Status, default league and module names |
| `GET /api/v1/meta`, `/api/v1/leagues`, `/api/v1/leagues/{league}`, `/api/v1/leagues/{league}/seasons` | Catalog and league metadata |
| `GET /api/v1/leagues/{league}/standings` | Standings (`classic`, `luck`, `goals`) |
| `GET /api/v1/leagues/{league}/matches`, `GET /api/v1/matches/recent`, `GET /api/v1/matches/{api_id}`, `/api/v1/matches/{api_id}/insights` | Match listings, detail and model insights |
| `GET /api/v1/teams`, `/api/v1/teams/{slug}` (+ `/matches`, `/form`, `/standings`, `/stats`) | Team listings, detail, form and stats |
| `GET /api/v1/fixtures`, `/api/v1/fixtures/{league}`, `/api/v1/fixtures/{league}/{match_id}` | Upcoming fixtures, predictability and projections |
| `GET /api/v1/dashboard` | Aggregate landing-page payload |
| `GET /api/v1/teams/{slug}/kpi`, `GET /api/v1/club-analysis` | Team KPI and club dashboards |

Analysis reports are served under `/api/v1/analysis/{league}`, with `/charts`, `/charts/{chart}` and `/{module}` subpaths. Unprefixed aliases `/leagues`, `/leagues/{league}/analysis`, `/leagues/{league}/analysis/{module}`, `/leagues/{league}/charts` and `/leagues/{league}/charts/{chart}` are kept for backward compatibility with the original single-file API.

Notes:

- `/health` is exempt from the secret check and backend limiter (the Worker still rate-limits it at the edge). It is the Render and Docker health-check path.
- `/api/v1/meta` reports `database.reachable: false` instead of failing when PostgreSQL is unavailable; other routes return `503 {"detail": "database unavailable"}` when `DATABASE_URL` is missing. Fixture detail falls back to file-only data on DB errors.
- KPI and club-analysis values are goals-based proxies; no xG or shot-level data is collected for these endpoints. Rankings use `backend/apps/rating.py` (PPG 0.35, GD/game 0.25, xPts/game 0.25, last-5 rate 0.15).

## Machine learning

See [`ml/README.md`](ml/README.md) for the full contract.

```bash
python3 ml/build_dataset.py                      # materialise + validate the dataset
python3 ml/train.py                              # fit candidates and select a model
python3 ml/evaluate.py                           # holdout-season report
python3 ml/predict.py --features rows.json       # score hand-built rows
python3 ml/predict.py --league premier           # score upcoming fixtures
python3 -m ml.backfill_predictions               # build the prediction artifact
python3 ml/sql_check.py                          # cross-check dataset against PostgreSQL
python3 -m ml.contract                           # regenerate JSON Schemas
bash scripts/generate_ml_artifacts.sh            # dataset -> train -> gated evaluate -> backfill -> check
bash scripts/check_build_artifacts.sh            # verify files required by the Docker image
```

**Feature contract.** `FEATURE_VERSION` is `1.1.0`: 11 context fields plus 23 features covering last-5 form, home/away venue history, running-table position and points, and rest days. Only the three rest-day fields may be `null`. Features are rebuilt from PostgreSQL only — the `standings` table is never used because it is a final-season snapshot. Matches are replayed per season in `(match_date, kickoff_time, api_id)` order; matches sharing a date and kickoff are scored as a group and their results applied afterwards. Earlier same-day finished matches are observable; simultaneous matches are not. Validation enforces fixed schema/order, uniqueness, null policy, ranges, score/label consistency and chronological order.

**Splits.** Train: `2020-2021` … `2024-2025` (1,900 rows). Holdout: `2025-2026` (380 rows), never used for training or selection. The dev split trains on `2020-2021` … `2023-2024` and validates on `2024-2025`. Splits are by season, never by row.

**Promotion gates.** Candidates are logistic regression and histogram gradient boosting (both seeded at 42). A candidate is eligible only if it beats the dummy majority baseline on *both* dev log-loss and dev accuracy; the eligible candidate with the lowest dev log-loss wins. `evaluate.py --enforce-baseline` then vetoes any holdout accuracy or log-loss regression. `scripts/generate_ml_artifacts.sh` retrains with `--force-baseline` and re-evaluates when the veto fires.

> **Current model:** `match_result_majority-v1.1.0` (a `DummyClassifier`, `selected_by: forced_baseline`). It always predicts `HOME_WIN`: holdout accuracy `0.4263`, macro-F1 `0.1993`, log-loss `1.0861`, with zero recall for draws and away wins. Passing the gate means "not worse than the baseline", not predictive skill. Backfilled predictions are badged `majority baseline`; their confidence is a class frequency, not a forecast.

Artifacts live under `ml/datasets/` (`match_result_dataset.json`, `split_manifest.json`, `validation_report.json`, `match_predictions.json`) and `ml/models/` (`*.joblib`, `*.meta.json`, `selected_model.json`, `evaluation_report.json`). They are gitignored, so CI, daily refresh and backend deploys regenerate them; `check_build_artifacts.sh` verifies them before publishing. Committed JSON Schemas under `ml/contract/schemas/` can be regenerated with `python3 -m ml.contract`.

> Fixture pages show upstream Football Charts predictions (`dc_v2`, `dc_base`; `backend/apps/projections.py` derives additional Dixon–Coles projections). The local classifier only powers match-detail insights. These are separate models and are not comparable as one.

## Frontend

React 18 + Vite SPA. Routes: `/` (dashboard), `/leagues`, `/leagues/:slug`, `/teams`, `/teams/:slug`, `/teams/:slug/kpi`, `/matches`, `/match/:id`, `/fixture/:league/*`, `/club-analysis`; unknown paths redirect to `/`.

```bash
cd frontend
npm run dev        # dev server on 5174
npm run build      # production build into dist/
npm run preview    # serve the production build
npm run check      # lint + typecheck + test
```

The app ships English/Vietnamese catalogues with a language and IANA time-zone picker persisted to `localStorage`; UTC kickoffs are converted in the browser and filters are stored in the URL. The API client uses `/api/v1` with a 15-second timeout, cancellation, a bounded 5-minute cache and translated status errors.

## Production

### Secrets, headers and rate limiting

Generate one value and install it in both places:

```bash
openssl rand -hex 32
```

1. Render service → Environment: set `WORKER_SHARED_SECRET` to that value, plus `DISABLE_DOCS=1` and `API_RATE_LIMIT_PER_MINUTE=120`.
2. Cloudflare Worker: set the same value with `npx wrangler@4.165.0 secret put BACKEND_SHARED_SECRET --name football-web`. The Worker strips a client-supplied secret before injecting its own as `X-Worker-Secret`, so a direct request cannot impersonate it. `deploy-web.yml` fails fast when the secret is missing.
3. Edge rate limiting is version-controlled in `wrangler.jsonc` (`ratelimits` binding `API_RATE_LIMITER`): 120 requests per 60 seconds per client IP per Cloudflare location for `/api/*` and `/health`, returning `429` with `Retry-After: 60`. Static assets are unlimited; the backend limiter is the second line of defence and keys only on `X-Worker-Client-IP` (client-supplied `CF-Connecting-IP` and `X-Forwarded-For` are ignored).

The Worker adds CSP, HSTS, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy` and `Permissions-Policy` to API and static responses. Protected backend paths are `/api*`, `/leagues*` and the docs paths; if `WORKER_SHARED_SECRET` is missing the API returns `503` instead of serving unauthenticated data, and mismatches return `403`.

`render.yaml` deploys `docker.io/tdat48/football_data_analysis:latest` as a free web service with `DATABASE_URL` and `WORKER_SHARED_SECRET` marked `sync: false` and `healthCheckPath: /health`. The Docker image is based on `python:3.12.11-slim-bookworm`, runs as an unprivileged user, listens on `${PORT:-8000}` and sets `DISABLE_DOCS=1` plus a 120/min backend limiter.

### Credential rotation

> A `.env` that has been world-readable (mode `777` on a WSL mount, for example) is an exposure. Rotation is an operator action — code cannot revoke credentials.

1. **Football Charts API key** — revoke/issue a key in the provider dashboard, update the `FOOTBALL_CHARTS_API_KEY` GitHub Actions secret and local `.env`, then re-run the preflight in `daily-refresh.yml`.
2. **Database password** — rotate the password on the Neon role, update `NEON_DATABASE_URL` in GitHub Actions and the backend's `DATABASE_URL`, then restart the backend. `daily-refresh.yml` builds against a separate local database, so rotation does not affect its rebuild.
3. **Worker/backend secret** — generate a new `openssl rand -hex 32` value, set `WORKER_SHARED_SECRET` in Render and `BACKEND_SHARED_SECRET` in Wrangler together, then redeploy both.
4. Keep `.env` at mode `600` (use `icacls` on Windows if the mount ignores `chmod`), never commit it, and verify with `git check-ignore -v .env`. On a 9p/DrvFs mount use `icacls.exe`; confirm Git does not track it with `git ls-files --error-unmatch .env` (which should fail).

## Daily refresh

```bash
bash scripts/refresh_data.sh [--dry-run] [--force]
```

Eight stages, in order: collect raw (active seasons), backfill missing history (up to 8 older seasons), fetch fixtures, fetch fixture details, validate raw (per league), build database + analysis (all leagues), build dashboard, generate ML artifacts. The script runs at most once per calendar day (a stamp file records the last fully successful run) and `--force` overrides the stamp. Stages fail soft: a failure is logged and the next stage still runs, but no stamp is written, so the next trigger retries. It never touches git.

**GitHub Actions is the only scheduled publisher to Neon/Render** (`daily-refresh.yml`, daily 18:00 UTC / 01:00 ICT, or manual `workflow_dispatch` with `force`). The Windows task is intentionally not scheduled: it only wrote to local Postgres and doubled upstream API load. For local data, run the script manually.

- CI restores the `raw-data` artifact from the last *successful* run before refreshing and uploads it after, so collection is incremental instead of refetching 93 leagues from zero.
- Each stage appends its result to `logs/.stage_results.tsv`; the final `logs/refresh_summary.json` is written once at the end.
- CI refuses to publish or deploy unless every stage reports `ok`, so a late failure cannot be masked by a successful database line.
- A completeness report (`logs/collection_report.json`) records which leagues/seasons are present before publish.
- Publish row-count guard is split: **core** tables (`matches`, `teams`, `standings`, leagues/seasons/aliases, predictions) block on any row loss; **tail/derived** tables (`raw_payloads`, `goal_timing`, projections, `track_*`) warn but do not block. `compare_row_counts.py` prints the delta and kind.
- Publish diagnostics (`publish-diagnostics` artifact: publish log + before/local/after count snapshots) are uploaded on every publish attempt; failures are surfaced as `::error` annotations.
- The validator exits non-zero on errors, but the known backlog is tracked in `logs/.validation_baseline.json` and accepted signatures in `data/validation/known_issues.json`: unknown signatures (new codes, or new matches in already-known seasons) or unreadable reports fail; a known code in a brand-new season is recorded, not blocking. A clean CI checkout records counts rather than blocking on historical issues. Known-upstream-bad backfill seasons can be excluded explicitly (`--exclude-season league:season`).
- `deploy-backend.yml` and `daily-refresh.yml` tag the running `latest` image as `previous`, poll `/health` after the Render deploy hook, and restore `previous` to `latest` plus re-trigger the hook if the new image never becomes healthy.
- `/health` and `/api/v1/health` expose `latest_match_date` so staleness is observable.
- On Windows, `scripts/install_task.ps1` can register a local refresh task, but the project default is no scheduled local task; `scripts/uninstall_task.ps1` removes it.

## Testing

```bash
python3 -m pytest -q                 # ~800 backend and pipeline tests
npm test --prefix worker             # node:test
cd frontend && npm test              # vitest
cd frontend && npm run check         # lint + typecheck + test
```

- 101 backend tests call the live Football Charts API and are **skipped unless `FOOTBALL_CHARTS_API_KEY` is set**, so `pytest` works offline and in CI without spending quota.
- Dashboard, KPI and match-insights API tests skip when PostgreSQL is unreachable; other database-backed tests expect a built database (`build_database.py` first).
- `pyproject.toml` sets `pythonpath = ["backend", "."]` so `ml/` can import `backend/` by path.

## CI and release

| Workflow | Trigger | Job |
| --- | --- | --- |
| `ci.yml` | every push and pull request | **backend** (Python 3.12, PostgreSQL 16, ruff, DB build from the committed sample, gated ML artifacts, pytest with an empty API key); **worker** (Node 24, `npm test`); **frontend** (Node 24, `npm ci`, lint, typecheck, test, build) |
| `deploy-web.yml` | `main` pushes touching `frontend/**`, `worker/**`, `wrangler.jsonc` or the workflow | Build and deploy the SPA + Worker to Cloudflare with Wrangler `4.165.0` |
| `deploy-backend.yml` | `main` pushes touching backend/ML/SQL/Docker/dependencies | Lint, DB build, ML artifacts, tests, collect fixtures, build/push image, redeploy Render, health check and rollback |
| `daily-refresh.yml` | daily at 18:00 UTC (01:00 ICT) or manual | Local build + tests, eight-stage refresh (incl. backfill), raw-data artifact cache, Neon publish with rollback + diagnostics, image build, Render redeploy, freshness check |

Release checklist:

```bash
cd frontend && npm ci && npm run check && npm run build && cd ..
ruff check . && python3 -m pytest -q
npm test --prefix worker
npx wrangler@4.165.0 deploy --dry-run
git check-ignore -v .env
bash scripts/check_build_artifacts.sh
```

The Wrangler dry run needs no credentials and validates the Worker bundle, including the rate-limit binding. Before pushing, check the production build (`npm run preview` in `frontend/`, with the API on `API_PORT`) at desktop and mobile widths: dashboard, matches, league, team, match and fixture pages, keyboard focus/skip links and reduced-motion behaviour. A push to `main` triggers `deploy-web.yml` for the SPA + Worker; `daily-refresh.yml` owns data rebuilds, the backend image and the Render deploy hook.

### Lint

```bash
ruff check .                         # backend / ml / scripts
cd frontend && npm run lint          # eslint
cd frontend && npm run typecheck     # tsc -p jsconfig.json
```

Ruff is configured in `pyproject.toml` with bug-finding rules only (pyflakes, bugbear, datetimez, statements, unused arguments); stylistic families were dropped. `E501` is off: line length is left to review.

## Notes

- `data/analysis/**`, `data/validation/**`, `data/raw/fixtures/**`, `logs/**` and ML datasets/models are generated and gitignored. Reports store repo-relative paths so they stay portable.
- Model artifacts are regenerated on every image build; stale `v1.0.0` metadata in `ml/models/` is superseded by `selected_model.json`.
- The `venv/` checked out on Windows (`venv\Scripts`) cannot be used from WSL; `refresh_data.sh` uses the system `python3` instead.
