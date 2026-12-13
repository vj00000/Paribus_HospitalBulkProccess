# Hospital Bulk Processing System

A FastAPI service that accepts CSV hospital uploads, validates them up front, orchestrates concurrent creation against the upstream [Hospital Directory API](https://hospital-directory.onrender.com/docs), reconciles non-idempotent timeouts safely, activates batches atomically on full success, and supports polling and resume for partial failures.

## Live Deployment (Render)

- **Web UI**: https://hospital-bulk-processor-hi7u.onrender.com/
- **Swagger UI (API Docs)**: https://hospital-bulk-processor-hi7u.onrender.com/docs
- **Health Check**: https://hospital-bulk-processor-hi7u.onrender.com/health
- **Sample CSV**: https://hospital-bulk-processor-hi7u.onrender.com/sample.csv

*(Note: Free-tier Render instances sleep after inactivity, so the first request after idle may take ~30–50 seconds to wake up.)*

---

## Architecture

```
app/
├── main.py                  # FastAPI factory & lifespan (shared httpx.AsyncClient)
├── config.py                # Pydantic settings (timeouts, retries, concurrency, limits)
├── static/
│   └── index.html           # Lightweight single-page Web UI served at GET /
├── api/
│   └── routes.py            # Thin HTTP handlers (/, /sample.csv, /health, /hospitals/bulk*)
├── services/
│   ├── csv_parser.py        # Full-file upload & CSV validation before upstream calls
│   └── bulk_processor.py    # Semaphore orchestration, reconciliation, activation, resume
├── clients/
│   └── hospital_directory.py # Upstream async client (backoff + jitter, 429/5xx retries)
├── repositories/
│   └── batch_store.py       # BatchRepository interface + InMemoryBatchRepository
└── schemas/
    ├── upstream.py          # Upstream OpenAPI models (HospitalCreate, HospitalResponse)
    └── bulk.py              # Bulk API request/response models
```

### Processing Flow

1. **Pre-flight validation**: Checks extension/content-type, byte limit (`MAX_UPLOAD_BYTES`), UTF-8/UTF-8-BOM decoding, headers (`name,address,phone` with `phone` optional), per-row column counts, non-blank required fields, and max `20` data rows—all before any upstream request is sent.
2. **Concurrent creation**: Generates a UUID `batch_id` and dispatches `POST /hospitals/` calls bounded by an `asyncio.Semaphore` (default `5`). Failures on individual rows are isolated and never cancel sibling rows.
3. **Timeout / retry reconciliation**: Because `POST /hospitals/` is non-idempotent, before retrying a timed-out or `5xx` `POST` (and before resuming a batch), the service queries `GET /hospitals/batch/{batch_id}` and matches records on normalized `(name, address, phone)` while tracking claimed `hospital_id`s and in-flight requests so duplicate rows in the same CSV are counted accurately and never created twice.
4. **Conditional activation**: `PATCH /hospitals/batch/{batch_id}/activate` runs only when every row has a confirmed `hospital_id`. On partial failure or activation failure, created records remain inactive (never auto-deleted) so `POST /hospitals/bulk/{batch_id}/resume` can finish the batch.

---

## Local Setup

### Prerequisites
- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`

### With `uv`

```bash
cp .env.example .env
uv sync --dev
uv run uvicorn app.main:app --reload --port 8000
```

### With `pip`

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env
uvicorn app.main:app --reload --port 8000
```

### Running Tests and Linter

```bash
.venv/bin/ruff check .
.venv/bin/pytest -v
```

### Docker

```bash
docker compose up --build
```

The container runs as a non-root user (`appuser`), honors `$PORT` (default `8000`), and runs a single worker (`--workers 1`).

---

## Web UI & API Docs

Available both on the [live deployment](https://hospital-bulk-processor-hi7u.onrender.com/) and locally (`http://localhost:8000`):
- **Web UI**: `/` — download the sample CSV, validate files before submitting, upload synchronously or in background mode with live polling, and resume partial batches.
- **Sample CSV**: `/sample.csv`
- **Swagger UI**: `/docs`

## API Examples (`curl`)

### 1. Health Check

```bash
curl -s http://localhost:8000/health | jq
```

### 2. Validate CSV Only (No Upstream Calls)

```bash
curl -s -F "file=@sample_hospitals.csv;type=text/csv" \
  http://localhost:8000/hospitals/bulk/validate | jq
```

### 3. Bulk Create (Synchronous — Waits for Completion)

```bash
curl -s -F "file=@sample_hospitals.csv;type=text/csv" \
  http://localhost:8000/hospitals/bulk | jq
```

### 4. Bulk Create (Background Mode — Returns `202` Immediately)

```bash
curl -s -X POST -F "file=@sample_hospitals.csv;type=text/csv" \
  "http://localhost:8000/hospitals/bulk?background=true" | jq
```

### 5. Poll Batch Progress & Results

```bash
curl -s http://localhost:8000/hospitals/bulk/<batch_id> | jq
```

### 6. Resume a Partially Failed or Unactivated Batch

```bash
curl -s -X POST http://localhost:8000/hospitals/bulk/<batch_id>/resume | jq
```

---

## Row Statuses

| Status | Meaning |
|---|---|
| `pending` | Row has not finished yet (visible while polling `?background=true`) |
| `created_pending_activation` | Created in upstream, waiting for batch activation (or batch had partial/activation failure) |
| `created_and_activated` | Created in upstream and `PATCH /hospitals/batch/{batch_id}/activate` succeeded |
| `failed` | Row failed after exhausting retryable errors or hit a non-retryable `4xx` |

---

## Design Decisions & Trade-offs

- **Single shared `httpx.AsyncClient` with generous timeouts**: Managed in FastAPI's `lifespan` for connection pooling. Default timeouts (`30s` connect, `60s` read/write) accommodate Render free-tier cold starts.
- **Retry policy**: Exponential backoff with jitter (`RETRY_BASE_DELAY_SECONDS` to `RETRY_MAX_DELAY_SECONDS`) is applied on timeouts, transport errors, `429` (honoring `Retry-After` when present), and `5xx`. Non-429 `4xx` responses (e.g., `422`) fail immediately without retries.
- **Duplicate-safe reconciliation**: A timed-out `POST` may have succeeded upstream. Tracking claimed `hospital_id`s per batch and waiting for sibling in-flight `POST`s sharing the same `(name, address, phone)` identity key before calling `GET /hospitals/batch/{batch_id}` ensures legitimate duplicate rows in a CSV are matched 1-to-1 without double creation.
- **Per-batch locking on resume**: Each `BatchRecord` carries an `asyncio.Lock` plus an `in_progress` flag so two concurrent `resume` calls (or a `resume` during a running `?background=true` job) return `409 Conflict` instead of racing.
- **In-memory persistence trade-off (and how to scale)**:
  - `InMemoryBatchRepository` keeps the service dependency-free for single-instance deployment (`--workers 1`), at the cost that batch state is lost if the container restarts or redeploys, and multiple API replicas cannot share batch state.
  - **Scaling to production**: Implement `BatchRepository` backed by **PostgreSQL** (`batches` and `batch_rows` tables with row-level `hospital_id` checkpoints), add **Redis** for distributed per-batch locks (`SET NX EX`) and fast progress polling, and offload execution from `asyncio.create_task` to a durable **task queue** (e.g., ARQ, Celery, or Dramatiq) so API instances can scale horizontally behind a load balancer and survive worker restarts cleanly.
