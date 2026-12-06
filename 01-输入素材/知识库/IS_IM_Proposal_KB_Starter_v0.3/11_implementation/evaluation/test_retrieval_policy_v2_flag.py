"""T08 step-③ tests: feature flag dual-state, production capability set,
request knobs, readiness-aware clustering gates, and gap confidence labels.

All offline: OpenAlex/crossref are faked, frozen profiles and the journal
registry load from the repository, and every flag-off case asserts the legacy
path is untouched.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import date
from pathlib import Path

IMPLEMENTATION = Path(__file__).resolve().parents[1]
KB_ROOT = IMPLEMENTATION.parent
if str(IMPLEMENTATION) not in sys.path:
    sys.path.insert(0, str(IMPLEMENTATION))

from multi_source_discovery_provider import MultiSourcePaperDiscoveryProvider
from paper_discovery_provider import DiscoveryRequest
from corpus_layers import build_corpus_layers
from research_synthesis_provider import DeepSeekResearchSynthesisProvider, SynthesisRequest
from retrieval_policy_v2 import (
    EXPANSION_CAPABILITIES,
    EXPANSION_FLAG_ENV,
    FEATURE_FLAG_ENV,
    PRODUCTION_BASE_CAPABILITIES,
    default_policy_version,
    is_v2_enabled,
    production_capabilities,
    production_policy_version,
    resolve_policy_version,
)
from stable_subdirection_clustering import (
    P2ClusterConfig,
    build_corpus_snapshot,
    deterministic_average_linkage,
)

PROFILES_PATH = KB_ROOT / "01_taxonomy/generated/direction_profiles.json"
REGISTRY_PATH = KB_ROOT / "02_journals/generated/journal_registry.json"

FLAG_ENVS = (FEATURE_FLAG_ENV, EXPANSION_FLAG_ENV)


class FlagSandbox(unittest.TestCase):
    """Save/restore both feature-flag env vars around every test."""

    def setUp(self):
        self._saved = {name: os.environ.get(name) for name in FLAG_ENVS}
        for name in FLAG_ENVS:
            os.environ.pop(name, None)

    def tearDown(self):
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class FakeTransport:
    def get(self, endpoint, params):
        return {"meta": {"count": 0}, "results": []}, {"http_status": 200}


class FakeOpenAlex:
    def __init__(self, records):
        self.records = records
        self.calls = []

    @property
    def transport(self):
        return FakeTransport()

    def search(self, plan):
        self.calls.append(plan)
        records = [{**item, "query_lane_ids": [plan.lane_id]} for item in self.records]
        return records, {"provider": "openalex", "status": "ok", "lane_id": plan.lane_id, "returned_rows": len(records)}


class EmptyCrossref:
    def discover(self, request):
        from paper_discovery_provider import DiscoveryResult

        return DiscoveryResult(status="DYNAMIC_RETRIEVAL_UNAVAILABLE")


def direct_records(count, abstract=True, language="en"):
    records = []
    for index in range(count):
        records.append({
            "external_id": f"https://openalex.org/W{index}",
            "title": f"platform governance of digital platform ecosystems study {index}",
            "abstract": "digital platform governance rules ecosystem regulation complementor" if abstract else None,
            "authors": ["A"],
            "year": date.today().year,
            "language": language,
            "source_title": "Unregistered Journal of Everything",
            "source_issns": ["0000-0000"],
            "document_type": "journal-article",
            "citation_count": 10,
        })
    return records


def synthetic_papers(count_per_group: int, groups: int, abstract_every: int = 2) -> list[dict]:
    vocab = [
        "platform governance regulation openness",
        "algorithm recommendation personalization consumer",
        "trust artificial intelligence transparency human",
        "knowledge sharing community collaboration wiki",
        "privacy disclosure concern personal data",
    ]
    papers = []
    pid = 0
    for terms in vocab[:groups]:
        for index in range(count_per_group):
            pid += 1
            papers.append({
                "paper_id": f"P{pid:03d}",
                "title": f"{terms.split()[0]} study {index} on {terms}",
                "abstract": f"We examine {terms} in organizational context {index}." if pid % abstract_every != 0 else "",
                "journal": "Test Journal",
                "year": 2024,
                "doi": f"10.0/synth.{pid}",
                "relevance_tier": "direct",
                "terminal_status": "eligible",
            })
    return papers


def snapshot_for(papers: list[dict], gate_passed: bool = True) -> dict:
    return build_corpus_snapshot(
        direction_id="topic_ai_enabled_information_systems",
        papers=papers,
        data_cutoff_date="2026-08-30",
        direction_profile_version="1.2.0-p1-retrieval",
        retrieval_version="p1-query-plan-1.0.0",
        score_version="p1-directness-reranker-2.1.0",
        p1_precision_gate_passed=gate_passed,
    )


class ProductionCapabilityTests(FlagSandbox):
    def test_flag_off_keeps_v0_default(self):
        self.assertFalse(is_v2_enabled())
        self.assertEqual("v0", default_policy_version())
        self.assertEqual("v0", resolve_policy_version(None))

    def test_flag_on_default_is_v5_gate_but_production_capabilities(self):
        os.environ[FEATURE_FLAG_ENV] = "1"
        self.assertEqual("v5", default_policy_version())
        self.assertEqual(PRODUCTION_BASE_CAPABILITIES, production_capabilities())
        self.assertEqual("v2-prod", production_policy_version())
        # The v4-only layers stay off by default (ablation: no readiness gain).
        self.assertFalse(EXPANSION_CAPABILITIES & production_capabilities())

    def test_expansion_subflag_adds_v4_layers(self):
        os.environ[FEATURE_FLAG_ENV] = "1"
        os.environ[EXPANSION_FLAG_ENV] = "1"
        self.assertEqual(PRODUCTION_BASE_CAPABILITIES | EXPANSION_CAPABILITIES, production_capabilities())
        self.assertEqual("v2-prod+expansion", production_policy_version())

    def test_explicit_ladder_versions_stay_frozen(self):
        os.environ[FEATURE_FLAG_ENV] = "1"
        os.environ[EXPANSION_FLAG_ENV] = "1"
        # Explicit v5 keeps the frozen ladder (with expansion layers) so the
        # ablation stays reproducible regardless of the production default.
        from retrieval_policy_v2 import variant_capabilities

        self.assertTrue(EXPANSION_CAPABILITIES <= variant_capabilities("v5"))
        self.assertEqual(frozenset(), variant_capabilities("v0"))


class ProviderRoutingTests(FlagSandbox):
    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        cls.profile = {item["direction_id"]: item for item in cls.payload["profiles"]}["platform_governance"]

    def _provider(self, records):
        return MultiSourcePaperDiscoveryProvider(
            PROFILES_PATH, REGISTRY_PATH,
            openalex=FakeOpenAlex(records),
            crossref=EmptyCrossref(),
            enable_optional=False,
        )

    def _request(self, **overrides):
        base = dict(
            selected_direction_id="platform_governance",
            research_direction=self.profile["labels"]["en"],
            fine_grained_question=None,
            chinese_count=10,
            english_count=45,
            journal_pool_ids=tuple(self.profile["journal_pool_ids"]),
        )
        base.update(overrides)
        return DiscoveryRequest(**base)

    def test_flag_on_default_uses_production_capabilities(self):
        os.environ[FEATURE_FLAG_ENV] = "1"
        result = self._provider(direct_records(40)).discover(self._request())
        self.assertEqual("v2-prod", result.retrieval_policy_version)
        caps = set(result.controller_audit["capabilities"])
        self.assertIn("facet_expansion", caps)
        self.assertNotIn("citation_expansion", caps)
        self.assertNotIn("abstract_enrichment", caps)

    def test_flag_on_expansion_subflag_enables_v4_layers(self):
        os.environ[FEATURE_FLAG_ENV] = "1"
        os.environ[EXPANSION_FLAG_ENV] = "1"
        result = self._provider(direct_records(40)).discover(self._request())
        self.assertEqual("v2-prod+expansion", result.retrieval_policy_version)
        caps = set(result.controller_audit["capabilities"])
        self.assertIn("citation_expansion", caps)
        self.assertIn("abstract_enrichment", caps)

    def test_explicit_v5_wins_over_production_default(self):
        os.environ[FEATURE_FLAG_ENV] = "1"
        result = self._provider(direct_records(40)).discover(self._request(retrieval_policy_version="v5"))
        self.assertEqual("v5", result.retrieval_policy_version)
        self.assertIn("citation_expansion", set(result.controller_audit["capabilities"]))

    def test_explicit_v0_under_flag_on_keeps_legacy_path(self):
        os.environ[FEATURE_FLAG_ENV] = "1"
        result = self._provider(direct_records(40)).discover(self._request(retrieval_policy_version="v0"))
        self.assertEqual("", result.retrieval_policy_version)
        self.assertEqual({}, result.controller_audit)
        self.assertIn("eligible_count", result.coverage_audit or {})

    def test_flag_off_default_keeps_legacy_path(self):
        result = self._provider(direct_records(40)).discover(self._request())
        self.assertEqual("", result.retrieval_policy_version)
        self.assertEqual({}, result.controller_audit)


class ControllerKnobTests(FlagSandbox):
    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        cls.profile = {item["direction_id"]: item for item in cls.payload["profiles"]}["platform_governance"]

    def _provider(self, records):
        return MultiSourcePaperDiscoveryProvider(
            PROFILES_PATH, REGISTRY_PATH,
            openalex=FakeOpenAlex(records),
            crossref=EmptyCrossref(),
            enable_optional=False,
        )

    def _request(self, **overrides):
        base = dict(
            selected_direction_id="platform_governance",
            research_direction=self.profile["labels"]["en"],
            fine_grained_question=None,
            chinese_count=10,
            english_count=45,
            journal_pool_ids=tuple(self.profile["journal_pool_ids"]),
            retrieval_policy_version="v2",
        )
        base.update(overrides)
        return DiscoveryRequest(**base)

    def test_knobs_are_recorded_in_audit(self):
        result = self._provider(direct_records(40)).discover(self._request(
            target_total_direct=40,
            desired_readiness="formal",
            max_window_years=10,
            max_retrieval_budget=24,
            language_policy="balanced",
        ))
        knobs = result.controller_audit["request_knobs"]
        self.assertEqual(40, knobs["target_total_direct"])
        self.assertEqual("formal", knobs["desired_readiness"])
        self.assertEqual(10, knobs["max_window_years"])
        self.assertEqual("balanced", knobs["language_policy"])
        ladder = result.controller_audit["window_ladder_executed"]
        # The fake corpus reaches formal at window 5, so the ladder stops
        # early; what matters is that every executed window respects the cap.
        self.assertEqual(5, ladder[0])
        self.assertTrue(all(window <= 10 for window in ladder))

    def test_max_window_caps_ladder(self):
        result = self._provider(direct_records(40)).discover(self._request(max_window_years=5))
        self.assertEqual([5], result.controller_audit["window_ladder_executed"])

    def test_lane_budget_caps_execution(self):
        result = self._provider(direct_records(40)).discover(self._request(max_retrieval_budget=4))
        self.assertEqual(4, result.controller_audit["effective_lane_budget"])
        self.assertLessEqual(result.controller_audit["lanes_executed"], 4)

    def test_desired_readiness_degraded_stops_earlier_than_formal(self):
        provider = self._provider(direct_records(40))
        formal = provider.discover(self._request(desired_readiness="formal"))
        degraded = provider.discover(self._request(desired_readiness="degraded"))
        self.assertLessEqual(
            len(degraded.retrieval_rounds), len(formal.retrieval_rounds),
            "aiming at degraded must not run more rounds than aiming at formal",
        )
        self.assertLessEqual(
            degraded.controller_audit["lanes_executed"], formal.controller_audit["lanes_executed"]
        )

    def test_language_policy_en_first_orders_english_first(self):
        os.environ[FEATURE_FLAG_ENV] = "1"
        records = direct_records(25) + direct_records(10, language="zh")
        result = self._provider(records).discover(self._request(language_policy="en_first"))
        languages = [paper.get("language") for paper in result.papers]
        first_zh = languages.index("zh") if "zh" in languages else len(languages)
        self.assertEqual(len([lang for lang in languages if lang == "en"]), first_zh)


class ReadinessClusteringTests(unittest.TestCase):
    def test_exploratory_readiness_unlocks_tier_gates(self):
        papers = synthetic_papers(6, 2)  # 12 papers, ~6 abstracts
        snapshot = snapshot_for(papers)
        legacy = deterministic_average_linkage(snapshot, P2ClusterConfig())
        self.assertEqual("SYNTHESIS_INSUFFICIENT_EVIDENCE", legacy["status"])
        readiness = {"tier": "exploratory", "version": "corpus-readiness-1.0.0"}
        tiered = deterministic_average_linkage(snapshot, P2ClusterConfig(), readiness=readiness)
        self.assertEqual("P2_CLUSTERING_DEGRADED", tiered["status"])
        self.assertLessEqual(tiered["honest_target"], 2)
        self.assertGreaterEqual(tiered["honest_target"], 1)
        self.assertEqual("exploratory", tiered["readiness_tier"])

    def test_degraded_readiness_caps_target_at_three(self):
        papers = synthetic_papers(6, 4)  # 24 papers
        snapshot = snapshot_for(papers)
        readiness = {"tier": "degraded", "version": "corpus-readiness-1.0.0"}
        tiered = deterministic_average_linkage(snapshot, P2ClusterConfig(), readiness=readiness)
        self.assertIn(tiered["status"], {"P2_CLUSTERING_DEGRADED", "P2_CLUSTERING_COMPLETE"})
        self.assertLessEqual(tiered["honest_target"], 3)

    def test_insufficient_readiness_stays_blocked(self):
        papers = synthetic_papers(2, 2)  # 4 papers
        snapshot = snapshot_for(papers)
        readiness = {"tier": "insufficient", "version": "corpus-readiness-1.0.0"}
        tiered = deterministic_average_linkage(snapshot, P2ClusterConfig(), readiness=readiness)
        self.assertEqual("SYNTHESIS_INSUFFICIENT_EVIDENCE", tiered["status"])
        self.assertEqual([], tiered["clusters"])

    def test_readiness_changes_cache_key(self):
        papers = synthetic_papers(6, 5)
        snapshot = snapshot_for(papers)
        legacy = deterministic_average_linkage(snapshot, P2ClusterConfig())
        tiered = deterministic_average_linkage(
            snapshot, P2ClusterConfig(), readiness={"tier": "formal", "version": "corpus-readiness-1.0.0"}
        )
        self.assertNotEqual(legacy["cache_key"], tiered["cache_key"])

    def test_legacy_call_without_readiness_is_unchanged(self):
        papers = synthetic_papers(6, 5, abstract_every=999)  # 30 papers, 30 abstracts
        snapshot = snapshot_for(papers)
        result = deterministic_average_linkage(snapshot, P2ClusterConfig())
        self.assertEqual("P2_CLUSTERING_COMPLETE", result["status"])
        self.assertEqual(5, result["honest_target"])
        self.assertEqual("", result["readiness_tier"])


class FakeNamingProvider:
    def name_clusters(self, request):
        named = [
            {**cluster, "name_zh": f"方向{index}", "name_en": f"Direction {index}"}
            for index, cluster in enumerate(request.clusters, start=1)
        ]
        return named, {"prompt_version": "fake", "selected": len(named)}


class GapConfidenceLabelTests(FlagSandbox):
    def _provider(self):
        provider = DeepSeekResearchSynthesisProvider(
            client=None,
            naming_provider=FakeNamingProvider(),
            fallback_naming_provider=FakeNamingProvider(),
            stability_self_check_runs=1,
        )
        provider._generate_formal_gaps = lambda request, snapshot, named: (
            [{"gap_id": "g1", "statement": "x"}], {"claims": []}, {"version": "test"}
        )
        return provider

    def _request(self, readiness):
        return SynthesisRequest(
            research_direction="AI-enabled information systems",
            fine_grained_question=None,
            derived_path="top_five_subdirections",
            papers=tuple(synthetic_papers(6, 5)),
            p1_precision_gate_passed=True,
            data_cutoff_date="2026-08-30",
            corpus_readiness=dict(readiness or {}),
        )

    def test_degraded_readiness_labels_gaps_provisional(self):
        readiness = {
            "tier": "degraded", "version": "corpus-readiness-1.0.0",
            "direct_count": 24, "evidence_count": 18, "recommended_cluster_count": 3,
            "limiting_factors": [],
        }
        result = self._provider().synthesize(self._request(readiness))
        self.assertIn(result.status, {"SYNTHESIS_COMPLETE", "SYNTHESIS_PARTIAL"})
        self.assertEqual("provisional", result.gap_candidates[0]["confidence"])
        self.assertEqual("degraded", result.gap_candidates[0]["corpus_readiness_tier"])
        self.assertEqual("degraded", result.audit["corpus_readiness"]["tier"])
        self.assertTrue(any("provisional" in item or "置信度" in item for item in result.limitations))

    def test_formal_readiness_labels_gaps_formal(self):
        readiness = {
            "tier": "formal", "version": "corpus-readiness-1.0.0",
            "direct_count": 30, "evidence_count": 25, "recommended_cluster_count": 5,
            "limiting_factors": [],
        }
        result = self._provider().synthesize(self._request(readiness))
        self.assertEqual("formal", result.gap_candidates[0]["confidence"])
        self.assertFalse(any("置信度" in item for item in result.limitations))

    def test_legacy_request_without_readiness_keeps_gap_shape(self):
        result = self._provider().synthesize(self._request(None))
        self.assertNotIn("confidence", result.gap_candidates[0])
        self.assertNotIn("corpus_readiness", result.audit)


class CorpusLayerTests(FlagSandbox):
    """Plan section 9: three corpus layers, membership rules fixed."""

    @staticmethod
    def _record(paper_id, relevance, terminal, abstract="x", source_tier="A", lanes=("P1",)):
        return {
            "paper_id": paper_id,
            "relevance_tier": relevance,
            "terminal_status": terminal,
            "abstract": abstract,
            "source_tier": source_tier,
            "query_lane_ids": list(lanes),
        }

    def test_layer_membership_rules(self):
        records = [
            self._record("direct_known", "direct", "eligible", source_tier="A"),
            self._record("direct_unknown", "direct", "eligible", source_tier="UNKNOWN"),
            self._record("title_only", "direct", "eligible", abstract=None),  # plan test #8
            self._record("adjacent", "adjacent", "eligible"),
            self._record("manual_unknown", "direct", "manual_review", source_tier="UNKNOWN"),
            self._record("rejected", "direct", "gate_reject"),
            self._record("boundary_reject", "reject", "boundary"),
        ]
        layers = build_corpus_layers(records)
        self.assertTrue(layers["invariants"]["evidence_subset_of_discovery"])
        self.assertTrue(layers["invariants"]["high_confidence_subset_of_evidence"])
        # Discovery: everything not hard-rejected (incl. title-only, manual, adjacent).
        self.assertEqual(
            {"direct_known", "direct_unknown", "title_only", "adjacent", "manual_unknown"},
            set(layers["discovery"]["paper_ids"]),
        )
        # Evidence: direct + eligible + usable abstract only; title-only and
        # manual-review papers can never support formal gaps.
        self.assertEqual({"direct_known", "direct_unknown"}, set(layers["evidence"]["paper_ids"]))
        # High confidence: evidence members from registered tiers only.
        self.assertEqual({"direct_known"}, set(layers["high_confidence"]["paper_ids"]))

    def test_citation_derived_count_uses_lane_family(self):
        records = [
            self._record("cited", "direct", "eligible", lanes=("C1", "P1")),
            self._record("plain", "direct", "eligible", lanes=("P1",)),
        ]
        layers = build_corpus_layers(records, lane_family={"C1": "citation", "P1": "precision"})
        self.assertEqual(1, layers["citation_derived_count"])

    def test_controller_run_returns_corpus_layers(self):
        payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        profile = {item["direction_id"]: item for item in payload["profiles"]}["platform_governance"]
        provider = MultiSourcePaperDiscoveryProvider(
            PROFILES_PATH, REGISTRY_PATH,
            openalex=FakeOpenAlex(direct_records(40)),
            crossref=EmptyCrossref(),
            enable_optional=False,
        )
        result = provider.discover(DiscoveryRequest(
            selected_direction_id="platform_governance",
            research_direction=profile["labels"]["en"],
            fine_grained_question=None,
            chinese_count=10,
            english_count=45,
            journal_pool_ids=tuple(profile["journal_pool_ids"]),
            retrieval_policy_version="v2",
        ))
        self.assertEqual("corpus-layers-1.0.0", result.corpus_layers["version"])
        self.assertGreaterEqual(result.corpus_layers["discovery"]["count"], 40)
        self.assertGreaterEqual(result.corpus_layers["evidence"]["count"], 30)
        # Fake sources are unregistered journals: evidence yes, high confidence no.
        self.assertEqual(0, result.corpus_layers["high_confidence"]["count"])
        self.assertTrue(result.corpus_layers["invariants"]["evidence_subset_of_discovery"])

    def test_legacy_path_has_empty_corpus_layers(self):
        provider = MultiSourcePaperDiscoveryProvider(
            PROFILES_PATH, REGISTRY_PATH,
            openalex=FakeOpenAlex(direct_records(40)),
            crossref=EmptyCrossref(),
            enable_optional=False,
        )
        payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        profile = {item["direction_id"]: item for item in payload["profiles"]}["platform_governance"]
        result = provider.discover(DiscoveryRequest(
            selected_direction_id="platform_governance",
            research_direction=profile["labels"]["en"],
            fine_grained_question=None,
            journal_pool_ids=tuple(profile["journal_pool_ids"]),
        ))
        self.assertEqual({}, result.corpus_layers)


class RoundAuditTests(FlagSandbox):
    """Plan section 7: per-round new_records_by_lane / lanes_started / elapsed_ms."""

    def _run(self):
        payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        profile = {item["direction_id"]: item for item in payload["profiles"]}["platform_governance"]
        provider = MultiSourcePaperDiscoveryProvider(
            PROFILES_PATH, REGISTRY_PATH,
            openalex=FakeOpenAlex(direct_records(40)),
            crossref=EmptyCrossref(),
            enable_optional=False,
        )
        return provider.discover(DiscoveryRequest(
            selected_direction_id="platform_governance",
            research_direction=profile["labels"]["en"],
            fine_grained_question=None,
            chinese_count=10,
            english_count=45,
            journal_pool_ids=tuple(profile["journal_pool_ids"]),
            retrieval_policy_version="v2",
        ))

    def test_rounds_carry_audit_fields(self):
        result = self._run()
        self.assertTrue(result.retrieval_rounds)
        for round_info in result.retrieval_rounds:
            self.assertIn("new_records_by_lane", round_info)
            self.assertIn("lanes_started", round_info)
            self.assertIn("elapsed_ms", round_info)
            self.assertGreaterEqual(round_info["lanes_started"], 0)
            self.assertGreaterEqual(round_info["elapsed_ms"], 0.0)
        first = result.retrieval_rounds[0]
        self.assertTrue(first["new_records_by_lane"], "round 1 must attribute new records to lanes")
        self.assertGreater(first["lanes_started"], 0)


class HardRejectAndChineseTests(FlagSandbox):
    """Plan section 8 blacklist enforcement + Lane G zero-Chinese completion."""

    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        cls.base_profile = {item["direction_id"]: item for item in cls.payload["profiles"]}["platform_governance"]

    def test_blacklisted_source_rejected_under_both_policies(self):
        import copy

        from candidate_ledger import evaluate_candidate
        from paper_quality import build_journal_index, normalize_record, qualify_source

        profile = copy.deepcopy(self.base_profile)
        profile.setdefault("source_policy", {})["blacklist"] = ["unregistered journal of everything"]
        registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        journal_index = build_journal_index(registry)
        for policy in ("hard", "soft"):
            raw = direct_records(1)[0]
            record = normalize_record(
                {key: value for key, value in raw.items()}, "openalex"
            )
            qualify_source(record, journal_index, set(profile.get("journal_pool_ids", [])), profile)
            decision = evaluate_candidate(
                record, profile, journal_index,
                date.today().year - 4, date.today().year, {"query": "platform governance"},
                source_gate_policy=policy,
            )
            self.assertEqual("gate_reject", decision.terminal_status, policy)
            self.assertIn("blacklisted_source", decision.reasons)

    def test_zero_chinese_completes_when_readiness_met(self):
        payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        profile = {item["direction_id"]: item for item in payload["profiles"]}["platform_governance"]
        provider = MultiSourcePaperDiscoveryProvider(
            PROFILES_PATH, REGISTRY_PATH,
            openalex=FakeOpenAlex(direct_records(40)),  # English corpus only
            crossref=EmptyCrossref(),
            enable_optional=False,
        )
        result = provider.discover(DiscoveryRequest(
            selected_direction_id="platform_governance",
            research_direction=profile["labels"]["en"],
            fine_grained_question=None,
            chinese_count=10,
            english_count=45,
            journal_pool_ids=tuple(profile["journal_pool_ids"]),
            retrieval_policy_version="v2",
        ))
        # Formal readiness with zero Chinese papers: flow completes, the zh
        # shortage is reported honestly, and no extra rounds run just for zh.
        self.assertEqual("formal", result.corpus_readiness["tier"])
        self.assertEqual(10, result.shortages["zh"])
        self.assertEqual(1, len(result.retrieval_rounds))
        self.assertEqual(0, result.chinese_coverage["selected"])


if __name__ == "__main__":
    unittest.main()
