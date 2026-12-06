# Blueprint — Complete System & AI Architecture

End-to-end architectural reference for **Blueprint**, progressing from high-level system topology down to every middleware guard, AI Gateway & Circuit Breaker invariant, Hybrid Mentor/Teacher routing, Stampede-Safe Context Snapshot cache, Transactional Outbox + cleanup, Interview Hub (DSA Coding, Q&A, Quiz & AI Quiz Generation), Weekly Planner, Resume Analyzer, and Frontend SPA data flows.

---

## Table of Contents

1. [High-Level System Topology](#1-high-level-system-topology)
2. [HTTP Entry, Proxy Trust, Rate Limiting & Auth Pipeline](#2-http-entry-proxy-trust-rate-limiting--auth-pipeline)
3. [AI Gateway, Health-Aware Router & Redis Circuit Breaker](#3-ai-gateway-health-aware-router--redis-circuit-breaker)
4. [AI Mentor & Adaptive Teacher Pipeline](#4-ai-mentor--adaptive-teacher-pipeline)
5. [Stampede-Safe Context Cache & Transactional Outbox](#5-stampede-safe-context-cache--transactional-outbox)
6. [User Onboarding, Dashboard, Roadmap & Weekly Planner Flows](#6-user-onboarding-dashboard-roadmap--weekly-planner-flows)
7. [Interview Hub: Coding (DSA), Q&A, Quiz Engine & AI Quiz Generation](#7-interview-hub-coding-dsa-qa-quiz-engine--ai-quiz-generation)
8. [Resume Analyzer, Knowledge Vault & Notifications](#8-resume-analyzer-knowledge-vault--notifications)
9. [Frontend SPA & Hybrid Data Fetching Matrix](#9-frontend-spa--hybrid-data-fetching-matrix)
10. [Deployment & Scheduling Topology](#10-deployment--scheduling-topology)

---

## 1. High-Level System Topology

Blueprint runs as a Vercel-hosted React 19 SPA talking to a single-instance Render Web Service (FastAPI + Celery Worker + single-instance Celery Beat) backed by Supabase (PostgreSQL + Google OAuth), Upstash Redis, Google Gemini, and GitHub Actions scheduled triggers.

```mermaid
flowchart TB
    User["Student Browser"]

    subgraph Edge["Edge & Hosting"]
        CF["Cloudflare / Render Ingress<br/>Sets CF-Connecting-IP"]
        FE["React 19 + Vite SPA (Vercel)<br/>Zustand (auth) + React Query"]
    end

    subgraph Render["Render Web Service (backend/start.sh)"]
        API["FastAPI + Uvicorn (single process)<br/>TrustedProxy + RateLimit + Deadlines"]
        WORKER["Celery Worker (--pool=solo)<br/>process_outbox"]
        BEAT["Celery Beat (single instance)<br/>OUTBOX_POLL_SECONDS tick"]
    end

    subgraph Data["Managed Data & Cache"]
        SB_AUTH["Supabase Auth<br/>(Google OAuth)"]
        PG[("Supabase PostgreSQL<br/>18 Alembic Migrations")]
        REDIS[("Upstash Redis<br/>Cache / Circuit Breaker / Locks / Quotas / Broker")]
    end

    subgraph External["External AI & Crons"]
        GEM["Google Gemini API<br/>(3.5-flash, 3.1-flash-lite, 3.5-flash-lite, 2.5-flash)"]
        GHA_REM["GitHub Actions<br/>planner-reminders.yml (Hourly)"]
        GHA_QUIZ["GitHub Actions<br/>quiz-restock.yml (Every 6h)"]
    end

    User --> FE
    User --> CF --> API
    FE -->|Google OAuth| SB_AUTH
    FE -->|HTTPS Bearer JWT| CF
    FE -.->|Direct RLS Reads| PG

    API -->|Token Verify /auth/v1/user| SB_AUTH
    API -->|SQLAlchemy ORM & REPEATABLE READ| PG
    API -->|Snapshots, Health, Quotas, Cache| REDIS
    API -->|Stream / Structured JSON| GEM

    BEAT -->|Schedule Tick| REDIS
    REDIS -->|Broker Delivery| WORKER
    WORKER -->|FOR UPDATE SKIP LOCKED + Batch Prune| PG
    WORKER -->|Strict Lua Monotonic Version Sync| REDIS

    GHA_REM -->|POST /internal/scan-planner-reminders| API
    GHA_QUIZ -->|POST /internal/quiz-restock| API
```

---

## 2. HTTP Entry, Proxy Trust, Rate Limiting & Auth Pipeline

Every API request enters `backend/main.py` through an ordered pure-ASGI middleware chain so CORS headers apply to `429` and `503` responses, proxy headers are only trusted from verified ingress peers, request-level deadlines wrap auth and DB dependencies, and SSE streams remain unbuffered.

```mermaid
flowchart LR
    REQ["Incoming HTTP Request"] --> CORS["CORSMiddleware (Outermost)<br/>FRONTEND_URL + Credentials"]
    CORS --> RDM["RequestDeadlineMiddleware<br/>Records http_started_at in scope.state<br/>Wraps ASGI send for http_first_chunk_ms"]
    RDM --> TPM["TrustedProxyMiddleware<br/>Checks peer in TRUSTED_PROXY_HOSTS<br/>Primary: CF-Connecting-IP (no wildcards)"]
    TPM --> RLM["RateLimitMiddleware (Pure ASGI)<br/>600 req/min/IP fixed window<br/>Exempt: /health, /, /internal/*"]
    RLM --> AUTH["deps.get_current_user<br/>Authorization: Bearer JWT"]

    AUTH -->|60s Memory Token Cache Hit| DB_USER["Local User Lookup / Active Check"]
    AUTH -->|Cache Miss| SB_API["Supabase /auth/v1/user (5s timeout)"]
    SB_API --> JIT["JIT Provision User + Profile<br/>(email-confirmed check on email link)"]
    JIT --> DB_USER
    DB_USER --> ROUTE["FastAPI Router Handler (/api/v1/*)"]
```

### Security & Rate-Limiting Design (`app/core/rate_limit.py`)
1. **Trusted Proxy Resolution (`TrustedProxyMiddleware`):**
   - `TRUSTED_PROXY_HOSTS` defaults to `""` (wildcards `*` are rejected; generic private CIDRs are not trusted blindly unless verified and configured).
   - Only when `TRUST_PROXY_HEADERS=true` **and** the immediate TCP peer belongs to `TRUSTED_PROXY_HOSTS` does the middleware read `CF-Connecting-IP` (primary, validated via `ipaddress.ip_address()`), opt-in `True-Client-IP` (`TRUST_CF_ENTERPRISE_TRUE_CLIENT_IP=true`), or opt-in right-to-left `X-Forwarded-For` (`TRUST_X_FORWARDED_FOR=true`). Direct/untrusted callers cannot spoof forwarded headers.
2. **Fixed-Window Counters (No sliding windows / token buckets):**
   - **Burst & Global IP Guard (`hit_window`):** In-memory fixed window (`(count, window_end_monotonic)`, `threading.Lock`), per-process (assumes single-process Uvicorn deployment). Prunes expired keys only on untracked insertion at `_MAX_TRACKED_KEYS` (`20,000`) and rejects new untracked keys (`429`) when full rather than wiping active counters.
   - **Boundary trade-off:** Fixed windows can allow up to ~`2×` bursts across adjacent minute boundaries (e.g., `:59s` + `:00s`), traded deliberately for O(1) state and near-zero Redis command count.
   - **Daily AI Quotas (`hit_daily`):** Keyed by IST calendar date (`Asia/Kolkata`) using one atomic Redis Lua script (`INCR` + conditional `EXPIRE` on `count == 1 or TTL < 0` for IST midnight + 60s). Strict Gemini-backed endpoints (`quiz_gen`, `planner_daily`, `planner_weekly`, `roadmap_generation`) fail closed with HTTP `503` (`Retry-After: 30`) when `CACHE_BACKEND=redis` and Redis is unreachable; explicit `CACHE_BACKEND=memory` falls back locally for dev/tests.
   - **Authoritative DB Counts:** Mentor messages (`40/convo`, `60/day`) and non-duplicate Resume uploads (`2/day`) query `mentor_messages` / `resume_analyses` directly.
3. **Internal Cron Auth (`app/api/internal.py`):** Both `/internal/scan-planner-reminders` and `/internal/quiz-restock` enforce `_verify_internal_secret()` (`hmac.compare_digest`), failing closed with `503` if `INTERNAL_TRIGGER_SECRET` is unset.

---

## 3. AI Gateway, Health-Aware Router & Redis Circuit Breaker

All Gemini calls funnel through [`backend/app/ai/`](backend/app/ai/gateway.py):

```mermaid
flowchart TD
    CALLER["Service Caller<br/>(Mentor / Teacher / Roadmap / Planner / Resume / Quiz)"] --> GW["AIGateway.generate() / generate_stream()"]
    GW --> POOL["ModelRouter.get_candidate_pool(task)"]

    subgraph Pools["Configured Task Pools (app/core/config.py)"]
        P_LIGHT["Light / Quiz Pool<br/>GEMINI_LIGHT_MODELS -> GEMINI_MENTOR_MODELS<br/>(teaching_intent, hybrid_routing, greeting_response, quiz_generation)"]
        P_MENTOR["Generation / Chat Pool<br/>GEMINI_MENTOR_MODELS -> GEMINI_LIGHT_MODELS<br/>(mentor_response, teacher_response, dsa, interview_qa)"]
        P_PLAN["Planning Pool<br/>GEMINI_ROADMAP_MODELS<br/>(roadmap_generation, weekly_planner, daily_breakdown)"]
        P_RES["Resume Analysis Pool<br/>GEMINI_RESUME_MODELS"]
    end

    POOL --> Pools
    Pools --> RANK["ModelRouter.select_from_pool()<br/>1. Filter OPEN & busy HALF_OPEN<br/>2. Rank: (tier, capability_bucket, recovering,<br/>TTFT_group [0..2], ttft_bucket, recent_bad, orig_idx)"]
    RANK -->|"Degraded Mode (Redis unavailable)"| DEGRADED["Preserve configured pool order<br/>minus locally OPEN models"]
    RANK --> CIRCUIT
    DEGRADED --> CIRCUIT

    subgraph CIRCUIT["ModelHealthRegistry (Redis Hash + Lua Probe Leases)"]
        CLOSED["CLOSED<br/>Normal Traffic"] -->|"Consecutive timeouts / 503s / 429"| OPEN["OPEN<br/>Escalating Cooldown: 60s -> 180s -> 600s<br/>(or Retry-After up to 1800s)"]
        OPEN -->|"cooldown_until elapsed"| HALF["HALF_OPEN<br/>Single-winner Lua probe lease (15s TTL)"]
        HALF -->|"Success"| CLOSED
        HALF -->|"Failure"| OPEN
    end

    CIRCUIT --> SEM["Per-Model Bulkhead Semaphore (4)<br/>+ Global Semaphore Wait Cap (2s)"]
    SEM --> EXEC["Gemini SDK Call<br/>TTFT Caps: 9s primary / 5s retry / 2s greeting<br/>Fallback Budgets: 16s normal / 3.5s greeting<br/>Stream Idle Timeout: 15s"]
    EXEC -->|Success| REC_OK["record_success(ttft_ms)<br/>Reset failure streaks + update EWMA TTFT"]
    EXEC -->|429 / 503 / Timeout| REC_FAIL["record_failure()<br/>Try next healthy model within Remaining Budget"]
```

### Budget & Token Separation
- **`RequestContext` (`app/core/request_context.py`)**: Enforces mode-level HTTP ceilings (`Mentor`: `45s` total / `35s` pre-token; `Teacher`: `90s` total / `38s` pre-token) with a `4.0s` finalization reserve so fallback retries never starve SSE completion or DB persistence.
- **Visible output budget vs. thinking budget:** Streaming `mentor_response` and `teacher_response` maintain a `6000`-token visible response budget (`200` tokens for generated `greeting_response`). Because Gemini counts reasoning tokens inside `max_output_tokens`, `_compute_effective_max_output_tokens()` adds adaptive thinking headroom (`2.5` budget: `0`/`1024`/`4096`/`8192`; `3.x` headroom: `0`/`1024`/`3072`/`6144`) strictly as SDK headroom without raising the visible `6000`-token limit.

---

## 4. AI Mentor & Adaptive Teacher Pipeline

`POST /api/v1/mentor/conversations/{id}/stream` ([mentor.py](backend/app/api/mentor.py)) orchestrates burst/session/daily checks, two-stage routing, adaptive thinking, context loading, SSE streaming, and telemetry:

```mermaid
flowchart TD
    MSG["POST /mentor/conversations/{id}/stream<br/>Burst 6/min + Convo 40 + Daily 60 + max 4000 chars"] --> FAST["Stage 1: Deterministic Classifier<br/>(app/services/mentor/classifier.py)"]

    FAST -->|"Standalone greeting / ack<br/>(hi, thanks, how are you, ok)"| DET_GREET["Deterministic Greeting Fast-Path<br/>source=greeting_deterministic<br/>Zero context-build queries, Zero LLM calls"]
    FAST -->|"Strong Mentor override / Explicit Teacher / Keyword rules"| ROUTE_SET["Resolved RouteDecision<br/>source=fast_path<br/>mode, active_topic, teaching_task, complexity"]
    FAST -->|"Ambiguous message"| SEMANTIC["Stage 2: Bounded Semantic Classifier<br/>task=hybrid_routing (GEMINI_LIGHT_MODELS)<br/>thinking=minimal, max_tokens=150, timeout=2.5s"]
    SEMANTIC -->|"Confidence >= 0.6 or fallback"| ROUTE_SET

    DET_GREET --> PERSIST_G["Persist user_msg + deterministic assistant_msg<br/>(Preserve agent_mode & active_topic)"]
    PERSIST_G --> SSE_OUT["SSE Stream + ASGI Timing Telemetry"]

    ROUTE_SET -->|mode=teacher| T_CTX["build_teacher_context()<br/>12h cached InterviewQuestions + Skill Assessment + DSA Problems"]
    ROUTE_SET -->|mode=mentor| M_CTX["get_mentor_context_async()<br/>Stampede-Safe Snapshot Cache (Section 5)"]

    T_CTX --> THINK["Adaptive Thinking Level<br/>low / medium / high"]
    M_CTX --> THINK
    THINK --> STREAM["AIGateway.generate_stream()<br/>Token chunks + Stream Idle Guard (15s)"]
    STREAM --> PERSIST_A["Update assistant_msg + conversation mode/topic/state_version"]
    PERSIST_A --> SSE_OUT

    SSE_OUT -.->|Non-blocking Queue| TEL["Telemetry Collector (app/core/telemetry.py)<br/>auth_ms, pre_db_ms, router_ms, classifier_ms, context_ms,<br/>model_ttft_ms, http_first_chunk_ms, http_response_complete_ms, unattributed_ms"]
```

---

## 5. Stampede-Safe Context Cache & Transactional Outbox

### Read Path (`app/services/mentor/mentor_context.py` + `app/repositories/mentor_context_repository.py`)
1. `read_snapshot_atomic(user_id)` executes a 1-RTT Lua script fetching `(mentor:context_version:{id}, mentor:context:{id}:v{ver})`.
2. When fresh (`env_ver == redis_ver`, `snapshot_date == app_today`, `ver >= expected_version`), returns in **0 DB queries**.
3. On miss/stale version, one requester acquires an NX owner lock (`mentor:context_lock:{id}:v{ver}`, `30s` TTL) bounded by `asyncio.Semaphore(4)` on `ThreadPoolExecutor(4)` inside a PostgreSQL `REPEATABLE READ` snapshot (`2500ms` statement timeout).
4. `extract_raw_context_on_session()` loads user stats, active `WeeklyPlan`, latest `RoleRoadmap` (`created_at DESC`), assessments, solve streak, latest resume, and recent Teacher topics in one pass; `assemble_mentor_context_dict()` builds the snapshot (preferring `in_progress` milestones ahead of `pending`); `_LUA_FENCED_PUBLISH` publishes atomically only while lock & version match.

### Mutation, Invalidation & Cleanup Loop (`app/core/cache/context_cache.py` + `app/workers/outbox.py`)

```mermaid
sequenceDiagram
    participant API as FastAPI Mutation Endpoint
    participant PG as PostgreSQL
    participant Hook as SQLAlchemy after_commit
    participant Beat as Celery Beat (OUTBOX_POLL_SECONDS)
    participant Worker as Celery Worker (solo)
    participant Redis as Upstash Redis

    API->>PG: 1. Mutate data (Planner / Roadmap / Assessment / Hub / Profile / Resume)
    API->>PG: 2. bump_mentor_context_version() -> version = v+1
    API->>PG: 3. enqueue_outbox(MENTOR_CONTEXT_INVALIDATE, key=mentor_ctx:uid:v+1)
    API->>PG: COMMIT (Atomic Business Data + Version + Outbox Row)

    PG-->>Hook: Transaction Committed
    Hook->>Redis: Fast-path Monotonic Lua Sync
    Note over Hook,Redis: On transient Redis failure, log warning -<br/>pending outbox row guarantees recovery.

    Beat->>Worker: Trigger process_outbox
    Worker->>PG: pg_try_advisory_lock + Reclaim expired in_progress leases<br/>(Attempt count NOT double-incremented)
    Worker->>PG: TX1: Claim due pending rows (FOR UPDATE SKIP LOCKED)<br/>Stamp claim_token + claimed_at, attempt_count += 1 -> COMMIT
    Worker->>Redis: handle_mentor_context_invalidate() -> Lua monotonic sync (strict=True)
    alt Redis Sync Succeeded
        Worker->>PG: TX2: Conditional UPDATE status='processed', processed_at=now<br/>WHERE id=? AND status='in_progress' AND claim_token=?
    else Redis Unavailable / Error
        Worker->>PG: TX2: Conditional UPDATE -> If attempts below max:<br/>status='pending', next_attempt_at=now + backoff (30s..300s)<br/>Else: status='dead_letter', dead_lettered_at=now
    end
    Worker->>PG: cleanup_outbox_events() batched DELETE (LIMIT 500)<br/>processed_at older than 24h | dead_lettered_at older than 7d
```

> [!NOTE]
> Batched retention cleanup bounds logical row counts; PostgreSQL `VACUUM` makes deleted tuple space reusable inside table pages rather than immediately shrinking the physical OS file.

---

## 6. User Onboarding, Dashboard, Roadmap & Weekly Planner Flows

```mermaid
flowchart TD
    LOGIN["Login.jsx -> Supabase Google OAuth"] --> APP["App.jsx<br/>Zustand Memory JWT + Warm-up /health Ping"]
    APP --> PR["ProtectedRoute.jsx -> GET /api/v1/auth/me<br/>JIT User + Check onboarding_completed"]

    PR -->|Not Onboarded| ONB["Onboarding.jsx<br/>1. PATCH /profile/<br/>2. POST /onboarding/goals<br/>3. POST /onboarding/role-skills<br/>4. POST /onboarding/generate-roadmap"]
    ONB --> RM_DB["Create RoleRoadmap + 10-15 RoadmapMilestones<br/>Seed role-specific UserSkillAssessments"]

    PR -->|Onboarded| DASH["Dashboard.jsx (Hybrid Reads)<br/>Supabase RLS: Readiness (30% DSA + 30% Roadmap<br/>+ 20% Resume ATS + 20% Skills)<br/>in_progress-first next_milestone + POST /planner/daily"]

    DASH --> ROADMAP["Roadmap.jsx<br/>GET /roadmap | PATCH /roadmap/milestones/{id}<br/>Cycles pending -> in_progress -> completed<br/>(+ bump_mentor_context_version)"]
    DASH --> PLANNER["Planner.jsx<br/>GET /planner/plans | POST /planner/plans<br/>PATCH/DELETE tasks (+ skill +2 nudge)"]

    PLANNER -->|Generate Week| CARRY["Move up to 3 Pending tasks (High>Medium>Low)<br/>Archive old plan, carry_over_titles passed"]
    CARRY --> CTX_W["build_weekly_plan_context()<br/>Latest RoleRoadmap (created_at DESC)<br/>in_progress milestones FIRST, then pending"]
    CTX_W --> GEN_W["generate_weekly_tasks_async()<br/>GEMINI_ROADMAP_MODELS + WeeklyPlanOutput schema<br/>Avoids duplicating carried/completed tasks"]
```

---

## 7. Interview Hub: Coding (DSA), Q&A, Quiz Engine & AI Quiz Generation

### A. DSA Coding & Interview Q&A Flows
- **DSA Problem Bank (`DSAEngine.jsx` -> `hub.py`):**
  - Paginated filterable list (`GET /api/v1/hub/coding`, `limit<=20`, Redis `2h` cache) + user stats (`GET /api/v1/hub/stats/dsa`, `5m` cache, difficulty breakdown & consecutive-day streak) + bulk vault bookmark map (`GET /api/v1/vault/saved-ids?reference_type=DSA`).
  - Detail workspace (`DSAProblemDetail.jsx` -> `GET /api/v1/hub/coding/{id}`, `12h` Redis cache) renders DOMPurify-sanitized HTML statements, language starter `code_snippets`, solve status toggle (`POST /api/v1/hub/coding/{id}/progress` -> `"solved"`/`"attempted"` + `bump_mentor_context_version` + `dsa:stats` cache bust), and Vault bookmarks.
- **Interview Q&A (`InterviewQAEngine.jsx` -> `hub.py`):**
  - Filterable open-ended question bank (`GET /api/v1/hub/interview`, `1h` cache; detail `12h` cache) with Vault bookmark syncing.

### B. Quiz Practice, Live SSE Quiz Generation & 6h Restock

```mermaid
flowchart TD
    subgraph Practice["Quiz Session & Scoring (QuizEngine.jsx -> hub.py)"]
        Q_LIST["GET /hub/quiz (without correct_ans)"]
        Q_SESS["POST /hub/quiz/session<br/>Exclude UserQuizQuestionAttempt IDs (unless replay=true)<br/>Shuffle options A-D"]
        Q_SUB["POST /hub/quiz/attempt<br/>Server-side check vs QuizQuestion.correct_ans<br/>Insert UserQuizSession + UserQuizQuestionAttempt rows<br/>bump_mentor_context_version + clear quiz:stats cache"]
    end

    subgraph LiveGen["Authenticated SSE Quiz Generation (POST /hub/quiz/generate/stream)"]
        FE_Q["QuizEngine.jsx<br/>getAuthHeaders() from src/api.js (Zustand JWT)"] --> AUTH_Q["Depends(get_current_user) (401 if anon)"]
        AUTH_Q --> BURST_Q["enforce_window('quiz_gen', user_id, 3/min)"]
        BURST_Q --> SCOPE_Q["Normalize Section/Topic/Difficulty or career skill<br/>400 on invalid scope (does NOT consume daily quota)"]
        SCOPE_Q --> DAILY_Q["enforce_daily('quiz_gen', QUIZ_GENERATION_DAILY_LIMIT=5, strict=True)<br/>(503 if configured Redis unavailable)"]
        DAILY_Q --> SSE_GEN["stream_generate_questions()<br/>1. SHA-256 existing hashes -> dedup<br/>2. Gemini (task=quiz_generation)<br/>3. Validate 4 options + correct_ans<br/>4. Bulk insert quiz_questions -> SSE complete"]
    end

    subgraph Restock["Scheduled 6h Quiz Restock"]
        CRON_Q["GitHub Action quiz-restock.yml (0 */6 * * *)"] -->|X-Internal-Secret| INT_Q["POST /api/v1/internal/quiz-restock<br/>_verify_internal_secret()"]
        INT_Q --> BULK_Q["bulk_restock_questions(max_scopes=1)<br/>Scan inventory below LOW_THRESHOLD -> Gemini fill"]
    end
```

---

## 8. Resume Analyzer, Knowledge Vault & Notifications

- **Resume Analyzer (`ResumeAnalyser.jsx` -> `api/resume.py` -> `services/resume/`):**
  - Validates `.pdf` extension, `%PDF-` magic bytes, and `5 MB + 1` byte streaming cap.
  - Checks `ResumeAnalysis.file_hash`: identical completed uploads with matching `PROMPT_VERSION` & `SCORING_VERSION` are reused cleanly without burning quota; genuinely new uploads enforce `RESUME_MAX_NEW_UPLOADS_PER_DAY` (`2`/IST day) and `5/min` burst.
  - Executes `process_resume_task` inline via `asyncio.to_thread()` (`pdfminer.six` text extraction -> Gemini `ResumeFeedback` schema -> deterministic weighted sum `ResumeFeedback.compute_score()` -> `bump_mentor_context_version`).
- **Knowledge Vault (`VaultDashboard.jsx` -> `api/vault.py`):** Keyset-paginated (`GET /api/v1/vault/?last_id=...&limit=20`, `5m` cache) + deduplicated `BOOKMARK` / `NOTE` / AI insight CRUD with Redis cache invalidation.
- **Notifications & Reminders (`Notifications.jsx`, `internal.py`, `scheduler_jobs.py`):** In-app notification feed + hourly GitHub Action `planner-reminders.yml` -> `POST /api/v1/internal/scan-planner-reminders` (in-app notifications; no external email delivery).

---

## 9. Frontend SPA & Hybrid Data Fetching Matrix

| Data Path | Transport | Used By |
|---|---|---|
| **Backend REST API** | Axios (`src/api.js` + Zustand JWT interceptor) | `ProtectedRoute`, `Onboarding`, `Subjects`, `Roadmap`, `Planner`, `Profile`, `Notifications`, `ResumeAnalyser`, `DSAEngine`, `DSAProblemDetail`, `InterviewQAEngine`, `QuizEngine` (session/attempt), `VaultDashboard` |
| **SSE Streams** | Native `fetch()` (`API_BASE_URL` + `getAuthHeaders` / Zustand JWT) | `Mentor.jsx` (`/mentor/conversations/{id}/stream`), `QuizEngine.jsx` (`/hub/quiz/generate/stream`) |
| **Direct Supabase RLS** | `@supabase/supabase-js` (`src/lib/supabase.js`) | `Dashboard.jsx` (KPI/progress aggregation), `Planner.jsx` (`profiles`), `Mentor.jsx` (`users`), `ResumeAnalyser.jsx` (`users`) |
| **Client State & Theme** | Zustand (`authStore.js`), `lib/theme.js` (`useSyncExternalStore`) | Global memory-only JWT auth session; CSS dark/light theme (`document.documentElement.dataset.theme` + View Transition) |

---

## 10. Deployment & Scheduling Topology

| Component | Host / Process | Command / Trigger | Responsibility |
|---|---|---|---|
| **Frontend SPA** | Vercel | Auto-deploy (`vite build`) | Static React 19 bundle, SPA rewrites, security headers |
| **API Server** | Render Web Service (`start.sh`) | `uvicorn main:app --host 0.0.0.0 --port "$PORT"` | Single-process HTTP/SSE API, inline resume threadpool, proxy/rate-limit middleware |
| **Outbox Consumer** | Render Web Service (`start.sh`) | `celery -A app.workers.celery_app worker --pool=solo ...` | Drains `outbox_events`, runs strict monotonic Redis sync & batched cleanup |
| **Outbox Scheduler** | Render Web Service (`start.sh`, single-instance) | `celery -A app.workers.celery_app beat -s /tmp/celerybeat-schedule` | Fires `process_outbox` every `OUTBOX_POLL_SECONDS` (`60s` default) |
| **Planner Reminders** | GitHub Actions | `.github/workflows/planner-reminders.yml` (`0 * * * *`) | Wakes Render & hits `POST /api/v1/internal/scan-planner-reminders` (`X-Internal-Secret`) |
| **Quiz AI Restock** | GitHub Actions | `.github/workflows/quiz-restock.yml` (`0 */6 * * *`) | Wakes Render & hits `POST /api/v1/internal/quiz-restock` (`X-Internal-Secret`) |
