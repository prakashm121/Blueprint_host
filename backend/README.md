# Blueprint — Backend

FastAPI service powering the Blueprint placement-prep platform: Supabase-authenticated API, a resilient multi-model AI subsystem (`AIGateway`, `ModelRouter`, Redis `ModelHealthRegistry` circuit breaker), hybrid Mentor/Teacher SSE pipeline with stampede-safe snapshot caching, a Postgres-backed Interview Hub (DSA + Q&A + quiz + AI restock), inline threadpool resume analysis, and a Celery Worker + Beat outbox consumer with automatic retention cleanup. See [`../ARCHITECTURE.md`](../ARCHITECTURE.md) for full layered system diagrams.

---

## Table of contents

- [Tech stack](#tech-stack)
- [Architecture](#architecture)
- [Project structure](#project-structure)
- [Quick start — local dev](#quick-start--local-dev)
- [Environment variables](#environment-variables)
- [Database & models](#database--models)
- [API overview](#api-overview)
- [AI Gateway](#ai-gateway)
- [Background jobs](#background-jobs)
- [Caching](#caching)
- [Rate limiting](#rate-limiting)
- [Load testing](#load-testing)
- [Security](#security)
- [Interview Hub content bank](#interview-hub-content-bank)
- [Deployment](#deployment)
- [Known gaps / tech debt](#known-gaps--tech-debt)

---

## Tech stack

| Layer | Technology | Notes |
|---|---|---|
| API framework | FastAPI + Uvicorn | |
| ORM | SQLAlchemy 2.x | |
| Database | PostgreSQL (via Supabase) | |
| Migrations | Alembic | `21` migrations in `alembic/versions/` |
| Auth | Supabase (Google OAuth) | verified server-side by calling Supabase's own `/auth/v1/user` API — no local password/JWT-issuing flow |
| Cache / Celery broker | Redis (Upstash-compatible) | Celery broker, response cache, atomic versioned snapshots, & distributed circuit breaker |
| Background tasks | Celery Worker + single-instance Beat | `process_outbox` (`MENTOR_CONTEXT_INVALIDATE` drain & retention cleanup); resume runs in `asyncio.to_thread` |
| AI | Google Gemini, via `google-genai` SDK | `app/ai/{gateway,router,health_registry,errors}.py` |
| PDF parsing | `pdfminer.six` | resume text extraction |

Dependencies are deliberately minimal: `passlib` and `python-jose` (leftovers from an earlier local-JWT design) were removed — user metadata now comes from Supabase's verified response, so no JWT library is needed. Versions in `requirements.txt` use `>=` floors with no lockfile (see [Known gaps](#known-gaps--tech-debt)).

---

## Architecture

```mermaid
flowchart LR
    FE["Vercel<br/>React SPA"] -->|HTTPS| API["FastAPI + Middleware<br/>main.py"]
    API -->|session verify + SQLAlchemy| SB[("Supabase<br/>Postgres + Auth")]
    API -->|Router + Circuit Breaker + Gateway| GEM["Gemini API<br/>app/ai/*"]
    API -->|Snapshots, Health, Quotas, Cache| REDIS[("Redis<br/>Upstash")]
    BEAT["Celery Beat<br/>(60s)"] -->|broker| REDIS
    REDIS --> WORKER["Celery Worker (--pool=solo)<br/>process_outbox"]
    WORKER -->|FOR UPDATE SKIP LOCKED + cleanup| SB
    WORKER -->|Lua Monotonic Sync| REDIS
    GH["GitHub Actions<br/>planner-reminders + quiz-restock"] -->|cron POST, X-Internal-Secret| API
```

> Detailed multi-layer diagrams (Middleware stack, Circuit Breaker state machine, Mentor/Teacher classifier, Stampede-safe context cache, and Transactional Outbox lease fencing) live in [`../ARCHITECTURE.md`](../ARCHITECTURE.md).

- **Auth**: the frontend authenticates entirely through Supabase (Google OAuth). The backend never issues its own tokens — `app/api/deps.py` takes the Supabase access token from the `Authorization: Bearer` header only (cookie auth was removed), verifies it by calling Supabase's own API (5s timeout), and JIT-provisions a local `User`/`Profile` row on first sight. Verified tokens are cached for **60 seconds** (keyed by a hash of the token), so sign-out or revocation in Supabase takes effect within a minute. An existing local account is only linked by email if Supabase reports the email as confirmed. `app/api/auth.py` only exposes `GET /me`.
- **Celery Worker + Beat (Outbox) & External Crons**: Resume analysis (`process_resume_task`) runs inline via `asyncio.to_thread()` inside `POST /resume/upload`. Scheduled planner-reminder scans and 6-hourly quiz restocking are triggered by GitHub Actions hitting `/api/v1/internal/scan-planner-reminders` and `/api/v1/internal/quiz-restock` (`X-Internal-Secret`). Meanwhile, the existing Celery Worker + single-instance Celery Beat process drains transactional `MENTOR_CONTEXT_INVALIDATE` outbox events on `OUTBOX_POLL_SECONDS` (`60s` default) with `claim_token` fencing, exponential retry backoff, a PostgreSQL advisory lock, and automatic batched retention cleanup (`24h` processed / `7d` dead-letter).
- **AI Gateway (`app/ai/`)**: Comprises `gateway.py`, `router.py`, `health_registry.py`, and `errors.py` — handling task-specific fallback pools, TTFT + health ranking, Redis circuit breaking (`CLOSED`/`OPEN`/`HALF_OPEN`), adaptive thinking headroom separate from the `6000`-token visible response budget, and Pydantic `response_schema` enforcement.
- **Rate limiting** (`app/core/rate_limit.py`) protects every Gemini-backed feature plus a per-IP flood guard (`600` req/min) on the whole API — see [Rate limiting](#rate-limiting).

---

## Project structure

```
backend/
├── main.py                         # FastAPI app entry point, middleware stack, router registration
├── start.sh                        # uvicorn + celery worker + single-instance celery beat
├── bench_latency.py                # Live SSE/latency benchmark harness
├── requirements.txt
├── .env.example                    # full verified environment template matching app/core/config.py
├── scratch_seed_data.py            # one-off seed script for the Interview Hub tables
│
├── alembic/versions/                # 21 migrations
│
├── app/
│   ├── api/
│   │   ├── deps.py                 # get_current_user() — Supabase token verification + JIT provisioning
│   │   ├── auth.py                 # GET /me only
│   │   ├── profile.py              # GET/PATCH profile
│   │   ├── onboarding.py           # role/skills/goals wizard, triggers roadmap generation
│   │   ├── planner.py              # weekly plans + tasks (prioritizes in_progress milestones)
│   │   ├── roadmap.py              # role roadmap + milestones
│   │   ├── mentor.py               # AI mentor conversations (SSE streaming + telemetry)
│   │   ├── hub.py                  # DSA, Q&A, Quiz + SSE quiz generation + progress
│   │   ├── vault.py                # knowledge vault items
│   │   ├── assessments.py          # self-rated subject confidence
│   │   ├── notifications.py        # in-app notification feed
│   │   ├── resume.py               # resume upload (threadpool) + history
│   │   └── internal.py             # shared-secret cron triggers (reminders + quiz restock)
│   │
│   ├── models/                     # SQLAlchemy domain models (incl. OutboxEvent)
│   ├── repositories/               # mentor_context_repository.py (REPEATABLE READ snapshots)
│   │
│   ├── ai/
│   │   ├── gateway.py              # AIGateway (generate + generate_stream, budgets, thinking)
│   │   ├── router.py               # ModelRouter (task pools, TTFT + capability ranking)
│   │   ├── health_registry.py      # ModelHealthRegistry (Redis Circuit Breaker + Lua leases)
│   │   └── errors.py               # typed AIError hierarchy & error codes
│   │
│   ├── prompts/                    # LLM prompt builders, one package per feature
│   │   ├── mentor/                 # mentor.py, teacher.py
│   │   ├── resume/                 # analyzer.py
│   │   └── roadmap/                # roadmap_prompts.py
│   │
│   ├── services/
│   │   ├── context_builder.py      # builds weekly/daily/teacher AI contexts
│   │   ├── notification_service.py # creates in-app Notification rows
│   │   ├── quiz_generator.py       # Gemini quiz restock + SSE streaming generator
│   │   ├── mentor/                 # service, classifier, mentor_context, context_snapshot
│   │   ├── resume/                 # service (process_resume_task), analyzer, extractor, schemas
│   │   └── roadmap/                # service, schemas (WeeklyPlanOutput)
│   │
│   ├── workers/
│   │   ├── celery_app.py           # Celery Worker + Beat config (`beat_schedule`)
│   │   ├── tasks/outbox_tasks.py   # `process_outbox` periodic drain & cleanup task
│   │   ├── scheduler_jobs.py       # scan_due_planner_tasks() — GitHub Actions cron target
│   │   ├── outbox.py               # claim_token fencing, exp backoff, advisory lock, cleanup
│   │   ├── handlers.py             # MENTOR_CONTEXT_INVALIDATE strict handler (+ notif handlers)
│   │   └── event_types.py          # canonical outbox event constants
│   │
│   ├── core/
│   │   ├── config.py               # Settings (env vars)
│   │   ├── cache/                  # __init__.py (Redis/memory) + context_cache.py (Lua snapshots)
│   │   ├── request_context.py      # ASGI RequestDeadlineMiddleware + RequestContext budgets
│   │   ├── telemetry.py            # Non-blocking queue + ASGI streaming latency telemetry
│   │   ├── rate_limit.py           # burst/daily limiters + per-IP flood-guard middleware
│   │   └── role_skills.py          # static role → skill taxonomy
│   │
│   └── db/session.py                # SessionLocal, Base, get_db, init_db
│
└── csv/                             # seed data for the Interview Hub (git-ignored in spirit, present here)
    ├── seed_interview_questions_clean.csv
    ├── seed_quiz_questions.csv
    └── ultimate_master_coding_questions.csv
```

---

## Quick start — local dev

Requires PostgreSQL (or a Supabase project) and Redis.

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
# fill in DATABASE_URL, REDIS_URL, GEMINI_API_KEY, SUPABASE_URL, SUPABASE_JWT_SECRET, INTERNAL_TRIGGER_SECRET
alembic upgrade head
uvicorn main:app --reload
```

- API: http://localhost:8000
- Swagger docs: http://localhost:8000/docs (disabled when `APP_ENV=production`)

The Celery worker and Beat scheduler process transactional outbox invalidations and automatic retention cleanup:

```powershell
celery -A app.workers.celery_app worker --loglevel=info --pool=solo --without-gossip --without-mingle --without-heartbeat
celery -A app.workers.celery_app beat --loglevel=info
```

To test scheduled internal endpoints locally:

```powershell
curl -X POST http://localhost:8000/api/v1/internal/scan-planner-reminders -H "X-Internal-Secret: <your INTERNAL_TRIGGER_SECRET>"
curl -X POST http://localhost:8000/api/v1/internal/quiz-restock -H "X-Internal-Secret: <your INTERNAL_TRIGGER_SECRET>"
```

No Dockerfile or `docker-compose.yml` exists in this repo — local dev is native (venv + your own Postgres/Redis), and deployment is a single Render Web Service via `start.sh`. See [Deployment](#deployment).

---

## Environment variables

The real list, matching `app/core/config.py` and `.env.example`:

```env
APP_ENV=development              # set to `production` on Render: disables /docs, /redoc and /openapi.json
SECRET_KEY=                      # unused for auth (Supabase handles that); random per-process default if unset
DATABASE_URL=postgresql+psycopg://user:pass@host:5432/db
FRONTEND_URL=http://localhost:5173   # CORS allow-origin

# Supabase (auth)
SUPABASE_URL=
SUPABASE_JWT_SECRET=
SUPABASE_ANON_KEY=              # optional: publishable key for the server-side token check (has a built-in default)

# Gemini & AI Gateway
GEMINI_API_KEY=
GEMINI_MODEL=gemini-3.5-flash
GEMINI_TEMPERATURE=0.7
GEMINI_MAX_TOKENS=8192
GEMINI_TOP_P=0.95
GEMINI_TOP_K=40
GEMINI_CONCURRENCY=10
GEMINI_REQUEST_TIMEOUT=120.0
AI_INCLUDE_EXPERIMENTAL_MODELS=false
MENTOR_TOTAL_TIMEOUT_SECONDS=45.0
MENTOR_PRETOKEN_TIMEOUT_SECONDS=35.0
TEACHER_TOTAL_TIMEOUT_SECONDS=90.0
TEACHER_PRETOKEN_TIMEOUT_SECONDS=38.0
AI_TTFT_TIMEOUT_SECONDS=9.0
AI_RETRY_TTFT_TIMEOUT_SECONDS=5.0
AI_FALLBACK_BUDGET_SECONDS=16.0
AI_GREETING_TTFT_TIMEOUT_SECONDS=2.0
AI_GREETING_FALLBACK_BUDGET_SECONDS=3.5
AI_STREAM_IDLE_TIMEOUT_SECONDS=15.0
AI_FINALIZATION_RESERVE_SECONDS=4.0
AI_MAX_FALLBACK_ATTEMPTS=4
AI_PER_MODEL_CONCURRENCY=4
AI_GLOBAL_SEMAPHORE_WAIT_CAP_SECONDS=2.0
AI_HEALTH_PROBE_TTL_SECONDS=15
AI_HEALTH_MIN_SAMPLES_FOR_LATENCY=5
AI_HEALTH_MAX_COOLDOWN_SECONDS=600.0
AI_HEALTH_TTFT_MAX_AGE_SECONDS=900.0
AI_HEALTH_REDIS_TTL_SECONDS=1800
AI_RETRY_AFTER_MAX_SECONDS=1800.0
AI_CLASSIFICATION_TIMEOUT_SECONDS=2.5
AI_ENABLE_ADAPTIVE_THINKING=true
AI_ENABLE_HYBRID_ROUTING=true
AI_HYBRID_ROUTING_CONFIDENCE_THRESHOLD=0.6

# Context snapshots & Telemetry
APP_CALENDAR_TIMEZONE=Asia/Kolkata
CONTEXT_BUILD_MAX_WORKERS=4
CONTEXT_BUILD_MAX_ADMISSION=4
CONTEXT_BUILD_DB_STATEMENT_TIMEOUT_MS=2500
CONTEXT_SNAPSHOT_TTL_SECONDS=3600
CONTEXT_LOCK_TTL_SECONDS=30
ENABLE_TELEMETRY=true
TELEMETRY_QUEUE_MAX_SIZE=1000
TELEMETRY_HISTORY_SIZE=1000

# Redis & Celery Outbox
REDIS_URL=redis://localhost:6379/0
CACHE_BACKEND=redis              # 'redis' when REDIS_URL is configured; 'memory' for Redis-less local dev/tests
REDIS_SOCKET_TIMEOUT_SECONDS=2.0
REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS=2.0
CELERY_BROKER_URL=               # optional — falls back to REDIS_URL if unset
WORKER_MODE=celery

# Outbox consumer, backoff & retention cleanup
OUTBOX_BATCH_SIZE=50
OUTBOX_MAX_ATTEMPTS=5
OUTBOX_POLL_SECONDS=60
OUTBOX_MAX_DRAIN_BATCHES=10
OUTBOX_DRAIN_MAX_SECONDS=45.0
OUTBOX_PROCESSING_TIMEOUT_SECONDS=300
OUTBOX_RETRY_BASE_SECONDS=30
OUTBOX_RETRY_MAX_SECONDS=300
OUTBOX_PROCESSED_RETENTION_HOURS=24
OUTBOX_DEAD_LETTER_RETENTION_DAYS=7
OUTBOX_CLEANUP_BATCH_SIZE=500

# Internal cron triggers (GitHub Actions → /internal/*)
INTERNAL_TRIGGER_SECRET=

# Rate limits — all optional, defaults shown. "Day" = IST calendar day.
GLOBAL_RATE_LIMIT_PER_MINUTE=600          # per IP; 0 disables
MENTOR_MAX_PER_MINUTE=6
MENTOR_MAX_PER_DAY=60
MENTOR_MAX_PER_CONVERSATION=40
MENTOR_MAX_NEW_CONVERSATIONS_PER_DAY=30
MENTOR_MAX_MESSAGE_CHARS=4000
RESUME_MAX_NEW_UPLOADS_PER_DAY=2
PLANNER_DAILY_AI_PER_DAY=6
PLANNER_WEEKLY_AI_PER_DAY=5
ROADMAP_GENERATIONS_PER_DAY=5
QUIZ_GENERATION_PER_MINUTE=3
QUIZ_GENERATION_DAILY_LIMIT=5

# Trusted proxy IP resolution (opt-in with verified proxy CIDRs)
TRUST_PROXY_HEADERS=false
TRUSTED_PROXY_HOSTS=             # comma-separated verified proxy IPs/CIDRs (wildcards rejected)
TRUST_CF_ENTERPRISE_TRUE_CLIENT_IP=false
TRUST_X_FORWARDED_FOR=false
```

---

## Database & models

```bash
alembic upgrade head
```

| Model | Table | Purpose |
|---|---|---|
| `User` | `users` | Supabase-linked account row (JIT-provisioned on first login) |
| `Profile` | `profiles` | Name, college, target role, socials |
| `UserSkillAssessment` | `user_skill_assessments` | Self-rated confidence per skill |
| `DashboardStatistics` | `dashboard_statistics` | Denormalised readiness snapshot |
| `WeeklyPlan` / `PlannerTask` | `weekly_plans` / `planner_tasks` | Weekly prep plan and its tasks |
| `RoleRoadmap` / `RoadmapMilestone` | `role_roadmaps` / `roadmap_milestones` | AI-generated role-specific roadmap |
| `MentorConversation` / `MentorMessage` | `mentor_conversations` / `mentor_messages` | AI mentor chat history |
| `DSAProblem` | `dsa_problems` | Coding problems (Interview Hub) |
| `InterviewQuestion` | `interview_questions` | Open-ended interview Q&A |
| `QuizQuestion` | `quiz_questions` | MCQ bank |
| `UserCodingProgress` / `UserQuizSession` | `user_coding_progress` / `user_quiz_sessions` | Per-user solve/attempt tracking |
| `VaultItem` | `vault_items` | Bookmarks, AI insights, personal notes |
| `Notification` | `notifications` | In-app notification feed |
| `ResumeAnalysis` | `resume_analyses` | Resume upload + AI feedback + audit trail (`model`, `prompt_version`, `scoring_version`) |
| `OutboxEvent` | `outbox_events` | Transactional outbox for `MENTOR_CONTEXT_INVALIDATE` (`claim_token`, `claimed_at`, `next_attempt_at`, `dead_lettered_at`) |

---

## API overview

All routes are prefixed `/api/v1/`.

**Auth & profile**
| Method | Path | Description |
|---|---|---|
| `GET` | `/auth/me` | Current user info (JIT-provisioned from the verified Supabase session) |
| `GET` / `PATCH` | `/profile` | Get / update profile |

**Onboarding & assessments**
| Method | Path | Description |
|---|---|---|
| `GET` | `/onboarding/catalog` | Assessment catalog |
| `GET` | `/onboarding/role-skills-catalog` | Skills list per target role |
| `GET` | `/onboarding/status` | Onboarding progress |
| `POST` | `/onboarding/role-skills` | Submit role + skills step |
| `POST` | `/onboarding/goals` | Submit goals step |
| `POST` | `/onboarding/generate-roadmap` | AI roadmap generation (synchronous), finalizes onboarding |
| `GET` / `PATCH` | `/assessments/subjects` | Self-rated subject confidence |

**Planner & roadmap**
| Method | Path | Description |
|---|---|---|
| `POST` | `/planner/daily` | Generate/fetch daily breakdown |
| `GET` | `/planner/plans` | Active weekly plan |
| `POST` | `/planner/plans` | Create weekly plan (AI-generated) |
| `POST` | `/planner/plans/{plan_id}/tasks` | Add task |
| `PATCH` | `/planner/tasks/{task_id}` | Update task (completing one sets `completed_at` directly) |
| `DELETE` | `/planner/tasks/{task_id}` | Delete task |
| `GET` | `/roadmap` | Get role roadmap |
| `PATCH` | `/roadmap/milestones/{id}` | Update milestone status |

**Interview Hub**
| Method | Path | Description |
|---|---|---|
| `GET` | `/hub/coding`, `/hub/coding/{id}` | DSA problem list / detail |
| `GET` | `/hub/interview`, `/hub/interview/{id}` | Q&A list / detail |
| `GET` | `/hub/quiz` | MCQ list |
| `GET` | `/hub/quiz/inventory` | Available quiz inventory summary |
| `POST` | `/hub/quiz/generate/stream` | Authenticated (`get_current_user`) SSE quiz generation (`3/min`, `QUIZ_GENERATION_DAILY_LIMIT`) |
| `POST` | `/hub/quiz/attempt` | Submit quiz attempt |
| `GET` | `/hub/stats/quiz`, `/hub/stats/dsa` | Per-user stats |
| `GET` / `POST` | `/hub/coding/{id}/progress` | Get / mark solve progress |

**AI Mentor**
| Method | Path | Description |
|---|---|---|
| `GET` / `POST` | `/mentor/conversations` | List / create conversations |
| `GET` | `/mentor/conversations/{id}` | Conversation detail |
| `POST` | `/mentor/conversations/{id}/stream` | Hybrid-routed SSE AI Mentor/Teacher reply |

**Vault, notifications, resume**
| Method | Path | Description |
|---|---|---|
| `GET` / `GET` / `POST` / `DELETE` | `/vault`, `/vault/saved-ids`, `/vault/{id}` | Knowledge vault CRUD & saved ID lookup |
| `GET` | `/notifications/unread-count`, `/notifications` | Notification feed |
| `PATCH` / `POST` | `/notifications/{id}/read`, `/notifications/read-all` | Mark read |
| `POST` | `/resume/upload` | Same file as earlier → returns existing analysis (free). New file → 2/day limit, processes PDF + AI ATS in `asyncio.to_thread()` |
| `GET` | `/resume/history`, `/resume/{analysis_id}` | Resume analysis history / detail |

**Internal / ops**
| Method | Path | Description |
|---|---|---|
| `POST` | `/internal/scan-planner-reminders` | Shared-secret-protected; runs the planner-reminder scan on demand (GitHub Actions hourly) |
| `POST` | `/internal/quiz-restock` | Shared-secret-protected; refills quiz scopes via Gemini (GitHub Actions every 6h) |
| `GET` | `/status/workers` | Outbox backlog counts & worker mode (requires login) |
| `GET` | `/health` | Liveness check |

---

## AI Gateway & Circuit Breaker

Every Gemini call goes through [`app/ai/`](app/ai/gateway.py) (`AIGateway`, `ModelRouter`, `ModelHealthRegistry`):

1. **Health-Aware Routing (`router.py`)**: Picks a task-specific candidate pool (`GEMINI_MENTOR_MODELS`, `GEMINI_RESUME_MODELS`, `GEMINI_ROADMAP_MODELS`, `GEMINI_LIGHT_MODELS`) and ranks eligible models by `(tier, capability_bucket, recovery_status, TTFT_group, ttft_bucket, recent_bad, orig_idx)`, falling back cleanly to static pool order in degraded mode if Redis is unreachable.
2. **Redis Circuit Breaker (`health_registry.py`)**: Tracks `CLOSED` / `OPEN` / `HALF_OPEN` state across workers in Redis with Lua single-winner probe leases (`15s` TTL), escalating cooldowns (`60s -> 180s -> 600s`), and `Retry-After` preservation.
3. **Structured Schemas & Thinking Budgets (`gateway.py`)**: Uses Pydantic `response_schema` for JSON endpoints (`ResumeFeedback`, `WeeklyPlanOutput`), enforces `6000`-token visible response limits (`200` for generated greetings) separately from adaptive thinking headroom, and respects `RequestContext` pre-token/generation/finalization budgets.

---

## Background jobs & Outbox Consumer

**Celery Worker + single-instance Celery Beat** drain transactional `MENTOR_CONTEXT_INVALIDATE` rows inserted by `bump_mentor_context_version()`:
- Claims pending rows in batches with PostgreSQL `FOR UPDATE SKIP LOCKED`, `claim_token` + `claimed_at` leases, and single-increment attempt tracking (`TX1` committed before Redis calls).
- Updates Redis via strict monotonic Lua sync (`_LUA_MONOTONIC_SET_VERSION`) and conditionally marks rows `processed` (`claim_token` verified) or schedules bounded exponential retry backoff (`30s -> 300s`) up to `OUTBOX_MAX_ATTEMPTS` before transitioning to `dead_letter` (`dead_lettered_at`).
- Automatically prunes `processed` rows after `24h` (`OUTBOX_PROCESSED_RETENTION_HOURS`) and `dead_letter` rows after `7d` (`OUTBOX_DEAD_LETTER_RETENTION_DAYS`) in `500`-row batches.
- Overlapping drain runs are prevented by a PostgreSQL advisory lock (`pg_try_advisory_lock`) and a `45s` monotonic runtime cap.

**GitHub Actions Crons** call `/api/v1/internal/scan-planner-reminders` (hourly) and `/api/v1/internal/quiz-restock` (every 6h) with `X-Internal-Secret`. **Resume analysis** (`process_resume_task`) runs inline in `asyncio.to_thread()`.

---

## Caching

Redis serves four roles simultaneously (with in-memory dev fallback when `CACHE_BACKEND=memory`):

| Redis key prefix | TTL | Used by |
|---|---|---|
| Hub / Vault / Token caches | 60s–hours | `app/api/{deps,hub,vault}.py` |
| `mentor:context_version:{id}`, `mentor:context:{id}:v{n}` | 3600s + Lua lock | `app/core/cache/context_cache.py` |
| `ai:health:model:{name}`, `ai:health:probe:{name}` | 15s–1800s | `app/ai/health_registry.py` |
| Per-day AI quota counters | until IST midnight | `app/core/rate_limit.py` |

Cache primitives live in `app/core/cache/__init__.py` and atomic snapshot/outbox helpers live in `app/core/cache/context_cache.py`.

---

## Rate limiting

All limits live in `app/core/rate_limit.py` and are configurable via env vars (see [Environment variables](#environment-variables)). A "day" resets at **midnight IST**. Every rejection is an HTTP `429` with a human-readable `detail` and a `Retry-After` header (and still carries CORS headers, so the browser can read it).

| Feature | Limit | Counted from |
|---|---|---|
| Mentor — per conversation ("session") | 40 messages, then "start a new conversation" | `mentor_messages` table |
| Mentor — per day | 60 messages per user | `mentor_messages` table |
| Mentor — burst | 6 messages / minute | in memory |
| Mentor — misc | 30 new conversations/day; message ≤ 4,000 chars; `seed_context` ≤ 8 KB; `model_override` must be in the configured mentor model list (otherwise ignored) | DB / request validation |
| Resume upload | **Same file (same hash) as an existing analysis → returns that analysis, no AI call, no quota used.** A genuinely new file → 2 per day. Failed analyses don't count. Burst: 5 uploads / minute | `resume_analyses` table |
| Daily planner (Gemini) | 6 generations/day (cache hits free; strict `503` if configured Redis unavailable) | Redis Lua (`INCR`+`EXPIRE`), memory mode fallback |
| Weekly planner (Gemini) | 5/day (strict `503` if configured Redis unavailable) | Redis Lua, memory mode fallback |
| Roadmap generation (Gemini) | 5/day (strict `503` if configured Redis unavailable) | Redis Lua, memory mode fallback |
| Quiz generation stream (Gemini) | 3/min burst + `QUIZ_GENERATION_DAILY_LIMIT` (default 5/day; strict `503` if configured Redis unavailable) | `hit_window` + Redis Lua |
| Whole API | 600 requests / minute / IP (`/health`, `/`, and `/internal/*` exempt) | in-memory fixed window |

Design notes:
- **Algorithm & boundary trade-off:** Both burst windows and daily quotas use **fixed-window counters** (no sliding windows or token buckets) to keep Upstash Redis commands near zero. Fixed windows can permit up to ~`2×` burst across adjacent window boundaries (e.g., at `:59s` and `:00s`), which is acceptable for a coarse flood guard.
- **Process topology assumption:** In-memory burst counters (`enforce_window`) assume the documented single-process Uvicorn deployment (`start.sh`). If scaling to multiple workers/instances, move burst counters to Redis. When `_MAX_TRACKED_KEYS` (`20,000`) is exceeded after pruning expired entries, new untracked keys are rejected (`429`) rather than wiping active client counters.
- **Strict Gemini daily quotas:** `hit_daily()` atomically increments and sets IST-midnight TTL via one Lua script. When `CACHE_BACKEND=redis` and Redis is unreachable, strict Gemini endpoints (`planner_daily`, `planner_weekly`, `roadmap_generation`, `quiz_gen`) return HTTP `503` (`Retry-After: 30`) instead of downgrading to process-local memory.
- **Trusted proxy IP resolution:** `TrustedProxyMiddleware` (registered outside `RateLimitMiddleware` inside `CORSMiddleware`) validates the immediate TCP peer against verified `TRUSTED_PROXY_HOSTS` CIDRs before reading `CF-Connecting-IP` (primary) and optional `True-Client-IP` / right-to-left `X-Forwarded-For`. Never set `TRUSTED_PROXY_HOSTS="*"`.

---

## Load testing

Locust, run locally against the real `main.py` code on a disposable SQLite copy of the database — never against production. Full methodology, what's excluded and why, and how to reproduce it: [`backend/loadtest/README.md`](loadtest/README.md).

### API capacity (DB-bound endpoints, no AI)

25 seeded users, the real catalog CSVs (3,632 coding problems, ~34,000 interview questions, ~5,700 quiz questions), weighted traffic matching what the frontend actually calls. Staged from 20 to 400 concurrent simulated users:

![Throughput and latency vs concurrency](loadtest/docs/chart_1_capacity_curve.png)
![Failure rate vs concurrency](loadtest/docs/chart_2_failure_rate.png)

| Concurrent users | Requests/s | p50 | p95 | p99 | Failures |
|---:|---:|---:|---:|---:|---:|
| 20  | 31  | 4ms   | 14ms   | 33ms   | 0% |
| 50  | 76  | 4ms   | 18ms   | 46ms   | 0% |
| 100 | 149 | 5ms   | 27ms   | 56ms   | 0% |
| 200 | 269 | 26ms  | 230ms  | 810ms  | 0% |
| 400 | 282 | 600ms | 1.3s   | 4.4s   | 0.12% |

**Reading it**: throughput and latency both stay flat through 100 concurrent users, then latency jumps roughly 8× between 100 and 200 users (p95: 27ms → 230ms) while throughput only grows ~1.8×, and barely grows at all from 200 → 400 (269 → 282 req/s). Zero request failures through 200 users; failures only appear at 400, and they're `database is locked` — SQLite's single-writer limitation, not something the real Postgres connection pool (`pool_size=50, max_overflow=150`) would hit. The flat-then-knee shape from 100 → 200 users, well before SQLite contention shows up, points at FastAPI's default sync-route thread pool as the likelier ceiling — not confirmed further, flagged here as the next thing to check if real-world latency ever matches this pattern.

Per-endpoint, the slowdown between 100 and 200 users isn't even across the board — writes degrade harder than reads:

![p95 latency by endpoint, 100 vs 200 users](loadtest/docs/chart_3_endpoint_latency.png)

The global per-IP flood guard was verified separately, at its real default: a burst of 650 requests/minute from one IP got exactly 600 `200`s then `429`s from the 601st request on, each carrying the correct `Retry-After` header.

### AI-backed endpoints (real Gemini calls, lite models only)

A **separate**, deliberately small test — 5 concurrent users, 90 seconds, real billed Gemini API calls restricted to the lite model tier. Not a capacity test; see [`loadtest/README.md`](loadtest/README.md#the-ai-endpoint-test-locustfile_aipy-bootstrap_aipy) for why.

![Real Gemini latency per AI endpoint](loadtest/docs/chart_4_ai_endpoints.png)

| Endpoint | Calls | Failed | p50 | p90 |
|---|---:|---:|---:|---:|
| Mentor chat (streamed) | 25 | 0 | 0.8s | 5.2s |
| Generate roadmap | 9 | 0 | 8.3s | 22.0s |
| Weekly plan | 5 | 0 | 17ms* | 30ms* |
| Daily plan | 23 | 7† | — | 1.5s |

\* Only the first call per user actually reaches Gemini; the carry-over logic in `create_plan` means most repeat calls in a short window don't need new tasks generated, so most of these 5 requests never called the model.
† A SQLite-only artifact, not reachable on Postgres — same root cause as the `/planner/daily` exclusion in the capacity test above, this time triggered by tasks this same run's AI calls had just created.

**The actual ceiling for AI endpoints is Google's free-tier Gemini quota, not this app's code**: mid-run, the API started returning `429 RESOURCE_EXHAUSTED` — *"limit: 15, model: gemini-3.5-flash-lite"*, i.e. 15 requests/minute per lite model, project-wide. The app's circuit breaker (`app/ai/gateway.py`) correctly detected the repeated failures and started failing fast instead of continuing to hammer an exhausted model.

### Caveats

- Run on a developer machine, not Render's free-tier container — treat these as the *application's* ceiling, not Render's exact number.
- Auth and the database are both local (a stub and a SQLite file) — no real network round-trip, unlike the real Supabase Postgres connection.
- Two endpoints (`GET /hub/stats/dsa`, `POST /planner/daily`'s context build) hit a SQLite-only datetime round-trip gap and are excluded/noted above — confirmed not reproducible on Postgres. Detail in [`loadtest/README.md`](loadtest/README.md#two-endpoints-excluded-from-the-capacity-test-and-why).

### Real-Infrastructure Verification & Benchmarks (Supabase PG `:6543` + Supabase Auth + Upstash Redis + Gemini)

Executed via `.venv/Scripts/python.exe -m loadtest.run_real` against live PostgreSQL `17.12` (Supavisor transaction pooler `:6543`), live Supabase Auth (`real_supabase_jwt`), Upstash TLS Redis (`50.1 ms` PING + atomic Lua quotas), and real Gemini models:

![Real-infrastructure capacity curve](loadtest/docs/real_chart_1_capacity.png)
![Per-endpoint latency at 100 concurrent users](loadtest/docs/real_chart_2_endpoints.png)
![Live stack security and PostgreSQL outbox verification](loadtest/docs/real_chart_3_verification.png)
![Real Gemini AI endpoint latencies](loadtest/docs/real_chart_4_ai.png)

| Stage / Suite | Scope | Requests | Failures | RPS | p50 | p95 | p99 |
|---|---|---:|---:|---:|---:|---:|---:|
| HTTP 20 users (`20s`) | Real JWT + PG `:6543` + Redis | 342 | 0 (0.0%) | 17.12 | 380 ms | 1400 ms | 1600 ms |
| HTTP 50 users (`20s`) | Real JWT + PG `:6543` + Redis | 888 | 0 (0.0%) | 41.30 | 370 ms | 1200 ms | 1700 ms |
| HTTP 100 users (`20s`) | Real JWT + PG `:6543` + Redis | 233 | 0 (0.0%) | 35.69 | 520 ms | 1600 ms | 2300 ms |
| AI 5 users (`90s`, isolated) | Quiz SSE, Mentor SSE, Roadmap, Weekly/Daily Plan | 27 | 0 (0.0%) | — | 14.0 s | 26.0 s | — |
| Outbox 8 workers | `FOR UPDATE SKIP LOCKED` + `claim_token` + cleanup | 217 drained | 0 dups | 8.84 ev/s | — | — | — |

---

## Security

Behaviours worth knowing about (verified in code):

- **Auth**: bearer token only; 60s verified-token cache; generic error messages (no internals leaked to clients, no token claims logged); email-based account linking requires a confirmed email.
- **Authorization**: every ID-based endpoint filters by the current user (roadmap `GET`/`PATCH` were fixed to do so — previously any user could read the newest roadmap and edit any milestone).
- **Resume upload**: `.pdf` name + `%PDF-` magic-byte check, body read capped at 5 MB + 1 byte (not fully buffered first), sanitised filename, processed inline via `asyncio.to_thread()`.
- **Profile input**: max lengths match DB column sizes; `linkedin_url`/`avatar_url` must start with `http(s)://` (blocks `javascript:` URLs).
- **Transport**: Redis connections (Celery broker and cache) verify TLS certificates (`CERT_REQUIRED`).
- **Internal endpoint**: `X-Internal-Secret` compared in constant time (`hmac.compare_digest`); fails closed with 503 if the secret isn't configured.
- **Surface**: `/docs`, `/redoc`, `/openapi.json` are disabled when `APP_ENV=production`; `/status/workers` requires login.
- **CI**: the GitHub workflow declares `permissions: {}` and passes secrets through `env:`.

---

## Interview Hub content bank

~43,000 rows across three tables, seeded from CSVs in `backend/csv/` by `backend/scratch_seed_data.py`:

| Table | Rows | Contents |
|---|---|---|
| `dsa_problems` | 3,632 | Coding problems, full content + code snippets |
| `interview_questions` | 33,807 | Open-ended Q&A across category/skill/role |
| `quiz_questions` | 5,816 | MCQs, 4 options + correct answer |

The seed script checks `count() == 0` before writing, so it's safe to re-run, but **it currently hardcodes an old repo path** (`E:\WebSite\Blueprint\backend\...`, missing the `_host` suffix this repo actually has) — it needs a path fix before it'll run here. See [Known gaps](#known-gaps--tech-debt).

---

## Deployment

One Render free Web Service running `start.sh` (`uvicorn` + Celery Worker + single-instance Celery Beat). No Dockerfile, `docker-compose.yml`, or `render.yaml` exist in this repo — the service is configured directly in the Render dashboard (root directory `backend`, build `pip install -r requirements.txt`, start `bash start.sh`).

Set `APP_ENV=production` and `CACHE_BACKEND=redis` on Render (turns off the interactive API docs and enforces strict Redis outbox verification). Redis is Upstash (free tier). Scheduled planner-reminder scans (hourly) and quiz restocks (every 6h) run via GitHub Actions (`.github/workflows/planner-reminders.yml`, `.github/workflows/quiz-restock.yml`), requiring secrets `RENDER_APP_URL` and `INTERNAL_TRIGGER_SECRET`.

---

## Known gaps / tech debt

Documented honestly rather than silently glossed over:

- **No email is actually sent anywhere.** All notifications are in-app `Notification` rows only; `backend/.env.example` has been synced with `app/core/config.py`.
- **Single-instance Beat constraint.** Running Celery Beat inside `start.sh` assumes one Render Web Service instance; scaling horizontally later requires extracting Beat to a singleton process (though the PostgreSQL advisory lock protects overlapping outbox drains).
- **`scratch_seed_data.py` hardcodes a stale absolute path** to a differently-named clone of this repo — fix the path before relying on it to seed a fresh environment.
- **Supabase publishable key has a built-in default** in `app/core/config.py` (`SUPABASE_ANON_KEY`) so existing deployments keep working. It's a public-by-design key, but set `SUPABASE_ANON_KEY` explicitly per environment (staging vs prod) and drop the default.
- **`TRUSTED_PROXY_HOSTS` must be configured on Render.** Without verified proxy CIDRs + `TRUST_PROXY_HEADERS=true`, `RateLimitMiddleware` keys on the ingress proxy socket peer rather than `CF-Connecting-IP`.
- **No dependency lockfile.** `requirements.txt` uses `>=` floors, so builds aren't fully reproducible. Pin with `pip-compile` or a hashed lockfile before scaling up.
- **Row-level security must be verified in Supabase.** The frontend reads many tables directly with the public key; only 5 tables have RLS policies defined in this repo's migrations. Check the Supabase Security Advisor to confirm the rest are protected.
- **Not yet rate-limited per user:** hub search and quiz/progress writes (covered only by the per-IP guard), and the number of simultaneous open mentor streams.


### Recent Updates
- **Automated Quiz Generation & Security**: Added `/api/v1/internal/quiz-restock` (GitHub Action every 6h) and protected `/api/v1/hub/quiz/generate/stream` with JWT auth (`get_current_user`), `3/min` burst, and `QUIZ_GENERATION_DAILY_LIMIT` (`5/day`).
- **Transactional Outbox Consumer & Cleanup**: Celery Worker + single-instance Beat now drain `MENTOR_CONTEXT_INVALIDATE` events with `claim_token` lease fencing, bounded exponential backoff, PostgreSQL advisory locks, and batched `24h`/`7d` cleanup.
- **Weekly Planner & Trusted Proxy Hardening**: Fixed `in_progress` roadmap milestone prioritization in weekly task generation and added `TrustedProxyMiddleware` (`CF-Connecting-IP` primary) + atomic Redis Lua daily quotas.
