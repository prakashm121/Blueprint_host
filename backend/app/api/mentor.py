import inspect
import json
import time
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
import asyncio
import logging
import anyio
from sqlalchemy import func, text
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field, field_validator
from typing import Optional

from app.api import deps
from app.ai.errors import AIError
from app.core.config import settings
from app.core.request_context import create_request_context_from_request
from app.core.telemetry import telemetry
from app.core.rate_limit import (
    enforce_daily,
    enforce_window,
    ist_day_start_utc,
    seconds_until_ist_midnight,
    too_many_requests,
)
from app.services.mentor.mentor_context import get_mentor_context_async
from app.db.session import SessionLocal, get_db
from app.models.user import User
from app.models.mentor import MentorConversation, MentorMessage
from app.services.context_builder import build_teacher_context
from app.services.mentor.classifier import (
    ConversationRouteDecision,
    detect_teacher_task,
    estimate_deterministic_complexity,
    infer_teaching_mode,
    resolve_route_deterministically,
)
from app.services.mentor.service import (
    generate_greeting_response_stream,
    generate_teacher_response_stream,
    generate_mentor_response_stream,
    resolve_turn_hybrid,
)


logger = logging.getLogger("placementos.mentor.api")
router = APIRouter()

# ---------------------------------------------------------------------------
# Rate limiting helper
# ---------------------------------------------------------------------------

def _enforce_mentor_limits(db: Session, user: User, conversation_id: int) -> None:
    """Burst, per-day and per-conversation ("session") message limits. Raises 429 when exceeded."""
    enforce_window(
        "mentor", user.id, settings.MENTOR_MAX_PER_MINUTE, 60,
        "You're sending messages too quickly. Please wait a moment.",
    )

    # Counted from the messages table: authoritative and survives restarts.
    sent_in_conversation = (
        db.query(func.count(MentorMessage.id))
        .filter(
            MentorMessage.conversation_id == conversation_id,
            MentorMessage.user_id == user.id,
            MentorMessage.role == "user",
        )
        .scalar()
    )
    if sent_in_conversation >= settings.MENTOR_MAX_PER_CONVERSATION:
        raise too_many_requests(
            f"This conversation has reached its {settings.MENTOR_MAX_PER_CONVERSATION}-message limit. "
            "Start a new conversation to continue.",
            60,
        )

    sent_today = (
        db.query(func.count(MentorMessage.id))
        .filter(
            MentorMessage.user_id == user.id,
            MentorMessage.role == "user",
            MentorMessage.created_at >= ist_day_start_utc(),
        )
        .scalar()
    )
    if sent_today >= settings.MENTOR_MAX_PER_DAY:
        raise too_many_requests(
            f"You've reached today's limit of {settings.MENTOR_MAX_PER_DAY} mentor messages. "
            "It resets at midnight IST.",
            seconds_until_ist_midnight(),
        )


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class CreateConversationRequest(BaseModel):
    title: Optional[str] = "New conversation"


class MessageRequest(BaseModel):
    content: str = Field(..., max_length=settings.MENTOR_MAX_MESSAGE_CHARS)
    seed_context: Optional[dict] = None
    model_override: Optional[str] = None

    @field_validator("seed_context")
    @classmethod
    def _limit_seed_context_size(cls, v):
        if v is not None and len(json.dumps(v, default=str)) > 8000:
            raise ValueError("seed_context is too large")
        return v


class ConversationSummary(BaseModel):
    id: int
    title: str
    updated_at: str

    class Config:
        from_attributes = True


class ConversationDetail(BaseModel):
    id: int
    title: str
    messages: list[dict]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("/conversations", response_model=list[ConversationSummary])
def list_conversations(
    db: Session = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    convos = (
        db.query(MentorConversation)
        .filter(MentorConversation.user_id == current_user.id)
        .order_by(MentorConversation.updated_at.desc())
        .limit(20)
        .all()
    )
    return [
        ConversationSummary(
            id=c.id,
            title=c.title,
            updated_at=c.updated_at.isoformat() if c.updated_at else "",
        )
        for c in convos
    ]


@router.post("/conversations")
def create_conversation(
    body: CreateConversationRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    enforce_daily(
        "mentor_new_conversation", current_user.id, settings.MENTOR_MAX_NEW_CONVERSATIONS_PER_DAY,
        "Too many new conversations today. Please continue an existing one.",
    )
    convo = MentorConversation(
        user_id=current_user.id,
        title=(body.title or "New conversation")[:200],
    )
    db.add(convo)
    db.commit()
    db.refresh(convo)
    return {"id": convo.id, "title": convo.title}


@router.get("/conversations/{conversation_id}", response_model=ConversationDetail)
def get_conversation(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    convo = db.query(MentorConversation).filter(
        MentorConversation.id == conversation_id,
        MentorConversation.user_id == current_user.id,
    ).first()
    if not convo:
        raise HTTPException(status_code=404, detail="Conversation not found")

    messages = (
        db.query(MentorMessage)
        .filter(MentorMessage.conversation_id == convo.id)
        .order_by(MentorMessage.created_at.asc(), MentorMessage.id.asc())
        .all()
    )
    return ConversationDetail(
        id=convo.id,
        title=convo.title,
        messages=[
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "status": getattr(m, "status", "completed"),
                "created_at": m.created_at.isoformat(),
            }
            for m in messages
        ],
    )


def _persist_completed_message_sync(
    *,
    convo_id: int,
    user_id: int,
    reply_text: str,
    request_id: str,
) -> Optional[dict]:
    db = SessionLocal()
    try:
        if db.bind and db.bind.dialect.name == "postgresql":
            db.execute(text("SET LOCAL statement_timeout = 3000"))
        assistant_msg = MentorMessage(
            conversation_id=convo_id,
            user_id=user_id,
            role="assistant",
            content=reply_text,
            status="completed",
            error_code=None,
        )
        db.add(assistant_msg)
        db.commit()
        db.refresh(assistant_msg)
        return {
            "id": assistant_msg.id,
            "created_at": assistant_msg.created_at.isoformat(),
        }
    except Exception as exc:
        db.rollback()
        logger.error(
            "[Stream] Finalization persistence failed chars=%d: %s",
            len(reply_text),
            exc,
        )
        return None
    finally:
        db.close()


def _cleanup_or_persist_interrupted_sync(
    *,
    convo_id: int,
    user_id: int,
    user_msg_id: int,
    reply_text: str,
    error_code: str,
    request_id: str,
) -> None:
    db = SessionLocal()
    try:
        if db.bind and db.bind.dialect.name == "postgresql":
            db.execute(text("SET LOCAL statement_timeout = 3000"))
        if not reply_text:
            umsg = db.query(MentorMessage).filter(MentorMessage.id == user_msg_id).first()
            if umsg is not None:
                db.delete(umsg)
                db.commit()
        else:
            assistant_msg = MentorMessage(
                conversation_id=convo_id,
                user_id=user_id,
                role="assistant",
                content=reply_text,
                status="interrupted",
                error_code=error_code,
            )
            db.add(assistant_msg)
            db.commit()
    except Exception as exc:
        db.rollback()
        logger.error(
            "[Stream] Interrupted/cleanup persistence failed error_code=%s chars=%d: %s",
            error_code,
            len(reply_text),
            exc,
        )
    finally:
        db.close()


def _resolve_hub_direct_route(
    seed_ctx: dict,
    *,
    message: str,
    prev_mode: Optional[str],
    prev_topic: Optional[str],
) -> Optional[ConversationRouteDecision]:
    """Build deterministic Teacher route decision for direct Interview Hub button launches."""
    hub_src = seed_ctx.get("source")
    if hub_src not in ("interview_hub", "dsa_hub", "dsa_topic"):
        return None

    raw_topics = seed_ctx.get("topics")
    first_dsa_topic = raw_topics[0] if isinstance(raw_topics, list) and raw_topics else None
    clean_topic = (
        seed_ctx.get("skill")
        or seed_ctx.get("topic")
        or first_dsa_topic
        or seed_ctx.get("category")
        or prev_topic
        or "General"
    )
    if isinstance(clean_topic, str):
        clean_topic = clean_topic.strip()[:120] or "General"
    else:
        clean_topic = "General"

    t_intent = "dsa" if hub_src in ("dsa_hub", "dsa_topic") else infer_teaching_mode(message.lower(), clean_topic)
    t_task = detect_teacher_task(message)
    complexity = (
        "medium"
        if hub_src in ("interview_hub", "dsa_hub")
        else estimate_deterministic_complexity(message, mode="teacher", teaching_task=t_task)
    )
    return ConversationRouteDecision(
        conversation_mode="teacher",
        current_topic=clean_topic,
        mentor_task="general",
        teaching_intent=t_intent,
        teaching_task=t_task,
        complexity=complexity,
        action="switch_to_teacher" if prev_mode != "teacher" else "stay",
        source="hub_direct",
        needs_semantic_classification=False,
        confidence=1.0,
        is_smalltalk=False,
    )


def _apply_optimistic_state_and_teacher_ctx_sync(
    *,
    convo_id: int,
    user: User,
    expected_state_version: int,
    new_mode: str,
    new_topic: Optional[str],
    new_task: str,
    prev_mode: Optional[str],
    prev_topic: Optional[str],
) -> Optional[dict]:
    """
    Conditionally update conversation mode/topic using optimistic state_version
    so concurrent older requests never overwrite newer conversation state.
    If final mode is teacher, builds teacher_ctx inside the same short session.
    """
    db = SessionLocal()
    try:
        if db.bind and db.bind.dialect.name == "postgresql":
            db.execute(text("SET LOCAL statement_timeout = 3000"))

        if new_mode != prev_mode or new_topic != prev_topic:
            updated = (
                db.query(MentorConversation)
                .filter(
                    MentorConversation.id == convo_id,
                    MentorConversation.state_version == expected_state_version,
                )
                .update(
                    {
                        "agent_mode": new_mode,
                        "active_topic": new_topic,
                        "current_task": new_task,
                        "state_version": expected_state_version + 1,
                    },
                    synchronize_session=False,
                )
            )
            if updated == 0:
                logger.info(
                    "[Stream] Skipped stale state write convo_id=%s expected_state_version=%s",
                    convo_id,
                    expected_state_version,
                )
            db.commit()

        if new_mode == "teacher":
            return build_teacher_context(db, user, new_topic)
        return None
    finally:
        db.close()


def _fn_accepts_kwarg(fn, kwarg_name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
        return kwarg_name in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except Exception:
        return False


@router.post("/conversations/{conversation_id}/stream")
async def stream_message(
    conversation_id: int,
    body: MessageRequest,
    request: Request,
    current_user: User = Depends(deps.get_current_active_user_short_session),
):
    """
    SSE streaming endpoint. Returns text/event-stream.
    Uses short-lived DB sessions closed before any Gemini classification or
    generation so no DB connection is held during AI calls.
    """
    import json as _json

    trimmed = (body.content or "").strip()
    if not trimmed:
        raise HTTPException(status_code=422, detail="Message cannot be empty")

    model_override = body.model_override if body.model_override in settings.GEMINI_MENTOR_MODELS else None
    expected_ctx_ver = int(getattr(current_user, "mentor_context_version", 1) or 1)

    # Short pre-stream DB transaction: validate, rate-limit, load history, persist user_msg, close session.
    t_handler = time.perf_counter()
    handler_mono = time.perf_counter()
    pre_db = SessionLocal()
    teacher_ctx = None
    det_ms = 0.0
    teacher_ctx_ms = 0.0
    try:
        convo = pre_db.query(MentorConversation).filter(
            MentorConversation.id == conversation_id,
            MentorConversation.user_id == current_user.id,
        ).first()
        if not convo:
            raise HTTPException(status_code=404, detail="Conversation not found")

        _enforce_mentor_limits(pre_db, current_user, convo.id)

        history_msgs = (
            pre_db.query(MentorMessage)
            .filter(MentorMessage.conversation_id == convo.id)
            .order_by(MentorMessage.created_at.asc(), MentorMessage.id.asc())
            .limit(20)
            .all()
        )
        history = [{"role": m.role, "content": m.content} for m in history_msgs]

        prev_mode, prev_topic = convo.agent_mode, convo.active_topic
        expected_state_ver = int(getattr(convo, "state_version", 1) or 1)
        seed_ctx = body.seed_context if isinstance(body.seed_context, dict) else None

        t_det0 = time.perf_counter()
        hub_decision = (
            _resolve_hub_direct_route(seed_ctx, message=trimmed, prev_mode=prev_mode, prev_topic=prev_topic)
            if seed_ctx
            else None
        )
        route_decision = hub_decision or resolve_route_deterministically(
            current_mode=prev_mode,
            current_topic=prev_topic,
            message=trimmed,
        )
        det_ms = (time.perf_counter() - t_det0) * 1000.0

        needs_async_hybrid = bool(
            route_decision.needs_semantic_classification and settings.AI_ENABLE_HYBRID_ROUTING
        )
        req_ctx = create_request_context_from_request(request, mode=route_decision.conversation_mode)
        perf_base = getattr(req_ctx, "_perf_started_at", None)
        if perf_base is not None:
            auth_ms = round(max(0.0, (handler_mono - perf_base) * 1000.0), 2)
        else:
            auth_ms = round(max(0.0, (time.monotonic() - req_ctx.started_at) * 1000.0), 2)
        req_ctx.set_trace(auth_ms=auth_ms)

        user_msg = MentorMessage(
            conversation_id=convo.id,
            user_id=current_user.id,
            role="user",
            content=trimmed,
        )
        pre_db.add(user_msg)

        if not needs_async_hybrid:
            final_task = (
                route_decision.mentor_task
                if route_decision.conversation_mode == "mentor"
                else route_decision.teaching_task
            )
            if (
                route_decision.conversation_mode != prev_mode
                or route_decision.current_topic != prev_topic
                or convo.current_task != final_task
            ):
                convo.agent_mode = route_decision.conversation_mode
                convo.active_topic = route_decision.current_topic
                convo.current_task = final_task
                convo.state_version = expected_state_ver + 1

        pre_db.commit()
        pre_db.refresh(user_msg)
        user_msg_id = user_msg.id
        convo_id = convo.id

        if (
            not needs_async_hybrid
            and not route_decision.is_smalltalk
            and route_decision.conversation_mode == "teacher"
        ):
            t_ctx0 = time.perf_counter()
            if seed_ctx is not None:
                try:
                    teacher_ctx = build_teacher_context(
                        pre_db,
                        current_user,
                        route_decision.current_topic,
                        seed_context=seed_ctx,
                    )
                except TypeError:
                    teacher_ctx = build_teacher_context(pre_db, current_user, route_decision.current_topic)
            else:
                teacher_ctx = build_teacher_context(pre_db, current_user, route_decision.current_topic)
            teacher_ctx_ms = (time.perf_counter() - t_ctx0) * 1000.0
            req_ctx.set_trace(context_ms=round(teacher_ctx_ms, 2))
            logger.info("[Latency] DB/Context (Teacher): %.3fs", teacher_ctx_ms / 1000.0)
    finally:
        pre_db.close()

    pre_db_ms = round(max(0.0, (time.perf_counter() - t_handler) * 1000.0 - det_ms - teacher_ctx_ms), 2)
    req_ctx.set_trace(pre_db_ms=pre_db_ms)

    # Semantic routing runs strictly AFTER closing pre_db (zero DB connection held during LLM call)
    router_ms = det_ms
    if needs_async_hybrid:
        t_sem0 = time.perf_counter()
        route_decision = await resolve_turn_hybrid(
            current_mode=prev_mode,
            current_topic=prev_topic,
            message=trimmed,
            history=history,
            request_context=req_ctx,
            allow_semantic_llm=True,
        )
        router_ms += (time.perf_counter() - t_sem0) * 1000.0
        # Correction E: Recalculate deadlines from original http_started_at for final authoritative mode
        req_ctx.recalculate_for_mode(route_decision.conversation_mode)
        final_task = (
            route_decision.mentor_task
            if route_decision.conversation_mode == "mentor"
            else route_decision.teaching_task
        )
        if (
            (not route_decision.is_smalltalk and route_decision.conversation_mode == "teacher")
            or route_decision.conversation_mode != prev_mode
            or route_decision.current_topic != prev_topic
        ):
            t_ctx0 = time.perf_counter()
            if route_decision.is_smalltalk:
                await asyncio.to_thread(
                    _apply_optimistic_state_and_teacher_ctx_sync,
                    convo_id=convo_id,
                    user=current_user,
                    expected_state_version=expected_state_ver,
                    new_mode=route_decision.conversation_mode,
                    new_topic=route_decision.current_topic,
                    new_task=final_task,
                    prev_mode=prev_mode,
                    prev_topic=prev_topic,
                )
            else:
                teacher_ctx = await asyncio.to_thread(
                    _apply_optimistic_state_and_teacher_ctx_sync,
                    convo_id=convo_id,
                    user=current_user,
                    expected_state_version=expected_state_ver,
                    new_mode=route_decision.conversation_mode,
                    new_topic=route_decision.current_topic,
                    new_task=final_task,
                    prev_mode=prev_mode,
                    prev_topic=prev_topic,
                )
                if route_decision.conversation_mode == "teacher":
                    teacher_ctx_ms = (time.perf_counter() - t_ctx0) * 1000.0
                    req_ctx.set_trace(context_ms=round(teacher_ctx_ms, 2))

    authoritative_mode = route_decision.conversation_mode or "mentor"
    convo_topic = route_decision.current_topic
    req_ctx.route_decision = route_decision
    router_ms_rounded = round(router_ms, 2)
    if route_decision.is_smalltalk:
        req_ctx.set_trace(context_ms=0.0)
    req_ctx.set_trace(
        router_ms=router_ms_rounded,
        routing_action=route_decision.action,
        classifier_source=route_decision.source,
        complexity=route_decision.complexity,
        thinking_level=route_decision.complexity,
    )
    logger.info(
        "[Latency] Classification/Router: %.3fs pre_db=%.3fs mode=%s src=%s complexity=%s",
        router_ms_rounded / 1000.0,
        pre_db_ms / 1000.0,
        authoritative_mode,
        route_decision.source,
        route_decision.complexity,
    )

    telemetry_emitted = False

    def _emit_telemetry_once():
        nonlocal telemetry_emitted
        if telemetry_emitted:
            return
        telemetry_emitted = True
        if req_ctx.http_timings:
            if "http_first_chunk_ms" in req_ctx.http_timings:
                req_ctx.set_trace(http_first_chunk_ms=req_ctx.http_timings["http_first_chunk_ms"])
            if "asgi_max_chunk_gap_ms" in req_ctx.http_timings:
                req_ctx.set_trace(asgi_max_chunk_gap_ms=req_ctx.http_timings["asgi_max_chunk_gap_ms"])
            if "http_response_complete_ms" in req_ctx.http_timings:
                req_ctx.set_trace(http_response_complete_ms=req_ctx.http_timings["http_response_complete_ms"])
        total_ms = req_ctx.elapsed_ms()
        tr = req_ctx.trace
        attributed = sum(
            float(tr.get(k) or 0.0)
            for k in (
                "auth_ms",
                "pre_db_ms",
                "router_ms",
                "context_ms",
                "fallback_wait_ms",
                "model_ttft_ms",
                "stream_tail_ms",
                "finalization_ms",
            )
        )
        req_ctx.set_trace(
            total_ms=total_ms,
            unattributed_ms=round(total_ms - attributed, 2),
        )
        telemetry.record_trace(req_ctx.trace)

    req_state = getattr(request, "state", None)
    has_middleware_hook = False
    if req_state is not None and hasattr(req_ctx, "http_timings") and isinstance(getattr(req_state, "http_timings", None), dict):
        try:
            req_state.on_request_done = _emit_telemetry_once
            has_middleware_hook = True
        except Exception:
            has_middleware_hook = False

    async def event_generator():
        full_reply: list[str] = []
        persisted = False
        stream_status = "completed"
        failure_code = "AI_STREAM_INTERRUPTED"
        gen = None
        finalization_ms = 0.0
        try:
            t1 = time.perf_counter()
            if route_decision.is_smalltalk:
                req_ctx.set_trace(context_ms=0.0)
                gen = generate_greeting_response_stream(
                    message=trimmed,
                    history=history,
                    student_name=getattr(current_user, "full_name", None),
                    mode=authoritative_mode,
                    active_topic=convo_topic,
                    model_override=model_override,
                    request_context=req_ctx,
                )
            elif authoritative_mode == "teacher":
                t_kwargs = {
                    "context": teacher_ctx,
                    "topic": convo_topic or "General",
                    "message": trimmed,
                    "history": history,
                    "model_override": model_override,
                    "request_context": req_ctx,
                }
                if _fn_accepts_kwarg(generate_teacher_response_stream, "route_decision"):
                    t_kwargs["route_decision"] = route_decision
                gen = generate_teacher_response_stream(**t_kwargs)
            else:
                mentor_ctx = await get_mentor_context_async(
                    current_user.id,
                    expected_version=expected_ctx_ver,
                    request_context=req_ctx,
                    user_obj=current_user,
                )
                mentor_ctx_ms = round((time.perf_counter() - t1) * 1000.0, 2)
                req_ctx.set_trace(context_ms=mentor_ctx_ms)
                logger.info("[Latency] DB/Context (Mentor): %.3fs", mentor_ctx_ms / 1000.0)
                m_kwargs = {
                    "context": mentor_ctx,
                    "message": trimmed,
                    "history": history,
                    "model_override": model_override,
                    "request_context": req_ctx,
                }
                if _fn_accepts_kwarg(generate_mentor_response_stream, "route_decision"):
                    m_kwargs["route_decision"] = route_decision
                gen = generate_mentor_response_stream(**m_kwargs)

            t2 = time.perf_counter()
            async for chunk in gen:
                full_reply.append(chunk)
                yield f"data: {_json.dumps({'chunk': chunk})}\n\n"

            logger.info(
                "[Latency] Generation Stream (%s): %.3fs | Total so far: %.1fms",
                authoritative_mode.capitalize(),
                time.perf_counter() - t2,
                req_ctx.elapsed_ms(),
            )

            if full_reply:
                reply_text = "".join(full_reply)
                persist_budget = max(0.5, min(settings.AI_FINALIZATION_RESERVE_SECONDS, req_ctx.remaining_finalization() or settings.AI_FINALIZATION_RESERVE_SECONDS))
                t_fin0 = time.perf_counter()
                try:
                    saved = await asyncio.wait_for(
                        asyncio.to_thread(
                            _persist_completed_message_sync,
                            convo_id=convo_id,
                            user_id=current_user.id,
                            reply_text=reply_text,
                            request_id=req_ctx.request_id,
                        ),
                        timeout=persist_budget,
                    )
                except asyncio.TimeoutError:
                    saved = None
                    logger.error(
                        "[Stream] Finalization persistence timed out budget=%.2fs chars=%d",
                        persist_budget,
                        len(reply_text),
                    )
                finalization_ms = (time.perf_counter() - t_fin0) * 1000.0
                if saved is not None:
                    persisted = True
                    yield f"data: {_json.dumps({'done': True, 'id': saved['id'], 'created_at': saved['created_at']})}\n\n"

        except asyncio.CancelledError:
            stream_status = "interrupted"
            failure_code = "CLIENT_DISCONNECTED"
            logger.info(
                "[Stream] Client disconnected / cancelled elapsed_ms=%.1f partial_chunks=%d",
                req_ctx.elapsed_ms(),
                len(full_reply),
            )
            raise
        except AIError as e:
            stream_status = "interrupted" if full_reply else "error"
            failure_code = getattr(e, "error_code", "AI_ERROR")
            logger.warning(
                "[Stream] AIError code=%s elapsed_ms=%.1f partial_chunks=%d detail=%s",
                failure_code,
                req_ctx.elapsed_ms(),
                len(full_reply),
                e,
            )
            yield f"data: {_json.dumps({'error': 'The AI service is unavailable right now.'})}\n\n"
            return
        except Exception as e:
            stream_status = "interrupted" if full_reply else "error"
            failure_code = "AI_STREAM_INTERRUPTED"
            logger.exception(
                "[Stream] Unexpected event_generator ERROR elapsed_ms=%.1f: %s",
                req_ctx.elapsed_ms(),
                e,
            )
            yield f"data: {_json.dumps({'error': 'The AI service is unavailable right now.'})}\n\n"
            return
        finally:
            with anyio.CancelScope(shield=True):
                if gen is not None and hasattr(gen, "aclose"):
                    try:
                        await gen.aclose()
                    except BaseException:
                        pass
                if not persisted:
                    reply_text = "".join(full_reply)
                    cleanup_budget = max(0.5, min(settings.AI_FINALIZATION_RESERVE_SECONDS, req_ctx.remaining_finalization() or settings.AI_FINALIZATION_RESERVE_SECONDS))
                    t_cln0 = time.perf_counter()
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                _cleanup_or_persist_interrupted_sync,
                                convo_id=convo_id,
                                user_id=current_user.id,
                                user_msg_id=user_msg_id,
                                reply_text=reply_text,
                                error_code=failure_code,
                                request_id=req_ctx.request_id,
                            ),
                            timeout=cleanup_budget,
                        )
                        persisted = True
                    except Exception as cleanup_exc:
                        logger.error(
                            "[Stream] Shielded cleanup timed out/failed error_code=%s: %s",
                            failure_code,
                            cleanup_exc,
                        )
                    finalization_ms += (time.perf_counter() - t_cln0) * 1000.0
            req_ctx.set_trace(
                status=stream_status,
                error_code=None if stream_status == "completed" else failure_code,
                finalization_ms=round(finalization_ms, 2),
            )
            if not has_middleware_hook:
                _emit_telemetry_once()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )





