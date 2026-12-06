"""
seed.py — Builds the local SQLite load-test database and the token map the
Supabase auth stub serves.

The catalog tables (dsa_problems, interview_questions, quiz_questions) are loaded
from the real seed CSVs in backend/csv/ — the same files and the same parsing
logic as scratch_seed_data.py uses to build the real database — so the load test
runs against the actual catalog (real titles, real tag/company distributions,
real HTML content lengths), not synthetic placeholder rows.

Run from backend/:  .venv/Scripts/python.exe -m loadtest.seed
"""
import ast
import csv
import json
import os
import random
import secrets
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

_IS_REAL_MODE = "--real" in sys.argv or os.getenv("LOADTEST_MODE", "stub").lower() == "real"

if _IS_REAL_MODE:
    from loadtest import bootstrap_real  # noqa: E402
else:
    from loadtest import bootstrap  # noqa: E402  (must run before any `app` import — sets env + patches types)
    bootstrap.strip_postgres_only_indexes()

from sqlalchemy import text  # noqa: E402
from app.db.session import Base, SessionLocal, engine  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.profile import Profile  # noqa: E402
from app.models.dashboard_stats import DashboardStatistics  # noqa: E402
from app.models.planner import WeeklyPlan, PlannerTask  # noqa: E402
from app.models.roadmap import RoleRoadmap, RoadmapMilestone  # noqa: E402
from app.models.assessment import Skill, UserSkillAssessment  # noqa: E402
from app.models.hub import DSAProblem, InterviewQuestion, QuizQuestion  # noqa: E402
from app.models.hub_progress import UserCodingProgress  # noqa: E402
from app.models.vault import VaultItem, VaultItemType, VaultReferenceType  # noqa: E402
from app.models.notification import Notification  # noqa: E402
from app.core.role_skills import ROLE_ASSESSMENT_SKILLS  # noqa: E402

DATA_DIR = Path(os.getenv("LOADTEST_DATA_DIR") or (Path(__file__).resolve().parent / "data"))
CSV_DIR = Path(__file__).resolve().parent.parent / "csv"

N_USERS = 25
TARGET_ROLES = list(ROLE_ASSESSMENT_SKILLS.keys())
COMPANIES_FALLBACK = ["Google", "Amazon", "Microsoft", "Flipkart", "Atlassian"]


def clean_array_string(val):
    """Same parser as scratch_seed_data.py, for the topic_tags/companies/roles columns."""
    if not val:
        return []
    if val.startswith('['):
        try:
            return ast.literal_eval(val)
        except Exception:
            try:
                return json.loads(val)
            except Exception:
                pass
    return [v.strip() for v in val.split(',') if v.strip()]


def rand_subset(items, k_min=1, k_max=3):
    if not items:
        return []
    k = random.randint(k_min, min(k_max, len(items)))
    return random.sample(items, k)


def seed_catalog(db):
    """Load the real catalog CSVs, exactly as scratch_seed_data.py does for the real DB."""
    dsa_file = CSV_DIR / "ultimate_master_coding_questions.csv"
    print(f"[seed] loading dsa_problems from {dsa_file.name}...")
    with open(dsa_file, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        mappings = []
        for row in reader:
            try:
                ac_rate = float(row.get('acRate', 0)) if row.get('acRate') else None
            except ValueError:
                ac_rate = None
            mappings.append({
                "frontend_id": int(row['frontend_id']),
                "title": row['title'],
                "titleSlug": row['titleSlug'],
                "difficulty": row['difficulty'],
                "content": row.get('content', ''),
                "topic_tags": clean_array_string(row.get('topic_tags', '[]')),
                "code_snippets": row.get('code_snippets', ''),
                "acRate": ac_rate,
                "companies": clean_array_string(row.get('companies', '[]')),
                "problem_URL": row.get('problem_URL', ''),
                "is_premium": str(row.get('is_premium', 'False')),
            })
    db.bulk_insert_mappings(DSAProblem, mappings)
    db.commit()
    print(f"[seed]   inserted {len(mappings)} dsa_problems")

    quiz_file = CSV_DIR / "seed_quiz_questions.csv"
    print(f"[seed] loading quiz_questions from {quiz_file.name}...")
    with open(quiz_file, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        mappings = [
            {
                "id": int(row['id']),
                "section": row['section'],
                "topic": row['topic'],
                "difficulty": row['difficulty'],
                "question": row['question'],
                "option_a": row['option_a'], "option_b": row['option_b'],
                "option_c": row['option_c'], "option_d": row['option_d'],
                "correct_ans": row['correct_ans'],
            }
            for row in reader
        ]
    db.bulk_insert_mappings(QuizQuestion, mappings)
    db.commit()
    print(f"[seed]   inserted {len(mappings)} quiz_questions")

    iq_file = CSV_DIR / "seed_interview_questions_clean.csv"
    print(f"[seed] loading interview_questions from {iq_file.name}...")
    with open(iq_file, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        mappings = [
            {
                "id": int(row['id']),
                "title": row['title'],
                "body": row.get('body', ''),
                "category": row['category'],
                "skill": row.get('skill', ''),
                "difficulty": row['difficulty'],
                "roles": clean_array_string(row.get('roles', '[]')),
                "source": row.get('source', 'curated'),
            }
            for row in reader
        ]
    chunk_size = 5000
    for i in range(0, len(mappings), chunk_size):
        db.bulk_insert_mappings(InterviewQuestion, mappings[i:i + chunk_size])
        db.commit()
    print(f"[seed]   inserted {len(mappings)} interview_questions")


def top_array_values(db, column, limit=30):
    """Most common values inside an ARRAY column (topic_tags / companies / roles),
    sampled from a slice of rows — used so Locust's filter params actually hit
    non-empty results most of the time, like a real user picking from a dropdown."""
    counts = Counter()
    for (arr,) in db.query(column).limit(2000).all():
        counts.update(arr or [])
    return [v for v, _ in counts.most_common(limit)] or COMPANIES_FALLBACK


def seed_users(db, companies, topics, iq_categories):
    tokens = {}
    notifications_by_user = {}
    vault_ids_by_user = {}
    milestones_by_user = {}
    tasks_by_user = {}

    today = date.today()
    week_start = today - timedelta(days=today.weekday())

    dsa_ids = [r.id for r in db.query(DSAProblem.id).limit(500).all()]

    print(f"[seed] inserting {N_USERS} users (+ profiles, plans, roadmaps, notifications, vault)...")
    for i in range(1, N_USERS + 1):
        token = f"loadtest_{secrets.token_hex(16)}"
        supabase_id = f"loadtest-{i:04d}"
        email = f"loadtest.user{i}@example.invalid"
        role = random.choice(TARGET_ROLES)

        user = User(
            supabase_id=supabase_id,
            email=email,
            full_name=f"Load Test User {i}",
            onboarding_step="completed",
            target_role=role,
            target_companies=json.dumps(rand_subset(companies, 1, 3)),
            preparation_status=random.choice(["early", "mid", "late"]),
            onboarding_completed_at=datetime.now(timezone.utc),
        )
        db.add(user)
        db.flush()  # get user.id

        db.add(Profile(
            user_id=user.id,
            full_name=user.full_name,
            college_name="Load Test Institute of Technology",
            degree="B.Tech",
            specialization="Computer Science",
            graduation_year=2026,
            cgpa=8.1,
        ))

        # Weekly plan + tasks (so /planner/plans returns real data)
        plan = WeeklyPlan(
            user_id=user.id,
            title="This week's plan",
            week_number=1,
            start_date=week_start,
            end_date=week_start + timedelta(days=6),
            generation_source="manual",
            status="active",
        )
        db.add(plan)
        db.flush()
        task_ids = []
        for t in range(5):
            task = PlannerTask(
                weekly_plan_id=plan.id,
                title=f"Sample planner task {t + 1}",
                category=random.choice(["DSA", "Subjects", "Resume", "Projects"]),
                priority=random.choice(["Low", "Medium", "High"]),
                status=random.choice(["Pending", "Completed"]),
                # NULL rather than a real datetime: SQLite's DateTime(timezone=True) doesn't
                # preserve tzinfo on round-trip (values come back naive), which crashes the
                # aware-datetime comparison in context_builder.py's due-today filter. The real
                # Postgres database doesn't have this gap (confirmed: every committed write path
                # to due_date constructs it tz-aware). due_date is nullable, and the filter
                # already treats NULL as "always due", so this keeps /planner/daily testable here.
                due_date=None,
                estimated_minutes=random.choice([30, 45, 60]),
                display_order=t,
            )
            db.add(task)
            db.flush()
            task_ids.append(task.id)
        tasks_by_user[user.id] = task_ids

        # Roadmap + milestones
        roadmap = RoleRoadmap(user_id=user.id, role=role)
        db.add(roadmap)
        db.flush()
        ms_ids = []
        for m in range(10):
            ms = RoadmapMilestone(
                roadmap_id=roadmap.id,
                title=f"Milestone {m + 1} for {role}",
                description=f"- Step one for milestone {m + 1}\n- Step two\n- Step three",
                category=random.choice(["DSA", "Subjects", "Projects", "Resume"]),
                priority_order=m,
                status=random.choice(["pending", "in_progress", "completed"]),
            )
            db.add(ms)
            db.flush()
            ms_ids.append(ms.id)
        milestones_by_user[user.id] = ms_ids

        # Notifications
        notif_ids = []
        for n in range(6):
            notif = Notification(
                user_id=user.id,
                notification_type=random.choice(["System", "Planner", "Mentor", "Achievement"]),
                title=f"Load test notification {n + 1}",
                body="Sample notification body for load testing.",
                read_at=None if n < 3 else datetime.now(timezone.utc),
            )
            db.add(notif)
            db.flush()
            notif_ids.append(notif.id)
        notifications_by_user[user.id] = notif_ids

        # A few vault bookmarks
        v_ids = []
        for pid in random.sample(dsa_ids, 3):
            v = VaultItem(
                user_id=user.id,
                item_type=VaultItemType.BOOKMARK,
                reference_type=VaultReferenceType.DSA,
                reference_id=pid,
                title=f"Problem {pid}",
            )
            db.add(v)
            db.flush()
            v_ids.append(v.id)
        vault_ids_by_user[user.id] = v_ids

        tokens[token] = {
            "id": supabase_id,
            "aud": "authenticated",
            "role": "authenticated",
            "email": email,
            "email_confirmed_at": datetime.now(timezone.utc).isoformat(),
            "user_metadata": {"full_name": user.full_name},
            # Harness-only field (not a real Supabase response field, harmlessly ignored
            # by get_current_user's .get() lookups): lets locustfile.py map a token
            # straight to the DB user_id, instead of relying on dict insertion order.
            "_user_id": user.id,
        }

        if i % 5 == 0:
            db.commit()
            print(f"[seed]   ...{i}/{N_USERS} users")

    db.commit()
    return tokens, {
        "dsa_ids": dsa_ids,
        "iq_ids": [r.id for r in db.query(InterviewQuestion.id).limit(500).all()],
        "dsa_topics": topics,
        "dsa_companies": companies,
        "iq_categories": iq_categories,
        "notifications_by_user": notifications_by_user,
        "vault_ids_by_user": vault_ids_by_user,
        "milestones_by_user": milestones_by_user,
        "tasks_by_user": tasks_by_user,
    }


def seed_catalog_postgres(db) -> dict[str, int]:
    """Fast idempotent PostgreSQL seeding via psycopg COPY (preserves real GIN/FTS indexes)."""
    counts = {
        "dsa_problems": db.query(DSAProblem).count(),
        "interview_questions": db.query(InterviewQuestion).count(),
        "quiz_questions": db.query(QuizQuestion).count(),
    }

    if counts["dsa_problems"] == 0:
        dsa_file = CSV_DIR / "ultimate_master_coding_questions.csv"
        print(f"[seed:pg] COPY dsa_problems from {dsa_file.name}...")
        raw_conn = engine.raw_connection()
        try:
            with raw_conn.cursor() as cur:
                with cur.copy(
                    'COPY dsa_problems (frontend_id, title, "titleSlug", difficulty, content, topic_tags, code_snippets, "acRate", companies, "problem_URL", is_premium) FROM STDIN'
                ) as copy:
                    with open(dsa_file, encoding="utf-8") as f:
                        for row in csv.DictReader(f):
                            try:
                                ac_rate = float(row.get("acRate") or "") if row.get("acRate") else None
                            except ValueError:
                                ac_rate = None
                            copy.write_row((
                                int(row["frontend_id"]),
                                row["title"][:255],
                                row["titleSlug"][:255],
                                row["difficulty"][:50],
                                row.get("content") or "",
                                clean_array_string(row.get("topic_tags", "[]")),
                                row.get("code_snippets") or "",
                                ac_rate,
                                clean_array_string(row.get("companies", "[]")),
                                (row.get("problem_URL") or "")[:500] or None,
                                str(row.get("is_premium", "False"))[:10],
                            ))
            raw_conn.commit()
        finally:
            raw_conn.close()
        counts["dsa_problems"] = db.query(DSAProblem).count()

    if counts["quiz_questions"] == 0:
        quiz_file = CSV_DIR / "seed_quiz_questions.csv"
        print(f"[seed:pg] COPY quiz_questions from {quiz_file.name}...")
        raw_conn = engine.raw_connection()
        try:
            with raw_conn.cursor() as cur:
                with cur.copy(
                    "COPY quiz_questions (id, section, topic, difficulty, question, option_a, option_b, option_c, option_d, correct_ans) FROM STDIN"
                ) as copy:
                    with open(quiz_file, encoding="utf-8") as f:
                        for row in csv.DictReader(f):
                            copy.write_row((
                                int(row["id"]),
                                row["section"][:100],
                                row["topic"][:100],
                                row["difficulty"][:20],
                                row["question"],
                                row["option_a"],
                                row["option_b"],
                                row["option_c"],
                                row["option_d"],
                                row["correct_ans"].strip().upper()[:1],
                            ))
            raw_conn.commit()
        finally:
            raw_conn.close()
        counts["quiz_questions"] = db.query(QuizQuestion).count()

    if counts["interview_questions"] == 0:
        iq_file = CSV_DIR / "seed_interview_questions_clean.csv"
        print(f"[seed:pg] COPY interview_questions from {iq_file.name}...")
        raw_conn = engine.raw_connection()
        try:
            with raw_conn.cursor() as cur:
                with cur.copy(
                    "COPY interview_questions (id, title, body, category, skill, difficulty, roles, source) FROM STDIN"
                ) as copy:
                    with open(iq_file, encoding="utf-8") as f:
                        for row in csv.DictReader(f):
                            copy.write_row((
                                int(row["id"]),
                                row["title"],
                                row.get("body") or "",
                                (row["category"] or "General")[:80],
                                (row.get("skill") or "")[:120] or None,
                                (row["difficulty"] or "Medium")[:20],
                                clean_array_string(row.get("roles", "[]")),
                                (row.get("source") or "curated")[:40],
                            ))
            raw_conn.commit()
        finally:
            raw_conn.close()
        counts["interview_questions"] = db.query(InterviewQuestion).count()

    for tbl in ("dsa_problems", "interview_questions", "quiz_questions"):
        db.execute(text(f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), COALESCE((SELECT MAX(id) FROM {tbl}), 1))"))
    db.commit()
    return counts


def ensure_real_user_records(db, real_sessions: list[dict], companies: list[str], topics: list[str], iq_categories: list[str]):
    """Idempotently ensure app tables are populated for real authenticated Supabase users."""
    dsa_ids = [r.id for r in db.query(DSAProblem.id).limit(500).all()]
    iq_ids = [r.id for r in db.query(InterviewQuestion.id).limit(500).all()]
    tokens = {}
    notifications_by_user = {}
    vault_ids_by_user = {}
    milestones_by_user = {}
    tasks_by_user = {}

    now_utc = datetime.now(timezone.utc)
    today = date.today()
    week_start = today - timedelta(days=today.weekday())

    skill_keys = ["data_structures", "operating_systems", "dbms", "computer_networks", "system_design"]
    skill_objs = {}
    for sk in skill_keys:
        s_obj = db.query(Skill).filter(Skill.skill_key == sk).first()
        if not s_obj:
            s_obj = Skill(skill_key=sk, skill_type="subject", category="Core Subjects")
            db.add(s_obj)
            db.flush()
        skill_objs[sk] = s_obj

    for idx, sess in enumerate(real_sessions):
        supa_id = sess["id"]
        email = sess["email"]
        full_name = (sess.get("user_metadata") or {}).get("full_name") or email.split("@")[0]
        user = db.query(User).filter(User.supabase_id == supa_id).first() or db.query(User).filter(User.email == email).first()
        if not user:
            role = TARGET_ROLES[idx % len(TARGET_ROLES)] if TARGET_ROLES else "Backend Engineer"
            user = User(
                supabase_id=supa_id,
                email=email,
                full_name=full_name,
                onboarding_step="completed",
                target_role=role,
                target_companies=json.dumps(rand_subset(companies, 1, 3)),
                preparation_status="early",
                onboarding_completed_at=now_utc,
            )
            db.add(user)
            db.flush()
        elif not user.supabase_id:
            user.supabase_id = supa_id

        if not db.query(Profile).filter(Profile.user_id == user.id).first():
            db.add(Profile(user_id=user.id, full_name=user.full_name or full_name, college_name="Real Stress University", graduation_year=2027))
        if not db.query(DashboardStatistics).filter(DashboardStatistics.user_id == user.id).first():
            db.add(DashboardStatistics(user_id=user.id, readiness_score=65.0, dsa_solved=3, planner_completion=50.0))

        plan = db.query(WeeklyPlan).filter(WeeklyPlan.user_id == user.id).first()
        if not plan:
            plan = WeeklyPlan(
                user_id=user.id,
                title="Real Load Test Plan",
                week_number=49,
                start_date=week_start,
                end_date=week_start + timedelta(days=6),
                generation_source="manual",
                status="active",
            )
            db.add(plan)
            db.flush()
            for t in range(3):
                db.add(PlannerTask(
                    weekly_plan_id=plan.id,
                    title=f"Core review task {t + 1}",
                    category="Subjects",
                    priority="High",
                    status="Pending",
                    due_date=now_utc,
                    estimated_minutes=45,
                    display_order=t,
                ))

        roadmap = db.query(RoleRoadmap).filter(RoleRoadmap.user_id == user.id).first()
        if not roadmap:
            roadmap = RoleRoadmap(user_id=user.id, role=user.target_role or "Backend Engineer")
            db.add(roadmap)
            db.flush()
            for m in range(5):
                db.add(RoadmapMilestone(
                    roadmap_id=roadmap.id,
                    title=f"Real Milestone {m + 1}",
                    description="- Study core theory\n- Practice timed quiz",
                    category=random.choice(["DSA", "Subjects", "Projects"]),
                    priority_order=m,
                    status="in_progress" if m == 0 else "pending",
                ))

        if db.query(UserSkillAssessment).filter(UserSkillAssessment.user_id == user.id).count() == 0:
            for s_obj in skill_objs.values():
                db.add(UserSkillAssessment(user_id=user.id, skill_id=s_obj.id, role=user.target_role or "Backend Engineer", self_rated_confidence=50))

        if dsa_ids and db.query(UserCodingProgress).filter(UserCodingProgress.user_id == user.id).count() == 0:
            db.add(UserCodingProgress(user_id=user.id, dsa_id=dsa_ids[0], status="solved"))
        if dsa_ids and db.query(VaultItem).filter(VaultItem.user_id == user.id).count() == 0:
            db.add(VaultItem(user_id=user.id, item_type=VaultItemType.BOOKMARK, reference_type=VaultReferenceType.DSA, reference_id=dsa_ids[0], title=f"Problem {dsa_ids[0]}"))
        if db.query(Notification).filter(Notification.user_id == user.id).count() == 0:
            db.add(Notification(user_id=user.id, notification_type="System", title="Real test ready", body="Real stress profile seeded.", read_at=None))

        db.flush()
        tasks_by_user[user.id] = [r[0] for r in db.query(PlannerTask.id).filter(PlannerTask.weekly_plan_id == plan.id).all()]
        milestones_by_user[user.id] = [r[0] for r in db.query(RoadmapMilestone.id).filter(RoadmapMilestone.roadmap_id == roadmap.id).all()]
        notifications_by_user[user.id] = [r[0] for r in db.query(Notification.id).filter(Notification.user_id == user.id).all()]
        vault_ids_by_user[user.id] = [r[0] for r in db.query(VaultItem.id).filter(VaultItem.user_id == user.id).all()]

        tok = sess["access_token"]
        tokens[tok] = {
            "id": user.supabase_id,
            "email": user.email,
            "user_metadata": {"full_name": user.full_name},
            "access_token": tok,
            "_user_id": user.id,
        }

    db.commit()
    return tokens, {
        "dsa_ids": dsa_ids,
        "iq_ids": iq_ids,
        "dsa_topics": topics,
        "dsa_companies": companies,
        "iq_categories": iq_categories,
        "notifications_by_user": notifications_by_user,
        "vault_ids_by_user": vault_ids_by_user,
        "milestones_by_user": milestones_by_user,
        "tasks_by_user": tasks_by_user,
    }


def main():
    if _IS_REAL_MODE:
        Base.metadata.create_all(bind=engine)
        print("[seed:real] PostgreSQL schema verified via Base.metadata.create_all()")
        real_tokens_input_path = os.getenv("STRESS_REAL_TOKENS_FILE")
        real_sessions = []
        if real_tokens_input_path and Path(real_tokens_input_path).exists():
            real_sessions = json.loads(Path(real_tokens_input_path).read_text(encoding="utf-8"))
        db = SessionLocal()
        try:
            catalog_counts = seed_catalog_postgres(db)
            topics = top_array_values(db, DSAProblem.topic_tags)
            companies = top_array_values(db, DSAProblem.companies)
            iq_categories = [r[0] for r in db.query(InterviewQuestion.category).distinct().limit(30).all() if r[0]]
            tokens, summary = ensure_real_user_records(db, real_sessions, companies, topics, iq_categories)
        finally:
            db.close()

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "real_tokens.json").write_text(json.dumps(tokens, indent=2), encoding="utf-8")
        (DATA_DIR / "real_seed_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"[seed:real] catalog={catalog_counts}, seeded_users={len(tokens)}")
        return

    db_file = Path(bootstrap.DB_PATH)
    if db_file.exists():
        db_file.unlink()
        print(f"[seed] removed old {db_file}")

    Base.metadata.create_all(bind=engine)
    print("[seed] schema created")

    db = SessionLocal()
    try:
        seed_catalog(db)
        topics = top_array_values(db, DSAProblem.topic_tags)
        companies = top_array_values(db, DSAProblem.companies)
        iq_categories = [r[0] for r in db.query(InterviewQuestion.category).distinct().limit(30).all() if r[0]]
        tokens, summary = seed_users(db, companies, topics, iq_categories)
    finally:
        db.close()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "tokens.json").write_text(json.dumps(tokens, indent=2), encoding="utf-8")
    (DATA_DIR / "seed_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"[seed] wrote {len(tokens)} tokens -> {DATA_DIR / 'tokens.json'}")
    print(f"[seed] wrote seed summary -> {DATA_DIR / 'seed_summary.json'}")
    print("[seed] done.")


if __name__ == "__main__":
    main()
