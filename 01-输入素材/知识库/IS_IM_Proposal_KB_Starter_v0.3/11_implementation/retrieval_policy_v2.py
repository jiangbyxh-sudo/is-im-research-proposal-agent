"""T08 retrieval policy v2: feature flag and the three logical policy objects.

The 61 direction profiles stay frozen (taxonomy freeze, plan section 18), so
this module exposes a read-only SPLIT VIEW of the existing mixed profile:

- DirectionProfile : semantics only (phenomena/contexts/negative boundaries...).
                     Fields the frozen taxonomy does not carry yet (actors,
                     mechanisms, theories, outcomes, methods) stay empty lists;
                     the structure is ready for the later taxonomy phase.
- RetrievalPolicy  : targets, readiness thresholds, windows, budgets, stops.
- SourcePolicy     : source priors.  The journal whitelist survives here as a
                     quality PRIOR and Precision-Lane filter -- never again as a
                     hard admission gate on recall lanes.

Nothing in this module mutates the on-disk taxonomy or changes behavior while
PROPOSAL_RETRIEVAL_POLICY_V2 is off.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

FEATURE_FLAG_ENV = "PROPOSAL_RETRIEVAL_POLICY_V2"
EXPANSION_FLAG_ENV = "PROPOSAL_RETRIEVAL_POLICY_V2_EXPANSION"
V2_POLICY_VERSION = "p1-retrieval-policy-v2-1.0.0"

# Ablation ladder (plan section 14).  Each variant is a strict superset of the
# previous one so per-capability deltas stay attributable:
#   v0  current production logic (old path; flag off, no explicit version)
#   v1  + source-free global lanes          (old source hard gate kept)
#   v2  + source gate as soft prior
#   v3  + adaptive time window (5 -> 10 -> 15 years)
#   v4  + citation expansion / provider expansion / abstract enrichment
#   v5  + richer facet query expansion
# The ladder is frozen: explicit request versions keep these exact sets so
# ablation runs stay reproducible.
VARIANT_CAPABILITIES: dict[str, frozenset[str]] = {
    "v0": frozenset(),
    "v1": frozenset({"global_lanes"}),
    "v2": frozenset({"global_lanes", "soft_source_gate"}),
    "v3": frozenset({"global_lanes", "soft_source_gate", "adaptive_window"}),
    "v4": frozenset({"global_lanes", "soft_source_gate", "adaptive_window", "citation_expansion", "provider_expansion", "abstract_enrichment"}),
    "v5": frozenset({"global_lanes", "soft_source_gate", "adaptive_window", "citation_expansion", "provider_expansion", "abstract_enrichment", "facet_expansion"}),
}

# Step-③ production default (D046, driven by the V0-V5 ablation results):
# global lanes + soft source gate + adaptive window + facet expansion.  The
# v4-only layers (citation expansion / provider expansion / abstract
# enrichment) showed no aggregate readiness gain in the 61-direction ablation
# (direct -95, formal 26->26) and stay OFF unless the expansion sub-flag is
# set, which keeps them available for the step-④ comparison.
PRODUCTION_BASE_CAPABILITIES = frozenset({"global_lanes", "soft_source_gate", "adaptive_window", "facet_expansion"})
EXPANSION_CAPABILITIES = frozenset({"citation_expansion", "provider_expansion", "abstract_enrichment"})
PRODUCTION_PROFILE_BASE = "v2-prod"
PRODUCTION_PROFILE_EXPANSION = "v2-prod+expansion"


def is_v2_enabled() -> bool:
    return os.environ.get(FEATURE_FLAG_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def expansion_enabled() -> bool:
    return os.environ.get(EXPANSION_FLAG_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def production_capabilities() -> frozenset[str]:
    return PRODUCTION_BASE_CAPABILITIES | (EXPANSION_CAPABILITIES if expansion_enabled() else frozenset())


def production_policy_version() -> str:
    """Audit label for flag-default runs (distinct from ladder variants)."""
    return PRODUCTION_PROFILE_EXPANSION if expansion_enabled() else PRODUCTION_PROFILE_BASE


def default_policy_version() -> str:
    """Flag off (or no explicit request version) keeps the old path."""
    return "v5" if is_v2_enabled() else "v0"


def resolve_policy_version(requested: str | None) -> str:
    """An explicit request version is always authoritative and auditable."""
    version = str(requested or "").strip().lower()
    if version and version not in VARIANT_CAPABILITIES:
        raise ValueError(f"unknown retrieval_policy_version: {requested}")
    return version or default_policy_version()


def variant_capabilities(version: str) -> frozenset[str]:
    return VARIANT_CAPABILITIES[resolve_policy_version(version)]


@dataclass(frozen=True)
class DirectionProfile:
    """Semantic definition of one research direction. No admission logic."""

    direction_id: str
    label_zh: str
    label_en: str
    level: str = "meso"
    parent_id: str | None = None
    aliases_zh: tuple[str, ...] = ()
    aliases_en: tuple[str, ...] = ()
    phenomena: tuple[str, ...] = ()
    actors: tuple[str, ...] = ()
    contexts: tuple[str, ...] = ()
    mechanisms: tuple[str, ...] = ()
    theories: tuple[str, ...] = ()
    outcomes: tuple[str, ...] = ()
    methods: tuple[str, ...] = ()
    technology_terms: tuple[str, ...] = ()
    positive_examples: tuple[str, ...] = ()
    negative_boundaries: tuple[str, ...] = ()
    topic_ids: tuple[str, ...] = ()
    queries_en_precise: tuple[str, ...] = ()
    queries_en_recall: tuple[str, ...] = ()
    queries_zh_precise: tuple[str, ...] = ()
    queries_zh_recall: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReadinessThresholds:
    min_direct: int
    min_evidence: int
    cluster_min: int
    cluster_max: int


@dataclass(frozen=True)
class RetrievalPolicy:
    """Targets, windows, budgets and stop conditions for adaptive retrieval."""

    target_total_direct: int = 40
    formal: ReadinessThresholds = field(
        default_factory=lambda: ReadinessThresholds(min_direct=30, min_evidence=20, cluster_min=3, cluster_max=5)
    )
    degraded: ReadinessThresholds = field(
        default_factory=lambda: ReadinessThresholds(min_direct=18, min_evidence=12, cluster_min=2, cluster_max=3)
    )
    exploratory: ReadinessThresholds = field(
        default_factory=lambda: ReadinessThresholds(min_direct=10, min_evidence=8, cluster_min=1, cluster_max=2)
    )
    windows_years: tuple[int, ...] = (5, 10, 15)
    english_min_target: int = 20
    chinese_target: int = 10
    chinese_hard_min: int = 0
    max_primary_queries_per_direction: int = 12
    min_new_direct_per_round: int = 2
    no_gain_rounds: int = 2

    def thresholds_for_tier(self, tier: str) -> ReadinessThresholds:
        mapping = {
            "formal": self.formal,
            "degraded": self.degraded,
            "exploratory": self.exploratory,
        }
        return mapping[tier]


@dataclass(frozen=True)
class SourcePolicy:
    """Source priors: whitelist as quality prior, never a recall-lane filter."""

    precision_source_pool_ids: tuple[str, ...] = ()
    tier_a_source_ids: tuple[str, ...] = ()
    tier_b_source_ids: tuple[str, ...] = ()
    zh_source_ids: tuple[str, ...] = ()
    source_tier_weights: dict[str, float] = field(
        default_factory=lambda: {"A": 1.0, "B": 0.85, "UNKNOWN": 0.55}
    )
    trusted_conferences: tuple[str, ...] = ()
    blacklist: tuple[str, ...] = ()
    unknown_source_policy: str = "soft_prior"  # v2: UNKNOWN is a prior, not a gate
    hard_reject_conditions: tuple[str, ...] = (
        "retracted",
        "blacklisted_source",
        "invalid_document_type",
        "invalid_essential_metadata",
        "exact_duplicate",
        "negative_boundary_match",
        "semantic_non_relevance",
        "outside_max_window",
    )
    review_flags: tuple[str, ...] = (
        "unregistered_source",
        "semantic_boundary_ambiguous",
        "source_identity_conflict",
        "abstract_title_contradiction",
        "possible_retraction_unconfirmed",
        "metadata_inconsistent",
    )


def split_profile(profile: dict) -> tuple[DirectionProfile, RetrievalPolicy, SourcePolicy]:
    """Derive the three logical objects from one frozen mixed profile dict.

    Pure read-only function; the generated taxonomy file is never rewritten.
    """
    labels = profile.get("labels") or {}
    facets = profile.get("facets") or {}
    aliases = profile.get("aliases") or {}
    queries = profile.get("queries") or {}
    routes = profile.get("openalex_routes") or {}
    source_policy = profile.get("source_policy") or {}

    negative_boundaries = tuple(
        dict.fromkeys(
            [
                *(facets.get("negative_contexts") or []),
                *(profile.get("generic_negative_contexts") or []),
            ]
        )
    )
    topic_ids = tuple(
        dict.fromkeys(
            [
                *(routes.get("approved_primary_topic_ids") or []),
                *(routes.get("approved_topic_ids") or []),
            ]
        )
    )

    direction = DirectionProfile(
        direction_id=profile.get("direction_id") or "",
        label_zh=labels.get("zh") or "",
        label_en=labels.get("en") or "",
        level=str(profile.get("level") or "meso"),
        parent_id=profile.get("parent_id"),
        aliases_zh=tuple(aliases.get("zh") or []),
        aliases_en=tuple(aliases.get("en") or []),
        phenomena=tuple(facets.get("core_phenomena") or []),
        actors=tuple(facets.get("actors") or []),
        contexts=tuple(facets.get("required_context_any") or []),
        mechanisms=tuple(facets.get("mechanisms") or []),
        theories=tuple(facets.get("theories") or []),
        outcomes=tuple(facets.get("outcomes") or []),
        methods=tuple(facets.get("methods") or []),
        technology_terms=tuple(facets.get("technology_terms") or []),
        positive_examples=tuple(facets.get("positive_examples") or []),
        negative_boundaries=negative_boundaries,
        topic_ids=topic_ids,
        queries_en_precise=tuple(queries.get("en_precise") or []),
        queries_en_recall=tuple(queries.get("en_recall") or []),
        queries_zh_precise=tuple(queries.get("zh_precise") or []),
        queries_zh_recall=tuple(queries.get("zh_recall") or []),
    )

    retrieval = RetrievalPolicy(
        target_total_direct=int((profile.get("coverage_targets") or {}).get("target_total_direct") or 40)
    )

    sources = SourcePolicy(
        precision_source_pool_ids=tuple(profile.get("journal_pool_ids") or []),
        tier_a_source_ids=tuple(routes.get("tier_a_source_ids") or source_policy.get("tier_a_source_ids") or []),
        tier_b_source_ids=tuple(routes.get("tier_b_source_ids") or source_policy.get("tier_b_source_ids") or []),
        zh_source_ids=tuple(routes.get("zh_source_ids") or source_policy.get("zh_pool_ids") or []),
        blacklist=tuple(source_policy.get("blacklist") or []),
    )

    # The old source_policy.unknown_action ("manual_review") is intentionally
    # not propagated: under v2 the UNKNOWN tier is a prior, not a gate.
    return direction, retrieval, sources
