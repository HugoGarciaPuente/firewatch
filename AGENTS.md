# FireWatch AGENTS.md

## Project Structure Overview

```
firewatch/
├── .github/workflows/ci.yml   # ruff + pytest + PostGIS integration + 4 image builds; vX.Y.Z tags push to GHCR
├── .github/dependabot.yml     # Weekly pip/docker/actions bumps
├── Dockerfile                 # One Dockerfile, 4 targets: acquisition/processing/forecast/api
├── deploy/                    # Server kit: README (guide), server-setup/init-env/deploy/restore/offsite-backup.sh,
│                              # Caddyfile (HTTPS proxy) + backup.sh (pg_dump loop) for profile "production"
├── .dockerignore              # Keeps .env and tests out of the image
├── docker-compose.yml          # 7 services; each app service names its build target
├── .env.example                # Environment variables template
├── .gitignore                 # .env, caches, logs
├── pyproject.toml              # Python project config (setuptools + pytest)
├── requirements.txt            # Union for local installs (aggregates requirements/api.txt)
├── requirements/               # Per-tier dependency split, consumed by Dockerfile --target
│   ├── README.md               # Why the split exists, and what it does NOT buy
│   ├── base.txt                # Shared by all four tiers (python-dotenv only)
│   ├── acquisition.txt         # refresh  (no psycopg2, no fastapi)
│   ├── processing.txt          # processor + news (no fastapi)
│   ├── forecast.txt            # forecast worker (pandas/sklearn, no fastapi)
│   └── api.txt                 # api (psycopg2 + web stack; no Kafka, no httpx)
├── src/
│   ├── firewatch/              # Main Python package
│   │   ├── __init__.py
│   │   ├── config.py           # Settings: env vars + REGION_BBOXES
│   │   ├── heartbeat.py        # Worker heartbeat file + `python -m` healthcheck
│   │   ├── runner.py           # CLI: ingest / backfill / daily / process / news / forecast / ...
│   │   ├── db/
│   │   │   └── migrations.py   # Versioned schema (schema_migrations), provinces table, SQL helpers
│   │   ├── clients/            # External API clients (all outbound calls here)
│   │   │   ├── __init__.py
│   │   │   ├── firms.py        # NASA FIRMS API client
│   │   │   ├── weather.py      # Open-Meteo hourly series, cached per (0.25° cell, date)
│   │   │   ├── daily_weather.py # Open-Meteo daily archive + forecast for provinces
│   │   │   ├── effis.py        # EFFIS burnt areas (labels)
│   │   │   ├── news.py         # Google News RSS search (titles/links only), 429-aware
│   │   │   └── geocode.py      # Nominatim reverse geocoding, cached per exact point
│   │   ├── services/           # Business services
│   │   │   ├── __init__.py
│   │   │   ├── ingestion.py    # Kafka producer ingestion
│   │   │   ├── processing.py   # Kafka consumer -> PostGIS writer
│   │   │   ├── risk.py         # Detection score: logistic model evaluated with math
│   │   │   ├── detection_model.json # Coefficients exported by ml/detection.py
│   │   │   ├── news.py         # Fire episodes -> press matches (fire_news)
│   │   │   ├── labels.py       # confirmed_fires import
│   │   │   ├── provinces.py    # INE province catalogue and aliases
│   │   │   ├── panel.py        # Province-day panel for the ML model
│   │   │   └── forecast.py     # fire_predictions table + idempotent upsert
│   │   ├── ml/                 # ML pipeline (training dev-only; inference forecast tier)
│   │   │   ├── __init__.py
│   │   │   ├── features.py     # Lagged weather, seasonality, leakage guards
│   │   │   ├── metrics.py      # PR-AUC, Brier, ECE, precision@k, lift
│   │   │   ├── forecast.py     # Inference frame, artifact guard, raw/calibrated scores
│   │   │   ├── fwi.py          # Canadian FWI codes (Van Wagner 1987)
│   │   │   ├── detection.py    # Fits/exports the detection score (EFFIS labels)
│   │   │   └── train.py        # Temporal split, climatology/logistic/HGB
│   │   ├── api/                # FastAPI application
│   │   │   ├── __init__.py
│   │   │   ├── auth.py         # API key + signed, revocable session cookie
│   │   │   ├── auth_routes.py  # /auth/login, /auth/logout, login page
│   │   │   ├── ratelimit.py    # Login throttle: 5 attempts/min per client
│   │   │   ├── db.py           # connection(): timeouts, 503 on outage, always closes
│   │   │   ├── schemas.py      # Pydantic response models
│   │   │   ├── main.py         # FastAPI app, security headers/CSP, /static guard, /public
│   │   │   └── routes/         # Read-only API, one router per domain
│   │   │       ├── common.py   # READER_GUARDS, filters, shared columns
│   │   │       ├── meta.py     # /meta, /status
│   │   │       ├── events.py   # /fire/events, /events.csv, /dates, /stats
│   │   │       ├── news.py     # /fire/news
│   │   │       ├── forecast.py # /fire/forecast
│   │   │       └── statistics.py # /fire/provinces, locality/province stats
│   │   ├── public/             # The ONLY unauthenticated assets: login.js, fonts, favicon, 404.html
│   │   ├── static/             # Dashboard assets (session-guarded)
│   │   │   ├── index.html
│   │   │   ├── stats.html      # Statistics section (session-guarded)
│   │   │   ├── forecast.html   # Provincial forecast map (session-guarded)
│   │   │   ├── sources.html    # Sources, APIs and methodology (session-guarded)
│   │   │   ├── login.html      # Inline CSS; may load /public only, never /static
│   │   │   ├── common.js       # Shared FW helpers: formats, fetch, map, shell
│   │   │   ├── app.js
│   │   │   ├── stats.js
│   │   │   ├── forecast.js
│   │   │   ├── sources.js      # Service status + contact on /sources
│   │   │   ├── vendor/         # Leaflet + markercluster, self-hosted (no CDN)
│   │   │   ├── data/spain-provinces.geojson  # 52 INE province boundaries
│   │   │   └── style.css
│   │   └── tests/              # Test suite (mocked, no live calls)
│   │       ├── __init__.py
│   │       ├── conftest.py
│   │       ├── test_clients.py
│   │       ├── test_config.py
│   │       ├── test_daily_weather.py
│   │       ├── test_effis.py
│   │       ├── test_forecast_service.py
│   │       ├── test_geocode.py
│   │       ├── test_ingestion.py
│   │       ├── test_labels.py
│   │       ├── test_ml_features.py
│   │       ├── test_ml_forecast.py
│   │       ├── test_ml_metrics.py
│   │       ├── test_ml_train.py
│   │       ├── test_ml_fwi.py    # FWI codes against Van Wagner's reference table
│   │       ├── test_news.py      # RSS parsing and press matching rules
│   │       ├── test_heartbeat.py
│   │       ├── test_db_integration.py # -m integration, needs FIREWATCH_TEST_DSN
│   │       ├── test_panel.py
│   │       ├── test_processing.py
│   │       ├── test_provinces.py
│   │       ├── test_ratelimit.py
│   │       ├── test_regions.py
│   │       ├── test_risk.py
│   │       ├── test_api.py
│   │       ├── test_tiers.py     # Guards the per-tier dependency split
│   │       └── test_runner.py
│   └── fixtures/               # JSON fixtures for tests
│       └── firms_sample.json   # Sample NASA FIRMS response
```

## Key Responsibilities

- **Agents**: Follow the implementation plan, preserve existing code, add working E2E behavior
- **Constraints**: env vars for secrets, dedicated clients/adapters, fixtures/mocks for tests, idempotent ingestion, separate risk-scoring code, Docker Compose for infra
- **Tests**: keep only assertions that can fail for a real reason. No tautologies,
  no tests for options no caller uses, no duplicate of a property another test
  already pins. A test that accepts both outcomes catches nothing.

## Domain Scope

Tracking covers **only Spain** (Península, Baleares and Canarias): the bboxes in
`settings.REGION_BBOXES` define what FIRMS is asked for, and
`FIREWATCH_COUNTRY_CODES` (default `es`) defines what is kept once the point is
geocoded. Do not widen the default scope: a continental European bbox produces
~76× more daily records with no value for these territories.
`resolve_regions()` in `config.py` is the single place that resolves the boxes
(`--bbox` > `--regions` > `FIREWATCH_REGIONS`); it lives in `config` so the API
can use it without importing the CLI. `country_in_scope()` is the equivalent for
the country allowlist.

## Available Commands

- `docker compose up -d --build` - **Start everything** (api, processor, forecast, refresh, postgres, kafka)
- `docker compose build api` - Rebuild one tier only (target: api/processing/forecast/acquisition)
- `docker compose logs -f refresh` - Watch the FIRMS refresh loop
- `docker compose logs -f forecast` - Watch the 3 h forecast worker
- `docker compose ps` - Confirm the seven services are up and healthy (workers report a heartbeat)
- `docker compose --profile production up -d --build` - Same plus `caddy` (HTTPS) and `backup` (daily pg_dump to ./backups)
- `docker compose --profile production run --rm --no-deps backup once` - One backup now
- `sh deploy/init-env.sh --domain D [--public] [--image ghcr.io/hugogarciapuente/firewatch]` - Production `.env` with random secrets (refuses to overwrite)
- `sh deploy/deploy.sh [vX.Y.Z]` - Start/update the production stack on a server (pull or build, wait for the API); a tag also rolls back
- `sh deploy/restore.sh backups/firewatch-*.dump` - Replace the database with a dump, migrate it and restart everything
- `pip install -e .` or `pip install -r requirements-dev.txt` - Local dev setup
- `python -m pytest` - Run tests (no live services required)
- `FIREWATCH_TEST_DSN=postgresql://u:p@localhost:5432/postgres python -m pytest -m integration` - Migrations and spatial SQL against a real PostGIS
- `python -m ruff check src` - Static checks
- `python -m firewatch.runner ingest` - One-shot FIRMS fetch -> Kafka
- `python -m firewatch.runner backfill --start-date D --end-date D` - Historical load (one request per day)
- `python -m firewatch.runner daily --days 3 --interval-minutes 30` - Loop that keeps data fresh
- `python -m firewatch.runner process` - Consumer -> PostGIS (continuous)
- `python -m firewatch.runner geocode-backfill --limit N` - Fill in missing localities (rate-limited)
- `python -m firewatch.runner enrich-detections --start-date D --end-date D [--source P]` - Fill hour/FRP/confidence/day-night/satellite of stored rows (UPDATE only, no Kafka/Nominatim)
- `python -m firewatch.runner purge-out-of-scope [--dry-run]` - Delete stored points whose geocoded country is outside `FIREWATCH_COUNTRY_CODES` (idempotent)
- `python -m firewatch.runner migrate` - Apply pending schema migrations (every worker also runs them at start)
- `python -m firewatch.runner rescore` - Recompute cluster/persistence context and the detection score for every date
- `python -m firewatch.runner news --start-date D --end-date D` - Cross-check fire episodes with press (Google News RSS); without dates, the last 7 days
- `python -m firewatch.ml.detection` - Refit the detection score and write `services/detection_model.json` + `reports/detection_score.md` (needs Postgres)
- `python -m firewatch.runner labels --min-area-ha 1` - Import EFFIS confirmed fires (needs `psycopg2`)
- `python -m firewatch.runner map-provinces` - Fill `confirmed_fires.province_code` from the INE catalogue
- `python -m firewatch.runner panel --start-date D --end-date D --min-area-ha 10 --output data/panel_province_day.csv` - Build the province-day panel (needs Postgres)
- `python -m firewatch.runner province-weather --start-date D --end-date D --output data/weather_province_day.csv --sleep 2` - Download daily weather for every province
- `python -m firewatch.ml.train` - Train and evaluate the 24 h baseline (offline; pandas/scikit-learn)
- `python -m firewatch.runner forecast --dry-run` - Predict the next UTC day for the 52 provinces without writing
- `python -m firewatch.runner forecast` - Same, but upsert into `fire_predictions` (needs Postgres; dev deps for sklearn)
- `python -m firewatch.runner forecast --loop --interval-minutes 180` - Worker loop; this is what the `forecast` Compose service runs

## Gotchas

- **Never call Nominatim from a test.** `conftest.py` blocks outbound sockets
  so this fails loudly. It already happened once: `test_processing` built a
  real `GeoCodeClient` and geocoded its fixture against the live service, which
  returned "Manaus, Brasil" for a Spanish bounding box and consumed the rate
  limit budget.
- **Nominatim returns HTTP 429 if you exceed 1 req/s.** `GEOCODE_MIN_INTERVAL`
  defaults to 1.1 s. A backfill of a few hundred points takes over 10 min; run
  it with `runner geocode-backfill --limit N` in chunks. Stop the `processor`
  first if it is also geocoding, or they share the same budget.
- **Locality is never overwritten with NULL.** The upsert uses
  `COALESCE(EXCLUDED.locality, fire_events.locality)`, because FIRMS reissues
  recent days and a Nominatim outage must not blank every name in the database.
- **`locality = '{}'` means "tried, no locality found"** (open sea). It is not
  the same as NULL, which means "not attempted yet" or "the lookup failed".
  `get_location_checked` raises `GeocodeError` on HTTP/parse failures;
  `geocode-backfill` leaves those rows NULL and exits 1 instead of writing `{}`.
  `--recheck` retries only the rows already marked `{}`.
- **`locality.province` is the province, not the autonomous community.**
  Nominatim puts the community in `address.state` (Extremadura) and the
  province in `address.province`/`state_district` (Cáceres); `locality.community`
  keeps the community. Grouping by a `state`-derived value merges Cáceres and
  Badajoz into "Extremadura", which defeats the whole statistics section. The
  order is `province` > `state_district` > `county` > `state`: in France
  `county` is the département (Ariège) and in Portugal the district (Aveiro).
- **Statistics presets are anchored to the last date with data, not to today.**
  FIRMS NRT lags and the current day can be empty, so "último día/semana/mes/
  año" computed from `date.today()` would open empty windows. `/stats` reads
  `last_date` from `/api/v1/fire/stats`; the API range is inclusive on both ends.
- **The province selector filters, it does not define the dataset scope.**
  `/api/v1/fire/provinces` returns every `locality.province` in the table, and
  the table only holds the tracked country. "Todas las provincias" means the
  whole dataset, not "the province where I am looking": do not silently apply a
  second geographic filter in the browser.
- **The bboxes are rectangles: `peninsula` reaches the Algarve and southern
  France.** A point visible to FIRMS is not necessarily in Spain. The real
  country only arrives with the reverse geocoding, so `upsert_record` raises
  `OutOfScope` when `locality.country_code` is not in `FIREWATCH_COUNTRY_CODES`
  (default `es`) and the consumer counts it without storing it. Rows with no
  country yet are kept on purpose (they can still be resolved later);
  `runner purge-out-of-scope` cleans the ones stored before the filter existed.
  It is idempotent, but deleting is forever: run `--dry-run` first and remember
  that widening the allowlist does not bring the rows back.
- **A multi-month backfill is a single-threaded geocoding job.** ~14k points at
  `GEOCODE_MIN_INTERVAL` (1.1 s) is ~4 h of Nominatim. Do not run
  `geocode-backfill` at the same time: they share the 1 req/s budget. The
  processor keeps consuming while the API serves partial data, so the dashboard
  fills in as the job advances.
- **FIRMS NRT and SP cover different windows.** The area API's
  `data_availability` endpoint is the source of truth: SNPP_NRT starts
  2026-07-01 and SNPP_SP ends 2026-06-30, so a summer backfill needs
  `--source VIIRS_SNPP_SP` for June; NRT keeps only ~4 months. SNPP NRT also has
  a hole on 2026-07-11..16 (NOAA-20/21 return data those days), filled with
  `VIIRS_NOAA21_NRT`: re-running SNPP later adds different pixel centres for the
  same fires instead of replacing them.
- **SNPP NRT stopped on 2026-11-02; the default source is `VIIRS_NOAA20_NRT`.**
  The refresh kept "succeeding" with zero rows for weeks. `refresh_once` now
  calls `FirmsClient.coverage()` first and returns 1 if the configured product
  is unlisted or its `max_date` is more than `SOURCE_STALE_DAYS` (3) old,
  logging the current `*_NRT` alternatives. If the availability endpoint itself
  fails, it proceeds: that check must not block a working ingest.
- **Open-Meteo's forecast API only keeps ~30 days.** `WeatherClient` uses the
  ERA5 archive for older dates and retries the archive when the forecast returns
  a 200 with 24 nulls. The weather is shown as context next to each detection
  (it does not enter the score); without the archive a summer backfill looks
  successful while every row shows "N/D". `test_clients` pins both paths.
- **`max_poll_records` must fit inside `max_poll_interval_ms`.** Geocoding costs
  ~1.1 s per record, so the old 500-record batch took ~9 min and Kafka evicted
  the consumer mid-batch; a large backfill would rebalance and reprocess. 25
  keeps the batch under the 5-minute poll interval, and `test_processing` pins
  the arithmetic instead of the number alone.
- **Kafka offsets are committed after PostgreSQL, not on poll.**
  `create_consumer` sets `enable_auto_commit=False`; `_commit_message` commits
  the exact `offset + 1` only after `upsert_record` has committed. Invalid and
  out-of-scope records are classified and committed; DB connection errors are
  retried with a fresh connection, and an unrecoverable one stops the consumer.
  Do not re-enable auto-commit: it can acknowledge messages that never reached
  Postgres.
- **The processor must reconnect after a PostgreSQL restart.** `_reconnect_database`
  retries with 1 s, 2 s and 5 s backoff, runs `migrate` on the new connection
  and retries the same Kafka message. If all attempts fail, `DatabaseUnavailable`
  propagates so Compose restarts the processor; do not swallow it and continue.
- **Adding an import can break a container, not just the code.**
  `requirements/` is split per tier, so a new third-party import in
  `services/` means only the tiers that reach it get the package. The image
  still builds; it dies at startup instead. `test_tiers.py` walks the real
  import graph and names the file to fix. Run it after touching imports.
- **The worker tiers share more dependencies than the structure suggests.**
  acquisition, processing and forecast all need `httpx` and `kafka-python`:
  `runner.py` imports `services.processing` at module level, which reaches
  `clients/weather.py`. The api tier needs neither since it stopped launching
  ingests; `test_tiers.py` keeps it that way.
- **A missing `build.target` in compose fails silently.** The Dockerfile's last
  stage becomes the default image, so a typo builds the wrong tier without
  error. `test_tiers.py::test_compose_build_targets_are_explicit` guards it.
- **`docker compose down` does not delete data**, but `down -v` deletes the
  Postgres volume. The ingested events in `fire_events` live there and nowhere
  else; losing the volume means re-running the backfill.
- **Static assets are cache-busted with `?v=N`.** After editing `style.css` or
  `common.js`, bump `N` in every HTML page that links it (`static/index.html`,
  `stats.html`, `forecast.html`, `sources.html`); after editing `app.js`,
  `stats.js` or `forecast.js`, bump it in its own page. Otherwise the browser
  keeps serving the cached copy and the change appears to have no effect. The
  page shells themselves are served with `Cache-Control: no-cache`.
- **No CDN, no inline scripts.** The CSP is `script-src 'self'` and
  `img-src 'self' data: <tile hosts>`; Leaflet, its plugins and the fonts are
  vendored. A `<script src="https://...">`, an inline `<script>` or an
  `onclick=` attribute is blocked by the browser, and `test_api.py` fails on
  them. A new tile provider only needs `MAP_TILE_URL`/`MAP_LABELS_URL`:
  `tile_host_source()` adds its origin to the CSP.
- **The base map is Esri Dark Gray Canvas, configured from the server.** CARTO
  dark tiles now return "API KEY REQUIRED" and Stadia answers 401 without a key.
  The pages read the tile template from `GET /api/v1/meta`; do not hardcode a
  provider in JS.
- **Province names are resolved against the INE catalogue at geocoding time.**
  Nominatim has no fixed field for the Spanish province: Navarra only has its
  merindades (Iruñerria, Pirinioak) in `state_district`/`county`, Madrid and
  Murcia only the community, and bilingual provinces come as `Alacant /
  Alicante`. `_parse` takes the first of province > state_district > county >
  state that `first_known_province` recognises, stores the canonical
  `PROVINCES` name and `province_code`. Without it the statistics showed 60
  "provinces". `fire_events.province_code` is a foreign key to `provinces`,
  filled by `firewatch_province_for(lat, lon, hint)`: a valid Nominatim code
  wins, then the polygon that contains the point, then the nearest province
  within 5 km (coastal pixels), else NULL. Statistics group by that column.
- **The API is read-only.** `POST /api/v1/fire/ingest` and the dashboard's
  manual ingest were removed: ingest is the `refresh` service or the CLI.
  `test_the_api_has_no_write_route_besides_authentication` fails if a write
  route reappears.
- **The schema is versioned.** `db/migrations.py` holds every change as a
  numbered migration recorded in `schema_migrations`, applied under
  `pg_advisory_lock` in one transaction each, by every worker and the API at
  start. Never edit an applied migration; add a new one. v1-v3 adopt the 1.1
  tables as they existed, so a production database upgrades in place.
- **FIRMS serves one day per request.** No date ranges. `backfill` iterates
  day by day; this is inherent to the API, not a bug.
- **FIRMS reissues recent days** as the product matures. `runner daily`
  deliberately re-fetches the trailing window; the upsert is idempotent so
  this only refreshes details and the detection context.
- **Cache the hourly weather series by `(cell, date)`.** A backfill is thousands
  of records; one Open-Meteo request per record would hammer a free public API.
  The date is part of the key: a fire from 7 October must not be scored with the
  weather of the day the backfill runs. One request returns the 24 h of that day;
  `get_weather(..., acq_time=...)` selects the hour nearest the overpass, and
  without a valid `acq_time` it falls back to daily extremes. Failures are cached
  for 5 minutes, so a dead upstream does not retry per record but also does not
  poison the whole run.
- **FIRMS `acq_time` is HHMM UTC without zero padding.** `"211"` is 02:11, not
  21:10: parse it as an integer and treat the last two digits as minutes.
  Open-Meteo is requested with `timezone=GMT`, so no conversion is needed. A
  night overpass must be scored with the night weather, not with the afternoon
  maximum.
- **FIRMS gives an anomaly point, not a fire perimeter.** Do not draw
  polygons to "show the affected area": a convex hull over distant points
  represents no real zone, and an arbitrary buffer is invented geometry. An
  earlier implementation was removed for exactly this reason.
- **`confirmed_fires` is not `fire_events`.** FIRMS detections are not
  confirmed fires; `runner labels` downloads EFFIS burnt areas into a separate
  table for the 24 h model. EFFIS ignores date filters, so the command pages
  the whole Spanish catalogue (~12.7k records, ~15 s per 250) and filters
  locally; `--limit` is the pilot shortcut. It needs `psycopg2`, so run it in
  `processor`/`api`, not in the acquisition image. `municipality_code` (INE)
  is filled later and the upsert uses `COALESCE`, so a re-import cannot erase
  it.
- **`peninsula` and `baleares` bboxes overlap** (Menorca 1.2°E, mainland
  3.3°E). Scope filtering uses the union; per-region counts need priority
  assignment.
- **Keeping the processor running consumes messages continuously.** A
  long-running `runner process` will drain the topic, so a subsequent
  bounded `process --max-empty-polls N` may report 0 messages because the
  background instance already consumed them.
- **A refresh loop only counts once it is actually running.** Implementing
  `runner daily` makes nothing automatic by itself — that is a silent
  failure mode where the code looks right and nothing runs. The refresh is the
  `refresh` Compose service; it polls every 30 min
  (`REFRESH_INTERVAL_MINUTES`). Check `docker compose ps` and
  `docker compose logs refresh`.
- **A forecast loop only counts once it is running.** The `forecast` Compose
  service runs `runner forecast --loop`; if it is down, the model artifact is
  missing, or the loop dies, `/forecast` keeps serving the previous target date.
  Check `docker compose ps` and `docker compose logs forecast`. The default
  cadence is 3 h (`FORECAST_INTERVAL_MINUTES`), while `refresh` polls FIRMS every
  30 min (`REFRESH_INTERVAL_MINUTES`). The forecast does not depend on FIRMS: it
  uses Open-Meteo history and forecast, and 3 h matches the regional model runs.
- **Never let the refresh report partial success.** `refresh_once()` returns 1
  if any region/day failed after retries. Do not "helpfully" swallow that:
  a silent partial refresh freezes the dataset unnoticed.
- **There is one Kafka topic: `firms-ingest`.** Risk scores live in Postgres,
  not in a second stream. An earlier `fire-risk-alerts` topic had zero
  consumers, duplicated `fire_events` and emitted 59% duplicates; it was
  removed. Do not add an output topic without a real consumer and a dedup key.
- **Kafka creates topics on the first `send()`.** `KAFKA_AUTO_CREATE_TOPICS_ENABLE`
  is on, so deleting a topic is not enough: a producer still running on an old
  image recreates it with the next message. Rebuild and restart the publishers
  first, then delete the topic.
- **FIRMS NRT data for the current day is incomplete.** Early in the day it can
  be empty and `last_date` may trail by one day; that is latency, not a bug.
  Later in the day the first overpasses do appear (21 records on 2026-10-23), so
  do not assume today is always absent.
- **Recent days change size a lot.** On 2026-10-08, re-fetching 2026-10-07
  went from 6 stored records to 50 available (31 of them `high`). Re-running
  the refresh is the entire point.
- **Auth: one shared API key, exchanged for a session cookie.** The browser
  never holds the key. `require_api_key` guards `POST /auth/login`;
  `require_reader` guards every `/api/v1/fire/*` route, `/meta` and `/status`
  (401; a session, or nothing with `PUBLIC_ACCESS`);
  `require_page_reader` guards the HTML pages and answers 303 to `/login`.
- **Logout revokes the token server-side, in memory.** Sessions carry a `jti`;
  `revoke_session` stores it until the token would expire anyway. The store is
  per process: an API restart forgets revocations (tokens still expire after
  `SESSION_MAX_AGE`), and several uvicorn workers would not share it. Rotate
  `SESSION_SECRET` to invalidate every session at once.
- **The client IP is `request.client.host`, never a raw `X-Forwarded-For`.**
  Trusting the header let anyone reset the login throttle by changing it on each
  attempt. Behind a proxy, uvicorn's `--proxy-headers` rewrites the client
  address only for `FORWARDED_ALLOW_IPS`; set it to the proxy's IP, never `*`
  while port 8000 is reachable directly.
- **The login throttle runs before the credential check.** `RateLimiter` is a
  dependency declared ahead of `require_api_key` (5 attempts/min per client),
  so a blocked caller never reaches the key comparison. Reordering the
  dependencies turns the throttle into a no-op after the first guess.
- **`APP_ENV=production` disables `/docs`, `/redoc`, `/openapi.json`** and
  refuses to boot without a valid `API_KEY` and a *different* `SESSION_SECRET`.
  Do not add a "temporarily" bypass: a silent auth downgrade is worse than a
  failed start.
- **Only tests that touch auth need the secrets set before importing config.**
  `test_api.py` sets `API_KEY`/`SESSION_SECRET` via `os.environ.setdefault` at
  the top because `_validate_settings()` raises on import under
  `APP_ENV=production`. Plain config tests do not need it: validation is
  skipped outside production.
- **`.env` must never be committed.** `.gitignore` now covers it. Verify with
  `git check-ignore .env` before the first commit.
- **PowerShell `Set-Content -Encoding UTF8` writes a BOM**, which breaks
  `pyproject.toml` parsing and mangles non-ASCII in HTML. Prefer the editor or
  `write` for those files; strip the BOM if you must use the shell.
- **`/static` is behind the session middleware, and `login.html` must stay
  self-contained.** Starlette's `mount()` has no per-mount `dependencies`
  parameter, so `guard_static_assets` is a middleware. The login page inlines
  its CSS and may only load from `/public` (its script, fonts, favicon), which is
  the one public mount. Never move anything from `static/` to `public/` to "fix"
  the login page: whatever lives in `public/` is readable without a session.
- **`/static/index.html` must never be publicly reachable while the deployment
  is private.** Serving the dashboard shell without auth reduces the gate to a
  client-side JS redirect, which anyone bypasses by disabling JavaScript.
- **`PUBLIC_ACCESS=true` is the only way to open the site, and it opens reads
  only.** It is checked at request time by `require_reader` (API),
  `require_page_reader` (pages) and the `/static` middleware; nothing is moved to
  `public/`. `/login` redirects to the
  dashboard, `/robots.txt` allows indexing (minus `/api/`, `/auth/`, `/login`)
  and `/sitemap.xml` exists only with `SITE_URL`. The default stays private: do
  not flip it in code or tests outside a fixture.
- **The read API is rate-limited per client IP** (`API_RATE_LIMIT`, 240/min)
  by `enforce_api_rate_limit`, declared before `require_reader` in
  `READER_GUARDS` so an anonymous flood is cut before any database work.
  `reset_login_limiter()` resets both limiters; conftest calls it.
- **404s are HTML for browsers and JSON for `/api/`.** The handler serves
  `public/404.html` (self-contained, like the login page) only when the client
  accepts HTML and the path is not under `/api/`; it keeps the headers of other
  HTTP errors so the 303 to `/login` still works.
- **The ML dependencies live in the forecast tier, not in the web or ingestion
  tiers.** `requirements/forecast.txt` installs `pandas` and `scikit-learn` for
  the `forecast` worker; `pyproject.toml` keeps them under `dev` for host
  training. `firewatch.ml` is imported by the forecast worker through
  `runner forecast`, never at module level by the API, processor or acquisition
  entry points. If you import it from those at top level, the image still builds
  and then dies at startup; `test_tiers.py` walks the real graph. The worker
  reads the joblib artifact from the read-only `./data/models` mount, so a
  re-train changes the model on the next loop without rebuilding the image.
- **The ML split is temporal: 2017-2024 train, 2025 validation, 2026 test.**
  Do not replace it with `train_test_split(random_state=...)`: a fire from the
  same province and week would land on both sides and inflate every metric.
  Hyperparameters and isotonic calibration are fitted on 2025 only; 2026 is
  read once for the final report.
- **Day-D weather is a reanalysis proxy for a forecast, not an archived
  forecast.** `tmax_c`, `rh_min`, `wind_max_kmh` and `precip_mm` are ERA5
  values for the target day. The 24 h model assumes the day-D forecast is
  available on D-1; the historical score is optimistic if the real forecast is
  worse. The antecedent features (`days_since_rain`, `precip_sum_7`, the lags)
  use only days before D, and `precip_sum_7` must never include D's rain.
- **`year` is not a feature.** It is kept for the split and the per-year
  report. As a feature it would ask the model to extrapolate to 2026, a value
  it never saw in training.
- **Raw HGB ranks better than calibrated HGB; calibrated probabilities are
  better calibrated.** Isotonic regression creates ties and lowers PR-AUC
  (0.244 vs 0.267 in the reference run) while cutting ECE (0.0069 vs 0.0144).
  Report both and pick per use case; do not silently replace the ranking score
  with the calibrated one. `runner forecast` stores both in `fire_predictions`:
  `probability` is the raw score, `probability_calibrated` the isotonic one.
- **`runner forecast` needs history from 1 January of the target year.** The
  FWI codes (`ml/fwi.py`) restart every 1 January in training, so inference
  must run them over the same span; `history_start` returns the earlier of
  1 January and `--history-days` (35, because `days_since_rain` saturates at
  30) and `_check_history` rejects anything shorter. It is still one archive
  request per province regardless of the range.
- **The target day is always requested from the forecast API, never ERA5.**
  `DailyWeatherClient.fetch_forecast` exists for exactly this. `fetch_daily`
  may fall back to the forecast for the recent history tail, but mixing the
  target day with archive data would silently use a different variable than the
  one the model is predicting with. If the forecast has no row for the target,
  the province fails.
- **The forecast is all-or-nothing.** `runner forecast` computes all requested
  provinces first and writes them in one transaction. If one province is
  missing a day, a variable is NULL, or the forecast is absent, it exits 1 and
  writes nothing; the previous `fire_predictions` rows stay. Do not "helpfully"
  write the 51 that worked: a partial map looks complete and is worse than a
  failed run. `--dry-run` is the safe way to inspect coverage.
- **`fire_predictions` is derived and regenerable.** It is not a second copy of
  `fire_events` or `confirmed_fires`; losing the Postgres volume only means
  re-running `runner forecast`. The table is created by the job, not by the API,
  and the upsert key is `(target_date, province_code, model_name)`. Re-running
  the same day replaces rows and `generated_at`.
- **The forecast API defaults to the latest `target_date`, not today.**
  `GET /api/v1/fire/forecast` returns 404 when `fire_predictions` is empty or the
  table does not exist yet, because `runner forecast` creates it. The target day
  is usually tomorrow UTC and has no `fire_events` rows. It exposes both
  `probability` (raw, used for ranking) and `probability_calibrated` (shown as
  the probability); do not silently replace one with the other.
- **The forecast is a separate page, not a dashboard panel or layer.** `/forecast`
  serves `forecast.html` + `forecast.js` and fetches
  `/static/data/spain-provinces.geojson` plus `/api/v1/fire/forecast`. The
  dashboard only links to it. The province polygons are administrative
  boundaries for coloring the probability; they are not fire perimeters and must
  not be described as affected area. The GeoJSON is committed (unlike `data/`),
  uses the same INE `province_code` as `PROVINCES`, and `test_provinces.py` pins
  all 52 features. The map uses calibrated probability; the list is ranked by raw
  score.
- **`/sources` is a citation page, not another dashboard.** It serves
  `sources.html`; its only data calls are `GET /api/v1/status` (the "Estado del
  servicio" panel) and `/meta` for `CONTACT_EMAIL`, both in `sources.js`. It
  also holds the privacy notes (no analytics, one technical cookie only in
  private mode, Esri sees tile requests). It must stay linked from every page
  shell (`index.html`, `stats.html`, `forecast.html`) and behind
  `require_page_reader`, like the other pages. The page is the place to update API names, licences and the short
  explanations of the detection score, the news cross-check and the ML forecast; do not duplicate
  those claims in the dashboard.
- **`GET /api/v1/status` is the health of the data, not of the process.**
  `/health` only says uvicorn answers. `/status` reports `degraded` when no row
  was written for `INGEST_STALE_HOURS` (6 h, the refresh runs every 30 min) or
  the latest forecast target is in the past, with Spanish `issues` that the
  top-bar badge and `/sources` show. It only reads `fire_predictions` after
  `to_regclass` confirms the table exists.
- **FIRMS detection details are stored; FRP and day/night feed the score.**
  `acq_time` (HHMM int), `frp`, `confidence` (low/nominal/high; VIIRS letters,
  MODIS percent 30/80), `daynight` and `satellite` are columns of
  `fire_events`; the upsert uses `COALESCE` so a reissue without them cannot
  blank them. The API also runs `migrate` at startup (lifespan) so a new API
  image never queries columns the processor has not created yet. Rows stored
  before these columns exist are filled with `runner enrich-detections`, which
  must use the product that produced them: NOAA-20 from 2026-11-03, SNPP NRT for
  Jul-Nov 2 (NOAA-21 for Jul 11-16), SNPP SP for June. NRT keeps ~4 months, so
  older July/August rows stay NULL and the UI shows "N/D": that is honest, not a
  bug.
- **The processor reuses a stored locality before geocoding.**
  `stored_locality` reads `locality` by the natural key; only a miss reaches
  Nominatim. Without it every restart re-geocoded the reissued trailing window at
  1 req/s. Any error in that lookup falls back to geocoding, never to skipping.
- **The CSV export is for spreadsheets.** `GET /api/v1/fire/events.csv` takes the
  same filters as `/events`, has no 1000-row cap (`CSV_MAX_ROWS` 100k), writes a
  UTF-8 BOM, Spanish headers and Spanish values (`moderado`, `normal`, `noche`,
  `NOAA-20`) while the JSON API keeps the codes, and prefixes cells starting with
  `= + - @` with `'` (formula injection). Do not drop that guard: place names come
  from a third party.
- **There is no density/heat layer, on purpose.** It was removed with
  `vendor/leaflet.heat`: blurring isolated pixel centres suggests an affected
  area nobody measured, the same reason there are no polygons. The min-score
  slider went too (the level filter covers it).
- **Dashboard state lives in the URL.** `?date=&risk=&focus=lat,lon` (5
  decimals) is written with `history.replaceState`; a shared link reopens the
  fire. The focus is applied from markercluster's `chunkProgress` when
  `total > 0`: the group also reports 0/0 when it is added to the map, and
  consuming the focus then loses it.
- **The production profile is opt-in and does not touch the main network.**
  `caddy` sits on the `edge` network with the fixed IP `172.31.250.10`, which is
  what `FORWARDED_ALLOW_IPS` must name; the api joins `edge` as well. `backup`
  writes `./backups` (gitignored: dumps contain every ingested row) via
  `deploy/backup.sh`, renaming `.partial` only on success.
- **`/data/` is gitignored and regenerable.** The panel (186k rows), the weather
  CSV and the `.joblib` artifacts do not belong in the repository. Rebuild them
  with `runner panel`, `runner province-weather` and `python -m
  firewatch.ml.train`. `reports/forecast_baseline.*` is the committed summary.
- **Open-Meteo rate-limits the province weather download.** `province-weather`
  sends one request per province for the full 2017-2026 range. A 429 burst can
  survive 15/30/45 s backoffs; use `--sleep 2` and, if a province still fails,
  fetch it alone later. Do not lower the sleep to "finish faster": the retry
  budget is shared by every province in the run.
- **The panel requires Postgres; the weather download does not.** `runner
  panel` reads `confirmed_fires` and writes a CSV, so run it where
  `POSTGRES_DSN` is reachable. `runner province-weather` only calls Open-Meteo
  and can run on the host. Neither is part of a container startup path.
- **A report with a new feature or hyperparameter is not the old report.**
  Re-run `python -m firewatch.ml.train` after changing `features.py` or the HGB
  parameters; the Markdown is generated, not hand-edited. Check the validation
  PR-AUC before looking at 2026, or you will tune on the test year.
- **The detection score is a fitted model, not a formula.** `risk_score` is the
  probability that a detection belongs to an EFFIS-confirmed fire of 10 ha or
  more: a logistic regression on log FRP, log cluster size (same day, 2 km),
  log persistence (distinct days within 500 m in the previous 60, capped at 20)
  and night. `python -m firewatch.ml.detection` fits it on the stored 2026 data,
  checks the exported formula against scikit-learn and writes
  `services/detection_model.json`; the processor evaluates it with `math`, so
  no worker needs scikit-learn. Weather and fuel moisture were dropped after the
  ablation (ROC 0.833 vs 0.832). It is calibrated June-September and
  overestimates in autumn; `reports/detection_score.md` has the numbers.
- **The cluster and persistence context changes after the fact.** A detection
  stored at 03:00 is alone until the afternoon pass adds its neighbours, so the
  processor recomputes the context (and the score) of every date it touched
  with `refresh_detection_context`. After refitting the model, run
  `runner rescore`; a second run changes 0 rows.
- **News are matched per episode, never per detection.** An episode is a
  municipality with detections on consecutive days, excluding persistent
  sources; only episodes with score ≥ 0.25 or ≥ 3 detections are searched.
  A headline is linked only if it talks about real fire (fireworks, prevention
  plans and domestic fires are rejected; industrial fires are kept because the
  satellite sees them), names the municipality as the place of the event (not
  "Lousame (A Coruña)", not "un pueblo de Badajoz") and comes from a Spanish
  outlet. Big episodes with no local news fall back to provincial headlines,
  stored as `match_level = 'province'` and shown as context. A news link never
  confirms a fire; keep that wording in the UI.
- **Google News rate-limits bursts.** At one search every 3 s it answered 429
  after ~200 searches. The client waits 6 s between searches, honours
  `Retry-After`, and raises `RateLimited`, which stops the cycle instead of
  failing every remaining episode. `news_searches` records what was searched,
  so the next run resumes: a past episode is searched once, one from the last
  7 days again after 6 h. Only place names and fire keywords leave the server.
- **News links go through Google.** The RSS links are `news.google.com`
  redirects; EU visitors may see Google's cookie consent once before reaching
  the outlet. The server cannot resolve the outlet URL without an undocumented
  API and a consent cookie, so it does not try. `/sources` says so.
- **Images are tagged `<version>-<tier>`, not `firewatch:<tier>`.** Compose
  names them `${FIREWATCH_IMAGE:-firewatch}:${FIREWATCH_VERSION:-local}-<tier>`:
  locally `firewatch:local-api`, on a server `ghcr.io/<owner>/firewatch:1.3.0-api`.
  CI pushes to GHCR only for a `vX.Y.Z` tag and fails if it differs from
  `pyproject.toml`. GHCR packages start private: make the package public or
  `docker login ghcr.io` on the server. Images are amd64 only.
- **Kafka runs with a 256 MB heap and a persistent log.** The image default is
  1 GB of heap for a topic that receives a few hundred messages a day.
  `KAFKA_LOG_DIRS` points to the `kafka_data` volume (retention 72 h, the same
  window `refresh` re-fetches), so an unconsumed message survives recreating
  the container. Before 1.3 the log lived in the container's `/tmp`.
- **`mem_limit` values are measured, not guessed.** Idle stack ~0.7 GB; the
  peak is the forecast cycle (~550 MB, limit 768 MB). If a change makes a
  worker heavier, re-measure with `docker stats` and the cgroup
  `memory.peak` before raising a limit; an OOM kill shows as exit 137.
- **`pyproject.toml` must pin what `requirements.txt` pins.** Dependabot only
  bumps `requirements/*.txt`; `test_package_metadata_pins_match_the_tier_files`
  fails until the same bump is mirrored in `pyproject.toml`.
- **uvicorn is installed without `[standard]`.** Only `uvloop` (not on Windows)
  and `httptools` are added; watchfiles, websockets and PyYAML were never used
  in production.
- **`deploy/init-env.sh` never overwrites `.env`.** A new `POSTGRES_PASSWORD`
  does not apply to an existing volume (Postgres only reads it on first init),
  so regenerating `.env` locks every service out of the database. `--force` is
  for an empty server only.
- **`deploy/restore.sh` recreates the database from `template0`.** A
  `pg_restore --clean` over the PostGIS image's database fails on the
  extensions it pre-creates. The dump brings its own `CREATE EXTENSION`; the
  migrations then upgrade an older dump in place.
- **Workers report health with a heartbeat file, not HTTP.** Each completed
  cycle (each poll for the processor, each successful forecast) touches
  `FIREWATCH_HEARTBEAT`; `python -m firewatch.heartbeat --interval-minutes N`
  is the Compose healthcheck and tolerates 2N + 15 minutes. Compose does not
  restart an unhealthy container by itself: the status is for `docker compose
  ps` and monitoring.
- **Kafka messages are keyed by the natural key** (`acq_date|lat|lon`), so the
  reissues of one detection keep their order even with several partitions.
