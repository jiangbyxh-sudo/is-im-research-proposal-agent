#!/usr/bin/env python3
"""T08 retrieval v2 ablation: run capability variants v1..v5 for all directions.

Plan section 14.  Each variant is a strict superset of the previous one, run
through the same public /api/research endpoint with an explicit
`retrieval_policy_version`, so per-capability deltas stay attributable:

  V0 current logic          (reused from the frozen V0 baseline, D044)
  V1 + source-free lanes    (old source hard gate kept)
  V2 + soft source gate
  V3 + adaptive time window
  V4 + citation/provider expansion + abstract enrichment
  V5 + facet query expansion

run_synthesis stays False (no model tokens).  Per-direction metric caliber is
identical to the baseline runner (same compute_metrics), so numbers are
directly comparable with the frozen V0.
"""
from __future__ import annotations

import argparse
import csv
import json
import time
from collections import Counter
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
    saturation_reasons,
)

IMPLEMENTATION = Path(__file__).resolve().parents[1]
KB_ROOT = IMPLEMENTATION.parent
WORKSPACE = KB_ROOT.parents[2]
DEFAULT_OUTPUT = WORKSPACE / "04-分析/01-current/retrieval_ablation"
DEFAULT_BASELINE_SUMMARY = WORKSPACE / "04-分析/01-current/retrieval_v2_baseline/baseline_summary.json"

ABLATION_VERSION = "t08-retrieval-ablation-1.0.0"
VARIANTS = ("v1", "v2", "v3", "v4", "v5")
TIER_ORDER = {"formal": 0, "degraded": 1, "exploratory": 2, "insufficient": 3}


def run_variant(base_url: str, profile: dict, variant: str, timeout: int) -> dict:
    payload = {
        "selected_direction_id": profile["direction_id"],
        "fine_grained_question": "",
        "chinese_count": ZH_COUNT,
        "english_count": EN_COUNT,
        "run_synthesis": False,
        "retrieval_policy_version": variant,
    }
    started = time.monotonic()
    try:
        response = request_json(f"{base_url}/api/research", payload, timeout=timeout)
        duration_ms = round((time.monotonic() - started) * 1000, 2)
        failed = response.get("status_code") in {
            "INTERNAL_ERROR",
            "INVALID_REQUEST",
            "DYNAMIC_RETRIEVAL_UNAVAILABLE",
        }
        metrics = compute_metrics(profile, response, duration_ms)
        return {
            "status": "ok" if not failed else "api_failed",
            "ablation_version": ABLATION_VERSION,
            "variant": variant,
            "input": payload,
            "metrics": metrics,
            "variant_audit": {
                "retrieval_policy_version": response.get("retrieval_policy_version"),
                "corpus_readiness": response.get("corpus_readiness") or {},
                "source_gate_audit": response.get("source_gate_audit") or {},
                "coverage_by_lane_family": response.get("coverage_by_lane") or {},
                "provider_contribution": response.get("provider_contribution") or {},
                "retrieval_rounds": response.get("retrieval_rounds") or [],
                "controller_audit": response.get("controller_audit") or {},
                "saturation_reason": response.get("saturation_reason") or "",
                "evidence_coverage": response.get("evidence_coverage") or 0.0,
                "provider_statuses": response.get("provider_statuses") or [],
            },
            "candidates": compact_candidates(response.get("candidate_traces") or []),
        }
    except Exception as exc:
        return {
            "status": "runner_failed",
            "ablation_version": ABLATION_VERSION,
            "variant": variant,
            "input": payload,
            "metrics": {},
            "error_type": type(exc).__name__,
            "error": str(exc),
            "duration_ms": round((time.monotonic() - started) * 1000, 2),
        }


def load_profiles() -> list[dict]:
    profiles_path = KB_ROOT / "01_taxonomy/generated/direction_profiles.json"
    payload = json.loads(profiles_path.read_text(encoding="utf-8"))
    return payload["profiles"]


def load_v0_metrics(baseline_summary: Path) -> dict[str, dict]:
    payload = json.loads(baseline_summary.read_text(encoding="utf-8"))
    return {
        item["direction_id"]: item
        for item in payload.get("direction_metrics", [])
    }


def trace_path(trace_dir: Path, direction_id: str, variant: str) -> Path:
    return trace_dir / f"{direction_id}__{variant}.json"


def reusable_trace(path: Path, variant: str) -> dict | None:
    if not path.is_file():
        return None
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if stored.get("status") != "ok":
        return None
    if stored.get("ablation_version") != ABLATION_VERSION or stored.get("variant") != variant:
        return None
    return stored


def variant_aggregate(rows: list[dict]) -> dict:
    metrics = rows
    total = len(metrics)
    readiness: Counter[str] = Counter(str(item.get("readiness_tier")) for item in metrics)
    direct_values = [item["direct_count"] for item in metrics]
    selected = [item["selected_count"] for item in metrics]
    abstracts = [item["abstract_count"] for item in metrics]

    def at_least(tier: str) -> int:
        return sum(1 for item in metrics if TIER_ORDER.get(item.get("readiness_tier"), 3) <= TIER_ORDER[tier])

    return {
        "directions": total,
        "failed": sum(1 for item in metrics if item.get("status_code") is None),
        "readiness_distribution": dict(readiness),
        "formal_count": readiness.get("formal", 0),
        "degraded_or_better": at_least("degraded"),
        "degraded_or_better_rate": round(at_least("degraded") / total, 4) if total else 0,
        "exploratory_or_better": at_least("exploratory"),
        "direct_median": median(direct_values),
        "direct_p25": percentile(direct_values, 0.25),
        "direct_p75": percentile(direct_values, 0.75),
        "direct_total": sum(direct_values),
        "selected_median": median(selected),
        "evidence_median": median(abstracts),
        "source_gate_lost_total": sum(item.get("source_gate_lost_count", 0) for item in metrics),
        "manual_unknown_total": sum(item.get("manual_review_unknown_source", 0) for item in metrics),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8766")
    parser.add_argument("--variants", default=",".join(VARIANTS))
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--limit", type=int, default=0, help="only the first N directions (smoke)")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--abort-after-failures", type=int, default=0, help="stop submitting new jobs after N consecutive failures (0 = never abort)")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--baseline-summary", default=str(DEFAULT_BASELINE_SUMMARY))
    args = parser.parse_args()

    variants = [item.strip() for item in args.variants.split(",") if item.strip()]
    unknown = [item for item in variants if item not in VARIANTS]
    if unknown:
        raise SystemExit(f"unknown variants: {unknown}")

    output_dir = Path(args.output_dir)
    trace_dir = output_dir / "traces"
    trace_dir.mkdir(parents=True, exist_ok=True)

    health = request_json(f"{args.base_url}/api/health")
    profiles = load_profiles()
    if args.limit:
        profiles = profiles[: args.limit]

    v0_metrics = load_v0_metrics(Path(args.baseline_summary)) if Path(args.baseline_summary).is_file() else {}

    jobs: list[tuple[dict, str]] = [(profile, variant) for variant in variants for profile in profiles]
    reusable = 0
    results: dict[tuple[str, str], dict] = {}
    for profile, variant in jobs:
        stored = reusable_trace(trace_path(trace_dir, profile["direction_id"], variant), variant)
        if stored is not None:
            results[(profile["direction_id"], variant)] = stored
            reusable += 1
    pending = [(profile, variant) for profile, variant in jobs if (profile["direction_id"], variant) not in results]

    print(f"variants={variants} directions={len(profiles)} reusable={reusable} pending={len(pending)}", flush=True)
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
                profile, variant = queue[idx]
                idx += 1
                futures[pool.submit(run_variant, args.base_url, profile, variant, args.timeout)] = (profile, variant)
            while futures:
                finished, _ = wait(list(futures), return_when=FIRST_COMPLETED)
                for future in finished:
                    profile, variant = futures.pop(future)
                    result = future.result()
                    results[(profile["direction_id"], variant)] = result
                    trace_path(trace_dir, profile["direction_id"], variant).write_text(
                        json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
                    )
                    done += 1
                    status = result["status"]
                    tier = result.get("metrics", {}).get("readiness_tier")
                    print(f"[{done}/{len(pending)}] {profile['direction_id']} {variant}: {status} readiness={tier}", flush=True)
                    consecutive_failures = 0 if status == "ok" else consecutive_failures + 1
                if (
                    not aborted
                    and args.abort_after_failures > 0
                    and consecutive_failures >= args.abort_after_failures
                ):
                    aborted = True
                    print(
                        f"aborting: {consecutive_failures} consecutive failures (likely upstream outage); "
                        f"draining {len(futures)} in-flight, deferring {len(queue) - idx} jobs to next resume",
                        flush=True,
                    )
                if not aborted and idx < len(queue) and len(futures) < workers:
                    while idx < len(queue) and len(futures) < workers:
                        profile, variant = queue[idx]
                        idx += 1
                        futures[pool.submit(run_variant, args.base_url, profile, variant, args.timeout)] = (profile, variant)

    # ---------------- aggregate ----------------
    variant_rows: dict[str, list[dict]] = {"v0": [], **{variant: [] for variant in variants}}
    audits: dict[str, list[dict]] = {variant: [] for variant in variants}
    for (direction_id, variant), result in results.items():
        if result.get("status") == "ok" and result.get("metrics"):
            variant_rows[variant].append(result["metrics"])
            if result.get("variant_audit"):
                audits[variant].append(result["variant_audit"])
    for direction_id, metrics in v0_metrics.items():
        if direction_id in {profile["direction_id"] for profile in profiles}:
            variant_rows["v0"].append(metrics)

    direction_ids = [profile["direction_id"] for profile in profiles]
    ladder = ["v0", *variants]
    per_direction: dict[str, dict[str, dict]] = {direction_id: {} for direction_id in direction_ids}
    for variant in ladder:
        for row in variant_rows[variant]:
            per_direction[row["direction_id"]][variant] = row

    summary_variants: dict[str, dict] = {}
    for variant in ladder:
        rows = variant_rows[variant]
        if not rows:
            continue
        summary_variants[variant] = variant_aggregate(rows)

    # capability attribution: deltas between adjacent ladder steps
    attribution: dict[str, dict] = {}
    for index in range(1, len(ladder)):
        current, previous = ladder[index], ladder[index - 1]
        if current not in summary_variants or previous not in summary_variants:
            continue
        rows_current = {row["direction_id"]: row for row in variant_rows[current]}
        rows_previous = {row["direction_id"]: row for row in variant_rows[previous]}
        shared = sorted(set(rows_current) & set(rows_previous))
        improved = [d for d in shared if TIER_ORDER[rows_current[d]["readiness_tier"]] < TIER_ORDER[rows_previous[d]["readiness_tier"]]]
        declined = [d for d in shared if TIER_ORDER[rows_current[d]["readiness_tier"]] > TIER_ORDER[rows_previous[d]["readiness_tier"]]]
        attribution[f"{previous}_to_{current}"] = {
            "direct_total_gain": sum(rows_current[d]["direct_count"] - rows_previous[d]["direct_count"] for d in shared),
            "direct_median_gain": round(
                median([rows_current[d]["direct_count"] for d in shared]) - median([rows_previous[d]["direct_count"] for d in shared]), 2
            ),
            "evidence_total_gain": sum(rows_current[d]["abstract_count"] - rows_previous[d]["abstract_count"] for d in shared),
            "degraded_or_better_gain": summary_variants[current]["degraded_or_better"] - summary_variants[previous]["degraded_or_better"],
            "directions_improved_tier": improved,
            "directions_declined_tier": declined,
        }

    # readiness migration matrix v0 -> strongest variant
    strongest = variants[-1] if variants else "v0"
    migration: Counter[str] = Counter()
    for direction_id in direction_ids:
        base = per_direction[direction_id].get("v0")
        top = per_direction[direction_id].get(strongest)
        if base and top:
            migration[f"{base['readiness_tier']}->{top['readiness_tier']}"] += 1

    lane_family_totals: dict[str, dict[str, int]] = {}
    for variant, variant_audits in audits.items():
        totals: dict[str, int] = {}
        for audit in variant_audits:
            for family, counts in (audit.get("coverage_by_lane_family") or {}).items():
                totals[family] = totals.get(family, 0) + int(counts.get("direct_papers") or 0)
        lane_family_totals[variant] = dict(sorted(totals.items()))

    gate_recovery: dict[str, dict] = {}
    for variant, variant_audits in audits.items():
        recovered = sum(int((audit.get("source_gate_audit") or {}).get("soft_recovered_eligible") or 0) for audit in variant_audits)
        no_abstract = sum(int((audit.get("source_gate_audit") or {}).get("still_manual_no_abstract") or 0) for audit in variant_audits)
        gate_recovery[variant] = {"soft_recovered_eligible_total": recovered, "still_manual_no_abstract_total": no_abstract}

    true_low_density = [
        direction_id
        for direction_id in direction_ids
        if per_direction[direction_id].get(strongest, {}).get("readiness_tier") == "insufficient"
    ]

    summary = {
        "evaluation": "T08 retrieval v2 ablation (capability ladder)",
        "ablation_version": ABLATION_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "health": health,
        "quota": {"zh": ZH_COUNT, "en": EN_COUNT},
        "run_synthesis": False,
        "v0_source": str(Path(args.baseline_summary)),
        "v0_note": "V0 rows are reused from the frozen baseline (D044), not re-executed",
        "variants": ladder,
        "directions": len(direction_ids),
        "reused_trace_count": reusable,
        "failed_runs": sum(
            1 for result in results.values() if result.get("status") != "ok"
        ),
        "variant_summary": summary_variants,
        "capability_attribution": attribution,
        f"readiness_migration_v0_to_{strongest}": dict(sorted(migration.items())),
        "lane_family_direct_papers": lane_family_totals,
        "source_gate_recovery": gate_recovery,
        "true_low_density_directions": true_low_density,
    }
    (output_dir / "ablation_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )

    # per-(direction, variant) CSV
    csv_path = output_dir / "ablation_directions.csv"
    fields = [
        "direction_id", "variant", "raw_count", "deduplicated_count", "direct_count",
        "adjacent_count", "eligible_count", "manual_review_count", "manual_review_unknown_source",
        "source_gate_lost_count", "abstract_count", "selected_count", "selected_en_count",
        "selected_zh_count", "unique_source_count", "readiness_tier", "recommended_cluster_count",
        "saturation_reason", "duration_ms",
    ]
    with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for direction_id in direction_ids:
            for variant in ladder:
                row = per_direction[direction_id].get(variant)
                if not row:
                    continue
                writer.writerow({
                    "direction_id": direction_id,
                    "variant": variant,
                    **{field: row.get(field) for field in fields if field not in {"direction_id", "variant"}},
                    "saturation_reason": ";".join(row.get("saturation_reason") or []),
                })

    report_lines = [
        "# T08 检索消融实验报告（V0–V5）",
        "",
        f"- 生成时间：{summary['generated_at']}",
        f"- 版本：{ABLATION_VERSION}；配额 zh={ZH_COUNT}/en={EN_COUNT}；run_synthesis=False",
        f"- V0 复用冻结基线（D044），未重跑；V1–V5 经 /api/research 显式 retrieval_policy_version 执行",
        "",
        "## 分变体汇总",
        "",
        "| variant | formal | degraded+ | rate | direct中位数 | P25 | P75 | evidence中位数 | gate_lost |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for variant in ladder:
        row = summary_variants.get(variant)
        if not row:
            continue
        report_lines.append(
            f"| {variant} | {row['formal_count']} | {row['degraded_or_better']} | {row['degraded_or_better_rate']} "
            f"| {row['direct_median']} | {row['direct_p25']} | {row['direct_p75']} | {row['evidence_median']} | {row['source_gate_lost_total']} |"
        )
    report_lines += ["", "## 能力归因（相邻变体差分）", ""]
    for key, value in attribution.items():
        report_lines.append(
            f"- **{key}**：direct总增量 {value['direct_total_gain']:+}（中位数 {value['direct_median_gain']:+}），"
            f"evidence总增量 {value['evidence_total_gain']:+}，degraded+方向数 {value['degraded_or_better_gain']:+}，"
            f"readiness升级 {len(value['directions_improved_tier'])} 个 / 降级 {len(value['directions_declined_tier'])} 个"
        )
    report_lines += [
        "",
        f"## readiness 迁移矩阵 v0→{strongest}",
        "",
    ]
    for key, count in sorted(migration.items()):
        report_lines.append(f"- {key}: {count}")
    report_lines += [
        "",
        f"## 真实低密度方向（{strongest} 后仍 insufficient）",
        "",
        *[f"- {direction_id}" for direction_id in true_low_density],
        "",
    ]
    (output_dir / "ablation_report.md").write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    print(f"aggregate written to {output_dir}", flush=True)


if __name__ == "__main__":
    main()
