# LearnLoop development and deployment runbook

## Prerequisites

1. Copy the shared environment template if you want to override defaults:
   - `cp .env.example .env`
2. Docker Desktop (or Docker Engine with Compose) is required for MongoDB/RustFS and full-stack compose mode.
3. Local backend parity uses Python 3.11 and `uv`.
4. Local frontend parity uses Node.js 20 and npm.

For a non-default local object-store credential, set `S3_ACCESS_KEY` and `S3_SECRET_KEY` in `.env` before first starting RustFS. Docker Compose uses these values for both the RustFS container credentials and the backend S3 client.

```bash
S3_ACCESS_KEY=learnloop-local
S3_SECRET_KEY="$(openssl rand -base64 32)"
```

## Startup paths

### Option 1: Docker Compose for MongoDB + RustFS only

Start the dependency services:

```bash
./scripts/start-local.sh deps --bootstrap
```

Equivalent direct commands:

```bash
docker compose up -d mongodb rustfs
docker compose --profile bootstrap run --rm rustfs-bootstrap
docker compose ps
```

This path starts:

- MongoDB replica set on `localhost:27017`
- RustFS API on `http://127.0.0.1:9000`
- RustFS console on `http://127.0.0.1:9001`

### Option 2: Full compose deployment mode

Start the portable deployment topology (`frontend`, `app`, `mongodb`, `rustfs`):

```bash
./scripts/start-local.sh full --bootstrap
```

Equivalent direct commands:

```bash
docker compose up -d mongodb rustfs app frontend
docker compose --profile bootstrap run --rm rustfs-bootstrap
docker compose ps
curl -fsS http://127.0.0.1:8000/api/health
curl -fsS http://127.0.0.1:8080/healthz
```

Published ports in full compose mode:

- Frontend SPA: `http://127.0.0.1:8080`
- Backend API: `http://127.0.0.1:8000`
- MongoDB: `localhost:27017`
- RustFS API: `http://127.0.0.1:9000`
- RustFS console: `http://127.0.0.1:9001`

### Option 3: Local Python + npm with external services

Start just the external dependencies, then run the app layers locally:

```bash
./scripts/start-local.sh hybrid --bootstrap
```

Backend:

```bash
uv run --directory backend uvicorn app.main:app --reload
```

Frontend:

```bash
cd frontend && npm install && npm run dev -- --host 0.0.0.0
```

The Vite dev server proxies `/api` requests to `http://localhost:8000`.

## Dependency-specific commands

### MongoDB replica set

Compose initializes MongoDB 4.4 in single-node replica-set mode automatically. To start it directly:

```bash
docker compose up -d mongodb
docker compose ps mongodb
```

Readiness is tied to replica-set status, not only process startup.

### RustFS

Start RustFS directly:

```bash
docker compose up -d rustfs
docker compose ps rustfs
```

Create the bucket used by LearnLoop:

```bash
docker compose --profile bootstrap run --rm rustfs-bootstrap
```

### Volume backup and restore

To move Docker-managed data to another machine, stop the stack and archive the named volumes:

```bash
docker compose down
./scripts/backup-volumes.sh
```

This creates `mongodb_data.tar.gz` and `rustfs_data_*.tar.gz` under `./volume-backups/<timestamp>`.

On the target machine, copy that directory over, then restore into the same Docker volume names:

```bash
docker compose down
./scripts/restore-volumes.sh --wipe ./volume-backups/<timestamp>
./scripts/start-local.sh full --bootstrap
```

Keep `S3_ACCESS_KEY`, `S3_SECRET_KEY`, and `S3_BUCKET` aligned with the source machine when restoring RustFS volumes directly.

## Running tests

Backend:

```bash
cd backend && uv run pytest
```

Frontend unit/component tests:

```bash
cd frontend && npm test -- --run
```

Frontend browser tests:

```bash
cd frontend && npm run test:ui
```

### Agent test environment

`scripts/agent-env.sh` gives agents and reviewers a reproducible, worktree-isolated test environment with pre-seeded dependencies, isolated MongoDB/RustFS, and no host port conflicts. It can be run from any clean Git worktree.

Prerequisites:

- Docker with Docker Compose v2+.
- The worktree is a clean Git checkout (the script bind-mounts the worktree root into the container).

Commands:

```bash
# Build the lockfile-keyed tools image (only needed once per dependency fingerprint)
./scripts/agent-env.sh build

# Open an interactive shell with isolated MongoDB and RustFS running
./scripts/agent-env.sh shell

# Run tests
./scripts/agent-env.sh test backend     # backend pytest suite (Docker-free fast tier)
./scripts/agent-env.sh test backend-real # guarded real-Mongo suite with full lifecycle
./scripts/agent-env.sh test frontend    # frontend unit/component tests
./scripts/agent-env.sh test e2e         # frontend Playwright e2e with isolated services
./scripts/agent-env.sh test all         # backend, frontend, and e2e in sequence

# Run focused tests with forwarded runner arguments
./scripts/agent-env.sh test backend tests/api/test_practice.py
./scripts/agent-env.sh test backend -x tests/api/test_practice.py::test_get --tb=short
./scripts/agent-env.sh test backend-real tests/integration/test_ingestion_atomicity.py -x
./scripts/agent-env.sh test frontend --reporter verbose
./scripts/agent-env.sh test e2e tests/login.spec.ts

# Tear down this worktree's agent stack
./scripts/agent-env.sh down

# Tear down and remove all named volumes for this worktree
./scripts/agent-env.sh down --volumes
```

The agent environment:

- Uses a reusable image tagged by a fingerprint derived from `Dockerfile.agent`, `backend/pyproject.toml`, `backend/uv.lock`, `frontend/package.json`, and `frontend/package-lock.json`.
- Stores the Python venv and a pristine copy of `frontend/node_modules` under `/opt/learnloop` so a `/workspace` bind mount cannot hide them.
- Runs each worktree in a separate Compose project so multiple worktrees can run concurrently.
- Publishes no host ports for infrastructure, avoiding collisions with the normal development stack or other worktrees.
- Runs the tools service as the host UID/GID so files created in bind-mounted paths have the same ownership as the host checkout.

The `backend-real` selector runs the guarded real-Mongo atomicity suite with a full, ordered lifecycle. It starts MongoDB, waits for replica-set readiness, generates a per-run sentinel-prefixed target database name (`learnloop_test_<uuid>`), seeds a distinct control database, runs `pytest -m real_mongo --require-real-mongo`, probes that the target database was dropped and the control database still holds its marker, and always tears down volumes. The first nonzero phase result wins; teardown overrides only an otherwise-successful run. PR and merge-group CI invoke this same command via the `Backend Real-Mongo Tests` job.

#### Disk cleanup

Over time, agent sessions accumulate Docker volumes, old `learnloop-agent-tools:*` images, dangling layers, and build cache. Use `scripts/agent-env-cleanup.sh` to reclaim disk space.

By default the script is **scoped to LearnLoop agent resources only**: it removes stopped containers from fully inactive `learnloop-agent-*` Compose projects, unused `learnloop-agent-*` volumes, old `learnloop-agent-tools:*` images, and stale git worktree metadata in this repository. It does not touch dangling images or build cache from other projects.

> CAUTION: Default cleanup removes stopped containers from fully inactive LearnLoop agent Compose projects. A project is eligible only if **every** container in it is in `exited`, `created`, or `dead` state. If any container is running, paused, restarting, or removing, the entire project is skipped. Removal uses non-forced `docker container rm` (no `-f`, `--force`, `-v`, or `--volumes`), so it does not directly delete volumes — but removing stopped containers makes their referenced named volumes eligible for removal by the existing unused-volume phase in a subsequent cleanup run. Non-zero container exit codes are shown in the output before removal so debugging context is visible.

```bash
# Preview what would be cleaned up without removing anything
./scripts/agent-env-cleanup.sh --dry-run

# Remove unused agent volumes, old tools images (keeping 2 most recent),
# and stale git worktree metadata. Also removes stopped containers from
# fully inactive learnloop-agent-* Compose projects before volume cleanup.
./scripts/agent-env-cleanup.sh

# Keep a different number of recent tools images
./scripts/agent-env-cleanup.sh --keep-images 3
```

Daemon-wide Docker cleanup (dangling images and shared build-cache pruning) is opt-in and affects the entire Docker daemon, including resources from **other projects**. Use it only when you intend to reclaim disk across all projects on this machine:

```bash
# Preview daemon-wide cleanup (dangling images + build cache)
./scripts/agent-env-cleanup.sh --dry-run --global-prune

# Run daemon-wide cleanup with a fixed 30-day age filter and 10 GB cache reservation
./scripts/agent-env-cleanup.sh --global-prune
```

The script:

- Removes stopped containers from fully inactive `learnloop-agent-*` Compose projects whose `com.docker.compose.project` label **strictly starts with** `learnloop-agent-`. A project is eligible only if every member is in `exited`, `created`, or `dead` state; any active member causes the entire project to be skipped. Removal uses non-forced `docker container rm` without volume flags. The normal `learnloop` project, unlabeled containers, and substring false positives are never selected. Container removal runs before volume cleanup so newly unreferenced named volumes become eligible in subsequent runs.
- Removes unused volumes whose names **strictly start with** `learnloop-agent-` and are not referenced by any container (running or stopped). A name that merely contains the substring (e.g. `backup-learnloop-agent-data`) is never removed.
- Keeps the N most recent `learnloop-agent-tools:*` images (default 2) and removes the rest.
- Prunes stale git worktrees via `git worktree prune` (dry-run uses `git worktree prune --dry-run --verbose`).
- Requires Docker to be reachable; aborts non-zero before any cleanup if the daemon is unavailable.
- Discovers all container, volume, and image candidates before any mutation. A discovery failure aborts with zero mutations and no misleading success output. A removal failure (e.g. a container started between planning and removal) stops all subsequent cleanup phases.
- With `--global-prune`, additionally runs `docker image prune -f` and a guarded build-cache prune that keeps a 10 GB reservation and prunes cache older than 30 days. It selects the prune command by Docker/buildx CLI capability (preferring `docker buildx prune -f --filter 'until=720h' --reserved-space 10GB`, falling back to `docker builder prune -f --filter 'until=720h' --keep-storage 10GB`) and fails rather than running an unbounded prune if neither capacity flag is supported.
- `--help` works without a Docker daemon.

> CAUTION: `--global-prune` removes dangling images and build cache from the whole Docker daemon, including images/cache belonging to other projects. It is off by default and must be requested explicitly.

Docker Compose smoke validation tests (requires running Compose stack):

```bash
# Start the full stack in Docker Compose
docker compose up -d mongodb rustfs app frontend
docker compose --profile bootstrap run --rm rustfs-bootstrap

# Wait for health checks to pass
curl -fsS http://127.0.0.1:8000/api/health
curl -fsS http://127.0.0.1:8080/healthz

# Run the Compose smoke browser test suite
cd frontend && npm run test:smoke:compose

# Tear down the stack when finished
docker compose down
```

## Environment variable reference

The canonical template lives in `.env.example`.

Runtime settings are read from the backend's local `backend/.env` file (the Compose `app` service imports `./backend/.env`). The loader runs once at startup and the validated result is process-cached, so a browser refresh alone never reloads a value. To apply a change:

- Local Python process: restart the process (it rereads `backend/.env` on startup).
- Docker Compose: `env_file` values become the container environment at creation, so `docker compose restart app` keeps the old value. Recreate the container instead: `docker compose up -d --force-recreate app`.

| Variable | Purpose | Local dev default |
| --- | --- | --- |
| `APP_ENV` | FastAPI runtime mode | `development` |
| `APP_HOST` | Backend bind host | `0.0.0.0` |
| `APP_PORT` | Backend bind port | `8000` |
| `APP_LOG_LEVEL` | Backend log verbosity | `INFO` |
| `MONGODB_URI` | Mongo replica-set connection string | `mongodb://localhost:27017/learnloop?replicaSet=rs0&directConnection=true` |
| `MONGODB_DATABASE` | Mongo database name | `learnloop` |
| `S3_ENDPOINT` | S3-compatible storage endpoint | `http://localhost:9000` |
| `S3_ACCESS_KEY` | S3-compatible storage access key | `replace-me` |
| `S3_SECRET_KEY` | S3-compatible storage secret key | `replace-me` |
| `S3_BUCKET` | Media bucket name | `learnloop-media` |
| `S3_REGION` | S3 region | `us-east-1` |
| `S3_FORCE_PATH_STYLE` | Path-style S3 URLs | `true` |
| `HELPER_VLM_ENDPOINT` | Helper VLM endpoint for subject classification | example placeholder |
| `HELPER_VLM_MODEL` | Helper VLM model identifier | `replace-me` |
| `HELPER_VLM_API_KEY` | Helper VLM credential | `replace-me` |
| `HELPER_VLM_TIMEOUT_SECONDS` | Helper VLM request timeout | `60` |
| `HELPER_VLM_PROVIDER` | Helper VLM LiteLLM provider | `openai` |
| `HELPER_VLM_API_MODE` | Helper VLM API contract (`chat` or `responses`) | `chat` |
| `HELPER_VLM_REASONING_EFFORT` | Helper VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `MATH_INGESTION_VLM_ENDPOINT` | Math ingestion VLM endpoint for math problem extraction | example placeholder |
| `MATH_INGESTION_VLM_MODEL` | Math ingestion VLM model identifier | `replace-me` |
| `MATH_INGESTION_VLM_API_KEY` | Math ingestion VLM credential | `replace-me` |
| `MATH_INGESTION_VLM_TIMEOUT_SECONDS` | Math ingestion VLM request timeout | `120` |
| `MATH_INGESTION_VLM_PROVIDER` | Math ingestion VLM LiteLLM provider | `openai` |
| `MATH_INGESTION_VLM_API_MODE` | Math ingestion VLM API contract (`chat` or `responses`) | `chat` |
| `MATH_INGESTION_VLM_REASONING_EFFORT` | Math ingestion VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `ENGLISH_INGESTION_VLM_ENDPOINT` | English ingestion VLM endpoint for English problem extraction | example placeholder |
| `ENGLISH_INGESTION_VLM_MODEL` | English ingestion VLM model identifier | `replace-me` |
| `ENGLISH_INGESTION_VLM_API_KEY` | English ingestion VLM credential | `replace-me` |
| `ENGLISH_INGESTION_VLM_TIMEOUT_SECONDS` | English ingestion VLM request timeout | `120` |
| `ENGLISH_INGESTION_VLM_PROVIDER` | English ingestion VLM LiteLLM provider | `openai` |
| `ENGLISH_INGESTION_VLM_API_MODE` | English ingestion VLM API contract (`chat` or `responses`) | `chat` |
| `ENGLISH_INGESTION_VLM_REASONING_EFFORT` | English ingestion VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `GRADING_VLM_ENDPOINT` | Grading VLM endpoint for short-answer judging in practice and exams | example placeholder |
| `GRADING_VLM_MODEL` | Grading VLM model identifier | `replace-me` |
| `GRADING_VLM_API_KEY` | Grading VLM credential | `replace-me` |
| `GRADING_VLM_TIMEOUT_SECONDS` | Grading VLM request timeout | `60` |
| `GRADING_VLM_PROVIDER` | Grading VLM LiteLLM provider | `openai` |
| `GRADING_VLM_API_MODE` | Grading VLM API contract (`chat` or `responses`) | `chat` |
| `GRADING_VLM_REASONING_EFFORT` | Grading VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `PREVIEW_EXTRACTING_WINDOW_SECONDS` | Stale preview recovery window | `150` |
| `MATH_SOLUTION_VLM_ENDPOINT` | Math solution generation VLM endpoint | example placeholder |
| `MATH_SOLUTION_VLM_MODEL` | Math solution generation VLM model identifier | `replace-me` |
| `MATH_SOLUTION_VLM_API_KEY` | Math solution generation VLM credential | `replace-me` |
| `MATH_SOLUTION_VLM_TIMEOUT_SECONDS` | Math solution generation VLM request timeout | `120` |
| `MATH_SOLUTION_VLM_PROVIDER` | Math solution generation VLM LiteLLM provider | `openai` |
| `MATH_SOLUTION_VLM_API_MODE` | Math solution VLM API contract (`chat` or `responses`) | `chat` |
| `MATH_SOLUTION_VLM_REASONING_EFFORT` | Math solution VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`/`max`). Use `max` with a provider and model that support it in the selected API mode. | `high` |
| `ENGLISH_SOLUTION_VLM_ENDPOINT` | English solution generation VLM endpoint | example placeholder |
| `ENGLISH_SOLUTION_VLM_MODEL` | English solution generation VLM model identifier | `replace-me` |
| `ENGLISH_SOLUTION_VLM_API_KEY` | English solution generation VLM credential | `replace-me` |
| `ENGLISH_SOLUTION_VLM_TIMEOUT_SECONDS` | English solution generation VLM request timeout | `120` |
| `ENGLISH_SOLUTION_VLM_PROVIDER` | English solution generation VLM LiteLLM provider | `openai` |
| `ENGLISH_SOLUTION_VLM_API_MODE` | English solution VLM API contract (`chat` or `responses`) | `chat` |
| `ENGLISH_SOLUTION_VLM_REASONING_EFFORT` | English solution VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `MATH_COACHING_VLM_ENDPOINT` | Math coaching VLM endpoint | example placeholder |
| `MATH_COACHING_VLM_MODEL` | Math coaching VLM model identifier | `replace-me` |
| `MATH_COACHING_VLM_API_KEY` | Math coaching VLM credential | `replace-me` |
| `MATH_COACHING_VLM_TIMEOUT_SECONDS` | Math coaching VLM request timeout | `60` |
| `MATH_COACHING_VLM_PROVIDER` | Math coaching VLM LiteLLM provider | `openai` |
| `MATH_COACHING_VLM_API_MODE` | Math coaching VLM API contract (`chat` or `responses`) | `chat` |
| `MATH_COACHING_VLM_REASONING_EFFORT` | Math coaching VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `ENGLISH_COACHING_VLM_ENDPOINT` | English coaching VLM endpoint | example placeholder |
| `ENGLISH_COACHING_VLM_MODEL` | English coaching VLM model identifier | `replace-me` |
| `ENGLISH_COACHING_VLM_API_KEY` | English coaching VLM credential | `replace-me` |
| `ENGLISH_COACHING_VLM_TIMEOUT_SECONDS` | English coaching VLM request timeout | `60` |
| `ENGLISH_COACHING_VLM_PROVIDER` | English coaching VLM LiteLLM provider | `openai` |
| `ENGLISH_COACHING_VLM_API_MODE` | English coaching VLM API contract (`chat` or `responses`) | `chat` |
| `ENGLISH_COACHING_VLM_REASONING_EFFORT` | English coaching VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `VARIANT_GENERATOR_VLM_REASONING_EFFORT` | Variant generator VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `VARIANT_VALIDATOR_VLM_REASONING_EFFORT` | Variant validator VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `VARIANT_VALIDATOR2_VLM_REASONING_EFFORT` | Second variant validator VLM reasoning effort (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) | `high` |
| `SOLUTION_WORKER_POLL_INTERVAL_SECONDS` | Solution worker poll interval | `5` |
| `SOLUTION_TASK_TIMEOUT_MINUTES` | Solution task timeout | `10` |
| `SOLUTION_MAX_RETRIES` | Solution max retries | `3` |
| `SESSION_COOKIE_NAME` | Session cookie name | `ll_session` |
| `SESSION_SECURE` | HTTPS-only session cookie toggle | `false` |
| `SESSION_SAMESITE` | Session cookie same-site policy | `lax` |
| `PROBLEM_SELECTION_COOLDOWN_DAYS` | Days before revisiting a correctly answered problem | `7` |
| `PROBLEM_SELECTION_LAST_WRONG_WEIGHT` | Weight for problems last answered incorrectly | `1.0` |
| `PROBLEM_SELECTION_FAILURE_RATE_WEIGHT` | Weight for problems with high failure rates | `1.0` |
| `PROBLEM_SELECTION_RECENCY_WEIGHT` | Weight for recently tested problems | `1.0` |
| `PROBLEM_SELECTION_MIN_AGE_DAYS` | Minimum age (days) before a problem appears in practice or exams | `3` |
| `WEEKLY_XP_GOAL` | Weekly XP display goal for Home ("This week's XP") and Settings (Experience → Weekly XP Goal); positive integer, read from the runtime `backend/.env` at startup — restart the backend process (or recreate the Compose container) to apply | `50` |
| `LITELLM_LOCAL_MODEL_COST_MAP` | Skip LiteLLM's remote model-cost-map fetch and use the bundled copy | `True` in tests |

### AI tutoring VLM notes

- All VLM requests go through LiteLLM. Each role's `*_VLM_PROVIDER` setting selects the LiteLLM provider prefix; the effective model sent to LiteLLM is `<provider>/<model>`. One exception: the LearnLoop `photonmark` adapter value routes through LiteLLM's `openai` implementation while keeping the configured identity (see below).
- Each role's `*_VLM_API_MODE` setting independently selects the API contract:
  - `chat` (default): Uses LiteLLM's `acompletion()` with OpenAI Chat Completions payload (`messages`, `image_url` content parts).
  - `responses`: Uses LiteLLM's `aresponses()` with native Responses API payload (`instructions`, `input` with `input_text`/`input_image`, structured-output schema).
- The `*_ENDPOINT` variable is forwarded as LiteLLM's `api_base`. For the default `openai` provider it must be an OpenAI-compatible base URL.
- LiteLLM fetches a remote model cost map on first use; on restricted networks that costs ~25s of retries before it falls back to the bundled copy. Set `LITELLM_LOCAL_MODEL_COST_MAP=True` to skip it. In the full compose deployment the `app` service reads `./backend/.env`, so place the variable there for the Docker path.
- Helper VLM classifies uploaded images as math or English and routes to the matching ingestion VLM.
- Math and English ingestion VLMs handle subject-specific image extraction and problem structuring.
- Grading VLM is used for short-answer correctness judgement in practice and exams (generic, not subject-specific).
- Math and English solution VLMs generate background canonical solutions per subject.
- Math and English coaching VLMs provide live tutoring responses per subject.

#### Responses API example

To configure a role for an endpoint that requires the Responses API (e.g., `gpt-5.6-luna`):

```bash
GRADING_VLM_ENDPOINT=https://codex.photonmark.com/openai/v1
GRADING_VLM_MODEL=gpt-5.6-luna
GRADING_VLM_API_KEY=your-key
GRADING_VLM_PROVIDER=openai
GRADING_VLM_API_MODE=responses
```

#### Photonmark adapter (`*_VLM_PROVIDER=photonmark`, issue #704)

`photonmark` is a LearnLoop provider adapter, not a LiteLLM provider. Photonmark's
gateway answers non-streaming Responses requests with HTTP 200, a
`text/event-stream` body containing a synthetic `response.in_progress` keepalive
frame, and then a bare complete Responses JSON object — a shape the LiteLLM SDK
cannot parse on its own. The adapter sends requests through LiteLLM's OpenAI
implementation and recovers that already-received successful result without a
second HTTP request. Settings output and variant provenance keep the configured
`photonmark` identity.

- Explicit per-role opt-in only: set `*_VLM_PROVIDER=photonmark` on the relevant
  profile. There is no hostname- or model-based detection, and `provider=openai`
  never gains Photonmark recovery.
- Protocol independence: `*_VLM_API_MODE` stays independent. The keepalive
  recovery applies to Responses calls; Photonmark chat mode uses the OpenAI chat
  route with normal error handling (its gateway rejects chat image content).
- Rollout order: deploy the adapter code BEFORE opting a profile in — an older
  deployment fails `photonmark` profiles at the SDK layer before any request.
- Known limitation: only the observed keepalive-plus-final-JSON envelope is
  recovered. Any other body (heartbeats without a terminal result, malformed or
  multiple JSON objects, failed/incomplete results, provider errors) keeps the
  normal failure path; genuine HTTP errors are never retried by the recovery.

Example:

```bash
MATH_INGESTION_VLM_ENDPOINT=https://codex.photonmark.com/openai/v1
MATH_INGESTION_VLM_MODEL=gpt-5.6-luna
MATH_INGESTION_VLM_API_KEY=your-key
MATH_INGESTION_VLM_PROVIDER=photonmark
MATH_INGESTION_VLM_API_MODE=responses
MATH_INGESTION_VLM_REASONING_EFFORT=high
```

#### Chat API example (default)

The default `chat` mode preserves existing behavior for MiniMax, Kimi, and Ollama models:

```bash
GRADING_VLM_ENDPOINT=https://api.minimax.example/v1
GRADING_VLM_MODEL=MiniMax-M3
GRADING_VLM_API_KEY=your-key
GRADING_VLM_PROVIDER=openai
GRADING_VLM_API_MODE=chat
```

#### Ollama example

To point a role at a local Ollama instance with a vision-capable model (e.g. `llama3.2-vision`):

```bash
MATH_INGESTION_VLM_PROVIDER=ollama
MATH_INGESTION_VLM_MODEL=llama3.2-vision
MATH_INGESTION_VLM_ENDPOINT=http://localhost:11434
MATH_INGESTION_VLM_API_KEY=ollama
```

## Health checks and parity notes

- `mongodb` is only healthy after replica-set initialization succeeds.
- `rustfs` is only healthy after both API and console endpoints respond.
- `app` waits for MongoDB and RustFS before launching and is only healthy when dependency probes and the API health endpoint succeed.
- `frontend` serves the same built SPA that Vite produces and proxies `/api` traffic to the `app` service for compose parity.
