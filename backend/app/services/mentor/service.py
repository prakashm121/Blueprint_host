import inspect
import logging
import time
from enum import Enum
from pydantic import BaseModel
from typing import Literal, Optional
from app.ai.gateway import ai_gateway
from app.core.config import settings
from app.core.request_context import RequestContext
from app.prompts.mentor.teacher import get_teacher_prompt
from app.prompts.mentor.mentor import get_mentor_prompt
from app.services.mentor.classifier import (
    ConversationRouteDecision,
    detect_teacher_task,
    estimate_deterministic_complexity,
    is_greeting_or_smalltalk,
    resolve_route_deterministically,
)

logger = logging.getLogger("placementos.mentor.service")

class TeachingMode(str, Enum):
    THEORY = "theory"
    CODING = "coding"
    DSA = "dsa"
    BACKEND = "backend"
    FRONTEND = "frontend"
    DATABASE = "database"
    SYSTEM_DESIGN = "system_design"
    DEVOPS = "devops"
    AI_ML = "ai_ml"
    SECURITY = "security"
    TESTING = "testing"
    APTITUDE = "aptitude"
    LOGICAL = "logical"
    VERBAL = "verbal"
    BEHAVIORAL = "behavioral"
    DESIGN = "design"
    DEBUGGING = "debugging"
    SYNTAX = "syntax"
    SMALLTALK = "smalltalk"

CATEGORY_TO_MODE = {
    "Programming Languages": TeachingMode.CODING.value,
    "Frontend": TeachingMode.FRONTEND.value,
    "Backend": TeachingMode.BACKEND.value,
    "Database": TeachingMode.DATABASE.value,
    "DevOps": TeachingMode.DEVOPS.value,
    "Security & Networking": TeachingMode.SECURITY.value,
    "AI & ML": TeachingMode.AI_ML.value,
    "Testing & QA": TeachingMode.TESTING.value,
    "System Design": TeachingMode.SYSTEM_DESIGN.value,
    "Blockchain": TeachingMode.CODING.value,
    "Core Subjects": TeachingMode.THEORY.value,
    "Emerging Tech": TeachingMode.THEORY.value,
    "Data Analytics & BI": TeachingMode.AI_ML.value,
    "UI/UX & Design": TeachingMode.DESIGN.value,
    "Behavioral": TeachingMode.BEHAVIORAL.value,
}

SECTION_TO_MODE = {
    "AI & ML": TeachingMode.AI_ML.value,
    "DevOps Engineer": TeachingMode.DEVOPS.value,
    "React Engineer": TeachingMode.FRONTEND.value,
    "SAP Engineer": TeachingMode.CODING.value,
    "Numerical Ability": TeachingMode.APTITUDE.value,
    "Logical Reasoning": TeachingMode.LOGICAL.value,
    "Verbal Ability": TeachingMode.VERBAL.value,
}

DSA_TOPICS = {
    "array",
    "backtracking",
    "biconnected component",
    "binary indexed tree",
    "binary search",
    "binary search tree",
    "binary tree",
    "bit manipulation",
    "bitmask",
    "brainteaser",
    "breadth-first search",
    "bucket sort",
    "combinatorics",
    "concurrency",
    "counting",
    "counting sort",
    "data stream",
    "database",
    "depth-first search",
    "design",
    "divide and conquer",
    "doubly-linked list",
    "dynamic programming",
    "enumeration",
    "eulerian circuit",
    "game theory",
    "geometry",
    "graph",
    "greedy",
    "hash function",
    "hash table",
    "heap (priority queue)",
    "interactive",
    "iterator",
    "line sweep",
    "linked list",
    "math",
    "matrix",
    "memoization",
    "merge sort",
    "minimum spanning tree",
    "monotonic queue",
    "monotonic stack",
    "number theory",
    "ordered set",
    "prefix sum",
    "probability and statistics",
    "queue",
    "quickselect",
    "radix sort",
    "randomized",
    "recursion",
    "rejection sampling",
    "reservoir sampling",
    "rolling hash",
    "segment tree",
    "shell",
    "shortest path",
    "simulation",
    "sliding window",
    "sort",
    "sorting",
    "stack",
    "string",
    "string matching",
    "strongly connected component",
    "suffix array",
    "topological sort",
    "tree",
    "trie",
    "two pointers",
    "union find"
}

class ComplexityLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class MentorTask(str, Enum):
    ROADMAP = "roadmap"
    CAREER_ADVICE = "career_advice"
    SKILL_GAP = "skill_gap"
    INTERVIEW_PREP = "interview_prep"
    PROGRESS_CHECK = "progress_check"
    GENERAL = "general"


class TeachingTask(str, Enum):
    EXPLAIN = "explain"
    DEEP_DIVE = "deep_dive"
    EXAMPLE = "example"
    COMPARE = "compare"
    QUIZ = "quiz"
    PRACTICE = "practice"


def _is_greeting_or_ack(message: str) -> bool:
    return is_greeting_or_smalltalk(message)


class IntentClassification(BaseModel):
    mode: TeachingMode


class HybridClassificationResult(BaseModel):
    target_agent: Literal["mentor", "teacher", "stay"]
    mentor_task: Optional[MentorTask] = None
    teaching_intent: Optional[TeachingMode] = None
    teaching_task: Optional[TeachingTask] = None
    extracted_topic: Optional[str] = None
    complexity: ComplexityLevel = ComplexityLevel.MEDIUM
    confidence: float = 0.0

def detect_teaching_mode(
    message: str,
    skill_category: Optional[str] = None,
    current_skill: Optional[str] = None,
    section: Optional[str] = None,
) -> Optional[str]:
    text = message.lower().strip()

    # 1. Debugging always has highest priority
    debugging_patterns = [
        "fix this", "fix my code", "why is this code", "why does this code",
        "not working", "doesn't work", "does not work", "error", "exception",
        "traceback", "stack trace", "debug", "bug", "crash", "runtime error",
        "compile error", "wrong answer", "time limit exceeded", "tle",
        "memory limit exceeded", "mle"
    ]
    if any(p in text for p in debugging_patterns):
        return TeachingMode.DEBUGGING.value

    # 2. Explicit DSA/problem-solving signals
    dsa_signals = [
        "leetcode", "codeforces", "codechef", "dsa", "solve this problem",
        "solve this", "algorithm problem", "coding problem",
        "competitive programming", "optimal approach", "optimal solution", "brute force"
    ]
    if any(p in text for p in dsa_signals):
        return TeachingMode.DSA.value

    # 3. Current skill/category from Blueprint
    if current_skill:
        skill = current_skill.lower().strip()
        if skill in DSA_TOPICS:
            return TeachingMode.DSA.value

    if skill_category:
        category_mode = CATEGORY_TO_MODE.get(skill_category)
        if category_mode:
            if skill_category == "DSA":
                return TeachingMode.DSA.value
            return category_mode
            
    if section:
        section_mode = SECTION_TO_MODE.get(section)
        if section_mode:
            return section_mode

    # 4. Strong implementation signals
    coding_patterns = [
        "write code", "give me code", "show me code", "coding example", "code example",
        "implement", "implementation", "how to implement", "write a program",
        "code for", "create an endpoint", "build this"
    ]
    if any(p in text for p in coding_patterns):
        return TeachingMode.CODING.value

    # 5. Small syntax/API questions
    syntax_patterns = [
        "syntax", "what is the syntax", "how do i use", "how to use",
        "how do i call", "what does this function do", "what does this method do",
        "how to import", "how to instantiate"
    ]
    if any(p in text for p in syntax_patterns):
        return TeachingMode.SYNTAX.value

    # 6. Let the LLM classify
    return None

async def classify_teaching_intent(message: str, request_context: Optional[RequestContext] = None) -> str:
    prompt = f'''
Classify the user's teaching request into exactly ONE mode based on these primary modes:
theory, coding, dsa, backend, frontend, database, system_design, devops, ai_ml, security, testing, aptitude, logical, verbal, behavioral, design, debugging, syntax, smalltalk.

Important classification rules:
1. If the user asks to "teach" a programming or DSA concept, do NOT automatically classify it as theory.
2. If implementation is a major part of what the user wants, prefer coding, dsa, frontend, or backend over theory.
3. If the user gives broken code and asks what is wrong, use debugging.
4. Use theory only when implementation is genuinely not the main purpose.
5. If the user message is purely casual conversation, a greeting, or a personal/wellness check (e.g. "Are you ok?", "How is your day?", "Just checking in") with NO technical or learning question, use smalltalk.

Respond ONLY with a valid JSON object matching the requested schema. DO NOT add markdown formatting or conversational text.

User Message:
{message}
'''
    classification_budget = 5.0
    if request_context is not None:
        classification_budget = min(5.0, max(0.0, request_context.remaining_pre_token() - 12.0))
        if classification_budget <= 0:
            logger.info("[Teaching Router] Skipping LLM classification (insufficient pre-token budget), fallback=theory")
            return TeachingMode.THEORY.value

    try:
        result = await ai_gateway.generate(
            task="teaching_intent",
            prompt=prompt,
            schema=IntentClassification,
            timeout=classification_budget,
            request_context=request_context,
        )
        return result.mode.value if result and hasattr(result, "mode") else TeachingMode.THEORY.value
    except Exception as e:
        logger.warning(f"Failed to classify teaching intent: {e}")
        return TeachingMode.THEORY.value

def _build_hybrid_prompt(
    *,
    current_mode: Optional[str],
    current_topic: Optional[str],
    message: str,
    history: list[dict],
) -> str:
    recent_lines = []
    for turn in (history or [])[-2:]:
        role = str(turn.get("role", "user")).capitalize()
        snippet = str(turn.get("content", "")).replace("\n", " ")[:180]
        recent_lines.append(f"{role}: {snippet}")
    recent_block = "\n".join(recent_lines) if recent_lines else "None"

    return f"""Classify student message for Blueprint (Mentor + CS Teacher). Output valid JSON only.

State: mode={current_mode or "new"}, topic={current_topic or "None"}
Recent:
{recent_block}

Rules:
- target_agent="mentor": career, roadmap, skill gaps, placement readiness, progress, interview prep, resume, comparing job tracks (e.g. SRE vs Backend). Set mentor_task only; teaching fields null.
- target_agent="teacher": explaining/debugging/comparing tech concepts (TCP vs UDP), real-world tech examples, coding practice, quiz/understanding checks, proofs, system design. Set teaching_intent & teaching_task; mentor_task null. Use teaching_intent="smalltalk" ONLY for casual greetings with zero question.
- target_agent="stay": ambiguous follow-up ("explain that further", "harder one", "step 3", "why?").
- extracted_topic: 2-5 word subject ONLY when switching to/introducing a new Teacher topic, else null.
- complexity: "low" (greetings/simple definitions), "medium" (standard explanations/comparisons/ordinary bugs/roadmap), "high" (proofs/concurrency races/deadlocks/segfaults/distributed system architecture).
- confidence: 0.0-1.0.

Message:
{message}"""


async def resolve_turn_hybrid(
    *,
    current_mode: Optional[str],
    current_topic: Optional[str],
    message: str,
    history: list[dict],
    request_context: Optional[RequestContext] = None,
    allow_semantic_llm: bool = True,
) -> ConversationRouteDecision:
    """
    Hybrid single-call router + complexity classifier.
    Uses 0ms deterministic fast path whenever unambiguous; otherwise executes AT MOST
    ONE light classification request inside pre_token_deadline.
    """
    t0 = time.perf_counter()
    base = resolve_route_deterministically(current_mode, current_topic, message)

    if (
        not base.needs_semantic_classification
        or not allow_semantic_llm
        or not settings.AI_ENABLE_HYBRID_ROUTING
    ):
        if request_context is not None:
            request_context.set_trace(
                classifier_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                classifier_source=base.source,
                routing_action=base.action,
                complexity=base.complexity,
            )
        return base

    classification_budget = float(settings.AI_CLASSIFICATION_TIMEOUT_SECONDS)
    if request_context is not None:
        reserve = 10.0
        classification_budget = min(
            classification_budget,
            max(0.0, request_context.remaining_pre_token() - reserve),
        )
        if classification_budget <= 0:
            logger.info("[Hybrid Router] Skipping LLM classification (tight pre-token budget), using deterministic fallback")
            request_context.set_trace(
                classifier_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                classifier_source="budget_fallback",
                routing_action=base.action,
                complexity=base.complexity,
            )
            return base

    prompt = _build_hybrid_prompt(
        current_mode=current_mode,
        current_topic=current_topic,
        message=message,
        history=history,
    )

    try:
        res = await ai_gateway.generate(
            task="hybrid_routing",
            prompt=prompt,
            schema=HybridClassificationResult,
            timeout=classification_budget,
            request_context=request_context,
        )
    except Exception as exc:
        logger.warning("[Hybrid Router] Semantic classification failed, falling back: %s", exc)
        if request_context is not None:
            request_context.set_trace(
                classifier_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                classifier_source="error_fallback",
                routing_action=base.action,
                complexity=base.complexity,
            )
        return base

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    confidence = float(getattr(res, "confidence", 0.0) or 0.0)
    raw_complexity = getattr(getattr(res, "complexity", None), "value", getattr(res, "complexity", None))
    resolved_complexity = raw_complexity if raw_complexity in ("low", "medium", "high") else base.complexity

    if confidence < float(settings.AI_HYBRID_ROUTING_CONFIDENCE_THRESHOLD):
        # Uncalibrated/uncertain classifier confidence -> preserve mode & topic, safe complexity
        decision = ConversationRouteDecision(
            conversation_mode=base.conversation_mode,
            current_topic=current_topic if current_mode else base.current_topic,
            mentor_task=base.mentor_task,
            teaching_intent=base.teaching_intent,
            teaching_task=base.teaching_task,
            complexity=resolved_complexity if resolved_complexity in ("low", "medium") else "medium",
            action="stay" if current_mode else base.action,
            source="confidence_fallback",
            needs_semantic_classification=False,
            confidence=confidence,
        )
    else:
        target = getattr(res, "target_agent", "stay")
        if target == "stay":
            final_mode = current_mode or base.conversation_mode
        else:
            final_mode = target

        if final_mode == "mentor":
            m_task_raw = getattr(getattr(res, "mentor_task", None), "value", getattr(res, "mentor_task", None))
            final_m_task = m_task_raw or base.mentor_task
            action = "switch_to_mentor" if current_mode != "mentor" else "stay"
            decision = ConversationRouteDecision(
                conversation_mode="mentor",
                current_topic=current_topic,  # Correction C: never wipe Teacher topic on Mentor detour
                mentor_task=final_m_task,
                teaching_intent=base.teaching_intent,
                teaching_task="explain",
                complexity=resolved_complexity,
                action=action,
                source="semantic",
                needs_semantic_classification=False,
                confidence=confidence,
            )
        else:
            t_intent_raw = getattr(getattr(res, "teaching_intent", None), "value", getattr(res, "teaching_intent", None))
            t_task_raw = getattr(getattr(res, "teaching_task", None), "value", getattr(res, "teaching_task", None))
            is_smalltalk = (t_intent_raw == TeachingMode.SMALLTALK.value)
            final_t_intent = TeachingMode.THEORY.value if (is_smalltalk or not t_intent_raw) else t_intent_raw
            final_t_task = t_task_raw or base.teaching_task
            extracted = (getattr(res, "extracted_topic", None) or "").strip()
            # Correction C: replace topic only on concrete new topic; retain on follow-ups/smalltalk
            if is_smalltalk or not extracted or extracted.lower() in ("it", "that", "this", "none", "null"):
                final_topic = current_topic or base.current_topic
            else:
                final_topic = extracted[:100]
            if is_smalltalk:
                resolved_complexity = "low"
            action = "switch_to_teacher" if current_mode != "teacher" else "stay"
            decision = ConversationRouteDecision(
                conversation_mode="teacher",
                current_topic=final_topic,
                mentor_task="general",
                teaching_intent=final_t_intent,
                teaching_task=final_t_task,
                complexity=resolved_complexity,
                action=action,
                source="semantic",
                needs_semantic_classification=False,
                confidence=confidence,
                is_smalltalk=is_smalltalk,
            )

    if request_context is not None:
        request_context.set_trace(
            classifier_ms=elapsed_ms,
            classifier_source=decision.source,
            routing_action=decision.action,
            mentor_task=decision.mentor_task if decision.conversation_mode == "mentor" else None,
            teaching_intent=decision.teaching_intent if decision.conversation_mode == "teacher" else None,
            complexity=decision.complexity,
        )
    logger.info(
        "[Hybrid Router] mode=%s action=%s topic=%r complexity=%s source=%s conf=%.2f elapsed_ms=%.1f",
        decision.conversation_mode,
        decision.action,
        decision.current_topic,
        decision.complexity,
        decision.source,
        decision.confidence,
        elapsed_ms,
    )
    return decision


def _gateway_accepts_thinking_level() -> bool:
    try:
        params = inspect.signature(ai_gateway.generate_stream).parameters
        return "thinking_level" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except Exception:
        return False


async def generate_teacher_response_stream(
    context: dict,
    topic: str,
    message: str,
    history: list[dict],
    model_override: str | None = None,
    request_context: RequestContext | None = None,
    route_decision: ConversationRouteDecision | None = None,
):
    """Async generator version of the teacher – yields text chunks."""
    precomputed = route_decision or getattr(request_context, "route_decision", None)
    skill_category = context.get("skill_category")
    current_skill = context.get("current_skill", topic)
    section = context.get("section")

    local_mode = detect_teaching_mode(
        message=message,
        skill_category=skill_category,
        current_skill=current_skill,
        section=section
    )

    print(
        f"[Teaching Router] local_mode={local_mode} "
        f"category={skill_category} skill={current_skill} section={section}"
    )

    if precomputed is not None:
        # Strict non-duplicate path: reuse precomputed decision without calling classifier again!
        is_greeting = precomputed.is_smalltalk
        t_task = getattr(precomputed, "teaching_task", None) or detect_teacher_task(message)
        if is_greeting:
            mode = local_mode or TeachingMode.THEORY.value
        elif local_mode:
            mode = local_mode
        else:
            mode = precomputed.teaching_intent or TeachingMode.THEORY.value
            if mode == TeachingMode.SMALLTALK.value:
                is_greeting = True
                mode = TeachingMode.THEORY.value
        complexity = precomputed.complexity
    else:
        is_greeting = _is_greeting_or_ack(message)
        t_task = detect_teacher_task(message)
        cls_start = time.perf_counter()
        cls_source = "greeting_fast_path"
        if is_greeting:
            mode = local_mode or TeachingMode.THEORY.value
            logger.info("[Teaching Router] mode=%s source=greeting_fast_path", mode)
        elif local_mode:
            cls_source = "local"
            mode = local_mode
            logger.info("[Teaching Router] mode=%s source=local", mode)
        else:
            det_decision = resolve_route_deterministically("teacher", topic, message)
            if not det_decision.needs_semantic_classification and det_decision.conversation_mode == "teacher":
                cls_source = "fast_path"
                mode = det_decision.teaching_intent or TeachingMode.THEORY.value
                logger.info("[Teaching Router] mode=%s source=fast_path", mode)
            else:
                cls_source = "llm"
                logger.info("[Teaching Router] mode=unknown source=local")
                mode = await classify_teaching_intent(message, request_context=request_context)
                logger.info("[Teaching Router] mode=%s source=llm", mode)
                if mode == TeachingMode.SMALLTALK.value:
                    is_greeting = True
                    mode = TeachingMode.THEORY.value
                elif not mode:
                    mode = TeachingMode.THEORY.value
        complexity = estimate_deterministic_complexity(message, mode="teacher", is_smalltalk=is_greeting)
        if request_context is not None:
            request_context.set_trace(
                classifier_ms=round((time.perf_counter() - cls_start) * 1000.0, 2),
                classifier_source=cls_source,
                teaching_intent=mode,
                complexity=complexity,
            )

    effective_thinking = "minimal" if (complexity or "").strip().lower() == "low" else complexity
    if request_context is not None:
        request_context.set_trace(teaching_intent=mode, complexity=complexity, thinking_level=effective_thinking)

    prompt_sig = inspect.signature(get_teacher_prompt).parameters
    tp_kwargs: dict = {
        "context": context,
        "teach_topic": topic,
        "teaching_mode": mode,
    }
    if "teaching_task" in prompt_sig and t_task != "explain":
        tp_kwargs["teaching_task"] = t_task
    if "complexity" in prompt_sig:
        tp_kwargs["complexity"] = complexity
    prompt = get_teacher_prompt(**tp_kwargs)

    for turn in history[-6:]:
        role = turn["role"].capitalize()
        prompt += f"\n{role}: {turn['content']}"

    if is_greeting:
        prompt += (
            f"\n\nUser:\n{message}\n\n"
            "Note: The student sent casual conversation/greeting, NOT a technical question and NOT a request to explain or repeat any topic. "
            "Reply warmly in 1-2 short sentences only, do NOT teach any technical concept yet, and ask what they would like to learn or clarify next."
        )
    elif (complexity or "").strip().lower() == "low" and not context.get("hub_item"):
        prompt += f"\n\nUser:\n{message}\n\nProvide a clear, direct, and concise explanation."
    else:
        prompt += f"\n\nUser:\n{message}\n\nPlease provide a complete and detailed answer."

    stream_kwargs = {
        "task": "teacher_response",
        "prompt": prompt,
        "model_override": model_override,
        "request_context": request_context,
    }
    if _gateway_accepts_thinking_level():
        stream_kwargs["thinking_level"] = effective_thinking

    async for chunk in ai_gateway.generate_stream(**stream_kwargs):
        yield chunk


async def generate_mentor_response_stream(
    context: dict,
    message: str,
    history: list[dict],
    model_override: str | None = None,
    request_context: RequestContext | None = None,
    route_decision: ConversationRouteDecision | None = None,
):
    """Async generator version of the mentor – yields text chunks."""
    precomputed = route_decision or getattr(request_context, "route_decision", None)
    complexity = (
        precomputed.complexity
        if precomputed is not None
        else estimate_deterministic_complexity(message, mode="mentor", is_smalltalk=_is_greeting_or_ack(message))
    )
    effective_thinking = "minimal" if (complexity or "").strip().lower() == "low" else complexity
    if request_context is not None:
        request_context.set_trace(complexity=complexity, thinking_level=effective_thinking)

    prompt = get_mentor_prompt(context)
    for turn in history[-6:]:
        role = turn["role"].capitalize()
        prompt += f"\n{role}: {turn['content']}"

    prompt += f"\n\nUser:\n{message}\n\nPlease provide a complete and detailed answer."

    stream_kwargs = {
        "task": "mentor_response",
        "prompt": prompt,
        "model_override": model_override,
        "request_context": request_context,
    }
    if _gateway_accepts_thinking_level():
        stream_kwargs["thinking_level"] = effective_thinking

    async for chunk in ai_gateway.generate_stream(**stream_kwargs):
        yield chunk


def get_deterministic_greeting_reply(
    message: str,
    *,
    student_name: Optional[str] = None,
    mode: Optional[str] = None,
    active_topic: Optional[str] = None,
) -> Optional[str]:
    """
    Deterministic zero-LLM reply for standalone greetings, wellness checks,
    and simple acknowledgements. Returns None if contextual generation is needed.
    """
    if not is_greeting_or_smalltalk(message):
        return None

    normalized = " ".join((message or "").lower().strip().rstrip("!.?, ").split())
    stripped_punct = " ".join(
        part.strip("!.?,;:") for part in normalized.split() if part.strip("!.?,;:")
    )
    first_name = (student_name or "").strip().split()[0] if (student_name or "").strip() else ""
    name_suffix = f" {first_name}" if first_name else ""
    topic_hint = (
        f" We can continue with **{active_topic}** or explore something new."
        if mode == "teacher" and active_topic and active_topic.lower() != "general"
        else ""
    )

    # Check specific categories cleanly
    if any(stripped_punct == p or stripped_punct.endswith(f" {p}") for p in (
        "bye", "goodbye", "see you", "cya", "take care"
    )):
        return f"Goodbye{name_suffix}! Best of luck with your preparation—come back anytime."

    if any(stripped_punct == p or stripped_punct.startswith(f"{p} ") for p in (
        "thanks", "thank you", "thx", "ty"
    )):
        return "You're welcome! Happy to help whenever you have another question."

    if any(stripped_punct == p or stripped_punct.startswith(f"{p} ") for p in (
        "ok", "okay", "k", "kk", "got it", "understood", "makes sense",
        "cool", "nice", "great", "awesome", "alright", "fine",
        "i am fine", "i'm fine", "im fine", "i am good", "i'm good", "im good",
        "doing good", "doing well", "doing great", "all good",
    )):
        return f"Great! Let me know what you'd like to explore or ask next.{topic_hint}"

    if any(p in stripped_punct for p in (
        "how are you", "how are u", "how r u", "hows it going", "how is it going",
        "how are things", "hows everything", "how is everything", "how have you been",
        "are you ok", "are you okay", "are u ok", "are u okay", "u ok", "you ok", "you okay",
        "are you alright", "are u alright", "are you good", "are you well", "are you fine",
        "are you there", "you there", "are you awake", "can you hear me",
        "whats up", "what's up", "wassup", "how do you do",
    )):
        return f"I'm doing great, thanks for asking{name_suffix}! What would you like to work on next?{topic_hint}"

    for tod in ("good morning", "good afternoon", "good evening", "good night"):
        if tod in stripped_punct:
            return f"{tod.capitalize()}{name_suffix}! What would you like to work on today?{topic_hint}"

    # Standard greeting ("hi", "hello", "hey", "yo", etc.)
    return f"Hey{name_suffix}! What would you like to work on today?{topic_hint}"


async def generate_greeting_response_stream(
    *,
    message: str,
    history: list[dict],
    student_name: Optional[str] = None,
    mode: Optional[str] = None,
    active_topic: Optional[str] = None,
    model_override: str | None = None,
    request_context: RequestContext | None = None,
):
    """
    Lightweight fast-path responder for greetings/smalltalk.
    Zero context DB builds; uses deterministic reply for clear greetings/acks
    and light-model 200-token generation only when nuanced generation is needed.
    """
    deterministic = get_deterministic_greeting_reply(
        message,
        student_name=student_name,
        mode=mode,
        active_topic=active_topic,
    )
    if deterministic is not None:
        if request_context is not None:
            e2e_ms = request_context.mark_first_token()
            request_context.set_trace(
                selected_model="deterministic",
                classifier_source="greeting_deterministic",
                complexity="low",
                thinking_level="low",
                applied_thinking_config=None,
                fallback_wait_ms=0.0,
                model_ttft_ms=0.0,
                server_e2e_ttft_ms=e2e_ms,
                end_to_end_ttft_ms=e2e_ms,
                stream_tail_ms=0.0,
                provider_max_chunk_gap_ms=0.0,
                output_chunks=1,
                output_chars=len(deterministic),
            )
        yield deterministic
        return

    topic_line = f"Active topic: {active_topic}." if (mode == "teacher" and active_topic) else ""
    recent = "\n".join(f"{t['role'].capitalize()}: {t['content'][:160]}" for t in history[-4:])
    prompt = (
        f"You are Blueprint AI in {mode or 'mentor'} mode. {topic_line}\n"
        f"Recent chat:\n{recent or 'None'}\n\n"
        f"Student says: {message}\n\n"
        "Respond warmly in 1-2 short sentences without launching into a lecture or repeating prior lessons."
    )
    if request_context is not None:
        request_context.set_trace(complexity="low", thinking_level="low")

    stream_kwargs = {
        "task": "greeting_response",
        "prompt": prompt,
        "model_override": model_override,
        "request_context": request_context,
    }
    if _gateway_accepts_thinking_level():
        stream_kwargs["thinking_level"] = "low"

    async for chunk in ai_gateway.generate_stream(**stream_kwargs):
        yield chunk
