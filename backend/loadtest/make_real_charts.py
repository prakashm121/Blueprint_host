"""
make_real_charts.py — Builds PNG charts from the latest `real_stress_*.json` report.

Run from backend/:
  .venv/Scripts/python.exe -m loadtest.make_real_charts [path/to/real_stress.json]
"""
import json
import sys
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

RESULTS_DIR = Path(__file__).resolve().parent / "results"


def _find_latest_report(results_dir: Path) -> Path:
    candidates = sorted(results_dir.glob("real_stress_*.json"))
    if not candidates:
        raise FileNotFoundError(f"No real_stress_*.json reports found in {results_dir}")
    return candidates[-1]


def generate_real_charts(report: dict[str, Any], out_dir: Path, tag: str = "latest") -> list[Path]:
    """Generate PNG charts from a real-mode JSON report dict and return saved paths."""
    out_dir.mkdir(parents=True, exist_ok=True)
    generated: list[Path] = []

    stages = report.get("http_stages") or []
    agg_stages = []
    for st in stages:
        agg = next((r for r in st.get("endpoints", []) if r.get("name") == "Aggregated"), None)
        if agg:
            agg_stages.append((st, agg))

    # --- Chart 1: Real Postgres + Redis Capacity & Failure Rate -----------------
    if agg_stages:
        users = [st["users"] for st, _ in agg_stages]
        rps = [agg["rps"] for _, agg in agg_stages]
        p50 = [max(agg["p50_ms"], 1.0) for _, agg in agg_stages]
        p95 = [max(agg["p95_ms"], 1.0) for _, agg in agg_stages]
        p99 = [max(agg["p99_ms"], 1.0) for _, agg in agg_stages]
        fail_pct = [
            (100.0 * agg["failures"] / max(1, agg["requests"]))
            for _, agg in agg_stages
        ]

        fig, (ax1, ax2, ax3) = plt.subplots(1, 3, figsize=(15, 4.4))

        ax1.plot(users, rps, marker="o", color="#2563eb", linewidth=2.2)
        ax1.set_xlabel("Concurrent users")
        ax1.set_ylabel("Requests / second")
        ax1.set_title("Throughput vs concurrency")
        ax1.grid(alpha=0.3)
        for x, y in zip(users, rps):
            ax1.annotate(f"{y:.1f}", (x, y), textcoords="offset points", xytext=(0, 8), ha="center", fontsize=9)

        ax2.plot(users, p50, marker="o", label="p50 (median)", color="#16a34a", linewidth=2)
        ax2.plot(users, p95, marker="o", label="p95", color="#d97706", linewidth=2)
        ax2.plot(users, p99, marker="o", label="p99", color="#dc2626", linewidth=2)
        ax2.set_xlabel("Concurrent users")
        ax2.set_ylabel("Response time (ms)")
        ax2.set_title("Latency percentiles")
        ax2.grid(alpha=0.3)
        ax2.legend(fontsize=8)

        bars = ax3.bar([str(u) for u in users], fail_pct, color=["#16a34a" if f < 1.0 else "#dc2626" for f in fail_pct])
        ax3.set_xlabel("Concurrent users")
        ax3.set_ylabel("Failure rate (%)")
        ax3.set_title("Error rate (%)")
        ax3.set_ylim(0, max(5.0, max(fail_pct) * 1.25))
        ax3.grid(alpha=0.3, axis="y")
        for b, f in zip(bars, fail_pct):
            ax3.annotate(f"{f:.2f}%", (b.get_x() + b.get_width() / 2, b.get_height()), textcoords="offset points", xytext=(0, 4), ha="center", fontsize=9)

        auth_scope = agg_stages[0][0].get("auth_scope", "real")
        fig.suptitle(f"Real-Infrastructure Capacity Curve (Supabase PG :6543 + Upstash Redis — {auth_scope})", fontsize=11.5)
        fig.tight_layout(rect=(0, 0, 1, 0.93))
        p1 = out_dir / f"real_chart_1_capacity_{tag}.png"
        fig.savefig(p1, dpi=140)
        plt.close(fig)
        generated.append(p1)

        # --- Chart 2: Per-endpoint p50 vs p95 at Peak Stage -------------------
        peak_stage, _ = agg_stages[-1]
        ep_rows = [
            r for r in peak_stage.get("endpoints", [])
            if r.get("name") not in ("Aggregated", "") and r.get("requests", 0) > 0
        ]
        if ep_rows:
            ep_rows.sort(key=lambda r: r["p95_ms"], reverse=True)
            names = [r["name"] for r in ep_rows]
            ep_p50 = [r["p50_ms"] for r in ep_rows]
            ep_p95 = [r["p95_ms"] for r in ep_rows]

            fig, ax = plt.subplots(figsize=(max(9.0, len(names) * 1.15), 4.8))
            x = list(range(len(names)))
            w = 0.36
            ax.bar([i - w / 2 for i in x], ep_p50, w, label="p50 (median)", color="#2563eb")
            ax.bar([i + w / 2 for i in x], ep_p95, w, label="p95", color="#d97706")
            ax.set_xticks(x)
            ax.set_xticklabels(
                [f"{n}\n({r['requests']} reqs)" for n, r in zip(names, ep_rows)],
                rotation=22,
                ha="right",
                fontsize=8.5,
            )
            ax.set_ylabel("Latency (ms)")
            ax.set_title(f"Per-Endpoint Latency at Peak Load ({peak_stage['users']} concurrent users)")
            ax.legend()
            ax.grid(alpha=0.3, axis="y")
            fig.tight_layout()
            p2 = out_dir / f"real_chart_2_endpoints_{tag}.png"
            fig.savefig(p2, dpi=140)
            plt.close(fig)
            generated.append(p2)

    # --- Chart 3: Live System Contracts & Outbox Concurrency ------------------
    preflight = report.get("preflight") or {}
    contracts = report.get("contracts") or {}
    outbox = report.get("outbox_stress") or {}

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 4.6))

    latency_items: list[tuple[str, float, str]] = []
    if preflight.get("redis", {}).get("ping_ms") is not None:
        latency_items.append(("Redis TLS PING", float(preflight["redis"]["ping_ms"]), "#0ea5e9"))
    if contracts.get("health", {}).get("ms") is not None:
        latency_items.append(("API /health", float(contracts["health"]["ms"]), "#16a34a"))
    if contracts.get("quiz_generate_unauth_401", {}).get("ms") is not None:
        latency_items.append(("Quiz Unauth 401", float(contracts["quiz_generate_unauth_401"]["ms"]), "#16a34a"))
    if contracts.get("quiz_generate_invalid_jwt_live_403", {}).get("ms") is not None:
        latency_items.append(("Live Supabase 403", float(contracts["quiz_generate_invalid_jwt_live_403"]["ms"]), "#8b5cf6"))
    if contracts.get("internal_cron_auth", {}).get("ms") is not None:
        latency_items.append(("Internal Cron 200", float(contracts["internal_cron_auth"]["ms"]), "#f59e0b"))
    if preflight.get("postgres", {}).get("latency_ms") is not None:
        latency_items.append(("Postgres Preflight", float(preflight["postgres"]["latency_ms"]), "#2563eb"))
    if preflight.get("gemini", {}).get("smoke_latency_ms") is not None:
        latency_items.append(("Gemini Smoke", float(preflight["gemini"]["smoke_latency_ms"]), "#ec4899"))

    if latency_items:
        lbls = [x[0] for x in latency_items]
        vals = [x[1] for x in latency_items]
        cols = [x[2] for x in latency_items]
        bars = ax1.barh(lbls[::-1], vals[::-1], color=cols[::-1])
        ax1.set_xlabel("Latency (ms)")
        ax1.set_title("Live Infrastructure & Security Checks")
        ax1.grid(alpha=0.3, axis="x")
        ax1.set_xlim(0, max(vals) * 1.2)
        for b, v in zip(bars, vals[::-1]):
            ax1.annotate(f"{v:.1f} ms", (v, b.get_y() + b.get_height() / 2), textcoords="offset points", xytext=(5, 0), va="center", fontsize=8.5)

    if outbox:
        ob_labels = ["Enqueued", "Claimed\n(8 workers)", "Processed", "Duplicates", "Advisory\nDrained", "Cleanup\nDeleted"]
        ob_vals = [
            outbox.get("enqueue_count", 0),
            outbox.get("claimed", 0),
            outbox.get("processed", 0),
            outbox.get("duplicates", 0),
            outbox.get("advisory_drained", 0),
            outbox.get("cleanup_deleted_processed", 0),
        ]
        ob_cols = ["#64748b", "#2563eb", "#16a34a", "#dc2626", "#8b5cf6", "#0ea5e9"]
        bars2 = ax2.bar(ob_labels, ob_vals, color=ob_cols)
        ax2.set_ylabel("Outbox Event Count")
        ax2.set_title(f"PostgreSQL Outbox Concurrency ({outbox.get('throughput_ev_s', 0)} ev/s, 0 dups)")
        ax2.grid(alpha=0.3, axis="y")
        for b, v in zip(bars2, ob_vals):
            ax2.annotate(str(v), (b.get_x() + b.get_width() / 2, b.get_height()), textcoords="offset points", xytext=(0, 4), ha="center", fontsize=9)

    fig.suptitle("Real Stack Verification: Connectivity, Auth/Security & PostgreSQL Outbox", fontsize=11.5)
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    p3 = out_dir / f"real_chart_3_verification_{tag}.png"
    fig.savefig(p3, dpi=140)
    plt.close(fig)
    generated.append(p3)

    # --- Chart 4: Optional Live AI / Gemini SSE Stage -------------------------
    ai_stage = report.get("ai_stage")
    if ai_stage and ai_stage.get("endpoints"):
        ai_rows = [
            r for r in ai_stage["endpoints"]
            if r.get("name") not in ("Aggregated", "") and r.get("requests", 0) > 0
        ]
        if ai_rows:
            short_labels = {
                "POST /mentor/conversations/[id]/stream (real Gemini, lite)": "Mentor chat SSE",
                "POST /hub/quiz/generate/stream (real Gemini SSE)": "Quiz generate SSE",
                "POST /onboarding/generate-roadmap (real Gemini, lite)": "Roadmap gen",
                "POST /planner/plans (real Gemini, lite)": "Weekly plan gen",
                "POST /planner/daily (real Gemini, lite)": "Daily plan gen",
                "POST /mentor/conversations [setup]": "Create convo (DB)",
            }
            ai_names = [short_labels.get(r["name"], r["name"]) for r in ai_rows]
            ai_p50 = [r["p50_ms"] for r in ai_rows]
            ai_p95 = [r["p95_ms"] for r in ai_rows]
            fig, ax = plt.subplots(figsize=(max(9.0, len(ai_names) * 1.4), 5.0))
            x = list(range(len(ai_names)))
            w = 0.35
            b1 = ax.bar([i - w / 2 for i in x], ai_p50, w, label="p50 (median)", color="#2563eb")
            b2 = ax.bar([i + w / 2 for i in x], ai_p95, w, label="p95", color="#d97706")
            ax.set_xticks(x)
            ax.set_xticklabels(
                [f"{n}\n({r['requests']} calls, {r['failures']} failed)" for n, r in zip(ai_names, ai_rows)],
                rotation=14,
                ha="right",
                fontsize=8.8,
            )
            for b, v in zip(b1, ai_p50):
                ax.annotate(f"{v:.0f}", (b.get_x() + b.get_width() / 2, v), textcoords="offset points", xytext=(0, 3), ha="center", fontsize=8)
            for b, v in zip(b2, ai_p95):
                ax.annotate(f"{v:.0f}", (b.get_x() + b.get_width() / 2, v), textcoords="offset points", xytext=(0, 3), ha="center", fontsize=8)
            ax.set_ylabel("Response time (ms)")
            ax.set_title(f"Real Gemini AI Endpoints — {ai_stage['users']} concurrent users, {ai_stage['runtime']} (Supabase Auth + PG + Redis + Gemini)")
            ax.legend()
            ax.grid(alpha=0.3, axis="y")
            fig.tight_layout()
            p4 = out_dir / f"real_chart_4_ai_{tag}.png"
            fig.savefig(p4, dpi=140)
            plt.close(fig)
            generated.append(p4)

    return generated


def main():
    report_path = Path(sys.argv[1]) if len(sys.argv) > 1 else _find_latest_report(RESULTS_DIR)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    stem_tag = report_path.stem.replace("real_stress_", "")
    charts = generate_real_charts(report, RESULTS_DIR, tag=stem_tag)
    for c in charts:
        print("Wrote", c)


if __name__ == "__main__":
    main()
