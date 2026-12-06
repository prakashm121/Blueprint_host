from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Dict, Optional


@dataclass
class ConversationRouteDecision:
    conversation_mode: str          # "mentor" | "teacher"
    current_topic: Optional[str]    # active learning subject (retained across Mentor detours)
    mentor_task: str                # roadmap | career_advice | skill_gap | interview_prep | progress_check | general
    teaching_intent: str            # TeachingMode value (or "smalltalk")
    teaching_task: str              # explain | deep_dive | example | compare | quiz | practice
    complexity: str                 # "low" | "medium" | "high"
    action: str                     # "stay" | "switch_to_mentor" | "switch_to_teacher"
    source: str                     # "fast_path" | "semantic" | "fallback"
    needs_semantic_classification: bool = False
    confidence: float = 1.0
    is_smalltalk: bool = False


_GREETING_OR_ACK_PHRASES = {
    "hi", "hii", "hiii", "hello", "helo", "hey", "heyy", "yo", "sup",
    "how are you", "how are you doing", "how are u", "how r u",
    "hows it going", "how is it going", "how are things", "hows everything", "how is everything",
    "how have you been", "whats up", "what's up", "wassup", "how do you do",
    "are you ok", "are you okay", "are u ok", "are u okay", "u ok", "you ok", "you okay",
    "are you alright", "are u alright", "are you good", "are you well", "are you fine",
    "are you there", "you there", "are you awake", "can you hear me",
    "i am fine", "i'm fine", "im fine", "i am good", "i'm good", "im good",
    "doing good", "doing well", "doing great", "all good",
    "good morning", "good afternoon", "good evening", "good night",
    "bye", "goodbye", "see you", "cya", "take care",
    "ok", "okay", "k", "kk", "got it", "understood", "makes sense", "ok makes sense", "okay makes sense",
    "thanks", "thank you", "thank you so much", "thanks a lot", "thx", "ty",
    "cool", "nice", "great", "awesome", "alright", "fine",
}

_SMALLTALK_PATTERNS = [
    re.compile(r"^(?:are\s+(?:you|u)|(?:you|u))\s+(?:ok|okay|alright|good|fine|well|there|awake|alive|working|busy)$"),
    re.compile(r"^(?:are\s+(?:you|u))\s+doing\s+(?:ok|okay|alright|good|fine|well|great)$"),
    re.compile(r"^how\s+(?:are\s+(?:you|u)|r\s+u|have\s+(?:you|u)\s+been|is\s+it\s+going|are\s+things|is\s+everything)(?:\s+(?:doing|going))?(?:\s+(?:today|now))?$"),
    re.compile(r"^(?:i(?:'?m|\s+am)|doing)\s+(?:ok|okay|good|fine|great|well|alright)(?:\s+(?:thanks|thank\s+you))?$"),
    re.compile(r"^(?:hi+|hello+|hey+|yo+)\s+(?:bro|dude|man|mate|buddy|friend|there|ai|teacher|mentor)$"),
]

_LEADING_FILLER_RE = re.compile(
    r"^(?:hi+|hello+|hey+|yo+|ok|okay|thanks|thank\s+you)(?:\s+(?:bro|dude|man|mate|buddy|friend|there))?\s+"
)

_MENTOR_CAREER_KEYWORDS = (
    "my placement", "placement prep", "placement preparation", "placement readiness", "placement status",
    "career", "career opportunit", "job track", "job tracks", "job role", "job roles",
    "software engineering roles", "roadmap", "job-ready", "job ready", "shortlist",
    "resume", "internship", "internships", "interview prep", "interview preparation",
    "technical screening", "campus hiring", "weak area", "weak areas",
    "skill gap", "skill gaps", "my profile", "my progress", "my preparation",
    "my skills", "my readiness", "how ready am i", "how am i doing",
    "am i on track", "blind spots", "prioritize", "study plan", "sde-1",
    "fresher hiring", "mock assessment", "target role",
)

# Always indicate high-complexity reasoning/debugging regardless of phrasing
_UNCONDITIONAL_HIGH_COMPLEXITY_MARKERS = (
    "prove", "proof", "optimal", "linearizab", "segmentation fault", "segfault",
    "race condition", "weak memory ordering", "double-checked locking",
    "zero-downtime", "amortized", "exchange argument",
)

# Systems/concurrency topics that are HIGH complexity when asking how/why/mechanisms/design/bugs,
# NOT when merely asking a brief "What is X?" definition.
_CONTEXTUAL_HIGH_COMPLEXITY_MARKERS = (
    "deadlock", "multithreaded", "distributed", "multi-region", "sharded", "sharding", "partition",
)

# Combined marker tuple preserved for backwards compatibility
_HIGH_COMPLEXITY_MARKERS = _UNCONDITIONAL_HIGH_COMPLEXITY_MARKERS + _CONTEXTUAL_HIGH_COMPLEXITY_MARKERS

_NON_SIMPLE_DEF_MARKERS = (
    "segfault", "segmentation", "crash", "error", "bug", "race",
    "concurrent", "prove", "optimal", "design", "causing",
    " vs ", "differ", "difference", "compare", "career", "placement", "roadmap",
    "interview", "profile", "inconsistent", "produce",
)

_AMBIGUOUS_HEDGING_OR_MODIFIERS = (
    "deeper", "further", "seem similar", "on the surface", "which one should i",
    "what should i learn", "worth learning", "better for my career",
)

_FOLLOWUP_DEICTIC_RE = re.compile(
    r"\b(?:that|those|it|this|further|simpler|simplify|step\s*\d+|second case|harder one|another|that part|that approach|that timeline)\b"
)


def is_greeting_or_smalltalk(message: str) -> bool:
    normalized = " ".join((message or "").lower().strip().rstrip("!.?, ").split())
    if not normalized:
        return False
    if normalized in _GREETING_OR_ACK_PHRASES or any(p.match(normalized) for p in _SMALLTALK_PATTERNS):
        return True
    stripped_punct = " ".join(
        part.strip("!.?,;:") for part in normalized.split() if part.strip("!.?,;:")
    )
    if stripped_punct in _GREETING_OR_ACK_PHRASES or any(p.match(stripped_punct) for p in _SMALLTALK_PATTERNS):
        return True
    remainder = _LEADING_FILLER_RE.sub("", stripped_punct, count=1).strip()
    if remainder != stripped_punct and (
        remainder in _GREETING_OR_ACK_PHRASES or any(p.match(remainder) for p in _SMALLTALK_PATTERNS)
    ):
        return True
    return False


def detect_teacher_task(msg: str) -> str:
    msg = msg.lower().strip()
    if any(x in msg for x in ["deep dive", "deep dive into", "in detail", "deeply", "full internal detail"]):
        return "deep_dive"
    if any(x in msg for x in ["give an example", "give examples", "real-world example", "example", "examples", "illustrate", "demonstrate"]):
        return "example"
    if any(x in msg for x in ["compare", "difference between", "difference", " vs ", "versus", "contrast", "differ"]):
        return "compare"
    if any(x in msg for x in ["quiz me", "test me", "ask me", "test my understanding", "check whether i"]):
        return "quiz"
    if any(x in msg for x in ["practice", "practice questions", "give me problems", "give me questions", "coding challenges", "exercises"]):
        return "practice"
    return "explain"


def detect_mentor_task(msg: str) -> str:
    msg = msg.lower()
    if any(x in msg for x in ["what should i learn", "roadmap", "study plan", "prioritize", "which order", "milestone", "triage plan", "how many hours"]):
        return "roadmap"
    if any(x in msg for x in ["career", "my placement", "placement prep", "placement preparation", "which software engineering roles", "target role", "sde-1", "shortlist", "resume", "internship", "backend track", "open-source"]):
        return "career_advice"
    if any(x in msg for x in ["weak", "skill gap", "missing", "blind spot", "falling behind"]):
        return "skill_gap"
    if any(x in msg for x in ["interview", "screening", "timed rounds", "mock assessment"]):
        return "interview_prep"
    if any(x in msg for x in ["how am i doing", "progress", "my preparation", "placement preparation", "placement readiness", "placement status", "how ready am i", "on track", "reasonable pace", "how strong is my profile"]):
        return "progress_check"
    return "general"


def get_mentor_score(msg: str) -> int:
    score = 0
    msg = msg.lower()
    if "what should i learn" in msg:
        score += 3
    if "next" in msg:
        score += 2
    if "career" in msg:
        score += 3
    if "roadmap" in msg:
        score += 3
    if "prepare for" in msg:
        score += 2
    if "placement" in msg:
        score += 2
    if any(phrase in msg for phrase in [
        "my placement",
        "placement prep",
        "placement preparation",
        "placement readiness",
        "placement status",
        "how am i doing",
        "how ready am i",
        "my progress",
        "good progress",
        "progress this week",
        "my preparation",
        "my weak area",
        "weak areas",
        "weakest at",
        "skill gap",
        "skill gaps",
        "my profile",
        "am i on track",
        "reasonable pace",
        "spending enough time",
        "spending too much time",
        "hours a day",
        "job-ready",
        "job ready",
        "what should i focus",
        "study plan",
        "am i ready",
        "interview prep",
        "interview preparation",
        "technical screening",
        "campus hiring",
        "blind spots",
        "falling behind",
        "shortlist rate",
    ]):
        score += 3
    if re.search(r"\bhow (?:is|are|'s) my\b.*\b(?:progress|preparation|prep|readiness|skills?|performance|streak|placement|profile)\b", msg):
        score += 3
    return score


def _is_pure_short_definition(msg_lower: str) -> bool:
    words = msg_lower.split()
    return (
        bool(re.match(r"^(?:what is|what's|what does .+ mean|define)\s+", msg_lower))
        and len(words) <= 8
        and not any(m in msg_lower for m in _NON_SIMPLE_DEF_MARKERS)
    )


def estimate_deterministic_complexity(
    message: str,
    *,
    mode: str,
    is_smalltalk: bool = False,
    teaching_task: Optional[str] = None,
) -> str:
    """Context-sensitive heuristic: avoids blindly tagging simple definitions or short explains as high."""
    if is_smalltalk:
        return "low"
    msg_lower = " ".join((message or "").lower().strip().split())
    words = msg_lower.split()

    # Pure short definitions ("What is a pointer?", "What is a deadlock?") -> low
    if _is_pure_short_definition(msg_lower):
        return "low"
    if re.match(r"^(?:switch to|act as a|be my)\s+(?:mentor|teacher)\b", msg_lower):
        return "low"

    # Unconditional theoretical proofs / low-level bug / concurrency race markers -> high
    if any(m in msg_lower for m in _UNCONDITIONAL_HIGH_COMPLEXITY_MARKERS):
        return "high"

    # Contextual systems/concurrency markers ("deadlock", "distributed", "multithreaded")
    # are high when asking how/why/mechanisms/design/bugs, not simple definitions.
    if any(m in msg_lower for m in _CONTEXTUAL_HIGH_COMPLEXITY_MARKERS):
        if any(
            k in msg_lower
            for k in (
                "how ", "why ", "occur", "cause", "causing", "inconsistent",
                "prevent", "avoid", "detect", "recover", "design", "architect",
                "explain ", "compare ", "debug", "fix", "issue",
            )
        ) or len(words) >= 6:
            return "high"

    if mode == "mentor" and len(words) <= 9 and any(k in msg_lower for k in ("weakest", "on track", "progress", "since my last")):
        return "low"

    # Short, focused conceptual explain without task amplification ("Explain virtual memory") -> low
    effective_t_task = teaching_task or detect_teacher_task(msg_lower)
    if (
        mode == "teacher"
        and effective_t_task == "explain"
        and len(words) <= 5
        and re.match(r"^(?:please\s+)?(?:explain|teach me|teach|walk me through)\b", msg_lower)
        and not any(m in msg_lower for m in ("deeper", "further", "detail", "and how", "and why"))
    ):
        return "low"

    return "medium"


def _has_strong_mentor_context(msg_lower: str) -> bool:
    score = get_mentor_score(msg_lower)
    if score >= 3:
        return True
    if score >= 2 and detect_mentor_task(msg_lower) != "general":
        return True
    return any(kw in msg_lower for kw in _MENTOR_CAREER_KEYWORDS)


def _extract_teacher_topic(pattern_match: re.Match[str]) -> str:
    topic = pattern_match.group(1).strip()
    topic = re.sub(r"^(?:about|on|of|for|into)\s*:?\s*", "", topic).strip()
    topic = re.sub(r"^:\s*", "", topic).strip()
    topic = re.sub(r"\s+and\s+how\s+(?:it|they)\s+(?:work|works|occur|occurs|happen|happens)\b.*$", "", topic).strip()
    topic = re.sub(r"\b(?:please|properly|in detail|from scratch)\b$", "", topic).strip()
    return topic.rstrip(".,: ")[:100]


def infer_teaching_mode(message: str, current_topic: Optional[str] = None) -> str:
    """
    Infer the domain-appropriate TeachingMode from the user's phrasing & topic
    so deterministic Teacher routes adapt code/depth to what the student asked.
    """
    msg_lower = " ".join((message or "").lower().strip().split())
    combined = f"{msg_lower} {(current_topic or '').lower()}".strip()

    if any(k in combined for k in (
        "fix this", "fix my code", "not working", "doesn't work", "traceback", "stack trace", "debug", "segfault", "segmentation fault", "race condition",
    )):
        return "debugging"
    if any(k in combined for k in ("coding example", "code example", "write code", "give me code", "show me code", "implement ", "implementation")):
        return "coding"
    if any(k in combined for k in (
        "stateless", "stateful", "rest api", "graphql", "fastapi", "express", "spring boot",
        "jwt", "oauth", "session", "middleware", "endpoint", "webhook", "idempot",
        "rate limit", "websocket", "microservice", "backend", "server-side",
    )):
        return "backend"
    if any(k in combined for k in (
        "sql", "database", "postgres", "mysql", "mongodb", "index", "indexing",
        "transaction", "acid", "b-tree", "normalization", "mvcc", "query optimization",
    )):
        return "database"
    if any(k in combined for k in (
        "system design", "load balanc", "caching", "redis", "kafka", "message queue",
        "sharding", "partition", "replication", "consistent hashing", "cdn",
        "cap theorem", "circuit breaker", "distributed", "high availability",
    )):
        return "system_design"
    if any(k in combined for k in (
        "dsa", "leetcode", "recursion", "dynamic programming", "binary search", "linked list",
        "kruskal", "dijkstra", "spanning tree", "graph", "binary tree", "trie",
        "heap", "sorting", "merge sort", "quicksort", "sliding window", "backtracking",
        "greedy", "topological sort", "bfs", "dfs",
    )):
        return "dsa"
    if any(k in combined for k in ("xss", "csrf", "sql injection", "tls", "https", "encryption", "bcrypt")):
        return "security"
    if any(k in combined for k in ("docker", "kubernetes", "nginx", "reverse proxy", "ci/cd", "container")):
        return "devops"
    if any(k in combined for k in ("react", "useeffect", "virtual dom", "hydration", "css", "frontend")):
        return "frontend"
    if any(k in combined for k in ("unit test", "integration test", "pytest", "mocking")):
        return "testing"
    return "theory"


def resolve_route_deterministically(
    current_mode: Optional[str],
    current_topic: Optional[str],
    message: str,
) -> ConversationRouteDecision:
    """
    Conservative hybrid first-pass resolver.
    Rules:
    1. Strong Mentor intent takes precedence over generic Teacher keywords.
    2. Explicit Teacher tasks with concrete subjects bypass semantic LLM cleanly.
    3. Ambiguous messages stay on current mode & topic and invoke semantic classification.
    4. Confident Teacher switch updates current_topic only when a new non-deictic topic is extracted.
    """
    msg_lower = " ".join((message or "").lower().strip().split())
    words = msg_lower.split()
    t_task = detect_teacher_task(msg_lower)
    m_task = detect_mentor_task(msg_lower)

    # 1. Greetings / Smalltalk (0ms fast path -> low, preserves existing session & topic)
    if is_greeting_or_smalltalk(message):
        mode = current_mode or "mentor"
        action = "stay" if current_mode else "switch_to_mentor"
        return ConversationRouteDecision(
            conversation_mode=mode,
            current_topic=current_topic,
            mentor_task="general",
            teaching_intent="smalltalk",
            teaching_task="explain",
            complexity="low",
            action=action,
            source="fast_path",
            needs_semantic_classification=False,
            is_smalltalk=True,
        )

    # 2. Explicit Agent Switches (0ms fast path -> preserves current_topic across detours!)
    if any(x in msg_lower for x in ["switch to mentor", "act as a mentor", "be my mentor"]):
        return ConversationRouteDecision(
            conversation_mode="mentor",
            current_topic=current_topic,
            mentor_task=m_task,
            teaching_intent="theory",
            teaching_task="explain",
            complexity="low",
            action="switch_to_mentor",
            source="fast_path",
            needs_semantic_classification=False,
        )
    if any(x in msg_lower for x in ["switch to teacher", "act as a teacher", "be my teacher"]):
        return ConversationRouteDecision(
            conversation_mode="teacher",
            current_topic=current_topic,
            mentor_task="general",
            teaching_intent="theory",
            teaching_task="explain",
            complexity="low",
            action="switch_to_teacher",
            source="fast_path",
            needs_semantic_classification=False,
        )

    # 3. Simple confident definitions ("What is a pointer?", "What is a deadlock?") -> low, 0ms
    simple_def = re.match(r"^(?:what is|what's|what does .+ mean|define)\s+(.+)$", msg_lower)
    if simple_def and _is_pure_short_definition(msg_lower):
        topic = simple_def.group(1).strip().rstrip("?.!")[:100]
        return ConversationRouteDecision(
            conversation_mode="teacher",
            current_topic=topic,
            mentor_task="general",
            teaching_intent=infer_teaching_mode(msg_lower, topic),
            teaching_task="explain",
            complexity="low",
            action="switch_to_teacher" if current_mode != "teacher" else "stay",
            source="fast_path",
            needs_semantic_classification=False,
        )

    # 4. Career / Mentor priority before generic "vs" or Teacher triggers (Rule 1)
    strong_mentor = _has_strong_mentor_context(msg_lower)
    explicit_teach_prefix = bool(
        re.search(r"\b(?:teach me|teach\s+(?:about|on)|explain to me|quiz me|test me)\b", msg_lower)
    )
    if strong_mentor and not explicit_teach_prefix:
        is_obvious_task = m_task != "general"
        # Let semantic classifier refine complexity on multi-part prioritization or ambiguous Mentor cases
        needs_sem = (
            (not is_obvious_task)
            or any(m in msg_lower for m in _HIGH_COMPLEXITY_MARKERS)
            or ("prioritize" in msg_lower)
        )
        return ConversationRouteDecision(
            conversation_mode="mentor",
            current_topic=current_topic,  # retain previous Teacher topic across Mentor detours!
            mentor_task=m_task,
            teaching_intent="theory",
            teaching_task="explain",
            complexity=estimate_deterministic_complexity(message, mode="mentor"),
            action="switch_to_mentor" if current_mode != "mentor" else "stay",
            source="fast_path" if not needs_sem else "fallback",
            needs_semantic_classification=needs_sem,
        )

    has_ambiguous_hedge = any(h in msg_lower for h in _AMBIGUOUS_HEDGING_OR_MODIFIERS)

    # 5a. Clear explicit Teacher commands with concrete topics (zero semantic LLM calls)
    explicit_teacher_command_specs: tuple[tuple[str, str], ...] = (
        (r"^(?:please\s+)?(?:compare|contrast|what(?:'s| is)\s+the\s+difference\s+between)\s+(.+)$", "compare"),
        (
            r"^(?:please\s+)?(?:give(?:\s+me)?|show(?:\s+me)?)\s+(?:a|an|some)?\s*(?:coding\s+|code\s+|real[- ]world\s+|practical\s+)?examples?\s+(?:of|for|on|about)\s+(.+)$",
            "example",
        ),
        (r"^(?:please\s+)?(?:quiz|test)\s+me\s+(?:on|about)\s+(.+)$", "quiz"),
        (
            r"^(?:please\s+)?(?:give(?:\s+me)?\s+)?practice\s+(?:questions|problems|exercises)\s+(?:on|for|about)\s+(.+)$",
            "practice",
        ),
        (r"^(?:please\s+)?deep\s+dive\s+(?:into|on)\s+(.+)$", "deep_dive"),
    )
    if not has_ambiguous_hedge:
        for pattern, forced_task in explicit_teacher_command_specs:
            match = re.match(pattern, msg_lower)
            if match:
                extracted = _extract_teacher_topic(match)
                is_deictic = (
                    not extracted
                    or extracted in ("it", "that", "this", "that topic", "this topic")
                    or bool(len(extracted.split()) <= 2 and _FOLLOWUP_DEICTIC_RE.search(extracted))
                )
                # Ambiguous deictic phrase ("Quiz me on this topic") stays semantic; concrete topic runs 0ms fast path
                if is_deictic:
                    break
                resolved_intent = infer_teaching_mode(msg_lower, extracted)
                return ConversationRouteDecision(
                    conversation_mode="teacher",
                    current_topic=extracted,
                    mentor_task="general",
                    teaching_intent=resolved_intent,
                    teaching_task=forced_task,
                    complexity=estimate_deterministic_complexity(
                        message, mode="teacher", teaching_task=forced_task
                    ),
                    action="switch_to_teacher" if current_mode != "teacher" else "stay",
                    source="fast_path",
                    needs_semantic_classification=False,
                )

    # 5b. Explicit Teacher Topic Patterns ("Explain virtual memory", "Explain deadlocks and how they occur", ...)
    teacher_patterns = [
        r"\bteach me(?:\s+(?:about|on))?\s*:?\s*(.+)",
        r"\bteach\s+(?:me\s+)?(?:(?:about|on)\s*:?\s*)?(.+)",
        r"\bexplain(?: to me)?(?:\s+(?:about|on))?\s*:?\s*(.+)",
        r"\bhelp me understand\s*:?\s*(.+)",
        r"\bwalk me through\s*:?\s*(.+)",
        r"\blearn about\s*:?\s*(.+)",
        r"\bwhat is\s+(.+)",
        r"\bhow does\s+(.+?)\s+work\b",
        r"\bhow do\s+(.+?)\s+work\b",
    ]
    for idx_pat, pattern in enumerate(teacher_patterns):
        match = re.search(pattern, msg_lower)
        if match:
            extracted = _extract_teacher_topic(match)
            is_deictic = (
                not extracted
                or extracted in ("it", "that", "this", "that topic", "this topic")
                or bool(len(extracted.split()) <= 2 and _FOLLOWUP_DEICTIC_RE.search(extracted))
            )
            # Rule 4: Update active_topic only when a concrete non-deictic topic is extracted
            topic = current_topic if is_deictic else extracted

            # Explicit teach/explain/walk-through/learn command without ambiguity/bugs -> deterministic 0ms fast path!
            # Generic "what is ..." with bug/crash markers (e.g. "What is causing a segmentation fault...") remains semantic.
            is_command_prefix = idx_pat <= 5
            has_debug_signal = any(m in msg_lower for m in ("segfault", "segmentation", "crash", "bug", "error", "causing", "inconsistent"))
            if is_command_prefix and not is_deictic and not has_ambiguous_hedge and not has_debug_signal:
                needs_sem = False
            elif len(words) <= 6 and not any(m in msg_lower for m in _HIGH_COMPLEXITY_MARKERS) and not has_debug_signal and not has_ambiguous_hedge:
                needs_sem = False
            else:
                needs_sem = True

            resolved_intent = infer_teaching_mode(msg_lower, topic or current_topic)
            return ConversationRouteDecision(
                conversation_mode="teacher",
                current_topic=topic or current_topic,
                mentor_task="general",
                teaching_intent=resolved_intent,
                teaching_task=t_task,
                complexity=estimate_deterministic_complexity(
                    message, mode="teacher", teaching_task=t_task
                ),
                action="switch_to_teacher" if current_mode != "teacher" else "stay",
                source="fast_path" if not needs_sem else "fallback",
                needs_semantic_classification=needs_sem,
            )

    # 6. Ambiguous/deictic Teacher tasks ("Check whether I have understood this topic correctly", "Give me a harder one")
    explicit_teacher_phrases = (
        "deep dive", "in detail", "give an example", "give me two", "example", "examples",
        "compare", "difference between", " vs ", "versus", "contrast",
        "quiz me", "test me", "test my understanding", "check whether i",
        "practice questions", "practice problems", "coding challenges", "practice",
    )
    if t_task != "explain" and any(phrase in msg_lower for phrase in explicit_teacher_phrases):
        # Preserve current mode & topic on fallback when phrasing is ambiguous (Rule 3)
        fallback_mode = current_mode or "teacher"
        return ConversationRouteDecision(
            conversation_mode=fallback_mode,
            current_topic=current_topic,
            mentor_task=m_task if fallback_mode == "mentor" else "general",
            teaching_intent=infer_teaching_mode(msg_lower, current_topic) if fallback_mode == "teacher" else "theory",
            teaching_task=t_task if fallback_mode == "teacher" else "explain",
            complexity=estimate_deterministic_complexity(
                message, mode=fallback_mode, teaching_task=t_task if fallback_mode == "teacher" else None
            ),
            action="stay" if current_mode else "switch_to_teacher",
            source="fallback",
            needs_semantic_classification=True,
        )

    # 7. Ambiguous follow-up (or bare 1-2 word command like "explain") in an existing conversation -> stay!
    if current_mode in ("teacher", "mentor") and (
        _FOLLOWUP_DEICTIC_RE.search(msg_lower)
        or msg_lower in ("explain", "clarify", "elaborate", "continue", "more", "why")
    ):
        return ConversationRouteDecision(
            conversation_mode=current_mode,
            current_topic=current_topic,
            mentor_task=m_task if current_mode == "mentor" else "general",
            teaching_intent="theory",
            teaching_task=t_task if current_mode == "teacher" else "explain",
            complexity=estimate_deterministic_complexity(message, mode=current_mode),
            action="stay",
            source="fast_path",
            needs_semantic_classification=False,
        )

    # 8. Natural-language / ambiguous requests (needs semantic classification!)
    if current_mode in ("teacher", "mentor"):
        return ConversationRouteDecision(
            conversation_mode=current_mode,
            current_topic=current_topic,
            mentor_task=m_task if current_mode == "mentor" else "general",
            teaching_intent="theory",
            teaching_task=t_task if current_mode == "teacher" else "explain",
            complexity=estimate_deterministic_complexity(message, mode=current_mode),
            action="stay",
            source="fallback",
            needs_semantic_classification=True,
        )

    # Brand new conversation: default fallback mode to mentor until semantic classifier confirms
    return ConversationRouteDecision(
        conversation_mode="mentor",
        current_topic=None,
        mentor_task=m_task,
        teaching_intent="theory",
        teaching_task=t_task,
        complexity=estimate_deterministic_complexity(message, mode="mentor"),
        action="switch_to_mentor",
        source="fallback",
        needs_semantic_classification=True,
    )


def resolve_conversation_state(
    current_mode: str | None,
    current_topic: str | None,
    message: str,
) -> Dict[str, str | None]:
    """Backwards-compatible deterministic wrapper preserving topic across Mentor detours."""
    d = resolve_route_deterministically(current_mode, current_topic, message)
    task = d.mentor_task if d.conversation_mode == "mentor" else d.teaching_task
    return {
        "action": d.action,
        "mode": d.conversation_mode,
        "topic": d.current_topic,
        "task": task,
    }
