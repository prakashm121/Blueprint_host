"""
Evaluation harness for Blueprint Mentor-Teacher Routing & Adaptive Thinking.

Runs offline baseline (deterministic regex + hardcoded complexity="low") OR
live/hybrid pipeline evaluations against tests/evals/mentor_teacher_eval_dataset.json.

Usage:
    python backend/tests/evals/eval_routing_thinking.py --mode baseline
    python backend/tests/evals/eval_routing_thinking.py --mode hybrid --live-gemini
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.request_context import RequestContext
from app.services.mentor.classifier import (
    detect_mentor_task,
    detect_teacher_task,
    resolve_conversation_state,
)
from app.services.mentor.service import _is_greeting_or_ack

DATASET_PATH = Path(__file__).resolve().parent / "mentor_teacher_eval_dataset.json"


def _percentile(vals: list[float], pct: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    idx = (len(s) - 1) * (pct / 100.0)
    lo, hi = int(math.floor(idx)), int(math.ceil(idx))
    if lo == hi:
        return round(s[lo], 3)
    return round(s[lo] + (s[hi] - s[lo]) * (idx - lo), 3)


def _macro_f1(y_true: list[str], y_pred: list[str], labels: tuple[str, ...]) -> dict[str, Any]:
    per_label = {}
    f1s = []
    for lbl in labels:
        tp = sum(1 for t, p in zip(y_true, y_pred) if t == lbl and p == lbl)
        fp = sum(1 for t, p in zip(y_true, y_pred) if t != lbl and p == lbl)
        fn = sum(1 for t, p in zip(y_true, y_pred) if t == lbl and p != lbl)
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
        per_label[lbl] = {"precision": round(prec, 3), "recall": round(rec, 3), "f1": round(f1, 3), "support": tp + fn}
        f1s.append(f1)
    return {"macro_f1": round(sum(f1s) / len(labels), 3), "per_label": per_label}


def _eval_baseline_turn(
    cur_mode: Optional[str],
    cur_topic: Optional[str],
    message: str,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    st = resolve_conversation_state(current_mode=cur_mode, current_topic=cur_topic, message=message)
    pred_mode = st["mode"] or "mentor"
    pred_topic = st["topic"]
    pred_task = st["task"]
    pred_smalltalk = _is_greeting_or_ack(message) if pred_mode == "teacher" else False
    # Baseline hardcoded complexity="low"
    pred_complexity = "low"
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "mode": pred_mode,
        "topic": pred_topic,
        "mentor_task": pred_task if pred_mode == "mentor" else None,
        "teaching_task": pred_task if pred_mode == "teacher" else None,
        "smalltalk": pred_smalltalk,
        "complexity": pred_complexity,
        "classifier_ms": round(elapsed_ms, 3),
        "switched": (cur_mode is not None and pred_mode != cur_mode),
    }


async def _eval_hybrid_turn(
    cur_mode: Optional[str],
    cur_topic: Optional[str],
    message: str,
    history: list[dict[str, str]],
    *,
    live_gemini: bool,
) -> dict[str, Any]:
    from app.services.mentor.service import resolve_turn_hybrid

    t0 = time.perf_counter()
    ctx = RequestContext(mode=cur_mode or "mentor")
    decision = await resolve_turn_hybrid(
        current_mode=cur_mode,
        current_topic=cur_topic,
        message=message,
        history=history,
        request_context=ctx,
        allow_semantic_llm=live_gemini,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "mode": decision.conversation_mode,
        "topic": decision.current_topic,
        "mentor_task": decision.mentor_task if decision.conversation_mode == "mentor" else None,
        "teaching_task": decision.teaching_task if decision.conversation_mode == "teacher" else None,
        "smalltalk": decision.teaching_intent == "smalltalk",
        "complexity": decision.complexity,
        "classifier_ms": round(elapsed_ms, 3),
        "switched": (cur_mode is not None and decision.conversation_mode != cur_mode),
    }


async def run_evaluation(
    mode: str,
    live_gemini: bool,
    max_items: Optional[int] = None,
    sample_per_cat: Optional[int] = None,
) -> dict[str, Any]:
    dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    if sample_per_cat is not None:
        by_cat: dict[str, list[dict[str, Any]]] = {}
        for item in dataset:
            by_cat.setdefault(item["category"], []).append(item)
        sampled = []
        for cat, items in by_cat.items():
            if len(items) <= sample_per_cat:
                sampled.extend(items)
            else:
                step = len(items) / sample_per_cat
                sampled.extend(items[int(i * step)] for i in range(sample_per_cat))
        dataset = sampled
    elif max_items is not None:
        dataset = dataset[:max_items]

    mode_correct = 0
    mode_total = 0
    teaching_task_correct = 0
    teaching_task_total = 0
    mentor_task_correct = 0
    mentor_task_total = 0
    smalltalk_correct = 0
    smalltalk_total = 0
    topic_preserved_correct = 0
    topic_preserved_total = 0
    false_switches = 0
    ambiguous_total = 0

    comp_true: list[str] = []
    comp_pred: list[str] = []
    cls_latencies: list[float] = []
    failures: list[dict[str, Any]] = []

    for item in dataset:
        if item.get("multi_turn"):
            cur_mode = None
            cur_topic = None
            history: list[dict[str, str]] = []
            for turn_idx, turn in enumerate(item["turns"]):
                if mode == "baseline":
                    res = _eval_baseline_turn(cur_mode, cur_topic, turn["message"])
                else:
                    res = await _eval_hybrid_turn(cur_mode, cur_topic, turn["message"], history, live_gemini=live_gemini)

                cls_latencies.append(res["classifier_ms"])
                mode_total += 1
                if res["mode"] == turn["expected_mode"]:
                    mode_correct += 1
                else:
                    failures.append({"id": f"{item['id']}#T{turn_idx+1}", "msg": turn["message"], "expected_mode": turn["expected_mode"], "got_mode": res["mode"]})

                if "expected_topic" in turn:
                    topic_preserved_total += 1
                    exp_t = (turn["expected_topic"] or "").lower()
                    got_t = (res["topic"] or "").lower()
                    if exp_t == got_t or (exp_t and exp_t in got_t) or (got_t and got_t in exp_t):
                        topic_preserved_correct += 1
                    else:
                        failures.append({"id": f"{item['id']}#T{turn_idx+1}:topic", "msg": turn["message"], "expected_topic": turn["expected_topic"], "got_topic": res["topic"]})

                cur_mode = res["mode"]
                cur_topic = res["topic"]
                history.append({"role": "user", "content": turn["message"]})
                history.append({"role": "assistant", "content": f"Answered in {cur_mode} mode."})
            continue

        cur_mode = item.get("init_mode")
        cur_topic = item.get("init_topic")
        msg = item["message"]
        if mode == "baseline":
            res = _eval_baseline_turn(cur_mode, cur_topic, msg)
        else:
            res = await _eval_hybrid_turn(cur_mode, cur_topic, msg, [], live_gemini=live_gemini)

        cls_latencies.append(res["classifier_ms"])

        if "expected_mode" in item:
            mode_total += 1
            if res["mode"] == item["expected_mode"]:
                mode_correct += 1
            else:
                failures.append({"id": item["id"], "cat": item["category"], "msg": msg, "expected_mode": item["expected_mode"], "got_mode": res["mode"]})

        if item["category"] == "ambiguous_followups":
            ambiguous_total += 1
            if cur_mode and res["mode"] != cur_mode:
                false_switches += 1

        if "expected_topic" in item:
            topic_preserved_total += 1
            exp_t = (item["expected_topic"] or "").lower()
            got_t = (res["topic"] or "").lower()
            if exp_t == got_t or (exp_t and exp_t in got_t) or (got_t and got_t in exp_t):
                topic_preserved_correct += 1

        if "expected_teaching_task" in item:
            teaching_task_total += 1
            if res["teaching_task"] == item["expected_teaching_task"]:
                teaching_task_correct += 1

        if "expected_mentor_task" in item:
            mentor_task_total += 1
            if res["mentor_task"] == item["expected_mentor_task"]:
                mentor_task_correct += 1

        if "expected_smalltalk" in item:
            smalltalk_total += 1
            if res["smalltalk"] == item["expected_smalltalk"]:
                smalltalk_correct += 1

        if "expected_complexity" in item:
            comp_true.append(item["expected_complexity"])
            comp_pred.append(res["complexity"])

    comp_metrics = _macro_f1(comp_true, comp_pred, ("low", "medium", "high")) if comp_true else {}
    report = {
        "eval_mode": mode,
        "live_gemini": live_gemini,
        "dataset_items": len(dataset),
        "agent_routing_accuracy": round(mode_correct / mode_total, 3) if mode_total else None,
        "agent_routing_counts": f"{mode_correct}/{mode_total}",
        "teaching_task_accuracy": round(teaching_task_correct / teaching_task_total, 3) if teaching_task_total else None,
        "mentor_task_accuracy": round(mentor_task_correct / mentor_task_total, 3) if mentor_task_total else None,
        "topic_preservation_accuracy": round(topic_preserved_correct / topic_preserved_total, 3) if topic_preserved_total else None,
        "smalltalk_accuracy": round(smalltalk_correct / smalltalk_total, 3) if smalltalk_total else None,
        "false_mode_switch_rate": round(false_switches / ambiguous_total, 3) if ambiguous_total else None,
        "complexity_metrics": comp_metrics,
        "classification_p50_ms": _percentile(cls_latencies, 50.0),
        "classification_p95_ms": _percentile(cls_latencies, 95.0),
        "sample_failures": failures[:15],
    }
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("baseline", "hybrid"), default="baseline")
    parser.add_argument("--live-gemini", action="store_true")
    parser.add_argument("--max-items", type=int, default=None)
    parser.add_argument("--sample-per-cat", type=int, default=None)
    args = parser.parse_args()
    report = asyncio.run(run_evaluation(args.mode, args.live_gemini, args.max_items, args.sample_per_cat))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
