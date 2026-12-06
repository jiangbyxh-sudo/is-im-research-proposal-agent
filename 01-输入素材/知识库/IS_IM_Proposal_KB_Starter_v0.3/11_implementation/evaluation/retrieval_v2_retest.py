#!/usr/bin/env python3
"""T08 step-④ retest: run the PRODUCTION path (flag default, no explicit
retrieval_policy_version) for all 61 directions and evaluate the plan
section-16 coverage gates against the frozen V0 baseline (D044).

Requires the demo server to run with PROPOSAL_RETRIEVAL_POLICY_V2=1; the
server then routes default requests to the production capability set
("v2-prod").  run_synthesis stays False (no model tokens).

Precision gates (human Top-10 sampling) are intentionally NOT evaluated here;
they need the creator's blind labels and are packaged separately after the run.
"""
from __future__ import annotations

import argparse
import csv
import json
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path

from retrieval_v2_baseline import (
    EN_COUNT,
    ZH_COUNT,
    compact_candidates,
    compute_metrics,
    median,
    percentile,
    request_json,
)

IMPLEMENTATION = Path(__file__).resolve().parents[1]
KB_ROOT = IMPLEMENTATION.parent
WORKSPACE = KB_ROOT.parents[2]
DEFAULT_OUTPUT = WORKSPACE / "04-分析/01-current/retrieval_v2_retest"
DEFAULT_BASELINE_SUMMARY = WORKSPACE / "04-分析/01-current/retrieval_v2_baseline/baseline_summary.json"

RETEST_VERSION = "t08-retrieval-v2-retest-1.0.0"
TIER_ORDER = {"formal": 0, "degraded": 1, "exploratory": 2, "insufficient": 3}


def run_direction(base_url: str, profile: dict, timeout: int) -> dict:
    payload = {
        "selected_direction_id": profile["direction_id"],
        "fine_grained_question": "",
        "chinese_count": ZH_COUNT,
        "english_count": EN_COUNT,
        "run_synthesis": False,
    }
    started = time.monotonic()
    try:
        response = request_json(f"{base_url}/api/research", payload, timeout=timeout)
        duration_ms = round((time.monotonic() - started) * 1000, 2)
        failed = response.get("status_code") in {
            "INTERNAL_ERROR", "INVALID_REQUEST", "DYNAMIC_RETRIEVAL_UNAVAILABLE",
        }
        metrics = compute_metrics(profile, response, duration_ms)
        return {
            "status": "ok" if not failed else "api_failed",
            "retest_version": RETEST_VERSION,
            "input": payload,
            "metrics": metrics,
            "policy": {
                "retrieval_policy_version": response.get("retrieval_policy_version") or "",
                "controller_capabilities": (response.get("controller_audit") or {}).get("capabilities") or [],
            },
            "response_audit": {
                "corpus_readiness": response.get("corpus_readiness") or {},
                "corpus_layers": response.get("corpus_layers") or {},
                "source_gate_audit": response.get("source_gate_audit") or {},
                "coverage_by_lane": response.get("coverage_by_lane") or {},
                "coverage_by_language": response.get("coverage_by_language") or {},
                "source_diversity": response.get("source_diversity"),
                "provider_contribution": response.get("provider_contribution") or {},
                "retrieval_rounds": response.get("retrieval_rounds") or [],
                "saturation_reason": response.get("saturation_reason") or "",
                "evidence_coverage": response.get("evidence_coverage") or 0.0,
                "shortages": response.get("shortages") or {},
                "provider_statuses": response.get("provider_statuses") or [],
            },
            "candidates": compact_candidates(response.get("candidate_traces") or []),
        }
    except Exception as exc:
        return {
            "status": "runner_failed",
            "retest_version": RETEST_VERSION,
            "input": payload,
            "metrics": {},
            "error_type": type(exc).__name__,
            "error": str(exc),
            "duration_ms": round((time.monotonic() - started) * 1000, 2),
        }


def load_profiles() -> list[dict]:
    payload = json.loads((KB_ROOT / "01_taxonomy/generated/direction_profiles.json").read_text(encoding="utf-8"))
    return payload["profiles"]


def load_v0_metrics(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return {item["direction_id"]: item for item in payload.get("direction_metrics", [])}


def evaluate_coverage_gates(rows: list[dict], v0: dict[str, dict]) -> dict:
    """Plan section 16 coverage gates.  Pure; precision gates excluded by design."""
    total = len(rows)
    readiness_or_reason = sum(
        1 for row in rows
        if row.get("readiness_tier") or (row.get("saturation_reason") or [])
    )
    direct_values = [row["direct_count"] for row in rows]
    degraded_plus = sum(1 for row in rows if TIER_ORDER.get(row["readiness_tier"], 3) <= 1)
    # True saturation = below degraded, retrieval exhausted its ladder without
    # provider failure (honest stop, not an outage artifact).
    true_saturated = [
        row["direction_id"] for row in rows
        if TIER_ORDER.get(row["readiness_tier"], 3) > 1
        and row.get("provider_failure", False) is False
        and any("insufficient" in reason or "corpus" in reason for reason in (row.get("saturation_reason") or []))
    ]
    evidence_coverage = [
        (row["abstract_count"] / row["direct_count"]) if row["direct_count"] else 0.0
        for row in rows
    ]
    lane_audit_present = sum(1 for row in rows if row.get("coverage_by_lane"))
    gate_audit_present = sum(1 for row in rows if row.get("source_gate_audit"))
    under20_v0 = [d for d, m in v0.items() if m.get("direct_count", 0) < 20]
    with_increment = [
        d for d in under20_v0
        if d in {row["direction_id"] for row in rows}
        and next(row["direct_count"] for row in rows if row["direction_id"] == d)
        > v0[d].get("direct_count", 0)
    ]
    gates = {
        "g1_readiness_or_reason_all": readiness_or_reason >= total,
        "g2_direct_median_ge_30": median(direct_values) >= 30,
        "g3_degraded_plus_ge_80pct_or_saturated": (degraded_plus + len(set(true_saturated))) >= int(total * 0.8),
        "g4_evidence_coverage_median_ge_70pct": median(evidence_coverage) >= 0.70,
        "g5_source_free_increment_for_under20": len(with_increment) >= len(under20_v0) if under20_v0 else True,
        "g6_lane_and_gate_audit_all": lane_audit_present >= total and gate_audit_present >= total,
    }
    return {
        "directions": total,
        "readiness_or_reason": readiness_or_reason,
        "direct_median": median(direct_values),
        "direct_p25": percentile(direct_values, 0.25),
        "direct_p75": percentile(direct_values, 0.75),
        "degraded_plus": degraded_plus,
        "degraded_plus_rate": round(degraded_plus / total, 4) if total else 0,
        "true_saturated_directions": sorted(set(true_saturated)),
        "evidence_coverage_median": round(median(evidence_coverage), 4),
        "lane_audit_present": lane_audit_present,
        "gate_audit_present": gate_audit_present,
        "v0_under20_count": len(under20_v0),
        "v0_under20_with_increment": len(with_increment),
        "v0_under20_without_increment": sorted(set(under20_v0) - set(with_increment)),
        "gates": gates,
        "all_coverage_gates_passed": all(gates.values()),
    }


def reusable_trace(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if stored.get("status") != "ok" or stored.get("retest_version") != RETEST_VERSION:
        return None
    return stored


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8767")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--abort-after-failures", type=int, default=0)
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--baseline-summary", default=str(DEFAULT_BASELINE_SUMMARY))
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    trace_dir = output_dir / "traces"
    trace_dir.mkdir(parents=True, exist_ok=True)
    health = request_json(f"{args.base_url}/api/health")
    profiles = load_profiles()
    if args.limit:
        profiles = profiles[: args.limit]

    jobs = list(profiles)
    results: dict[str, dict] = {}
    reusable = 0
    for profile in jobs:
        stored = reusable_trace(trace_dir / f"{profile['direction_id']}.json")
        if stored is not None:
            results[profile["direction_id"]] = stored
            reusable += 1
    pending = [profile for profile in jobs if profile["direction_id"] not in results]

    print(f"retest={RETEST_VERSION} directions={len(profiles)} reusable={reusable} pending={len(pending)}", flush=True)
    if pending:
        workers = max(1, args.workers)
        consecutive_failures = 0
        aborted = False
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures: dict = {}
            queue = list(pending)
            idx = 0
            while idx < len(queue) and len(futures) < workers:
                profile = queue[idx]
                idx += 1
                futures[pool.submit(run_direction, args.base_url, profile, args.timeout)] = profile
            while futures:
                finished, _ = wait(list(futures), return_when=FIRST_COMPLETED)
                for future in finished:
                    profile = futures.pop(future)
                    result = future.result()
                    results[profile["direction_id"]] = result
                    (trace_dir / f"{profile['direction_id']}.json").write_text(
                        json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
                    )
                    done += 1
                    status = result["status"]
                    print(
                        f"[{done}/{len(pending)}] {profile['direction_id']}: {status} "
                        f"readiness={result.get('metrics', {}).get('readiness_tier')} policy={result.get('policy', {}).get('retrieval_policy_version')}",
                        flush=True,
                    )
                    consecutive_failures = 0 if status == "ok" else consecutive_failures + 1
                if not aborted and args.abort_after_failures > 0 and consecutive_failures >= args.abort_after_failures:
                    aborted = True
                    print(f"aborting: {consecutive_failures} consecutive failures; deferring rest to next resume", flush=True)
                if not aborted and idx < len(queue) and len(futures) < workers:
                    while idx < len(queue) and len(futures) < workers:
                        profile = queue[idx]
                        idx += 1
                        futures[pool.submit(run_direction, args.base_url, profile, args.timeout)] = profile

    ok_rows = []
    audits = {}
    for direction_id, result in results.items():
        if result.get("status") == "ok" and result.get("metrics"):
            # source_gate_audit lives in response_audit (see run_direction), not in
            # compute_metrics output; lift it into the row so g6 presence check works.
            row = dict(result["metrics"])
            row["source_gate_audit"] = (result.get("response_audit") or {}).get("source_gate_audit") or {}
            ok_rows.append(row)
            audits[direction_id] = result.get("response_audit") or {}
    v0 = load_v0_metrics(Path(args.baseline_summary))
    gates = evaluate_coverage_gates(ok_rows, v0)

    summary = {
        "evaluation": "T08 step-4 production retest (flag default v2-prod)",
        "retest_version": RETEST_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "health": health,
        "quota": {"zh": ZH_COUNT, "en": EN_COUNT},
        "run_synthesis": False,
        "v0_source": str(Path(args.baseline_summary)),
        "directions": len(profiles),
        "ok_traces": len(ok_rows),
        "failed_runs": sum(1 for result in results.values() if result.get("status") != "ok"),
        "policy_labels": sorted({result.get("policy", {}).get("retrieval_policy_version") for result in results.values() if result.get("policy")}),
        "coverage_gates": gates,
    }
    (output_dir / "retest_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )

    with (output_dir / "retest_directions.csv").open("w", newline="", encoding="utf-8-sig") as handle:
        fields = [
            "direction_id", "direct_count", "adjacent_count", "eligible_count", "abstract_count",
            "readiness_tier", "recommended_cluster_count", "selected_count", "unique_source_count",
            "source_gate_lost_count", "manual_review_unknown_source", "saturation_reason", "duration_ms",
        ]
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in sorted(ok_rows, key=lambda item: item["direction_id"]):
            writer.writerow({
                **{field: row.get(field) for field in fields if field not in {"saturation_reason"}},
                "saturation_reason": ";".join(row.get("saturation_reason") or []),
            })

    print(f"retest aggregate written to {output_dir}", flush=True)
    print(json.dumps(gates["gates"], ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
