"""Abstract enrichment for retrieval policy v2 (plan section 10).

Fills MISSING abstracts only, from OpenAlex work records looked up by DOI (and
falling back to title search).  Existing abstracts are never overwritten --
different providers' abstracts must not silently replace each other -- and
nothing is ever generated: an abstract that cannot be retrieved stays missing.
"""
from __future__ import annotations

from urllib.parse import urlencode

ABSTRACT_ENRICHMENT_VERSION = "p1-abstract-enrichment-v2-1.0.0"
MAX_LOOKUPS_PER_DIRECTION = 15


def _abstract_from_inverted_index(index: dict | None) -> str | None:
    if not index:
        return None
    positions: list[tuple[int, str]] = []
    for word, offsets in index.items():
        for offset in offsets:
            positions.append((int(offset), word))
    positions.sort()
    return " ".join(word for _, word in positions) or None


def _openalex_work(transport, params: dict) -> dict | None:
    payload, _meta = transport.get("https://api.openalex.org/works", params)
    results = payload.get("results") or []
    return results[0] if results else None


def enrich_missing_abstracts(
    records: list[dict],
    transport,
    max_lookups: int = MAX_LOOKUPS_PER_DIRECTION,
) -> dict:
    """Fill missing abstracts in place; returns the enrichment audit.

    `records` are RAW provider records ordered by the caller (typically
    eligible papers ranked by retrieval score) -- only those without an
    abstract are looked up, in the given order.
    """
    candidates = [record for record in records if not record.get("abstract")]
    audit = {
        "version": ABSTRACT_ENRICHMENT_VERSION,
        "eligible_missing_abstract": len(candidates),
        "lookups": 0,
        "filled": 0,
        "provenance": [],
        "unfilled": 0,
    }
    for record in candidates:
        if audit["lookups"] >= max(0, max_lookups):
            break
        doi = (record.get("doi") or "").strip()
        title = (record.get("title") or "").strip()
        params = None
        via = None
        if doi:
            params = {"filter": f"doi:{doi}", "per_page": 1, "select": "id,doi,display_name,abstract_inverted_index"}
            via = "doi"
        elif title:
            params = {"filter": f"title.search:{title}", "per_page": 1, "select": "id,doi,display_name,abstract_inverted_index"}
            via = "title_search"
        if not params:
            audit["unfilled"] += 1
            continue
        audit["lookups"] += 1
        try:
            work = _openalex_work(transport, params)
        except Exception as exc:  # enrichment is best-effort; retrieval must not fail on it
            audit["provenance"].append({
                "paper_id": record.get("paper_id"),
                "via": via,
                "status": "lookup_failed",
                "error_type": type(exc).__name__,
            })
            audit["unfilled"] += 1
            continue
        abstract = _abstract_from_inverted_index((work or {}).get("abstract_inverted_index"))
        if not abstract:
            audit["provenance"].append({"paper_id": record.get("paper_id"), "via": via, "status": "no_abstract_found"})
            audit["unfilled"] += 1
            continue
        record["abstract"] = abstract
        record["abstract_provenance"] = {"provider": "openalex", "via": via, "lookup": urlencode({"q": doi or title})[:200]}
        audit["filled"] += 1
        audit["provenance"].append({"paper_id": record.get("paper_id"), "via": via, "status": "filled"})
    return audit
