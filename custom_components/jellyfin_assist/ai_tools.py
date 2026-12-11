"""Home Assistant LLM tooling for Jellyfin Media Assistant (Card 1).

This module is deliberately Home Assistant-independent: it exposes only the
pure payload-building helpers and constants used by the ``jma.discover`` tool.
The ``JMAAI`` API subclass and the concrete ``Tool`` subclass (which require
``homeassistant.helpers.llm``) live in ``__init__.py`` behind a lazy import so
that the catalog/search layer stays importable without Home Assistant.

Design constraints (JMA AI P1, Card 1):

* Model independence: no agent, model, or backend identity is referenced.
  Tools register through Home Assistant's generic LLM API framework only.
* Read-only discovery: ``jma.discover`` returns real catalog matches and can
  never play, queue, or modify anything.
* Never fabricate items: an empty or unavailable index yields ``available``
  ``false`` with no items.
"""

from __future__ import annotations

from typing import Any

from .search import CatalogUnavailableError
from .search.items import first_nonempty, first_year

# Stable identifiers for the opt-in AI API (Card 1 / D1, D5).
JMA_AI_API_ID = "jma_ai"
JMA_AI_API_NAME = "Jellyfin Media Assistant"

# The single read-only tool exposed by this API (Card 1 / D2).
JMA_DISCOVER_TOOL_NAME = "jma.discover"

# Hard cap on returned items. Compact JSON only (RTX 5060Ti / 128k ctx): no
# prose, at most this many flat catalog records per call.
JMA_DISCOVER_MAX_ITEMS = 20

# Tool description surfaced to the LLM. Must state the D6 scope: similarity is
# genre_family (coarse genre-cousin) and the genre-family path is Audio-only.
JMA_DISCOVER_DESCRIPTION = (
    "Search the local Jellyfin catalog by genre and return up to 20 real "
    "matches as compact JSON with flat fields id, name, type, genre, year. "
    "Read-only: cannot play, queue, or modify anything. Similarity is "
    "genre_family (coarse genre-cousin matching); the genre-family similar-to "
    "path is Audio-only. Returns available=false when the catalog index is "
    "empty or unavailable. Never returns fabricated items."
)

# API-level prompt describing the tool surface.
JMA_AI_API_PROMPT = (
    "Jellyfin Media Assistant AI tools. Use the jma.discover tool to find "
    "real catalog items by genre. Read-only discovery; no playback control."
)

__all__ = [
    "JMA_AI_API_ID",
    "JMA_AI_API_NAME",
    "JMA_AI_API_PROMPT",
    "JMA_DISCOVER_DESCRIPTION",
    "JMA_DISCOVER_MAX_ITEMS",
    "JMA_DISCOVER_TOOL_NAME",
    "build_discover_payload",
    "discover_item_fields",
    "discover_payload_from_manager",
    "discover_records_from_outcome",
]


def discover_item_fields(record: Any) -> dict[str, Any]:
    """Return the compact flat field dict for one catalog index record.

    Maps a :class:`CatalogIndexRecord` to the exact flat shape the tool emits:
    ``id, name, type, genre, year``. Values come straight from the indexed
    catalog item; nothing is invented.
    """

    item = getattr(record, "item", None)
    if not isinstance(item, dict):
        item = {}
    item_id = getattr(record, "item_id", None)
    if not item_id:
        item_id = first_nonempty(item, "Id", "id")
    return {
        "id": item_id,
        "name": first_nonempty(item, "Name", "name", "Title", "title"),
        "type": first_nonempty(item, "Type", "type"),
        "genre": item.get("Genres") or item.get("genres") or [],
        "year": first_year(item),
    }


def _discover_item_payload(record: Any) -> dict[str, Any]:
    """Return one tool item payload (flat fields only)."""

    return discover_item_fields(record)


def build_discover_payload(
    *,
    query: str,
    available: bool,
    items: Any = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Build the compact JSON payload returned by ``jma.discover``.

    The payload always carries ``available``, ``similarity`` (``genre_family``
    per D6), ``query``, ``count`` and ``items``. An ``error`` key is added only
    when there is an error to report. When ``available`` is false, or the query
    is blank, no items are emitted. Items are capped at ``JMA_DISCOVER_MAX_ITEMS``.
    """

    payload: dict[str, Any] = {
        "available": available,
        "similarity": "genre_family",
        "query": query,
    }
    if error is not None:
        payload["error"] = error

    resolved = list(items or [])
    if not available:
        resolved = []
    if available and not str(query or "").strip():
        resolved = []
        payload.setdefault("error", "query is required")

    capped = resolved[:JMA_DISCOVER_MAX_ITEMS]
    payload["count"] = len(capped)
    payload["items"] = [_discover_item_payload(record) for record in capped]
    return payload


def discover_records_from_outcome(outcome: Any, limit: int) -> list[Any]:
    """Return catalog records for a search outcome in ranked order.

    Extraction walks ``outcome.ranking.matches`` (the deterministic ranked
    candidates) and maps each candidate back to its ``CatalogIndexRecord`` via
    the shortlist, mirroring ``LocalCatalogSearchOutcome.selected_record``. The
    raw shortlist is NOT used directly: for no-signal queries the index applies
    a small-type scan that nominates every eligible record with zero evidence,
    which would fabricate matches. Ranked matches exclude those, so a nonsense
    query yields an empty result and real queries yield only genuine matches.
    """

    records_by_id: dict[str, Any] = {}
    for entry in getattr(outcome, "shortlist", ()) or ():
        record = getattr(entry, "record", None)
        if record is None:
            continue
        item_id = getattr(record, "item_id", None)
        if item_id is not None and item_id not in records_by_id:
            records_by_id[item_id] = record

    records: list[Any] = []
    seen: set[str] = set()
    ranking = getattr(outcome, "ranking", None)
    for ranked in getattr(ranking, "matches", ()) or ():
        candidate = getattr(ranked, "candidate", None)
        item_id = getattr(candidate, "key", None) if candidate is not None else None
        if item_id is None or item_id in seen:
            continue
        record = records_by_id.get(item_id)
        if record is None:
            continue
        seen.add(item_id)
        records.append(record)
        if len(records) >= limit:
            break
    return records


def discover_payload_from_manager(manager: Any, query: str) -> dict[str, Any]:
    """Build the ``jma.discover`` payload from a catalog manager.

    Never raises: an absent manager, an empty/unavailable index, a blank query,
    or any search failure all return a well-formed payload with
    ``available`` false (plus an ``error`` note for unexpected failures) and
    no items. The success path reuses the existing ``CatalogManager`` search
    machinery so discovery reflects the live catalog index exactly.
    """

    if manager is None:
        return build_discover_payload(query=query, available=False)

    index = getattr(manager, "index", None)
    records = getattr(index, "records", None)
    if not records:
        # Empty (or missing) catalog index: nothing real to discover.
        return build_discover_payload(query=query, available=False)

    if not str(query or "").strip():
        # build_discover_payload reports the required-query error for us.
        return build_discover_payload(query=query, available=True)

    try:
        managed = manager.search(query)
    except CatalogUnavailableError:
        return build_discover_payload(query=query, available=False)
    except Exception:  # noqa: BLE001 - the tool must never raise into the LLM.
        return build_discover_payload(
            query=query, available=False, error="catalog search failed"
        )

    outcome = getattr(managed, "outcome", None)
    discovered = discover_records_from_outcome(outcome, JMA_DISCOVER_MAX_ITEMS)
    return build_discover_payload(query=query, available=True, items=discovered)