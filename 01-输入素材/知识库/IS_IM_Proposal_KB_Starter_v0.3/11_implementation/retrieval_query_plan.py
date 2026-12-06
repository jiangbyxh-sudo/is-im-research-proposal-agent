"""Replayable P1 retrieval plans and OpenAlex filter compilation.

The plan is provider-neutral at the orchestration boundary.  OpenAlex-specific
filter names are kept here so query construction is testable without making a
network request.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


OPENALEX_TYPE_MAP = {
    "journal-article": "article|review",
    "proceedings-article": "proceedings-article",
}

QUERY_PLAN_VERSION = "p1-query-plan-1.0.0"
QUERY_PLAN_VERSION_V2 = "p1-query-plan-v2-1.0.0"


@dataclass(frozen=True)
class OpenAlexQueryPlan:
    lane_id: str
    search: str | None = None
    filters: dict[str, Any] = field(default_factory=dict)
    sort: str | None = None
    per_page: int = 100
    max_pages: int = 1
    language_target: str | None = None
    evidence_mode: str = "abstract_preferred"
    stop_target: int = 10
    directness_policy: str = "standard"
    # T08 v2 metadata (plan section 5).  Old lanes default to the semantics
    # they always had, so flag-off behavior is untouched.
    source_mode: str = "required"  # required | preferred | none
    query_family: str = "precision"  # precision | exact | global_text | global_topic | facet | citation | historical | chinese
    window_years: int = 5
    relaxation_level: int = 0
    budget: int = 0
    parent_query_id: str | None = None
    reason_for_expansion: str = "initial"
    plan_version: str = QUERY_PLAN_VERSION

    def as_dict(self) -> dict:
        return asdict(self)


def _short_id(value: str) -> str:
    return str(value or "").rstrip("/").rsplit("/", 1)[-1]


def _join(values: list[str] | tuple[str, ...] | str) -> str:
    if isinstance(values, str):
        values = [values]
    return "|".join(dict.fromkeys(_short_id(value) for value in values if value))


def compile_openalex_filter(filters: dict[str, Any]) -> str:
    """Compile reviewed plan fields into the OpenAlex works filter syntax."""
    parts: list[str] = []
    direct = {
        "from_publication_date": "from_publication_date",
        "to_publication_date": "to_publication_date",
        "language": "language",
        "has_abstract": "has_abstract",
        "cites": "cites",
        "openalex": "openalex",
    }
    for key, api_key in direct.items():
        value = filters.get(key)
        if value not in (None, "", [], ()):
            parts.append(f"{api_key}:{str(value).lower() if isinstance(value, bool) else value}")

    document_types = filters.get("document_types") or []
    mapped_types: list[str] = []
    for document_type in document_types:
        mapped_types.extend(OPENALEX_TYPE_MAP.get(document_type, document_type).split("|"))
    if mapped_types:
        parts.append(f"type:{_join(mapped_types)}")

    mappings = (
        ("approved_topic_ids", "topics.id"),
        ("approved_primary_topic_ids", "primary_topic.id"),
        ("approved_field_ids", "topics.field.id"),
        ("approved_subfield_ids", "topics.subfield.id"),
        ("approved_source_ids", "primary_location.source.id"),
    )
    for key, api_key in mappings:
        value = filters.get(key) or []
        if value:
            parts.append(f"{api_key}:{_join(value)}")
    return ",".join(parts)


def build_direction_query_plans(
    profile: dict,
    from_date: str,
    to_date: str,
    fine_grained_question: str | None = None,
    per_page: int = 50,
) -> list[OpenAlexQueryPlan]:
    """Build ordered precision-to-recall lanes from one compiled profile."""
    routes = profile.get("openalex_routes", {})
    queries = profile.get("queries", {})
    source_policy = profile.get("source_policy", {})
    types = profile.get("document_types", ["journal-article"])
    common = {
        "from_publication_date": from_date,
        "to_publication_date": to_date,
        "document_types": types,
    }
    topic_filters = {
        key: routes.get(key, [])
        for key in ("approved_topic_ids", "approved_primary_topic_ids", "approved_field_ids", "approved_subfield_ids")
    }
    tier_a_sources = routes.get("tier_a_source_ids") or source_policy.get("tier_a_source_ids") or []
    tier_b_sources = routes.get("tier_b_source_ids") or source_policy.get("tier_b_source_ids") or []
    en_precise = list(queries.get("en_precise") or [profile["labels"]["en"]])
    en_recall = list(queries.get("en_recall") or en_precise)
    if fine_grained_question:
        en_precise.insert(0, fine_grained_question)

    plans: list[OpenAlexQueryPlan] = []
    approved_topics = any(topic_filters.values())
    if approved_topics and tier_a_sources:
        plans.append(OpenAlexQueryPlan(
            lane_id="A_topic_tier_a",
            filters={**common, **topic_filters, "approved_source_ids": tier_a_sources, "has_abstract": True},
            sort="relevance_score:desc",
            per_page=per_page,
            max_pages=2,
            language_target="en",
            evidence_mode="abstract_required",
        ))
    for index, query in enumerate(en_precise[:2]):
        plans.append(OpenAlexQueryPlan(
            lane_id=f"B_precise_{index + 1}",
            search=query,
            filters={**common, "approved_source_ids": list(dict.fromkeys([*tier_a_sources, *tier_b_sources]))},
            sort="relevance_score:desc",
            per_page=per_page,
            max_pages=2,
            language_target="en",
        ))
    if approved_topics:
        plans.append(OpenAlexQueryPlan(
            lane_id="C_topic_recall",
            search=en_recall[0] if en_recall else None,
            filters={
                **common,
                **topic_filters,
                "approved_source_ids": list(dict.fromkeys([*tier_a_sources, *tier_b_sources])),
                "has_abstract": True,
            },
            sort="relevance_score:desc",
            per_page=per_page,
            max_pages=2,
            language_target="en",
            evidence_mode="abstract_required",
            directness_policy="recall_strict",
        ))
    else:
        plans.append(OpenAlexQueryPlan(
            lane_id="C_facet_recall",
            search=en_recall[0],
            filters={
                **common,
                "approved_source_ids": list(dict.fromkeys([*tier_a_sources, *tier_b_sources])),
                "has_abstract": True,
            },
            sort="relevance_score:desc",
            per_page=per_page,
            max_pages=2,
            language_target="en",
            evidence_mode="abstract_required",
            directness_policy="recall_strict",
        ))

    for index, query in enumerate((queries.get("zh_precise") or [])[:1]):
        zh_sources = routes.get("zh_source_ids") or source_policy.get("zh_source_ids") or []
        plans.append(OpenAlexQueryPlan(
            lane_id=f"E_zh_precise_{index + 1}",
            search=query,
            filters={**common, "approved_source_ids": zh_sources},
            sort="relevance_score:desc",
            per_page=per_page,
            max_pages=2,
            language_target="zh",
        ))
    return plans


def _window_dates(window_years: int, today=None) -> tuple[str, str]:
    from datetime import date as _date

    today = today or _date.today()
    from_year = today.year - int(window_years) + 1
    return f"{from_year}-01-01", today.isoformat()


def build_global_text_plan(
    profile: dict,
    search: str,
    window_years: int,
    lane_id: str,
    language: str = "en",
    per_page: int = 50,
    relaxation_level: int = 0,
    reason: str = "initial",
    today=None,
) -> OpenAlexQueryPlan:
    """Lane B Global Text: full-text search with NO source filter (plan section 5)."""
    from_date, to_date = _window_dates(window_years, today)
    return OpenAlexQueryPlan(
        lane_id=lane_id,
        search=search,
        filters={
            "from_publication_date": from_date,
            "to_publication_date": to_date,
            "document_types": profile.get("document_types", ["journal-article"]),
            "language": language,
            "has_abstract": True,
        },
        sort="relevance_score:desc",
        per_page=per_page,
        max_pages=1,
        language_target=language,
        evidence_mode="abstract_required",
        source_mode="none",
        query_family="global_text",
        window_years=window_years,
        relaxation_level=relaxation_level,
        reason_for_expansion=reason,
        plan_version=QUERY_PLAN_VERSION_V2,
    )


def build_global_topic_plan(
    profile: dict,
    window_years: int,
    per_page: int = 50,
    relaxation_level: int = 0,
    reason: str = "initial",
    today=None,
) -> OpenAlexQueryPlan | None:
    """Lane C Global Topic: approved topics WITHOUT source filter; None when the
    frozen profile carries no approved topic ids."""
    routes = profile.get("openalex_routes", {})
    topic_filters = {
        key: routes.get(key, [])
        for key in ("approved_topic_ids", "approved_primary_topic_ids")
    }
    if not any(topic_filters.values()):
        return None
    from_date, to_date = _window_dates(window_years, today)
    return OpenAlexQueryPlan(
        lane_id="C_global_topic",
        filters={
            "from_publication_date": from_date,
            "to_publication_date": to_date,
            "document_types": profile.get("document_types", ["journal-article"]),
            "language": "en",
            "has_abstract": True,
            **topic_filters,
        },
        sort="cited_by_count:desc",
        per_page=per_page,
        max_pages=1,
        language_target="en",
        evidence_mode="abstract_required",
        directness_policy="recall_strict",
        source_mode="none",
        query_family="global_topic",
        window_years=window_years,
        relaxation_level=relaxation_level,
        reason_for_expansion=reason,
        plan_version=QUERY_PLAN_VERSION_V2,
    )


def build_citation_plan(
    profile: dict,
    openalex_ids: list[str],
    window_years: int,
    lane_id: str = "F_citation",
    per_page: int = 25,
    today=None,
) -> OpenAlexQueryPlan | None:
    """Citation-graph lookup lane: works citing or cited by seed papers."""
    ids = [str(value).rstrip("/").rsplit("/", 1)[-1] for value in openalex_ids if value]
    if not ids:
        return None
    from_date, to_date = _window_dates(window_years, today)
    return OpenAlexQueryPlan(
        lane_id=lane_id,
        filters={
            "from_publication_date": from_date,
            "to_publication_date": to_date,
            "document_types": profile.get("document_types", ["journal-article"]),
            "language": "en",
            "has_abstract": True,
            "cites": "|".join(dict.fromkeys(ids)),
        },
        sort="cited_by_count:desc",
        per_page=per_page,
        max_pages=1,
        language_target="en",
        evidence_mode="abstract_required",
        directness_policy="recall_strict",
        source_mode="none",
        query_family="citation",
        window_years=window_years,
        reason_for_expansion="citation_expansion",
        plan_version=QUERY_PLAN_VERSION_V2,
    )
