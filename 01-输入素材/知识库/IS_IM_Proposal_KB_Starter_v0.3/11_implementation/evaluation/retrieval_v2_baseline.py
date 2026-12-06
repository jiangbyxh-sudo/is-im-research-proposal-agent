#!/usr/bin/env python3
"""T08 retrieval v2 baseline: run the CURRENT retrieval logic for all 61 directions.

This runner must execute BEFORE any retrieval_v2 logic changes (plan section 3).
It only calls the public localhost API; the OpenAlex key never leaves the Demo
process.  run_synthesis is always False so the baseline costs no model tokens.

Per-direction metrics follow the T08 plan metric list:
raw_count, deduplicated_count, direct_count, adjacent_count, abstract_count,
eligible_count, manual_review_count, rejected_count, unique_source_count,
source_tier_distribution, language_distribution, coverage_by_lane,
source_gate_lost_count, readiness_tier, saturation_reason.

Quota: zh=10 / en=45 (matches the real research chains used by T06 so the
delivered corpus is not masked by the 20-paper UI default cap; Formal needs 30).

Current-system semantics recorded honestly (see README next to the output):
- direct_count        = ledger terminal_status "eligible" (boundary direct AND
                        source known AND hard gate passed) -- the current
                        system's only "direct" path;
- source_gate_lost_count = boundary decision "direct" AND hard gate passed but
                        terminal manual_review with unknown_source_requires_review
                        (the exact source-gate masking the redesign removes);
- readiness_tier      = T08 thresholds applied to the DELIVERED corpus
                        (selected papers + abstracts), which is what P2 receives
                        today.
"""
from __future__ import annotations

import argparse
import csv
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


IMPLEMENTATION = Path(__file__).resolve().parents[1]
KB_ROOT = IMPLEMENTATION.parent
WORKSPACE = KB_ROOT.parents[2]
DEFAULT_OUTPUT = WORKSPACE / "04-分析/01-current/retrieval_v2_baseline"

BASELINE_VERSION = "t08-retrieval-v2-baseline-1.0.1"
ZH_COUNT = 10
EN_COUNT = 45


def request_json(url: str, payload: dict | None = None, timeout: int = 240) -> dict:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(
        url,
        data=body,
        headers={"Accept": "application/json", "Content-Type": "application/json; charset=utf-8"},
        method="GET" if payload is None else "POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {error_body[:500]}") from exc
    except URLError as exc:
        raise RuntimeError(f"Demo API unavailable: {exc.reason}") from exc


def classify_readiness(direct_count: int, evidence_count: int) -> tuple[str, int]:
    if direct_count >= 30 and evidence_count >= 20:
        cluster = min(5, max(3, direct_count // 12))
        return "formal", cluster
    if direct_count >= 18 and evidence_count >= 12:
        cluster = min(3, max(2, direct_count // 9))
        return "degraded", cluster
    if direct_count >= 10 and evidence_count >= 8:
        cluster = min(2, max(1, direct_count // 8))
        return "exploratory", cluster
    return "insufficient", 0


def saturation_reasons(response: dict, readiness_tier: str) -> list[str]:
    reasons: list[str] = []
    diagnosis = response.get("zero_result_diagnosis") or {}
    for cause in diagnosis.get("causes") or []:
        reasons.append(f"zero_diag:{cause}")
    shortages = response.get("shortages") or {}
    if int(shortages.get("en") or 0) > 0:
        reasons.append("en_shortage")
    if int(shortages.get("zh") or 0) > 0:
        reasons.append("zh_shortage")
    chinese_coverage = response.get("chinese_coverage") or {}
    if chinese_coverage.get("metadata_coverage_gap"):
        reasons.append("chinese_metadata_gap")
    providers = response.get("provider_statuses") or []
    if any(item.get("status") == "rate_limited" for item in providers):
        reasons.append("provider_rate_limited")
    if any(item.get("status") == "failed" for item in providers):
        reasons.append("provider_lane_failed")
    if readiness_tier == "insufficient":
        reasons.append("corpus_insufficient")
    if not reasons:
        reasons.append("targets_met")
    return list(dict.fromkeys(reasons))


def compact_candidates(traces: list[dict]) -> list[dict]:
    keep = []
    for item in traces:
        keep.append(
            {
                "paper_id": item.get("paper_id"),
                "title": item.get("title"),
                "terminal_status": item.get("terminal_status"),
                "terminal_reasons": item.get("terminal_reasons") or [],
                "source_tier": item.get("source_tier"),
                "language": (item.get("normalization") or {}).get("language"),
                "query_lane_ids": item.get("query_lane_ids") or [],
                "boundary_decision": (item.get("boundary_evidence") or {}).get("decision"),
                "checkpoint_passed": bool((item.get("checkpoint") or {}).get("passed")),
                "providers": item.get("providers") or [],
            }
        )
    return keep


def compute_metrics(profile: dict, response: dict, duration_ms: float) -> dict:
    coverage = response.get("coverage_audit") or {}
    traces = response.get("candidate_traces") or []
    papers = response.get("papers") or []

    terminal = Counter(item.get("terminal_status") or "missing" for item in traces)
    source_tiers = Counter(item.get("source_tier") or "missing" for item in traces)
    languages = Counter((item.get("normalization") or {}).get("language") or "missing" for item in traces)
    boundary_decisions = Counter((item.get("boundary_evidence") or {}).get("decision") or "missing" for item in traces)

    manual_reasons: Counter[str] = Counter()
    for item in traces:
        if item.get("terminal_status") == "manual_review":
            for reason in item.get("terminal_reasons") or []:
                manual_reasons[reason] += 1

    source_gate_lost = 0
    source_gate_lost_titles: list[str] = []
    for item in traces:
        if item.get("terminal_status") != "manual_review":
            continue
        if "unknown_source_requires_review" not in (item.get("terminal_reasons") or []):
            continue
        if not (item.get("checkpoint") or {}).get("passed"):
            continue
        if (item.get("boundary_evidence") or {}).get("decision") != "direct":
            continue
        source_gate_lost += 1
        if len(source_gate_lost_titles) < 30:
            source_gate_lost_titles.append(item.get("title") or "")

    lane_papers: Counter[str] = Counter()
    for item in traces:
        for lane in item.get("query_lane_ids") or []:
            lane_papers[lane] += 1

    abstract_count = sum(1 for paper in papers if paper.get("abstract"))
    selected_direct = sum(1 for paper in papers if (paper.get("boundary_evidence") or {}).get("decision") == "direct")
    selected_en = sum(1 for paper in papers if paper.get("language") == "en")
    selected_zh = sum(1 for paper in papers if paper.get("language") == "zh")
    unique_sources = {
        (item.get("source_identity") or {}).get("source_id")
        for item in traces
        if (item.get("source_identity") or {}).get("source_id")
    }

    delivered_direct = int(coverage.get("selected_count") or len(papers))
    readiness_tier, recommended_clusters = classify_readiness(delivered_direct, abstract_count)
    raw_count = int(coverage.get("raw_count") or 0)
    eligible_count = int(coverage.get("eligible_count") or terminal.get("eligible", 0))

    return {
        "direction_id": profile["direction_id"],
        "labels": profile["labels"],
        "duration_ms": duration_ms,
        "status_code": response.get("status_code"),
        "state": response.get("state"),
        "raw_count": raw_count,
        "deduplicated_count": int(coverage.get("deduplicated_count") or 0),
        "direct_count": int(terminal.get("eligible", 0)),
        "adjacent_count": int(terminal.get("adjacent", 0)),
        "abstract_count": abstract_count,
        "eligible_count": eligible_count,
        "manual_review_count": int(terminal.get("manual_review", 0)),
        "manual_review_unknown_source": int(manual_reasons.get("unknown_source_requires_review", 0)),
        "rejected_count": int(
            terminal.get("gate_reject", 0) + terminal.get("boundary", 0) + terminal.get("rank_reject", 0)
        ),
        "terminal_distribution": dict(terminal),
        "selected_count": delivered_direct,
        "selected_direct_count": selected_direct,
        "selected_en_count": selected_en,
        "selected_zh_count": selected_zh,
        "unique_source_count": len(unique_sources),
        "source_tier_distribution": dict(source_tiers),
        "language_distribution": dict(languages),
        "boundary_decision_distribution": dict(boundary_decisions),
        "semantic_direct_count": int(boundary_decisions.get("direct", 0)),
        "source_gate_lost_count": source_gate_lost,
        "source_gate_lost_sample_titles": source_gate_lost_titles,
        "coverage_by_lane": {
            "lane_funnels": response.get("lane_funnels") or [],
            "unique_papers_per_lane": dict(sorted(lane_papers.items())),
        },
        "readiness_tier": readiness_tier,
        "recommended_cluster_count": recommended_clusters,
        "saturation_reason": saturation_reasons(response, readiness_tier),
        "p1_raw_ge_20": raw_count >= 20,
        "p1_eligible_ge_10": eligible_count >= 10,
        "provider_rate_limited": any(
            item.get("status") == "rate_limited" for item in (response.get("provider_statuses") or [])
        ),
        "provider_lane_failure_count": sum(
            1 for item in (response.get("provider_statuses") or []) if item.get("status") == "failed"
        ),
    }


def evaluate_direction(base_url: str, profile: dict, timeout: int) -> dict:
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
            "INTERNAL_ERROR",
            "INVALID_REQUEST",
            "DYNAMIC_RETRIEVAL_UNAVAILABLE",
        }
        metrics = compute_metrics(profile, response, duration_ms)
        return {
            "status": "ok" if not failed else "api_failed",
            "baseline_version": BASELINE_VERSION,
            "input": payload,
            "metrics": metrics,
            "response_audit": {
                "coverage_audit": response.get("coverage_audit") or {},
                "lane_funnels": response.get("lane_funnels") or [],
                "provider_statuses": response.get("provider_statuses") or [],
                "chinese_coverage": response.get("chinese_coverage") or {},
                "zero_result_diagnosis": response.get("zero_result_diagnosis") or {},
                "shortages": response.get("shortages") or {},
                "expansion_log": response.get("expansion_log") or [],
                "dedupe_log": response.get("dedupe_log") or {},
                "score_config_version": response.get("score_config_version"),
            },
            "candidates": compact_candidates(response.get("candidate_traces") or []),
            "selected_papers": [
                {
                    "paper_id": paper.get("paper_id"),
                    "title": paper.get("title"),
                    "language": paper.get("language"),
                    "year": paper.get("year"),
                    "source_tier": paper.get("source_tier"),
                    "journal": paper.get("journal"),
                    "evidence_level": paper.get("evidence_level"),
                    "has_abstract": bool(paper.get("abstract")),
                }
                for paper in (response.get("papers") or [])
            ],
        }
    except Exception as exc:
        return {
            "status": "runner_failed",
            "baseline_version": BASELINE_VERSION,
            "input": {
                "selected_direction_id": profile["direction_id"],
                "chinese_count": ZH_COUNT,
                "english_count": EN_COUNT,
            },
            "metrics": {
                "direction_id": profile["direction_id"],
                "labels": profile["labels"],
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
                "status_code": None,
                "state": None,
                "raw_count": 0,
                "deduplicated_count": 0,
                "direct_count": 0,
                "adjacent_count": 0,
                "abstract_count": 0,
                "eligible_count": 0,
                "manual_review_count": 0,
                "manual_review_unknown_source": 0,
                "rejected_count": 0,
                "terminal_distribution": {},
                "selected_count": 0,
                "selected_direct_count": 0,
                "selected_en_count": 0,
                "selected_zh_count": 0,
                "unique_source_count": 0,
                "source_tier_distribution": {},
                "language_distribution": {},
                "boundary_decision_distribution": {},
                "semantic_direct_count": 0,
                "source_gate_lost_count": 0,
                "source_gate_lost_sample_titles": [],
                "coverage_by_lane": {"lane_funnels": [], "unique_papers_per_lane": {}},
                "readiness_tier": "insufficient",
                "recommended_cluster_count": 0,
                "saturation_reason": [f"runner_error:{type(exc).__name__}"],
                "p1_raw_ge_20": False,
                "p1_eligible_ge_10": False,
                "provider_rate_limited": False,
                "provider_lane_failure_count": 0,
            },
            "error_type": type(exc).__name__,
            "error": str(exc),
        }


def write_trace(trace_dir: Path, result: dict) -> None:
    trace_dir.mkdir(parents=True, exist_ok=True)
    target = trace_dir / f"{result['metrics']['direction_id']}.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    if not ordered:
        return 0.0
    return (ordered[middle - 1] + ordered[middle]) / 2


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def build_aggregate(results: list[dict], health: dict, profile_version: str, reused_ids: list[str]) -> dict:
    metrics = [item["metrics"] for item in results]
    total = len(metrics)

    def dist(key: str) -> dict:
        counter: Counter[str] = Counter()
        for item in metrics:
            counter[str(item.get(key))] += 1
        return dict(counter)

    readiness = dist("readiness_tier")
    direct_values = [item["direct_count"] for item in metrics]
    delivered = [item["selected_count"] for item in metrics]
    abstracts = [item["abstract_count"] for item in metrics]
    gate_lost = [item["source_gate_lost_count"] for item in metrics]
    semantic_direct = [item["semantic_direct_count"] for item in metrics]

    tier_order = {"formal": 0, "degraded": 1, "exploratory": 2, "insufficient": 3}
    readiness_or_better = lambda tier: sum(
        1 for item in metrics if tier_order.get(item["readiness_tier"], 3) <= tier_order[tier]
    )

    saturation_counter: Counter[str] = Counter()
    for item in metrics:
        for reason in item["saturation_reason"]:
            saturation_counter[reason] += 1

    return {
        "evaluation": "T08 retrieval v2 baseline (current logic, pre-redesign)",
        "baseline_version": BASELINE_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "health": health,
        "profile_version": profile_version,
        "quota": {"zh": ZH_COUNT, "en": EN_COUNT},
        "run_synthesis": False,
        "directions": total,
        "reused_trace_count": len(reused_ids),
        "reused_direction_ids": reused_ids,
        "failed_directions": sum(1 for item in results if item["status"] != "ok"),
        "readiness_distribution": readiness,
        "readiness_formal_or_degraded": readiness_or_better("degraded"),
        "readiness_formal_or_degraded_rate": round(readiness_or_better("degraded") / total, 4) if total else 0,
        "p1_raw_ge_20": sum(1 for item in metrics if item["p1_raw_ge_20"]),
        "p1_eligible_ge_10": sum(1 for item in metrics if item["p1_eligible_ge_10"]),
        "direct_median": median(direct_values),
        "direct_p25": percentile(direct_values, 0.25),
        "direct_p75": percentile(direct_values, 0.75),
        "delivered_median": median(delivered),
        "abstract_median": median(abstracts),
        "semantic_direct_median": median(semantic_direct),
        "source_gate_lost_total": sum(gate_lost),
        "source_gate_lost_directions": sum(1 for value in gate_lost if value > 0),
        "source_gate_lost_median": median(gate_lost),
        "manual_review_unknown_source_total": sum(item["manual_review_unknown_source"] for item in metrics),
        "rate_limited_directions": sum(1 for item in metrics if item["provider_rate_limited"]),
        "saturation_reason_counts": dict(saturation_counter),
        "evidence_coverage_median": (
            round(median([item["abstract_count"] / item["selected_count"] for item in metrics if item["selected_count"]]), 4)
            if any(item["selected_count"] for item in metrics)
            else 0
        ),
    }


def write_csv(output_dir: Path, metrics: list[dict]) -> None:
    columns = [
        "direction_id", "label_zh", "label_en", "status_code", "state", "duration_ms",
        "raw_count", "deduplicated_count", "direct_count", "adjacent_count", "abstract_count",
        "eligible_count", "manual_review_count", "manual_review_unknown_source", "rejected_count",
        "semantic_direct_count", "source_gate_lost_count", "selected_count", "selected_direct_count",
        "selected_en_count", "selected_zh_count", "unique_source_count",
        "source_tier_distribution", "language_distribution", "coverage_by_lane",
        "readiness_tier", "recommended_cluster_count", "saturation_reason",
        "p1_raw_ge_20", "p1_eligible_ge_10", "provider_rate_limited", "provider_lane_failure_count",
    ]
    with (output_dir / "baseline_directions.csv").open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for item in metrics:
            row = {
                "direction_id": item["direction_id"],
                "label_zh": (item.get("labels") or {}).get("zh"),
                "label_en": (item.get("labels") or {}).get("en"),
                "source_tier_distribution": json.dumps(item.get("source_tier_distribution") or {}, ensure_ascii=False),
                "language_distribution": json.dumps(item.get("language_distribution") or {}, ensure_ascii=False),
                "coverage_by_lane": json.dumps(
                    (item.get("coverage_by_lane") or {}).get("unique_papers_per_lane") or {}, ensure_ascii=False
                ),
                "saturation_reason": ";".join(item.get("saturation_reason") or []),
            }
            for key in columns:
                if key not in row:
                    row[key] = item.get(key)
            writer.writerow(row)


def write_report(output_dir: Path, aggregate: dict, metrics: list[dict]) -> None:
    lines = [
        "# T08检索召回重构·61方向现状基线报告", "",
        f"- 运行时间（UTC）：{aggregate['generated_at']}",
        f"- 基线版本：{aggregate['baseline_version']}；DirectionProfile：{aggregate['profile_version']}",
        f"- 配额：中文{aggregate['quota']['zh']}篇 / 英文{aggregate['quota']['en']}篇（与T06真实研究链一致；run_synthesis=False，零模型成本）",
        f"- 失败方向：{aggregate['failed_directions']}/{aggregate['directions']}；复用已有trace：{aggregate['reused_trace_count']}", "",
        "## 核心结论", "",
        f"- readiness分布：{json.dumps(aggregate['readiness_distribution'], ensure_ascii=False)}",
        f"- Formal+Degraded占比：{aggregate['readiness_formal_or_degraded']}/{aggregate['directions']}"
        f"（{aggregate['readiness_formal_or_degraded_rate']:.1%}）——T08验收目标≥80%",
        f"- direct（账本eligible）中位数：{aggregate['direct_median']}（P25={aggregate['direct_p25']}，P75={aggregate['direct_p75']}）——目标≥30",
        f"- 交付selected中位数：{aggregate['delivered_median']}；摘要中位数：{aggregate['abstract_median']}",
        f"- 语义direct但被来源门禁挡下：合计{aggregate['source_gate_lost_total']}篇、"
        f"{aggregate['source_gate_lost_directions']}/{aggregate['directions']}个方向存在（中位数{aggregate['source_gate_lost_median']}）",
        f"- manual_review中unknown_source合计：{aggregate['manual_review_unknown_source_total']}篇",
        f"- 旧P1门槛：raw≥20 {aggregate['p1_raw_ge_20']}/61，eligible≥10 {aggregate['p1_eligible_ge_10']}/61"
        "（P1 coverage与P2 readiness差异的具体含义见README）",
        f"- 限流方向：{aggregate['rate_limited_directions']}/61；饱和原因汇总：{json.dumps(aggregate['saturation_reason_counts'], ensure_ascii=False)}", "",
        "## 逐方向", "",
        "| Direction | raw | dedup | direct | adjacent | 摘要 | eligible | manual | 语义direct | 来源门禁损失 | selected | readiness | 簇数 | 饱和原因 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|",
    ]
    for item in metrics:
        lines.append(
            f"| {item['direction_id']} | {item['raw_count']} | {item['deduplicated_count']} | "
            f"{item['direct_count']} | {item['adjacent_count']} | {item['abstract_count']} | "
            f"{item['eligible_count']} | {item['manual_review_count']} | {item['semantic_direct_count']} | "
            f"{item['source_gate_lost_count']} | {item['selected_count']} | {item['readiness_tier']} | "
            f"{item['recommended_cluster_count']} | {';'.join(item['saturation_reason'])} |"
        )
    (output_dir / "baseline_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8766")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=1500)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--limit", type=int, default=0, help="Only run the first N profiles (smoke test).")
    parser.add_argument("--direction-ids", default="", help="Comma-separated direction ids to (re)run exclusively.")
    parser.add_argument("--no-reuse", action="store_true", help="Ignore existing ok traces and rerun everything.")
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")

    health = request_json(f"{base_url}/api/health", timeout=15)
    if health.get("status") != "ok":
        raise SystemExit("Demo health check failed")
    if not health.get("openalex_authenticated"):
        raise SystemExit("OpenAlex is not authenticated in the target Demo process")
    if not health.get("direction_profiles_ready"):
        raise SystemExit("Direction profiles are not available in the target Demo process")

    profiles_payload = json.loads(
        (KB_ROOT / "01_taxonomy/generated/direction_profiles.json").read_text(encoding="utf-8")
    )
    profiles = profiles_payload["profiles"]
    if len(profiles) != 61:
        raise SystemExit(f"Expected 61 profiles, got {len(profiles)}")
    if args.limit > 0:
        profiles = profiles[: args.limit]

    requested_ids = {item.strip() for item in args.direction_ids.split(",") if item.strip()}
    if requested_ids:
        profiles = [profile for profile in profiles if profile["direction_id"] in requested_ids]

    trace_dir = args.output_dir / "traces"
    args.output_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    profiles_to_run: list[dict] = []
    reused_ids: list[str] = []
    for profile in profiles:
        target = trace_dir / f"{profile['direction_id']}.json"
        if not args.no_reuse and not requested_ids and target.exists():
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
            if existing.get("status") == "ok" and existing.get("baseline_version") == BASELINE_VERSION:
                results.append(existing)
                reused_ids.append(profile["direction_id"])
                continue
        profiles_to_run.append(profile)
    print(f"resume reusable={len(reused_ids)} run={len(profiles_to_run)} total={len(profiles)}", flush=True)

    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, 3))) as executor:
        futures = {
            executor.submit(evaluate_direction, base_url, profile, args.timeout): profile
            for profile in profiles_to_run
        }
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            write_trace(trace_dir, result)
            metrics = result["metrics"]
            print(
                f"{len(results):02d}/{len(profiles)} {metrics['direction_id']} "
                f"raw={metrics['raw_count']} direct={metrics['direct_count']} "
                f"selected={metrics['selected_count']} gate_lost={metrics['source_gate_lost_count']} "
                f"readiness={metrics['readiness_tier']} status={result['status']}",
                flush=True,
            )

    results.sort(key=lambda item: item["metrics"]["direction_id"])
    metrics = [item["metrics"] for item in results]
    aggregate = build_aggregate(results, health, profiles_payload["version"], reused_ids)
    (args.output_dir / "baseline_summary.json").write_text(
        json.dumps({**aggregate, "direction_metrics": metrics}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    write_csv(args.output_dir, metrics)
    write_report(args.output_dir, aggregate, metrics)
    print(
        json.dumps(
            {
                "directions": aggregate["directions"],
                "failed": aggregate["failed_directions"],
                "readiness_distribution": aggregate["readiness_distribution"],
                "direct_median": aggregate["direct_median"],
                "source_gate_lost_total": aggregate["source_gate_lost_total"],
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
