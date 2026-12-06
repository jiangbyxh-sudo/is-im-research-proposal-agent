"""T08 plan section 15 unit tests for the retrieval v2 ablation ladder.

All tests are offline: OpenAlex/crossref are faked, the real frozen profiles
and journal registry are loaded from the repository, and the flag-off legacy
path is regression-checked alongside the new variant code.
"""
from __future__ import annotations

import json
import os
import unittest
from datetime import date
from pathlib import Path
from urllib.error import HTTPError

IMPLEMENTATION = Path(__file__).resolve().parents[1]
KB_ROOT = IMPLEMENTATION.parent
import sys

if str(IMPLEMENTATION) not in sys.path:
    sys.path.insert(0, str(IMPLEMENTATION))

from candidate_ledger import evaluate_candidate
from corpus_readiness import classify_corpus_readiness
from multi_source_discovery_provider import MultiSourcePaperDiscoveryProvider
from paper_discovery_provider import DiscoveryRequest
from paper_quality import build_journal_index, normalize_record, qualify_source
from query_expansion import build_facet_query_pack
from retrieval_query_plan import (
    build_citation_plan,
    build_direction_query_plans,
    build_global_text_plan,
    build_global_topic_plan,
    compile_openalex_filter,
)
from retrieval_policy_v2 import resolve_policy_version, variant_capabilities

PROFILES_PATH = KB_ROOT / "01_taxonomy/generated/direction_profiles.json"
REGISTRY_PATH = KB_ROOT / "02_journals/generated/journal_registry.json"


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


class AblationPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        cls.profiles = {item["direction_id"]: item for item in cls.payload["profiles"]}
        cls.profile = cls.profiles["platform_governance"]

    def test_global_text_plan_carries_no_source_filter(self):
        plan = build_global_text_plan(self.profile, "platform governance", 5, "G_text_recall")
        compiled = compile_openalex_filter(plan.filters)
        self.assertNotIn("primary_location.source.id", compiled)
        self.assertIn("has_abstract:true", compiled)
        self.assertEqual("none", plan.source_mode)
        self.assertEqual("global_text", plan.query_family)
        self.assertEqual(1, plan.max_pages)

    def test_global_topic_plan_has_topics_but_no_source_filter(self):
        profile = dict(self.profile)
        profile["openalex_routes"] = {
            **profile["openalex_routes"],
            "approved_topic_ids": ["T123"],
            "approved_primary_topic_ids": [],
        }
        plan = build_global_topic_plan(profile, 5)
        self.assertIsNotNone(plan)
        compiled = compile_openalex_filter(plan.filters)
        self.assertIn("topics.id:T123", compiled)
        self.assertNotIn("primary_location.source.id", compiled)

    def test_global_topic_plan_is_none_without_approved_topics(self):
        routes = self.profile["openalex_routes"]
        if routes.get("approved_topic_ids") or routes.get("approved_primary_topic_ids"):
            self.skipTest("profile carries approved topics")
        self.assertIsNone(build_global_topic_plan(self.profile, 5))

    def test_precision_plans_keep_source_filter_and_flag_off_behavior(self):
        from_date, to_date = "2022-01-01", date.today().isoformat()
        plans = build_direction_query_plans(self.profile, from_date, to_date)
        self.assertTrue(plans)
        for plan in plans:
            compiled = compile_openalex_filter(plan.filters)
            self.assertIn("primary_location.source.id", compiled)

    def test_citation_plan_compiles_cites_filter(self):
        plan = build_citation_plan(self.profile, ["https://openalex.org/W123", "W456"], 5)
        compiled = compile_openalex_filter(plan.filters)
        self.assertIn("cites:W123|W456", compiled)
        self.assertEqual("citation", plan.query_family)

    def test_facet_query_pack_is_deterministic_and_bounded(self):
        first = build_facet_query_pack(self.profile)
        second = build_facet_query_pack(self.profile)
        self.assertEqual([item.text for item in first], [item.text for item in second])
        self.assertLessEqual(len(first), 12)
        self.assertTrue(all(item.provenance for item in first))
        for item in first:
            plan = build_global_text_plan(self.profile, item.text, 5, f"G_{item.query_id}")
            self.assertNotIn("primary_location.source.id", compile_openalex_filter(plan.filters))


class VariantResolutionTests(unittest.TestCase):
    def test_flag_off_defaults_to_v0(self):
        os.environ.pop("PROPOSAL_RETRIEVAL_POLICY_V2", None)
        self.assertEqual("v0", resolve_policy_version(""))
        self.assertEqual("v0", resolve_policy_version(None))
        self.assertEqual("v0", resolve_policy_version("v0"))

    def test_explicit_request_version_wins(self):
        os.environ.pop("PROPOSAL_RETRIEVAL_POLICY_V2", None)
        self.assertEqual("v3", resolve_policy_version("v3"))
        os.environ["PROPOSAL_RETRIEVAL_POLICY_V2"] = "1"
        self.assertEqual("v2", resolve_policy_version("v2"))
        self.assertEqual("v5", resolve_policy_version(""))
        os.environ.pop("PROPOSAL_RETRIEVAL_POLICY_V2", None)

    def test_unknown_version_is_rejected(self):
        with self.assertRaises(ValueError):
            resolve_policy_version("v9")

    def test_ladder_is_strict_superset(self):
        previous = variant_capabilities("v0")
        for variant in ("v1", "v2", "v3", "v4", "v5"):
            current = variant_capabilities(variant)
            self.assertTrue(previous < current, variant)
            previous = current


class SourceGatePolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        cls.profiles = {item["direction_id"]: item for item in cls.payload["profiles"]}
        cls.registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        cls.journal_index = build_journal_index(cls.registry)
        cls.profile = cls.profiles["platform_governance"]

    def _unknown_direct_record(self, abstract="digital platform governance rules and ecosystem regulation"):
        raw = {
            "title": "platform governance on digital platform ecosystems",
            "abstract": abstract,
            "authors": ["A"],
            "year": date.today().year,
            "language": "en",
            "source_title": "Unregistered Journal of Everything",
            "source_issns": ["0000-0000"],
            "document_type": "journal-article",
        }
        record = normalize_record(raw, "openalex")
        qualify_source(record, self.journal_index, set(self.profile["journal_pool_ids"]), self.profile)
        self.assertEqual("UNKNOWN", record["source_tier"])
        return record

    def test_hard_gate_sends_unknown_to_manual_review(self):
        record = self._unknown_direct_record()
        decision = evaluate_candidate(
            record, self.profile, self.journal_index,
            date.today().year - 4, date.today().year, {"query": "platform governance"},
        )
        self.assertEqual("manual_review", decision.terminal_status)
        self.assertIn("unknown_source_requires_review", decision.reasons)

    def test_soft_gate_promotes_unknown_direct_with_abstract(self):
        record = self._unknown_direct_record()
        decision = evaluate_candidate(
            record, self.profile, self.journal_index,
            date.today().year - 4, date.today().year, {"query": "platform governance"},
            source_gate_policy="soft",
        )
        self.assertEqual("eligible", decision.terminal_status)
        self.assertIn("unregistered_source", record["risk_flags"])
        self.assertIn("unregistered_source_soft_prior", decision.reasons)

    def test_soft_gate_keeps_unknown_without_abstract_in_manual(self):
        record = self._unknown_direct_record(abstract=None)
        decision = evaluate_candidate(
            record, self.profile, self.journal_index,
            date.today().year - 4, date.today().year, {"query": "platform governance"},
            source_gate_policy="soft",
        )
        # Title-only papers route to manual either via the boundary's
        # title_only_action rule or the soft gate's evidence requirement.
        self.assertEqual("manual_review", decision.terminal_status)
        self.assertNotEqual("eligible", decision.terminal_status)

    def test_retracted_paper_rejected_under_both_policies(self):
        for policy in ("hard", "soft"):
            record = self._unknown_direct_record()
            record["integrity_status"] = "retracted"
            decision = evaluate_candidate(
                record, self.profile, self.journal_index,
                date.today().year - 4, date.today().year, {"query": "platform governance"},
                source_gate_policy=policy,
            )
            self.assertEqual("gate_reject", decision.terminal_status, policy)

    def test_registered_journal_record_unchanged_by_soft_gate(self):
        pools = set(self.profile["source_policy"]["tier_a_pool_ids"])
        journal = next(
            item for item in self.registry["journals"]
            if pools.intersection(item["pool_ids"]) and item.get("issns")
            and item["language"] == "en" and item.get("default_eligible", True)
        )
        raw = {
            "title": "platform governance on digital platform ecosystems",
            "abstract": "digital platform governance rules and ecosystem regulation",
            "authors": ["A"], "year": date.today().year, "language": "en",
            "source_title": journal["canonical_title"], "source_issns": journal["issns"],
            "document_type": "journal-article",
        }
        for policy in ("hard", "soft"):
            record = normalize_record(raw, "openalex")
            decision = evaluate_candidate(
                record, self.profile, self.journal_index,
                date.today().year - 4, date.today().year, {"query": "platform governance"},
                source_gate_policy=policy,
            )
            self.assertIn(decision.terminal_status, {"eligible", "adjacent"}, policy)
            self.assertNotIn("unregistered_source", record.get("risk_flags") or [])


class CorpusReadinessTests(unittest.TestCase):
    def test_thresholds_and_clusters(self):
        self.assertEqual("formal", classify_corpus_readiness(30, 20).tier)
        self.assertEqual("degraded", classify_corpus_readiness(29, 20).tier)
        self.assertEqual("degraded", classify_corpus_readiness(18, 12).tier)
        self.assertEqual("exploratory", classify_corpus_readiness(17, 12).tier)
        self.assertEqual("exploratory", classify_corpus_readiness(10, 8).tier)
        self.assertEqual("insufficient", classify_corpus_readiness(9, 8).tier)
        self.assertEqual("insufficient", classify_corpus_readiness(35, 7).tier)
        readiness = classify_corpus_readiness(35, 7)
        self.assertIn("missing_abstracts", readiness.limiting_factors)
        self.assertIn("evidence_below_formal", readiness.limiting_factors)
        self.assertFalse(readiness.generates_any_gap)

    def test_gap_generation_flags(self):
        self.assertTrue(classify_corpus_readiness(30, 20).generates_formal_gaps)
        self.assertTrue(classify_corpus_readiness(18, 12).generates_provisional_gaps)
        self.assertFalse(classify_corpus_readiness(18, 12).generates_formal_gaps)
        self.assertFalse(classify_corpus_readiness(5, 3).generates_any_gap)


class EnrichmentTests(unittest.TestCase):
    def test_enrichment_fills_only_missing_abstracts_with_provenance(self):
        from abstract_enrichment import enrich_missing_abstracts

        class FillTransport:
            def get(self, endpoint, params):
                self.last_params = params
                return {
                    "meta": {"count": 1},
                    "results": [{
                        "id": "https://openalex.org/W9",
                        "abstract_inverted_index": {"recovered": [0], "abstract": [1]},
                    }],
                }, {"http_status": 200}

        transport = FillTransport()
        missing = {"paper_id": "paper_missing", "doi": "10.1/missing", "title": "Missing Paper"}
        present = {"paper_id": "paper_kept", "doi": "10.1/kept", "title": "Kept Paper", "abstract": "original abstract"}
        audit = enrich_missing_abstracts([present, missing], transport)
        self.assertEqual("original abstract", present["abstract"])
        self.assertEqual("recovered abstract", missing["abstract"])
        self.assertEqual("openalex", missing["abstract_provenance"]["provider"])
        self.assertEqual("doi", missing["abstract_provenance"]["via"])
        self.assertEqual(1, audit["filled"])
        self.assertEqual(0, audit["unfilled"])

    def test_enrichment_never_fabricates_on_failure(self):
        from abstract_enrichment import enrich_missing_abstracts

        class EmptyTransport:
            def get(self, endpoint, params):
                return {"meta": {"count": 0}, "results": []}, {"http_status": 200}

        record = {"paper_id": "paper_x", "doi": "10.1/x", "title": "X"}
        audit = enrich_missing_abstracts([record], EmptyTransport())
        self.assertIsNone(record.get("abstract"))
        self.assertEqual(0, audit["filled"])


class ControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles_payload = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        cls.profiles = {item["direction_id"]: item for item in cls.profiles_payload["profiles"]}
        cls.profile = cls.profiles["platform_governance"]

    def _direct_records(self, count, abstract=True):
        records = []
        for index in range(count):
            records.append({
                "external_id": f"https://openalex.org/W{index}",
                "title": f"platform governance of digital platform ecosystems study {index}",
                "abstract": "digital platform governance rules ecosystem regulation complementor" if abstract else None,
                "authors": ["A"],
                "year": date.today().year,
                "language": "en",
                "source_title": "Unregistered Journal of Everything",
                "source_issns": ["0000-0000"],
                "document_type": "journal-article",
                "citation_count": 10,
            })
        return records

    def _provider(self, records):
        return MultiSourcePaperDiscoveryProvider(
            PROFILES_PATH, REGISTRY_PATH,
            openalex=FakeOpenAlex(records),
            crossref=EmptyCrossref(),
            enable_optional=False,
        )

    def test_v2_soft_gate_path_reaches_formal_and_stops(self):
        provider = self._provider(self._direct_records(40))
        result = provider.discover(DiscoveryRequest(
            selected_direction_id="platform_governance",
            research_direction=self.profile["labels"]["en"],
            fine_grained_question=None,
            chinese_count=10,
            english_count=45,
            journal_pool_ids=tuple(self.profile["journal_pool_ids"]),
            retrieval_policy_version="v2",
        ))
        self.assertIn(result.status, {"RETRIEVAL_COMPLETE", "RETRIEVAL_PARTIAL"})
        self.assertEqual("formal", result.corpus_readiness["tier"])
        self.assertGreaterEqual(len(result.papers), 30)
        self.assertTrue(result.source_gate_audit["soft_recovered_eligible"] > 0)
        self.assertEqual("soft", result.source_gate_audit["policy"])
        self.assertTrue(result.retrieval_rounds)
        # Step-③ contract: the explicit ladder variant labels the result; the
        # module version lives in the controller audit.
        self.assertEqual("v2", result.retrieval_policy_version)
        self.assertIn("p1-retrieval-policy-v2", result.controller_audit["policy_module_version"])

    def test_v1_keeps_hard_gate_but_reports_unknown_loss(self):
        provider = self._provider(self._direct_records(40))
        result = provider.discover(DiscoveryRequest(
            selected_direction_id="platform_governance",
            research_direction=self.profile["labels"]["en"],
            fine_grained_question=None,
            chinese_count=10,
            english_count=45,
            journal_pool_ids=tuple(self.profile["journal_pool_ids"]),
            retrieval_policy_version="v1",
        ))
        self.assertEqual("hard", result.source_gate_audit["policy"])
        self.assertEqual(0, result.source_gate_audit["soft_recovered_eligible"])
        # Unknown-source direct papers stay manual_review under v1.
        self.assertTrue(result.coverage_audit["manual_review_count"] > 0)

    def test_flag_off_without_version_runs_legacy_path(self):
        os.environ.pop("PROPOSAL_RETRIEVAL_POLICY_V2", None)
        provider = self._provider(self._direct_records(40))
        result = provider.discover(DiscoveryRequest(
            selected_direction_id="platform_governance",
            research_direction=self.profile["labels"]["en"],
            fine_grained_question=None,
            chinese_count=10,
            english_count=45,
            journal_pool_ids=tuple(self.profile["journal_pool_ids"]),
        ))
        # Legacy result carries no v2 audit payload.
        self.assertEqual("", result.retrieval_policy_version)
        self.assertEqual({}, result.controller_audit)
        self.assertIn("eligible_count", result.coverage_audit or {})

    def test_invalid_version_returns_invalid_request(self):
        provider = self._provider([])
        result = provider.discover(DiscoveryRequest(
            selected_direction_id="platform_governance",
            research_direction=self.profile["labels"]["en"],
            fine_grained_question=None,
            journal_pool_ids=(),
            retrieval_policy_version="v9",
        ))
        self.assertEqual("INVALID_REQUEST", result.status)


if __name__ == "__main__":
    unittest.main()
