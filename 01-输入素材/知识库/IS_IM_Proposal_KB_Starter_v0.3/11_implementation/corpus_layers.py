"""T08 plan section 9: three deterministic corpus layers.

Pure partition of the evaluated candidate pool.  Counts and sorted paper-id
lists only -- the API never returns full records from here (plan section 9).

Layers (membership rules are fixed and testable):

- DiscoveryCorpus   every deduplicated record that was not hard-rejected
                    (direct + adjacent + title-only relevant + unregistered
                    source + citation-derived).  Term discovery and citation
                    expansion may read this layer.
- EvidenceCorpus    direct relevance AND terminal eligible AND a usable
                    original abstract.  Clustering, evidence matrix and gap
                    generation draw from this layer.
- HighConfidenceCorpus  EvidenceCorpus members from Tier A/B sources.
                    UNKNOWN-tier sources stay in Evidence with their risk
                    flag; they are never silently promoted.

Nothing in this module mutates records or changes retrieval behavior.
"""
from __future__ import annotations

CORPUS_LAYERS_VERSION = "corpus-layers-1.0.0"


def _layer(count_ids: list[str]) -> dict:
    return {"count": len(count_ids), "paper_ids": sorted(count_ids)}


def build_corpus_layers(deduped_records: list[dict], lane_family: dict[str, str] | None = None) -> dict:
    """Partition evaluated deduplicated records into the three layers.

    Records are expected to carry the fields the candidate ledger sets during
    evaluation: paper_id, relevance_tier, terminal_status, source_tier,
    abstract, query_lane_ids.
    """
    lane_family = lane_family or {}
    discovery_ids: list[str] = []
    evidence_ids: list[str] = []
    high_confidence_ids: list[str] = []
    citation_derived_count = 0

    for record in deduped_records:
        relevance = record.get("relevance_tier")
        terminal = record.get("terminal_status")
        if terminal == "gate_reject" or relevance in {"reject", None}:
            continue
        discovery_ids.append(record["paper_id"])
        if any(lane_family.get(lane) == "citation" for lane in record.get("query_lane_ids", [])):
            citation_derived_count += 1
        if relevance == "direct" and terminal == "eligible" and record.get("abstract"):
            evidence_ids.append(record["paper_id"])
            if record.get("source_tier") in {"A", "B"}:
                high_confidence_ids.append(record["paper_id"])

    evidence_set = set(evidence_ids)
    return {
        "version": CORPUS_LAYERS_VERSION,
        "discovery": _layer(discovery_ids),
        "evidence": _layer(evidence_ids),
        "high_confidence": _layer(high_confidence_ids),
        "citation_derived_count": citation_derived_count,
        # Invariants, so drift is caught by tests instead of reviewers.
        "invariants": {
            "evidence_subset_of_discovery": evidence_set.issubset(set(discovery_ids)),
            "high_confidence_subset_of_evidence": set(high_confidence_ids).issubset(evidence_set),
        },
    }
