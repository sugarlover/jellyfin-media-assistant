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

from typing import Any

from .search import CatalogUnavailableError
from .search.catalog_index import _normalize_media_type
from .search.genre_normalizer import normalize_genre_name
from .search.items import first_nonempty, first_year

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
JMA_PLAY_MODES = ("play", "queue")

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
    "IDs from jma.discover); every ID is validated before anything is played "
    "and unknown or stale IDs are reported, never fabricated. Alternatively "
    "set similar_to_current=true to play songs similar to the currently "
    "playing song (Audio-only genre-family similarity, reported as "
    "similarity 'genre_family'). mode is 'play' (default: start playback) or "
    "'queue' (add to the queue without starting). requested_count (1-20) is "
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
) -> list[Any]:
    """Filter catalog index records by structured discovery criteria.

    Scans ``index.records`` directly in deterministic position order (no
    ranking claims: the catalog carries no rating field) and never fabricates
    items. All supplied criteria combine conjunctively (AND). Genre matching
    is variant-tolerant (see ``_genre_matches``); artist matching is
    case-insensitive exact-name equality over every artist key the item shape
    uses; year matching compares coerced integer years.
    """

    matched: list[Any] = []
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
    media_resolved = _resolve_media_type(media_type)
    year_value = _coerce_year(year)
    structured = bool(
        genre_text or media_resolved or artist_text or year_value is not None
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


def coerce_play_args(tool_args: Any) -> tuple[dict[str, Any], str | None]:
    """Normalize ``jma.play`` tool arguments; returns ``(args, error)``.

    Pure and HA-independent: the tool layer calls this before any service work
    so malformed LLM arguments never raise. Accepts ``item_ids`` (a single id
    string or a list, de-duplicated in first-seen order), ``similar_to_current``
    (boolean, D6), ``mode`` (``play`` or ``queue``, default ``play``),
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
    elif isinstance(raw_ids, (list, tuple)):
        seen: set[str] = set()
        for value in raw_ids:
            text = _clean_text(value)
            if text and text not in seen:
                seen.add(text)
                item_ids.append(text)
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