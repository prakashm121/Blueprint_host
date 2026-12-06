"""
bench_latency.py — On-demand Blueprint Mentor/Teacher ASGI streaming latency benchmark.

Exercises the complete FastAPI HTTP route end-to-end via a custom non-buffering
ASGI harness:
    HTTP request -> Auth -> DB lookup -> Rate limit -> User msg persistence ->
    Routing -> Generation / Deterministic Greeting -> Assistant persistence ->
    SSE delivery -> ASGI send completion (more_body=False).

Keeps mock and live benchmarks strictly separated:
    python backend/bench_latency.py --mode mock --runs 100
    python backend/bench_latency.py --mode live-smoke --runs 3
    python backend/bench_latency.py --mode live --runs 10
    python backend/bench_latency.py --mode live-smoke --scenarios new_convo_greeting explicit_teacher_explain
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_ROOT = Path(__file__).resolve().parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import main as backend_main
from app.ai.gateway import AIGateway
from app.api import deps
from app.api import mentor as mentor_api
from app.core import cache as core_cache
from app.core import rate_limit
from app.core.config import settings
from app.core.telemetry import telemetry, _percentile
from app.db.session import Base, SessionLocal as ProdSessionLocal
from app.models.assessment import Skill, UserSkillAssessment
from app.models.dashboard_stats import DashboardStatistics
from app.models.hub import InterviewQuestion
from app.models.hub_progress import UserCodingProgress
from app.models.mentor import MentorConversation, MentorMessage
from app.models.outbox_event import OutboxEvent
from app.models.planner import PlannerTask, WeeklyPlan
from app.models.profile import Profile
from app.models.resume import ResumeAnalysis
from app.models.roadmap import RoadmapMilestone, RoleRoadmap
from app.models.user import User
from app.services.mentor import service as mentor_service

@compiles(ARRAY, "sqlite")
def _compile_array_sqlite(type_, compiler, **kw):
    return "TEXT"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


DEFAULT_SCENARIOS: list[dict[str, Any]] = [
    {
        "name": "new_convo_greeting",
        "init_mode": None,
        "init_topic": None,
        "message": "Hi",
        "expected_mode": "mentor",
    },
    {
        "name": "teacher_greeting",
        "init_mode": "teacher",
        "init_topic": "Operating Systems",
        "message": "Hi",
        "expected_mode": "teacher",
        "expected_topic": "Operating Systems",
    },
    {
        "name": "explicit_teacher_explain",
        "init_mode": None,
        "init_topic": None,
        "message": "Explain virtual memory",
        "expected_mode": "teacher",
        "expected_cls_src": "fast_path",
    },
    {
        "name": "explicit_teacher_compare",
        "init_mode": "mentor",
        "init_topic": None,
        "message": "Compare TCP and UDP",
        "expected_mode": "teacher",
        "expected_cls_src": "fast_path",
    },
    {
        "name": "mentor_career_compare",
        "init_mode": "teacher",
        "init_topic": "Operating Systems",
        "message": "Compare the career opportunities in backend and frontend engineering.",
        "expected_mode": "mentor",
        "expected_topic": "Operating Systems",
        "expected_cls_src": "fast_path",
    },
    {
        "name": "ambiguous_semantic_compare",
        "init_mode": "mentor",
        "init_topic": None,
        "message": "TCP and UDP seem similar on the surface. What makes their behavior different?",
        "expected_mode": "teacher",
        "expected_cls_src": "semantic",
    },
    {
        "name": "complex_proof_high",
        "init_mode": "teacher",
        "init_topic": "Greedy Algorithms",
        "message": "Prove that Kruskal's greedy algorithm always produces a minimum spanning tree.",
        "expected_mode": "teacher",
    },
]

_SAMPLE_MENTOR_CTX = {
    "profile": {"full_name": "Benchmark Student", "target_role": "Backend Engineer"},
    "accountability": {
        "tone_instruction": "Supportive and direct.",
        "weak_areas": ["Concurrency", "SQL Indexing"],
        "strong_areas": ["Python", "REST APIs"],
    },
    "roadmap": {
        "role": "Backend Engineer",
        "total": 8,
        "completed": 5,
        "next_milestone": {"title": "Distributed Caching", "category": "Backend"},
    },
    "progress_snapshot": "- 5/8 roadmap milestones completed\n- 42 DSA problems solved",
}

_SAMPLE_TEACHER_CTX = {
    "student_proficiency": "intermediate",
    "student_confidence": 55,
    "skill_category": "Core Subjects",
    "current_skill": "Operating Systems",
    "related_skills_in_category": {"SQL": 70, "Networking": 60},
    "target_role": "Backend Engineer",
}


def _make_isolated_sqlite_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        User.__table__,
        Profile.__table__,
        DashboardStatistics.__table__,
        WeeklyPlan.__table__,
        PlannerTask.__table__,
        RoleRoadmap.__table__,
        RoadmapMilestone.__table__,
        Skill.__table__,
        UserSkillAssessment.__table__,
        InterviewQuestion.__table__,
        UserCodingProgress.__table__,
        ResumeAnalysis.__table__,
        MentorConversation.__table__,
        MentorMessage.__table__,
        OutboxEvent.__table__,
    ]
    saved_indexes = {}
    for tbl in tables:
        pg_idxs = {
            idx
            for idx in tbl.indexes
            if idx.name == "ix_iq_fts" or any("to_tsvector" in str(e).lower() for e in idx.expressions)
        }
        if pg_idxs:
            saved_indexes[tbl] = pg_idxs
            tbl.indexes.difference_update(pg_idxs)
    try:
        Base.metadata.create_all(bind=engine, tables=tables)
    finally:
        for tbl, idxs in saved_indexes.items():
            tbl.indexes.update(idxs)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


async def invoke_asgi_stream(
    asgi_app,
    *,
    convo_id: int,
    payload: dict[str, Any],
    token: str,
    request_id: str,
) -> dict[str, Any]:
    """
    Drive the FastAPI ASGI app directly without buffering response chunks.
    Captures genuine streaming first-chunk latency and server ASGI completion
    (more_body=False). Note: http_response_complete_ms measures when the server
    finished emitting ASGI body frames, NOT remote browser paint/network receive.
    """
    body_bytes = json.dumps(payload).encode("utf-8")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"/api/v1/mentor/conversations/{convo_id}/stream",
        "raw_path": f"/api/v1/mentor/conversations/{convo_id}/stream".encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1:8000"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body_bytes)).encode("ascii")),
            (b"authorization", f"Bearer {token}".encode("ascii")),
            (b"x-request-id", request_id.encode("ascii")),
        ],
        "client": ("127.0.0.1", 51000),
        "server": ("127.0.0.1", 8000),
        "state": {},
    }

    request_sent = False
    completed_event = asyncio.Event()

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await completed_event.wait()
        return {"type": "http.disconnect"}

    status_code = 0
    raw_chunks: list[bytes] = []
    started_at = time.perf_counter()
    first_chunk_ms: Optional[float] = None
    asgi_complete_ms: Optional[float] = None
    prev_body_mono: Optional[float] = None
    harness_asgi_max_gap_ms = 0.0

    async def send(message: dict[str, Any]):
        nonlocal status_code, first_chunk_ms, asgi_complete_ms, prev_body_mono, harness_asgi_max_gap_ms
        msg_type = message.get("type")
        if msg_type == "http.response.start":
            status_code = int(message.get("status", 0))
        elif msg_type == "http.response.body":
            now_mono = time.perf_counter()
            chunk_bytes = message.get("body") or b""
            if chunk_bytes:
                raw_chunks.append(chunk_bytes)
                if first_chunk_ms is None:
                    first_chunk_ms = round((now_mono - started_at) * 1000.0, 2)
                if prev_body_mono is not None:
                    gap = round((now_mono - prev_body_mono) * 1000.0, 2)
                    if gap > harness_asgi_max_gap_ms:
                        harness_asgi_max_gap_ms = gap
                prev_body_mono = now_mono
            if not message.get("more_body", False):
                asgi_complete_ms = round((now_mono - started_at) * 1000.0, 2)
                completed_event.set()

    try:
        await asgi_app(scope, receive, send)
    finally:
        completed_event.set()

    sse_text = b"".join(raw_chunks).decode("utf-8", errors="replace")
    done_event: Optional[dict[str, Any]] = None
    error_events: list[dict[str, Any]] = []
    stream_text_len = 0
    for line in sse_text.splitlines():
        if line.startswith("data: "):
            try:
                evt = json.loads(line[6:])
                if "chunk" in evt and isinstance(evt["chunk"], str):
                    stream_text_len += len(evt["chunk"])
                elif evt.get("done"):
                    done_event = evt
                elif "error" in evt:
                    error_events.append(evt)
            except json.JSONDecodeError:
                pass

    return {
        "status_code": status_code,
        "harness_first_chunk_ms": first_chunk_ms,
        "harness_asgi_complete_ms": asgi_complete_ms,
        "harness_asgi_max_gap_ms": round(harness_asgi_max_gap_ms, 2),
        "done_event": done_event,
        "error_events": error_events,
        "sse_reply_chars": stream_text_len,
    }


async def _async_val(v):
    return v


def _patch_mock_runtime(SessionFactory):
    gw = AIGateway()
    originals = {
        "deps.SessionLocal": deps.SessionLocal,
        "mentor_api.SessionLocal": mentor_api.SessionLocal,
        "deps.verify": deps.verify_supabase_token_with_api,
        "core_cache.redis_client": core_cache.redis_client,
        "mentor_service.ai_gateway": mentor_service.ai_gateway,
        "mentor_api.get_mentor_context_async": mentor_api.get_mentor_context_async,
        "mentor_api.build_teacher_context": mentor_api.build_teacher_context,
    }

    async def mock_generate(*, task, prompt, schema=None, timeout=None, request_context=None, **kw):
        await asyncio.sleep(0.015)
        p = prompt.lower()
        if "prove" in p or "kruskal" in p:
            return mentor_service.HybridClassificationResult(
                target_agent="teacher",
                teaching_intent=mentor_service.TeachingMode.DSA,
                teaching_task=mentor_service.TeachingTask.DEEP_DIVE,
                extracted_topic="Kruskal Minimum Spanning Tree",
                complexity=mentor_service.ComplexityLevel.HIGH,
                confidence=0.95,
            )
        if "tcp and udp" in p:
            return mentor_service.HybridClassificationResult(
                target_agent="teacher",
                teaching_intent=mentor_service.TeachingMode.SYSTEM_DESIGN,
                teaching_task=mentor_service.TeachingTask.COMPARE,
                extracted_topic="TCP vs UDP",
                complexity=mentor_service.ComplexityLevel.MEDIUM,
                confidence=0.94,
            )
        return mentor_service.HybridClassificationResult(
            target_agent="mentor",
            mentor_task=mentor_service.MentorTask.PROGRESS_CHECK,
            complexity=mentor_service.ComplexityLevel.MEDIUM,
            confidence=0.91,
        )

    async def mock_stream(*, model, contents, config):
        await asyncio.sleep(0.025)
        async def _gen():
            yield SimpleNamespace(text="Mock chunk 1. ")
            await asyncio.sleep(0.012)
            yield SimpleNamespace(text="Mock chunk 2 complete.")
        return _gen()

    gw.generate = mock_generate
    gw.router.select_from_pool = lambda pool, **kw: _async_val(["gemini-3.5-flash"])
    gw.client.aio.models.generate_content_stream = mock_stream

    core_cache.redis_client = None
    deps.SessionLocal = SessionFactory
    mentor_api.SessionLocal = SessionFactory
    mentor_service.ai_gateway = gw
    mentor_api.get_mentor_context_async = lambda *a, **kw: _async_val(_SAMPLE_MENTOR_CTX)
    mentor_api.build_teacher_context = lambda db, u, topic: {
        **_SAMPLE_TEACHER_CTX,
        "current_skill": topic or _SAMPLE_TEACHER_CTX["current_skill"],
    }
    deps.verify_supabase_token_with_api = lambda tok: {
        "id": f"bench-supa-{tok}",
        "email": f"bench-{tok}@example.com",
    }

    def restore():
        deps.SessionLocal = originals["deps.SessionLocal"]
        mentor_api.SessionLocal = originals["mentor_api.SessionLocal"]
        deps.verify_supabase_token_with_api = originals["deps.verify"]
        core_cache.redis_client = originals["core_cache.redis_client"]
        mentor_service.ai_gateway = originals["mentor_service.ai_gateway"]
        mentor_api.get_mentor_context_async = originals["mentor_api.get_mentor_context_async"]
        mentor_api.build_teacher_context = originals["mentor_api.build_teacher_context"]

    return restore


async def run_benchmark(
    *,
    mode: str,
    runs: int,
    scenario_names: Optional[list[str]] = None,
) -> dict[str, Any]:
    if mode not in ("mock", "live-smoke", "live"):
        raise ValueError(f"Unsupported benchmark mode: {mode}")

    is_mock = mode == "mock"
    telemetry.reset()
    rate_limit._windows.clear()

    scenarios = DEFAULT_SCENARIOS
    if scenario_names:
        wanted = set(scenario_names)
        scenarios = [s for s in DEFAULT_SCENARIOS if s["name"] in wanted]
        if not scenarios:
            raise ValueError(f"No matching scenarios found for: {scenario_names}")

    restore_fn = None
    SessionFactory = _make_isolated_sqlite_session() if is_mock else ProdSessionLocal
    orig_verify = deps.verify_supabase_token_with_api

    bench_tag = uuid.uuid4().hex[:10]
    created_user_ids: list[int] = []
    created_convo_ids: list[int] = []

    try:
        if is_mock:
            restore_fn = _patch_mock_runtime(SessionFactory)
            token_map: dict[str, tuple[str, str]] = {}
            deps.verify_supabase_token_with_api = lambda tok: {
                "id": token_map[tok][0] if tok in token_map else f"bench-supa-{tok}",
                "email": token_map[tok][1] if tok in token_map else f"bench-{tok}@example.com",
            }
        else:
            token_map = {}
            deps.verify_supabase_token_with_api = (
                lambda tok: {"id": token_map[tok][0], "email": token_map[tok][1]}
                if tok in token_map
                else orig_verify(tok)
            )

        rows: list[dict[str, Any]] = []
        for run_idx in range(runs):
            for sc_idx, item in enumerate(scenarios):
                # Isolated per-turn benchmark user & conversation so rate-limit & state checks
                # execute authentically on every turn without cross-scenario 429 or real-user pollution.
                turn_supa_id = f"bench-supa-{bench_tag}-r{run_idx}-s{sc_idx}"
                turn_email = f"bench-{bench_tag}-r{run_idx}-s{sc_idx}@example.com"
                turn_token = f"{'mock' if is_mock else 'live'}-{bench_tag}-r{run_idx}-s{sc_idx}"
                token_map[turn_token] = (turn_supa_id, turn_email)

                db = SessionFactory()
                try:
                    user = User(
                        email=turn_email,
                        full_name="Benchmark Student",
                        supabase_id=turn_supa_id,
                        is_active=True,
                        mentor_context_version=1,
                    )
                    db.add(user)
                    db.commit()
                    db.refresh(user)
                    turn_user_id = user.id
                    created_user_ids.append(turn_user_id)
                finally:
                    db.close()

                db_c = SessionFactory()
                try:
                    convo = MentorConversation(
                        user_id=turn_user_id,
                        title=f"bench-{bench_tag}-{item['name']}-{run_idx}",
                        agent_mode=item["init_mode"],
                        active_topic=item["init_topic"],
                    )
                    db_c.add(convo)
                    db_c.commit()
                    db_c.refresh(convo)
                    cid = convo.id
                    created_convo_ids.append(cid)
                finally:
                    db_c.close()

                rate_limit._windows.clear()

                req_id = f"bench-{bench_tag}-{run_idx}-{item['name']}"
                asgi_res = await invoke_asgi_stream(
                    backend_main.app,
                    convo_id=cid,
                    payload={"content": item["message"]},
                    token=turn_token,
                    request_id=req_id,
                )

                telemetry.flush(timeout=2.0)
                trace_row = next(
                    (r for r in telemetry.get_summary(include_recent=20)["recent"] if r.get("request_id") == req_id),
                    {},
                )

                # Verify persisted DB state after SSE response completion
                db_v = SessionFactory()
                try:
                    updated_convo = db_v.query(MentorConversation).filter(MentorConversation.id == cid).first()
                    msgs = (
                        db_v.query(MentorMessage)
                        .filter(MentorMessage.conversation_id == cid)
                        .order_by(MentorMessage.id.asc())
                        .all()
                    )
                    final_mode = updated_convo.agent_mode if updated_convo else None
                    final_topic = updated_convo.active_topic if updated_convo else None
                    persisted_roles = [m.role for m in msgs]
                    assistant_status = msgs[-1].status if msgs and msgs[-1].role == "assistant" else None
                finally:
                    db_v.close()

                rows.append(
                    {
                        "run": run_idx + 1,
                        "benchmark_mode": mode,
                        "scenario": item["name"],
                        "request_id": req_id,
                        "status_code": asgi_res["status_code"],
                        "persisted_roles": persisted_roles,
                        "assistant_status": assistant_status,
                        "final_mode": final_mode,
                        "final_topic": final_topic,
                        "harness_first_chunk_ms": asgi_res["harness_first_chunk_ms"],
                        "harness_asgi_complete_ms": asgi_res["harness_asgi_complete_ms"],
                        "harness_asgi_max_gap_ms": asgi_res["harness_asgi_max_gap_ms"],
                        **trace_row,
                    }
                )

        # Compute per-scenario summary percentiles
        per_scenario: dict[str, dict[str, Any]] = {}
        metric_keys = (
            "auth_ms",
            "pre_db_ms",
            "router_ms",
            "context_ms",
            "fallback_wait_ms",
            "model_ttft_ms",
            "http_first_chunk_ms",
            "stream_tail_ms",
            "provider_max_chunk_gap_ms",
            "asgi_max_chunk_gap_ms",
            "finalization_ms",
            "http_response_complete_ms",
            "total_ms",
            "unattributed_ms",
            "chars_per_sec",
        )
        for item in scenarios:
            sname = item["name"]
            srows = [r for r in rows if r["scenario"] == sname]
            metrics_out: dict[str, Any] = {}
            for k in metric_keys:
                vals = [float(r[k]) for r in srows if isinstance(r.get(k), (int, float))]
                if vals:
                    metrics_out[k] = {
                        "count": len(vals),
                        "p50": _percentile(vals, 50.0),
                        "p95": _percentile(vals, 95.0),
                    }
            per_scenario[sname] = metrics_out

        telemetry.flush(timeout=2.0)
        summary = telemetry.get_summary(include_recent=0)
        return {
            "benchmark_mode": mode,
            "runs_per_scenario": runs,
            "timing_boundary_note": (
                "http_response_complete_ms measures server ASGI send completion (more_body=False), "
                "not remote browser paint. chars_per_sec measures character throughput (chars/sec)."
            ),
            "scenarios": rows,
            "per_scenario": per_scenario,
            "summary": summary,
        }
    finally:
        # Clean up isolated benchmark DB records cleanly
        if created_user_ids:
            db_clean = SessionFactory()
            try:
                if created_convo_ids:
                    db_clean.query(MentorMessage).filter(
                        MentorMessage.conversation_id.in_(created_convo_ids)
                    ).delete(synchronize_session=False)
                    db_clean.query(MentorConversation).filter(
                        MentorConversation.id.in_(created_convo_ids)
                    ).delete(synchronize_session=False)
                db_clean.query(User).filter(User.id.in_(created_user_ids)).delete(synchronize_session=False)
                db_clean.commit()
            except Exception:
                db_clean.rollback()
            finally:
                db_clean.close()
        deps.verify_supabase_token_with_api = orig_verify
        if restore_fn is not None:
            restore_fn()


def _fmt(v: Any) -> str:
    return f"{v:.1f}" if isinstance(v, (int, float)) else "-"


def main():
    parser = argparse.ArgumentParser(description="On-demand Blueprint ASGI streaming latency benchmark")
    parser.add_argument(
        "--mode",
        choices=("mock", "live-smoke", "live"),
        default="live-smoke",
        help="Execution mode: mock (offline), live-smoke (3 runs default), or live (10 runs default).",
    )
    parser.add_argument("--mock", action="store_true", help="Alias for --mode mock")
    parser.add_argument("--runs", type=int, default=None, help="Runs per scenario (defaults: mock=20, live-smoke=3, live=10)")
    parser.add_argument("--scenarios", nargs="*", default=None, help="Optional subset of scenario names")
    parser.add_argument("--out", type=str, default=None, help="Optional JSON report path")
    args = parser.parse_args()

    mode = "mock" if args.mock else args.mode
    default_runs = {"mock": 20, "live-smoke": 3, "live": 10}[mode]
    runs = max(1, int(args.runs or default_runs))

    result = asyncio.run(run_benchmark(mode=mode, runs=runs, scenario_names=args.scenarios))

    print(f"\n=== Blueprint ASGI Benchmark | mode={result['benchmark_mode']} | runs={runs} ===")
    print(f"Note: {result['timing_boundary_note']}")
    header = (
        f"{'Run':>3} {'Scenario':<27} {'Mode':<8} {'Src':<22} {'Cmp':<6} {'Model':<21} "
        f"{'Rtr':>6} {'Http1':>7} {'Tail':>7} {'ProvGap':>8} {'AsgiGap':>8} {'Fin':>6} {'HttpEnd':>8} {'Chars/s':>8} {'St'}"
    )
    print(header)
    print("-" * len(header))
    for r in result["scenarios"]:
        print(
            f"{r['run']:>3} "
            f"{str(r.get('scenario')):<27} "
            f"{str(r.get('final_mode') or r.get('mode')):<8} "
            f"{str(r.get('classifier_source')):<22} "
            f"{str(r.get('complexity')):<6} "
            f"{str(r.get('selected_model', '-')):<21} "
            f"{_fmt(r.get('router_ms')):>6} "
            f"{_fmt(r.get('http_first_chunk_ms') or r.get('harness_first_chunk_ms')):>7} "
            f"{_fmt(r.get('stream_tail_ms')):>7} "
            f"{_fmt(r.get('provider_max_chunk_gap_ms')):>8} "
            f"{_fmt(r.get('asgi_max_chunk_gap_ms') or r.get('harness_asgi_max_gap_ms')):>8} "
            f"{_fmt(r.get('finalization_ms')):>6} "
            f"{_fmt(r.get('http_response_complete_ms') or r.get('harness_asgi_complete_ms')):>8} "
            f"{_fmt(r.get('chars_per_sec')):>8} "
            f"{r.get('status')}"
        )

    print("\nOverall Stage Percentiles (ms / chars_per_sec):")
    for stage, stats in result["summary"]["latencies"].items():
        if stats["count"]:
            print(f"  {stage:<26} count={stats['count']:<4} p50={stats['p50_ms']:<8} p95={stats['p95_ms']}")

    if args.out:
        out_path = Path(args.out)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"\nSaved latency report to {out_path}")


if __name__ == "__main__":
    main()
