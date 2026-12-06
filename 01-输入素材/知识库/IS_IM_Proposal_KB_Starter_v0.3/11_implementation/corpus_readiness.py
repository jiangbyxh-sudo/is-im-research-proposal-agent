"""T08 shared corpus readiness (plan section 11).

One classification function used by P1 retrieval, P2 clustering and the API so
the thresholds can never drift apart again:

Formal        direct >= 30 and evidence >= 20   cluster target 3-5
Degraded      direct >= 18 and evidence >= 12   cluster target 2-3
Exploratory   direct >= 10 and evidence >= 8    cluster target 1-2
Insufficient  below all of the above            no clusters, no formal gaps

`evidence` counts papers with a usable original abstract.  Adjacent and
title-only papers never count toward these thresholds.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

READINESS_VERSION = "corpus-readiness-1.0.0"
TIER_ORDER = {"formal": 0, "degraded": 1, "exploratory": 2, "insufficient": 3}

FORMAL_MIN_DIRECT = 30
FORMAL_MIN_EVIDENCE = 20
DEGRADED_MIN_DIRECT = 18
DEGRADED_MIN_EVIDENCE = 12
EXPLORATORY_MIN_DIRECT = 10
EXPLORATORY_MIN_EVIDENCE = 8


@dataclass(frozen=True)
class CorpusReadiness:
    tier: str
    recommended_cluster_count: int
    limiting_factors: list[str]
    direct_count: int
    evidence_count: int
    evidence_coverage: float
    source_diversity: int | None = None
    language_coverage: dict[str, int] | None = None
    saturation_status: str = "unknown"
    version: str = READINESS_VERSION

    def as_dict(self) -> dict:
        return asdict(self)

    @property
    def generates_formal_gaps(self) -> bool:
        return self.tier == "formal"

    @property
    def generates_provisional_gaps(self) -> bool:
        return self.tier in {"formal", "degraded"}

    @property
    def generates_any_gap(self) -> bool:
        return self.tier != "insufficient"


def classify_corpus_readiness(
    direct_count: int,
    evidence_count: int,
    source_diversity: int | None = None,
    language_coverage: dict[str, int] | None = None,
    saturation_status: str = "unknown",
) -> CorpusReadiness:
    """Classify one corpus.  Pure and deterministic."""
    direct = int(direct_count)
    evidence = int(evidence_count)
    coverage = round(evidence / direct, 4) if direct > 0 else 0.0
    limiting: list[str] = []

    if direct >= FORMAL_MIN_DIRECT and evidence >= FORMAL_MIN_EVIDENCE:
        tier = "formal"
        cluster = min(5, max(3, direct // 12))
    elif direct >= DEGRADED_MIN_DIRECT and evidence >= DEGRADED_MIN_EVIDENCE:
        tier = "degraded"
        cluster = min(3, max(2, direct // 9))
    elif direct >= EXPLORATORY_MIN_DIRECT and evidence >= EXPLORATORY_MIN_EVIDENCE:
        tier = "exploratory"
        cluster = min(2, max(1, direct // 8))
    else:
        tier = "insufficient"
        cluster = 0

    if tier != "formal":
        if direct < FORMAL_MIN_DIRECT:
            limiting.append("direct_below_formal")
        if evidence < FORMAL_MIN_EVIDENCE:
            limiting.append("evidence_below_formal")
    if evidence < direct:
        limiting.append("missing_abstracts")

    return CorpusReadiness(
        tier=tier,
        recommended_cluster_count=cluster,
        limiting_factors=limiting,
        direct_count=direct,
        evidence_count=evidence,
        evidence_coverage=coverage,
        source_diversity=source_diversity,
        language_coverage=dict(language_coverage) if language_coverage else None,
        saturation_status=saturation_status,
    )
