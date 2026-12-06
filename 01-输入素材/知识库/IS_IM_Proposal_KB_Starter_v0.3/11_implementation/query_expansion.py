"""Deterministic facet query expansion for retrieval policy v2 (plan section 6).

Every query is derived from the frozen direction profile facets with fixed
rules -- no model calls, no randomness -- so expansion behavior is replayable
and auditable.  Each query carries its provenance (which facets composed it)
and the plan's query family.
"""
from __future__ import annotations

from dataclasses import dataclass

QUERY_EXPANSION_VERSION = "p1-query-expansion-v2-1.0.0"
MAX_FACET_QUERIES = 12


@dataclass(frozen=True)
class ExpandedQuery:
    query_id: str
    text: str
    language: str
    query_family: str
    provenance: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "query_id": self.query_id,
            "text": self.text,
            "language": self.language,
            "query_family": self.query_family,
            "provenance": list(self.provenance),
        }


def _pair(primary: tuple[str, ...], secondary: tuple[str, ...]) -> str | None:
    """First primary facet joined with the first matching secondary facet."""
    for base in primary[:2]:
        for extra in secondary[:3]:
            text = f"{base} {extra}".strip()
            if len(text.split()) >= 2:
                return text
    return None


def build_facet_query_pack(profile: dict, fine_grained_question: str | None = None) -> list[ExpandedQuery]:
    """Deterministic source-free facet queries from one frozen profile."""
    facets = profile.get("facets") or {}
    aliases = profile.get("aliases") or []
    if isinstance(aliases, dict):
        aliases = [*(aliases.get("en") or []), *(aliases.get("zh") or [])]
    aliases_en = [str(alias) for alias in aliases if str(alias).isascii()][:3]
    queries = profile.get("queries") or {}
    phenomena = tuple(facets.get("core_phenomena") or [])
    contexts = tuple(facets.get("required_context_any") or [])
    mechanisms = tuple(facets.get("mechanisms") or [])
    outcomes = tuple(facets.get("outcomes") or [])
    actors = tuple(facets.get("actors") or [])
    methods = tuple(facets.get("methods") or [])

    candidates: list[tuple[str, str, str, tuple[str, ...]]] = []
    label_en = (profile.get("labels") or {}).get("en") or ""
    if label_en:
        candidates.append(("facet_canonical_en", label_en, "en", ("labels.en",)))
    for alias in aliases_en:
        candidates.append(("facet_alias_en", alias, "en", ("aliases.en",)))
    if fine_grained_question:
        candidates.insert(1, ("facet_fine_question", fine_grained_question, "en", ("fine_grained_question",)))

    compositions = (
        ("facet_phenomenon_context", _pair(phenomena, contexts), ("core_phenomena", "required_context_any")),
        ("facet_phenomenon_mechanism", _pair(phenomena, mechanisms), ("core_phenomena", "mechanisms")),
        ("facet_phenomenon_outcome", _pair(phenomena, outcomes), ("core_phenomena", "outcomes")),
        ("facet_actor_phenomenon", _pair(actors, phenomena), ("actors", "core_phenomena")),
        ("facet_method_phenomenon", _pair(methods, phenomena), ("methods", "core_phenomena")),
    )
    for family, text, provenance in compositions:
        if text:
            candidates.append((family, text, "en", provenance))

    for zh_query in (queries.get("zh_recall") or [])[:2]:
        candidates.append(("facet_zh_recall", zh_query, "zh", ("queries.zh_recall",)))

    pack: list[ExpandedQuery] = []
    seen: set[str] = set()
    counters: dict[str, int] = {}
    for family, text, language, provenance in candidates:
        text = str(text).strip()
        if not text or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        counters[family] = counters.get(family, 0) + 1
        pack.append(ExpandedQuery(
            query_id=f"{family}_{counters[family]}",
            text=text,
            language=language,
            query_family="facet",
            provenance=provenance,
        ))
        if len(pack) >= MAX_FACET_QUERIES:
            break
    return pack
