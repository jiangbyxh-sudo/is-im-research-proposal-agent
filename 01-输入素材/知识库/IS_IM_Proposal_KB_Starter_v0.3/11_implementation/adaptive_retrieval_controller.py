"""Adaptive retrieval controller for policy v2 (plan sections 5/7/8/9/10).

Runs the capability ladder used by the T08 ablation (v1..v5) in bounded
rounds, reusing the frozen production primitives: query plans, candidate
ledger, hard integrity gate and the mixed rerank.  Every round records what
it added so per-capability deltas stay attributable.  Nothing here runs while
the resolved policy version is v0.
"""
from __future__ import annotations

import time
from datetime import date

from abstract_enrichment import enrich_missing_abstracts
from candidate_ledger import build_candidate_trace, evaluate_candidate, ledger_summary
from corpus_layers import build_corpus_layers
from corpus_readiness import TIER_ORDER, classify_corpus_readiness
from paper_discovery_provider import DiscoveryRequest, DiscoveryResult
from paper_quality import SCORE_CONFIG_VERSION, build_journal_index, dedupe_records, normalize_record
from query_expansion import QUERY_EXPANSION_VERSION, build_facet_query_pack
from retrieval_query_plan import (
    build_citation_plan,
    build_direction_query_plans,
    build_global_text_plan,
    build_global_topic_plan,
)
from retrieval_policy_v2 import V2_POLICY_VERSION

CONTROLLER_VERSION = "p1-adaptive-retrieval-controller-1.2.0"
MAX_LANES_PER_DIRECTION = 24
MAX_CITATION_SEEDS = 3
WINDOW_LADDER = (5, 10, 15)
NO_GAIN_ROUNDS = 2
MIN_NEW_DIRECT_PER_ROUND = 2
POLICY_DEFAULT_TARGET_DIRECT = 40


class AdaptiveRetrievalController:
    def __init__(self, openalex, crossref, semantic_scholar=None, dblp=None):
        self.openalex = openalex
        self.crossref = crossref
        self.semantic_scholar = semantic_scholar
        self.dblp = dblp

    # ------------------------------------------------------------------ utils
    @staticmethod
    def _rank(records: list[dict]) -> list[dict]:
        rank_key = lambda item: (item.get("focality_score") or 0.0, item["relevance_score"], item.get("year") or 0, item["paper_id"])
        return sorted(records, key=rank_key, reverse=True)

    def _evaluate(
        self,
        raw_records: list[dict],
        profile: dict,
        registry: dict,
        from_year: int,
        to_year: int,
        score_query: str,
        gate_policy: str,
    ):
        normalized = [
            normalize_record({key: value for key, value in item.items() if key != "_provider"}, item["_provider"])
            for item in raw_records
        ]
        deduped, dedupe_log = dedupe_records(normalized)
        journal_index = build_journal_index(registry)
        decisions = [
            evaluate_candidate(record, profile, journal_index, from_year, to_year, {"query": score_query}, source_gate_policy=gate_policy)
            for record in deduped
        ]
        traces = [build_candidate_trace(record, decision) for record, decision in zip(deduped, decisions)]
        direct = [record for record in deduped if record.get("relevance_tier") == "direct" and record["terminal_status"] == "eligible"]
        adjacent = [record for record in deduped if record.get("relevance_tier") == "adjacent"]
        return deduped, self._rank(direct), self._rank(adjacent), traces, dedupe_log

    @staticmethod
    def _select(eligible: list[dict], request: DiscoveryRequest) -> tuple[list[dict], dict]:
        zh = [record for record in eligible if record["language"] == "zh"][: request.chinese_count]
        en = [record for record in eligible if record["language"] == "en"][: request.english_count]
        if str(getattr(request, "language_policy", "") or "").strip().lower() == "en_first":
            return [*en, *zh], {"zh": len(zh), "en": len(en)}
        return [*zh, *en], {"zh": len(zh), "en": len(en)}

    @staticmethod
    def _readiness(selected: list[dict], saturation: str) -> dict:
        evidence = sum(1 for record in selected if record.get("abstract"))
        unique_sources = {record.get("source_id") for record in selected if record.get("source_id")}
        language_coverage: dict[str, int] = {}
        for record in selected:
            language_coverage[record.get("language") or "unknown"] = language_coverage.get(record.get("language") or "unknown", 0) + 1
        readiness = classify_corpus_readiness(
            direct_count=len(selected),
            evidence_count=evidence,
            source_diversity=len(unique_sources),
            language_coverage=language_coverage,
            saturation_status=saturation,
        )
        return readiness.as_dict()

    @staticmethod
    def _provider_error(provider: str, lane_id: str, exc: Exception) -> dict:
        status = getattr(exc, "code", None)
        return {
            "provider": provider,
            "status": "rate_limited" if status == 429 else "failed",
            "lane_id": lane_id,
            "error_type": type(exc).__name__,
            "http_status": status,
        }

    # ------------------------------------------------------------------- main
    def run(
        self,
        request: DiscoveryRequest,
        profile: dict,
        registry: dict,
        capabilities: frozenset[str],
        policy_label: str = V2_POLICY_VERSION,
    ) -> DiscoveryResult:
        started = time.monotonic()
        today = date.today()
        queries = profile.get("queries", {})
        en_recall = (queries.get("en_recall") or queries.get("en_precise") or [profile["labels"]["en"]])[0]
        zh_recall = (queries.get("zh_recall") or queries.get("zh_precise") or [None])[0]
        score_query = request.fine_grained_question or profile["labels"]["en"]
        gate_policy = "soft" if "soft_source_gate" in capabilities else "hard"

        # Step-③ request knobs (plan section 13); defaults keep the frozen
        # ablation behavior so explicit variants stay reproducible.
        target_total_direct = int(getattr(request, "target_total_direct", 0) or 0) or POLICY_DEFAULT_TARGET_DIRECT
        desired_readiness = str(getattr(request, "desired_readiness", "") or "").strip().lower() or "formal"
        max_window_years = int(getattr(request, "max_window_years", 0) or 0)
        max_retrieval_budget = int(getattr(request, "max_retrieval_budget", 0) or 0)
        language_policy = str(getattr(request, "language_policy", "") or "").strip().lower() or "balanced"
        lane_budget = min(MAX_LANES_PER_DIRECTION, max_retrieval_budget) if max_retrieval_budget else MAX_LANES_PER_DIRECTION
        desired_tier_rank = TIER_ORDER.get(desired_readiness, TIER_ORDER["formal"])

        raw_records: list[dict] = []
        search_log: list[dict] = []
        provider_statuses: list[dict] = []
        rounds: list[dict] = []
        lane_family: dict[str, str] = {}
        lanes_executed = 0
        round_no_gain = 0
        stop_reason = "window_ladder_exhausted"
        saturation = "unknown"
        current_window = 5

        def run_lane(plan, family: str, trigger: str):
            nonlocal lanes_executed
            if lanes_executed >= lane_budget:
                return False
            lanes_executed += 1
            lane_family[plan.lane_id] = family
            try:
                found, log = self.openalex.search(plan)
                raw_records.extend({"_provider": "openalex", **item} for item in found)
                search_log.append(log)
                provider_statuses.append({"provider": "openalex", "lane_id": plan.lane_id, "status": "ok", "returned_rows": len(found)})
            except Exception as exc:
                failure = self._provider_error("openalex", plan.lane_id, exc)
                provider_statuses.append(failure)
                search_log.append(failure)
            return True

        def evaluate():
            from_year = today.year - current_window + 1
            return self._evaluate(raw_records, profile, registry, from_year, today.year, score_query, gate_policy)

        # Per-round audit tracking (plan section 7): new records per lane,
        # lanes started during the round, and round wall time.
        seen_paper_ids: set[str] = set()
        lanes_at_round_start = 0
        last_round_mark = started

        def round_snapshot(round_id: str, trigger: str, families: list[str]) -> dict:
            nonlocal seen_paper_ids, lanes_at_round_start, last_round_mark
            now = time.monotonic()
            deduped, direct, adjacent, traces, dedupe_log = evaluate()
            en = sum(record["language"] == "en" for record in direct)
            zh = sum(record["language"] == "zh" for record in direct)
            selected, selected_counts = self._select(direct, request)
            readiness = self._readiness(selected, "evaluating")
            new_records_by_lane: dict[str, int] = {}
            current_ids: set[str] = set()
            for record in deduped:
                current_ids.add(record["paper_id"])
                if record["paper_id"] in seen_paper_ids:
                    continue
                for lane in record.get("query_lane_ids", []):
                    new_records_by_lane[lane] = new_records_by_lane.get(lane, 0) + 1
            snapshot = {
                "round_id": round_id,
                "trigger": trigger,
                "window_years": current_window,
                "lane_families": families,
                "raw_count": len(raw_records),
                "deduplicated_count": len(deduped),
                "direct_count": len(direct),
                "direct_en_count": en,
                "direct_zh_count": zh,
                "adjacent_count": len(adjacent),
                "selected_count": len(selected),
                "evidence_count": sum(1 for record in selected if record.get("abstract")),
                "readiness_tier": readiness["tier"],
                "limiting_factors": readiness["limiting_factors"],
                "new_records_by_lane": dict(sorted(new_records_by_lane.items())),
                "lanes_started": lanes_executed - lanes_at_round_start,
                "elapsed_ms": round((now - last_round_mark) * 1000, 1),
            }
            seen_paper_ids |= current_ids
            lanes_at_round_start = lanes_executed
            last_round_mark = now
            return snapshot

        # -- round 1: precision lanes (old plans) + source-free global lanes
        families_r1 = ["precision"]
        from_date, to_date = f"{today.year - 5 + 1}-01-01", today.isoformat()
        for plan in build_direction_query_plans(profile, from_date, to_date, request.fine_grained_question):
            run_lane(plan, "precision", "initial")
        if "global_lanes" in capabilities:
            families_r1.append("global")
            run_lane(build_global_text_plan(profile, (queries.get("en_precise") or [profile["labels"]["en"]])[0], 5, "G_text_precise"), "global", "initial")
            run_lane(build_global_text_plan(profile, en_recall, 5, "G_text_recall"), "global", "initial")
            topic_plan = build_global_topic_plan(profile, 5)
            if topic_plan:
                run_lane(topic_plan, "global", "initial")
            if zh_recall:
                run_lane(build_global_text_plan(profile, zh_recall, 5, "G_zh_recall", language="zh", per_page=25), "global", "initial")
        rounds.append(round_snapshot("r1_precision_global", "initial", families_r1))
        rounds[0]["lane_count"] = lanes_executed

        # -- later rounds, each gated on readiness + capability
        if "adaptive_window" in capabilities:
            ladder = [window for window in WINDOW_LADDER[1:] if not max_window_years or window <= max_window_years]
        else:
            ladder = []

        def needs_more() -> bool:
            latest = rounds[-1]
            quota_met = latest["direct_en_count"] >= request.english_count and latest["direct_zh_count"] >= request.chinese_count
            tier_met = TIER_ORDER.get(latest["readiness_tier"], 3) <= desired_tier_rank
            total_met = latest["direct_count"] >= target_total_direct
            return not tier_met and not quota_met and not total_met

        def record_round(round_id: str, trigger: str, families: list[str]) -> None:
            nonlocal round_no_gain, stop_reason
            before = rounds[-1]["direct_count"] if rounds else 0
            snapshot = round_snapshot(round_id, trigger, families)
            snapshot["direct_gain"] = snapshot["direct_count"] - before
            rounds.append(snapshot)
            if snapshot["direct_gain"] < MIN_NEW_DIRECT_PER_ROUND:
                round_no_gain += 1
                if round_no_gain >= NO_GAIN_ROUNDS:
                    stop_reason = "no_gain_stop"
            else:
                round_no_gain = 0
            if lanes_executed >= lane_budget:
                stop_reason = "budget_exhausted"

        if "citation_expansion" in capabilities and needs_more():
            deduped, direct, _adjacent, _traces, _dl = evaluate()
            openalex_ids = []
            for record in direct[:MAX_CITATION_SEEDS]:
                external = str(record.get("external_id") or "")
                short = external.rstrip("/").rsplit("/", 1)[-1]
                if short.startswith("W"):
                    openalex_ids.append(short)
            citation_plan = build_citation_plan(profile, openalex_ids, current_window)
            if citation_plan:
                run_lane(citation_plan, "citation", "readiness_below_formal")
        families_r3 = []
        if "provider_expansion" in capabilities and needs_more():
            families_r3.append("provider_expansion")
            optional = []
            if self.semantic_scholar is not None:
                optional.append(("semantic_scholar", self.semantic_scholar, en_recall))
            if self.dblp is not None:
                optional.append(("dblp", self.dblp, en_recall))
            for name, provider, query in optional:
                try:
                    if name == "semantic_scholar":
                        found, log = provider.search(query, today.year - current_window + 1, today.year)
                    else:
                        found, log = provider.search(query)
                    raw_records.extend({"_provider": name, "query_lane_ids": [f"D_{name}_seed"], **item} for item in found)
                    search_log.append(log)
                    provider_statuses.append({"provider": name, "status": "ok", "returned_rows": len(found), "lane_id": f"D_{name}_seed"})
                except Exception as exc:
                    provider_statuses.append(self._provider_error(name, f"D_{name}_seed", exc))
        if "citation_expansion" in capabilities or "provider_expansion" in capabilities:
            if "citation_expansion" in capabilities:
                families_r3 = ["citation", *families_r3]
            record_round("r_citation_provider", "readiness_below_formal", families_r3)

        for window in ladder:
            if not needs_more() or round_no_gain >= NO_GAIN_ROUNDS or stop_reason in {"budget_exhausted"}:
                break
            current_window = window
            families = ["global"]
            run_lane(build_global_text_plan(profile, en_recall, window, "G_text_recall", relaxation_level=1, reason="adaptive_window"), "global", "adaptive_window")
            topic_plan = build_global_topic_plan(profile, window, relaxation_level=1, reason="adaptive_window")
            if topic_plan:
                run_lane(topic_plan, "global", "adaptive_window")
            if "facet_expansion" in capabilities:
                families.append("facet")
                for item in build_facet_query_pack(profile, request.fine_grained_question):
                    if item.language != "en":
                        continue
                    run_lane(
                        build_global_text_plan(profile, item.text, window, f"G_{item.query_id}", relaxation_level=1, reason="facet_expansion"),
                        "facet",
                        "facet_expansion",
                    )
            record_round(f"r_window_{window}", "adaptive_window", families)

        # -- crossref fallback with production semantics
        deduped, direct, adjacent, traces, dedupe_log = evaluate()
        selected, counts = self._select(direct, request)
        en_first = language_policy == "en_first"
        if counts["en"] < request.english_count or (not en_first and counts["zh"] < request.chinese_count):
            source_policy = profile["source_policy"]
            crossref_request = DiscoveryRequest(
                selected_direction_id=request.selected_direction_id,
                research_direction=profile["labels"]["en"],
                fine_grained_question=request.fine_grained_question,
                chinese_count=request.chinese_count,
                english_count=request.english_count,
                popularity_window_years=request.popularity_window_years,
                journal_pool_ids=tuple(profile["journal_pool_ids"]),
                query_by_language={"zh": profile["queries"]["zh_precise"][0], "en": score_query},
                source_tier_pool_ids={
                    "A": tuple(source_policy["tier_a_pool_ids"]),
                    "B": tuple(source_policy["tier_b_pool_ids"]),
                    "ADJACENT": tuple(source_policy["adjacent_pool_ids"]),
                },
            )
            try:
                crossref_result = self.crossref.discover(crossref_request)
                crossref_raw = crossref_result.analysis_papers or crossref_result.papers
                raw_records.extend({"_provider": "crossref", "query_lane_ids": ["crossref_fallback"], **item} for item in crossref_raw)
                provider_statuses.append({"provider": "crossref", "status": crossref_result.status, "returned_rows": len(crossref_raw), "lane_id": "crossref_fallback"})
                search_log.extend(crossref_result.search_log)
            except Exception as exc:
                provider_statuses.append(self._provider_error("crossref", "crossref_fallback", exc))

        # -- final evaluation (+ abstract enrichment first when enabled)
        enrichment_audit = None
        if "abstract_enrichment" in capabilities:
            _deduped, direct_pre, _adjacent, _traces, _dl = evaluate()
            missing_ids = [record["paper_id"] for record in direct_pre if not record.get("abstract")]
            id_to_raw: dict[str, dict] = {}
            for item in raw_records:
                normalized = normalize_record(
                    {key: value for key, value in item.items() if key != "_provider"},
                    item["_provider"],
                )
                id_to_raw.setdefault(normalized["paper_id"], item)
            enrich_candidates = [id_to_raw[paper_id] for paper_id in missing_ids if paper_id in id_to_raw]
            enrichment_audit = enrich_missing_abstracts(enrich_candidates, self.openalex.transport)
        deduped, direct, adjacent, traces, dedupe_log = evaluate()
        selected, counts = self._select(direct, request)
        shortages = {"zh": max(0, request.chinese_count - counts["zh"]), "en": max(0, request.english_count - counts["en"])}
        readiness = self._readiness(selected, "final")
        if readiness["tier"] == "formal":
            saturation = "targets_met"
        elif any(item.get("status") in {"failed", "rate_limited"} for item in provider_statuses):
            saturation = "provider_degraded"
        else:
            saturation = "corpus_insufficient"
        readiness = self._readiness(selected, saturation)
        ledger = ledger_summary(deduped, selected)

        # -- attribution audits
        coverage_by_lane: dict[str, dict[str, int]] = {}
        for record in direct:
            families_here = {lane_family.get(lane, "unknown") for lane in record.get("query_lane_ids", [])}
            for family in families_here:
                bucket = coverage_by_lane.setdefault(family, {"direct_papers": 0, "any_papers": 0})
                bucket["direct_papers"] += 1
        for record in deduped:
            families_here = {lane_family.get(lane, "unknown") for lane in record.get("query_lane_ids", [])}
            for family in families_here:
                coverage_by_lane.setdefault(family, {"direct_papers": 0, "any_papers": 0})["any_papers"] += 1

        unknown_gate_passed = 0
        soft_recovered = 0
        lost_no_abstract = 0
        for trace in traces:
            if trace.get("source_tier") != "UNKNOWN":
                continue
            if not (trace.get("checkpoint") or {}).get("passed"):
                continue
            unknown_gate_passed += 1
            if "unregistered_source" in (trace.get("risk_flags") or []):
                soft_recovered += 1
            if "unregistered_source_no_abstract" in (trace.get("terminal_reasons") or []):
                lost_no_abstract += 1
        source_gate_audit = {
            "policy": gate_policy,
            "unknown_candidates_gate_passed": unknown_gate_passed,
            "soft_recovered_eligible": soft_recovered if gate_policy == "soft" else 0,
            "still_manual_no_abstract": lost_no_abstract if gate_policy == "soft" else 0,
        }

        provider_contribution: dict[str, int] = {}
        for record in direct:
            for provider in record.get("providers", ["unknown"]):
                provider_contribution[provider] = provider_contribution.get(provider, 0) + 1

        coverage = {
            "direction_id": profile["direction_id"],
            "profile_version": profile["profile_version"],
            "raw_count": len(raw_records),
            "hard_gate_pass_count": len(deduped) - ledger["gate_reject_count"],
            "eligible_count": ledger["eligible_count"],
            "adjacent_count": len(adjacent),
            "boundary_count": ledger["boundary_count"],
            "selected_count": len(selected),
            "selected_zh_count": counts["zh"],
            "selected_en_count": counts["en"],
            "targets": profile["coverage_targets"],
            **ledger,
        }

        if not selected and raw_records:
            status = "RETRIEVAL_PARTIAL"
            message = "P1检索仅得到 adjacent、manual 或 reject 候选；正式 direct 结果保持为空，未凑数。"
        elif not selected:
            status = "DYNAMIC_RETRIEVAL_UNAVAILABLE"
            message = "多路检索未返回可评估候选；提供方状态与诊断已保留。"
        elif any(shortages.values()):
            status = "RETRIEVAL_PARTIAL"
            message = f"P1自适应检索完成：direct 中文{counts['zh']}/{request.chinese_count}篇、英文{counts['en']}/{request.english_count}篇；不足部分保持缺口，未用 adjacent 或其他语言补数。"
        else:
            status = "RETRIEVAL_COMPLETE"
            message = f"P1自适应检索完成：中文{counts['zh']}篇、英文{counts['en']}篇；readiness={readiness['tier']}。"

        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        corpus_layers = build_corpus_layers(deduped, lane_family)
        return DiscoveryResult(
            status=status,
            papers=selected,
            analysis_papers=direct[:120],
            adjacent_papers=adjacent[:120],
            search_log=search_log,
            exclusion_log=[
                {"paper_id": trace["paper_id"], "title": trace["title"], "reasons": trace["terminal_reasons"], "terminal_status": trace["terminal_status"]}
                for trace in traces if trace["terminal_status"] != "eligible"
            ],
            shortages=shortages,
            message_to_user=message,
            coverage_audit=coverage,
            provider_statuses=provider_statuses,
            expansion_log=rounds,
            dedupe_log=dedupe_log,
            zero_result_diagnosis={"causes": ([saturation] if saturation != "targets_met" else []), "evidence": [stop_reason]},
            score_config_version=SCORE_CONFIG_VERSION,
            candidate_traces=traces,
            lane_funnels=search_log,
            chinese_coverage={
                "requested": request.chinese_count,
                "selected": counts["zh"],
                "english_substitution_count": 0,
                "metadata_coverage_gap": counts["zh"] < request.chinese_count,
                "licensed_cnki_or_wanfang_configured": False,
            },
            corpus_readiness=readiness,
            source_gate_audit=source_gate_audit,
            retrieval_rounds=rounds,
            coverage_by_lane=coverage_by_lane,
            provider_contribution=provider_contribution,
            saturation_reason=saturation,
            evidence_coverage=readiness.get("evidence_coverage", 0.0),
            retrieval_policy_version=policy_label,
            controller_audit={
                "controller_version": CONTROLLER_VERSION,
                "policy_module_version": V2_POLICY_VERSION,
                "query_expansion_version": QUERY_EXPANSION_VERSION,
                "capabilities": sorted(capabilities),
                "lanes_executed": lanes_executed,
                "stop_reason": stop_reason,
                "duration_ms": elapsed_ms,
                "abstract_enrichment": enrichment_audit,
                "request_knobs": {
                    "target_total_direct": target_total_direct,
                    "desired_readiness": desired_readiness,
                    "max_window_years": max_window_years,
                    "max_retrieval_budget": max_retrieval_budget,
                    "language_policy": language_policy,
                },
                "effective_lane_budget": lane_budget,
                "window_ladder_executed": [5, *ladder],
                "corpus_layers_version": corpus_layers["version"],
            },
            corpus_layers=corpus_layers,
        )
