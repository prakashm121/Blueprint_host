"""
run_real.py — End-to-end real-system stress & verification runner.

Exercises LIVE infrastructure with zero database or auth stubs:
  1. Live PostgreSQL / Supavisor preflight + catalog/user seeding
  2. Live Upstash Redis TLS PING + atomic Lua INCR/EXPIRE/TTL verification
  3. Live Supabase Auth (/auth/v1/settings, bogus-JWT 403, + real JWTs if provided)
  4. Live Gemini API gateway smoke & optional SSE stream load test
  5. Live FastAPI security & rate-limit contract checks (including TrustedProxy CF-Connecting-IP)
  6. Concurrent PostgreSQL outbox stress (8 workers SKIP LOCKED + pg_try_advisory_lock + cleanup)
  7. Staged Locust capacity run (--stages 20,50,100) + redacted JSON/Markdown report generation

Run from backend/:
  .venv/Scripts/python.exe -m loadtest.run_real --stages 20,50,100
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from loadtest import bootstrap_real  # noqa: E402
from loadtest.bootstrap_real import BACKEND_DIR, HERE, redact_secret_url  # noqa: E402
from loadtest.real_auth import (  # noqa: E402
    acquire_real_sessions,
    cleanup_ephemeral_admin_users,
)

RESULTS_DIR = HERE / "results"
PYTHON_EXE = str(BACKEND_DIR / ".venv" / "Scripts" / "python.exe")
LOCUST_EXE = str(BACKEND_DIR / ".venv" / "Scripts" / "locust.exe")


def _safe_float(val: Any) -> float:
    try:
        return round(float(val), 2)
    except (TypeError, ValueError):
        return 0.0


def _parse_csv_stats(csv_path: Path) -> list[dict[str, Any]]:
    if not csv_path.exists():
        return []
    rows = []
    with open(csv_path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            rows.append({
                "method": row.get("Type") or "",
                "name": row.get("Name") or "",
                "requests": int(row.get("Request Count") or 0),
                "failures": int(row.get("Failure Count") or 0),
                "rps": _safe_float(row.get("Requests/s")),
                "p50_ms": _safe_float(row.get("50%")),
                "p95_ms": _safe_float(row.get("95%")),
                "p99_ms": _safe_float(row.get("99%")),
                "avg_ms": _safe_float(row.get("Average Response Time")),
                "max_ms": _safe_float(row.get("Max Response Time")),
            })
    return rows


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    json_body: Optional[dict[str, Any]] = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, str], str, float]:
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, body, (time.perf_counter() - t0) * 1000.0
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        return err.code, {k.lower(): v for k, v in err.headers.items()}, body, (time.perf_counter() - t0) * 1000.0


def run_preflight(args: argparse.Namespace) -> tuple[dict[str, Any], list[Any]]:
    from sqlalchemy import text
    from app.core import cache as core_cache
    from app.core.config import settings
    from app.core.rate_limit import _LUA_DAILY_INCR
    from app.db.session import SessionLocal
    from app.models.hub import DSAProblem, InterviewQuestion, QuizQuestion
    from app.models.user import User

    preflight: dict[str, Any] = {}

    # 1. PostgreSQL
    t0 = time.perf_counter()
    db = SessionLocal()
    try:
        pg_ver = db.execute(text("SELECT version()")).scalar()
        pg_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        preflight["postgres"] = {
            "status": "ok",
            "latency_ms": pg_ms,
            "version": (pg_ver or "").split(",")[0],
            "url": redact_secret_url(settings.DATABASE_URL),
            "counts": {
                "dsa_problems": db.query(DSAProblem).count(),
                "interview_questions": db.query(InterviewQuestion).count(),
                "quiz_questions": db.query(QuizQuestion).count(),
                "users": db.query(User).count(),
            },
        }
    finally:
        db.close()

    # 2. Redis (Upstash TLS + Lua)
    t1 = time.perf_counter()
    r_client = core_cache.ensure_redis_client()
    if r_client is None:
        raise RuntimeError("Redis client could not connect cleanly in real mode")
    pong = r_client.ping()
    ping_ms = round((time.perf_counter() - t1) * 1000.0, 2)
    test_key = f"rl:stress_preflight:{int(time.time())}"
    lua_res = r_client.eval(_LUA_DAILY_INCR, 1, test_key, "120")
    r_client.delete(test_key)
    preflight["redis"] = {
        "status": "ok" if pong else "error",
        "ping_ms": ping_ms,
        "url": redact_secret_url(settings.REDIS_URL),
        "lua_atomic_test": {"count": int(lua_res[0]), "ttl": int(lua_res[1])},
    }

    # 3. Supabase Auth + real sessions
    raw_jwts = [s.strip() for s in (args.jwt or "").split(",") if s.strip()]
    sessions, auth_diag = acquire_real_sessions(
        supabase_url=settings.SUPABASE_URL,
        anon_key=settings.SUPABASE_ANON_KEY,
        tokens_file=Path(args.tokens_file) if args.tokens_file else None,
        raw_jwts=raw_jwts,
        login_email=args.login_email or os.getenv("STRESS_AUTH_EMAIL"),
        login_password=args.login_password or os.getenv("STRESS_AUTH_PASSWORD"),
        service_role_key=args.service_role_key or os.getenv("STRESS_SUPABASE_SERVICE_ROLE_KEY"),
        ephemeral_user_count=args.ephemeral_users,
        try_auto_signup=args.auto_signup,
    )
    preflight["supabase_auth"] = {
        "url": settings.SUPABASE_URL,
        **auth_diag,
        "verified_session_count": len(sessions),
        "avg_verify_ms": round(sum(s.verify_ms for s in sessions) / len(sessions), 2) if sessions else None,
    }

    # 4. Gemini API optional live ping
    gemini_info: dict[str, Any] = {
        "configured": bool(settings.GEMINI_API_KEY),
        "model": settings.GEMINI_MODEL,
    }
    if args.gemini_smoke and settings.GEMINI_API_KEY:
        import asyncio
        from app.ai.gateway import ai_gateway

        tg = time.perf_counter()
        out = asyncio.run(
            ai_gateway.generate(
                task="quiz_generation",
                prompt='Return ONLY a JSON array containing 1 exact string: ["ok"]',
                timeout=30.0,
            )
        )
        gemini_info["smoke_status"] = "ok"
        gemini_info["smoke_latency_ms"] = round((time.perf_counter() - tg) * 1000.0, 2)
        gemini_info["smoke_preview"] = (str(out) or "")[:80]
    preflight["gemini"] = gemini_info

    return preflight, sessions


def run_outbox_stress(event_count: int = 120) -> dict[str, Any]:
    from sqlalchemy import update
    from app.db.session import SessionLocal
    from app.models.outbox_event import OutboxEvent
    from app.models.user import User
    from app.workers import handlers as worker_handlers
    from app.workers import outbox as outbox_mod
    from app.workers.event_types import MENTOR_CONTEXT_INVALIDATE

    db = SessionLocal()
    try:
        user = db.query(User).order_by(User.id.asc()).first()
        if not user:
            user = User(supabase_id="real-outbox-probe", email="outbox.probe@example.com", full_name="Outbox Probe")
            db.add(user)
            db.commit()
            db.refresh(user)
        uid = user.id
        db.query(OutboxEvent).filter(OutboxEvent.idempotency_key.like("real-stress-%")).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()

    orig_handler = worker_handlers.HANDLERS[MENTOR_CONTEXT_INVALIDATE]
    call_lock = threading.Lock()
    call_counts: Counter[str] = Counter()

    def instrumented(payload: dict):
        tag = payload.get("stress_tag")
        res = orig_handler(payload)
        if tag:
            with call_lock:
                call_counts[tag] += 1
        return res

    worker_handlers.HANDLERS[MENTOR_CONTEXT_INVALIDATE] = instrumented
    outbox_mod.HANDLERS[MENTOR_CONTEXT_INVALIDATE] = instrumented

    try:
        t0 = time.perf_counter()
        db = SessionLocal()
        try:
            for i in range(event_count):
                outbox_mod.enqueue_outbox(
                    db,
                    MENTOR_CONTEXT_INVALIDATE,
                    {"user_id": uid, "version": i + 1, "stress_tag": f"A-{i}"},
                    idempotency_key=f"real-stress-a-{i}",
                )
            db.commit()
        finally:
            db.close()
        enqueue_s = round(time.perf_counter() - t0, 2)

        t1 = time.perf_counter()
        worker_totals = []

        def worker():
            local = {"claimed": 0, "processed": 0, "stale_rejected": 0}
            while True:
                st = outbox_mod.process_outbox_events(batch_size=15, return_details=True)
                for k in local:
                    local[k] += st[k]
                if st["claimed"] == 0:
                    break
            worker_totals.append(local)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        process_s = round(time.perf_counter() - t1, 2)

        a_tags = {k: v for k, v in call_counts.items() if k.startswith("A-")}
        dups = sum(1 for v in a_tags.values() if v != 1)

        # Advisory lock contention test
        db = SessionLocal()
        try:
            for i in range(30):
                outbox_mod.enqueue_outbox(
                    db,
                    MENTOR_CONTEXT_INVALIDATE,
                    {"user_id": uid, "version": 500 + i, "stress_tag": f"B-{i}"},
                    idempotency_key=f"real-stress-b-{i}",
                )
            db.commit()
        finally:
            db.close()

        drain_runs = []

        def drain_worker():
            drain_runs.append(outbox_mod.drain_pending_outbox(max_batches=10, batch_size=10))

        d_threads = [threading.Thread(target=drain_worker) for _ in range(4)]
        for th in d_threads:
            th.start()
        for th in d_threads:
            th.join()
        b_tags = {k: v for k, v in call_counts.items() if k.startswith("B-")}
        if len(b_tags) < 30:
            drain_runs.append(outbox_mod.drain_pending_outbox(max_batches=10, batch_size=20))
            b_tags = {k: v for k, v in call_counts.items() if k.startswith("B-")}

        # Batched cleanup verification
        expired_ts = datetime.now(timezone.utc) - timedelta(hours=48)
        db = SessionLocal()
        try:
            db.execute(
                update(OutboxEvent)
                .where(OutboxEvent.idempotency_key.like("real-stress-%"))
                .values(processed_at=expired_ts)
            )
            db.commit()
        finally:
            db.close()
        cleanup_res = outbox_mod.cleanup_outbox_events(batch_size=50, max_batches=10)
        db = SessionLocal()
        try:
            remaining = db.query(OutboxEvent).filter(OutboxEvent.idempotency_key.like("real-stress-%")).count()
        finally:
            db.close()

        return {
            "enqueue_count": event_count,
            "enqueue_seconds": enqueue_s,
            "process_seconds": process_s,
            "throughput_ev_s": round(event_count / max(process_s, 0.001), 2),
            "claimed": sum(w["claimed"] for w in worker_totals),
            "processed": sum(w["processed"] for w in worker_totals),
            "unique_executions": len(a_tags),
            "duplicates": dups,
            "stale_rejected": sum(w["stale_rejected"] for w in worker_totals),
            "advisory_lock_contenders": len(drain_runs),
            "advisory_skipped_locked": sum(1 for r in drain_runs if r.get("skipped_locked")),
            "advisory_drained": len(b_tags),
            "cleanup_deleted_processed": cleanup_res["deleted_processed"],
            "remaining_stress_rows": remaining,
        }
    finally:
        worker_handlers.HANDLERS[MENTOR_CONTEXT_INVALIDATE] = orig_handler
        outbox_mod.HANDLERS[MENTOR_CONTEXT_INVALIDATE] = orig_handler


def run_contract_checks(base_url: str, internal_secret: str, sessions: list[Any], run_ai_probe: bool) -> dict[str, Any]:
    checks: dict[str, Any] = {}

    st, _, _, ms = _http_call(f"{base_url}/health")
    checks["health"] = {"status_code": st, "ms": round(ms, 1), "passed": st == 200}

    st, _, _, ms = _http_call(
        f"{base_url}/api/v1/hub/quiz/generate/stream",
        method="POST",
        json_body={"section": "OS", "topic": "Deadlocks", "difficulty": "Medium"},
    )
    checks["quiz_generate_unauth_401"] = {"status_code": st, "ms": round(ms, 1), "passed": st == 401}

    st, _, _, ms = _http_call(
        f"{base_url}/api/v1/hub/quiz/generate/stream",
        method="POST",
        headers={"Authorization": "Bearer invalid.jwt.token.for.real.supabase.check"},
        json_body={"section": "OS", "topic": "Deadlocks", "difficulty": "Medium"},
    )
    checks["quiz_generate_invalid_jwt_live_403"] = {"status_code": st, "ms": round(ms, 1), "passed": st == 403}

    st_no, _, _, _ = _http_call(f"{base_url}/api/v1/internal/scan-planner-reminders", method="POST")
    st_ok, body_ok, _, ms_ok = _http_call(
        f"{base_url}/api/v1/internal/scan-planner-reminders",
        method="POST",
        headers={"X-Internal-Secret": internal_secret},
    )
    checks["internal_cron_auth"] = {
        "unauth_status": st_no,
        "valid_status": st_ok,
        "ms": round(ms_ok, 1),
        "passed": st_no == 401 and st_ok == 200,
    }

    if sessions:
        auth_h = {"Authorization": f"Bearer {sessions[0].access_token}"}
        st_me, _, _, ms_me = _http_call(f"{base_url}/api/v1/auth/me", headers=auth_h)
        checks["live_supabase_auth_me"] = {"status_code": st_me, "ms": round(ms_me, 1), "passed": st_me == 200}

        st_bad, _, _, ms_bad = _http_call(
            f"{base_url}/api/v1/hub/quiz/generate/stream",
            method="POST",
            headers=auth_h,
            json_body={"section": "Backend", "topic": "Binary Search", "difficulty": "Medium"},
        )
        checks["quiz_generate_bad_scope_400"] = {"status_code": st_bad, "ms": round(ms_bad, 1), "passed": st_bad == 400}

        if run_ai_probe:
            st_sse, _, body_sse, ms_sse = _http_call(
                f"{base_url}/api/v1/hub/quiz/generate/stream",
                method="POST",
                headers=auth_h,
                json_body={"section": "Backend", "topic": "FastAPI", "difficulty": "Medium"},
                timeout=90.0,
            )
            checks["quiz_generate_live_gemini_sse"] = {
                "status_code": st_sse,
                "ms": round(ms_sse, 1),
                "has_sse_data": "data:" in body_sse,
                "passed": st_sse == 200 and "data:" in body_sse,
            }
    else:
        checks["live_authenticated_flows"] = {
            "status": "SKIPPED",
            "reason": "No verified real JWT provided (mailer_autoconfirm=false; supply --tokens-file, --jwt, --login-email/--login-password, or --service-role-key).",
        }

    return checks


def _wait_for_server(base_url: str, proc: subprocess.Popen, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Server at {base_url} exited early with code {proc.returncode}")
        try:
            st, _, _, _ = _http_call(f"{base_url}/health", timeout=2.0)
            if st == 200:
                return
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(0.5)
    raise RuntimeError(f"Server at {base_url} did not become healthy within {timeout_s}s")


def run_proxy_rate_limit_verification(base_env: dict[str, str], port: int = 8803) -> dict[str, Any]:
    """Verify TrustedProxyMiddleware (CF-Connecting-IP) + RateLimitMiddleware 429 behavior live."""
    env = base_env.copy()
    env["GLOBAL_RATE_LIMIT_PER_MINUTE"] = "4"
    env["TRUST_PROXY_HEADERS"] = "true"
    env["TRUSTED_PROXY_HOSTS"] = "127.0.0.1/32"
    env.pop("LOADTEST_DISABLE_GLOBAL_RL", None)

    proc = subprocess.Popen(
        [PYTHON_EXE, "-m", "loadtest.server_entry_real", str(port)],
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        _wait_for_server(base, proc)

        client_a_statuses = []
        retry_after = None
        for _ in range(5):
            st, hdrs, _, _ = _http_call(
                f"{base}/api/v1/status",
                headers={"CF-Connecting-IP": "198.51.100.10"},
            )
            client_a_statuses.append(st)
            if st == 429:
                retry_after = hdrs.get("retry-after")

        st_b, _, _, _ = _http_call(
            f"{base}/api/v1/status",
            headers={"CF-Connecting-IP": "198.51.100.20"},
        )
        return {
            "cf_ip_a_statuses": client_a_statuses,
            "cf_ip_b_isolated_status": st_b,
            "retry_after_header": retry_after,
            "passed": client_a_statuses == [200, 200, 200, 200, 429] and st_b == 200 and bool(retry_after),
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def write_reports(report: dict[str, Any]) -> tuple[Path, Path, list[Path]]:
    from loadtest.make_real_charts import generate_real_charts

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = RESULTS_DIR / f"real_stress_{ts}.json"
    md_path = RESULTS_DIR / f"real_stress_{ts}.md"

    charts = generate_real_charts(report, RESULTS_DIR, tag=ts)
    report["charts"] = [c.name for c in charts]
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    lines = [
        "# Blueprint Real-System Stress & Verification Report",
        "",
        f"- **Generated:** {report['timestamp']}",
        f"- **PostgreSQL:** `{report['preflight']['postgres']['url']}` (`{report['preflight']['postgres']['version']}`, preflight `{report['preflight']['postgres']['latency_ms']} ms`)",
        f"- **Redis:** `{report['preflight']['redis']['url']}` (`PING {report['preflight']['redis']['ping_ms']} ms`, Lua count=`{report['preflight']['redis']['lua_atomic_test']['count']}`)",
        f"- **Supabase Auth:** `{report['preflight']['supabase_auth']['url']}` (Google=`{report['preflight']['supabase_auth']['google_enabled']}`, autoconfirm=`{report['preflight']['supabase_auth']['mailer_autoconfirm']}`, source=`{report['preflight']['supabase_auth']['source']}`, sessions=`{report['preflight']['supabase_auth']['verified_session_count']}`)",
        f"- **Gemini:** configured=`{report['preflight']['gemini']['configured']}`, model=`{report['preflight']['gemini']['model']}`",
        "",
        "## Security & Contract Checks",
        "",
        "| Check | Passed | Details |",
        "|---|---|---|",
    ]
    for name, info in report["contracts"].items():
        passed = info.get("passed", info.get("status"))
        detail = json.dumps({k: v for k, v in info.items() if k != "passed"})
        lines.append(f"| `{name}` | `{passed}` | `{detail}` |")

    ob = report["outbox_stress"]
    lines.extend([
        "",
        "## PostgreSQL Outbox Concurrency Stress",
        "",
        f"- Enqueued: **{ob['enqueue_count']}** in `{ob['enqueue_seconds']}s`",
        f"- Processed by 8 workers (`FOR UPDATE SKIP LOCKED` + `claim_token`): **{ob['processed']}/{ob['claimed']}** in `{ob['process_seconds']}s` (**{ob['throughput_ev_s']} ev/s**)",
        f"- Unique executions: **{ob['unique_executions']}**, Duplicates: **{ob['duplicates']}**, Stale claim rejections: **{ob['stale_rejected']}**",
        f"- Advisory lock (`pg_try_advisory_lock`): **{ob['advisory_skipped_locked']}/{ob['advisory_lock_contenders']}** skipped lock, **{ob['advisory_drained']}** drained",
        f"- Batched cleanup deleted: **{ob['cleanup_deleted_processed']}**, Remaining stress rows: **{ob['remaining_stress_rows']}**",
    ])

    if report.get("http_stages"):
        lines.extend([
            "",
            "## Staged HTTP Load Results (Real PostgreSQL + Real Redis)",
            "",
            "| Users | Runtime | Reqs | Failures | Fail % | RPS | Median (ms) | p95 (ms) | p99 (ms) | Auth Scope |",
            "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ])
        for st in report["http_stages"]:
            agg = next((r for r in st["endpoints"] if r["name"] == "Aggregated"), None)
            if agg:
                fail_pct = round((agg["failures"] / agg["requests"]) * 100.0, 2) if agg["requests"] else 0.0
                lines.append(
                    f"| {st['users']} | {st['runtime']} | {agg['requests']} | {agg['failures']} | "
                    f"{fail_pct}% | {agg['rps']} | {agg['p50_ms']} | {agg['p95_ms']} | {agg['p99_ms']} | {st['auth_scope']} |"
                )

    if report.get("ai_stage"):
        lines.extend(["", "## Real Gemini SSE AI Stage", ""])
        for row in report["ai_stage"]["endpoints"]:
            if row["name"] == "Aggregated" or row["requests"] > 0:
                lines.append(f"- `{row['name']}`: {row['requests']} reqs, {row['failures']} fails, p50={row['p50_ms']}ms, p95={row['p95_ms']}ms")

    if charts:
        lines.extend(["", "## Charts", ""])
        for c in charts:
            lines.append(f"![{c.stem}]({c.name})")

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path, charts


def main():
    parser = argparse.ArgumentParser(description="Run real-mode end-to-end verification and stress tests.")
    parser.add_argument("--stages", default="20,50,100", help="Comma-separated Locust user stages (default: 20,50,100)")
    parser.add_argument("--stage-time", default="30s", help="Duration per HTTP capacity stage (default: 30s)")
    parser.add_argument("--ai-users", type=int, default=0, help="Bounded real-Gemini Locust users (only runs when authenticated sessions exist; default: 0)")
    parser.add_argument("--ai-time", default="45s", help="Duration of real Gemini AI stage (default: 45s)")
    parser.add_argument("--outbox-events", type=int, default=120, help="Outbox concurrency event count (default: 120)")
    parser.add_argument("--tokens-file", default="", help="JSON file of pre-acquired Supabase JWT access_token(s)")
    parser.add_argument("--jwt", default="", help="Comma-separated live Supabase JWT(s)")
    parser.add_argument("--login-email", default="", help="Confirmed Supabase test user email")
    parser.add_argument("--login-password", default="", help="Confirmed Supabase test user password")
    parser.add_argument("--service-role-key", default="", help="Supabase service_role key for ephemeral test users")
    parser.add_argument("--ephemeral-users", type=int, default=5, help="Number of admin/auto-signup users to create when enabled")
    parser.add_argument("--auto-signup", action="store_true", help="Attempt /auth/v1/signup when mailer_autoconfirm=true")
    parser.add_argument("--gemini-smoke", action="store_true", help="Execute 1 live Gemini API sanity call during preflight")
    parser.add_argument("--skip-http", action="store_true", help="Skip Locust HTTP stages")
    args = parser.parse_args()

    from app.core.config import settings

    print("[1/5] Running real-infrastructure preflight...")
    preflight, sessions = run_preflight(args)
    print(f"    Preflight complete. Verified live Supabase sessions: {len(sessions)}")

    tmp_dir = Path(tempfile.mkdtemp(prefix="blueprint_real_load_"))
    sessions_json_path = tmp_dir / "input_sessions.json"
    sessions_json_path.write_text(
        json.dumps([
            {
                "id": s.supabase_id,
                "email": s.email,
                "user_metadata": {"full_name": s.full_name},
                "access_token": s.access_token,
            }
            for s in sessions
        ]),
        encoding="utf-8",
    )

    try:
        print("[2/5] Seeding PostgreSQL cleanly (real schema + COPY catalog)...")
        seed_env = os.environ.copy()
        seed_env["LOADTEST_MODE"] = "real"
        seed_env["LOADTEST_DATA_DIR"] = str(tmp_dir)
        seed_env["STRESS_REAL_TOKENS_FILE"] = str(sessions_json_path)
        seed_res = subprocess.run([PYTHON_EXE, "-m", "loadtest.seed", "--real"], cwd=str(BACKEND_DIR), env=seed_env, check=True)
        _ = seed_res

        print("[3/5] Running PostgreSQL Outbox concurrency stress...")
        outbox_report = run_outbox_stress(args.outbox_events)

        print("[4/5] Running live FastAPI security, proxy rate-limit & HTTP stress stages...")
        base_env = os.environ.copy()
        base_env["LOADTEST_MODE"] = "real"
        base_env["LOADTEST_DATA_DIR"] = str(tmp_dir)
        base_env["LOADTEST_LITE_GEMINI"] = "1"

        proxy_rl = run_proxy_rate_limit_verification(base_env, port=8803)

        http_stages = []
        ai_stage = None
        contracts = {}

        cap_env = base_env.copy()
        cap_env["LOADTEST_DISABLE_GLOBAL_RL"] = "1"
        server_proc = subprocess.Popen(
            [PYTHON_EXE, "-m", "loadtest.server_entry_real", "8802"],
            cwd=str(BACKEND_DIR),
            env=cap_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            base_url = "http://127.0.0.1:8802"
            _wait_for_server(base_url, server_proc)

            contracts = run_contract_checks(
                base_url,
                settings.INTERNAL_TRIGGER_SECRET,
                sessions,
                run_ai_probe=args.gemini_smoke,
            )
            contracts["trusted_proxy_cf_ip_rate_limit"] = proxy_rl

            if not args.skip_http:
                auth_scope = "real_supabase_jwt" if sessions else "public_and_unauth_guards_only"
                for u_str in [s.strip() for s in args.stages.split(",") if s.strip()]:
                    users_n = int(u_str)
                    prefix = tmp_dir / f"real_stage_{users_n}"
                    spawn_rate = min(max(users_n // 3, 5), 25)
                    print(f"    Running Locust stage: {users_n} users @ {args.stage_time} ({auth_scope})...")
                    subprocess.run(
                        [
                            LOCUST_EXE,
                            "-f", str(HERE / "locustfile.py"),
                            "--host", base_url,
                            "--headless",
                            "--users", str(users_n),
                            "--spawn-rate", str(spawn_rate),
                            "--run-time", args.stage_time,
                            "--stop-timeout", "5",
                            "--csv", str(prefix),
                            "--only-summary",
                        ],
                        cwd=str(BACKEND_DIR),
                        env=cap_env,
                        capture_output=True,
                        text=True,
                    )
                    http_stages.append({
                        "users": users_n,
                        "runtime": args.stage_time,
                        "auth_scope": auth_scope,
                        "endpoints": _parse_csv_stats(Path(f"{prefix}_stats.csv")),
                    })
                    time.sleep(2.0)
        finally:
            server_proc.terminate()
            try:
                server_proc.wait(timeout=5)
            except Exception:
                server_proc.kill()

        if args.ai_users > 0 and sessions:
            print(f"    Starting isolated server on 8804 for concurrent AI stage ({args.ai_users} users @ {args.ai_time})...")
            time.sleep(2.0)
            ai_env = cap_env.copy()
            ai_env["LOADTEST_ENABLE_QUIZ_STREAM"] = "1"
            ai_env["LOADTEST_RAISE_AI_QUOTAS"] = "1"
            ai_server = subprocess.Popen(
                [PYTHON_EXE, "-m", "loadtest.server_entry_real", "8804"],
                cwd=str(BACKEND_DIR),
                env=ai_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                ai_url = "http://127.0.0.1:8804"
                _wait_for_server(ai_url, ai_server)
                ai_prefix = tmp_dir / "real_stage_ai"
                subprocess.run(
                    [
                        LOCUST_EXE,
                        "-f", str(HERE / "locustfile_ai.py"),
                        "--host", ai_url,
                        "--headless",
                        "--users", str(args.ai_users),
                        "--spawn-rate", str(args.ai_users),
                        "--run-time", args.ai_time,
                        "--stop-timeout", "10",
                        "--csv", str(ai_prefix),
                        "--only-summary",
                    ],
                    cwd=str(BACKEND_DIR),
                    env=ai_env,
                    capture_output=True,
                    text=True,
                )
                ai_stage = {
                    "users": args.ai_users,
                    "runtime": args.ai_time,
                    "endpoints": _parse_csv_stats(Path(f"{ai_prefix}_stats.csv")),
                }
            finally:
                ai_server.terminate()
                try:
                    ai_server.wait(timeout=5)
                except Exception:
                    ai_server.kill()

        print("[5/5] Writing structured JSON & Markdown reports...")
        report = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "preflight": preflight,
            "contracts": contracts,
            "outbox_stress": outbox_report,
            "http_stages": http_stages,
            "ai_stage": ai_stage,
        }
        json_path, md_path, charts = write_reports(report)
        print(f"    JSON report: {json_path}")
        print(f"    MD report:   {md_path}")
        for c in charts:
            print(f"    Chart PNG:   {c}")
    finally:
        srk = args.service_role_key or os.getenv("STRESS_SUPABASE_SERVICE_ROLE_KEY")
        if srk and sessions:
            cleaned = cleanup_ephemeral_admin_users(settings.SUPABASE_URL, srk, sessions)
            if cleaned:
                print(f"[cleanup] Removed {cleaned} temporary Supabase auth user(s)")


if __name__ == "__main__":
    main()
