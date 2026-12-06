# Blueprint

**The operating system for engineering placement preparation.**

Blueprint is an AI-powered platform that helps engineering students systematically prepare for software engineering internships and placements. Instead of another task tracker, Blueprint measures a student's readiness across DSA, core CS subjects, projects, resume quality, and company-specific prep — then turns that into a personalized, AI-generated weekly plan.

> Students today juggle LeetCode, YouTube, Notion, GitHub, resume builders, and AI chatbots — with no single view of how ready they actually are. Blueprint unifies these signals into one dashboard and tells you what to do next.

---

## Table of contents

- [Features](#features)
- [Tech stack](#tech-stack)
- [Architecture](#architecture)
- [Monorepo structure](#monorepo-structure)
- [Quick start](#quick-start)
- [Environment variables](#environment-variables)
- [Deployment](#deployment)
- [Security & rate limits](#security--rate-limits)
- [Known gaps](#known-gaps)
- [Platform screenshots](#platform-screenshots)
- [Contributing](#contributing)

---

## Features

| Module | What it does | Status |
|---|---|---|
| Auth & onboarding | Supabase Google OAuth, target role + companies, skill self-assessment wizard | Live |
| Dashboard | Readiness score, weekly tasks, profile strength — mix of backend API + direct Supabase reads | Live |
| Weekly Planner | AI-generated or manual weekly plans, per-task tracking | Live |
| Role Roadmap | AI-generated milestone roadmap per target role | Live |
| Interview Hub — DSA | 3,632 coding problems, filterable, per-user solve tracking | Live |
| Interview Hub — Q&A | 33,807 open-ended questions, filterable by category/skill/role | Live |
| Interview Hub — Quiz | 5,816 MCQs, per-user attempt history | Live |
| AI Mentor | Gemini-backed streaming chat (Teacher/Mentor modes), deterministic intent routing | Live |
| Knowledge Vault | Bookmarks, AI insights, and personal notes | Live |
| Resume Analysis | Threadpool PDF extraction + Gemini ATS scoring with a deterministic (non-AI) final score, section + factor breakdown. Re-uploading the same file returns the existing analysis for free; up to 2 new files per day | Live |
| AI Hub Quiz Restock | Scheduled & SSE-streaming Gemini MCQ generation (`quiz-restock.yml`, `/hub/quiz/generate/stream`) | Live |
| In-app notifications | Planner reminders, written directly to the DB (no email) | Live |
| Email delivery | — | **Not built** (see [Known gaps](#known-gaps)) |
| GitHub activity analysis | — | Planned |

---

## Tech stack

| Layer | Technology |
|---|---|
| Frontend framework | React 19 |
| Frontend build tool | Vite |
| Frontend routing | React Router 7 |
| Frontend server-state | `@tanstack/react-query` |
| Frontend client-state | Zustand (auth only) |
| Frontend styling | Tailwind CSS v4 |
| API framework | FastAPI + Uvicorn |
| ORM / migrations | SQLAlchemy 2.x + Alembic (`21` migrations) |
| Database & Auth | Supabase (Postgres + Google OAuth) |
| Cache / Celery broker | Redis (Upstash) |
| Background jobs | Celery Worker + single-instance Beat (`process_outbox` draining & retention cleanup) |
| Scheduled jobs | GitHub Actions (`planner-reminders.yml` hourly, `quiz-restock.yml` every 6h) → internal endpoints |
| AI | Google Gemini, via `AIGateway` + `ModelRouter` + Redis `ModelHealthRegistry` circuit breaker |
| Frontend hosting | Vercel |
| Backend hosting | Render (single free Web Service) |

---

## Architecture

```mermaid
flowchart LR
    FE["React SPA<br/>Vercel"] -->|HTTPS| API["FastAPI<br/>Render"]
    FE -.->|some direct reads, via RLS| SB[("Supabase<br/>Postgres + Google OAuth")]
    API -->|session verify| SB
    API -->|reads / writes| SB
    API -->|AI calls| GEM["Gemini API"]
    API -->|.delay| WORKER["Celery worker<br/>resume analysis only"]
    API -->|broker + app cache| REDIS[("Redis<br/>Upstash")]
    WORKER -->|broker| REDIS
    GH["GitHub Actions<br/>planner reminders"] -->|hourly trigger, shared secret| API
```

Three key architectural patterns in Blueprint:

1. **No local auth.** The backend never issues its own tokens. It validates Supabase session JWTs against Supabase's API (cached for 60s) and JIT-provisions local `User`/`Profile` rows.
2. **Hybrid Mentor/Teacher & AI Resilience.** Incoming chat requests run through a deterministic fast-path router before a bounded semantic classifier, stampede-safe `REPEATABLE READ` context snapshot cache, Redis-shared circuit breaker (`CLOSED`/`OPEN`/`HALF_OPEN`), and non-blocking ASGI streaming telemetry.
3. **Reliable Transactional Outbox + Automatic Cleanup.** Context-mutating requests atomically write `MENTOR_CONTEXT_INVALIDATE` rows to `outbox_events` alongside `mentor_context_version` bumps. An immediate post-commit Redis sync handles the fast path, while Celery Beat + Worker (`FOR UPDATE SKIP LOCKED` + `claim_token` fencing + exponential backoff) guarantee eventual delivery and batch-prune old rows (`24h` processed / `7d` dead-letter).

> **Full system & AI architecture diagrams:** See [`ARCHITECTURE.md`](./ARCHITECTURE.md) for all layered Mermaid diagrams covering the AI Gateway, Circuit Breaker, Mentor/Teacher Pipeline, Context Cache, Outbox Lease Fencing, Planner/Resume/Hub flows, and Frontend hybrid data model. Detailed module docs are in [`backend/README.md`](./backend/README.md) and [`frontend/README.md`](./frontend/README.md).

---

## Monorepo structure

```
Blueprint/
├── ARCHITECTURE.md                 # Full layered Mermaid system & AI architecture docs
├── .github/workflows/
│   ├── planner-reminders.yml       # hourly GitHub Actions cron → backend internal endpoint
│   └── quiz-restock.yml            # 6-hourly GitHub Actions cron → Gemini MCQ restock
│
├── frontend/                       # React 19 + Vite SPA — see frontend/README.md
│   └── src/
│       ├── App.jsx / main.jsx / api.js
│       ├── lib/                    # supabase.js, theme.js, motion.js
│       ├── components/             # Layout, Sidebar, ProtectedRoute, ThemeToggle, ...
│       ├── data/                   # static filter-option JSON mirrors
│       ├── pages/                  # Landing, Auth, Onboarding, Dashboard, Planner, Roadmap,
│       │                           #   Mentor, InterviewHub/*, Vault, Profile, ResumeAnalyser, Subjects
│       └── store/authStore.js      # Zustand — auth only
│
└── backend/                        # FastAPI service — see backend/README.md
    ├── main.py                     # app entry point, middleware chain, router registration
    ├── start.sh                    # uvicorn + celery worker + single-instance celery beat
    ├── scratch_seed_data.py        # Interview Hub CSV seeder (has a known path bug)
    ├── alembic/versions/           # 21 migrations
    ├── app/
    │   ├── api/                    # auth (GET /me), profile, onboarding, planner, roadmap,
    │   │                           #   mentor, hub, vault, assessments, notifications, resume, internal
    │   ├── models/                 # SQLAlchemy domain models (+ OutboxEvent)
    │   ├── repositories/           # single-pass REPEATABLE READ snapshot fetcher
    │   ├── ai/                     # gateway.py, router.py, health_registry.py, errors.py
    │   ├── prompts/                # mentor/, resume/, roadmap/ prompt builders
    │   ├── services/               # context_builder, notification_service, quiz_generator,
    │   │                           #   mentor/, resume/, roadmap/
    │   ├── workers/                # celery_app, outbox consumer+cleanup, tasks/outbox_tasks,
    │   │                           #   handlers, event_types, scheduler_jobs
    │   └── core/                   # config, cache/, request_context, telemetry, rate_limit, role_skills
    └── csv/                        # Interview Hub seed data (~43K rows across 3 tables)
```

---

## Quick start

Requires PostgreSQL/Supabase and Redis.

```powershell
git clone <repo-url>
cd Blueprint_host

# --- Backend ---
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
# fill in DATABASE_URL, REDIS_URL, SUPABASE_*, GEMINI_API_KEY, and INTERNAL_TRIGGER_SECRET
alembic upgrade head
uvicorn main:app --reload
```

The Celery worker and Beat scheduler process transactional `MENTOR_CONTEXT_INVALIDATE` outbox events and retention cleanup:

```powershell
celery -A app.workers.celery_app worker --loglevel=info --pool=solo --without-gossip --without-mingle --without-heartbeat
celery -A app.workers.celery_app beat --loglevel=info
```

```powershell
# --- Frontend ---
cd frontend
npm install
copy .env.example .env   # then fill in VITE_API_BASE_URL, VITE_SUPABASE_URL, VITE_SUPABASE_ANON_KEY
npm run dev
```

| Service | URL |
|---|---|
| Frontend | http://localhost:5173 |
| API | http://localhost:8000 |
| Swagger docs | http://localhost:8000/docs |

No Docker/`docker-compose.yml` exists in this repo — local dev is native venv + npm, and deployment is a single Render Web Service (see [Deployment](#deployment)).

---

## Environment variables

See the full, verified lists in [`backend/.env.example`](./backend/.env.example), [`backend/README.md`](./backend/README.md#environment-variables), and [`frontend/README.md`](./frontend/README.md#environment-variables).

---

## Deployment

- **Frontend**: Vercel, auto-deploy from `main`.
- **Backend**: one Render free Web Service running `start.sh` (`uvicorn` + Celery Worker + single-instance Celery Beat for outbox draining/cleanup — no extra Background Worker service, no Dockerfile).
- **Redis**: Upstash free tier, serving as the Celery broker, app cache, atomic mentor snapshot store, and shared model circuit-breaker state.
- **Scheduler**: GitHub Actions handles `.github/workflows/planner-reminders.yml` (hourly) and `.github/workflows/quiz-restock.yml` (every 6h) against shared-secret internal endpoints (`RENDER_APP_URL`, `INTERNAL_TRIGGER_SECRET`), while Celery Beat handles `OUTBOX_POLL_SECONDS` (`60s` default) outbox draining.
- **Render env**: set `APP_ENV=production` (disables the public API docs). Free-tier cold starts (~1 min after 15 min idle) are softened by a wake-up ping the frontend sends on every page load.

This shape was deliberately chosen to stay within free tiers without running multiple always-on services — see [`ARCHITECTURE.md`](./ARCHITECTURE.md) for the complete request, AI, and worker topology.

---

## Security & rate limits

**Rate limits** (per user unless noted; day = IST midnight; all configurable via env vars — details in [`backend/README.md`](./backend/README.md#rate-limiting)):

| Feature | Limit |
|---|---|
| AI Mentor | 40 messages per conversation, 60 per day, 6 per minute; 4,000-char messages |
| Resume | same file re-uploaded = free reuse of the existing analysis; 2 new files per day |
| Planner / roadmap / quiz (Gemini) | 6 daily plans, 5 weekly plans, 5 roadmap generations, 5 quiz generations per day (+ 3 quiz/min burst); strict `503` if configured Redis is unavailable |
| Whole API | 600 requests/minute per IP (`fixed window` flood guard; verified proxy IPs via `TRUSTED_PROXY_HOSTS`) |

**Security posture** (full list in [`backend/README.md`](./backend/README.md#security)): Supabase token verified server-side with a 60-second cache; bearer-header auth only (no auth cookie); every ID-based endpoint scoped to the current user; upload validation (PDF magic bytes, size cap, sanitised names); TLS verification on Redis; constant-time internal-secret check; API docs off in production; DOMPurify + security headers on the frontend. The one thing to verify yourself: **Supabase row-level security** on the tables the frontend reads directly (only 5 have policies defined in this repo).

**Load test results**: DB-bound endpoints hold 0% failures through 200 concurrent simulated users (~270 req/s), with the per-IP flood guard above verified to kick in at exactly 600 req/min. AI endpoints are capped by Google's free-tier Gemini quota (15 req/min per lite model) well before the app itself would be the bottleneck. Full charts and methodology in [`backend/README.md`](./backend/README.md#load-testing).

---

## Known gaps

Tracked honestly rather than hidden:

- **No email delivery is implemented anywhere** — all notifications are in-app `Notification` rows only.
- **The transactional outbox is active for `MENTOR_CONTEXT_INVALIDATE` cache invalidation** (drained by Celery Worker + Beat with `claim_token` fencing, exponential retry backoff, and automatic 24h processed / 7d dead-letter batch cleanup). Email notification outbox handlers remain unused because notifications are in-app only.
- **`backend/scratch_seed_data.py` hardcodes a stale path** to a differently-named local clone of this repo.
- **Render ingress proxy CIDRs (`TRUSTED_PROXY_HOSTS`) default to empty** until verified on staging traffic (`TRUST_PROXY_HEADERS=true` + verified CIDRs required for `CF-Connecting-IP` per-client IP rate limiting).
- **No Content-Security-Policy** header on the frontend yet (needs browser testing), and no dependency lockfile on the backend.
- **Supabase RLS coverage is unverified** for most tables that the frontend reads directly — check the Security Advisor in the Supabase dashboard.
- Two frontend data-fetching paths (backend API vs. direct Supabase reads) coexist without a single documented rule for new features — see `frontend/README.md`.

---

## Platform screenshots

### Landing
| Hero | Feature Modules | How It Works |
| :---: | :---: | :---: |
| ![Landing 1](Images/LandingPage1.png) | ![Landing 2](Images/LandingPage2.png) | ![Landing 3](Images/LandingPage3.png) |

### Dashboard, AI Mentor & Resume Analyser
| Dashboard | Dashboard Metrics | AI Mentor | Resume Analyser |
| :---: | :---: | :---: | :---: |
| ![Dashboard](Images/Dashboard1.png) | ![Dashboard Metrics](Images/Dashboard2.png) | ![AI Mentor](Images/AI%20mentor.png) | ![Resume Analyser](Images/ResumeAnalysis.png) |

### Planner, Roadmap & Profile
| Weekly Planner | Role Roadmap | Edit Profile |
| :---: | :---: | :---: |
| ![Weekly Planner](Images/WeeklyPlanner.png) | ![Role Roadmap](Images/RoleRoadmap.png) | ![Edit Profile](Images/EditProfile.png) |

### Interview Hub
| DSA Problem List | DSA Workspace | Interview Q&A |
| :---: | :---: | :---: |
| ![DSA Hub](Images/DSAHUB1.png) | ![DSA Details](Images/DSAHUB2.png) | ![Interview QA](Images/InterviewQA.png) |

### Quiz Engine & Knowledge Vault
| Quiz Overview | Quiz Filters | Quiz Timer | Knowledge Vault |
| :---: | :---: | :---: | :---: |
| ![Quiz Overview](Images/QUIZ1.png) | ![Quiz Filters](Images/QUIZfilters.png) | ![Quiz Timer](Images/QUIZwithtimer.png) | ![Knowledge Vault](Images/KnowledgeVault.png) |

---

## Contributing

This repository is under active development. Open an issue or discussion before starting significant work.

- **Frontend**: React functional components, Tailwind for styling, React Query for server state.
- **Backend**: FastAPI + Python type hints, Pydantic validation, Alembic migrations for any schema change.


## Recent Updates

- **Quiz AI Restock**: Automated quiz generation using Gemini. A GitHub Actions workflow (`.github/workflows/quiz-restock.yml`) runs every 6 hours and hits the internal `/api/v1/internal/quiz-restock` endpoint to generate, validate, and insert missing quiz scopes directly into the database without requiring a background Celery worker.
- **Knowledge Vault**: Fixed duplicate bookmarks by adding a deduplication guard in the backend, removing buggy frontend hydration overrides, setting React Query `staleTime: 0` for real-time vault syncing, and updating the cache invalidation logic across all pages.
- **Session Handling**: Clarified that Supabase handles token refreshing automatically in the frontend. Active sessions persist via local storage and do not forcibly expire unless explicitly configured in the Supabase Dashboard.
