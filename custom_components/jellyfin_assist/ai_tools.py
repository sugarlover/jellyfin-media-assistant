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

Card 1R correction (structured catalog discovery): genre-style queries must
not route through the title-matching search engine. The structured path
filters ``CatalogIndex.records`` directly (genre/media_type/artist/year/limit,
conjunctive AND, deterministic position order) while the title path is
preserved exactly for query-only calls.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .search import CatalogUnavailableError
from .search.catalog_index import _normalize_media_type
from .search.genre_normalizer import normalize_genre_name
from .search.items import first_artist, first_nonempty, first_year

# Stable identifiers for the opt-in AI API (Card 1 / D1, D5).
JMA_AI_API_ID = "jma_ai"
JMA_AI_API_NAME = "Jellyfin Media Assistant"

# Read-only discovery tool exposed by this API (Card 1 / D2).
JMA_DISCOVER_TOOL_NAME = "jma.discover"

# Playback-control tools added by Card 2 (D2). They join the same JMAAI API
# instance and stay behind the opt-in enable_ai_tools option (D5).
JMA_PLAY_TOOL_NAME = "jma.play"
JMA_QUEUE_TOOL_NAME = "jma.queue"

# Canonical jma.play mode values offered to the LLM (Card 2).
# Stage 3: resume/restart operate on exactly one Series item (design §2.9).
JMA_PLAY_MODES = ("play", "queue", "resume", "restart")

# Canonical jma.queue action values offered to the LLM (Card 2 / AC5).
JMA_QUEUE_ACTIONS = ("status", "shuffle", "repeat", "clear")

# Canonical repeat_mode values for jma.queue action="repeat" (AC5).
JMA_REPEAT_MODES = ("item", "queue", "off")

# Hard cap on items a single jma.play call may queue (D8: shortfalls are
# reported, never fabricated; the cap keeps payloads compact).
JMA_PLAY_MAX_ITEMS = 20

# Hard cap on returned items. Compact JSON only (RTX 5060Ti / 128k ctx): no
# prose, at most this many flat catalog records per call.
JMA_DISCOVER_MAX_ITEMS = 20

# Default result quantity for the structured discovery path (Card 1R). Title
# path calls keep the historical hard cap as their default (zero behavior change).
JMA_DISCOVER_DEFAULT_LIMIT = 10

# Canonical media_type values offered to the LLM (Card 1R). They resolve
# through _MEDIA_TYPE_ALIASES onto the index media types (movie, series,
# episode, audio, musicalbum, musicartist).
JMA_DISCOVER_MEDIA_TYPES = ("movie", "series", "episode", "audio", "album", "artist")

# Alias map for the media_type filter: normalized requested value (casefolded,
# non-alphanumerics stripped by _normalize_media_type) -> canonical index media
# type. Unlisted normalized values pass through unchanged and must match an
# index media type directly (e.g. "musicalbum").
_MEDIA_TYPE_ALIASES = {
    "film": "movie",
    "films": "movie",
    "movie": "movie",
    "movies": "movie",
    "tv": "series",
    "tvshow": "series",
    "tvshows": "series",
    "tvseries": "series",
    "show": "series",
    "shows": "series",
    "series": "series",
    "episode": "episode",
    "episodes": "episode",
    "song": "audio",
    "songs": "audio",
    "music": "audio",
    "track": "audio",
    "tracks": "audio",
    "audio": "audio",
    "album": "musicalbum",
    "albums": "musicalbum",
    "musicalbum": "musicalbum",
    "artist": "musicartist",
    "artists": "musicartist",
    "musicartist": "musicartist",
    "musician": "musicartist",
    "band": "musicartist",
    "bands": "musicartist",
}

# Item keys that can carry artist information in either catalog item shape.
# Jellyfin returns "Artists" as strings and "AlbumArtists" as {Id, Name}
# dicts; the search-layer equivalent is items.first_artist.
_ARTIST_KEYS = (
    "Artists",
    "AlbumArtists",
    "AlbumArtist",
    "artists",
    "album_artist",
    "albumartist",
    "Artist",
    "artist_name",
    "artist",
)

# Tool description surfaced to the LLM. Card 1R: documents every structured
# parameter and the genre-variant tolerance so the conversation agent can call
# them correctly, and keeps the D6 honesty note (genre_family similarity
# belongs to the Audio-only similar-to path; genre filtering reports
# genre_filter). Compact for the RTX 5060Ti / 128k ctx budget.
JMA_DISCOVER_DESCRIPTION = (
    "Discover real items in the local Jellyfin catalog; read-only (cannot "
    "play, queue, or modify anything). Returns compact JSON with flat "
    "fields id, name, type, genre, year; never fabricated. Optional "
    "filters combine with AND: query (title free text), genre (spelling "
    "variant tolerant: 'Sci-Fi' matches 'Science Fiction' and 'Sci-Fi & "
    "Fantasy'), media_type (movie, series, episode, audio, album, artist), "
    "artist (exact name, case-insensitive), year (exact year), limit (1-20 "
    "results, default 10). At least one filter is required. available=false "
    "when the catalog index is empty or unavailable. Genre filtering "
    "reports similarity 'genre_filter'; the similar-to genre_family path is "
    "Audio-only."
)

# Tool descriptions for the Card 2 playback/queue tools. Same compactness
# budget and model-independence rule as JMA_DISCOVER_DESCRIPTION: no agent,
# model, or backend identity is referenced.
JMA_PLAY_DESCRIPTION = (
    "Play or queue real catalog items. Pass item_ids (a list of real catalog "
    "IDs from jma.discover, e.g. item_ids: [\"acc5…\", \"acc8…\"); every ID is "
    "validated before anything is played "
    "and unknown or stale IDs are reported, never fabricated. Alternatively "
    "set similar_to_current=true to play songs similar to the currently "
    "playing song (Audio-only genre-family similarity, reported as "
    "similarity 'genre_family'). mode is 'play' (default: start playback), "
    "'queue' (add to the queue without starting), 'resume' (continue an "
    "incomplete series from its first unwatched episode; requires exactly "
    "one series item_id) or 'restart' (restart a series from the beginning "
    "at 0:00; requires exactly one series item_id). requested_count (1-20) is "
    "how many items you want; if the catalog has fewer, the ones that exist "
    "are played and requested/actual/shortfall are reported. media_player is "
    "an optional player name; when it is missing or ambiguous the call fails "
    "safely with candidates instead of guessing."
)

JMA_QUEUE_DESCRIPTION = (
    "Control the playback queue of a media player. action is 'status' (read "
    "the queue), 'shuffle' (shuffle it), 'repeat' (set repeat_mode to "
    "'item', 'queue', or 'off'; repeat_mode is required for this action), or "
    "'clear' (empty it). media_player is an optional player name; when it is "
    "missing or ambiguous the call fails safely with candidates instead of "
    "guessing. Returns JSON with the resulting queue snapshot (total_count, "
    "items, repeat state) or status 'unavailable' when the queue service is "
    "not configured."
)

# API-level prompt describing the tool surface.
JMA_AI_API_PROMPT = (
    "Jellyfin Media Assistant AI tools. Use the jma.discover tool to find "
    "real catalog items by genre, media type, artist, year, or title text. "
    "Use the jma.play tool to start playback or add catalog items to the "
    "queue, and the jma.queue tool to shuffle, set repeat, read status, or "
    "clear the queue. Playback and queue changes only affect the selected "
    "media player; nothing is fabricated and shortfalls are reported."
)

__all__ = [
    "JMA_AI_API_ID",
    "JMA_AI_API_NAME",
    "JMA_AI_API_PROMPT",
    "JMA_DISCOVER_DEFAULT_LIMIT",
    "JMA_DISCOVER_DESCRIPTION",
    "JMA_DISCOVER_MAX_ITEMS",
    "JMA_DISCOVER_MEDIA_TYPES",
    "JMA_DISCOVER_TOOL_NAME",
    "JMA_PLAY_DESCRIPTION",
    "JMA_PLAY_MAX_ITEMS",
    "JMA_PLAY_MODES",
    "JMA_PLAY_TOOL_NAME",
    "JMA_QUEUE_ACTIONS",
    "JMA_QUEUE_DESCRIPTION",
    "JMA_QUEUE_TOOL_NAME",
    "JMA_REPEAT_MODES",
    "build_discover_payload",
    "build_play_payload",
    "build_queue_payload",
    "coerce_play_args",
    "coerce_queue_args",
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


def _genre_matches(requested: str, catalog_genre: str) -> bool:
    """Variant-tolerant genre equality for the structured discovery filter.

    Rule (Card 1R): both names are canonicalized with the existing
    ``normalize_genre_name`` whole-name normalizer (its contract is unchanged;
    there is no alias map there). A match is either exact normalized equality,
    or every query token of at least 3 characters is a prefix of some token of
    the catalog genre. This lets "Sci-Fi" match "Science Fiction" (movies) and
    "Sci-Fi & Fantasy" (series) without an alias map. The rule is
    one-directional (the catalog genre's tokens need not be prefixes of the
    query's); short query tokens (< 3 characters) and empty names never match.
    """

    query_norm = normalize_genre_name(requested)
    item_norm = normalize_genre_name(catalog_genre)
    if not query_norm or not item_norm:
        return False
    if query_norm == item_norm:
        return True
    query_tokens = [token for token in query_norm.split("-") if len(token) >= 3]
    if not query_tokens:
        return False
    item_tokens = [token for token in item_norm.split("-") if len(token) >= 3]
    return all(
        any(item_token.startswith(query_token) for item_token in item_tokens)
        for query_token in query_tokens
    )


def _resolve_media_type(value: Any) -> str | None:
    """Normalize a requested media_type to a canonical index media type.

    Accepts the LLM enum values and common aliases case-insensitively,
    tolerant of spaces and punctuation (via ``_normalize_media_type``).
    Returns ``None`` when the value is absent or not a usable string; unknown
    normalized values pass through unchanged so they can still match an index
    media type directly.
    """

    if not isinstance(value, str):
        return None
    normalized = _normalize_media_type(value)
    if normalized is None:
        return None
    return _MEDIA_TYPE_ALIASES.get(normalized, normalized)


def _item_artist_names(item: dict[str, Any]) -> set[str]:
    """Return the casefolded artist names carried by a catalog item.

    Covers both catalog item shapes: string artist keys ("Artists" list[str],
    "AlbumArtist" str) and dict-form "AlbumArtists" list[{Id, Name}].
    """

    names: set[str] = set()
    for key in _ARTIST_KEYS:
        value = item.get(key)
        if isinstance(value, str):
            if value.strip():
                names.add(value.strip().casefold())
        elif isinstance(value, (list, tuple)):
            for entry in value:
                if isinstance(entry, str):
                    if entry.strip():
                        names.add(entry.strip().casefold())
                elif isinstance(entry, dict):
                    nested = first_nonempty(entry, "Name", "name")
                    if nested:
                        names.add(nested.strip().casefold())
    return names


def _coerce_year(value: Any) -> int | None:
    """Coerce a requested year to ``int``; ``None`` when absent or invalid."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _coerce_limit(value: Any, default: int) -> int:
    """Coerce a requested result quantity into ``1..JMA_DISCOVER_MAX_ITEMS``.

    Absent or invalid values fall back to ``default``; out-of-range integers
    are clamped. The hard cap ``JMA_DISCOVER_MAX_ITEMS`` always applies.
    """

    coerced: int | None = None
    if isinstance(value, bool):
        coerced = None
    elif isinstance(value, int):
        coerced = value
    elif isinstance(value, float) and value.is_integer():
        coerced = int(value)
    elif isinstance(value, str):
        try:
            coerced = int(value.strip())
        except ValueError:
            coerced = None
    if coerced is None:
        return default
    return max(1, min(coerced, JMA_DISCOVER_MAX_ITEMS))


def _filter_records(
    index: Any,
    *,
    genre: str,
    media_type: str | None,
    artist: str,
    year: int | None,
    album: str = "",
) -> list[Any]:
    """Filter catalog index records by structured discovery criteria.

    Scans ``index.records`` directly in deterministic position order (no
    ranking claims: the catalog carries no rating field) and never fabricates
    items. All supplied criteria combine conjunctively (AND). Genre matching
    is variant-tolerant (see ``_genre_matches``); artist matching is
    case-insensitive exact-name equality over every artist key the item shape
    uses; year matching compares coerced integer years; album matching is
    case-insensitive exact-title equality on the item's Album field (the
    Album→track child lookup the recovery hook needs for ALBUM_PLAY).
    """

    matched: list[Any] = []
    album_normalized = album.casefold() if album else ""
    for record in index.records:
        item = getattr(record, "item", None)
        if not isinstance(item, dict):
            continue
        if media_type is not None:
            candidate = getattr(record, "candidate", None)
            record_media_type = (
                _normalize_media_type(getattr(candidate, "media_type", None))
                if candidate is not None
                else None
            )
            if record_media_type != media_type:
                continue
        if album_normalized:
            album_name = _album_name(item)
            if not album_name or album_name.casefold() != album_normalized:
                continue
        if genre:
            genres = item.get("Genres") or item.get("genres") or []
            if isinstance(genres, str):
                genres = [genres]
            if not isinstance(genres, (list, tuple)):
                genres = []
            if not any(
                isinstance(catalog_genre, str)
                and _genre_matches(genre, catalog_genre)
                for catalog_genre in genres
            ):
                continue
        if artist:
            if artist.casefold() not in _item_artist_names(item):
                continue
        if year is not None:
            if _coerce_year(first_year(item)) != year:
                continue
        matched.append(record)
    return matched


def build_discover_payload(
    *,
    query: str,
    available: bool,
    items: Any = None,
    error: str | None = None,
    similarity: str = "genre_family",
    filters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the compact JSON payload returned by ``jma.discover``.

    The payload always carries ``available``, ``similarity``, ``query``,
    ``count`` and ``items``. An ``error`` key is added only when there is an
    error to report. When ``available`` is false, or the query is blank and no
    structured ``filters`` were applied, no items are emitted. Items are
    capped at ``JMA_DISCOVER_MAX_ITEMS``.

    ``similarity`` is ``genre_family`` for the free-text title path (D6); the
    structured discovery path (Card 1R) reports ``genre_filter`` (with a genre
    filter) or ``exact_filter`` (other structured filters) and echoes the
    applied ``filters`` for transparency.
    """

    payload: dict[str, Any] = {
        "available": available,
        "similarity": similarity,
        "query": query,
    }
    if error is not None:
        payload["error"] = error
    if filters is not None:
        payload["filters"] = filters

    resolved = list(items or [])
    if not available:
        resolved = []
    if available and filters is None and not str(query or "").strip():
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


def discover_payload_from_manager(
    manager: Any,
    query: str = "",
    *,
    genre: Any = None,
    media_type: Any = None,
    artist: Any = None,
    year: Any = None,
    album: Any = None,
    limit: Any = None,
) -> dict[str, Any]:
    """Build the ``jma.discover`` payload from a catalog manager.

    Two discovery paths (Card 1R):

    * **Title path** (no structured filters): routes the query through the
      existing ``CatalogManager.search`` machinery exactly as before — zero
      behavior change; similarity stays ``genre_family``.
    * **Structured path** (any of genre/media_type/artist/year present):
      filters ``CatalogIndex.records`` directly in deterministic position
      order. The query is echoed for context but never title-matched. The
      payload reports ``genre_filter`` (with a genre) or ``exact_filter`` and
      echoes the applied filters. Filters combine conjunctively; ``limit``
      caps results (default ``JMA_DISCOVER_DEFAULT_LIMIT``, hard cap 20).

    Never raises: an absent manager, an empty/unavailable index, a blank
    query with no filters, or any search/filter failure all return a
    well-formed payload with ``available`` false (plus an ``error`` note for
    unexpected failures) and no items.
    """

    query_text = query if isinstance(query, str) else ""
    genre_text = genre.strip() if isinstance(genre, str) else ""
    artist_text = artist.strip() if isinstance(artist, str) else ""
    album_text = album.strip() if isinstance(album, str) else ""
    media_resolved = _resolve_media_type(media_type)
    year_value = _coerce_year(year)
    structured = bool(
        genre_text
        or media_resolved
        or artist_text
        or year_value is not None
        or album_text
    )

    filters: dict[str, Any] | None = None
    similarity = "genre_family"
    if structured:
        filters = {}
        if genre_text:
            filters["genre"] = genre_text
        if media_resolved:
            filters["media_type"] = media_resolved
        if artist_text:
            filters["artist"] = artist_text
        if year_value is not None:
            filters["year"] = year_value
        if album_text:
            filters["album"] = album_text
        similarity = "genre_filter" if genre_text else "exact_filter"

    if manager is None:
        return build_discover_payload(
            query=query_text, available=False, similarity=similarity, filters=filters
        )

    index = getattr(manager, "index", None)
    records = getattr(index, "records", None)
    if not records:
        # Empty (or missing) catalog index: nothing real to discover.
        return build_discover_payload(
            query=query_text, available=False, similarity=similarity, filters=filters
        )

    if not structured:
        if not str(query_text or "").strip():
            # build_discover_payload reports the required-query error for us.
            return build_discover_payload(query=query_text, available=True)
        title_limit = _coerce_limit(limit, JMA_DISCOVER_MAX_ITEMS)
        try:
            managed = manager.search(query_text)
        except CatalogUnavailableError:
            return build_discover_payload(
                query=query_text, available=False, similarity=similarity
            )
        except Exception:  # noqa: BLE001 - the tool must never raise into the LLM.
            return build_discover_payload(
                query=query_text,
                available=False,
                similarity=similarity,
                error="catalog search failed",
            )
        outcome = getattr(managed, "outcome", None)
        discovered = discover_records_from_outcome(outcome, title_limit)
        return build_discover_payload(
            query=query_text, available=True, items=discovered, similarity=similarity
        )

    structured_limit = _coerce_limit(limit, JMA_DISCOVER_DEFAULT_LIMIT)
    try:
        matched = _filter_records(
            index,
            genre=genre_text,
            media_type=media_resolved,
            artist=artist_text,
            year=year_value,
            album=album_text,
        )
    except Exception:  # noqa: BLE001 - the tool must never raise into the LLM.
        return build_discover_payload(
            query=query_text,
            available=False,
            similarity=similarity,
            filters=filters,
            error="catalog search failed",
        )
    return build_discover_payload(
        query=query_text,
        available=True,
        items=matched[:structured_limit],
        similarity=similarity,
        filters=filters,
    )


# ---------------------------------------------------------------------------
# Card 2: pure argument coercion and payload helpers for jma.play / jma.queue
# (HA-independent, mirroring the Card 1 discovery helpers above.)
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    """Return a stripped string for LLM-supplied values (None-safe)."""

    if value is None:
        return ""
    return str(value).strip()


def _coerce_bool(value: Any) -> bool | None:
    """Coerce a JSON-ambiguous boolean; ``None`` means the value is invalid."""

    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in ("true", "1", "yes", "y", "on"):
            return True
        if text in ("false", "0", "no", "n", "off"):
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _extract_item_id(value: Any) -> str | None:
    """Extract a usable catalog ID from one raw ``item_ids`` entry.

    Accepts a plain string (stripped; empty/whitespace-only -> ``None``), a
    tagged string ``{"__type__": "string", "value": "<id>"}`` (value stripped;
    empty/whitespace-only/non-string -> ``None``), or a dict carrying a
    non-empty ``id``/``Id`` (via existing ``first_nonempty``). Any other shape
    (bare int/bool, nested list, dict without a usable id, id that is not a
    non-empty string) is malformed per the D6 contract and yields ``None``
    so the whole call errors instead of partial extraction. Downstream
    catalog validation in the action layer is unchanged.
    """

    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, dict):
        if value.get("__type__") == "string":
            raw = value.get("value")
            if isinstance(raw, str):
                text = raw.strip()
                return text or None
            return None
        extracted = first_nonempty(value, "id", "Id")
        if extracted is None:
            return None
        return extracted
    return None


def _expand_tagged_array(value: Any) -> Sequence[Any] | None:
    """Return the raw items of a tagged array entry, else ``None``.

    A tagged array is a dict ``{"__type__": "array", "items": [...]}`` whose
    ``items`` is a list. Such entries are spliced positionally into the
    surrounding sequence so each item goes through the same D6 all-or-nothing
    extraction; any other entry is not a tagged array and passes through
    unchanged.
    """

    if (
        isinstance(value, dict)
        and value.get("__type__") == "array"
        and isinstance(value.get("items"), list)
    ):
        return value["items"]
    return None


def _coerce_item_ids(
    raw_ids: Sequence[Any],
) -> tuple[list[str], str | None]:
    """Reduce a raw ``item_ids`` sequence to de-duplicated catalog ID strings.

    Returns ``(ids, None)`` on success.  Empty/whitespace-only plain strings
    are dropped (pre-existing behavior); any entry that is not a plain
    string, not a dict carrying a usable non-empty ``id``/``Id``, not a
    tagged string ``{"__type__": "string", "value": "<id>"}``, and not a
    tagged array ``{"__type__": "array", "items": [...]}`` whose items all
    resolve poisons the whole call: ``([], shape_error)`` is returned so the
    caller reports the D6 shape-specific error with no partial extraction.
    """

    expanded: list[Any] = []
    for value in raw_ids:
        items = _expand_tagged_array(value)
        if items is not None:
            expanded.extend(items)
        else:
            expanded.append(value)

    seen: set[str] = set()
    item_ids: list[str] = []
    for value in expanded:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                continue
        else:
            text = _extract_item_id(value)
            if text is None:
                return [], _ITEM_IDS_SHAPE_ERROR
        if text not in seen:
            seen.add(text)
            item_ids.append(text)
    return item_ids, None


_ITEM_IDS_SHAPE_ERROR = (
    "item_ids must be a list of catalog ID strings (not objects); "
    "pass the catalog IDs from jma.discover (a list is preferred)"
)
# A Jellyfin item ID key: exactly 32 hex characters (D1c). Named so a
# future ID-shape change widens one constant, not scattered regexes.
_ITEM_ID_KEY_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _is_id_keyed_mapping(raw_ids: dict[str, Any]) -> bool:
    """Return ``True`` when ``raw_ids`` is a top-level ID-keyed mapping (D1).

    A top-level ``item_ids`` dict is accepted as an ID-keyed mapping ONLY
    when all four conditions hold: (a) no ``"id"`` and no ``"Id"`` key is
    present (key presence, not value — ``{"id": ""}`` is rejected); (b)
    every value is ``""`` or ``None``; (c) every key is a string matching
    ``_ITEM_ID_KEY_RE``; (d) the dict has at least one key (an empty dict
    falls through to the existing "provide item_ids" / D6 handling). Any
    other dict is not a mapping and falls through to the D6 shape
    rejection unchanged (no partial extraction).
    """

    if not raw_ids:
        return False
    if "id" in raw_ids or "Id" in raw_ids:
        return False
    for key, value in raw_ids.items():
        if value not in ("", None):
            return False
        if not isinstance(key, str) or _ITEM_ID_KEY_RE.fullmatch(key) is None:
            return False
    return True


def coerce_play_args(tool_args: Any) -> tuple[dict[str, Any], str | None]:
    """Normalize ``jma.play`` tool arguments; returns ``(args, error)``.

    Pure and HA-independent: the tool layer calls this before any service work
    so malformed LLM arguments never raise. Accepts ``item_ids`` (a single id
    string, a list of id strings, a single ``{"id": ...}`` dict, a list of
    such dicts, a top-level ID-keyed mapping ``{"<id>": ""}`` (D1) whose
    keys are the catalog IDs in insertion order, dict entries are reduced to
    their ``id``/``Id`` value via
    ``first_nonempty``; a tagged string ``{"__type__": "string",
    "value": "<id>"}`` and a tagged array ``{"__type__": "array",
    "items": [...]}`` (also in lists) are normalized to ID strings the same
    way), de-duplicated in first-seen order. Any entry that is
    not a plain string, a dict carrying a non-empty string ``id``/``Id``, a
    resolvable tagged string, or a tagged array whose items all resolve makes
    the whole call return ``({}, <shape-specific error>)`` — no partial
    extraction. Likewise, ``similar_to_current``
    (boolean, D6), ``mode`` (one of ``JMA_PLAY_MODES``: ``play``, ``queue``,
    ``resume``, ``restart``; default ``play``),
    ``requested_count`` (integer 1..``JMA_PLAY_MAX_ITEMS``, D8) and
    ``media_player`` (optional player phrase, resolved later per D11). At
    least one of ``item_ids`` or ``similar_to_current`` is required.
    """

    if not isinstance(tool_args, dict):
        return {}, "tool arguments must be a JSON object"

    args: dict[str, Any] = {}

    raw_ids = tool_args.get("item_ids")
    item_ids: list[str] = []
    if isinstance(raw_ids, str):
        text = raw_ids.strip()
        if text:
            item_ids = [text]
    elif isinstance(raw_ids, (dict, list, tuple)):
        if isinstance(raw_ids, dict) and _is_id_keyed_mapping(raw_ids):
            # D1: top-level ID-keyed mapping — the IDs are the keys, in
            # insertion order; de-dup and D6 all-or-nothing handling stay in
            # _coerce_item_ids downstream.
            sequence: Sequence[Any] = list(raw_ids.keys())
        else:
            sequence = [raw_ids] if isinstance(raw_ids, dict) else raw_ids
        item_ids, error = _coerce_item_ids(sequence)
        if error is not None:
            return {}, error
    if item_ids:
        args["item_ids"] = item_ids

    raw_similar = tool_args.get("similar_to_current")
    if raw_similar is None:
        similar = None
    else:
        similar = _coerce_bool(raw_similar)
        if similar is None:
            return {}, "similar_to_current must be a boolean"
    if similar:
        args["similar_to_current"] = True

    if not args.get("item_ids") and not args.get("similar_to_current"):
        return {}, "provide item_ids or set similar_to_current to true"

    mode = _clean_text(tool_args.get("mode")).casefold() or "play"
    if mode not in JMA_PLAY_MODES:
        return {}, f"mode must be one of: {', '.join(JMA_PLAY_MODES)}"
    args["mode"] = mode

    if mode in {"resume", "restart"}:
        # Stage 3 (§2.9): resume/restart need exactly one Series item; they
        # bypass generic container expansion and never accept similarity.
        if args.get("similar_to_current"):
            return {}, "mode resume/restart requires item_ids and cannot use similar_to_current"
        mode_ids = args.get("item_ids")
        if not isinstance(mode_ids, list) or len(mode_ids) != 1:
            return {}, "mode resume/restart requires exactly one item_id"

    if tool_args.get("requested_count") is not None:
        raw_count = tool_args.get("requested_count")
        coerced: int | None = None
        if isinstance(raw_count, bool):
            coerced = None
        elif isinstance(raw_count, int):
            coerced = raw_count
        elif isinstance(raw_count, str):
            try:
                coerced = int(raw_count.strip())
            except ValueError:
                coerced = None
        if coerced is None or coerced < 1 or coerced > JMA_PLAY_MAX_ITEMS:
            return {}, f"requested_count must be an integer between 1 and {JMA_PLAY_MAX_ITEMS}"
        args["requested_count"] = coerced

    media_player = _clean_text(tool_args.get("media_player"))
    if media_player:
        args["media_player"] = media_player

    return args, None


def coerce_queue_args(tool_args: Any) -> tuple[dict[str, Any], str | None]:
    """Normalize ``jma.queue`` tool arguments; returns ``(args, error)``.

    ``action`` is required and must be one of ``JMA_QUEUE_ACTIONS``;
    ``repeat_mode`` is required (and validated) for ``action="repeat"``;
    ``media_player`` is an optional player phrase resolved later per D11.
    """

    if not isinstance(tool_args, dict):
        return {}, "tool arguments must be a JSON object"

    action = _clean_text(tool_args.get("action")).casefold()
    if action not in JMA_QUEUE_ACTIONS:
        return {}, f"action must be one of: {', '.join(JMA_QUEUE_ACTIONS)}"
    args: dict[str, Any] = {"action": action}

    if action == "repeat":
        repeat_mode = _clean_text(tool_args.get("repeat_mode")).casefold()
        if repeat_mode not in JMA_REPEAT_MODES:
            return {}, f"repeat_mode must be one of: {', '.join(JMA_REPEAT_MODES)}"
        args["repeat_mode"] = repeat_mode

    media_player = _clean_text(tool_args.get("media_player"))
    if media_player:
        args["media_player"] = media_player

    return args, None


def build_play_payload(
    *,
    valid: bool,
    play: bool,
    status: str,
    requested: int = 0,
    actual: int = 0,
    message: str = "",
    items: Any = None,
    media_player: str = "",
    media_player_name: str = "",
    similarity: str | None = None,
    error: str | None = None,
    candidates: Any = None,
    missing_ids: Any = None,
    stale_ids: Any = None,
) -> dict[str, Any]:
    """Build the compact JSON payload returned by ``jma.play``.

    ``requested``/``actual``/``shortfall`` are the additive D8 counts: the
    wrapper counts what was asked for and what genuinely existed in the
    catalog; ``shortfall`` is never negative and items are never fabricated.
    ``missing_ids``/``stale_ids`` are always present (empty lists when there
    is nothing to report); other optional keys appear only when informative.
    """

    payload: dict[str, Any] = {
        "valid": bool(valid),
        "play": bool(play),
        "status": status,
        "requested": max(int(requested), 0),
        "actual": max(int(actual), 0),
    }
    payload["shortfall"] = max(payload["requested"] - payload["actual"], 0)
    if message:
        payload["message"] = message
    if media_player:
        payload["media_player"] = media_player
    if media_player_name:
        payload["media_player_name"] = media_player_name
    if similarity:
        payload["similarity"] = similarity
    if items:
        payload["items"] = list(items)
    if candidates:
        payload["candidates"] = list(candidates)
    payload["missing_ids"] = list(missing_ids or [])
    payload["stale_ids"] = list(stale_ids or [])
    if error:
        payload["error"] = error
    return payload


def build_queue_payload(
    *,
    action: str,
    resolution: Any,
    result: Any,
) -> dict[str, Any]:
    """Build the compact JSON payload returned by ``jma.queue``.

    ``resolution`` is the D11 player-resolution mapping (``entity_id``/
    ``name``); ``result`` is the ``queue_control`` result mapping for the
    executed action. ``result=None`` means the queue service was unavailable
    (``queue_client is None``) and is reported as a 503 outcome (AC5). The
    payload carries the post-op snapshot fields (AC5) flattened for the LLM
    plus the nested ``snapshot`` for completeness.
    """

    resolution_map = resolution if isinstance(resolution, dict) else {}
    payload: dict[str, Any] = {
        "action": action,
        "media_player": _clean_text(resolution_map.get("entity_id")),
    }
    media_player_name = _clean_text(resolution_map.get("name"))
    if media_player_name:
        payload["media_player_name"] = media_player_name

    if not isinstance(result, dict):
        payload.update(
            {
                "success": False,
                "status": "unavailable",
                "status_code": 503,
                "message": "The Jellyfin Assist queue service is not available.",
            }
        )
        return payload

    queue_response = result.get("queue_response")
    status_code = 0
    if isinstance(queue_response, dict):
        try:
            status_code = int(queue_response.get("status", 0) or 0)
        except (TypeError, ValueError):
            status_code = 0

    snapshot = {
        "items": result.get("items", []),
        "total_count": result.get("total_count"),
        "current_item": result.get("current_item"),
        "next_item": result.get("next_item"),
        "current_position": result.get("current_position"),
        "repeat_item": bool(result.get("repeat_item", False)),
        "repeat_queue": bool(result.get("repeat_queue", False)),
    }
    payload.update(
        {
            "success": bool(result.get("success", False)),
            "status": _clean_text(result.get("status")) or "unknown",
            "status_code": status_code,
            "message": _clean_text(result.get("message")),
            "snapshot": snapshot,
        }
    )
    for key in ("total_count", "repeat_item", "repeat_queue"):
        if snapshot.get(key) is not None:
            payload[key] = snapshot[key]
    if snapshot["items"]:
        payload["items"] = list(snapshot["items"])
    return payload


@dataclass(frozen=True)
class SelectionResult:
    """The outcome of a pure semantic selection over raw catalog items.

    ``item_ids`` is the ordered list of real catalog item IDs the caller
    should queue/play. ``album_count`` and ``artist_count`` summarize the
    cross-album/cross-artist spread (A2). ``selected_type`` is the media
    type of the selected item (for movie single-item selection, A3).
    Nothing is fabricated: ``item_ids`` is always a subset of the input.
    """

    kind: str
    available: bool
    item_ids: list[str]
    requested_count: int
    album_count: int
    artist_count: int
    selected_type: str | None
    shortfall: int


def _album_name(item: dict[str, Any]) -> str | None:
    """Return the first useful album value from a raw catalog item."""
    return first_nonempty(item, "album", "Album")


def selection_from_discover(
    items: Sequence[Mapping[str, Any]],
    *,
    count: int,
    kind: str,
) -> SelectionResult:
    """Select real catalog items for a subjective request.

    Pure and Home Assistant-independent: operates on raw catalog item
    mappings (Jellyfin shape with ``Id``/``Name``/``Type``/``Genres``/
    ``Album``/``Artists``) as produced by on-demand ``jma.discover``
    retrieval. It never mutates state and never fabricates items —
    ``item_ids`` is always a subset of the input ``ids``.

    A2 (track selection): for ``kind="track"``, select up to ``count``
    distinct Audio track IDs spreading across distinct albums and artists
    (round-robin by album then artist so no single album/artist dominates).

    A3 (movie single-item): for ``kind="movie"``, select at most one Movie
    item — a single playback target, not a queue.
    """
    count = max(int(count), 0)
    albums: set[str] = set()
    artists: set[str] = set()

    if kind == "movie":
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if first_nonempty(item, "Type", "type") == "Movie":
                item_id = first_nonempty(item, "Id", "id")
                if not item_id:
                    continue
                album = _album_name(dict(item))
                if album:
                    albums.add(album)
                artist = first_artist(dict(item))
                if artist:
                    artists.add(artist)
                return SelectionResult(
                    kind="movie",
                    available=True,
                    item_ids=[item_id],
                    requested_count=count,
                    album_count=len(albums),
                    artist_count=len(artists),
                    selected_type="Movie",
                    shortfall=max(count - 1, 0),
                )
        return SelectionResult(
            kind="movie",
            available=False,
            item_ids=[],
            requested_count=count,
            album_count=0,
            artist_count=0,
            selected_type=None,
            shortfall=count,
        )

    # kind == "track": distinct Audio tracks spanning distinct albums/artists.
    # Group tracks per (album, artist) cell so a request for N tracks draws
    # across N distinct cells before a second track from the same cell
    # (round-robin spread — no single album/artist dominates).
    seen: set[str] = set()
    buckets: dict[tuple[str | None, str | None], list[str]] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if first_nonempty(item, "Type", "type") != "Audio":
            continue
        item_id = first_nonempty(item, "Id", "id")
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        album = _album_name(dict(item))
        artist = first_artist(dict(item))
        key = (album, artist.casefold() if artist else None)
        buckets.setdefault(key, []).append(item_id)

    ordered: list[str] = []
    cells = list(buckets.values())
    # Round-robin: repeatedly take the head of each non-empty cell.
    guard = 0
    while len(ordered) < count:
        progressed = False
        for cell in cells:
            if len(ordered) >= count:
                break
            if cell:
                ordered.append(cell.pop(0))
                progressed = True
        if not progressed:
            break
        guard += 1
        if guard > len(items) + 1:  # terminate (no cell had a track)
            break

    selected_albums = {key[0] for key in buckets if key[0] is not None}
    selected_artists = {key[1] for key in buckets if key[1] is not None}
    shortfall = max(count - len(ordered), 0)
    return SelectionResult(
        kind="track",
        available=bool(ordered),
        item_ids=list(ordered),
        requested_count=count,
        album_count=len(selected_albums),
        artist_count=len(selected_artists),
        selected_type=None,
        shortfall=shortfall,
    )